"""Shared admission and bounded output for explicitly dispatched account CLIs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from oksoko.adapters.base import (
    MANAGED_WORKER_ENV_KEYS,
    AdapterCapabilities,
    AdapterDiscovery,
    AdapterManifest,
    BaseAdapter,
    BoundedJsonObserver,
    RunRequest,
    RunResult,
    TerminalDiagnostic,
    parse_json_terminal,
    prelaunch_denial_metadata,
    reported_usage_tokens,
    run_bounded_json,
    run_probe_cmd,
)
from oksoko.billing import BillingEvidence
from oksoko.models import Availability, CapabilitySupport, ErrorKind, PermissionScope, QuotaModelType, QuotaSnapshot
from oksoko.platform import get_platform
from oksoko.runner import (
    DEFAULT_MAX_OUTPUT_BYTES,
    OUTPUT_TRUNCATION_MARKER,
    JsonTerminalOutput,
    ProcessResult,
    build_sanitized_env,
)
from oksoko.security import redact_secrets


_API_KEY_ENV = re.compile(r"(?:^|_)API_?KEY(?:_|$)", re.IGNORECASE)
_PAID_AUTH_ENV = {
    "ANTHROPIC_AUTH_TOKEN",
    "AWS_BEARER_TOKEN_BEDROCK",
    "AZURE_OPENAI_AD_TOKEN",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_GENAI_USE_VERTEXAI",
    "GOOGLE_OAUTH_ACCESS_TOKEN",
    "GOOGLE_CLOUD_ACCESS_TOKEN",
}
_VERSION = re.compile(r"[0-9][A-Za-z0-9.+-]{0,63}")
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


def _has_paid_credentials(env: Mapping[str, str]) -> bool:
    return any(_API_KEY_ENV.search(key) or key.upper() in _PAID_AUTH_ENV for key in env)


def _bounded_text(text: str, max_bytes: int, *, secrets: tuple[str, ...] = ()) -> str:
    for secret in sorted(filter(None, secrets), key=len, reverse=True):
        text = text.replace(secret, "[REDACTED]")
    data = redact_secrets(text).encode("utf-8", errors="replace")
    if len(data) <= max_bytes:
        return data.decode("utf-8")
    marker = OUTPUT_TRUNCATION_MARKER.encode("utf-8")
    if max_bytes <= len(marker):
        return data[:max_bytes].decode("utf-8", errors="ignore") + OUTPUT_TRUNCATION_MARKER
    return data[:max_bytes - len(marker)].decode("utf-8", errors="ignore") + OUTPUT_TRUNCATION_MARKER


@dataclass(frozen=True)
class AccountCLIAccess:
    """Trusted evidence about native account auth and billing for the exact launch context."""

    authenticated: bool | None = None
    billing_mode: str = "unknown"
    overage_enabled: bool | None = None
    account_id: str | None = None
    version: str | None = None
    model: str | None = None
    transient: bool = False


def _read_account_json(path: Path, *, private: bool) -> dict:
    platform = get_platform()
    fd = platform.open_nofollow(path, os.O_RDONLY, nonblocking=True, private=private)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not platform.verify_private_path(path, info, 0, mode_mask=0o077 if private else 0o022)):
            return {}
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(65537)
    finally:
        os.close(fd)
    if len(data) > 65536:
        return {}
    obj = json.loads(data)
    return obj if isinstance(obj, dict) else {}


class AccountCLIJsonObserver(BoundedJsonObserver):
    def complete(self, text: str, result: dict[str, Any]) -> tuple[bool, None]:
        candidate = result.get("session_id")
        session_id = None
        if isinstance(candidate, str) and _SESSION_ID.fullmatch(candidate) and redact_secrets(candidate) == candidate:
            session_id = candidate
        tokens = reported_usage_tokens(result.get("usage"))
        metadata = {"usage_tokens": tokens} if tokens is not None else {}
        self._output = JsonTerminalOutput(text, session_id, metadata)
        return True, None

    @staticmethod
    def failure(*values: object) -> tuple[bool, str]:
        parts = []
        for value in values:
            if isinstance(value, str):
                parts.append(value)
            elif isinstance(value, dict):
                parts.extend(str(value[key]) for key in ("code", "type", "message")
                             if type(value.get(key)) in (str, int))
        return False, _bounded_text(" ".join(parts), 4096)

    def output_summary(self, max_bytes: int) -> JsonTerminalOutput | None:
        if self._output is None:
            return None
        return replace(self._output, text=_bounded_text(self._output.text, min(max_bytes, DEFAULT_MAX_OUTPUT_BYTES)))


class _LaunchDenied(Exception):
    def __init__(self, kind: ErrorKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind


class AccountCLIAdapter(BaseAdapter):
    explicit_dispatch_only = True
    quota_model = QuotaModelType.UNKNOWN
    adapter_version = "0.5.9"
    display_name: str
    write_approval_mode: str
    oauth_type: str

    def __init__(
        self, *, access_probe: Callable[[str, Path, Mapping[str, str]], AccountCLIAccess | None] | None = None,
    ) -> None:
        self._access_probe = self._default_access_probe if access_probe is None else access_probe

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            headless_exec=CapabilitySupport.SUPPORTED,
            structured_json=CapabilitySupport.SUPPORTED,
            readonly_sandbox=CapabilitySupport.PARTIAL,
            file_editing=CapabilitySupport.SUPPORTED,
            workspace_isolation=CapabilitySupport.SUPPORTED,
            worker_capable=CapabilitySupport.SUPPORTED,
        )

    def manifest(self) -> AdapterManifest:
        return replace(super().manifest(), declared_permissions=("subprocess", "workspace_read", "workspace_write", "network"))

    def is_installed(self) -> bool:
        return self._find_binary() is not None

    def discover(self) -> AdapterDiscovery:
        return self.discover_for(Path.home())

    def discover_for(
        self, cwd: Path, *, project_root: Path | None = None,
        expected_state_roots: tuple[Path, Path, Path] | None = None,
    ) -> AdapterDiscovery:
        return self._discover(cwd, self._launch_env({}))

    def _discover(self, cwd: Path, env: dict[str, str]) -> AdapterDiscovery:
        binary = self._find_binary()
        discovery = AdapterDiscovery(self.name, bool(binary), binary, None, None, None, self.capabilities(),
                                     healthy=False, notes=f"{self.display_name} binary not found")
        if self._credentials_blocked(os.environ) or self._credentials_blocked(env):
            notes = f"{self.display_name} API-key or cloud credential environment is blocked"
            return replace(discovery, notes=notes, billing=BillingEvidence("paid_api", notes, "environment"))
        if binary is None:
            return discovery
        if get_platform().os_family == "windows" and Path(binary).suffix.lower() != ".exe":
            return replace(discovery, notes=f"{self.display_name} requires a native .exe for managed Windows launches")
        try:
            status = self._access_probe(binary, cwd, dict(env))
        except TimeoutError:
            status = AccountCLIAccess(transient=True)
        except Exception:
            status = None
        if not isinstance(status, AccountCLIAccess):
            return replace(discovery, notes=f"{self.display_name} access probe could not verify the launch context")
        version = status.version if isinstance(status.version, str) and _VERSION.fullmatch(status.version) else None
        billing = self._billing(status)
        healthy = not billing.transient and self._accepts_billing(status, billing)
        authenticated = status.authenticated if type(status.authenticated) is bool else None
        profile = replace(self.default_profile(), model=status.model) if status.model else None
        return replace(discovery, version=version, authenticated=authenticated, profile=profile,
                       auth_method="account" if healthy else None, healthy=healthy, billing=billing, notes=billing.summary)

    def _default_access_probe(self, binary: str, cwd: Path, env: Mapping[str, str]) -> AccountCLIAccess:
        version = self._probe_version(binary)
        unknown = AccountCLIAccess(version=version)
        if version is None or _has_paid_credentials(env) or _has_paid_credentials(os.environ):
            return unknown
        home = Path(env.get("USERPROFILE" if os.name == "nt" else "HOME", ""))
        if not home.is_absolute():
            return unknown
        folder = "." + self.name
        directory = home / folder
        platform = get_platform()
        try:
            info = platform.lstat(directory)
            if (not stat.S_ISDIR(info.st_mode)
                    or not platform.verify_private_path(directory, info, 0, mode_mask=0o022)):
                return unknown
            # Refuse implicit dotenv configuration and workspace auth/billing overrides.
            workdir = cwd.resolve()
            for root in {home, workdir, *workdir.parents}:
                candidates = [root / ".env", root / folder / ".env"]
                if root != home:
                    candidates.append(root / folder / "settings.json")
                for candidate in candidates:
                    try:
                        candidate.lstat()
                    except FileNotFoundError:
                        continue
                    return unknown
            settings = _read_account_json(directory / "settings.json", private=False)
            if settings.get("security", {}).get("auth", {}).get("selectedType") != self.oauth_type:
                return unknown
            if not self._oauth_settings_safe(settings):
                return unknown
            creds = _read_account_json(directory / "oauth_creds.json", private=True)
            expiry = creds.get("expiry_date")
            # The native OAuth client can renew expired access using its refresh token.
            if (type(expiry) is not int or expiry <= 0
                    or not all(isinstance(creds.get(key), str) and creds[key].strip()
                               for key in ("access_token", "refresh_token"))):
                return unknown
        except (OSError, ValueError, RecursionError, AttributeError):
            return unknown
        return AccountCLIAccess(True, "free", False, version=version)

    def _oauth_settings_safe(self, settings: dict) -> bool:
        return True

    def _credentials_blocked(self, env: Mapping[str, str]) -> bool:
        return _has_paid_credentials(env)

    def _accepts_billing(self, status: AccountCLIAccess, billing: BillingEvidence) -> bool:
        return billing.mode in ("free", "subscription")

    def _launch_env(self, overrides: dict[str, str]) -> dict[str, str]:
        return build_sanitized_env(env_overrides=overrides)

    def _launch_observer(self, env: Mapping[str, str]) -> BoundedJsonObserver:
        return self.stdout_observer()

    def _redaction_secrets(self, env: Mapping[str, str]) -> tuple[str, ...]:
        return ()

    @staticmethod
    def _probe_version(binary: str) -> str | None:
        try:
            with tempfile.TemporaryDirectory(prefix="oksoko-cli-probe-") as neutral:
                code, output, _ = run_probe_cmd([binary, "--version"], timeout=5, cwd=Path(neutral), max_output_bytes=4096)
        except OSError:
            return None
        return output if code == 0 and _VERSION.fullmatch(output) else None

    def _billing(self, status: AccountCLIAccess) -> BillingEvidence:
        provenance = f"{self.display_name} account probe"
        mode = status.billing_mode
        if mode in ("paid", "paid_api", "api_key", "overage", "payg") or status.overage_enabled is True:
            return BillingEvidence("paid_api", f"{self.display_name} API billing or paid overage is blocked", provenance)
        if status.transient:
            return BillingEvidence(summary=f"{self.display_name} account probe timed out", provenance=provenance,
                                   transient=True)
        if status.authenticated is True and status.overage_enabled is False and mode in ("free", "subscription"):
            account = None
            if isinstance(status.account_id, str) and status.account_id:
                account = hashlib.sha256(status.account_id.encode("utf-8", errors="surrogatepass")).hexdigest()
            return BillingEvidence(mode, f"{self.display_name} account has included access with overage disabled",
                                   provenance, account=account, account_evidence=account)
        return BillingEvidence(summary=f"{self.display_name} requires verified native account access and disabled overage",
                               provenance=provenance)

    def probe_quota(self) -> QuotaSnapshot:
        return QuotaSnapshot(
            self.name, Availability.UNKNOWN if self.is_installed() else Availability.OFFLINE,
            source=f"{self.name}_no_verified_quota", confidence="unknown",
            quota_model=self.quota_model, quota_pool=self.default_profile().effective_quota_pool,
        )

    def _approval_mode(self, request: RunRequest) -> str:
        scope = request.permission_scope
        if (scope not in (PermissionScope.CHAT_ONLY, PermissionScope.READ_ONLY, PermissionScope.WORKSPACE_WRITE)
                or request.allow_paid_api_fallback or request.resume_session_id is not None
                or request.input_image is not None or request.effort is not None
                or request.model not in (None, "default") or not isinstance(request.prompt, str)
                or not request.prompt.strip() or request.prompt.lstrip().startswith("/") or "\x00" in request.prompt):
            raise ValueError(f"Unsupported {self.display_name} request")
        if scope != PermissionScope.WORKSPACE_WRITE:
            return "plan"
        if request.isolated_worktree is None:
            raise ValueError(f"{self.display_name} writes require an isolated worktree")
        worktree = request.isolated_worktree.resolve()
        if (not request.working_dir.resolve().is_relative_to(worktree)
                or (request.project_root is not None and worktree == request.project_root.resolve())):
            raise ValueError(f"{self.display_name} writes require an isolated worktree")
        return self.write_approval_mode

    def build_command(self, request: RunRequest) -> list[str]:
        mode = self._approval_mode(request)
        return [
            request.binary_path or self._find_binary() or self.binary_name,
            "--approval-mode", mode, "--output-format", "json", f"--prompt={request.prompt}",
        ]

    def _launch_command(self, request: RunRequest, discovery: AdapterDiscovery, env: Mapping[str, str]) -> list[str]:
        return self.build_command(request)

    def parse_output(self, proc: ProcessResult, *, stderr_diagnostic: TerminalDiagnostic | None = None) -> RunResult:
        result = parse_json_terminal(
            proc, self.name, observer_factory=self.stdout_observer, stderr_diagnostic=stderr_diagnostic,
        )
        if not result.ok:
            return replace(result, output_text="", provider_session_id=None, raw_metadata={})
        return replace(result, raw_metadata={key: value for key, value in result.raw_metadata.items()
                                             if key == "usage_tokens"})

    def execute(
        self, request: RunRequest, runner, *, on_start=None, cancel_event=None,
        is_canceled_fn=None, on_output_chunk=None,
    ) -> RunResult:
        def deny(kind: ErrorKind, reason: str, phase: str = "billing", code: str = "billing_denied") -> RunResult:
            return RunResult(self.name, False, "", kind, reason, returncode=-1,
                             raw_metadata=prelaunch_denial_metadata(phase, code))

        overrides = request.env_overrides or {}
        if (self._credentials_blocked(os.environ) or _has_paid_credentials(overrides)
                or request.allow_paid_api_fallback):
            return deny(ErrorKind.PAID_API, f"{self.display_name} paid credentials and fallback are blocked")
        if overrides.keys() - MANAGED_WORKER_ENV_KEYS or request.binary_path is not None:
            return deny(ErrorKind.AUTH_REQUIRED, f"{self.display_name} executable and auth environment cannot be overridden",
                        "provider_context", "provider_context_invalid")
        env = self._launch_env(overrides)

        def check_billing(discovery: AdapterDiscovery) -> None:
            reason = request.billing_check(discovery) if request.billing_check else None
            if not discovery.healthy:
                kind = ErrorKind.PAID_API if discovery.billing.mode == "paid_api" else ErrorKind.AUTH_REQUIRED
                raise _LaunchDenied(kind, discovery.notes)
            if reason:
                raise _LaunchDenied(ErrorKind.AUTH_REQUIRED,
                                    _bounded_text(reason, 4096, secrets=self._redaction_secrets(env)))
            if request.billing_check is None and discovery.billing.profile_only:
                # Account-scoped but unverified billing class: never admitted without an explicit confirmation.
                raise _LaunchDenied(ErrorKind.AUTH_REQUIRED, discovery.billing.summary)

        discovery = self._discover(request.working_dir, env)
        try:
            check_billing(discovery)
        except _LaunchDenied as exc:
            return deny(exc.kind, str(exc))
        try:
            argv = self._launch_command(replace(request, binary_path=discovery.binary_path), discovery, env)
        except ValueError as exc:
            return RunResult(self.name, False, "", ErrorKind.PROCESS_ERROR, str(exc), returncode=-1,
                             raw_metadata={"admission_denied": True})
        if request.quota_check:
            request.quota_check(self.probe_quota())

        def verify_launch() -> None:
            current = self._discover(request.working_dir, env)
            check_billing(current)
            if current != discovery:
                raise _LaunchDenied(ErrorKind.AUTH_REQUIRED,
                                    f"{self.display_name} executable or billing evidence changed before launch")
            try:
                self._approval_mode(request)
            except (OSError, RuntimeError, ValueError):
                raise _LaunchDenied(ErrorKind.PROCESS_ERROR,
                                    f"{self.display_name} worktree isolation changed before launch") from None

        try:
            proc, stderr = run_bounded_json(
                runner, argv, cwd=request.working_dir, timeout_seconds=request.timeout_seconds, prepared_env=env,
                read_only=request.permission_scope != PermissionScope.WORKSPACE_WRITE,
                on_start=on_start, cancel_event=cancel_event, is_canceled_fn=is_canceled_fn,
                log_name=request.log_name, stdout_observer=self._launch_observer(env),
                launch_check=verify_launch,
            )
        except _LaunchDenied as exc:
            if exc.kind == ErrorKind.PROCESS_ERROR:
                return deny(exc.kind, str(exc), "isolation", "isolation_required")
            return deny(exc.kind, str(exc), "launch_billing")
        result = self.parse_output(proc, stderr_diagnostic=stderr)
        if result.ok and result.output_text and on_output_chunk is not None:
            on_output_chunk("stdout", result.output_text)
        return result
