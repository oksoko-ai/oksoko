"""Named auth profiles: one official provider CLI config root per authorized account (v0.2, P2-09).

Oksoko never reads, copies or synthesizes credentials. A profile only points the
official CLI at a configuration root that the user logged into with that CLI's
own login flow. See docs/archive/MULTI_PROFILE_AUTH_BINDING.md.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from oksoko.platform import PlatformUnsupportedError, UnsafePathError, get_platform

AUTH_PROFILE_PROVIDERS = ("claude", "codex", "agy")
# Antigravity has no config-directory variable: an `agy` profile root is the HOME the CLI runs
# with, so its account state lives in `<root>/.gemini` and the default `~/.gemini` stays reserved.
DEFAULT_CONFIG_ROOT_NAMES = {"claude": ".claude", "codex": ".codex", "agy": ".gemini"}
PROFILE_NAME_RE = re.compile(r"^(claude|codex|agy)-[a-z0-9][a-z0-9-]{0,23}$")
MAX_LABEL_LENGTH = 64
_PROFILE_KEYS = {"provider", "config_root", "label"}


class AuthProfileError(ValueError):
    """Invalid auth profile definition or unsafe configuration root."""


@dataclass(frozen=True)
class AuthProfileSpec:
    profile_id: str
    provider: str
    config_root: str
    label: str = ""

    def to_dict(self) -> dict[str, str]:
        return {"provider": self.provider, "config_root": self.config_root, "label": self.label}


def is_agy_provider_name(name: Any) -> bool:
    """True for the default Antigravity adapter name and for `agy-<suffix>` auth profile names."""
    return name == "agy" or (
        isinstance(name, str) and name.startswith("agy-") and PROFILE_NAME_RE.fullmatch(name) is not None
    )


def validate_profile_name(name: Any, provider: str | None = None) -> str:
    """Return a valid `<provider>-<suffix>` profile name; bare provider names stay reserved."""
    if not isinstance(name, str) or not PROFILE_NAME_RE.fullmatch(name):
        raise AuthProfileError(
            f"Invalid auth profile name {name!r}: expected <provider>-<suffix> such as 'codex-2'"
        )
    if provider is not None and name.split("-", 1)[0] != provider:
        raise AuthProfileError(f"Auth profile {name!r} must start with its provider name {provider!r}")
    return name


def parse_auth_profile(name: Any, raw: Any) -> AuthProfileSpec:
    """Structural validation only; filesystem checks happen in validate_config_root()."""
    if not isinstance(raw, dict):
        raise AuthProfileError(f"Auth profile {name!r} must be a JSON object")
    unknown = set(raw) - _PROFILE_KEYS
    if unknown:
        raise AuthProfileError(f"Auth profile {name!r} has unknown fields: {', '.join(sorted(unknown))}")
    provider = raw.get("provider")
    if provider not in AUTH_PROFILE_PROVIDERS:
        raise AuthProfileError(f"Auth profile {name!r} has unsupported provider {provider!r}")
    validate_profile_name(name, provider)
    root = raw.get("config_root")
    if not isinstance(root, str) or not root or "\x00" in root or not os.path.isabs(root):
        raise AuthProfileError(f"Auth profile {name!r} needs an absolute config_root")
    label = raw.get("label", "")
    if not isinstance(label, str) or len(label) > MAX_LABEL_LENGTH or any(
        ch in label for ch in "\x00\r\n"
    ):
        raise AuthProfileError(f"Auth profile {name!r} label must be a single-line string")
    return AuthProfileSpec(profile_id=name, provider=provider, config_root=root, label=label)


def parse_auth_profiles(raw: Any) -> dict[str, AuthProfileSpec]:
    if not isinstance(raw, dict):
        raise AuthProfileError("Config field 'auth_profiles' must be a JSON object")
    specs = {name: parse_auth_profile(name, value) for name, value in raw.items()}
    seen: dict[str, str] = {}
    for spec in specs.values():
        key = os.path.normpath(spec.config_root)
        if key in seen:
            raise AuthProfileError(
                f"Auth profiles {seen[key]!r} and {spec.profile_id!r} share one config_root"
            )
        seen[key] = spec.profile_id
    return specs


def _overlaps(a: Path, b: Path) -> bool:
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


def validate_config_root(
    spec: AuthProfileSpec,
    *,
    home: Path,
    project_roots: Iterable[Path] = (),
    state_roots: Iterable[Path] = (),
    other_profiles: Iterable[AuthProfileSpec] = (),
) -> Path:
    """Fail closed unless the root is a private, user-owned directory isolated from projects and state."""
    path = Path(spec.config_root)
    platform = get_platform() if os.name == "nt" else None
    try:
        original_info = platform.lstat(path) if platform is not None else None
        resolved = path.resolve(strict=True)
        info = resolved.stat()
    except (OSError, RuntimeError) as exc:
        raise AuthProfileError(f"Auth profile {spec.profile_id!r} config_root does not exist") from exc
    except (UnsafePathError, PlatformUnsupportedError) as exc:
        raise AuthProfileError(f"Auth profile {spec.profile_id!r} config_root is unsafe: {exc}") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise AuthProfileError(f"Auth profile {spec.profile_id!r} config_root is not a directory")
    if platform is not None:
        if (original_info is None or not os.path.samestat(original_info, info)
                or not platform.verify_private_path(path, original_info, mode=0)):
            raise AuthProfileError(f"Auth profile {spec.profile_id!r} config_root has an unsafe Windows owner or ACL")
    elif hasattr(os, "getuid") and info.st_uid != os.getuid():
        raise AuthProfileError(f"Auth profile {spec.profile_id!r} config_root is not owned by the current user")
    if os.name != "nt" and info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise AuthProfileError(f"Auth profile {spec.profile_id!r} config_root is group- or world-writable")
    home_resolved = home.resolve(strict=False)
    if resolved == home_resolved or home_resolved.is_relative_to(resolved):
        raise AuthProfileError(f"Auth profile {spec.profile_id!r} config_root must not contain the home directory")
    default_root = (home_resolved / DEFAULT_CONFIG_ROOT_NAMES[spec.provider]).resolve(strict=False)
    if _overlaps(resolved, default_root):
        raise AuthProfileError(
            f"Auth profile {spec.profile_id!r} config_root overlaps the default {spec.provider} root"
        )
    for root in project_roots:
        if _overlaps(resolved, Path(root).resolve(strict=False)):
            raise AuthProfileError(f"Auth profile {spec.profile_id!r} config_root overlaps a registered project")
    for root in state_roots:
        if _overlaps(resolved, Path(root).resolve(strict=False)):
            raise AuthProfileError(f"Auth profile {spec.profile_id!r} config_root overlaps Oksoko state")
    for other in other_profiles:
        if other.profile_id == spec.profile_id:
            continue
        try:
            other_resolved = Path(other.config_root).resolve(strict=False)
        except (OSError, RuntimeError):
            continue
        if _overlaps(resolved, other_resolved):
            raise AuthProfileError(
                f"Auth profiles {other.profile_id!r} and {spec.profile_id!r} have overlapping config roots"
            )
    return resolved
