"""Guided provider onboarding for the local panel.

Status and plan requests are read-only: they never write configuration, project
records, events, or native provider settings. A plan carries a digest over the
normalized request and the current local state, and completion applies only an
explicitly approved plan whose digest still matches. Verification is explicitly
requested and uses native metadata discovery, with a fresh check on approval.

Oksoko never collects raw credentials or OAuth tokens. Provider sign-in happens
in each provider's own official CLI or app; onboarding only shows how.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import stat
import sys
import tempfile
import threading
import time
from concurrent.futures import Future, wait
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from oksoko.adapters.context import NativeContext, ProviderContextError, ProviderSettingsOverrideError
from oksoko.billing import BillingEvidence
from oksoko.config import global_config_lock, load_global_config, update_global_config
from oksoko.conversation import PROJECT_ID, is_conversation_project
from oksoko.core import OksokoEngine
from oksoko.mcp_server import render_integration_dry_run
from oksoko.models import AgentProfile, ProjectRecord, RoutingPolicy, WorkspaceType
from oksoko.platform import (
    UnsafePathError, find_executable_on_path, find_posix_cli, find_windows_cli, get_platform,
)
from oksoko.security import sanitize_persisted_text
from oksoko.store import LeaseConflictError, ProjectApprovalChanged, ProjectIdentityError
from oksoko.work_folders import FolderError, WorkFolders

PLAN_VERSION = 1
MAX_PROVIDERS = 16
VERIFICATION_TTL = 86400
VERIFICATION_TIMEOUT = 35.0
PROVIDER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
VERIFY_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
DIGEST = re.compile(r"[0-9a-f]{64}")
PLAN_FIELDS = {"providers", "routing_policy", "workspace", "integration_preview"}
WORKSPACE_FIELDS = {"folder", "workspace_type"}

# Official native sign-in flows. Oksoko only shows these; the operator runs
# them in a terminal or app, and the provider stores its own credentials.
SIGN_IN = {
    "claude": {"command": "claude", "key": "onboarding.signin_claude"},
    "codex": {"command": "codex login", "key": "onboarding.signin_codex"},
    "gemini": {"command": "gemini", "key": "onboarding.signin_gemini"},
    "agy": {"command": "agy", "key": "onboarding.signin_agy"},
    "grok": {"command": "grok login --device-auth", "key": "onboarding.signin_grok"},
    "kimi": {"command": "kimi login --region global", "key": "onboarding.signin_kimi"},
}
GENERIC_SIGN_IN = {"command": None, "key": "onboarding.signin_other"}

_OPTIONAL_INSTALL = {
    "claude": ("https://code.claude.com/docs/en/setup", {
        "darwin": "Use Anthropic's native installer or the Claude Code Homebrew cask.",
        "linux": "Use Anthropic's native Linux installer.",
        "win32": "Use Anthropic's PowerShell installer or the Claude Code WinGet package.",
    }),
    "codex": ("https://developers.openai.com/codex/cli/", {
        "darwin": "Install the Codex Homebrew cask or the official npm package @openai/codex.",
        "linux": "Install the official npm package @openai/codex or download the Linux release binary.",
        "win32": ("Download and extract the official Windows release package and add its bin directory to PATH. "
                  "Managed jobs cannot start the codex.cmd launcher of the npm package."),
    }),
    "agy": ("https://antigravity.google/download#antigravity-cli", {
        "darwin": "Use Google's macOS installer from the Antigravity CLI section.",
        "linux": "Use Google's Linux installer from the Antigravity CLI section.",
        "win32": "Use Google's PowerShell or CMD installer from the Antigravity CLI section.",
    }),
    "grok": ("https://x.ai/news/grok-build-cli", {
        "darwin": "Use the official Grok Build installer in a macOS terminal.",
        "linux": "Use the official Grok Build installer in a Linux terminal.",
        "win32": "Use the official Grok Build installer in Git for Windows or MSYS2 Bash.",
    }),
}


def _is_executable(path: Path) -> bool:
    try:
        return path.is_absolute() and path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


def _macos_antigravity_ide(home: Path, system_apps: Path = Path("/Applications")) -> str | None:
    for directory in (home / "Applications", system_apps):
        bundle = directory / "Antigravity IDE.app"
        launcher = bundle / "Contents" / "Resources" / "app" / "bin" / "antigravity-ide"
        try:
            if _is_executable(launcher) and (bundle / "Contents" / "Info.plist").is_file():
                return str(bundle)
        except OSError:
            continue
    return None


def _optional_executable(name: str) -> str | None:
    try:
        return find_executable_on_path(name)
    except OSError:
        return None


def _antigravity_ide(host: str, home: Path | None) -> str | None:
    if launcher := _optional_executable("antigravity-ide"):
        return launcher
    if host == "darwin" and home is not None:
        return _macos_antigravity_ide(home)
    directories = []
    if host == "linux":
        directories.extend((Path("/usr/share/antigravity-ide"), Path("/opt/antigravity-ide")))
        if home is not None:
            directories.insert(0, home / ".local" / "share" / "antigravity-ide")
        executables = [directory / "bin" / "antigravity-ide" for directory in directories]
    elif host == "win32":
        if appdata := _windows_local_appdata(home):
            directories.append(appdata / "Programs")
        if program_files := os.environ.get("ProgramFiles"):
            directories.append(Path(program_files))
        executables = [directory / "Antigravity IDE" / "Antigravity IDE.exe" for directory in directories]
    else:
        return None
    return next((str(path) for path in executables if _is_executable(path)), None)


def _windows_local_appdata(home: Path | None) -> Path | None:
    if appdata := os.environ.get("LOCALAPPDATA"):
        return Path(appdata)
    return home / "AppData" / "Local" if home is not None else None


def discover_optional_providers(
    initiating_client: str | None = None, *, installation_blocked: bool = False,
) -> dict[str, Any]:
    """Report local launcher presence and manual install options without probing accounts.

    The caller supplies device policy and the identity of its current client.
    Either can be used independently of the local launcher checks.
    """
    host = "linux" if sys.platform.startswith("linux") else sys.platform
    try:
        home = Path.home()
    except (OSError, RuntimeError):
        home = None
    providers = {}
    for name, (url, instructions) in _OPTIONAL_INSTALL.items():
        on_path = path = _optional_executable(name)
        if home is not None:
            # Adapters use the same search.
            search = find_windows_cli if host == "win32" else find_posix_cli
            path = search(name, path, get_platform().candidate_bin_dirs(home))
        source = None if path is None else "PATH" if path == on_path else "default install"
        # Managed Windows jobs start only .exe files, so a script launcher alone is not a usable CLI.
        launcher, launcher_source = None, None
        if path and host == "win32" and Path(path).suffix.lower() != ".exe":
            launcher, launcher_source, path, source = path, source, None, None
        ide_path = _antigravity_ide(host, home) if name == "agy" and path is None else None
        blocker = None
        if path is None:
            if installation_blocked:
                blocker = "device_policy"
            elif host not in instructions:
                blocker = "unsupported_platform"
        providers[name] = {
            "optional": True,
            "client_status": ("cli_found" if path else "launcher_only" if launcher else
                              "ide_only" if ide_path else "cli_missing"),
            "cli_path": path or launcher,
            "source": source or launcher_source,
            "ide_path": ide_path,
            "next_action": "verify_cli_and_account" if path else ("skip" if blocker else "offer_cli_install"),
            "blocker": blocker,
            "install_url": url if path is None else None,
            "guidance": instructions.get(host) if path is None and blocker is None else None,
        }
    return {
        "platform": host,
        "providers": providers,
        "fallback": {"action": "continue_with_initiating_client", "client": initiating_client},
    }


class OnboardingError(Exception):
    """A request that the panel reports with a catalog key and HTTP status."""

    def __init__(self, status: int, key: str) -> None:
        super().__init__(key)
        self.status = status


def _text(value: Any, limit: int = 240) -> str:
    return sanitize_persisted_text(value if isinstance(value, str) else None, limit) or ""


def _canonical(data: Any) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


@dataclass(frozen=True)
class Verification:
    checked_at: float
    profile_digest: str
    reason: str | None
    evidence: BillingEvidence | None = None
    context: NativeContext | None = None
    binding: str | None = None
    authenticated: bool | None = None
    installed: bool | None = None
    settings: tuple[str, ...] = ()


class OnboardingService:
    def __init__(self, engine: OksokoEngine, folders: WorkFolders | None) -> None:
        self.engine = engine
        self.folders = folders
        self._verified: dict[str, Verification] = {}
        self._verification_lock = threading.Lock()
        self._cache_path: Path | None = (
            None if getattr(engine.store, "_read_only", False)
            else (engine.paths.state_dir / "panel_verified_agents.json")
        )
        self._load_verified_cache()

    def _load_verified_cache(self) -> None:
        if self._cache_path is None:
            return
        platform = get_platform()
        try:
            fd = platform.open_nofollow(self._cache_path, os.O_RDONLY)
        except (FileNotFoundError, OSError, UnsafePathError):
            return
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return
            if not platform.verify_private_path(self._cache_path, info, 0, mode_mask=0o077):
                return
            handle = os.fdopen(fd, "r", encoding="utf-8")
            fd = -1
            with handle:
                raw = json.loads(handle.read(65536))
        except (OSError, ValueError, UnsafePathError):
            return
        finally:
            if fd >= 0:
                os.close(fd)
        if not isinstance(raw, dict):
            return
        now_wall = time.time()
        now_mono = time.monotonic()
        loaded: dict[str, Verification] = {}
        for name, item in raw.items():
            if not isinstance(name, str) or not isinstance(item, dict):
                continue
            profile = self.engine.registry.get_profile(name)
            if profile is None:
                continue
            if item.get("authenticated") is not True or item.get("installed") is False:
                continue
            checked_epoch = item.get("checked_at_epoch")
            if not isinstance(checked_epoch, (int, float)):
                continue
            age = now_wall - float(checked_epoch)
            if age < 0 or age >= VERIFICATION_TTL:
                continue
            digest = item.get("profile_digest")
            if digest != self._profile_digest(profile):
                continue
            mode = item.get("mode")
            raw_account = item.get("account")
            raw_account_ev = item.get("account_evidence")
            valid_account = raw_account if (isinstance(raw_account, str) and len(raw_account) == 64 and all(c in "0123456789abcdef" for c in raw_account)) else None
            valid_account_ev = raw_account_ev if (isinstance(raw_account_ev, str) and len(raw_account_ev) == 64 and all(c in "0123456789abcdef" for c in raw_account_ev)) else None
            evidence = BillingEvidence(
                mode=mode,
                provenance=str(item.get("provenance") or "cached"),
                account=valid_account,
                account_evidence=valid_account_ev,
                profile_only=bool(item.get("profile_only", False)) and mode == "unknown",
            ) if isinstance(mode, str) else None
            loaded[name] = Verification(
                checked_at=now_mono - age,
                profile_digest=digest,
                reason=item.get("reason") if isinstance(item.get("reason"), str) else None,
                evidence=evidence,
                context=None,
                binding=item.get("binding") if isinstance(item.get("binding"), str) else None,
                authenticated=item.get("authenticated") if isinstance(item.get("authenticated"), bool) else None,
                installed=item.get("installed") if isinstance(item.get("installed"), bool) else None,
            )
        self._verified = loaded

    def _save_verified_cache(self) -> None:
        if self._cache_path is None:
            return
        now_wall = time.time()
        now_mono = time.monotonic()
        payload: dict[str, dict[str, Any]] = {}
        for name, check in self._verified.items():
            if check.authenticated is not True or check.installed is False:
                continue
            age = max(0.0, now_mono - check.checked_at)
            if age >= VERIFICATION_TTL:
                continue
            payload[name] = {
                "checked_at_epoch": now_wall - age,
                "profile_digest": check.profile_digest,
                "reason": check.reason,
                "mode": check.evidence.mode if check.evidence is not None else None,
                "provenance": check.evidence.provenance if check.evidence is not None else None,
                "account_evidence": check.evidence.account_evidence if check.evidence is not None else None,
                "account": check.evidence.account if check.evidence is not None else None,
                "profile_only": bool(check.evidence.profile_only) if check.evidence is not None else False,
                "binding": check.binding,
                "authenticated": check.authenticated,
                "installed": check.installed,
            }
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".panel-verified-", dir=str(self._cache_path.parent))
            try:
                os.fchmod(fd, 0o600)
            except (AttributeError, OSError):
                pass
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle)
                os.replace(tmp_name, self._cache_path)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        except OSError:
            pass

    def _workspaces(self) -> list[dict[str, Any]]:
        return [
            {"id": project.project_id, "name": _text(project.name), "workspace_type": project.workspace_type.value}
            for project in self.engine.store.list_projects()
            if not is_conversation_project(project.canonical_path, self.engine.paths)
        ]

    def _profile_block(self, provider: str, profile: AgentProfile | None) -> str | None:
        if profile is None:
            return "unknown_profile"
        if not profile.enabled:
            return "disabled"
        if self.engine.registry.managed_execution_block(provider):
            return "discovery_only"
        return None

    def _verification_reason(self, name: str, profile: AgentProfile | None, check: Verification | None,
                             acks: dict[str, dict[str, str]]) -> str | None:
        block = self._profile_block(name, profile)
        if block:
            return block
        if check is None:
            return "billing_unverified"
        assert profile is not None
        if (time.monotonic() - check.checked_at >= VERIFICATION_TTL
                or check.profile_digest != self._profile_digest(profile)):
            return "verification_stale"
        if check.context is not None:
            try:
                check.context.verify()
            except ProviderContextError:
                return "verification_stale"
        if check.reason is not None:
            return check.reason
        assert check.evidence is not None
        denial = self.engine._billing_denial(name, acks, evidence=check.evidence)
        return denial[0] if denial else None

    def _profile_digest(self, profile: AgentProfile) -> str:
        data = profile.to_dict()
        adapter = self.engine.registry.get(profile.profile_id)
        if adapter is not None and adapter.config_root is not None:
            data["config_root"] = str(adapter.config_root)
        if registration_id := self.engine.auth_profile_registration_id(profile.profile_id):
            data["registration_id"] = registration_id
        return hashlib.sha256(_canonical(data)).hexdigest()

    def _discover(self, name: str, profile: AgentProfile) -> Verification:
        checked_at = time.monotonic()
        profile_digest = self._profile_digest(profile)
        reason = self._profile_block(name, profile)
        if reason is not None:
            return Verification(checked_at, profile_digest, reason)
        try:
            result = self.engine.discover_onboarding_billing(name)
        except ProviderSettingsOverrideError as exc:
            return Verification(checked_at, profile_digest, "settings_override", settings=exc.settings)
        except Exception:
            # Never expose CLI output, local account details or executable paths.
            return Verification(checked_at, profile_digest, "verification_failed")
        if result is None:
            return Verification(checked_at, profile_digest, "verification_failed")
        discovery, context = result
        evidence = discovery.billing
        if evidence.mode in {"paid", "paid_api"}:
            reason = "paid_session"
        elif not discovery.installed:
            reason = "provider_unavailable"
        elif not discovery.healthy or discovery.project_context_blocked:
            reason = "verification_failed"
        elif discovery.authenticated is not True and evidence.mode != "offline":
            reason = "billing_unverified" if evidence.mode == "unknown" else "sign_in_required"
        binding = hashlib.sha256(_canonical((
            profile_digest, discovery.binary_path, discovery.version,
            evidence.mode, evidence.provenance, evidence.account, evidence.account_evidence,
            context.account_context if context else None,
        ))).hexdigest()
        return Verification(checked_at, profile_digest, reason, evidence, context, binding,
                            discovery.authenticated, discovery.installed)

    def _provider(self, name: str, policy: RoutingPolicy, allowed: list[str], check: Verification | None,
                  acks: dict[str, dict[str, str]], *, include_discovery: bool = False) -> dict[str, Any]:
        profile = self.engine.registry.get_profile(name)
        agent = profile.agent if profile is not None else None
        sign_in = SIGN_IN.get(agent or "", GENERIC_SIGN_IN)
        reason = self._verification_reason(name, profile, check, acks)
        if reason is None:
            assert check is not None and check.evidence is not None
            if not policy.allows_billing_class(self.engine._provider_billing_class(name, None, evidence=check.evidence)):
                reason = "routing_policy"
        result = {
            "name": _text(name),
            "agent": _text(agent),
            "allowed": name in allowed,
            "sign_in": dict(sign_in),
            "admitted": reason is None,
            "reason": reason,
        }
        if reason == "settings_override" and check is not None and check.settings:
            result["conflicting_settings"] = list(check.settings)
        if include_discovery:
            current = check if reason not in {
                "verification_stale", "disabled", "unknown_profile", "discovery_only",
            } else None
            result.update(authenticated=current.authenticated if current else None,
                          installed=current.installed if current else None)
        return result

    def verify_signin(self, provider: str, profile: str | None) -> dict[str, Any]:
        name = profile or provider
        with self._verification_lock:
            self.engine.refresh_config()
            registered = self.engine.registry.get_profile(name)
            if registered is None or registered.agent != provider:
                return {"signed_in": False, "admitted": False, "code": "unknown_profile"}
            check = self._discover(name, registered)
            self._verified = {**self._verified, name: check}
            self._save_verified_cache()
            self.engine.refresh_config()
            registered = self.engine.registry.get_profile(name)
            if registered is not None and registered.agent != provider:
                registered = None
            config = load_global_config(self.engine.paths)
            reason = self._verification_reason(name, registered, check, config.billing_acks)
            signed_in = check.authenticated is True and reason not in {
                "verification_stale", "unknown_profile", "disabled", "discovery_only",
            }
            if reason is None and check.evidence is not None:
                policy = RoutingPolicy(config.routing_policy)
                if not policy.allows_billing_class(
                        self.engine._provider_billing_class(name, None, evidence=check.evidence)):
                    reason = "routing_policy"
                elif name not in config.allowed_providers:
                    reason = "not_allowed"
            return {"signed_in": signed_in, "admitted": reason is None and signed_in,
                    "code": reason or ("verified" if signed_in else "sign_in_required")}

    def forget_verification(self, name: str) -> None:
        with self._verification_lock:
            if name in self._verified:
                self._verified = {key: check for key, check in self._verified.items() if key != name}
                self._save_verified_cache()

    def verified_billing_binding(self, name: str) -> str | None:
        profile = self.engine.registry.get_profile(name)
        check = self._verified.get(name)
        if (profile is None or profile.agent not in SIGN_IN or check is None or check.reason is not None
                or check.authenticated is not True or check.evidence is None or check.evidence.mode != "unknown"):
            return None
        if self._verification_reason(name, profile, check, {}) in {None, "billing_unverified"}:
            return check.evidence.binding(profile)
        return None

    def verified_account_binding(self, name: str) -> str | None:
        """Return an opaque account pin from existing verified evidence, without probing again."""
        profile = self.engine.registry.get_profile(name)
        verified = self._verified if isinstance(self._verified, dict) else {}
        check = verified.get(name)
        if (profile is None or not isinstance(check, Verification) or check.reason is not None
                or check.authenticated is not True or check.evidence is None):
            return None
        acks = load_global_config(self.engine.paths).billing_acks
        if self._verification_reason(name, profile, check, acks) is not None:
            return None
        return check.evidence.verified_account_binding(profile)

    def routing_evidence(self, names: list[str], acks: dict[str, dict[str, str]]) -> dict[str, BillingEvidence]:
        verified = self._verified
        return {
            name: check.evidence
            for name in names
            if (check := verified.get(name)) is not None and check.evidence is not None
            and self._verification_reason(name, self.engine.registry.get_profile(name), check, acks) is None
        }

    def status(self, *, include_discovery: bool = False, project: ProjectRecord | None = None) -> dict[str, Any]:
        from oksoko.cli import _setup_check

        self.engine.refresh_config()
        config = load_global_config(self.engine.paths)
        allowed = project.allowed_providers if project is not None else config.allowed_providers
        policy = RoutingPolicy(project.routing_policy if project is not None else config.routing_policy)
        names = list(dict.fromkeys([*self.engine.registry.names(), *allowed]))
        verified = self._verified
        providers = [self._provider(name, policy, allowed, verified.get(name), config.billing_acks,
                                    include_discovery=include_discovery)
                     for name in names if PROVIDER_NAME.fullmatch(name)]
        workspaces = self._workspaces()
        return {
            "setup_check": _setup_check(),
            "optional_provider_discovery": discover_optional_providers(),
            "providers": providers,
            "allowed_providers": [_text(name) for name in allowed],
            "routing_policy": policy.value,
            "routing_policies": [item.value for item in RoutingPolicy],
            "workspace_types": [item.value for item in WorkspaceType],
            "workspaces": workspaces,
            "workspace_ready": bool(workspaces),
            "folder_picker": self.folders is not None,
            "credentials": "native_sign_in_only",
        }

    # -- plans -----------------------------------------------------------

    @staticmethod
    def _provider_names(providers: Any) -> list[str]:
        if (not isinstance(providers, list) or not 1 <= len(providers) <= MAX_PROVIDERS
                or not all(isinstance(item, str) and PROVIDER_NAME.fullmatch(item) for item in providers)
                or len(set(providers)) != len(providers)):
            raise OnboardingError(400, "error.onboarding_request")
        return providers

    def _profiles(self, providers: list[str]) -> dict[str, AgentProfile]:
        profiles = {}
        for name in providers:
            profile = self.engine.registry.get_profile(name)
            if profile is None:
                raise OnboardingError(400, "error.onboarding_provider")
            profiles[name] = profile
        return profiles

    def verify(self, data: Any, *, project: ProjectRecord | None = None) -> dict[str, Any]:
        started = time.monotonic()
        deadline = started + VERIFICATION_TIMEOUT
        if not isinstance(data, dict) or not {"providers"} <= data.keys() <= {"providers", "request_id"}:
            raise OnboardingError(400, "error.onboarding_request")
        response: dict[str, Any] = {}
        if "request_id" in data:
            request_id = data["request_id"]
            if not isinstance(request_id, str) or not VERIFY_REQUEST_ID.fullmatch(request_id):
                raise OnboardingError(400, "error.onboarding_request")
            response["request_id"] = request_id
        names = self._provider_names(data["providers"])
        stage = "waiting"

        def respond(status: str, results: list[dict[str, Any]]) -> dict[str, Any]:
            if "request_id" in response:
                response.update(status=status, stage=stage, elapsed_ms=int((time.monotonic() - started) * 1000))
            response["providers"] = results
            return response

        def timed_out() -> dict[str, Any]:
            return respond("timed_out", [
                {"name": name, "authenticated": None, "admitted": False, "routing_allowed": False,
                 "reason": "verification_timeout"} for name in names
            ])

        if not self._verification_lock.acquire(timeout=max(0, deadline - time.monotonic())):
            return timed_out()
        if time.monotonic() >= deadline:
            self._verification_lock.release()
            return timed_out()

        prepared: Future[tuple[dict[str, Verification], list[dict[str, Any]]] | None] = Future()
        request_finished = threading.Event()

        def prepare() -> tuple[dict[str, Verification], list[dict[str, Any]]] | None:
            nonlocal stage
            if time.monotonic() >= deadline:
                return None
            stage = "validation"
            self.engine.require_control_context()
            self.engine.refresh_config()
            if time.monotonic() >= deadline:
                return None
            profiles = self._profiles(names)
            if time.monotonic() >= deadline:
                return None
            stage = "discovery"
            checks = {}
            for name, profile in profiles.items():
                if time.monotonic() >= deadline:
                    return None
                checks[name] = self._discover(name, profile)

            if time.monotonic() >= deadline:
                return None
            stage = "admission"
            self.engine.refresh_config()
            config = load_global_config(self.engine.paths)
            policy = RoutingPolicy(project.routing_policy if project is not None else config.routing_policy)
            allowed = project.allowed_providers if project is not None else config.allowed_providers
            results = []
            for name, check in checks.items():
                if time.monotonic() >= deadline:
                    return None
                result = self._provider(name, policy, allowed, check, config.billing_acks,
                                        include_discovery=True)
                results.append({"name": name, "agent": result["agent"], "installed": result["installed"],
                                "authenticated": result["authenticated"],
                                "admitted": result["admitted"],
                                "routing_allowed": result["admitted"] and result["allowed"],
                                "reason": result["reason"]})
            current = time.monotonic()
            if current >= deadline:
                return None
            verified = {
                **{name: check for name, check in self._verified.items()
                   if current - check.checked_at < VERIFICATION_TTL and self.engine.registry.get(name) is not None},
                **checks,
            }
            return verified, results

        def run() -> None:
            try:
                prepared.set_result(prepare())
            except BaseException as exc:
                prepared.set_exception(exc)
            finally:
                # Serialize with approval and retries until both the request and any
                # in-flight probe finish. Only the request thread can publish evidence.
                request_finished.wait()
                self._verification_lock.release()

        try:
            threading.Thread(target=run, name="onboarding-verification", daemon=True).start()
        except BaseException:
            self._verification_lock.release()
            raise
        try:
            finished, _ = wait([prepared], timeout=max(0, deadline - time.monotonic()))
            if not finished or time.monotonic() >= deadline:
                return timed_out()
            batch = prepared.result()
            if batch is None:
                return timed_out()
            verified, results = batch
            if time.monotonic() >= deadline:
                return timed_out()
            self._verified = verified
            self._save_verified_cache()
            return respond("verified" if all(item["admitted"] for item in results) else "refused", results)
        finally:
            request_finished.set()

    def _request(self, data: Any) -> dict[str, Any]:
        if not isinstance(data, dict) or not data.keys() <= PLAN_FIELDS or "providers" not in data:
            raise OnboardingError(400, "error.onboarding_request")
        providers = self._provider_names(data["providers"])
        policy = data.get("routing_policy")
        if policy is None:
            policy = load_global_config(self.engine.paths).routing_policy
        if not isinstance(policy, str) or policy not in RoutingPolicy.__members__:
            raise OnboardingError(400, "error.onboarding_policy")
        preview = data.get("integration_preview", False)
        if not isinstance(preview, bool):
            raise OnboardingError(400, "error.onboarding_request")
        workspace = data.get("workspace")
        if workspace is not None:
            if (not isinstance(workspace, dict) or not workspace.keys() <= WORKSPACE_FIELDS
                    or not isinstance(workspace.get("folder"), str)):
                raise OnboardingError(400, "error.onboarding_request")
            kind = workspace.get("workspace_type", WorkspaceType.DEVELOPMENT.value)
            if not isinstance(kind, str) or kind not in {item.value for item in WorkspaceType}:
                raise OnboardingError(400, "error.onboarding_request")
            workspace = {"folder": workspace["folder"], "workspace_type": kind}
        return {"providers": list(providers), "routing_policy": policy,
                "workspace": workspace, "integration_preview": preview}

    def _build(self, data: Any, *, include_workspace_state: bool = False) -> dict[str, Any]:
        self.engine.refresh_config()
        project = None
        if isinstance(data, dict) and data.keys() == {"project_id", "add_provider"}:
            project_id = data["project_id"]
            if not isinstance(project_id, str) or not PROJECT_ID.fullmatch(project_id):
                raise OnboardingError(400, "error.invalid_project")
            self._provider_names([data["add_provider"]])
            project = self.engine.store.get_project(project_id)
            if project is None or is_conversation_project(project.canonical_path, self.engine.paths):
                raise OnboardingError(404, "error.project_removed")
            if self.folders is None:
                raise OnboardingError(503, "error.work_history")
            try:
                folder = Path(project.canonical_path).relative_to(self.folders.root.resolve())
            except ValueError:
                raise OnboardingError(409, "error.invalid_project") from None
            request = self._request({"providers": [data["add_provider"]], "routing_policy": project.routing_policy,
                                     "workspace": {"folder": folder.as_posix(),
                                                   "workspace_type": project.workspace_type.value}})
        else:
            request = self._request(data)
        engine = self.engine
        config = load_global_config(engine.paths)
        policy = RoutingPolicy(request["routing_policy"])

        workspace = None
        project_state = None
        if request["workspace"] is not None:
            if self.folders is None:
                raise OnboardingError(503, "error.work_history")
            binding = self.folders.bind(request["workspace"]["folder"])
            path = (self.folders.root / binding["path"]).resolve()
            existing = engine.store.get_project_by_path(path)
            if project is not None and existing != project:
                raise OnboardingError(409, "error.onboarding_stale")
            if existing is not None and is_conversation_project(existing.canonical_path, engine.paths):
                raise OnboardingError(400, "error.onboarding_request")
            workspace = {
                "folder": binding["path"],
                "workspace_type": request["workspace"]["workspace_type"],
                "action": "update" if existing else "register",
                "project_id": existing.project_id if existing else None,
                "protected_source": bool(engine.project_overlaps_installed_source(path)),
            }
            if existing is not None:
                project_state = engine.store.project_approval_state(existing)
            folder_identity = binding["identity"]
        else:
            folder_identity = None

        allowed_before = project_state["allowed_providers"] if project_state else list(config.allowed_providers)
        registered = set(engine.registry.names())
        if project is not None:
            allowed_after = list(dict.fromkeys([
                *(name for name in allowed_before if name in registered), data["add_provider"],
            ]))
        else:
            # Clients may copy the current allowlist into their request. Drop only
            # unknown entries already saved for this target.
            request["providers"] = [
                name for name in request["providers"] if name in registered or name not in allowed_before
            ]
            if not request["providers"]:
                raise OnboardingError(400, "error.onboarding_provider")
            allowed_after = list(request["providers"])
        self._profiles(request["providers"])

        verified = self._verified
        providers = [self._provider(name, policy, request["providers"], verified.get(name), config.billing_acks)
                     for name in request["providers"]]
        blockers = [{"provider": item["name"], "reason": item["reason"]} for item in providers if not item["admitted"]]
        if workspace and workspace["protected_source"]:
            blockers.append({"provider": None, "reason": "protected_source"})

        changes: dict[str, Any] = {
            "target": "workspace" if workspace else "global",
            "allowed_providers": {
                "before": allowed_before,
                "after": allowed_after,
            },
            "routing_policy": {
                "before": project_state["routing_policy"] if project_state else config.routing_policy,
                "after": policy.value,
            },
            "hard_quota_threshold_pct": {
                "before": config.hard_quota_threshold_pct,
                "after": config.hard_quota_threshold_pct,
            },
            # Native CLI configuration is never written by onboarding.
            "native_provider_configs": "unchanged",
        }
        plan: dict[str, Any] = {
            "version": PLAN_VERSION,
            "request": dict(data) if project is not None else request,
            "providers": providers,
            "blockers": blockers,
            "workspace": workspace,
            "changes": changes,
            "writes": "none",
        }
        if request["integration_preview"]:
            target = str(self.folders.root / workspace["folder"]) if workspace else "/path/to/your/project"
            plan["integration_preview"] = {"dry_run": True, **render_integration_dry_run(project_path=target)}
        state = {
            "global_allowed": list(config.allowed_providers),
            "global_policy": config.routing_policy,
            "global_hard_quota_threshold_pct": config.hard_quota_threshold_pct,
            "acks": {name: config.billing_acks.get(name) for name in request["providers"]},
            "verification": {name: (check.checked_at, check.binding)
                             for name in request["providers"] if (check := verified.get(name)) is not None},
            "project": project_state,
            "folder_identity": folder_identity,
        }
        material = {"plan": {key: plan[key] for key in ("version", "request", "providers", "blockers",
                                                          "workspace", "changes")}, "state": state}
        plan["digest"] = hashlib.sha256(_canonical(material)).hexdigest()
        if include_workspace_state and workspace is not None:
            plan["_approved_workspace"] = (folder_identity, project_state)
        return plan

    def plan(self, data: Any, *, include_workspace_state: bool = False) -> dict[str, Any]:
        try:
            return self._build(data, include_workspace_state=include_workspace_state)
        except FolderError as exc:
            raise OnboardingFolderError(str(exc)) from None

    def complete(self, data: Any) -> dict[str, Any]:
        if (not isinstance(data, dict) or data.keys() != {"plan", "digest", "approved"}
                or data["approved"] is not True or not isinstance(data["digest"], str)
                or not DIGEST.fullmatch(data["digest"])):
            raise OnboardingError(400, "error.onboarding_approval")
        self.engine.require_control_context()
        with self._verification_lock:
            return self._complete(data)

    def _approved_plan(self, data: dict[str, Any]) -> dict[str, Any]:
        try:
            plan = self.plan(data["plan"], include_workspace_state=True)
        except (OnboardingFolderError, ProjectIdentityError, LeaseConflictError):
            raise OnboardingError(409, "error.onboarding_stale") from None
        except OnboardingError as exc:
            if str(exc) == "error.project_removed":
                raise OnboardingError(409, "error.onboarding_stale") from None
            raise
        if plan["blockers"]:
            raise OnboardingError(409, "error.onboarding_blocked")
        if not hmac.compare_digest(plan["digest"], data["digest"]):
            raise OnboardingError(409, "error.onboarding_stale")
        return plan

    def _complete(self, data: dict[str, Any]) -> dict[str, Any]:
        plan = self._approved_plan(data)
        request = plan["request"]
        checked_names = [request["add_provider"]] if "add_provider" in request else request["providers"]
        for name, profile in self._profiles(checked_names).items():
            check = self._discover(name, profile)
            acks = load_global_config(self.engine.paths).billing_acks
            reason = self._verification_reason(name, self.engine.registry.get_profile(name), check, acks)
            if reason is not None or check.binding != self._verified[name].binding:
                self._verified = {key: value for key, value in self._verified.items() if key != name}
                key = "error.onboarding_blocked" if reason else "error.onboarding_stale"
                raise OnboardingError(409, key)
        # Revalidate settings, cached context and expiry after the native checks.
        plan = self._approved_plan(data)
        providers = plan["changes"]["allowed_providers"]["after"]
        policy = plan["changes"]["routing_policy"]["after"]
        engine = self.engine
        result: dict[str, Any] = {"digest": plan["digest"], "native_provider_configs": "unchanged"}

        def require_registered():
            engine.refresh_config()
            if not set(providers).issubset(engine.registry.names()):
                raise OnboardingError(409, "error.onboarding_stale")

        if plan["workspace"] is not None:
            assert self.folders is not None
            path = self.folders.root / plan["workspace"]["folder"]
            config = engine.refresh_config()

            @contextmanager
            def approval_lock():
                with global_config_lock(engine.paths):
                    require_registered()
                    yield

            try:
                project = engine.store.register_project(
                    path, allowed_providers=list(providers), routing_policy=policy,
                    workspace_type=WorkspaceType(plan["workspace"]["workspace_type"]),
                    auto_failover=config.auto_failover, auto_resume=config.auto_resume_default,
                    quota_reserves=config.quota_reserves, approved_workspace=plan["_approved_workspace"],
                    approval_lock=approval_lock(),
                )
            except (ProjectApprovalChanged, ProjectIdentityError, LeaseConflictError):
                raise OnboardingError(409, "error.onboarding_stale") from None
            result["workspace"] = {"project_id": project.project_id, "name": _text(project.name),
                                   "workspace_type": project.workspace_type.value}
            project_id = project.project_id
        else:
            expected_allowed = plan["changes"]["allowed_providers"]["before"]
            expected_policy = plan["changes"]["routing_policy"]["before"]
            expected_threshold = plan["changes"]["hard_quota_threshold_pct"]["before"]

            def apply_approved(config):
                require_registered()
                if (config.allowed_providers != expected_allowed or config.routing_policy != expected_policy
                        or config.hard_quota_threshold_pct != expected_threshold):
                    raise OnboardingError(409, "error.onboarding_changed")
                config.allowed_providers = list(providers)
                config.routing_policy = policy
                return config

            config = update_global_config(engine.paths, apply_approved)
            engine.config = engine.router.config = config
            project_id = None
        engine.store.append_event(
            "onboarding.completed", "oksoko.web",
            {"digest": plan["digest"], "target": plan["changes"]["target"],
             "allowed_providers": list(providers), "routing_policy": policy},
            project_id=project_id,
        )
        result.update({"allowed_providers": list(providers),
                       "routing_policy": policy})
        return result


class OnboardingFolderError(Exception):
    """The selected workspace folder cannot be used; message is service text."""
