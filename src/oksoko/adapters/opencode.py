"""Fixture-first, explicitly selected OpenCode CLI adapter (`opencode`)."""

from __future__ import annotations

import hashlib
import io
import os
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from oksoko.adapters.base import (
    AdapterCapabilities,
    AdapterDiscovery,
    AdapterManifest,
    BaseAdapter,
    BoundedJsonObserver,
    RunRequest,
    RunResult,
    parse_json_terminal,
    prelaunch_denial_metadata,
    reported_usage_tokens,
)
from oksoko.billing import BillingEvidence
from oksoko.models import Availability, CapabilitySupport, ErrorKind, PermissionScope, QuotaModelType, QuotaSnapshot
from oksoko.runner import JsonTerminalOutput, ProcessResult, build_sanitized_env
from oksoko.security import redact_secrets, validate_option_operand


_API_KEY_ENV = re.compile(
    r"^(?:OPENCODE|OPENAI|ANTHROPIC|GEMINI|GOOGLE|OPENROUTER|DEEPSEEK|XAI|GROK|MOONSHOT|KIMI|QWEN)(?:_.*)?_API_?KEY(?:_.*)?$",
    re.IGNORECASE,
)
_MANAGED_ENV = frozenset({"OKSOKO_MANAGED_ROLE", "OKSOKO_MANAGED_PROJECT_ID", "OKSOKO_MANAGED_SESSION_ID"})
_MODEL_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_SESSION_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


class OpenCodeStreamObserver(BoundedJsonObserver):
    """Read OpenCode's JSONL stream or a standalone result within the JSON capture limit."""

    def __init__(self) -> None:
        super().__init__("opencode")

    def _parse_output(self, raw: bytes) -> tuple[bool, str | None]:
        try:
            event = self._decode_object(raw)
        except (ValueError, RecursionError):
            try:
                return self._read_events(self._decode_object(line) for line in io.BytesIO(raw) if line.strip())
            except (ValueError, RecursionError):
                return False, None
        return self._read_events((event,))

    def _read_events(self, events: Iterable[dict[str, Any]]) -> tuple[bool, str | None]:
        text_parts: list[str] = []
        final_text = None
        session_id = None
        metadata: dict[str, Any] = {}
        for event in events:
            kind = event.get("type")
            part = event.get("part")
            candidate = event.get("sessionID") or event.get("session_id")
            if isinstance(candidate, str) and _SESSION_PATTERN.fullmatch(candidate):
                session_id = candidate if redact_secrets(candidate) == candidate else None
            subtype = event.get("subtype", "success")
            if (kind == "error" or event.get("is_error") is True
                    or (isinstance(subtype, str) and (subtype == "error" or subtype.startswith("error_")))):
                return False, self._event_error(event)

            if kind == "result" or (kind is None and isinstance(event.get("result"), str)):
                if subtype not in ("success", "completed", "ok") or event.get("is_error", False) is not False:
                    return False, None
                value = event.get("result")
                if not isinstance(value, str):
                    value = event.get("text")
                if isinstance(value, str):
                    final_text = value
                if (tokens := reported_usage_tokens(event.get("usage"))) is not None:
                    metadata["usage_tokens"] = tokens
            elif kind in ("text", "part"):
                if isinstance(part, dict) and part.get("type") == "text":
                    value = part.get("text")
                else:
                    value = event.get("text") if kind == "text" and part is None else None
                if isinstance(value, str) and value:
                    text_parts.append(value)

        if final_text is None and not text_parts:
            return False, None
        text = final_text if final_text is not None else "".join(text_parts)
        self._output = JsonTerminalOutput(redact_secrets(text), session_id, metadata)
        return True, None

    @staticmethod
    def _event_error(event: dict[str, Any]) -> str:
        error = event.get("error")
        details = error.get("data") if isinstance(error, dict) else None
        errors = event.get("errors")
        values = [event.get("message"), details, error, *(errors[:8] if isinstance(errors, list) else [errors])]
        messages = []
        for value in values:
            if isinstance(value, str):
                messages.append(value)
            elif isinstance(value, dict):
                messages.extend(str(value[key]) for key in ("code", "statusCode", "message", "type")
                                if type(value.get(key)) in (int, str))
        fallback = event.get("result") or event.get("text")
        message = " ".join(messages).strip() or (fallback if isinstance(fallback, str) else "")
        return redact_secrets(message)[:4096]


@dataclass(frozen=True)
class OpenCodeAccess:
    """Normalized status from a trusted host probe for the exact OpenCode CLI session being launched."""

    authenticated: bool | None = None
    billing_mode: str = "unknown"
    overage_enabled: bool | None = None
    account_id: str | None = None
    version: str | None = None
    active_model: str | None = None


class _LaunchDenied(Exception):
    pass


class OpenCodeAdapter(BaseAdapter):
    name = "opencode"
    binary_name = "opencode"
    provider_name = "opencode"
    adapter_version = "0.5.5"
    explicit_dispatch_only = True
    quota_model = QuotaModelType.UNKNOWN

    def __init__(
        self,
        *,
        access_probe: Callable[[str, Path, Mapping[str, str]], OpenCodeAccess | None] | None = None,
    ) -> None:
        # Stock adapter fails closed until an explicit trusted session/billing probe verifies
        # free, local, or included subscription access with overage disabled.
        self._access_probe = access_probe

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            headless_exec=CapabilitySupport.SUPPORTED,
            structured_json=CapabilitySupport.SUPPORTED,
            readonly_sandbox=CapabilitySupport.PARTIAL,
        )

    def manifest(self) -> AdapterManifest:
        return replace(super().manifest(), declared_permissions=("subprocess", "workspace_read", "network"))

    def discover(self) -> AdapterDiscovery:
        return self.discover_for(Path.home())

    def discover_for(
        self,
        cwd: Path,
        *,
        project_root: Path | None = None,
        expected_state_roots: tuple[Path, Path, Path] | None = None,
    ) -> AdapterDiscovery:
        return self._discover(cwd, build_sanitized_env())

    def _discover(self, cwd: Path, env: dict[str, str]) -> AdapterDiscovery:
        binary = self._find_binary()
        discovery = AdapterDiscovery(
            self.name,
            bool(binary),
            binary,
            None,
            None,
            None,
            self.capabilities(),
            healthy=False,
            notes="OpenCode CLI binary not found",
        )
        if any(_API_KEY_ENV.fullmatch(key) for key in os.environ):
            return replace(
                discovery,
                notes="OpenCode API-key environment is blocked",
                billing=BillingEvidence("paid_api", "OpenCode API-key environment is blocked", "environment"),
            )
        if binary is None:
            return discovery
        status = self._access_probe(binary, cwd, dict(env)) if self._access_probe else None
        if not isinstance(status, OpenCodeAccess):
            return replace(discovery, notes="OpenCode session and disabled overage could not be verified")
        version = (
            status.version
            if isinstance(status.version, str) and re.fullmatch(r"[0-9][A-Za-z0-9.+-]{0,63}", status.version)
            else None
        )
        billing = self._billing(replace(status, version=version))
        healthy = status.authenticated is True and (
            billing.mode in ("free", "subscription") or billing.account_evidence is not None
        )
        authenticated = status.authenticated if type(status.authenticated) is bool else None
        return replace(
            discovery,
            version=version,
            authenticated=authenticated,
            auth_method="account" if healthy else None,
            healthy=healthy,
            billing=billing,
            notes=billing.summary,
        )

    @staticmethod
    def _billing(status: OpenCodeAccess) -> BillingEvidence:
        provenance = "OpenCode session probe"
        mode = status.billing_mode
        if mode in ("paid", "paid_api", "api_key", "overage", "payg") or status.overage_enabled is True:
            return BillingEvidence("paid_api", "OpenCode API billing or paid overage is blocked", provenance)
        if status.authenticated is not True or status.overage_enabled is not False:
            return BillingEvidence(
                summary="OpenCode requires an authenticated session with verified disabled overage",
                provenance=provenance,
            )
        account = None
        if isinstance(status.account_id, str) and status.account_id:
            account = hashlib.sha256(status.account_id.encode("utf-8")).hexdigest()
        if mode in ("free", "subscription", "local"):
            normalized = "free" if mode == "local" else mode
            return BillingEvidence(
                normalized,
                "OpenCode session reports included, free, or local access with overage disabled",
                provenance,
                account=account,
                account_evidence=account,
            )
        if mode == "unknown" and account and status.version:
            return BillingEvidence(
                summary="OpenCode requires a current account-scoped billing confirmation",
                provenance=provenance,
                account=account,
                account_evidence=account,
                profile_only=True,
            )
        return BillingEvidence(summary="OpenCode billing class is unverified", provenance=provenance)

    def probe_quota(self) -> QuotaSnapshot:
        availability = Availability.UNKNOWN if self._find_binary() else Availability.OFFLINE
        return QuotaSnapshot(
            self.name,
            availability,
            source="opencode_no_verified_quota",
            confidence="unknown",
            quota_model=self.quota_model,
            quota_pool=self.default_profile().effective_quota_pool,
        )

    def build_command(self, request: RunRequest) -> list[str]:
        if (
            request.permission_scope != PermissionScope.READ_ONLY
            or request.allow_paid_api_fallback
            or request.resume_session_id is not None
            or request.input_image is not None
            or request.effort is not None
            or not isinstance(request.prompt, str)
            or not request.prompt.strip()
            or "\x00" in request.prompt
        ):
            raise ValueError("Unsupported OpenCode read-only request")
        argv = [
            request.binary_path or self._find_binary() or self.binary_name,
            "run",
            "--agent",
            "plan",
            "--pure",
            "--format",
            "json",
        ]
        if request.model not in (None, "default"):
            validate_option_operand(request.model, "model")
            if not isinstance(request.model, str) or not _MODEL_PATTERN.fullmatch(request.model):
                raise ValueError("Invalid OpenCode model identifier")
            argv.extend(["--model", request.model])
        argv.extend(["--", request.prompt])
        return argv

    def stdout_observer(self) -> OpenCodeStreamObserver:
        return OpenCodeStreamObserver()

    def parse_output(self, proc: ProcessResult) -> RunResult:
        result = parse_json_terminal(proc, self.name, observer_factory=self.stdout_observer)
        if not result.ok:
            return replace(result, output_text="", provider_session_id=None, raw_metadata={})
        return replace(
            result,
            output_text=redact_secrets(result.output_text),
            raw_metadata={key: value for key, value in result.raw_metadata.items() if key == "usage_tokens"},
        )

    def execute(
        self,
        request: RunRequest,
        runner,
        *,
        on_start=None,
        cancel_event=None,
        is_canceled_fn=None,
        on_output_chunk=None,
    ) -> RunResult:
        def deny(kind: ErrorKind, reason: str, phase: str = "billing", code: str = "billing_denied") -> RunResult:
            return RunResult(
                self.name,
                False,
                "",
                kind,
                reason,
                returncode=-1,
                raw_metadata=prelaunch_denial_metadata(phase, code),
            )

        overrides = request.env_overrides or {}
        if any(_API_KEY_ENV.fullmatch(key) for key in overrides) or request.allow_paid_api_fallback:
            return deny(ErrorKind.PAID_API, "OpenCode API-key environment and paid fallback are blocked")
        if overrides.keys() - _MANAGED_ENV or request.binary_path is not None:
            return deny(
                ErrorKind.AUTH_REQUIRED,
                "OpenCode executable and auth environment cannot be overridden",
                "provider_context",
                "provider_context_invalid",
            )
        env = build_sanitized_env(env_overrides=overrides)

        def check_billing(discovery: AdapterDiscovery) -> None:
            if not discovery.healthy:
                raise _LaunchDenied(discovery.notes)
            if request.billing_check:
                if reason := request.billing_check(discovery):
                    raise _LaunchDenied(redact_secrets(reason))
            elif discovery.billing.mode not in ("free", "subscription"):
                raise _LaunchDenied(discovery.billing.summary)

        discovery = self._discover(request.working_dir, env)
        try:
            check_billing(discovery)
        except _LaunchDenied as exc:
            kind = ErrorKind.PAID_API if discovery.billing.mode == "paid_api" else ErrorKind.AUTH_REQUIRED
            return deny(kind, str(exc))
        try:
            argv = self.build_command(replace(request, binary_path=discovery.binary_path))
        except ValueError as exc:
            return RunResult(
                self.name,
                False,
                "",
                ErrorKind.PROCESS_ERROR,
                str(exc),
                returncode=-1,
                raw_metadata={"admission_denied": True},
            )
        if request.quota_check:
            request.quota_check(self.probe_quota())

        def verify_launch() -> None:
            current = self._discover(request.working_dir, env)
            if current != discovery:
                raise _LaunchDenied("OpenCode executable or billing evidence changed before launch")
            check_billing(current)

        try:
            proc = runner.run(
                argv,
                cwd=request.working_dir,
                timeout_seconds=request.timeout_seconds,
                prepared_env=env,
                on_start=on_start,
                cancel_event=cancel_event,
                is_canceled_fn=is_canceled_fn,
                log_name=request.log_name,
                stdout_observer=self.stdout_observer(),
                retain_raw_output=False,
                launch_check=verify_launch,
            )
        except _LaunchDenied as exc:
            return deny(ErrorKind.AUTH_REQUIRED, str(exc), "launch_billing")
        result = self.parse_output(proc)
        if result.ok and on_output_chunk is not None and result.output_text:
            on_output_chunk("stdout", result.output_text)
        return result
