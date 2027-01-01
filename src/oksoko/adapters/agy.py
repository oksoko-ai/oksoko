"""Google Antigravity CLI adapter (`agy`)."""

from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from oksoko.adapters.base import (
    AdapterCapabilities,
    AdapterDiscovery,
    BaseAdapter,
    BoundedJsonObserver,
    ModelOption,
    RunRequest,
    RunResult,
    format_unsupported_effort_message,
    parse_json_terminal,
    prelaunch_denial_metadata,
    run_probe_cmd,
)
from oksoko.adapters.context import (
    NativeContext, ProviderContextError, quota_digest, quota_identifier, unique_provider_json,
)
from oksoko.billing import BillingEvidence
from oksoko.models import (
    AgentProfile, Availability, CapabilitySupport, ErrorKind, PermissionScope, QuotaSnapshot, QuotaWindow,
    parse_iso,
)
from oksoko.runner import ProcessResult
from oksoko.security import sanitize_persisted_text, validate_option_operand


@dataclass(frozen=True)
class UsageGroup:
    name: str
    description: str
    windows: tuple[QuotaWindow, ...]


@dataclass(frozen=True)
class AgyDiscovery(AdapterDiscovery):
    groups: tuple[UsageGroup, ...] = ()


_UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_CLAUDE_GPT_POOL = "Claude and GPT models"
_CLAUDE_GPT_MODEL = re.compile(r"^(?:claude|gpt)(?:[\W_]|\d|$)", re.IGNORECASE)
_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")


def _usage_quota_account(data: dict[str, Any]) -> tuple[str, str | None] | None:
    """Use explicit identity metadata only when included in the native usage response."""
    workspace_fields = (data.get("workspace_id"), data.get("organization_id"))
    workspace = quota_identifier(*workspace_fields)
    user = quota_identifier(data.get("user_id"))
    if workspace:
        return "agy:workspace:" + quota_digest(workspace), quota_digest(user) if user else None
    if all(value is None for value in workspace_fields) and (account := quota_identifier(data.get("account_id"))):
        return "agy:account:" + quota_digest(account), None
    return None


class AgyAdapter(BaseAdapter):
    name = "agy"
    binary_name = "agy"
    provider_name = "google"
    uses_native_context = True
    uses_live_model_catalog = True
    # agy has no config-directory variable; a named profile runs the CLI with HOME at its root.
    _config_root_env_key = "HOME"

    def __init__(self, *, config_root: Path | None = None, auth_profile: str = "default") -> None:
        if (config_root is None) != (auth_profile == "default"):
            raise ValueError("A named Antigravity auth profile needs its own config root")
        self.config_root = config_root
        self.auth_profile = auth_profile

    def default_profile(self) -> AgentProfile:
        if self.config_root is None:
            return super().default_profile()
        # Same shape as the registered named profile, so launch-time quota observations bind to it.
        return AgentProfile(profile_id=self.auth_profile, agent=self.name, provider=self.name,
                            auth_profile=self.auth_profile)

    def capabilities(self) -> AdapterCapabilities:
        supported = CapabilitySupport.SUPPORTED
        return AdapterCapabilities(
            headless_exec=supported, structured_json=supported, readonly_sandbox=CapabilitySupport.PARTIAL,
            workspace_isolation=supported, quota_telemetry=supported, reset_time_reporting=supported,
            file_editing=supported, director_capable=supported, worker_capable=supported,
            mcp_client=CapabilitySupport.PARTIAL,
        )

    def strip_env_keys(self, allow_paid_api_fallback: bool) -> tuple[str, ...]:
        return (
            "GEMINI_API_KEY",
            "GOOGLE_API_KEY",
            "GOOGLE_GEMINI_BASE_URL",
            "GOOGLE_APPLICATION_CREDENTIALS",
            "AGY_ADC_AUTH",
            "GOOGLE_GENAI_USE_VERTEXAI",
            "GOOGLE_CLOUD_PROJECT",
            # Explicit XDG roots would point a profile's CLI back at the default account's state;
            # without them the CLI derives them from the profile HOME. XDG_RUNTIME_DIR is kept.
            *(("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME")
              if self.config_root is not None else ()),
        )

    _TRANSIENT_PROBE_BACKOFF_SECONDS = 0.5
    _EXPLICIT_AUTH_ERROR_RE = re.compile(
        r"(?i)\b(?:not signed in|sign in|login required|unauthenticated|auth_required|invalid_grant|unauthorized|401|403)\b"
    )
    _TRANSIENT_ERROR_RE = re.compile(
        r"(?i)(?:timed?\s*out|connection\s+(?:reset|refused|aborted)|temporarily\s+unavailable|broken\s+pipe|econnreset|epipe|try\s+again)"
    )

    @classmethod
    def _is_transient_probe_failure(cls, rc: int, stdout: str, stderr: str) -> bool:
        """Allowlist strictly transient probe/IPC failures; never retry paid_api (rc=2), auth errors, spawn errors, or byte-limit failures."""
        if rc == -1:
            return stderr.startswith("Probe command timed out")
        if rc == 2:
            return False
        combined = f"{stdout}\n{stderr}"
        if cls._EXPLICIT_AUTH_ERROR_RE.search(combined):
            return False
        if "exceeded maximum byte limit" in combined.lower():
            return False
        if rc == 0 and not stdout.strip():
            return True
        return cls._TRANSIENT_ERROR_RE.search(combined) is not None

    @classmethod
    def _probe(cls, context: NativeContext, command: str) -> tuple[int, dict[str, Any]]:
        for attempt in range(2):
            rc, stdout, stderr = run_probe_cmd(
                [context.binary, "--output-format", "json", f"-p=/{command}"], context=context,
            )
            if rc == 0:
                try:
                    result = json.loads(stdout, object_pairs_hook=unique_provider_json)
                    if result["status"] == "SUCCESS" and result["command"]["name"] == command:
                        data = result["command"]["data"]
                        if isinstance(data, dict):
                            return rc, data
                except (ValueError, KeyError, TypeError, RecursionError):
                    pass
            if attempt == 0 and cls._is_transient_probe_failure(rc, stdout, stderr):
                context.verify()
                if cls._TRANSIENT_PROBE_BACKOFF_SECONDS > 0:
                    time.sleep(cls._TRANSIENT_PROBE_BACKOFF_SECONDS)
                continue
            return rc, {}
        return rc, {}

    def _catalog(self, context: NativeContext) -> tuple[tuple[str, str], ...]:
        """Return (model ID, display name) pairs from `agy models`; it lists the catalog without a model turn."""
        context.verify()
        rc, stdout, _ = run_probe_cmd([context.binary, "models"], timeout=30, context=context)
        context.verify()  # The listing must come from the context that was verified before it ran.
        pairs = []
        for line in stdout.splitlines() if rc == 0 else ():
            model_id, sep, display = line.partition("\t")
            model_id = model_id.strip()
            if sep and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", model_id) and display.strip():
                pairs.append((model_id, display.strip()))
        return tuple(pairs)

    @staticmethod
    def _groups(data: dict[str, Any]) -> tuple[UsageGroup, ...]:
        groups = data.get("groups")
        if not isinstance(groups, list):
            return ()
        parsed = {}
        for group in groups:
            if not isinstance(group, dict):
                return ()
            name, description, buckets = group.get("name"), group.get("description"), group.get("buckets")
            if not isinstance(name, str) or not name or name in parsed or not isinstance(buckets, list):
                return ()
            windows = []
            seen_windows = set()
            for bucket in buckets:
                if not isinstance(bucket, dict):
                    return ()
                window, disabled = bucket.get("window"), bucket.get("disabled", False)
                if type(disabled) is not bool:
                    return ()
                if disabled or window not in ("5h", "weekly"):
                    continue
                fraction, reset = bucket.get("remaining_fraction"), bucket.get("reset_time")
                if window in seen_windows or type(fraction) not in (int, float) or not 0 <= fraction <= 1:
                    return ()
                seen_windows.add(window)
                parsed_reset = parse_iso(reset)
                if reset == "0" or (type(reset) in (int, float) and reset == 0) or parsed_reset == _UNIX_EPOCH:
                    continue
                reset_at = reset if parsed_reset is not None else None
                windows.append(QuotaWindow(window, remaining_pct=fraction * 100, reset_at=reset_at))
            parsed[name] = UsageGroup(name, description if isinstance(description, str) else "",
                                      tuple(windows))
        return tuple(parsed.values())

    def discover(self) -> AdapterDiscovery:
        return self.discover_for(Path("/"))

    def discover_for(
        self, cwd: Path, *, project_root: Path | None = None,
        expected_state_roots: tuple[Path, Path, Path] | None = None,
    ) -> AdapterDiscovery:
        return self.discover_native(self.native_context(
            cwd, project_root=project_root, expected_state_roots=expected_state_roots,
        ))

    def discover_native(self, context: NativeContext | None) -> AdapterDiscovery:
        if context is None:
            return AgyDiscovery(self.name, False, None, None, False, None, self.capabilities(),
                                notes="agy CLI not found in PATH or ~/.local/bin")

        rc, version_text, _ = run_probe_cmd([context.binary, "--version"], context=context)
        version = version_text.splitlines()[0] if rc == 0 and version_text else None
        rc_usage, usage = self._probe(context, "usage")
        rc_credits, credits = self._probe(context, "credits")
        groups = self._groups(usage)
        balance = credits.get("remaining_credits")
        provenance = "agy /usage and /credits"
        diagnostic = None
        if rc_usage == 2 or rc_credits == 2:
            billing = BillingEvidence("paid_api", "Antigravity reports an API-key session", provenance)
            diagnostic = ("billing", "billing_denied")
        elif not groups or type(balance) not in (int, float) or not 0 <= balance < math.inf:
            billing = BillingEvidence(summary="Antigravity usage or credits could not be verified",
                                      provenance=provenance)
            diagnostic = ("usage_probe" if not groups else "credits_probe", "metadata_probe_failed")
        elif balance == 0:
            billing = BillingEvidence("subscription", "Antigravity reports zero credits", provenance)
        else:
            billing = BillingEvidence(
                summary="Antigravity reports a positive credit balance; profile acknowledgement required",
                provenance=provenance, account_evidence="agy-credit-balance", profile_only=True,
            ).for_context(context.account_context)

        context.verify()
        authenticated = billing.mode == "subscription" or billing.profile_only
        return AgyDiscovery(
            self.name, True, context.binary, version, authenticated,
            "Antigravity subscription" if authenticated else None, self.capabilities(),
            notes=billing.summary, healthy=version is not None, billing=billing,
            prelaunch_diagnostic=diagnostic, groups=groups,
            quota_account=_usage_quota_account(usage) if authenticated else None,
        )

    def model_catalog(self) -> tuple[ModelOption, ...]:
        return (
            ModelOption("gemini-4-neon", ("medium", "high"), quota_scope="Gemini Models"),
            ModelOption("gemini-4-neon-medium", quota_scope="Gemini Models"),
            ModelOption("gemini-4-neon-high", quota_scope="Gemini Models"),
            ModelOption("gemini-4-carbon", ("xhigh",), quota_scope="Gemini Models"),
            ModelOption("gemini-4-carbon-xhigh", quota_scope="Gemini Models"),
            ModelOption("gemini-pro-orchestrator-neon", quota_scope="Gemini Models"),
            ModelOption("gpt-5.4", quota_scope=_CLAUDE_GPT_POOL),
        )

    def live_model_catalog(self, context: NativeContext, discovery: AdapterDiscovery) -> tuple[ModelOption, ...] | None:
        if discovery.authenticated is not True or discovery.billing.mode == "paid_api":
            return None
        return tuple(
            ModelOption(model, quota_scope=_CLAUDE_GPT_POOL)
            if _CLAUDE_GPT_MODEL.match(model) or _CLAUDE_GPT_MODEL.match(display) else ModelOption(model)
            for model, display in self._catalog(context)
        ) or None

    def _validate_model_catalog_selection(
        self, model: str | None, effort: str | None, catalog: tuple[ModelOption, ...] | None = None,
    ) -> None:
        if effort is not None:
            options = self.model_catalog() if catalog is None else catalog
            supported_efforts = tuple(
                level for level in _EFFORT_LEVELS if bool(model) and any(
                    (option.id == f"{model}-{level}" and not option.efforts)
                    or (option.id == model and level in option.efforts)
                    for option in options
                )
            )
            if effort not in supported_efforts:
                raise ValueError(format_unsupported_effort_message(self.name, supported_efforts))
            return
        if catalog is not None:
            # Preserve the established base aliases when the CLI lists their effort-specific variants.
            listed = {option.id for option in catalog}
            if any(option.id == model and option.efforts and any(
                f"{model}-{level}" in listed for level in (*option.efforts, *_EFFORT_LEVELS)
            ) for option in self.model_catalog()):
                return
        super()._validate_model_catalog_selection(model, effort, catalog)

    def build_command(self, request: RunRequest) -> list[str]:
        if request.effort is not None:
            self._validate_model_catalog_selection(request.model, request.effort)
        return self._build_native_command(request)

    def _build_native_command(self, request: RunRequest) -> list[str]:
        validate_option_operand(request.model, "model")
        validate_option_operand(request.resume_session_id, "session ID")
        model = request.model
        if request.effort is not None:
            model = f"{model}-{request.effort}"
        binary = request.binary_path or self._find_binary()
        if not binary or not Path(binary).is_absolute():
            raise ProviderContextError("Antigravity executable is unavailable")
        if request.resume_session_id is not None:
            raise ProviderContextError("Antigravity native session resume is unavailable")
        argv = [
            binary, "--output-format", "json", "--print-timeout", f"{request.timeout_seconds}s",
            '--settings={"useG1Credits":false}', "--sandbox", "--mode",
        ]
        if request.permission_scope == PermissionScope.WORKSPACE_WRITE:
            argv.extend(["accept-edits", "--disable-slash-commands"])
        else:
            if request.prompt.lstrip().startswith("/"):
                raise ProviderContextError("Antigravity read-only prompts cannot begin with a slash command")
            argv.append("plan")
        if model not in (None, "default"):
            argv.extend(["--model", model])
        argv.append(f"-p={request.prompt}")
        return argv

    def execute(self, request: RunRequest, *args, **kwargs) -> RunResult:
        if request.resume_session_id is not None:
            return RunResult(self.name, False, "", ErrorKind.PROCESS_ERROR,
                             "Antigravity native session resume is unavailable",
                             returncode=-1, raw_metadata={"admission_denied": True})
        if (request.isolated_worktree is None
                or not request.working_dir.resolve().is_relative_to(request.isolated_worktree.resolve())):
            return RunResult(self.name, False, "", ErrorKind.AUTH_REQUIRED, "Antigravity requires an isolated worktree",
                             returncode=-1,
                             raw_metadata=prelaunch_denial_metadata("isolation", "isolation_required"))
        if request.permission_scope != PermissionScope.WORKSPACE_WRITE and request.prompt.lstrip().startswith("/"):
            return RunResult(self.name, False, "", ErrorKind.PROCESS_ERROR,
                             "Antigravity read-only prompts cannot begin with a slash command",
                             returncode=-1, raw_metadata={"admission_denied": True})
        return super().execute(request, *args, **kwargs)

    def _snapshot(
        self, groups: tuple[UsageGroup, ...], model: str | None, profile: AgentProfile,
        catalog: Callable[[], tuple[tuple[str, str], ...]] | None = None,
        *,
        quota_account: tuple[str, str | None] | None = None,
    ) -> QuotaSnapshot:
        # The CLI lists names after the description's label. Compare complete names.
        def normalize(value: str) -> str:
            return re.sub(r"[\W_]+", " ", value.casefold()).strip()

        matches = []
        claude_gpt = False
        if model and model != "default" and (key := normalize(model)):
            # `agy models` IDs carry an effort suffix (gemini-4-neon-medium); groups list base names.
            keys = {key, re.sub(r" (?:low|medium|high|xhigh|max)$", "", key)}

            def listed(group: UsageGroup) -> set[str]:
                return {normalize(name) for name in re.split(r"[,\n]", group.description.split(":", 1)[-1])}

            matches = [group for group in groups if keys & listed(group)]
            if not matches and catalog is not None:
                # Catalog display names match the group listing
                # (gemini-pro-orchestrator-neon -> "Orchestrator (Neon)"). Loaded only when needed.
                for model_id, display in catalog():
                    if model_id == model:
                        keys.add(normalize(re.sub(r"\s*\((?:low|medium|high|xhigh|max)\)$", "", display,
                                                  flags=re.IGNORECASE)))
                matches = [group for group in groups if keys & listed(group)]
            claude_gpt = any(_CLAUDE_GPT_MODEL.match(name) for name in keys)
            if not matches and claude_gpt:
                matches = [group for group in groups if group.name.casefold() == _CLAUDE_GPT_POOL.casefold()]
        if not matches and (not model or model == "default"):
            capacities = []
            for group in groups:
                remaining = min((w.remaining_pct for w in group.windows if w.remaining_pct is not None), default=None)
                if remaining is not None:
                    capacities.append((remaining, group))
            if capacities:
                matches = [min(capacities, key=lambda item: item[0])[1]]
        known = len(matches) == 1
        group = matches[0] if known else None
        if group is None and not claude_gpt:
            group = next(
                (group for group in groups if group.name.casefold() == "gemini models"),
                groups[0] if groups else None,
            )

        def pool_id(usage_group: UsageGroup) -> str:
            return f"agy:{profile.auth_profile}:{sanitize_persisted_text(usage_group.name, 200)}"

        pool = pool_id(group) if group else profile.effective_quota_pool
        if group is None and claude_gpt:
            pool = f"agy:{profile.auth_profile}:{_CLAUDE_GPT_POOL}"
        windows = group.windows if group else ()
        now = datetime.now(timezone.utc)
        zeros = [w for w in windows if w.remaining_pct == 0] if known else []
        resets = [reset for w in zeros if (reset := parse_iso(w.reset_at)) is not None and reset > now]
        retry = math.ceil((max(resets) - now).total_seconds()) if len(resets) == len(zeros) and resets else None
        account_scope, seat_scope = quota_account or ("default", None)
        return QuotaSnapshot(
            self.name, Availability.EXHAUSTED if zeros else Availability.AVAILABLE if known and windows
            else Availability.UNKNOWN,
            source="agy /usage", confidence="high" if known and windows else "unknown",
            model_scope=model or profile.model,
            quota_pool=pool,
            auth_profile=profile.auth_profile, quota_model=self.quota_model,
            account_scope=account_scope, seat_scope=seat_scope,
            windows=windows if known else (), retry_after_seconds=retry,
            model_pools={pool_id(g): g.windows for g in groups},
        )

    def check_native_launch(
        self, request: RunRequest, discovery: AdapterDiscovery, *, context: NativeContext | None = None,
    ) -> RunResult | None:
        if not isinstance(discovery, AgyDiscovery) or discovery.authenticated is not True:
            diagnostic = discovery.prelaunch_diagnostic or ("metadata_discovery", "metadata_probe_failed")
            return RunResult(self.name, False, "", ErrorKind.AUTH_REQUIRED, discovery.billing.summary,
                             returncode=-1, raw_metadata=prelaunch_denial_metadata(*diagnostic))
        try:
            profile = self.default_profile()
            snapshot = self._snapshot(
                discovery.groups,
                f"{request.model}-{request.effort}" if request.effort else request.model,
                profile,
                (lambda: self._catalog(context)) if context is not None else None,
                quota_account=discovery.quota_account,
            )
            if request.effort:
                snapshot = replace(snapshot, model_scope=request.model or profile.model)
        except ProviderContextError as exc:
            # The catalog probe re-verifies the context; a change since discovery denies the launch.
            return RunResult(self.name, False, "", ErrorKind.AUTH_REQUIRED, str(exc), returncode=-1,
                             raw_metadata=prelaunch_denial_metadata("model_catalog", "provider_context_changed"))
        if request.quota_check:
            request.quota_check(snapshot)
        if snapshot.availability == Availability.EXHAUSTED:
            return RunResult(self.name, False, "", ErrorKind.QUOTA_EXHAUSTED,
                             "Antigravity quota is exhausted for the requested model group", returncode=-1,
                             retry_after_seconds=snapshot.retry_after_seconds, raw_metadata={"admission_denied": True})
        return None

    def probe_quota(self) -> QuotaSnapshot:
        return self.probe_quota_for()

    def probe_quota_for(
        self, *, expected_state_roots: tuple[Path, Path, Path] | None = None,
        profile: AgentProfile | None = None,
    ) -> QuotaSnapshot:
        profile = profile or self.default_profile()
        context = self.native_context(Path("/"), expected_state_roots=expected_state_roots)
        if context is None:
            return QuotaSnapshot(self.name, Availability.OFFLINE, source="agy /usage", confidence="high",
                                 model_scope=profile.model)
        rc, data = self._probe(context, "usage")
        groups = self._groups(data) if rc == 0 else ()
        context.verify()
        if not groups:
            return QuotaSnapshot(self.name, Availability.AUTH_REQUIRED, source="agy /usage",
                                 model_scope=profile.model,
                                 error_message="Antigravity usage could not be verified")
        return self._snapshot(groups, profile.model, profile, lambda: self._catalog(context),
                              quota_account=_usage_quota_account(data))

    def stdout_observer(self) -> BoundedJsonObserver:
        return BoundedJsonObserver("agy")

    def parse_output(self, proc: ProcessResult) -> RunResult:
        result = parse_json_terminal(proc, self.name)
        if result.error_kind in (ErrorKind.CANCELED, ErrorKind.TIMEOUT):
            return result
        reason = result.raw_metadata.get("finished_reason")
        error = result.error_kind
        if reason == "print_timeout":
            error = ErrorKind.TIMEOUT
        elif reason == "interrupted":
            error = ErrorKind.CANCELED
        elif not result.ok and re.search(
            r"billing[ _-]+(?:denied|required|disabled)|credits?[ _-]+(?:required|disabled)|insufficient[ _-]+credits",
            f"{proc.stdout_validation[1] if proc.stdout_validation else proc.stdout}\n{proc.stderr}", re.IGNORECASE,
        ):
            return replace(result, ok=False, error_kind=ErrorKind.AUTH_REQUIRED,
                           raw_metadata={**result.raw_metadata, "billing_denied": True})
        if error == result.error_kind:
            return result
        return replace(result, ok=False, error_kind=error,
                       error_message=result.error_message or f"Antigravity finished with {reason}")
