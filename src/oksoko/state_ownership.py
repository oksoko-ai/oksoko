"""Describe local state ownership and purge only proven, unused state."""

from __future__ import annotations

import errno
import json
import os
import stat
import tempfile
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from oksoko.platform import UnsafePathError, WindowsPlatform, get_platform


class StateOwnershipError(ValueError):
    """The requested state operation cannot establish ownership."""


OWNER_FILE = ".oksoko-owner.json"
# The record of install_evidence.InstallEvidence and the lock of its private_state.PrivateJsonState.
_EVIDENCE_FILES = ("install-evidence.json", "install-evidence.lock")
OWNED_CONTENT = {
    "config": frozenset({"config.json", ".config.lock"}),
    "data": frozenset({
        "state.db", "state.db-wal", "state.db-shm", "state.db-journal", ".startup-locks",
        "spend.db", "spend.db-wal", "spend.db-shm", "spend.db-journal",
    }),
    "state": frozenset({"logs", "locks", "worktrees", "deliverables", "telemetry", "panel", *_EVIDENCE_FILES}),
}


def _identity(info: os.stat_result) -> list[int]:
    return [info.st_dev, info.st_ino]


def _entry_identity(info: os.stat_result) -> list[int]:
    return [*(_identity(info)), info.st_mode, info.st_uid, info.st_ctime_ns]


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return get_platform().lstat(path)
    except FileNotFoundError:
        return None


@dataclass(frozen=True)
class StateRoot:
    kind: str
    path: Path
    classification: str
    info: os.stat_result | None = None
    marker: dict[str, Any] | None = None
    known_count: int = 0
    foreign_count: int = 0

    def to_dict(self, source: str) -> dict[str, Any]:
        return {
            "kind": self.kind, "path": str(self.path), "source": source, "exists": self.info is not None,
            "classification": self.classification,
            "permissions": f"{stat.S_IMODE(self.info.st_mode):04o}" if self.info else None,
            "ownership": {k: self.marker[k] for k in ("install_id", "created_by_oksoko", "adopted")}
            if self.marker else None,
            "known_entries": self.known_count, "foreign_entries": self.foreign_count,
            "purge_action": ("nothing to remove" if self.classification == "absent" else
                             "validate unused managed contents" if self.marker and self.marker["created_by_oksoko"]
                             else "retain"),
        }


def classify_state_root(path: Path, kind: str) -> StateRoot:
    """Read one state root without creating or changing anything."""
    platform = get_platform()
    home = Path.home().resolve()
    try:
        info = _lstat(path)
    except UnsafePathError:
        return StateRoot(kind, path, "unsafe")
    except OSError:
        if platform.os_family != "windows":
            raise
        return StateRoot(kind, path, "unsafe")
    if (path.is_absolute() and path == Path(path.anchor)) or platform.path_is_within(home, path) or (
        info and (not stat.S_ISDIR(info.st_mode) or (os.name != "nt" and info.st_mode & 0o022)
                  or not platform.verify_owned_path(path, info))
    ):
        return StateRoot(kind, path, "unsafe", info)
    if info is None:
        return StateRoot(kind, path, "absent")
    names = {entry.name for entry in path.iterdir()}
    marker = None
    if OWNER_FILE in names:
        owner = path / OWNER_FILE
        try:
            fd = platform.open_nofollow(owner, os.O_RDONLY, nonblocking=True)
            with os.fdopen(fd, "rb") as handle:
                mode = os.fstat(handle.fileno())
                if (not stat.S_ISREG(mode.st_mode) or mode.st_nlink != 1
                        or (platform.os_family != "windows"
                            and (not platform.is_owned_by_current_user(mode) or stat.S_IMODE(mode.st_mode) != 0o600))):
                    raise ValueError("Unsafe state marker")
                raw = handle.read(16385)
            marker = json.loads(raw) if len(raw) <= 16384 else None
            if (not isinstance(marker, dict) or marker.get("schema") != 1 or marker.get("owner") != "oksoko"
                    or marker.get("kind") != kind or marker.get("identity") != _identity(info)
                    or not isinstance(marker.get("install_id"), str) or not marker["install_id"]
                    or type(marker.get("created_by_oksoko")) is not bool
                    or marker.get("adopted") not in (None, "legacy", "empty")
                    or marker["created_by_oksoko"] != (marker.get("adopted") is None)
                    or not isinstance(marker.get("entries"), dict)):
                raise ValueError("Mismatched state marker")
        except (OSError, ValueError, RecursionError):
            return StateRoot(kind, path, "unsafe", info)
        names.remove(OWNER_FILE)
    known = {name for name in names if name in OWNED_CONTENT[kind]}
    foreign = names - known
    classification = (
        "owned" if marker else "mixed" if known and foreign else "legacy" if known else
        "foreign" if foreign else "empty"
    )
    return StateRoot(kind, path, classification, info, marker, len(known), len(foreign))


def inspect_roots(paths) -> list[StateRoot]:
    platform = get_platform()
    locations = {kind: getattr(paths, f"{kind}_dir") for kind in OWNED_CONTENT}
    values = tuple(locations.values())
    if any(platform.path_is_within(a, b) for i, a in enumerate(values) for j, b in enumerate(values) if i != j):
        raise StateOwnershipError("Oksoko application roots must be separate directories")
    home = Path.home().resolve()
    base = paths.data_dir.parent
    if (paths.data_dir.name == "data" and paths.config_dir == base / "config" and paths.state_dir == base / "state"
            and ((base.is_absolute() and base == Path(base.anchor))
                 or (base != home and platform.path_is_within(home, base)))):
        raise StateOwnershipError(f"Unsafe Oksoko home base: {base}")
    return [classify_state_root(path, kind) for kind, path in locations.items()]


def preflight(paths) -> list[StateRoot]:
    roots = inspect_roots(paths)
    refused = [f"{root.path} ({root.classification})" for root in roots
               if root.classification in ("unsafe", "foreign")]
    if refused:
        raise StateOwnershipError("Refusing to use unverified state directories: " + ", ".join(refused))
    installs = {root.marker["install_id"] for root in roots if root.marker}
    if len(installs) > 1:
        raise StateOwnershipError("State directories belong to different installations")
    return roots


def _open_and_lock_bases(
    stack: ExitStack,
    bases: list[Path],
    locked: dict[tuple[int, int], tuple[Path, int]],
    *,
    exclusive: bool,
) -> None:
    platform = get_platform()
    pending: dict[tuple[int, int], tuple[Path, int]] = {}
    for base in bases:
        try:
            fd = platform.open_directory(base)
        except OSError as exc:
            raise StateOwnershipError(f"Cannot lock Oksoko state base: {base}") from exc
        try:
            ident = _identity(os.fstat(fd))
            if ident != _identity(platform.lstat(base)):
                raise StateOwnershipError(f"Oksoko state base changed during locking: {base}")
        except BaseException:
            os.close(fd)
            raise
        key = (ident[0], ident[1])
        if key in locked or key in pending:
            os.close(fd)
            continue
        stack.callback(os.close, fd)
        pending[key] = (base, fd)

    # Acquire locks in deterministic (st_dev, st_ino) order across all processes/aliases.
    for key in sorted(pending):
        base, fd = pending[key]
        try:
            platform.lock_directory(fd, exclusive=exclusive, blocking=False)
        except OSError as exc:
            raise StateOwnershipError(f"Oksoko state is already in use: {base}") from exc
        try:
            if _identity(os.fstat(fd)) != _identity(platform.lstat(base)):
                raise StateOwnershipError(f"Oksoko state base changed during locking: {base}")
        except OSError as exc:
            raise StateOwnershipError(f"Oksoko state base changed during locking: {base}") from exc
        locked[key] = (base, fd)


@contextmanager
def runtime_guard(paths, *, exclusive: bool = False, create_base: bool = True) -> Iterator[None]:
    """Order cooperative Oksoko processes with stable, non-deleted parent directory locks."""
    all_bases = list(dict.fromkeys((paths.config_dir.parent, paths.data_dir.parent, paths.state_dir.parent)))
    platform = get_platform()
    if isinstance(platform, WindowsPlatform):
        from oksoko._windows import state_lock

        preflight(paths)
        platform.require_state_writes()
        with ExitStack() as stack:
            for base in sorted(all_bases):
                try:
                    platform.verified_acl(base)
                    stack.enter_context(state_lock(base / ".oksoko-runtime.lock", exclusive=exclusive))
                except (OSError, UnsafePathError) as exc:
                    raise StateOwnershipError(f"Cannot verify or lock existing Windows state base: {base}") from exc
            yield
        return
    with ExitStack() as stack:
        locked: dict[tuple[int, int], tuple[Path, int]] = {}
        if not exclusive:
            preflight(paths)
            platform.require_state_writes()
            existing: list[Path] = []
            missing: list[Path] = []
            for base in all_bases:
                if _lstat(base) is not None:
                    existing.append(base)
                else:
                    missing.append(base)
            # Lock existing parents BEFORE creating any missing parent so an active purge never sees new dirs.
            if existing:
                _open_and_lock_bases(stack, existing, locked, exclusive=False)
            if missing:
                if create_base:
                    for base in missing:
                        base.mkdir(parents=True, exist_ok=True)
                _open_and_lock_bases(stack, missing, locked, exclusive=False)
        else:
            roots = preflight(paths)
            platform.require_state_writes()
            required = [root.path.parent for root in roots if root.classification != "absent"]
            optional = [base for base in all_bases if _lstat(base) is not None]
            bases = list(dict.fromkeys((*required, *optional)))
            if not bases:
                raise StateOwnershipError(f"Cannot lock Oksoko state base: {paths.data_dir.parent}")
            _open_and_lock_bases(stack, bases, locked, exclusive=True)
        yield


def _publish_marker(root: Path, marker: dict[str, Any]) -> None:
    from oksoko.git_utils import GitError, _restore_move

    # A normal first boot stages the marker beside the root, so concurrent
    # readers see only a known empty/legacy root or one complete marker.
    fallback = {errno.EACCES, errno.EPERM, errno.EROFS, errno.EXDEV, errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP}
    for staging in (root.parent, root):
        try:
            fd, name = tempfile.mkstemp(dir=staging, prefix=".oksoko-owner-")
        except OSError as exc:
            if staging == root.parent and exc.errno in fallback:
                continue
            raise
        tmp = Path(name)
        try:
            with os.fdopen(fd, "w") as output:
                json.dump(marker, output, sort_keys=True)
                output.flush()
                os.fsync(output.fileno())
            if staging == root.parent:
                _restore_move(root.parent, tmp, root / OWNER_FILE)
            else:
                os.link(tmp, root / OWNER_FILE, follow_symlinks=False)
            return
        except FileExistsError as exc:
            raise StateOwnershipError(f"State root changed during initialization: {root}") from exc
        except OSError as exc:
            # If publication completed and fsync failed, never try to publish again.
            if staging == root or exc.errno not in fallback or _lstat(tmp) is None:
                raise
        except GitError:
            if staging == root:
                raise
        finally:
            tmp.unlink(missing_ok=True)


def ensure_roots(paths) -> list[StateRoot]:
    """Create only missing roots. Adoption records observation without granting removal."""
    platform = get_platform()
    with runtime_guard(paths):
        if isinstance(platform, WindowsPlatform):
            from oksoko._windows import state_lock

            with state_lock(paths.data_dir.parent / ".oksoko-initialize.lock", exclusive=True, blocking=True):
                return _initialize_roots(paths, None)
        roots = preflight(paths)
        created_data = None
        if next(root for root in roots if root.kind == "data").classification == "absent":
            try:
                paths.data_dir.mkdir(mode=0o700)
                created_data = _identity(platform.lstat(paths.data_dir))
            except FileExistsError:
                pass
        fd = platform.open_directory(paths.data_dir)
        try:
            platform.lock_directory(fd, exclusive=True)
            return _initialize_roots(paths, created_data)
        finally:
            os.close(fd)


def _initialize_roots(paths, created_data: list[int] | None) -> list[StateRoot]:
    platform = get_platform()
    roots = preflight(paths)
    install_id = next((root.marker["install_id"] for root in roots if root.marker), uuid.uuid4().hex)
    for root in roots:
        path = root.path
        created = root.classification == "absent"
        if created:
            path.mkdir(mode=0o700, parents=True, exist_ok=False)
        elif root.kind == "data" and root.classification == "empty":
            created = created_data == _identity(platform.lstat(path))
        if isinstance(platform, WindowsPlatform):
            platform.verified_acl(path)
        entries = {}
        if root.kind == "state":
            # The status-line hook creates its telemetry directory only on opt-in, the Windows panel creates its
            # private key directory when it starts, and the first verified run writes the installation evidence.
            for name in sorted(OWNED_CONTENT["state"] - {"telemetry", "panel", *_EVIDENCE_FILES}):
                child = path / name
                if _lstat(child) is None:
                    child.mkdir(mode=0o700)
                    if created:
                        entries[name] = _entry_identity(platform.lstat(child))
                if not stat.S_ISDIR(platform.lstat(child).st_mode):
                    raise StateOwnershipError(f"Unsafe Oksoko state subdirectory: {child}")
                if isinstance(platform, WindowsPlatform):
                    platform.verified_acl(child)
        if created or root.classification in ("legacy", "empty"):
            marker = {
                "schema": 1, "owner": "oksoko", "kind": root.kind, "identity": _identity(platform.lstat(path)),
                "install_id": install_id, "created_by_oksoko": created,
                "adopted": None if created else root.classification,
                "created_at": datetime.now(timezone.utc).isoformat(), "entries": entries,
            }
            _publish_marker(path, marker)
    return preflight(paths)


def _empty_owned_entries(root: StateRoot, path: Path) -> tuple[Path, ...]:
    platform = get_platform()
    if not root.marker or not root.marker["created_by_oksoko"]:
        raise StateOwnershipError(f"Cannot prove removable ownership: {root.path}")
    if _identity(platform.lstat(path)) != root.marker["identity"]:
        raise StateOwnershipError(f"State root changed before purge: {root.path}")
    removable = []
    for child in sorted(path.iterdir()):
        if child.name == OWNER_FILE:
            continue
        info = platform.lstat(child)
        if (not stat.S_ISDIR(info.st_mode) or root.marker["entries"].get(child.name) != _entry_identity(info)
                or any(child.iterdir())):
            raise StateOwnershipError(f"Cannot prove unused managed ownership: {root.path / child.name}")
        removable.append(child)
    return tuple(removable)


def purge_state(paths, *, dry_run: bool = False) -> list[str]:
    """Detach verified roots before removing their exact, empty managed directories."""
    from oksoko.git_utils import _restore_move

    platform = get_platform()
    initial = preflight(paths)
    if all(root.classification == "absent" for root in initial):
        return []
    with runtime_guard(paths, exclusive=True):
        roots = [root for root in preflight(paths) if root.classification != "absent"]
        plan = [(root, _empty_owned_entries(root, root.path), _entry_identity(platform.lstat(root.path / OWNER_FILE)))
                for root in roots]
        names = [str(path) for root, children, _ in plan for path in (*children, root.path / OWNER_FILE, root.path)]
        if dry_run:
            return names
        staged: list[tuple[StateRoot, Path, Path, list[int]]] = []
        try:
            for root, _, marker_proof in plan:
                staging = Path(tempfile.mkdtemp(prefix=".oksoko-purge-", dir=root.path.parent))
                detached = staging / "root"
                staged.append((root, staging, detached, marker_proof))
                _restore_move(root.path.parent, root.path, detached)
            verified = []
            for root, _, detached, marker_proof in staged:
                children = _empty_owned_entries(root, detached)
                if _entry_identity(platform.lstat(detached / OWNER_FILE)) != marker_proof:
                    raise StateOwnershipError(f"Ownership marker changed: {root.path}")
                verified.append(children)
            for (_, staging, detached, marker_proof), children in zip(staged, verified, strict=True):
                for child in children:
                    child.rmdir()
                marker = detached / OWNER_FILE
                if _entry_identity(platform.lstat(marker)) != marker_proof:
                    raise StateOwnershipError("Ownership marker changed during purge")
                marker.unlink()
                detached.rmdir()
                staging.rmdir()
        except BaseException as exc:
            unsettled = []
            for root, staging, detached, _ in reversed(staged):
                try:
                    if _lstat(detached) is not None:
                        _restore_move(root.path.parent, detached, root.path)
                    if _lstat(staging) is not None:
                        staging.rmdir()
                except Exception:
                    unsettled.append(str(staging))
            recovery = f" Retained at {', '.join(unsettled)}." if unsettled else ""
            raise StateOwnershipError(f"Purge did not complete: {exc}.{recovery}") from exc
        return names
