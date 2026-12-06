"""Fixture-first, explicitly selected Grok Build worker."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from oksoko.adapters.base import (
    AdapterCapabilities, AdapterDiscovery, AdapterManifest, BaseAdapter, BoundedJsonObserver,
    RunRequest, RunResult, parse_json_terminal, prelaunch_denial_metadata,
)
from oksoko.billing import BillingEvidence
from oksoko.models import Availability, CapabilitySupport, ErrorKind, PermissionScope, QuotaModelType, QuotaSnapshot
from oksoko.runner import ProcessResult, build_sanitized_env
from oksoko.security import redact_secrets


_API_KEY_ENV = re.compile(r"^(?:XAI|GROK)(?:_.*)?_API_?KEY(?:_.*)?$", re.IGNORECASE)
_MANAGED_ENV = frozenset({"OKSOKO_MANAGED_ROLE", "OKSOKO_MANAGED_PROJECT_ID", "OKSOKO_MANAGED_SESSION_ID"})


@dataclass(frozen=True)
class GrokAccess:
    """Normalized status from a trusted host probe for the exact CLI session being launched."""

    authenticated: bool | None = None
    billing_mode: str = "unknown"
    overage_enabled: bool | None = None
    account_id: str | None = None
    version: str | None = None


class _LaunchDenied(Exception):
    pass


class GrokAdapter(BaseAdapter):
    name = "grok"
    binary_name = "grok"
    provider_name = "xai"
    adapter_version = "0.4.9"
    explicit_dispatch_only = True
    quota_model = QuotaModelType.UNKNOWN

    def __init__(
        self, *, access_probe: Callable[[str, Path, Mapping[str, str]], GrokAccess | None] | None = None,
    ) -> None:
        # The stock adapter has no verified source of session and overage evidence yet.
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
        self, cwd: Path, *, project_root: Path | None = None,
        expected_state_roots: tuple[Path, Path, Path] | None = None,
    ) -> AdapterDiscovery:
        return self._discover(cwd, build_sanitized_env())

    def _discover(self, cwd: Path, env: dict[str, str]) -> AdapterDiscovery:
        binary = self._find_binary()
        discovery = AdapterDiscovery(self.name, bool(binary), binary, None, None, None, self.capabilities(),
                                     healthy=False, notes="Grok Build binary not found")
        if any(_API_KEY_ENV.fullmatch(key) for key in os.environ):
            return replace(discovery, notes="Grok Build API-key environment is blocked",
                           billing=BillingEvidence("paid_api", "Grok Build API-key environment is blocked",
                                                   "environment"))
        if binary is None:
            return discovery
        status = self._access_probe(binary, cwd, dict(env)) if self._access_probe else None
        if not isinstance(status, GrokAccess):
            return replace(discovery, notes="Grok Build session and disabled overage could not be verified")
        version = status.version if isinstance(status.version, str) and re.fullmatch(
            r"[0-9][A-Za-z0-9.+-]{0,63}", status.version,
        ) else None
        billing = self._billing(replace(status, version=version))
        healthy = status.authenticated is True and (billing.mode in ("free", "subscription")
                                                     or billing.account_evidence is not None)
        authenticated = status.authenticated if type(status.authenticated) is bool else None
        return replace(discovery, version=version, authenticated=authenticated,
                       auth_method="account" if healthy else None, healthy=healthy,
                       billing=billing, notes=billing.summary)

    @staticmethod
    def _billing(status: GrokAccess) -> BillingEvidence:
        provenance = "Grok Build session probe"
        mode = status.billing_mode
        if mode in ("paid", "paid_api", "api_key", "overage", "payg") or status.overage_enabled is True:
            return BillingEvidence("paid_api", "Grok Build API billing or paid overage is blocked", provenance)
        if status.authenticated is not True or status.overage_enabled is not False:
            return BillingEvidence(summary="Grok Build requires an authenticated session with verified disabled overage",
                                   provenance=provenance)
        account = None
        if isinstance(status.account_id, str) and status.account_id:
            account = hashlib.sha256(status.account_id.encode("utf-8")).hexdigest()
        if mode in ("free", "subscription"):
            return BillingEvidence(mode, "Grok Build session reports included access with overage disabled", provenance,
                                   account=account, account_evidence=account)
        if mode == "unknown" and account and status.version:
            return BillingEvidence(summary="Grok Build requires a current account-scoped billing confirmation",
                                   provenance=provenance, account=account, account_evidence=account, profile_only=True)
        return BillingEvidence(summary="Grok Build billing class is unverified", provenance=provenance)

    def probe_quota(self) -> QuotaSnapshot:
        availability = Availability.UNKNOWN if self._find_binary() else Availability.OFFLINE
        return QuotaSnapshot(self.name, availability, source="grok_build_no_verified_quota", confidence="unknown",
                             quota_model=self.quota_model, quota_pool=self.default_profile().effective_quota_pool)

    def build_command(self, request: RunRequest) -> list[str]:
        if (request.permission_scope != PermissionScope.READ_ONLY or request.allow_paid_api_fallback
                or request.resume_session_id is not None or request.input_image is not None or request.effort is not None
                or request.model not in (None, "default") or not isinstance(request.prompt, str)
                or not request.prompt.strip() or request.prompt.lstrip().startswith("/") or "\x00" in request.prompt):
            raise ValueError("Unsupported Grok Build read-only request")
        return [
            request.binary_path or self._find_binary() or self.binary_name,
            "--no-auto-update", "--sandbox", "read-only", "--output-format", "json",
            "--tools", "read_file,grep,list_dir", "--disallowed-tools", "Agent", "--deny", "MCPTool",
            f"--single={request.prompt}",
        ]

    def stdout_observer(self) -> BoundedJsonObserver:
        return BoundedJsonObserver(self.name)

    def parse_output(self, proc: ProcessResult) -> RunResult:
        result = parse_json_terminal(proc, self.name)
        if not result.ok:
            return replace(result, output_text="", provider_session_id=None, raw_metadata={})
        return replace(result, output_text=redact_secrets(result.output_text),
                       raw_metadata={key: value for key, value in result.raw_metadata.items() if key == "usage_tokens"})

    def execute(
        self, request: RunRequest, runner, *, on_start=None, cancel_event=None,
        is_canceled_fn=None, on_output_chunk=None,
    ) -> RunResult:
        def deny(kind: ErrorKind, reason: str, phase: str = "billing", code: str = "billing_denied") -> RunResult:
            return RunResult(self.name, False, "", kind, reason, returncode=-1,
                             raw_metadata=prelaunch_denial_metadata(phase, code))

        overrides = request.env_overrides or {}
        if any(_API_KEY_ENV.fullmatch(key) for key in overrides) or request.allow_paid_api_fallback:
            return deny(ErrorKind.PAID_API, "Grok Build API-key environment and paid fallback are blocked")
        if overrides.keys() - _MANAGED_ENV or request.binary_path is not None:
            return deny(ErrorKind.AUTH_REQUIRED, "Grok Build executable and auth environment cannot be overridden",
                        "provider_context", "provider_context_invalid")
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
            return RunResult(self.name, False, "", ErrorKind.PROCESS_ERROR, str(exc), returncode=-1,
                             raw_metadata={"admission_denied": True})
        if request.quota_check:
            request.quota_check(self.probe_quota())

        def verify_launch() -> None:
            current = self._discover(request.working_dir, env)
            if current != discovery:
                raise _LaunchDenied("Grok Build executable or billing evidence changed before launch")
            check_billing(current)

        try:
            proc = runner.run(
                argv, cwd=request.working_dir, timeout_seconds=request.timeout_seconds,
                prepared_env=env, on_start=on_start, cancel_event=cancel_event, is_canceled_fn=is_canceled_fn,
                log_name=request.log_name, stdout_observer=self.stdout_observer(), retain_raw_output=False,
                launch_check=verify_launch,
            )
        except _LaunchDenied as exc:
            return deny(ErrorKind.AUTH_REQUIRED, str(exc), "launch_billing")
        result = self.parse_output(proc)
        if result.ok and on_output_chunk is not None and result.output_text:
            on_output_chunk("stdout", result.output_text)
        return result
