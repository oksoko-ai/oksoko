"""Claude Code CLI adapter (`claude`)."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from typing import Any

from oksoko.adapters.base import (
    AdapterCapabilities,
    AdapterDiscovery,
    BaseAdapter,
    BoundedJsonObserver,
    ModelOption,
    RunRequest,
    RunResult,
    parse_json_terminal,
    run_bounded_json,
    run_probe_cmd,
)
from oksoko.adapters.context import NativeContext, quota_digest, quota_identifier, unique_provider_json
from oksoko.billing import BillingEvidence, claude_billing
from oksoko import claude_statusline
from oksoko.claude_statusline import (
    RateLimitAccumulator,
    read_quota,
    valid_statusline_profile,
    write_rate_limit_observation,
)
from oksoko.config import resolve_paths
from oksoko.models import AgentProfile, Availability, CapabilitySupport, ErrorKind, PermissionScope, QuotaSnapshot
from oksoko.runner import ProcessResult, ProcessRunner
from oksoko.security import validate_option_operand

# Load only user settings (project and local settings.json stay unread) and no MCP server
# except the empty set given here (project .mcp.json and ~/.claude.json servers stay unread).
# NativeContext relies on these flags when it allows a project .claude directory or .mcp.json.
CLAUDE_ISOLATION_ARGS = (
    "--setting-sources", "user",
    "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
)
_STREAM_JSON_PILOT_ENV = "OKSOKO_CLAUDE_STREAM_JSON_PILOT"
CAPACITY_CHECK_PROMPT = "Reply with a single period only.\n"
CAPACITY_CHECK_TIMEOUT_SECONDS = 40

# Quota reporting text. Messages name no path, setting key value, account or credential.
CLAUDE_SETTINGS_REFUSAL_PREFIX = "Provider settings refused (isolated):"
CLAUDE_DEFAULT_SETTINGS_REFUSAL_MESSAGE = (
    f"{CLAUDE_SETTINGS_REFUSAL_PREFIX} the default Claude settings contain active hooks or another command"
    " or billing override, so managed Claude refuses to start. Claude is installed; this is not an outage."
    " Quota stays unknown. Oksoko never edits Claude settings; review them yourself or use an isolated"
    " auth profile."
)
CLAUDE_ISOLATED_SETTINGS_REFUSAL_MESSAGE = (
    f"{CLAUDE_SETTINGS_REFUSAL_PREFIX} this isolated Claude auth profile's settings contain active hooks"
    " or another command or billing override, so managed Claude refuses to start. Claude is installed;"
    " this is not an outage. Quota stays unknown. Oksoko never edits Claude settings."
)
CLAUDE_OFFLINE_MESSAGE = "Claude CLI not found; quota stays unknown."
CLAUDE_AUTH_MESSAGE = "Claude is not logged in with a verified subscription account; quota stays unknown."
CLAUDE_PAID_API_MESSAGE = "Claude uses paid API billing; subscription quota is not measured and stays unknown."
_OBSERVATION_CONTEXT: ContextVar[tuple[Path, str] | None] = ContextVar(
    "oksoko_claude_stream_observation", default=None,
)


def _stream_json_pilot_enabled() -> bool:
    return os.environ.get(_STREAM_JSON_PILOT_ENV) == "1"


def _probe_cwd() -> Path:
    return Path.home() if os.name == "nt" else Path("/")


class ClaudeStreamObserver(BoundedJsonObserver):
    """Extract the terminal result and passive quota signals from Claude JSON/JSONL output."""

    def __init__(self, state_dir: Path | None = None, profile: str | None = None) -> None:
        super().__init__("claude")
        self._state_dir = state_dir
        self._profile = profile
        self._accumulator = RateLimitAccumulator()
        self._recorded = False
        self._pending = bytearray()
        self._received_at = None

    def feed(self, chunk: bytes | str | None) -> None:
        super().feed(chunk)
        if self._overflow:
            self._pending.clear()
            self._accumulator = RateLimitAccumulator()
            return
        if not chunk:
            return
        self._received_at = claude_statusline.utc_now_iso()
        parts = self._chunks[-1].split(b"\n")
        for part in parts[:-1]:
            self._pending.extend(part)
            self._observe_line()
        self._pending.extend(parts[-1])

    def _observe_line(self) -> None:
        line = bytes(self._pending)
        self._pending.clear()
        if b"rate_limit_event" not in line:
            return
        try:
            event = self._decode_object(line)
        except (ValueError, RecursionError):
            return
        self._accumulator.feed(event, observed_at=self._received_at)

    @property
    def rate_limit_events(self) -> tuple[dict, ...]:
        return self._accumulator.events

    def result(self) -> tuple[bool, str | None]:
        if self._pending:
            self._observe_line()
        outcome = super().result()
        self._record()
        return outcome

    def _record(self) -> None:
        if self._recorded:
            return
        self._recorded = True
        if self._state_dir is None or self._profile is None or not self._accumulator:
            return
        try:
            write_rate_limit_observation(self._state_dir, self._profile, self._accumulator.events)
        except (OSError, ValueError, OverflowError, RuntimeError):
            pass

    def _parse_output(self, raw: bytes) -> tuple[bool, str | None]:
        try:
            single = self._decode_object(raw)
        except (ValueError, RecursionError):
            return self._parse_stream(raw)
        if single.get("type") == "rate_limit_event":
            if not self._accumulator:
                self._accumulator.feed(single, observed_at=self._received_at)
            self._output = None
            return False, None
        if single.get("type") == "result":
            return super()._parse_output(raw)
        self._output = None
        return False, None

    def _parse_stream(self, raw: bytes) -> tuple[bool, str | None]:
        outcome: tuple[bool, str | None] = (False, None)
        saw_result = False
        for line in raw.splitlines():
            if not line.strip():
                continue
            try:
                event = self._decode_object(line)
            except (ValueError, RecursionError):
                continue
            kind = event.get("type")
            if kind == "result":
                saw_result = True
                try:
                    outcome = super()._parse_output(line)
                except (ValueError, RecursionError):
                    outcome = (False, None)
        if not saw_result:
            self._output = None
        return outcome


class _CapacityCheckObserver(ClaudeStreamObserver):
    """Bounded whole-stream evidence for the manual capacity check only.

    The ordinary observer keeps the last terminal result and the last 32 rate-limit events. This
    one also remembers, without retaining payloads, whether any rejection occurred and how many
    terminal records appeared, so earlier contradictory evidence cannot be evicted or overwritten.
    """

    def __init__(self) -> None:
        super().__init__()
        self._line = bytearray()
        self.rejection_seen = False
        self.terminal_records = 0
        self.error_terminal_valid = False
        self.ambiguous = False
        self._closed = False

    def feed(self, chunk: bytes | str | None) -> None:
        super().feed(chunk)
        if self._overflow:
            self.ambiguous = True
            self._line.clear()
            return
        if not chunk:
            return
        raw = chunk.encode("utf-8", errors="replace") if isinstance(chunk, str) else chunk
        parts = raw.split(b"\n")
        for part in parts[:-1]:
            self._line.extend(part)
            self._scan()
        self._line.extend(parts[-1])

    def _scan(self) -> None:
        line = bytes(self._line).strip()
        self._line.clear()
        if not line:
            return
        try:
            event = self._decode_object(line)
        except (ValueError, RecursionError):
            self.ambiguous = True  # Any nonempty undecodable record could hide a terminal or rejection.
            return
        kind = event.get("type")
        if kind == "result":
            self.terminal_records += 1
            subtype = event.get("subtype")
            self.error_terminal_valid = bool(
                event.get("is_error") is True and isinstance(subtype, str)
                and (subtype == "error" or subtype.startswith("error_"))
            )
        elif kind == "rate_limit_event":
            normalized = claude_statusline.parse_rate_limit_event(event)
            if normalized is None:
                self.ambiguous = True
            elif normalized["status"] == "rejected":
                self.rejection_seen = True

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            if self._line:
                self._scan()


class ClaudeAdapter(BaseAdapter):
    name = "claude"
    binary_name = "claude"
    provider_name = "anthropic"
    uses_native_context = True
    _config_root_env_key = "CLAUDE_CONFIG_DIR"

    def __init__(self, *, config_root: Path | None = None) -> None:
        self.config_root = config_root

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            headless_exec=CapabilitySupport.SUPPORTED,
            interactive_exec=CapabilitySupport.SUPPORTED,
            streaming=CapabilitySupport.SUPPORTED,
            structured_json=CapabilitySupport.SUPPORTED,
            session_resume=CapabilitySupport.SUPPORTED,
            readonly_sandbox=CapabilitySupport.PARTIAL,
            workspace_isolation=CapabilitySupport.PARTIAL,
            mcp_client=CapabilitySupport.SUPPORTED,
            acp_support=CapabilitySupport.UNSUPPORTED,
            lifecycle_hooks=CapabilitySupport.SUPPORTED,
            quota_telemetry=CapabilitySupport.PARTIAL,
            reset_time_reporting=CapabilitySupport.PARTIAL,
            file_editing=CapabilitySupport.SUPPORTED,
            tool_execution=CapabilitySupport.SUPPORTED,
            director_capable=CapabilitySupport.SUPPORTED,
            worker_capable=CapabilitySupport.SUPPORTED,
        )

    def strip_env_keys(self, allow_paid_api_fallback: bool) -> tuple[str, ...]:
        if allow_paid_api_fallback:
            return ()
        return (
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "ANTHROPIC_BASE_URL",
            "ANTHROPIC_PROFILE",
            "ANTHROPIC_CONFIG_DIR",
            "ANTHROPIC_BEDROCK_BASE_URL",
            "ANTHROPIC_VERTEX_BASE_URL",
            "ANTHROPIC_VERTEX_PROJECT_ID",
            "ANTHROPIC_FOUNDRY_API_KEY",
            "ANTHROPIC_FOUNDRY_BASE_URL",
            "ANTHROPIC_FOUNDRY_RESOURCE",
            "CLAUDE_CODE_USE_BEDROCK",
            "CLAUDE_CODE_USE_VERTEX",
            "CLAUDE_CODE_USE_FOUNDRY",
            "CLOUD_ML_REGION",
        )

    def discover(self) -> AdapterDiscovery:
        return self.discover_for(_probe_cwd())

    def discover_for(
        self,
        cwd: Path,
        *,
        project_root: Path | None = None,
        expected_state_roots: tuple[Path, Path, Path] | None = None,
    ) -> AdapterDiscovery:
        return self.discover_native(
            self.native_context(cwd, project_root=project_root, expected_state_roots=expected_state_roots)
        )

    def discover_native(self, context: NativeContext | None) -> AdapterDiscovery:
        if context is None:
            return AdapterDiscovery(
                provider=self.name,
                installed=False,
                binary_path=None,
                version=None,
                authenticated=False,
                auth_method=None,
                capabilities=self.capabilities(),
                notes="claude CLI not found in PATH or ~/.local/bin",
            )

        binary = context.binary
        # These commands do not need a project and may reject the managed launch flags.
        probe_cwd = _probe_cwd()
        rc_v, out_v, _ = run_probe_cmd([binary, "--version"], context=context, cwd=probe_cwd)
        version = out_v.splitlines()[0] if rc_v == 0 and out_v else None

        rc_a, out_a, err_a = run_probe_cmd(
            [binary, "auth", "status"], context=context, cwd=probe_cwd
        )
        status_ok = rc_a == 0 and bool(out_a)
        authenticated: bool | None = None if status_ok else False
        auth_method: str | None = None
        notes = ""
        billing = BillingEvidence(provenance="claude auth status")
        quota_account = None
        if not status_ok:
            notes = err_a[:200] if err_a and self.config_root is None else "Not logged in"
        if out_a and (status_ok or self.config_root is not None):
            try:
                data = json.loads(out_a, object_pairs_hook=unique_provider_json)
                if not isinstance(data, dict):
                    raise ValueError("Invalid Claude auth status")
                if (self.config_root is not None and "configDirectory" in data
                        and not _config_directory_matches(data["configDirectory"], self.config_root)):
                    authenticated = False
                    notes = "Claude config directory does not match the bound auth profile"
                elif status_ok:
                    authenticated = data.get("loggedIn") is True
                    billing = claude_billing(data)
                    if authenticated and billing.mode == "subscription":
                        quota_account = _claude_quota_account(data)
                    method = data.get("authMethod") or "unknown"
                    tier = data.get("planTier") or data.get("subscriptionType") or ""
                    auth_method = f"{method} ({tier})" if tier else str(method)
            except (ValueError, RecursionError):
                if status_ok:
                    notes = "Could not parse `claude auth status` JSON"

        context.verify()
        return AdapterDiscovery(
            provider=self.name,
            installed=True,
            binary_path=binary,
            version=version,
            authenticated=authenticated,
            auth_method=billing.summary if billing.mode == "paid_api" else auth_method,
            billing=billing.for_context(context.account_context),
            quota_account=quota_account,
            capabilities=self.capabilities(),
            notes=notes,
            healthy=version is not None,
        )

    def probe_quota(self) -> QuotaSnapshot:
        return self.probe_quota_for()

    def probe_quota_for(
        self,
        *,
        expected_state_roots: tuple[Path, Path, Path] | None = None,
        profile: AgentProfile | None = None,
    ) -> QuotaSnapshot:
        profile = profile or self.default_profile()
        discovery = (
            self.discover() if expected_state_roots is None
            else self.discover_for(_probe_cwd(), expected_state_roots=expected_state_roots)
        )
        if not discovery.installed or discovery.authenticated is not True or discovery.billing.mode == "paid_api":
            if not discovery.installed:
                availability, message = Availability.OFFLINE, CLAUDE_OFFLINE_MESSAGE
            elif discovery.billing.mode == "paid_api":
                availability, message = Availability.AUTH_REQUIRED, CLAUDE_PAID_API_MESSAGE
            else:
                availability, message = Availability.AUTH_REQUIRED, CLAUDE_AUTH_MESSAGE
            return QuotaSnapshot(
                profile.profile_id, availability, source="discovery", confidence="unknown",
                quota_pool=profile.effective_quota_pool, auth_profile=profile.auth_profile,
                account_scope=profile.auth_profile, error_message=message,
            )
        state_dir = expected_state_roots[2] if expected_state_roots is not None else resolve_paths().state_dir
        snapshot = read_quota(state_dir, profile)
        if discovery.quota_account is not None:
            account, seat = discovery.quota_account
            snapshot = replace(snapshot, account_scope=account, seat_scope=seat)
        return snapshot

    def check_subscription_capacity(
        self, context: NativeContext, runner: ProcessRunner, *, launch_check: Callable[[], None],
    ) -> dict[str, Any]:
        """Run one tool-free subscription request and report only curated evidence.

        The request is never retried. Nothing is written here or by the caller: the events are
        report-only and are not bound to a verified account, so they never feed routing.
        """
        observer = _CapacityCheckObserver()
        process, diagnostic = run_bounded_json(
            runner,
            [
                context.binary, "-p", "--output-format", "stream-json", "--verbose",
                *CLAUDE_ISOLATION_ARGS, "--no-session-persistence",
                "--permission-mode", "plan", "--effort", "low", "--tools", "",
            ],
            cwd=context.cwd, prepared_env={**context.env, "DISABLE_AUTOUPDATER": "1"},
            stdin_text=CAPACITY_CHECK_PROMPT, timeout_seconds=CAPACITY_CHECK_TIMEOUT_SECONDS,
            read_only=True, stdout_observer=observer, launch_check=launch_check,
            pre_commit_check=context.verify,
        )
        if process.stdout_validation is None and not process.stdout_truncated:
            # A direct transcript was not observed live; feed it once here so records are counted once.
            observer.feed(process.stdout)
        result = parse_json_terminal(
            process, self.name, observer_factory=ClaudeStreamObserver, stderr_diagnostic=diagnostic,
        )
        observer.close()
        events = observer.rate_limit_events
        kind = result.error_kind
        error_kind = kind.value
        timed_out = bool(process.timed_out or kind == ErrorKind.TIMEOUT)
        incomplete = bool(process.output_incomplete or process.canceled or kind == ErrorKind.CANCELED)
        validation = process.stdout_validation
        completed, terminal_error = validation if validation is not None else observer.result()
        records, rejected = observer.terminal_records, observer.rejection_seen
        explicit_error = bool(terminal_error and terminal_error.strip())
        # Precedence: an interrupted run is never evidence. Ambiguous or repeated terminal records, and
        # any rejection beside a successful terminal result, are contradictory whatever the exit code.
        # Terminal validity comes from the stream, not the exit status. Only one complete terminal
        # result, one explicit quota-classified terminal error, or a nonzero exit with a strongly
        # classified quota diagnostic and no terminal record can classify.
        if timed_out or incomplete:
            status = "unverified"
        elif observer.ambiguous or records > 1:
            status, error_kind = "unverified", "conflicting_result"
        elif completed and records == 1:
            if rejected:
                status, error_kind = "unverified", "conflicting_result"
            elif kind != ErrorKind.NONE:
                status = "unverified"  # A classified refusal or failure outranks a well-formed reply.
            elif process.returncode != 0:
                status, error_kind = "unverified", "process_error"
            elif result.output_text.strip() == ".":
                status = "accepted"
            else:
                status, error_kind = "unverified", "unexpected_reply"
        elif records == 1 and explicit_error and observer.error_terminal_valid and kind == ErrorKind.QUOTA_EXHAUSTED:
            status = "quota_rejected"
        elif records == 0 and process.returncode != 0 and kind == ErrorKind.QUOTA_EXHAUSTED:
            status = "quota_rejected"  # The supported stderr-only diagnostic path.
        else:
            status = "unverified"
            if not explicit_error and kind in (ErrorKind.PROCESS_ERROR, ErrorKind.NONE):
                error_kind = "missing_terminal_result" if records == 0 else "invalid_terminal_result"
        evidence = status in ("accepted", "quota_rejected")
        return {
            "status": status, "error_kind": error_kind, "timed_out": timed_out,
            "events": events if evidence else [],
            "retry_after_seconds": result.retry_after_seconds if status == "quota_rejected" else None,
        }

    def settings_refusal_message(self) -> str:
        """Describe a settings-override refusal for this profile without naming paths or values."""
        if self.config_root is None:
            return CLAUDE_DEFAULT_SETTINGS_REFUSAL_MESSAGE
        return CLAUDE_ISOLATED_SETTINGS_REFUSAL_MESSAGE

    def model_catalog(self) -> tuple[ModelOption, ...]:
        efforts = ("low", "medium", "high")
        return (
            ModelOption("default", efforts),
            ModelOption("sonnet", efforts),
            ModelOption("opus", (*efforts, "max")),
            ModelOption("haiku"),
        )

    def _observation_target(self, request: RunRequest) -> tuple[Path, str] | None:
        state_dir = (
            request.expected_state_roots[2]
            if request.expected_state_roots is not None
            else resolve_paths().state_dir
        )
        if self.config_root is None:
            return state_dir, "default"
        profile = request.profile_id
        if isinstance(profile, str) and valid_statusline_profile(profile):
            return state_dir, profile
        return None

    def execute(self, request: RunRequest, runner: ProcessRunner, **kwargs: Any) -> RunResult:
        token = _OBSERVATION_CONTEXT.set(self._observation_target(request))
        try:
            return super().execute(request, runner, **kwargs)
        finally:
            _OBSERVATION_CONTEXT.reset(token)

    def build_command(self, request: RunRequest) -> list[str]:
        validate_option_operand(request.model, "model")
        validate_option_operand(request.resume_session_id, "session ID")
        if request.effort is not None:
            self.validate_model_selection(request.model, request.effort)
        binary = request.binary_path or self._find_binary() or self.binary_name
        pilot = _stream_json_pilot_enabled()
        argv = [binary, "-p", "--output-format", "stream-json" if pilot else "json"]
        if pilot:
            argv.append("--verbose")
        argv.extend(CLAUDE_ISOLATION_ARGS)
        if request.permission_scope in (PermissionScope.CHAT_ONLY, PermissionScope.READ_ONLY):
            argv.extend(["--permission-mode", "plan"])
        else:
            argv.extend(["--permission-mode", "acceptEdits"])
        if request.model not in (None, "default"):
            argv.extend(["--model", request.model])
        if request.effort is not None:
            argv.extend(["--effort", request.effort])
        if request.resume_session_id:
            argv.extend(["--resume", request.resume_session_id])
        argv.extend(["--", request.prompt])
        return argv

    def stdout_observer(self) -> BoundedJsonObserver:
        if not _stream_json_pilot_enabled():
            return BoundedJsonObserver("claude")
        target = _OBSERVATION_CONTEXT.get()
        return ClaudeStreamObserver(*target) if target is not None else ClaudeStreamObserver()

    def parse_output(self, proc: ProcessResult) -> RunResult:
        return parse_json_terminal(proc, self.name, observer_factory=self.stdout_observer)


_STATUSLINE_STATES = {
    claude_statusline.SOURCE: "measured",
    claude_statusline.STALE_SOURCE: "statusline_stale",
    f"{claude_statusline.SOURCE}:invalid": "statusline_invalid",
    f"{claude_statusline.SOURCE}:clock_skew": "statusline_invalid",
}


def claude_quota_diagnostic(snapshot: QuotaSnapshot) -> dict[str, Any]:
    """Classify a Claude quota snapshot for reporting.

    The result separates a settings refusal from an offline CLI and from a missing status-line
    measurement. It carries only a state label, whether the profile is an isolated auth profile,
    whether a fresh measured window exists, and the snapshot's own sanitized message. It never
    changes availability, routing or settings.
    """
    source = snapshot.source
    isolated = (snapshot.auth_profile not in (None, "default")
                or snapshot.error_message == CLAUDE_ISOLATED_SETTINGS_REFUSAL_MESSAGE)
    if source == "adapter_fault_isolated":
        message = snapshot.error_message or ""
        state = "settings_refused" if message.startswith(CLAUDE_SETTINGS_REFUSAL_PREFIX) else "probe_fault"
    elif source == "registry":
        state = "disabled"
    elif source == "discovery":
        if snapshot.availability == Availability.OFFLINE:
            state = "offline"
        elif snapshot.error_message == CLAUDE_PAID_API_MESSAGE:
            state = "paid_api"
        else:
            state = "auth_required"
    elif source == f"{claude_statusline.SOURCE}:missing":
        state = "statusline_missing" if claude_statusline.statusline_supported() else "statusline_unsupported"
    elif source == "scope_mismatch":
        state = "scope_mismatch"
    else:
        state = _STATUSLINE_STATES.get(source, "other")
    return {
        "state": state,
        "isolated_profile": isolated,
        "quota_known": state == "measured" and any(w.remaining_pct is not None for w in snapshot.windows),
        "message": snapshot.error_message,
    }


def _claude_quota_account(status: dict) -> tuple[str, str | None] | None:
    org_fields = (status.get("orgId"), status.get("organizationId"), status.get("organizationUuid"))
    organization = quota_identifier(*org_fields)
    user = quota_identifier(status.get("email"), status.get("emailAddress"), email=True)
    if organization:
        plans = [value for key in ("subscriptionType", "planTier") if (value := status.get(key)) is not None]
        team = bool(plans) and all(
            isinstance(plan, str) and plan.lower() in {"team", "team_standard", "team_premium", "enterprise"}
            for plan in plans
        )
        return "claude:org:" + quota_digest(organization), quota_digest(user) if team and user else None
    if user and all(value is None for value in org_fields):
        return "claude:user:" + quota_digest(user), None
    return None


def _config_directory_matches(directory: object, root: Path) -> bool:
    try:
        return isinstance(directory, str) and bool(directory) and Path(directory).resolve() == root.resolve()
    except (OSError, RuntimeError, ValueError):
        return False
