"""Claude Code CLI adapter (`claude`)."""

from __future__ import annotations

import codecs
import json
import os
import re
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from typing import Any

from oksoko.client_evidence import action_labels
from oksoko.adapters.base import (
    AdapterCapabilities,
    AdapterDiscovery,
    BaseAdapter,
    BoundedJsonObserver,
    ModelOption,
    RunRequest,
    RunResult,
    TerminalDiagnostic,
    classify_structured_error,
    extract_retry_after_seconds,
    parse_json_terminal,
    run_bounded_json,
    run_probe_cmd,
    without_records,
)
from oksoko.adapters.claude_reads import ClaudeReadCollector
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
from oksoko.runner import JsonTerminalOutput, ProcessResult, ProcessRunner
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
CLAUDE_PROBE_UNCLEAR_MESSAGE = "Claude sign-in status could not be checked; quota stays unknown."
CLAUDE_PAID_API_MESSAGE = "Claude uses paid API billing; subscription quota is not measured and stays unknown."
_OBSERVATION_CONTEXT: ContextVar[tuple[Path, str] | None] = ContextVar(
    "oksoko_claude_stream_observation", default=None,
)
_SOURCE_CONTEXT: ContextVar[tuple[tuple[str, ...], tuple[Path, ...]] | None] = ContextVar(
    "oksoko_claude_source_receipts", default=None,
)


def _stream_json_pilot_enabled() -> bool:
    return os.environ.get(_STREAM_JSON_PILOT_ENV) == "1"


def _probe_cwd() -> Path:
    return Path.home() if os.name == "nt" else Path("/")


# Match a complete diagnostic. An answer merely discussing limits is still result evidence.
_LIMIT = r"(?:(?:individual |monthly )?spend(?:ing)? |usage |rate |session |weekly |5-hour |Claude(?: Code)? )limit"
_NATIVE_QUOTA = re.compile(
    r"(?:(?:API )?Error[: ]+)?(?:429[: ]+)?"
    rf"(?:(?:you(?:['’]ve| have)? (?:hit|reached|exceeded) (?:your |the |an )?(?:{_LIMIT}|limit))"
    rf"|(?:your )?{_LIMIT} (?:has been |was )?(?:reached|exceeded|exhausted)"
    rf"|(?:your )?{_LIMIT}(?=\s*[.·—-]?\s*resets?\b)"
    r"|rate limit exceeded, usage limit reached|too many requests|quota (?:exceeded|exhausted|reached)"
    r"|rate[_ ]limit(?:_error)?|429)"
    r"(?:[. ·,—-]+(?:it (?:will )?|(?:your |the )?limit )?resets? (?:at |in |on )?"
    r"(?:[a-z]{3,9} \d{1,2}(?:,? (?:at )?)?)?\d[\d: ,./-]*(?:am|pm|hours?|minutes?|days?|h|m)?"
    r"(?: \([\w/+.-]+\))?"
    r"|[. ,]+retry[- ]after[: ]+\d+(?: ?(?:s|sec(?:onds?)?|m|min(?:utes?)?|h|hours?))?)?[.!]?",
    re.IGNORECASE,
)
# Claude Code builds this notice from a fixed headline and optional " · " hints:
# a reset time, how to raise the limit, and "progress saved".
_LIMIT_NOTICE = re.compile(
    r"(?:you['’]ve (?:hit|reached) your "
    r"(?:(?:org['’]s )?(?:individual |monthly )?(?:spend |usage )?|session |weekly |usage credit "
    r"|(?:Opus|Sonnet|Haiku|Fable)(?: \d+(?:\.\d+)?)? )limit"
    r"|you['’]re out of usage credits|your org is out of usage)"
    r"(?:\.? (?:Run /usage-credits|/model|Switch to another model)\b[^\r\n]{0,160})?"
    r"(?: · [^·\r\n]{1,160}){0,3}\.?",
    re.IGNORECASE,
)
_AUTH = re.compile(
    r"\b(?:auth[_ ]error|auth_required|authentication[_ ](?:error|failed|required)|not_logged_in|"
    r"invalid_api_key|invalid token|permission_error|oauth token expired)\b", re.I,
)
_SIGNED_OUT_TEXT = re.compile(
    r"\b(?:not logged in|not authenticated|logged out|please (?:log ?in|sign in)|run /login)\b", re.I,
)
_POLICY = re.compile(
    r"\b(?:(?:safety|content|usage)[_ ]policy|policy[_ ](?:refusal|violation|error)|"
    r"safety[_ ](?:refusal|violation|filter|error)|refusal)\b", re.I,
)


def _claude_error(message: str) -> ErrorKind:
    kind = classify_structured_error(message)
    if kind == ErrorKind.POLICY_REFUSAL or _POLICY.search(message):
        return ErrorKind.POLICY_REFUSAL
    if kind == ErrorKind.AUTH_REQUIRED or _AUTH.search(message):
        return ErrorKind.AUTH_REQUIRED
    text = message.strip()
    if len(message) <= 4096 and (_NATIVE_QUOTA.fullmatch(text) or _LIMIT_NOTICE.fullmatch(text)):
        return ErrorKind.QUOTA_EXHAUSTED
    return ErrorKind.NETWORK_ERROR if kind == ErrorKind.NETWORK_ERROR else ErrorKind.PROCESS_ERROR


def _claude_diagnostic(
    proc: ProcessResult, terminal_error: str | None, metadata: dict[str, Any],
) -> TerminalDiagnostic:
    stderr = proc.stderr.strip()
    # A warning containing an incidental HTTP number is weaker than a terminal error.
    warning = stderr.lower().startswith("warning:")
    if warning:
        stderr = re.sub(r"\b(?:401|403)\b", "", stderr)
    stderr_kind = _claude_error(stderr)
    if terminal_error:
        if "classification_evidence" in metadata:
            kind = ErrorKind(terminal_error)
        else:
            kind = _claude_error(terminal_error)
        retry = metadata.pop("retry_after_seconds", None)
        if kind == ErrorKind.QUOTA_EXHAUSTED and retry is None:
            retry = extract_retry_after_seconds(stderr) or proc.stderr_retry_after_seconds
    else:
        # A nonzero exit can have only a CLI diagnostic.
        notice = "" if proc.stdout_truncated else without_records(proc.stdout)
        message = notice or stderr if warning else stderr or notice
        if not message and proc.stderr_error_kind is not None:
            # The capacity check deliberately discards both raw streams.
            return TerminalDiagnostic(proc.stderr_error_kind, proc.stderr_retry_after_seconds, proc.stderr_refresh_failed)
        kind = _claude_error(message)
        if stderr.startswith("{"):
            # Only explicit error envelopes count. Never infer quota from passive events.
            observer = _ClaudeJsonObserver()
            observer.feed(message)
            _, diagnostic = observer.result()
            kind = ErrorKind(diagnostic) if diagnostic else ErrorKind.PROCESS_ERROR
        retry = extract_retry_after_seconds(message)
        if kind == ErrorKind.QUOTA_EXHAUSTED:
            metadata["classification_evidence"] = "stdout" if message == notice else "stderr"

    if ErrorKind.POLICY_REFUSAL in (stderr_kind, proc.stderr_error_kind):
        return TerminalDiagnostic(ErrorKind.POLICY_REFUSAL)
    if kind != ErrorKind.POLICY_REFUSAL and (
        stderr_kind == ErrorKind.AUTH_REQUIRED or (not warning and proc.stderr_error_kind == ErrorKind.AUTH_REQUIRED)
    ):
        return TerminalDiagnostic(ErrorKind.AUTH_REQUIRED, refresh_failed=proc.stderr_refresh_failed)
    return TerminalDiagnostic(kind, retry if kind == ErrorKind.QUOTA_EXHAUSTED else None)


def _is_terminal(record: dict[str, Any]) -> bool:
    """Tell whether a record ends the run. Claude can print an error without a type."""
    kind = record.get("type")
    return kind in ("result", "error") or not kind and "error" in record


class _ClaudeJsonObserver(BoundedJsonObserver):
    def __init__(self) -> None:
        super().__init__("claude")

    @classmethod
    def _decode_object(cls, raw: bytes) -> dict[str, Any]:
        # JSON refuses a leading byte order mark, which would hide even a terminal error record.
        return super()._decode_object(raw.removeprefix(codecs.BOM_UTF8))

    def _parse_object(self, parsed: dict[str, Any]) -> tuple[bool, str | None]:
        if not _is_terminal(parsed):
            return False, None
        if parsed.get("type") != "result":
            parsed = {**parsed, "type": "result", "is_error": True, "modelUsage": None}
        completed, error = super()._parse_object(parsed)
        if error is None:
            return completed, None

        # Claude can put the rejection in result even with subtype=success and a separate code.
        # Keep only the fact that a distinct answer existed, never the failed payload.
        text = parsed.get("result")
        text = text.strip() if isinstance(text, str) else ""
        errors = parsed.get("errors")
        fields = [parsed.get("error"), *(errors[:8] if isinstance(errors, list) else [errors])]
        messages = [self._error_text(field) for field in fields]
        if isinstance(parsed.get("message"), str):
            messages.append(parsed["message"])
        messages.extend(field["message"] for field in fields
                        if isinstance(field, dict) and isinstance(field.get("message"), str))
        codes = [field.get(key) for field in fields if isinstance(field, dict) for key in ("type", "code")]
        codes.extend(field for field in fields if isinstance(field, str))
        codes.append(parsed.get("api_error_status"))
        structured = any(code in ("rate_limit", "rate_limit_error", 429) for code in codes)
        text_kind = _claude_error(text)
        kinds = {_claude_error(message) for message in messages}
        kinds.add(text_kind)
        if "\n" in text and _claude_error(text.rsplit("\n", 1)[-1]) == ErrorKind.QUOTA_EXHAUSTED:
            kinds.add(ErrorKind.QUOTA_EXHAUSTED)
        if ErrorKind.POLICY_REFUSAL in kinds:
            kind = ErrorKind.POLICY_REFUSAL
        elif ErrorKind.AUTH_REQUIRED in kinds:
            kind = ErrorKind.AUTH_REQUIRED
        elif parsed.get("is_error") is False:
            kind = ErrorKind.PROCESS_ERROR  # Contradictory success and failure markers.
        elif structured or ErrorKind.QUOTA_EXHAUSTED in kinds:
            kind = ErrorKind.QUOTA_EXHAUSTED
        else:
            kind = _claude_error(error)
        evidence = "error_code" if structured and kind == ErrorKind.QUOTA_EXHAUSTED else "terminal_error"
        metadata: dict[str, Any] = {"classification_evidence": evidence}
        if text and text_kind != ErrorKind.QUOTA_EXHAUSTED and kind == ErrorKind.QUOTA_EXHAUSTED:
            metadata["result_produced"] = True
        if kind == ErrorKind.QUOTA_EXHAUSTED and (retry := extract_retry_after_seconds(error)) is not None:
            metadata["retry_after_seconds"] = retry
        self._output = JsonTerminalOutput("", None, metadata)
        return False, kind.value if error.strip() or text or any(messages) else ""


class ClaudeStreamObserver(_ClaudeJsonObserver):
    """Extract the terminal result and passive quota signals from Claude JSON/JSONL output."""

    def __init__(self, state_dir: Path | None = None, profile: str | None = None) -> None:
        super().__init__()
        self._state_dir = state_dir
        self._profile = profile
        self._accumulator = RateLimitAccumulator()
        self._recorded = False
        self._incomplete_result = False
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
        if _is_terminal(single):
            return self._parse_object(single)
        self._output = None
        return False, None

    def _parse_stream(self, raw: bytes) -> tuple[bool, str | None]:
        outcome: tuple[bool, str | None] = (False, None)
        saw_result = False
        unreadable_record = False
        for line in raw.splitlines():
            if not line.strip():
                continue
            try:
                event = self._decode_object(line)
            except (ValueError, RecursionError):
                unreadable_record |= line.removeprefix(codecs.BOM_UTF8).lstrip().startswith(b"{")
                continue
            if _is_terminal(event):
                saw_result = True
                try:
                    previous = self._output
                    outcome = self._parse_object(event)
                    if previous and self._output:
                        if previous.text.strip() or previous.metadata.get("result_produced"):
                            self._output.metadata["result_produced"] = True
                        if previous.metadata.get("denied_actions_unreadable") is True:
                            self._output.metadata["denied_actions_unreadable"] = True
                        if previous.metadata.get("tool_denied") is True:
                            self._output.metadata["tool_denied"] = True
                            self._output.metadata["denied_action_names"] = action_labels([
                                *previous.metadata.get("denied_action_names", []),
                                *self._output.metadata.get("denied_action_names", []),
                            ])
                except (ValueError, RecursionError):
                    outcome = (False, None)
                if not outcome[0]:
                    self._incomplete_result = True
        if not saw_result:
            self._output = None
        elif unreadable_record and self._output:
            for key in ("model", "models", "model_source"):
                self._output.metadata.pop(key, None)
        return outcome


class ClaudeSourceObserver(ClaudeStreamObserver):
    """Collect source-read receipts from complete stream records without retaining the transcript.

    ProcessRunner feeds one record at a time. File contents pass through here, so only terminal
    and quota records reach the bounded buffer of the parent class. For oversized records the
    runner sends only a prefix, which can rule out a lost terminal result.
    """

    line_oriented = True

    def __init__(
        self, reads: ClaudeReadCollector, state_dir: Path | None = None, profile: str | None = None,
    ) -> None:
        super().__init__(state_dir, profile)
        self._reads = reads
        self._terminal = False
        self._sessions: set[object] = set()
        self._completed = False

    def feed_long_record(self, prefix: bytes) -> None:
        self._reads.interrupt()
        self._check_lost_result(prefix)

    def _check_lost_result(self, prefix: bytes) -> None:
        # Only a leading type can identify a nonterminal record without parsing its missing tail.
        match = re.match(rb'\s*\{\s*"type"\s*:\s*"([^"\\]+)"', prefix.removeprefix(codecs.BOM_UTF8))
        if not match or match[1] in (b"result", b"error"):
            self._incomplete_result = True

    def feed(self, chunk: bytes | str | None) -> None:
        if chunk is None:
            self._reads.interrupt()
            return
        raw = chunk.encode("utf-8", errors="replace") if isinstance(chunk, str) else chunk
        for record in raw.split(b"\n"):
            if not record.strip():
                continue
            try:
                event = self._decode_object(record)
            except (ValueError, RecursionError):
                # Each message has an "id", also if escapes hide its letters. A plain notice has none.
                self._reads.interrupt(record.count(b'"id"') + record.count(b"\\u"))
                if record.removeprefix(codecs.BOM_UTF8).lstrip().startswith(b"{"):
                    self._check_lost_result(record)
                continue
            terminal = _is_terminal(event)
            if terminal or event.get("type") == "rate_limit_event":
                if terminal:
                    self._terminal = True
                    session = event.get("session_id")
                    self._sessions.add(session if isinstance(session, str) else None)
                super().feed(record + b"\n")
            elif not self._terminal:
                self._reads.feed(event)

    def result(self) -> tuple[bool, str | None]:
        outcome = super().result()
        self._completed = outcome == (True, None) and not self._incomplete_result
        return outcome

    def output_summary(self, max_bytes: int) -> JsonTerminalOutput | None:
        summary = super().output_summary(max_bytes)
        if summary is None:
            return None
        if self._incomplete_result or len(self._sessions) != 1:
            return replace(summary, metadata={key: value for key, value in summary.metadata.items()
                                              if key not in ("model", "models", "model_source")})
        if not self._completed:
            return summary
        (session,) = self._sessions
        reads = self._reads.receipts(session)
        return replace(summary, metadata={**summary.metadata, "source_reads": reads}) if reads else summary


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
    supports_source_read_receipt = True
    source_receipt_min_version = (2, 1, 332)
    source_reads_normalize_text = True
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

    def native_version(self, context: NativeContext, *, cwd: Path | None = None) -> str | None:
        return super().native_version(context, cwd=cwd or _probe_cwd())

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
        version = self.native_version(context)

        authenticated, auth_method, notes, billing, quota_account, unclear = self._probe_auth_status(
            binary, context, probe_cwd,
        )
        if unclear:
            # One immediate read-only repeat is allowed when the probe is unclear.
            authenticated, auth_method, notes, billing, quota_account, _ = self._probe_auth_status(
                binary, context, probe_cwd,
            )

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

    def _probe_auth_status(
        self, binary: str, context: NativeContext, probe_cwd: Path,
    ) -> tuple[bool | None, str | None, str, BillingEvidence, tuple[str, str | None] | None, bool]:
        rc_a, out_a, err_a = run_probe_cmd(
            [binary, "auth", "status"], context=context, cwd=probe_cwd,
        )
        billing = BillingEvidence(provenance="claude auth status")
        out_text = (out_a or "").strip()
        err_text = (err_a or "").strip()

        if out_text:
            try:
                data = json.loads(out_text, object_pairs_hook=unique_provider_json)
            except (ValueError, RecursionError):
                data = None
            if isinstance(data, dict):
                if (self.config_root is not None and "configDirectory" in data
                        and not _config_directory_matches(data["configDirectory"], self.config_root)):
                    return (
                        False, None, "Claude config directory does not match the bound auth profile",
                        billing, None, False,
                    )
                logged_in = data.get("loggedIn")
                if logged_in is False:
                    return False, None, "Not logged in", billing, None, False
                if rc_a == 0 and logged_in is True:
                    billing = claude_billing(data)
                    quota_account = _claude_quota_account(data) if billing.mode == "subscription" else None
                    method = data.get("authMethod") or "unknown"
                    tier = data.get("planTier") or data.get("subscriptionType") or ""
                    auth_method = f"{method} ({tier})" if tier else str(method)
                    return True, auth_method, "", billing, quota_account, False
                return None, None, "Claude auth status could not be checked", billing, None, True
            if rc_a == 0:
                return None, None, "Could not parse `claude auth status` JSON; sign-in status could not be checked", billing, None, True

        combined = f"{err_text}\n{out_text}".strip()
        if rc_a != 0 and _SIGNED_OUT_TEXT.search(combined):
            return False, None, "Not logged in", billing, None, False
        if "timed out" in err_text.lower():
            return None, None, "Claude auth status timed out and could not be checked", billing, None, True
        return None, None, "Claude auth status could not be checked", billing, None, True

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
            elif discovery.authenticated is None:
                availability, message = Availability.AUTH_REQUIRED, CLAUDE_PROBE_UNCLEAR_MESSAGE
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
            diagnose_failure=_claude_diagnostic,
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
        source_token = _SOURCE_CONTEXT.set(self._source_target(request))
        try:
            return super().execute(request, runner, **kwargs)
        finally:
            _SOURCE_CONTEXT.reset(source_token)
            _OBSERVATION_CONTEXT.reset(token)

    @staticmethod
    def _source_target(request: RunRequest) -> tuple[tuple[str, ...], tuple[Path, ...]] | None:
        if not request.source_receipts:
            return None
        # The CLI reports absolute paths below its own, resolved working directory.
        names, root = tuple(request.source_receipts), request.working_dir.absolute()
        try:
            return names, (root, root.resolve())
        except (OSError, RuntimeError):
            return names, (root,)

    def build_command(self, request: RunRequest) -> list[str]:
        validate_option_operand(request.model, "model")
        validate_option_operand(request.resume_session_id, "session ID")
        if request.effort is not None:
            self.validate_model_selection(request.model, request.effort)
        binary = request.binary_path or self._find_binary() or self.binary_name
        stream = _stream_json_pilot_enabled() or bool(request.source_receipts)
        argv = [binary, "-p", "--output-format", "stream-json" if stream else "json"]
        if stream:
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
        pilot, sources = _stream_json_pilot_enabled(), _SOURCE_CONTEXT.get()
        # Quota observations stay part of the pilot. A source review alone records none.
        target = (_OBSERVATION_CONTEXT.get() or ()) if pilot else ()
        if sources is not None:
            return ClaudeSourceObserver(ClaudeReadCollector(*sources), *target)
        return ClaudeStreamObserver(*target) if pilot else _ClaudeJsonObserver()

    def parse_output(self, proc: ProcessResult) -> RunResult:
        result = parse_json_terminal(
            proc, self.name, observer_factory=self.stdout_observer, diagnose_failure=_claude_diagnostic,
        )
        if result.error_kind == ErrorKind.QUOTA_EXHAUSTED:
            evidence = {key: result.raw_metadata[key] for key in ("classification_evidence", "result_produced",
                        "tool_denied", "denied_action_names", "denied_actions_unreadable",
                        "model", "models", "model_source") if key in result.raw_metadata}
            if result.output_text.strip():
                evidence["result_produced"] = True
            return replace(result, output_text="", provider_session_id=None, raw_metadata=evidence)
        if not result.ok and "source_reads" in result.raw_metadata:
            return replace(result, raw_metadata={
                key: value for key, value in result.raw_metadata.items() if key != "source_reads"
            })
        return result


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
        elif snapshot.error_message == CLAUDE_PROBE_UNCLEAR_MESSAGE:
            state = "probe_unclear"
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
