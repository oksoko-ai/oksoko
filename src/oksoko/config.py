"""XDG-compliant global and per-project configuration management for Oksoko."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import InitVar, asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from oksoko.auth_profiles import AuthProfileError, parse_auth_profiles
from oksoko.fleets import parse_fleet_members, parse_fleets, validate_fleet_name
from oksoko.free_tier import free_tier_endpoint, protect_credential_env
from oksoko.models import MAX_SQLITE_INTEGER, RoutingPolicy, validate_worker_limit
from oksoko.opencode_models import validate_model_pin
from oksoko.platform import PlatformAdapter, configured_xdg_path, get_platform
from oksoko.security import SecurityError, redact_secrets, validate_option_operand
from oksoko.state_ownership import ensure_roots, inspect_roots, runtime_guard

CONVERSATION_WORKSPACE_NAME = "general_chat"
MCP_ROOTS_ENV = "OKSOKO_MCP_ROOTS_SHA256"
SHARED_DEFAULT_STATUSLINE_STATE_ENV = "OKSOKO_CLAUDE_DEFAULT_STATUSLINE_STATE_DIR"
DEFAULT_PROVIDERS = ["claude", "codex"]
PLUGIN_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
PLUGIN_PERMISSIONS = frozenset({"subprocess", "workspace_read", "workspace_write", "network"})
DEFAULT_SENSITIVE_EXCLUDES = [
    ".oksoko-restore",
    ".env",
    ".env.*",
    "*.pem",
    "*.p12",
    "credentials.json",
    ".secrets",
    ".secrets.*",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    ".ssh",
    "*.pfx",
    "*.jks",
    "*.kdbx",
    "*.pkcs12",
    ".npmrc",
    ".pypirc",
    ".netrc",
    ".git-credentials",
    ".pgpass",
    ".aws/credentials",
    "*/.aws/credentials",
    ".docker/config.json",
    "*/.docker/config.json",
    ".kube/config",
    "*/.kube/config",
]


@dataclass(frozen=True)
class OksokoPaths:
    config_dir: Path
    data_dir: Path
    state_dir: Path
    platform_adapter: InitVar[PlatformAdapter | None] = None

    def __post_init__(self, platform_adapter: PlatformAdapter | None) -> None:
        platform = platform_adapter or get_platform()
        for name in ("config_dir", "data_dir", "state_dir"):
            directory = getattr(self, name)
            object.__setattr__(self, name, platform.canonical_state_path(directory))

    def delivery_location(self, project_id: str, task_id: str | None = None,
                          *, recorded: Path | None = None) -> Path:
        """Accept aliases for the configured state root, with no links below it."""
        parts = ("deliverables", project_id) if task_id is None else ("deliverables", project_id, task_id)
        for part in parts:
            if not part or Path(part).name != part or part in (".", ".."):
                raise ValueError("Invalid delivery location")
        target = self.state_dir.joinpath(*parts)
        platform = get_platform()
        if recorded is not None:
            if platform.os_family == "windows":
                matches = (recorded.is_absolute() and platform.path_is_within(recorded, target)
                           and platform.path_is_within(target, recorded))
                if matches:
                    try:
                        platform.lstat(recorded)
                    except FileNotFoundError:
                        pass
            else:
                matches = (recorded.is_absolute() and recorded.parts[-len(parts):] == parts
                           and recorded.parents[len(parts) - 1].resolve() == self.state_dir)
            if not matches:
                raise ValueError("Recorded delivery is outside its task location")
        for directory in (self.state_dir, *(self.state_dir.joinpath(*parts[:i]) for i in range(1, len(parts) + 1))):
            try:
                mode = platform.lstat(directory).st_mode
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(mode):
                raise ValueError("Unsafe delivery directory")
        return target

    @property
    def config_file(self) -> Path:
        return self.config_dir / "config.json"

    @property
    def db_file(self) -> Path:
        return self.data_dir / "state.db"

    @property
    def conversation_workspace_dir(self) -> Path:
        return self.state_dir / CONVERSATION_WORKSPACE_NAME

    def is_conversation_workspace(self, path: str | Path) -> bool:
        return get_platform().path_is_within(Path(path), self.conversation_workspace_dir)

    @property
    def logs_dir(self) -> Path:
        return self.state_dir / "logs"

    @property
    def locks_dir(self) -> Path:
        return self.state_dir / "locks"

    @property
    def worktrees_dir(self) -> Path:
        return self.state_dir / "worktrees"

    @property
    def deliverables_dir(self) -> Path:
        return self.state_dir / "deliverables"

    def ensure_all(self) -> None:
        ensure_roots(self)

    def describe(self) -> list[dict[str, Any]]:
        platform = get_platform()
        if platform.os_family == "windows":
            config_env = "APPDATA" if configured_xdg_path(os.environ, "APPDATA") else "LOCALAPPDATA"
            env_names = {"config": config_env, "data": "LOCALAPPDATA", "state": "LOCALAPPDATA"}
        else:
            env_names = {"config": "XDG_CONFIG_HOME", "data": "XDG_DATA_HOME", "state": "XDG_STATE_HOME"}
        return [root.to_dict(
            "OKSOKO_HOME" if os.environ.get("OKSOKO_HOME") else
            env_names[root.kind] if configured_xdg_path(os.environ, env_names[root.kind]) else "platform",
        ) for root in inspect_roots(self)]


_WRAPPER_MARKER = "# OKSOKO-MANAGED-WRAPPER"
_XDG_PATH_ENV_NAMES = ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")
_home_warning_emitted = False


@dataclass(frozen=True)
class HomeMismatch:
    """The process HOME differs from the Oksoko installation owner's home."""

    owner_home: Path
    current_home: str | None
    source: str  # "wrapper" (install-recorded) or "passwd"

    def message(self) -> str:
        current = "is unset" if self.current_home is None else "differs from the installation owner's home"
        return (f"oksoko: warning: HOME {current}; using {str(self.owner_home)[:240]} for Oksoko state and provider "
                "paths. Set OKSOKO_HOME or XDG_CONFIG_HOME/XDG_DATA_HOME/XDG_STATE_HOME to choose another location.")


def explicit_path_env(env: Mapping[str, str] | None = None) -> bool:
    """Whether the caller explicitly chose Oksoko state locations (these always win)."""
    source = os.environ if env is None else env
    return configured_xdg_path(source, "OKSOKO_HOME") is not None or any(
        configured_xdg_path(source, name) is not None for name in _XDG_PATH_ENV_NAMES
    )


def wrapper_owner_home(argv0: str | None = None) -> Path | None:
    """Owner home recorded by a managed ``<home>/.local/bin/oksoko`` wrapper (the install.sh location)."""
    if os.name == "nt":
        return None
    raw = sys.argv[0] if argv0 is None and sys.argv else argv0
    if not raw:
        return None
    path = Path(os.path.abspath(raw))
    if path.name != "oksoko" or path.parent.name != "bin" or path.parent.parent.name != ".local":
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022
                    or info.st_uid not in (os.getuid(), 0)):
                return None
            head = stream.read(256).decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    if head[:2] != ["#!/bin/sh", _WRAPPER_MARKER]:
        return None
    owner = path.parents[2]
    return owner if owner.is_absolute() and owner != Path(owner.anchor) else None


def passwd_home() -> Path | None:
    try:
        import pwd
        home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError, OSError):
        return None
    return home if home.is_absolute() else None


def detect_home_mismatch(
    env: Mapping[str, str] | None = None,
    *,
    owner_home: Path | None = None,
    argv0: str | None = None,
    use_passwd: bool = False,
) -> HomeMismatch | None:
    """Detect HOME drift. Returns None when explicit overrides exist or HOME matches the owner."""
    source = os.environ if env is None else env
    if explicit_path_env(source):
        return None
    origin = "wrapper"
    owner = owner_home or wrapper_owner_home(argv0)
    if owner is None and use_passwd:
        owner, origin = passwd_home(), "passwd"
    if owner is None:
        return None
    current = source.get("HOME") or None
    if current is not None:
        try:
            if os.path.realpath(current) == os.path.realpath(owner):
                return None
        except (OSError, ValueError):
            pass
    return HomeMismatch(owner, current, origin)


def restore_install_owner_home() -> HomeMismatch | None:
    """Through the managed wrapper with a drifted HOME: restore the owner's HOME and warn once on stderr."""
    global _home_warning_emitted
    mismatch = detect_home_mismatch()
    if mismatch is None or mismatch.source != "wrapper":
        return None
    os.environ["HOME"] = str(mismatch.owner_home)
    if not _home_warning_emitted:
        _home_warning_emitted = True
        try:
            print(mismatch.message(), file=sys.stderr)
        except OSError:
            pass
    return mismatch


def linux_state_dirs(
    plat: PlatformAdapter, argv0: str | None = None, *, env: Mapping[str, str] | None = None,
) -> tuple[Path, Path, Path]:
    """Use the wrapper owner's defaults independently for each missing XDG directory."""
    source = os.environ if env is None else env
    owner = wrapper_owner_home(argv0)
    home = owner or Path(source.get("HOME") or Path.home()).absolute()
    return plat.resolve_dirs(home, source)


def mcp_roots_fingerprint(roots: tuple[Path, Path, Path]) -> str:
    return hashlib.sha256(json.dumps(list(map(str, roots))).encode()).hexdigest()


def macos_mcp_environment(roots: tuple[Path, Path, Path]) -> dict[str, str]:
    """Bind each macOS launch to its roots, replacing any inherited fingerprint."""
    config, data, state = roots
    root = config.parent
    if roots == (root / "config", root / "data", root / "state"):
        return {"OKSOKO_HOME": str(root), MCP_ROOTS_ENV: mcp_roots_fingerprint(roots)}
    return {
        "OKSOKO_HOME": "",
        "XDG_CONFIG_HOME": str(config.parent) if config.name == "oksoko" else "",
        "XDG_DATA_HOME": str(data.parent) if data.name == "oksoko" else "",
        "XDG_STATE_HOME": str(state.parent),
        MCP_ROOTS_ENV: mcp_roots_fingerprint(roots),
    }


def validated_macos_mcp_environment(paths: OksokoPaths) -> dict[str, str]:
    """Verify native roots against the installation before clearing inherited overrides."""
    platform = get_platform()
    roots = (paths.config_dir, paths.data_dir, paths.state_dir)
    env = macos_mcp_environment(roots)
    if env["OKSOKO_HOME"]:
        return env
    pins = {name: value for name, value in env.items() if name.startswith("XDG_") and value}
    resolved = platform.resolve_dirs(Path.home(), {**os.environ, **pins})
    if (configured_xdg_path(os.environ, "OKSOKO_HOME") is not None
            or tuple(map(platform.canonical_state_path, resolved)) != roots):
        raise ValueError("Cannot reproduce macOS application roots for MCP")
    return env


def resolve_paths(
    base_dir: Path | None = None,
    *,
    platform_adapter: PlatformAdapter | None = None,
) -> OksokoPaths:
    """Resolve OS-appropriate directories via PlatformAdapter, honoring OKSOKO_HOME."""
    plat = platform_adapter or get_platform()
    if base_dir is not None:
        root = plat.canonical_state_path(base_dir, resolve_leaf=True)
        return OksokoPaths(root / "config", root / "data", root / "state", platform_adapter=plat)

    restore_install_owner_home()
    override = os.environ.get("OKSOKO_HOME")
    if override and plat.os_family != "windows" and Path(override).is_absolute():
        root = Path(override).expanduser().resolve()
        return OksokoPaths(root / "config", root / "data", root / "state", platform_adapter=plat)

    if plat.os_family == "linux":
        return OksokoPaths(*linux_state_dirs(plat), platform_adapter=plat)
    config_dir, data_dir, state_dir = plat.resolve_dirs(Path.home(), os.environ)
    return OksokoPaths(config_dir, data_dir, state_dir, platform_adapter=plat)


def shared_default_claude_statusline_state() -> Path | None:
    reference = os.environ.get(SHARED_DEFAULT_STATUSLINE_STATE_ENV)
    if not reference or os.environ.get("CLAUDE_CONFIG_DIR"):
        return None
    path = Path(reference)
    return path if path.is_absolute() else None


def _parse_registered_plugins(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict):
        raise ValueError("Config field 'registered_plugins' must be a JSON object")
    plugins: dict[str, dict[str, Any]] = {}
    string_fields = {"name", "executable", "sha256", "contract_version", "registered_at"}
    for name, descriptor in raw.items():
        if not isinstance(name, str) or not PLUGIN_NAME_RE.fullmatch(name):
            raise ValueError("Invalid external adapter name")
        if (
            not isinstance(descriptor, dict)
            or descriptor.keys() != string_fields | {"declared_permissions"}
            or any(not isinstance(descriptor[key], str) for key in string_fields)
            or descriptor["name"] != name
        ):
            raise ValueError(f"Invalid external adapter descriptor for {name!r}")
        executable = Path(descriptor["executable"])
        if (
            executable.anchor != "/"
            or ".." in executable.parts
            or "\0" in descriptor["executable"]
            or str(executable) != descriptor["executable"]
        ):
            raise ValueError("External adapter executable must have a canonical absolute path")
        if not re.fullmatch(r"[0-9a-f]{64}", descriptor["sha256"]):
            raise ValueError("Invalid external adapter SHA-256 digest")
        if not re.fullmatch(r"[0-9]{1,8}\.[0-9]{1,8}", descriptor["contract_version"]):
            raise ValueError("Invalid external adapter contract version (expected MAJOR.MINOR)")
        permissions = descriptor["declared_permissions"]
        if (
            not isinstance(permissions, list)
            or len(permissions) > len(PLUGIN_PERMISSIONS)
            or any(not isinstance(p, str) or p not in PLUGIN_PERMISSIONS for p in permissions)
            or len(set(permissions)) != len(permissions)
        ):
            allowed = ", ".join(sorted(PLUGIN_PERMISSIONS))
            raise ValueError(f"External adapter permissions must be distinct and selected from: {allowed}")
        if datetime.fromisoformat(descriptor["registered_at"]).tzinfo is None:
            raise ValueError("External adapter registration timestamp must include a timezone")
        plugins[name] = {**descriptor, "declared_permissions": list(permissions)}
    return plugins


@dataclass
class GlobalConfig:
    allowed_providers: list[str] = field(default_factory=lambda: list(DEFAULT_PROVIDERS))
    provider_priority: list[str] = field(default_factory=lambda: list(DEFAULT_PROVIDERS))
    routing_policy: str = "SMART_ROUTING"
    auto_failover: bool = True
    auto_resume_default: bool = False
    allow_paid_api_fallback: bool = False
    quota_reserves: dict[str, float] = field(default_factory=dict)
    proactive_warn_pct: float = 20.0
    proactive_soft_stop_pct: float = 10.0
    proactive_handover_pct: float = 5.0
    default_timeout_seconds: int = 600
    max_retries: int = 2
    max_delegation_depth: int = 1
    max_concurrent_tasks: int = 2  # Accepted for compatibility; currently unused.
    max_output_bytes: int = 262_144  # 256 KiB per stream
    os_readonly_sandbox: bool = False
    sensitive_excludes: list[str] = field(default_factory=lambda: list(DEFAULT_SENSITIVE_EXCLUDES))
    disabled_adapters: list[str] = field(default_factory=list)
    adapter_configs: dict[str, dict[str, Any]] = field(default_factory=dict)
    billing_acks: dict[str, dict[str, str]] = field(default_factory=dict)
    # v0.2 multi-profile auth binding (docs/archive/MULTI_PROFILE_AUTH_BINDING.md).
    auth_profiles: dict[str, dict[str, str]] = field(default_factory=dict)
    auth_profile_registration_ids: dict[str, str] = field(default_factory=dict)
    cross_account_failover: bool = False
    route_named_accounts: bool = False
    agy_model: str = "default"
    max_parallel_workers: int = 2
    max_parallel_workers_per_pool: int = 1
    enable_offline_process_adapter: bool = False
    registered_plugins: dict[str, dict[str, Any]] = field(default_factory=dict)
    hard_quota_threshold_pct: float | None = None
    fleets: dict[str, list[str]] = field(default_factory=dict)
    opencode_model: str = "default"
    opencode_binary: str | None = None

    def __post_init__(self) -> None:
        validate_model_pin(self.opencode_model)
        if self.opencode_binary is not None and (
            not isinstance(self.opencode_binary, str) or "\x00" in self.opencode_binary
            or not Path(self.opencode_binary).is_absolute()
        ):
            raise ValueError("Config field 'opencode_binary' must be an absolute path or null")
        threshold = self.hard_quota_threshold_pct
        if threshold is not None:
            if type(threshold) not in (int, float) or not 0 <= threshold <= 100:
                raise ValueError("Config field 'hard_quota_threshold_pct' must be null or a number from 0 to 100")
            self.hard_quota_threshold_pct = float(threshold)
        validate_worker_limit(self.max_parallel_workers, "max_parallel_workers")
        validate_worker_limit(self.max_parallel_workers_per_pool, "max_parallel_workers_per_pool")
        self.local_adapter_configs()
        self.free_tier_adapter_configs()
        self.api_adapter_configs()

    def api_adapter_configs(self) -> dict[str, dict[str, str]]:
        from oksoko.adapters.registry import API_ADAPTERS, api_adapter_settings

        return {name: api_adapter_settings(name, self.adapter_configs[name])
                for name in API_ADAPTERS if name in self.adapter_configs}

    def local_adapter_configs(self) -> dict[str, dict[str, Any]]:
        """Return the explicitly enabled configurations for built-in local adapters."""
        from oksoko.adapters.local_openai import LocalModelLimits

        limit_fields = {"max_concurrency", "max_concurrent_requests", "max_model_memory_gb", "model_memory_gb"}
        enabled = {}
        for name, settings in self.adapter_configs.items():
            if not name.startswith("local-"):
                continue
            if settings.keys() - {"enabled", "base_url", "model", "max_request_bytes", "max_response_bytes"} - limit_fields:
                raise ValueError("Unknown field in local adapter configuration")
            LocalModelLimits.from_settings(**{key: settings[key] for key in limit_fields & settings.keys()})
            base_url = settings.get("base_url")
            model = settings.get("model")
            if isinstance(base_url, str) and (set("@?#") & set(base_url) or redact_secrets(base_url) != base_url):
                raise ValueError("Local adapter base URL must not contain credentials, a query, or a fragment")
            if isinstance(model, str) and redact_secrets(model) != model:
                raise ValueError("Invalid local adapter model")
            if self._strict_bool(settings, "enabled", False):
                if not all(isinstance(settings.get(key), str) and settings[key] for key in ("base_url", "model")):
                    raise ValueError("Enabled local adapter requires a base_url and model")
                enabled[name] = {key: value for key, value in settings.items() if key != "enabled"}
        return enabled

    def free_tier_adapter_configs(self) -> dict[str, dict[str, Any]]:
        """Load explicitly enabled free-tier entries from the local adapter catalog."""
        enabled = {}
        for name, settings in self.adapter_configs.items():
            if not name.startswith("free-"):
                continue
            if not re.fullmatch(r"free-[a-z0-9][a-z0-9_-]{0,57}", name):
                raise ValueError("Invalid free-tier adapter name")
            if settings.keys() - {
                "enabled", "base_url", "model", "credential_env",
                "max_concurrency", "max_request_bytes", "max_response_bytes",
            }:
                raise ValueError("Unknown field in free-tier adapter configuration")
            if "base_url" in settings:
                free_tier_endpoint(settings["base_url"])
            if "model" in settings:
                model = settings["model"]
                if not isinstance(model, str) or len(model) > 256 or redact_secrets(model) != model:
                    raise ValueError("Invalid free-tier adapter model")
                try:
                    validate_option_operand(model, "model")
                except SecurityError:
                    raise ValueError("Invalid free-tier adapter model") from None
            for field_name, limit in (("max_concurrency", 1024), ("max_request_bytes", 4 * 1024 * 1024),
                                      ("max_response_bytes", 4 * 1024 * 1024)):
                if field_name in settings:
                    value = settings[field_name]
                    if type(value) is not int or not 1 <= value <= limit:
                        raise ValueError(f"Invalid free-tier adapter {field_name}")
            if "credential_env" in settings:
                protect_credential_env(settings["credential_env"])
            if self._strict_bool(settings, "enabled", False):
                if not {"base_url", "model", "credential_env"} <= settings.keys():
                    raise ValueError("Enabled free-tier adapter requires base_url, model and credential_env")
                enabled[name] = {key: value for key, value in settings.items() if key != "enabled"}
        return enabled

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @staticmethod
    def _strict_bool(data: dict[str, Any], key: str, default: bool) -> bool:
        if key not in data:
            return default
        val = data[key]
        if not isinstance(val, bool):
            raise ValueError(
                f"Config field {key!r} must be a boolean (true/false), got {type(val).__name__}"
            )
        return val

    @staticmethod
    def _strict_float(data: dict[str, Any], key: str, default: float) -> float:
        if key not in data:
            return default
        val = data[key]
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
            raise ValueError(
                f"Config field {key!r} must be a finite number, got {val!r}"
            )
        return float(val)

    @staticmethod
    def _strict_int(data: dict[str, Any], key: str, default: int) -> int:
        if key not in data:
            return default
        val = data[key]
        if type(val) is not int or not 0 <= val <= MAX_SQLITE_INTEGER:
            raise ValueError(f"Config field {key!r} must be a nonnegative, signed 64-bit integer")
        return val

    @staticmethod
    def _strict_str_list(data: dict[str, Any], key: str, default: list[str]) -> list[str]:
        if key not in data:
            return list(default)
        val = data[key]
        if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
            raise ValueError(
                f"Config field {key!r} must be a JSON array of strings, got {type(val).__name__}"
            )
        return list(val)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GlobalConfig:
        unknown = data.keys() - {item.name for item in fields(cls)}
        if unknown:
            names = redact_secrets(", ".join(sorted(unknown)))
            raise ValueError(
                f"Unknown global configuration fields: {names}. "
                "A newer Oksoko may have written this configuration. "
                "Restart this process with the newer Oksoko version."
            )
        defaults = cls()
        agy_model = _validate_agy_model(data.get("agy_model", defaults.agy_model))
        reserves_raw = data.get("quota_reserves", {})
        if not isinstance(reserves_raw, dict):
            raise ValueError("Config field 'quota_reserves' must be a JSON object")
        reserves: dict[str, float] = {}
        for k, v in reserves_raw.items():
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"Quota reserve for {k!r} must be a finite number")
            reserves[str(k)] = max(0.0, min(95.0, float(v)))
        adapter_cfgs_raw = data.get("adapter_configs", {})
        if not isinstance(adapter_cfgs_raw, dict) or not all(
            isinstance(v, dict) for v in adapter_cfgs_raw.values()
        ):
            raise ValueError("Config field 'adapter_configs' must be a JSON object of objects")
        acknowledgements = data.get("billing_acks", {})
        if not isinstance(acknowledgements, dict) or any(
            not isinstance(key, str) or not isinstance(value, dict)
            or set(value) != {"binding", "confirmed_at"}
            or any(not isinstance(field, str) for field in value.values())
            for key, value in acknowledgements.items()
        ):
            raise ValueError("Config field 'billing_acks' must contain scoped acknowledgement records")
        try:
            profiles = parse_auth_profiles(data.get("auth_profiles", {}))
        except AuthProfileError as exc:
            raise ValueError(str(exc)) from exc
        registration_ids = data.get("auth_profile_registration_ids", {})
        if not isinstance(registration_ids, dict) or any(
            name not in profiles or not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value)
            for name, value in registration_ids.items()
        ):
            raise ValueError("Config field 'auth_profile_registration_ids' must identify registered profiles")
        routing_raw = data.get("routing_policy", defaults.routing_policy)
        if not isinstance(routing_raw, str):
            raise ValueError("Config field 'routing_policy' must be a string")
        try:
            RoutingPolicy(routing_raw)
        except ValueError as exc:
            raise ValueError(f"Invalid routing_policy: {routing_raw!r}") from exc
        if cls._strict_bool(data, "allow_paid_api_fallback", False):
            raise ValueError("Config field 'allow_paid_api_fallback' must be false in v0.1")
        timeout_s = cls._strict_int(data, "default_timeout_seconds", defaults.default_timeout_seconds)
        max_ret = cls._strict_int(data, "max_retries", defaults.max_retries)
        max_depth = cls._strict_int(data, "max_delegation_depth", defaults.max_delegation_depth)
        max_conc = cls._strict_int(data, "max_concurrent_tasks", defaults.max_concurrent_tasks)
        max_out = cls._strict_int(data, "max_output_bytes", defaults.max_output_bytes)
        if timeout_s <= 0 or max_ret < 0 or max_depth < 0 or max_conc <= 0 or max_out <= 0:
            raise ValueError("Numeric config limits must be positive (max_retries/max_delegation_depth >= 0)")
        return cls(
            allowed_providers=cls._strict_str_list(data, "allowed_providers", defaults.allowed_providers),
            provider_priority=cls._strict_str_list(data, "provider_priority", defaults.provider_priority),
            routing_policy=routing_raw,
            auto_failover=cls._strict_bool(data, "auto_failover", defaults.auto_failover),
            auto_resume_default=cls._strict_bool(
                data, "auto_resume_default", defaults.auto_resume_default
            ),
            allow_paid_api_fallback=False,
            quota_reserves=reserves,
            hard_quota_threshold_pct=data.get("hard_quota_threshold_pct"),
            proactive_warn_pct=cls._strict_float(data, "proactive_warn_pct", defaults.proactive_warn_pct),
            proactive_soft_stop_pct=cls._strict_float(
                data, "proactive_soft_stop_pct", defaults.proactive_soft_stop_pct
            ),
            proactive_handover_pct=cls._strict_float(
                data, "proactive_handover_pct", defaults.proactive_handover_pct
            ),
            default_timeout_seconds=timeout_s,
            max_retries=max_ret,
            max_delegation_depth=max_depth,
            max_concurrent_tasks=max_conc,
            max_output_bytes=max_out,
            sensitive_excludes=cls._strict_str_list(data, "sensitive_excludes", defaults.sensitive_excludes),
            disabled_adapters=cls._strict_str_list(data, "disabled_adapters", []),
            adapter_configs=dict(adapter_cfgs_raw),
            billing_acks=dict(acknowledgements),
            auth_profiles={name: spec.to_dict() for name, spec in profiles.items()},
            auth_profile_registration_ids=dict(registration_ids),
            os_readonly_sandbox=cls._strict_bool(data, "os_readonly_sandbox", defaults.os_readonly_sandbox),
            cross_account_failover=cls._strict_bool(
                data, "cross_account_failover", defaults.cross_account_failover
            ),
            route_named_accounts=cls._strict_bool(
                data, "route_named_accounts", defaults.route_named_accounts
            ),
            agy_model=agy_model,
            opencode_model=data.get("opencode_model", defaults.opencode_model),
            opencode_binary=data.get("opencode_binary", defaults.opencode_binary),
            max_parallel_workers=data.get("max_parallel_workers", defaults.max_parallel_workers),
            max_parallel_workers_per_pool=data.get(
                "max_parallel_workers_per_pool", defaults.max_parallel_workers_per_pool
            ),
            enable_offline_process_adapter=cls._strict_bool(data, "enable_offline_process_adapter", False),
            registered_plugins=_parse_registered_plugins(data.get("registered_plugins", {})),
            fleets=parse_fleets(data.get("fleets", {})),
        )


def load_global_config(paths: OksokoPaths) -> GlobalConfig:
    platform = get_platform()
    if platform.os_family == "windows":
        try:
            info = platform.lstat(paths.config_file)
        except FileNotFoundError:
            return GlobalConfig()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not platform.verify_owned_path(paths.config_file, info)):
            raise ValueError(f"Cannot verify Windows configuration ownership: {paths.config_file}")
    if not paths.config_file.exists():
        return GlobalConfig()
    try:
        data = json.loads(paths.config_file.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise ValueError(f"Cannot read Oksoko configuration at {paths.config_file}") from exc
    if not isinstance(data, dict):
        raise ValueError("Oksoko configuration must be a JSON object")
    return GlobalConfig.from_dict(data)


@contextmanager
def global_config_lock(paths: OksokoPaths):
    with runtime_guard(paths):
        paths.ensure_all()
        plat = get_platform()
        lock_path = paths.config_dir / ".config.lock"
        fd = plat.open_nofollow(lock_path, os.O_RDWR | os.O_CREAT, nonblocking=True)
        with os.fdopen(fd, "r+") as lock_fh:
            if not stat.S_ISREG(os.fstat(lock_fh.fileno()).st_mode):
                raise ValueError("Oksoko configuration lock is not a regular file")
            plat.lock_file(lock_fh)
            try:
                yield
            finally:
                plat.unlock_file(lock_fh)


def _write_global_config(paths: OksokoPaths, config: GlobalConfig) -> None:
    if config.allow_paid_api_fallback is not False:
        raise ValueError("Config field 'allow_paid_api_fallback' must be false in v0.1")
    fd, tmp_name = tempfile.mkstemp(dir=paths.config_dir, prefix=".config-", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(json.dumps(config.to_dict(), indent=2, sort_keys=True) + "\n")
            out.flush()
            os.fsync(out.fileno())
        platform = get_platform()
        if platform.os_family == "windows":
            from oksoko._windows import move

            platform.verified_acl(tmp)
            try:
                existing = platform.lstat(paths.config_file)
            except FileNotFoundError:
                existing = None
            if existing is not None and (not stat.S_ISREG(existing.st_mode) or existing.st_nlink != 1
                                         or not platform.verify_owned_path(paths.config_file, existing)):
                raise ValueError(f"Cannot verify Windows configuration ownership: {paths.config_file}")
            move(tmp, paths.config_file, replace=existing is not None)
        else:
            os.replace(tmp, paths.config_file)
            directory = platform.open_directory(paths.config_dir, nofollow=False)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        tmp.unlink(missing_ok=True)


def save_global_config(paths: OksokoPaths, config: GlobalConfig) -> None:
    validated = GlobalConfig.from_dict(config.to_dict())
    with global_config_lock(paths):
        _write_global_config(paths, validated)


def update_global_config(paths: OksokoPaths, mutate: Callable[[GlobalConfig], GlobalConfig]) -> GlobalConfig:
    with global_config_lock(paths):
        updated = mutate(load_global_config(paths))
        saved = GlobalConfig.from_dict(updated.to_dict())
        _write_global_config(paths, saved)
        return saved


def set_route_named_accounts(paths: OksokoPaths, enabled: bool) -> None:
    with global_config_lock(paths):
        config = load_global_config(paths)
        config.route_named_accounts = enabled
        _write_global_config(paths, GlobalConfig.from_dict(config.to_dict()))


def set_worker_limits(paths: OksokoPaths, **limits: int) -> dict[str, int]:
    with global_config_lock(paths):
        data = load_global_config(paths).to_dict()
        data.update(limits)
        _write_global_config(paths, GlobalConfig.from_dict(data))
    return limits


def set_cross_account_failover(paths: OksokoPaths, enabled: bool) -> None:
    with global_config_lock(paths):
        config = load_global_config(paths)
        config.cross_account_failover = enabled
        _write_global_config(paths, GlobalConfig.from_dict(config.to_dict()))


def _validate_agy_model(model: Any) -> str:
    if not isinstance(model, str):
        raise ValueError("Config field 'agy_model' must be a string")
    try:
        validate_option_operand(model, "Antigravity model")
    except SecurityError as exc:
        raise ValueError(str(exc)) from exc
    return model


def set_agy_model(paths: OksokoPaths, model: str) -> None:
    model = _validate_agy_model(model)
    with global_config_lock(paths):
        config = load_global_config(paths)
        config.agy_model = model
        _write_global_config(paths, config)


def set_adapter_enabled(paths: OksokoPaths, name: str, enabled: bool) -> None:
    with global_config_lock(paths):
        current = load_global_config(paths)
        disabled = set(current.disabled_adapters)
        if enabled:
            disabled.discard(name)
        else:
            disabled.add(name)
        current.disabled_adapters = sorted(disabled)
        _write_global_config(paths, current)



def set_billing_ack(paths: OksokoPaths, provider: str, ack: dict[str, str] | None, *,
                    expected: dict[str, str] | None = None) -> None:
    with global_config_lock(paths):
        config = load_global_config(paths)
        current = config.billing_acks.get(provider)
        if current == ack or (expected is not None and current != expected):
            return
        if ack is None:
            config.billing_acks.pop(provider, None)
        else:
            config.billing_acks[provider] = ack
        _write_global_config(paths, config)


@contextmanager
def edit_auth_profiles(paths: OksokoPaths) -> Iterator[dict[str, dict[str, str]]]:
    """Keep checks against the current profiles and the resulting write under one lock."""
    with global_config_lock(paths):
        config = load_global_config(paths)
        before = {name: (spec["provider"], spec["config_root"]) for name, spec in config.auth_profiles.items()}
        yield config.auth_profiles
        # Keep the identity change atomic with the profile edit. Existing
        # profiles without an ID retain their legacy binding until replaced.
        after = parse_auth_profiles(config.auth_profiles)
        for name in before.keys() - after.keys():
            config.auth_profile_registration_ids.pop(name, None)
            config.billing_acks.pop(name, None)
        for name, spec in after.items():
            if before.get(name) != (spec.provider, spec.config_root):
                config.auth_profile_registration_ids[name] = uuid4().hex
                config.billing_acks.pop(name, None)
        _write_global_config(paths, GlobalConfig.from_dict(config.to_dict()))


@contextmanager
def edit_registered_plugins(paths: OksokoPaths) -> Iterator[dict[str, dict[str, Any]]]:
    """Keep collision checks and the descriptor update under the same lock."""
    with global_config_lock(paths):
        config = load_global_config(paths)
        yield config.registered_plugins
        _write_global_config(paths, GlobalConfig.from_dict(config.to_dict()))


def set_auth_profile(paths: OksokoPaths, name: str, spec: dict[str, str] | None) -> None:
    with edit_auth_profiles(paths) as profiles:
        if spec is None:
            profiles.pop(name, None)
        else:
            profiles[name] = spec


def set_fleet(paths: OksokoPaths, name: str, members: list[str] | None) -> None:
    """Save or remove a roster while preserving concurrent configuration edits."""
    validate_fleet_name(name)
    if members is not None:
        parse_fleet_members(members)
    with global_config_lock(paths):
        config = load_global_config(paths)
        if members is None:
            if name not in config.fleets:
                raise ValueError(f"Unknown fleet {name!r}")
            del config.fleets[name]
        else:
            config.fleets[name] = list(members)
        _write_global_config(paths, config)
