"""Secret-free, profile-scoped fingerprints for native CLI installations."""

from __future__ import annotations

import hashlib
import json
import ntpath
import os
import stat
import sys
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from oksoko.adapters.install_layout import describe_install


@dataclass(frozen=True)
class HelperEntry:
    name: str
    path: str
    stamp: tuple[int, ...] | None
    executable: bool
    status: str
    sha256_prefix_or_none: str | None = None


@dataclass(frozen=True)
class InstallFingerprint:
    provider_family: str
    profile_name: str
    platform: str
    resolved_binary: str
    binary_stamp: tuple[int, ...] | None
    declared_version: str | None
    required_helpers: tuple[HelperEntry, ...]
    verified_capabilities: tuple[str, ...]


_VALID_STATUSES = frozenset({"ok", "missing", "not_executable", "unverified", "tampered", "symlink"})


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _safe_file(path: Path, *, hash_prefix: bool) -> tuple[tuple[int, ...] | None, bool, str, str | None]:
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None, False, "missing", None
    except OSError:
        return None, False, "unverified", None
    if stat.S_ISLNK(info.st_mode):
        return _stamp(info), False, "symlink", None
    if not stat.S_ISREG(info.st_mode):
        return _stamp(info), False, "unverified", None
    executable = bool(info.st_mode & 0o111)
    if not executable:
        return _stamp(info), False, "not_executable", None
    prefix = None
    if hash_prefix:
        try:
            flags = (
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0)
                | getattr(os, "O_BINARY", 0)
            )
            fd = os.open(path, flags)
            with os.fdopen(fd, "rb") as stream:
                opened = os.fstat(stream.fileno())
                if _stamp(opened) != _stamp(info):
                    return _stamp(info), True, "tampered", None
                digest = hashlib.sha256()
                remaining = opened.st_size
                while remaining:
                    chunk = stream.read(min(remaining, 1 << 20))
                    if not chunk:
                        return _stamp(info), True, "tampered", None
                    digest.update(chunk)
                    remaining -= len(chunk)
                if _stamp(os.fstat(stream.fileno())) != _stamp(info):
                    return _stamp(info), True, "tampered", None
                prefix = digest.hexdigest()[:16]
        except OSError:
            return _stamp(info), True, "unverified", None
    return _stamp(info), True, "ok", prefix


def capture_install_fingerprint(
    provider_family: str,
    profile_name: str,
    binary: str | os.PathLike[str],
    *,
    declared_version: str | None = None,
    required_helpers: Iterable[str | os.PathLike[str]] = (),
    verified_capabilities: Iterable[str] = (),
    platform: str | None = None,
    hash_helpers: bool = True,
) -> InstallFingerprint:
    """Capture stat-only identity, rejecting symlinked mandatory helpers without reading them.

    The stamp already changes with every replacement. ``hash_helpers`` adds a content prefix,
    which reads each helper completely.
    """
    binary_path = Path(binary)
    try:
        resolved = binary_path.resolve(strict=True)
    except (OSError, RuntimeError):
        resolved = binary_path.absolute()
    stamp, executable, status, _ = _safe_file(resolved, hash_prefix=False)
    binary_stamp = stamp if status == "ok" and executable else None
    helpers: list[HelperEntry] = []
    for helper in required_helpers:
        path = Path(helper)
        stamp, executable, status, digest = _safe_file(path, hash_prefix=hash_helpers)
        helpers.append(HelperEntry(
            name=path.name, path=str(path.absolute()), stamp=stamp, executable=executable,
            status=status, sha256_prefix_or_none=digest,
        ))
    return InstallFingerprint(
        provider_family=str(provider_family), profile_name=str(profile_name),
        platform=platform or f"{os.name}:{sys.platform}", resolved_binary=str(resolved),
        binary_stamp=binary_stamp, declared_version=declared_version,
        required_helpers=tuple(sorted(helpers, key=lambda item: (item.name, item.path))),
        verified_capabilities=tuple(sorted(set(str(item) for item in verified_capabilities))),
    )


def fingerprint_digest(fingerprint: InstallFingerprint) -> str:
    """Return SHA-256 over a deterministic canonical representation."""
    payload = {
        "provider_family": fingerprint.provider_family,
        "profile_name": fingerprint.profile_name,
        "platform": fingerprint.platform,
        "resolved_binary": fingerprint.resolved_binary,
        "binary_stamp": fingerprint.binary_stamp,
        "declared_version": fingerprint.declared_version,
        "required_helpers": [
            {"name": item.name, "path": item.path, "stamp": item.stamp, "executable": item.executable,
             "status": item.status, "sha256_prefix_or_none": item.sha256_prefix_or_none}
            for item in fingerprint.required_helpers
        ],
        "verified_capabilities": fingerprint.verified_capabilities,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class InstallIdentity:
    """A stored comparison value for one profile's installation. It names no path."""

    kind: str
    digest: str


_WINDOWS = os.name == "nt"


def _identity_path(path: Path) -> str:
    if not _WINDOWS:
        return str(path)
    # A walk over links and Path.resolve() can name one file with the \\?\ prefix or in another letter case.
    text = ntpath.join(ntpath.realpath(ntpath.dirname(str(path))), ntpath.basename(str(path)))
    if text.startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[8:]
    elif text.startswith("\\\\?\\"):
        text = text[4:]
    return ntpath.normcase(text)


@dataclass(frozen=True)
class InstalledFiles:
    """The files of one installation with their metadata at one moment. None marks an absent file."""

    provider: str
    kind: str
    members: tuple[tuple[Path, tuple[int, ...] | None], ...]

    def identity(self, profile_name: str) -> InstallIdentity:
        """Bind the installation to a profile.

        The device number is left out because it can change at a restart. Inode, size, mode and both
        times still change when any file is replaced, also when the version stays the same.
        """
        members = [(_identity_path(path), stamp and stamp[1:]) for path, stamp in self.members]
        payload = json.dumps([f"{os.name}:{sys.platform}", self.provider, profile_name, self.kind, members],
                             ensure_ascii=True)
        return InstallIdentity(self.kind, hashlib.sha256(payload.encode("ascii")).hexdigest())


def install_identity(provider: str, profile_name: str, binary: str | os.PathLike[str]) -> InstallIdentity | None:
    """Identify the installation behind a launcher from file metadata, or return None if that is not possible."""
    try:
        entry = Path(binary).resolve(strict=True)
        layout = describe_install(provider, entry)
        if not layout.complete:
            return None
        members = []
        for path in layout.members(entry):
            try:
                members.append((path, _stamp(path.lstat())))
            except (FileNotFoundError, NotADirectoryError):
                members.append((path, None))
    except (OSError, RuntimeError, ValueError):
        return None
    return InstalledFiles(provider, layout.kind, tuple(members)).identity(profile_name)


def install_kind(provider: str, binary: str | os.PathLike[str]) -> str | None:
    """Name the layout of an installation, also of one that cannot be identified."""
    try:
        return describe_install(provider, Path(binary).resolve(strict=True)).kind
    except (OSError, RuntimeError, ValueError):
        return None


def format_install_diagnostic(fingerprint: InstallFingerprint) -> str:
    """Format identity diagnostics using basenames and fixed status labels only."""
    def label(value: str, fallback: str) -> str:
        return value if value and all(ch.isalnum() or ch in "._-" for ch in value) else fallback

    helpers = ", ".join(
        f"{label(item.name, 'helper')}:{item.status if item.status in _VALID_STATUSES else 'unverified'}"
        for item in fingerprint.required_helpers
    ) or "none"
    binary_name = label(Path(fingerprint.resolved_binary).name, "binary")
    profile = "default" if fingerprint.profile_name == "default" else "<profile>"
    version = fingerprint.declared_version
    version_label = version if version and len(version) <= 48 and all(ch.isalnum() or ch in "._+-" for ch in version) else "unknown"
    provider = label(fingerprint.provider_family, "provider")
    return f"{provider}/{profile}: binary={binary_name}; version={version_label}; helpers={helpers}"


class InstallCompatibilityCache:
    """Thread-safe bounded LRU storing verified capabilities per provider/profile pair."""

    def __init__(self, max_entries: int = 128) -> None:
        if type(max_entries) is not int or max_entries < 1:
            raise ValueError("max_entries must be a positive integer")
        self.max_entries = max_entries
        self._entries: OrderedDict[tuple[str, str], tuple[str, tuple[str, ...]]] = OrderedDict()
        self._lock = threading.RLock()

    def get(self, fingerprint: InstallFingerprint) -> tuple[str, ...] | None:
        key = (fingerprint.provider_family, fingerprint.profile_name)
        digest = fingerprint_digest(fingerprint)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if entry[0] != digest:
                del self._entries[key]
                return None
            self._entries.move_to_end(key)
            return entry[1]

    def put(self, fingerprint: InstallFingerprint, verified_capabilities: Iterable[str] | None = None) -> None:
        key = (fingerprint.provider_family, fingerprint.profile_name)
        digest = fingerprint_digest(fingerprint)
        caps = tuple(sorted(set(fingerprint.verified_capabilities if verified_capabilities is None else verified_capabilities)))
        with self._lock:
            self._entries[key] = (digest, caps)
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)

    def resolve(self, fingerprint: InstallFingerprint, probe: Callable[[], Iterable[str]]) -> tuple[str, ...]:
        cached = self.get(fingerprint)
        if cached is not None:
            return cached
        capabilities = tuple(sorted(set(probe())))
        self.put(fingerprint, capabilities)
        return capabilities

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)
