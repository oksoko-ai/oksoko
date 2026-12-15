"""Fixture-first, explicitly selected Grok Build worker."""

from __future__ import annotations

import hashlib
import math
import os
import re
import stat
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from subprocess import TimeoutExpired

from oksoko.adapters._account_cli import _read_account_json
from oksoko.adapters.base import (
    MANAGED_WORKER_ENV_KEYS, AdapterCapabilities, AdapterDiscovery, AdapterManifest, BaseAdapter, BoundedJsonObserver,
    RunRequest, RunResult, TerminalDiagnostic, parse_json_terminal, prelaunch_denial_metadata, run_bounded_json,
    run_probe_cmd,
)
from oksoko.billing import BillingEvidence
from oksoko.models import Availability, CapabilitySupport, ErrorKind, PermissionScope, QuotaModelType, QuotaSnapshot
from oksoko.runner import ProcessResult, build_sanitized_env
from oksoko.security import redact_secrets


_API_KEY_ENV = re.compile(r"^(?:XAI|GROK)(?:_.*)?_API_?KEY(?:_.*)?$", re.IGNORECASE)


@dataclass(frozen=True)
class GrokAccess:
    """Normalized status from a trusted host probe for the exact CLI session being launched."""

    authenticated: bool | None = None
    billing_mode: str = "unknown"
    overage_enabled: bool | None = None
    account_id: str | None = None
    version: str | None = None
    transient: bool = False


_GROK_VERSION = re.compile(r"(?:grok(?: build)? )?v?([0-9][A-Za-z0-9.+-]{0,63})(?: \([0-9a-f]{6,40}\))?(?: \[[A-Za-z0-9._-]{1,32}\])?",
                           re.IGNORECASE)


def _private_dir_ok(st: os.stat_result) -> bool:
    """Owner-only directory; group-writable is accepted only for a single-member user private group."""
    if st.st_uid != os.geteuid() or (st.st_mode & 0o002) != 0:
        return False
    if (st.st_mode & 0o020) == 0:
        return True
    if st.st_gid != os.getegid():
        return False
    try:
        import grp
        import pwd
        members = grp.getgrgid(st.st_gid).gr_mem
        user = pwd.getpwuid(os.geteuid()).pw_name
    except (ImportError, KeyError, OSError):
        return False
    return all(member == user for member in members)


class _LaunchDenied(Exception):
    def __init__(self, reason: str, kind: ErrorKind = ErrorKind.AUTH_REQUIRED) -> None:
        super().__init__(reason)
        self.kind = kind


class GrokAdapter(BaseAdapter):
    name = "grok"
    binary_name = "grok"
    provider_name = "xai"
    adapter_version = "0.4.9"
    explicit_dispatch_only = True
    quota_model = QuotaModelType.UNKNOWN
    _chat_only_refusal = (
        "Grok Build can load global rules in chat-only mode. Choose another agent for chat-only work."
    )
    _probe_unavailable = "Grok Build account verification is temporarily unavailable. Try again shortly."

    def __init__(
        self, *, access_probe: Callable[[str, Path, Mapping[str, str]], GrokAccess | None] | None = None,
    ) -> None:
        # An explicit probe keeps full control; otherwise use the fail-closed local session probe.
        self._access_probe = self._default_access_probe if access_probe is None else access_probe

    @staticmethod
    def _probe_version(binary: str) -> str | None:
        try:
            with tempfile.TemporaryDirectory(prefix="oksoko-grok-probe-") as neutral:
                code, output, _ = run_probe_cmd(
                    [binary, "--version"], timeout=5, cwd=Path(neutral), max_output_bytes=4096,
                    raise_on_timeout=True,
                )
        except TimeoutError:
            raise
        except OSError:
            return None
        match = _GROK_VERSION.fullmatch(output.strip()) if code == 0 else None
        return match[1] if match else None

    def _default_access_probe(self, binary: str, cwd: Path, env: Mapping[str, str]) -> GrokAccess:
        """Fail-closed local evidence: sign-in state and a stable account id, never billing or overage proof."""
        version = self._probe_version(binary)
        unknown = GrokAccess(version=version)
        home = Path(env.get("USERPROFILE" if os.name == "nt" else "HOME", ""))
        if not version or not home.is_absolute():
            return unknown
        signed_out = GrokAccess(authenticated=False, version=version)
        grok_dir = home / ".grok"
        try:
            st = grok_dir.lstat()
        except FileNotFoundError:
            return signed_out
        except OSError:
            return unknown
        if not stat.S_ISDIR(st.st_mode) or (os.name != "nt" and not _private_dir_ok(st)):
            return unknown
        try:
            data = _read_account_json(grok_dir / "auth.json", private=True)
        except FileNotFoundError:
            return signed_out
        except (OSError, ValueError, RecursionError):
            return unknown
        if not data:
            return unknown  # Unsafe permissions or an empty file prove nothing about sign-in state.
        entries = [value for key, value in data.items()
                   if isinstance(key, str) and key.startswith("https://auth.x.ai") and isinstance(value, dict)]
        if not entries:
            return signed_out
        if len(entries) > 1:
            return unknown  # Ambiguous multi-account state cannot be bound to one account.
        entry = entries[0]
        auth_mode = entry.get("auth_mode")
        if isinstance(auth_mode, str) and re.search(r"api|key", auth_mode, re.IGNORECASE):
            return GrokAccess(authenticated=True, billing_mode="paid_api", version=version)
        refresh, key = entry.get("refresh_token"), entry.get("key")
        has_refresh = isinstance(refresh, str) and bool(refresh.strip())
        if not (has_refresh or (isinstance(key, str) and key.strip())):
            return signed_out
        try:
            expires = entry.get("expires_at")
            if not isinstance(expires, str):
                raise ValueError
            moment = datetime.fromisoformat(expires.strip().replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            expiry = moment.timestamp()
            if not math.isfinite(expiry):
                raise ValueError
        except (ValueError, OverflowError, OSError):
            return signed_out
        # An expired access key is renewable only through a refresh token.
        if expiry <= time.time() and not has_refresh:
            return signed_out
        account = next((entry[name].strip() for name in ("user_id", "principal_id")
                        if isinstance(entry.get(name), str) and entry[name].strip()), None)
        if account is None:
            return unknown
        return GrokAccess(authenticated=True, billing_mode="unknown", overage_enabled=None,
                          account_id=f"grok:{account}", version=version)

    def is_installed(self) -> bool:
        return self._find_binary() is not None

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
        try:
            status = self._access_probe(binary, cwd, dict(env))
        except (TimeoutError, TimeoutExpired):
            status = GrokAccess(transient=True)
        except Exception:
            status = None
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
        if status.transient is True:
            return BillingEvidence(summary=GrokAdapter._probe_unavailable, provenance=provenance, transient=True)
        # Only an unknown class may lack overage evidence; it is never admitted without an explicit account-scoped ack.
        unverified_ok = mode == "unknown" and status.overage_enabled is None
        if status.authenticated is not True or (status.overage_enabled is not False and not unverified_ok):
            return BillingEvidence(summary="Grok Build could not verify the account and disabled overage. Managed jobs are blocked.",
                                   provenance=provenance)
        account = None
        if isinstance(status.account_id, str) and status.account_id:
            account = hashlib.sha256(status.account_id.encode("utf-8", errors="surrogatepass")).hexdigest()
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
        if request.permission_scope == PermissionScope.CHAT_ONLY:
            raise ValueError(self._chat_only_refusal)
        if (request.permission_scope != PermissionScope.READ_ONLY
                or request.allow_paid_api_fallback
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

    def parse_output(self, proc: ProcessResult, *, stderr_diagnostic: TerminalDiagnostic | None = None) -> RunResult:
        result = parse_json_terminal(proc, self.name, stderr_diagnostic=stderr_diagnostic)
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

        if request.permission_scope == PermissionScope.CHAT_ONLY:
            # GROK_HOME shares sign-in with always-loaded global rules and integrations.
            return deny(ErrorKind.PROCESS_ERROR, self._chat_only_refusal, "isolation", "isolation_required")

        overrides = request.env_overrides or {}
        if (request.allow_paid_api_fallback
                or any(_API_KEY_ENV.fullmatch(key) for key in os.environ.keys() | overrides.keys())):
            return deny(ErrorKind.PAID_API, "Grok Build API-key environment and paid fallback are blocked")
        if overrides.keys() - MANAGED_WORKER_ENV_KEYS or request.binary_path is not None:
            return deny(ErrorKind.AUTH_REQUIRED, "Grok Build executable and auth environment cannot be overridden",
                        "provider_context", "provider_context_invalid")
        env = build_sanitized_env(env_overrides=overrides)

        def check_billing(discovery: AdapterDiscovery) -> None:
            reason = request.billing_check(discovery) if request.billing_check else None
            if discovery.billing.mode in ("paid", "paid_api"):
                raise _LaunchDenied(discovery.billing.summary, ErrorKind.PAID_API)
            if not discovery.healthy:
                raise _LaunchDenied(discovery.notes)
            if reason:
                raise _LaunchDenied(redact_secrets(reason))
            if request.billing_check is None and discovery.billing.mode not in ("free", "subscription"):
                raise _LaunchDenied(discovery.billing.summary)

        cwd = request.working_dir
        discovery = self._discover(cwd, env)
        try:
            check_billing(discovery)
        except _LaunchDenied as exc:
            return deny(exc.kind, str(exc))
        try:
            argv = self.build_command(replace(request, binary_path=discovery.binary_path))
        except ValueError as exc:
            return RunResult(self.name, False, "", ErrorKind.PROCESS_ERROR, str(exc), returncode=-1,
                             raw_metadata={"admission_denied": True})
        if request.quota_check:
            request.quota_check(self.probe_quota())

        def verify_launch() -> None:
            current = self._discover(cwd, env)
            check_billing(current)
            if current != discovery:
                raise _LaunchDenied("Grok Build executable or billing evidence changed before launch")

        try:
            proc, stderr = run_bounded_json(
                runner, argv, cwd=cwd, timeout_seconds=request.timeout_seconds,
                read_only=True,
                prepared_env=env, on_start=on_start, cancel_event=cancel_event, is_canceled_fn=is_canceled_fn,
                log_name=request.log_name, stdout_observer=self.stdout_observer(),
                launch_check=verify_launch,
            )
        except _LaunchDenied as exc:
            return deny(exc.kind, str(exc), "launch_billing")
        result = self.parse_output(proc, stderr_diagnostic=stderr)
        if result.ok and on_output_chunk is not None and result.output_text:
            on_output_chunk("stdout", result.output_text)
        return result
