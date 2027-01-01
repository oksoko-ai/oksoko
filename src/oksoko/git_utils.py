"""Safe Git inspection, isolated worktree utilities, and durable deliverable capture.

Oksoko never runs `git reset --hard`, `git checkout --`, or silent `git stash`
against a user's working tree. Write-worker outputs (including new untracked and
binary files) are persisted and SHA-256 verified separately from the checkout.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import sys
import tempfile
import time
import unicodedata
import subprocess
import uuid
from collections import deque
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field, replace
from itertools import count
from pathlib import Path, PureWindowsPath
from typing import Any, Callable

from oksoko.config import DEFAULT_SENSITIVE_EXCLUDES
from oksoko.models import GitSnapshot, utc_now_iso
from oksoko.free_tier import strip_free_tier_credentials
from oksoko.platform import (
    PlatformUnsupportedError, UnsafePathError, get_platform, is_reserved_windows_name, is_symlink_loop,
)
from oksoko.security import (
    contains_private_key_content,
    is_provider_config_path,
    is_sensitive_path,
    redact_secrets,
)


class GitError(Exception):
    """Raised when a Git worktree, deliverable, or inspection operation fails."""


class GitExecutableMissing(GitError):
    """The Git executable is unavailable."""


class GitTimeoutError(GitError):
    """A Git command exceeded its time limit."""


class DeliverableScopeError(GitError):
    """A worker changed or proposed a link outside its registered project."""


class DeliverableAlreadyApplied(GitError):
    """The approved delivery is in the checkout already."""

    def __init__(self) -> None:
        super().__init__("Approved deliverable has already been applied")


class NoWorktreeChanges(GitError):
    """An isolated write produced no project file changes."""


DELIVERABLE_MANIFEST_CHANGED = "Deliverable manifest changed since it was approved"


class DeliverableManifestChanged(GitError):
    """The restore cannot verify the approved manifest."""

    def __init__(self) -> None:
        super().__init__(DELIVERABLE_MANIFEST_CHANGED)


@dataclass(frozen=True)
class RestoreApplication:
    """Connect a managed restore to the fenced application receipts for its project."""

    project_id: str
    check_or_record: Callable[[str, str, list[str] | None], bool] | None = None
    write_receipt: Callable[[dict[str, Any], bool], bool] | None = None
    pending_id: Callable[[], str | None] | None = None
    set_pending_id: Callable[..., None] | None = None
    verified_receipt: Callable[[str, tuple[str, str]], tuple[str, str, list[str]] | None] | None = None
    # The identity (device:inode) of the directories that the approval covers, by their resolved path.
    directories: Mapping[Path, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ExcludedInclusion:
    worktree: Path
    paths: tuple[str, ...]


@dataclass(frozen=True)
class StagedInclusion:
    manifest: dict[str, Any]
    manifest_sha256: str
    patch: bytes
    approval_sha256: str


def _include_approval(source_digest: str, staged_digest: str, paths: Iterable[str]) -> str:
    data = json.dumps(["oksoko-include-v1", source_digest, staged_digest, sorted(paths)], ensure_ascii=True)
    return hashlib.sha256(data.encode("ascii")).hexdigest()


_RESTORE_STATE = ".oksoko-restore"
_RESTORE_DOWNGRADE_MARKER = (
    b"Oksoko has an unfinished linked-worktree restore. Finish recovery with the version that "
    b"created the journal before downgrading or changing this checkout.\n"
)
_TOOL_CACHE_DIRS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
_OKSOKO_PATHS = frozenset({".oksoko", ".oksoko-restore", "devam.md", "devam.oksoko-checkpoint.md"})
_MAX_DELIVERABLE_FILE_BYTES = 20 * 1024 * 1024

WorktreeContents = dict[Path, tuple[int, ...] | tuple[tuple[int, ...], str] | bytes | None]


@dataclass(frozen=True)
class WorktreeHandle:
    repo_root: Path
    worktree_path: Path
    branch_name: str
    base_ref: str
    main_tree_was_dirty: bool
    project_rel_path: Path = Path(".")
    initial_contents: WorktreeContents | None = field(default=None, compare=False, repr=False)
    # The identity of the new checkout and of its Git registration, by their path.
    directories: Mapping[Path, str] = field(default_factory=dict, compare=False, repr=False)

    def require_directories(self) -> None:
        """Raise if another directory has taken the place of the checkout or of its Git registration."""
        _require_directories(self.directories, f"Another directory has taken the place of the checkout at "
                                               f"{self.worktree_path}. Existing files preserved.")

    @property
    def effective_working_dir(self) -> Path:
        if self.project_rel_path == Path("."):
            return self.worktree_path
        return self.worktree_path / self.project_rel_path


@dataclass(frozen=True)
class DeliverableBundle:
    deliverable_dir: Path
    manifest_path: Path
    patch_path: Path
    base_ref: str
    branch_name: str
    files: tuple[dict[str, Any], ...] = ()
    skipped_sensitive_files: tuple[str, ...] = ()
    ignored_files: tuple[str, ...] = ()
    diff_summary: str = ""
    verified: bool = False
    manifest_sha256: str | None = None
    diff_stats: dict[str, int] | None = None
    tool_cache_files: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "deliverable_dir": str(self.deliverable_dir),
            "manifest_path": str(self.manifest_path),
            "patch_path": str(self.patch_path),
            "base_ref": self.base_ref,
            "branch_name": self.branch_name,
            "files": list(self.files),
            "skipped_sensitive_files": list(self.skipped_sensitive_files),
            "ignored_files": list(self.ignored_files),
            "tool_cache_files": list(self.tool_cache_files),
            "verified": self.verified,
        }


_PRIVATE_GIT_ENV = frozenset({
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
})


def _git_env(overrides: dict[str, str] | None = None) -> dict[str, str]:
    clean = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    if overrides and overrides.keys() - _PRIVATE_GIT_ENV:
        raise GitError("Invalid private Git environment override")
    clean.update(overrides or {})
    # Untranslated messages keep Git diagnostics predictable on localized systems.
    clean.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", LC_ALL="C", LANGUAGE="C")
    return clean


def _run_git(
    args: list[str], cwd: Path, timeout: int = 15, text: bool = True,
    *, env: dict[str, str] | None = None, input_bytes: bytes | None = None,
    isolated_config: bool = False,
) -> subprocess.CompletedProcess[Any]:
    io_kwargs: dict[str, Any] = {"input": input_bytes} if input_bytes is not None else {"stdin": subprocess.DEVNULL}
    run_env = _git_env(env)
    run_env["GIT_NO_LAZY_FETCH"] = "1"
    if isolated_config:
        run_env["GIT_CONFIG_NOSYSTEM"] = "1"
        run_env["GIT_CONFIG_GLOBAL"] = os.devnull
    run_env = strip_free_tier_credentials(run_env)
    try:
        return subprocess.run(
            [
                "git",
                "-c", "protocol.allow=never",
                "-c", "core.sshCommand=false",
                "-c", "credential.helper=",
                "-c", "core.fsmonitor=false",
                "-c", "core.hooksPath=/dev/null",
                "-c", "submodule.recurse=false",
                *(("-c", "core.filemode=false", "-c", "core.protectNTFS=true") if os.name == "nt" else ()),
                *args,
            ],
            cwd=str(cwd),
            capture_output=True,
            text=text,
            **({"encoding": "utf-8"} if text and os.name == "nt" else {}),
            timeout=timeout,
            check=False,
            env=run_env,
            **io_kwargs,
        )
    except FileNotFoundError as exc:
        raise GitExecutableMissing("git executable not found in PATH") from exc
    except subprocess.TimeoutExpired as exc:
        # Report a slow repository or filesystem through the same error contract as other Git failures.
        raise GitTimeoutError(f"Git timed out after {timeout} seconds: {args[0] if args else 'git'}") from exc


def inspect_git(project_path: Path, *, local_only: bool = False) -> GitSnapshot:
    """Inspect Git state strictly read-only. Returns is_git_repo=False if git is absent or not a repo."""
    resolved = project_path.resolve()
    try:
        # In text mode, a carriage return or a space at the end of the path would change it.
        top = _run_git(["rev-parse", "--show-toplevel"], cwd=resolved, text=False)
    except GitTimeoutError:
        raise  # A slow checkout is not the same as a missing Git or a non-Git directory.
    except GitError:
        if local_only:
            raise
        return GitSnapshot(is_git_repo=False)
    if top.returncode != 0:
        if local_only and b"not a git repository" not in top.stderr:
            raise GitError("Cannot inspect the Git checkout")
        return GitSnapshot(is_git_repo=False)

    repo_root = os.fsdecode(top.stdout.removesuffix(b"\n"))
    branch_proc = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=resolved)
    branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else None

    head_proc = _run_git(["rev-parse", "HEAD"], cwd=resolved)
    head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else None

    status_args = ["status", "--porcelain"]
    if local_only:
        status_args = [
            *_safe_status_options(Path(repo_root), isolated_config=True), *status_args, "--ignore-submodules=dirty",
        ]
    status_proc = _run_git(status_args, cwd=resolved, isolated_config=local_only)
    if local_only and status_proc.returncode != 0:
        raise GitError("Cannot read Git working tree status")
    dirty_files: list[str] = []
    if status_proc.returncode == 0:
        for line in status_proc.stdout.splitlines():
            if line.strip():
                dirty_files.append(line[3:].strip() if len(line) > 3 else line.strip())

    return GitSnapshot(
        is_git_repo=True,
        repo_root=repo_root,
        branch=branch,
        head_sha=head_sha,
        is_dirty=bool(dirty_files),
        dirty_files=tuple(dirty_files[:100]),
    )


def _assert_no_partial_clone(repo_root: Path) -> None:
    """Fail closed before `git worktree add` if the repository is a partial or promisor clone."""
    proc = _run_git(
        ["config", "--local", "--get-regexp", r"^(extensions\.partialclone|remote\..*\.promisor)$"],
        cwd=repo_root,
    )
    if proc.returncode == 1:
        return
    if proc.returncode != 0:
        raise GitError("Cannot verify Git partial-clone configuration before worktree creation")
    for line in proc.stdout.splitlines():
        key, _, val = line.partition(" ")
        norm_key = key.strip().lower()
        norm_val = val.strip().lower()
        if norm_key == "extensions.partialclone" and norm_val:
            raise GitError("Partial or promisor Git clones are unsupported for isolated worktrees")
        if norm_key.endswith(".promisor") and norm_val not in ("", "false", "0", "no", "off"):
            raise GitError("Partial or promisor Git clones are unsupported for isolated worktrees")


def _tree_attributes(root: Path, tree: str, names: Collection[str], paths: bytes) -> bytes:
    """Read Git attributes as a checkout of ``tree`` sees them, whatever the present working tree holds."""
    args = ["--stdin", "-z", *names]
    found = _run_git(["check-attr", f"--source={tree}", *args], cwd=root, text=False, input_bytes=paths)
    if found.returncode == 0:
        return found.stdout
    # Git before 2.40 has no --source, and its error text may be localized.
    # Read the same tree into a private index without checking it out; any
    # failure there still raises, so the check stays fail-closed.
    with tempfile.TemporaryDirectory(prefix="oksoko-attributes-") as temp:
        env = {"GIT_INDEX_FILE": str(Path(temp) / "index")}
        _capture_git(root, ["-c", "core.splitIndex=false", "-c", "core.sparseCheckout=false", "read-tree", tree], env=env)
        return _capture_git(root, ["check-attr", "--cached", *args], env=env, input_bytes=paths)


def _assert_no_external_checkout_filters(repo_root: Path, base_ref: str) -> None:
    """Fail closed before `git worktree add` if any tracked path activates an external Git filter."""
    tracked = sorted(_tree_entries(_capture_git(repo_root, ["ls-tree", "-r", "-z", base_ref])).keys())
    if not tracked:
        return
    stdin_payload = b"\0".join(os.fsencode(name) for name in tracked) + b"\0"

    def _check_attr_output(raw: bytes) -> None:
        fields = raw.split(b"\0")
        for idx in range(0, len(fields) - 2, 3):
            path_b, _, val_b = fields[idx], fields[idx + 1], fields[idx + 2]
            if not path_b:
                continue
            if val_b not in (b"unset", b"unspecified"):
                raise GitError(
                    f"External Git checkout filter is unsupported for {os.fsdecode(path_b)!r}"
                )

    # Check both working-tree/info/global attributes and committed base_ref attributes
    # (in case .gitattributes is committed in base_ref but deleted in the working tree).
    wt_proc = _run_git(
        ["check-attr", "--stdin", "-z", "filter"], cwd=repo_root, text=False, input_bytes=stdin_payload
    )
    if wt_proc.returncode != 0:
        raise GitError("Cannot verify Git filter attributes before worktree creation")
    _check_attr_output(wt_proc.stdout)

    _check_attr_output(_tree_attributes(repo_root, base_ref, ["filter"], stdin_payload))


def _move_onto_empty_directory(source: Path, target: Path) -> None:
    """Move a complete directory to its reserved name. A directory that holds anything is never replaced."""
    if os.name != "nt":
        os.rename(source, target)  # POSIX replaces only an empty directory.
        return
    for delay in (0.1, 0.2, 0.4, 0.8, 1.6, None):
        try:
            with suppress(FileNotFoundError):
                if not is_real_directory(target.lstat()):
                    raise NotADirectoryError(errno.ENOTDIR, "Not a directory", str(target))
                target.rmdir()
            os.rename(source, target)  # Windows replaces nothing.
            return
        except PermissionError:
            # A virus scanner can still hold one of the new files.
            if delay is None:
                raise
            time.sleep(delay)


def create_isolated_worktree(
    project_path: Path,
    worktrees_root: Path,
    task_id: str,
    *,
    reserve: Callable[[WorktreeHandle], None] | None = None,
    base_commit: str | None = None,
) -> WorktreeHandle:
    """Create a branch Git worktree without touching the user's working tree.

    If `project_path` is a subdirectory of the Git repo root, records `project_rel_path`
    so the worker executes inside the matching subdirectory of the isolated worktree.
    """
    resolved_proj = project_path.resolve()
    snap = inspect_git(resolved_proj, local_only=base_commit is not None)
    if not snap.is_git_repo or not snap.repo_root or not snap.head_sha:
        raise GitError(
            "Parallel write isolation requires a Git repository with at least one commit"
        )

    base_ref = snap.head_sha
    if base_commit is not None:
        if snap.is_dirty:
            raise GitError("Patch comparison requires a clean project checkout")
        resolved = _run_git(["rev-parse", "--verify", "--end-of-options", f"{base_commit}^{{commit}}"],
                            cwd=resolved_proj)
        if resolved.returncode != 0 or resolved.stdout.strip() != base_commit:
            raise GitError("Worktree base must be a full Git commit ID")
        base_ref = base_commit

    repo_root = Path(snap.repo_root).resolve()
    if not resolved_proj.is_relative_to(repo_root):
        raise GitError("Registered project is outside the Git checkout")
    project_rel = resolved_proj.relative_to(repo_root)

    _assert_no_partial_clone(repo_root)
    _assert_no_external_checkout_filters(repo_root, base_ref)

    worktrees_root.mkdir(parents=True, exist_ok=True)
    safe_task = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in task_id)
    if not safe_task:
        raise GitError("Invalid worktree task ID")
    worktrees_root = worktrees_root.resolve(strict=True)
    for suffix in count(1):
        name = safe_task if suffix == 1 else f"{safe_task}-{suffix}"
        target = worktrees_root / name
        if os.path.lexists(target):
            continue
        branch_name = f"oksoko/{name}"
        ref = f"refs/heads/{branch_name}"
        found = _run_git(["show-ref", "--verify", "--quiet", ref], cwd=repo_root)
        if found.returncode == 0:
            continue
        # A dangling symbolic branch would look absent to show-ref.
        symbolic = _run_git(["symbolic-ref", "--quiet", ref], cwd=repo_root)
        if found.returncode != 1 or symbolic.returncode not in (0, 1):
            raise GitError("Cannot check the managed worktree branch")
        if symbolic.returncode == 0:
            continue
        # Reserve the public name before creating the branch.
        try:
            target.mkdir()
        except FileExistsError:
            continue
        except OSError as exc:
            raise GitError(f"Failed to create Git worktree: {exc}") from exc
        break
    handle = WorktreeHandle(repo_root, target, branch_name, base_ref, snap.is_dirty, project_rel)
    # Record the public directory before registering or populating the checkout.
    if reserve is not None:
        reserve(handle)

    staging = staged = None
    try:
        # Git writes to its target, and removes it on failure. So it completes the checkout in a private place.
        staging = Path(tempfile.mkdtemp(prefix=".new-", dir=worktrees_root))
        staged = staging / target.name
        proc = _run_git(
            ["-c", "worktree.useRelativePaths=false", "worktree", "add", "-b", branch_name, str(staged), base_ref],
            cwd=repo_root, timeout=30, text=False,
        )
        if proc.returncode:
            raise GitError(os.fsdecode(proc.stderr).strip() or "git worktree add failed")
        git_dir = Path(os.fsdecode(_capture_git(staged, ["rev-parse", "--absolute-git-dir"]).removesuffix(b"\n")))
        handle = replace(handle, directories={
            target: _directory_identity(staged.lstat()), git_dir: _directory_identity(git_dir.lstat()),
        })
        gitfile = target / ".git"
        pending = git_dir / "gitdir.lock"
        lock_info = None
        moved = False
        try:
            with pending.open("xb") as file:
                lock_info = os.fstat(file.fileno())
                file.write((gitfile.as_posix().encode("utf-8") if os.name == "nt" else os.fsencode(gitfile)) + b"\n")
            _move_onto_empty_directory(staged, target)
            moved = True
            if not os.path.samestat(lock_info, pending.lstat()):
                raise OSError("The Git worktree lock changed during checkout creation")
            pending.replace(git_dir / "gitdir")
        except (OSError, UnicodeError) as exc:
            if lock_info is not None:
                with suppress(OSError):
                    if os.path.samestat(lock_info, pending.lstat()):
                        pending.unlink()
            if moved:
                repair = ("'" + str(target).replace("'", "''") + "'") if os.name == "nt" else shlex.quote(str(target))
                raise GitError(f"The new checkout at {target} needs repair. "
                               f"Run git worktree repair {repair}\n{exc}") from exc
            raise
    except (GitError, OSError) as exc:
        kept = f" The new checkout stays at {staged}." if staged is not None and os.path.lexists(staged) else ""
        raise GitError(
            f"Failed to create Git worktree. Existing files at {target} were preserved.{kept} {exc}"
        ) from exc
    finally:
        if staging is not None:
            with suppress(OSError):
                staging.rmdir()
    # A checkout that cannot be read cannot be verified as unchanged.
    try:
        handle = replace(handle, initial_contents=worktree_contents(handle))
    except (GitError, OSError, ValueError, RecursionError):
        pass
    handle.require_directories()
    return handle


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _sync_dir(path: Path) -> None:
    if os.name == "nt":
        # File data is committed separately. Windows publishes entries using
        # write-through moves in place of fsync on directory descriptors.
        if not stat.S_ISDIR(get_platform().lstat(path).st_mode):
            raise GitError("Delivery storage is not a directory")
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _mkdir_private(path: Path, *, exist_ok: bool = False) -> None:
    if os.name == "nt":
        # Let the directory inherit its parent's DACL on Python 3.12+.
        path.mkdir(exist_ok=exist_ok)
    else:
        path.mkdir(mode=0o700, exist_ok=exist_ok)


def _prepare_storage(path: Path) -> None:
    if path.is_dir():
        if os.name == "nt":
            get_platform().lstat(path)
        return
    _prepare_storage(path.parent)
    _mkdir_private(path, exist_ok=True)
    _sync_dir(path.parent)


def _write_durable(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as output:
        output.write(data)
        output.flush()
        os.fsync(output.fileno())


def _capture_git(
    cwd: Path, args: list[str], *, env: dict[str, str] | None = None,
    input_bytes: bytes | None = None,
) -> bytes:
    proc = _run_git(args, cwd, timeout=30, text=False, env=env, input_bytes=input_bytes)
    if proc.returncode:
        raise GitError(f"Deliverable Git operation failed: {args[0]}")
    return proc.stdout


def git_checkout_root(path: Path) -> Path:
    top = _capture_git(path, ["rev-parse", "--show-toplevel"])
    return Path(os.fsdecode(top.removesuffix(b"\n"))).resolve()


def _git_paths(data: bytes) -> set[str]:
    return {os.fsdecode(path) for path in data.split(b"\0") if path}


def _relative_entry(name: str) -> Path:
    if os.name == "nt":
        _windows_delivery_path(name)
    relative = Path(name)
    if "\0" in name or relative.is_absolute() or not relative.parts or relative.as_posix() != name or any(
        part in (".", "..") or part.lower() in (".git", _RESTORE_STATE) for part in relative.parts
    ):
        raise GitError("Unsafe deliverable path")
    return relative


def _windows_delivery_path(name: str) -> PureWindowsPath:
    relative = PureWindowsPath(name)
    if (relative.anchor or not relative.parts or relative.as_posix() != name
            or any(part in (".", "..") or part.endswith((".", " ")) or is_reserved_windows_name(part)
                   or re.search(r'[<>:"|?*\x00-\x1f]|~[0-9]', part)
                   for part in relative.parts)):
        raise GitError("Unsafe Windows deliverable path")
    return relative


def _check_windows_entries(names: Iterable[str]) -> None:
    """Refuse case aliases of files or any directory prefix on Windows."""
    if os.name == "nt":
        spellings: dict[PureWindowsPath, str] = {}
        for name in names:
            path = _windows_delivery_path(name)
            for part in (path, *path.parents):
                spelling = part.as_posix()
                if spellings.setdefault(part, spelling) != spelling:
                    raise GitError("Case-aliased paths in Windows deliverable")


def _worktree_file_mode(info: os.stat_result, index_entry: tuple[str, str] | None) -> str:
    if stat.S_ISLNK(info.st_mode):
        return "120000"
    if os.name == "nt":
        if index_entry and index_entry[0] == "120000":
            raise GitError("Windows worktree has a Git symlink without native symlink support")
        return "100755" if index_entry and index_entry[0] == "100755" else "100644"
    return "100755" if info.st_mode & stat.S_IXUSR else "100644"


def _project_scope(value: object) -> Path:
    if not isinstance(value, str):
        raise GitError("Invalid deliverable project path")
    return Path(".") if value == "." else _relative_entry(value)


def _check_project_paths(names: Iterable[str], project: Path) -> None:
    for name in names:
        if not isinstance(name, str):
            raise GitError("Invalid deliverable file path")
        path = _relative_entry(name)
        if path == project or not path.is_relative_to(project):
            raise DeliverableScopeError("Deliverable contains changes outside the registered project")


def _safe_entry(root: Path, name: str) -> Path:
    relative = _relative_entry(name)
    if os.name == "nt":
        try:
            get_platform().lstat(root / relative)
        except (FileNotFoundError, NotADirectoryError):
            pass
        except UnsafePathError as exc:
            raise GitError(f"Unsafe Windows deliverable entry: {name!r}") from exc
        return root / relative
    parent = root
    for part in relative.parts[:-1]:
        parent = parent / part
        if parent.is_symlink():
            raise GitError("Deliverable path has a symlink ancestor")
    return root / relative


def _read_regular_entry(fd: int, current: Callable[[], os.stat_result], before: os.stat_result,
                        limit: int, *, windows: bool = False) -> bytes:
    def identity(info: os.stat_result, *, cross_check: bool = False) -> tuple:
        # Windows path stat can infer execute bits from the suffix and report
        # creation time as ctime. Compare each full snapshot against its own API.
        mode = info.st_mode
        change_time = info.st_ctime_ns
        if windows and cross_check:
            mode &= ~0o111
            change_time = getattr(info, "st_birthtime_ns", None)
        return (info.st_dev, info.st_ino, mode, info.st_nlink,
                info.st_size, info.st_mtime_ns, change_time)

    with os.fdopen(fd, "rb") as source:
        opened = os.fstat(source.fileno())
        if (not opened.st_ino or opened.st_nlink != 1 or not stat.S_ISREG(opened.st_mode)
                or opened.st_size > limit
                or identity(opened, cross_check=True) != identity(before, cross_check=True)):
            raise GitError("Unsafe or changed delivery file")
        data = source.read(limit + 1)
        if (len(data) != opened.st_size or identity(os.fstat(source.fileno())) != identity(opened)
                or identity(current()) != identity(before)):
            raise GitError("Delivery file changed during reading")
    return data


def _read_windows_delivery_entry(platform: Any, path: Path, limit: int) -> tuple[os.stat_result, bytes]:
    with platform.pin_directory(path.parent, private=False):
        info = platform.lstat(path)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise GitError("Unsafe Windows delivery file")
        fd = platform.open_nofollow(path, os.O_RDONLY, private=False)
        return info, _read_regular_entry(fd, lambda: platform.lstat(path), info, limit, windows=True)


def _read_delivery_entry(root: Path, name: str, limit: int = _MAX_DELIVERABLE_FILE_BYTES,
                         *, allow_link: bool = False) -> tuple[os.stat_result, bytes]:
    """Read beneath pinned directories without following links or accepting hard links."""
    relative = _relative_entry(name)
    platform = get_platform()
    try:
        if platform.os_family == "windows":
            return _read_windows_delivery_entry(platform, root / relative, limit)
        with ExitStack() as descriptors:
            parent = root.absolute()
            fd = platform.open_directory(parent.anchor)
            descriptors.callback(os.close, fd)
            for part in (*parent.parts[1:], *relative.parts[:-1]):
                fd = platform.open_directory(part, dir_fd=fd)
                descriptors.callback(os.close, fd)

            def current() -> os.stat_result:
                return os.stat(relative.name, dir_fd=fd, follow_symlinks=False)

            info = current()
            if allow_link and stat.S_ISLNK(info.st_mode):
                data = os.fsencode(os.readlink(relative.name, dir_fd=fd))
                after = current()
                if ((after.st_dev, after.st_ino, after.st_mtime_ns, after.st_ctime_ns)
                        != (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
                        or len(data) > min(4096, limit)):
                    raise GitError("Unsafe or changed delivery link")
                return info, data
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
                raise GitError("Expected a singly linked regular delivery file within the size limit")
            source = platform.open_nofollow(relative.name, os.O_RDONLY, dir_fd=fd, nonblocking=True)
            return info, _read_regular_entry(source, current, info, limit)
    except (UnsafePathError, PlatformUnsupportedError) as exc:
        raise GitError("Unsafe delivery entry") from exc


def _sensitive_entry(name: str, excludes: list[str]) -> bool:
    path = Path(name)
    return is_provider_config_path(name) or any(is_sensitive_path(str(part), excludes) for part in (path, *path.parents) if part != Path("."))


def sensitive_deliverable_path(name: str, excludes: list[str] | None = None) -> bool:
    """Return whether a relative path is protected by the sensitive-path rules."""
    return _sensitive_entry(name, [*DEFAULT_SENSITIVE_EXCLUDES, *(excludes or [])])


def _ignored_entries(cwd: Path, names: set[str], git_args: tuple[str, ...] = ()) -> set[str]:
    if not names:
        return set()
    proc = _run_git(
        [*git_args, "check-ignore", "--no-index", "-z", "--stdin"], cwd=cwd, text=False,
        input_bytes=b"\0".join(os.fsencode(name) for name in sorted(names)) + b"\0",
    )
    if proc.returncode not in (0, 1):
        raise GitError("Cannot verify Git ignore rules for deliverable paths")
    return _git_paths(proc.stdout)


def _check_new_ignored_entries(
    root: Path, names: set[str], base: dict[str, tuple[str, str]],
) -> set[str]:
    ignored = _ignored_entries(root, names)
    if not names - ignored:
        return ignored
    parents = {parent.as_posix() for name in names - ignored for parent in Path(name).parents}
    rules = {name: oid for name, (mode, oid) in base.items()
             if Path(name).name == ".gitignore" and Path(name).parent.as_posix() in parents
             and mode in ("100644", "100755")}
    if not rules:
        return ignored
    git_dir = os.fsdecode(_capture_git(root, ["rev-parse", "--absolute-git-dir"]).removesuffix(b"\n"))
    with tempfile.TemporaryDirectory(prefix="oksoko-ignore-") as temp:
        view = Path(temp)
        for name, oid in rules.items():
            if int(_capture_git(root, ["cat-file", "-s", oid])) > _MAX_DELIVERABLE_FILE_BYTES:
                raise GitError("Git ignore rules exceed the verification limit")
            target = _safe_entry(view, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(_capture_git(root, ["cat-file", "blob", oid]))
        return ignored | _ignored_entries(view, names - ignored, (f"--git-dir={git_dir}", f"--work-tree={view}"))


def _read_link(root: Path, name: str) -> str | None:
    path = root / name
    try:
        return os.readlink(path)
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.EINVAL):
            raise
        return None


def _verify_link_target(
    name: str, target: str, lookup: Callable[[str], str | None], excludes: list[str],
    project: Path,
) -> None:
    """Resolve a link component by component in the current or proposed checkout."""
    def components(value: str) -> tuple[str, ...]:
        if not value or "\0" in value or Path(value).is_absolute():
            raise GitError(f"Unsafe deliverable symlink: {name!r}")
        return Path(value).parts

    resolved = list(Path(name).parent.parts)
    remaining = deque(components(target))
    hops = 0
    while remaining:
        part = remaining.popleft()
        if part == "..":
            if not resolved:
                raise GitError(f"Deliverable symlink escapes the checkout: {name!r}")
            if len(resolved) == len(project.parts):
                raise DeliverableScopeError("Deliverable symlink leaves the registered project")
            resolved.pop()
            continue
        resolved.append(part)
        relative = "/".join(resolved)
        if part.lower() in (".git", _RESTORE_STATE) or _sensitive_entry(relative, excludes):
            raise GitError(f"Deliverable symlink targets protected paths: {name!r}")
        link = lookup(relative)
        if link is not None:
            hops += 1
            if hops >= 40:
                raise GitError(f"Too many deliverable symlink hops: {name!r}")
            resolved.pop()
            remaining.extendleft(reversed(components(link)))


def _tree_entries(data: bytes) -> dict[str, tuple[str, str]]:
    entries = {}
    for record in data.split(b"\0"):
        if record:
            metadata, name = record.split(b"\t", 1)
            mode, _, oid = metadata.decode("ascii").split()
            entries[os.fsdecode(name)] = (mode, oid)
    return entries


def _raw_blob_oid(data: bytes, algorithm: str) -> str:
    return hashlib.new(algorithm, f"blob {len(data)}\0".encode() + data).hexdigest()


def _index_entries(root: Path, *, reject_unmerged: bool = False) -> Iterator[tuple[str, str, str, str]]:
    for record in _capture_git(root, ["ls-files", "--stage", "-z"]).split(b"\0"):
        if record:
            metadata, name = record.split(b"\t", 1)
            mode, oid, stage = metadata.decode("ascii").split()
            if reject_unmerged and stage != "0":
                raise GitError("Deliverable worktree has an unresolved Git index")
            yield os.fsdecode(name), mode, oid, stage


def _protected_blobs(root: Path, base_ref: str, excludes: list[str],
                     limit: int = _MAX_DELIVERABLE_FILE_BYTES) -> set[str]:
    """Collect raw and canonical protected identities from Git and the current checkout."""
    entries = [_tree_entries(_capture_git(root, ["ls-tree", "-r", "-z", ref])) for ref in (base_ref, "HEAD")]
    names = {name for tree in entries for name in tree if _sensitive_entry(name, excludes)}
    oids = {oid for tree in entries for name, (_, oid) in tree.items() if name in names}
    for name, _, oid, _ in _index_entries(root):
        if _sensitive_entry(name, excludes):
            names.add(name)
            oids.add(oid)
    for options in ([], ["--ignored"]):
        names.update(name for name in _git_paths(_capture_git(
            root, ["ls-files", "--others", *options, "--exclude-standard", "-z"],
        )) if _sensitive_entry(name, excludes))
    algorithm = "sha256" if len(base_ref) == 64 else "sha1"
    for name in sorted(names):
        try:
            path = _safe_entry(root, name)
            if stat.S_ISDIR(path.lstat().st_mode):
                continue
            info, data = _read_delivery_entry(root, name, limit, allow_link=True)
        except (FileNotFoundError, NotADirectoryError):
            continue
        oids.add(_raw_blob_oid(data, algorithm))
        if stat.S_ISREG(info.st_mode):
            oids.add(_canonical_blob(root, name, data))
    return oids


def _blob_id(path: Path, file_stat: os.stat_result, algorithm: str) -> str | None:
    digest = hashlib.new(algorithm)
    if stat.S_ISLNK(file_stat.st_mode):
        content = os.fsencode(os.readlink(path))
        digest.update(f"blob {len(content)}\0".encode())
        digest.update(content)
    elif stat.S_ISREG(file_stat.st_mode):
        digest.update(f"blob {file_stat.st_size}\0".encode())
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(65536), b""):
                digest.update(chunk)
    else:
        return None
    return digest.hexdigest()


def _private_git_objects(root: Path, storage: Path) -> dict[str, str]:
    """Make Git conversion objects transient, even if capture rejects their contents."""
    alternate = _capture_git(root, ["rev-parse", "--path-format=absolute", "--git-path", "objects"]).removesuffix(b"\n")
    if b"\n" in alternate:
        raise GitError("Unsupported newline in Git object directory")
    info = storage / "info"
    info.mkdir(mode=0o700, parents=True)
    (info / "alternates").write_bytes(alternate + b"\n")
    return {"GIT_OBJECT_DIRECTORY": str(storage)}


def _canonical_blob(
    root: Path, name: str, data: bytes, *, env: dict[str, str] | None = None,
) -> str:
    # Text, encoding, and ident are native conversions. Never run a configured
    # clean/smudge command while capturing worker files or applying a bundle.
    attr = _capture_git(root, ["check-attr", "-z", "filter", "--", name], env=env)
    if attr.split(b"\0")[2] not in (b"unset", b"unspecified"):
        raise GitError(f"External Git filter is unsupported for {name!r}")
    args = ["hash-object", "--stdin", f"--path={name}"]
    if env is not None:
        args.append("-w")
    return _capture_git(root, args, env=env, input_bytes=data).strip().decode("ascii")


def _bounded_file(path: Path, limit: int) -> bytes:
    with path.open("rb") as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        raise GitError(f"Deliverable file exceeds size limit: {path.name!r}")
    return data


def _bounded_blob(root: Path, oid: str, limit: int, env: dict[str, str]) -> bytes:
    if int(_capture_git(root, ["cat-file", "-s", oid], env=env)) > limit:
        raise GitError("Canonical Git blob exceeds the verification limit")
    return _capture_git(root, ["cat-file", "blob", oid], env=env)


def _rmtree_readonly(path: Path) -> None:
    """Remove a private tree that can contain read-only Git objects.

    What somebody else deletes meanwhile is gone, too, and no error.
    """
    def retry(func, name, exc):
        if isinstance(exc, FileNotFoundError):
            return
        if not isinstance(exc, PermissionError) or func not in (os.unlink, os.rmdir):
            raise exc
        target = Path(name)
        if os.name == "nt":
            _make_deletable(target, exc)
        else:
            # Only the directory around an entry must be writable. The mode of a file can belong to a hard link
            # outside this tree, and the directory around the tree itself is not ours.
            mode = target.parent.lstat().st_mode
            if target == path or mode & stat.S_IWUSR or not stat.S_ISDIR(mode):
                raise exc
            os.chmod(target.parent, stat.S_IMODE(mode) | stat.S_IWUSR)
        func(target)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:
        shutil.rmtree(path, onerror=lambda func, name, exc_info: retry(func, name, exc_info[1]))


def _make_deletable(path: Path, exc: PermissionError) -> None:
    """Clear the Windows read-only attribute only on an entry without other links."""
    info = path.lstat()
    if info.st_nlink > 1 or stat.S_ISLNK(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise exc
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)


def capture_worktree_deliverable(
    handle: WorktreeHandle,
    deliverables_root: Path,
    task_id: str,
    *,
    sensitive_excludes: list[str] | None = None,
    max_file_bytes: int = _MAX_DELIVERABLE_FILE_BYTES,
    max_diff_summary_bytes: int = 65_536,
    include_diff_stats: bool = False,
    require_changes: bool = False,
    unfinished: bool = False,
) -> DeliverableBundle:
    """Snapshot worktree bytes against the original base using a private Git index.

    ``unfinished`` marks the changes of a writer that ran out of time. The approved digest covers the mark.
    """
    excludes = [*DEFAULT_SENSITIVE_EXCLUDES, *(sensitive_excludes or [])]
    wt = handle.worktree_path
    project = _project_scope(handle.project_rel_path.as_posix())

    def paths(*args: str) -> set[str]:
        return _git_paths(_capture_git(wt, list(args)))

    def sensitive_name(name: str) -> bool:
        return _sensitive_entry(name, excludes)

    base = handle.base_ref
    algorithm = "sha256" if len(base) == 64 else "sha1"
    base_entries = _tree_entries(_capture_git(wt, ["ls-tree", "-r", "-z", base]))
    head_entries = _tree_entries(_capture_git(wt, ["ls-tree", "-r", "-z", "HEAD"]))
    index_entries = {name: (mode, oid) for name, mode, oid, _ in _index_entries(wt, reject_unmerged=True)}

    changed = paths("ls-files", "--others", "--exclude-standard", "-z")
    ignored = paths("ls-files", "--others", "--ignored", "--exclude-standard", "-z")
    tracked = set(base_entries) | set(head_entries) | set(index_entries)
    _check_windows_entries(changed | ignored | tracked)
    _check_project_paths(changed | ignored, project)
    _check_project_paths(
        (name for name in tracked
         if base_entries.get(name) != head_entries.get(name) or base_entries.get(name) != index_entries.get(name)),
        project,
    )
    secret_blobs = _protected_blobs(wt, base, excludes, max_file_bytes)
    if handle.repo_root != wt:
        secret_blobs.update(_protected_blobs(handle.repo_root, base, excludes, max_file_bytes))
    for name in tracked | ignored | changed:
        if name not in tracked and not sensitive_name(name):
            continue
        src = _safe_entry(wt, name)
        try:
            file_stat = src.lstat()
        except (FileNotFoundError, NotADirectoryError):
            if name in base_entries or sensitive_name(name):
                changed.add(name)
            continue
        old_entry = base_entries.get(name)
        if stat.S_ISDIR(file_stat.st_mode):
            if (src / ".git").exists() or (old_entry and old_entry[0] == "160000"):
                changed.add(name)
            elif old_entry:
                changed.add(name)
            continue
        if sensitive_name(name) and name not in tracked:
            changed.add(name)
            continue
        if stat.S_ISREG(file_stat.st_mode):
            if file_stat.st_size > max_file_bytes:
                if file_stat.st_nlink != 1:
                    raise GitError("Unsafe multiply-linked delivery file")
                oid = _blob_id(src, file_stat, algorithm)
            else:
                _, raw = _read_delivery_entry(wt, name, max_file_bytes)
                oid = _raw_blob_oid(raw, algorithm)
                if old_entry and old_entry[1] != oid:
                    oid = _canonical_blob(wt, name, raw)
        else:
            oid = _blob_id(src, file_stat, algorithm)
        mode = _worktree_file_mode(file_stat, index_entries.get(name))
        if not oid or (mode, oid) != old_entry:
            changed.add(name)

    _check_project_paths(changed, project)
    ignored.update(_check_new_ignored_entries(wt, changed - set(base_entries), base_entries))
    sensitive = {name for name in changed | ignored if sensitive_name(name)}
    tool_cache = set()
    for name in (changed | ignored) - sensitive - tracked:
        if _TOOL_CACHE_DIRS.intersection(Path(name).parts[:-1]):
            try:
                if stat.S_ISREG(_safe_entry(wt, name).lstat().st_mode):
                    tool_cache.add(name)
            except FileNotFoundError:
                pass
    changed -= sensitive | ignored | tool_cache

    safe_task = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in task_id)
    if not safe_task:
        raise GitError("Invalid deliverable task ID")
    _prepare_storage(deliverables_root)
    final_dir = deliverables_root / safe_task
    if final_dir.exists() or final_dir.is_symlink():
        raise GitError("Deliverable already exists; worktree retained")

    records: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix=".capture-", dir=deliverables_root) as temp:
        staging = Path(temp)
        files = staging / "files"
        files.mkdir(mode=0o700)
        index = staging / "index"
        objects = staging / "objects"
        try:
            env = _private_git_objects(wt, objects)
            env["GIT_INDEX_FILE"] = str(index)
            _capture_git(wt, ["read-tree", base], env=env)
            updates = []
            additions = []
            for name in sorted(changed):
                src = _safe_entry(wt, name)
                try:
                    file_stat = src.lstat()
                except (FileNotFoundError, NotADirectoryError):
                    file_stat = None
                old_entry = base_entries.get(name)
                old_mode = old_entry[0] if old_entry else None
                if old_mode == "160000" or (file_stat and stat.S_ISDIR(file_stat.st_mode)
                                            and (src / ".git").exists()):
                    raise GitError(f"Unsupported nested Git repository or gitlink: {name!r}")
                if old_entry and old_mode in ("100644", "100755") and old_entry[1] not in secret_blobs:
                    oid = old_entry[1]
                    if int(_capture_git(wt, ["cat-file", "-s", oid])) > max_file_bytes:
                        raise GitError(f"Base file exceeds sensitive-content scan limit: {name!r}")
                    if contains_private_key_content(_capture_git(wt, ["cat-file", "blob", oid])):
                        secret_blobs.add(oid)
                if old_entry and old_entry[1] in secret_blobs:
                    sensitive.add(name)
                    continue
                if file_stat is None or stat.S_ISDIR(file_stat.st_mode):
                    if old_mode is not None:
                        updates.append(b"0 " + b"0" * len(base) + b"\t" + os.fsencode(name) + b"\0")
                        records.append({"path": name, "status": "D", "size_bytes": 0, "sha256": None})
                    elif file_stat is not None:
                        raise GitError(f"Unsupported directory entry: {name!r}")
                    continue
                if file_stat.st_size > max_file_bytes:
                    raise GitError(f"Deliverable file exceeds size limit: {name!r}")
                if stat.S_ISLNK(file_stat.st_mode):
                    target = os.readlink(src)
                    _verify_link_target(name, target, lambda candidate: _read_link(wt, candidate), excludes, project)
                    data = os.fsencode(target)
                    mode = "120000"
                elif stat.S_ISREG(file_stat.st_mode):
                    file_stat, data = _read_delivery_entry(wt, name, max_file_bytes)
                    mode = _worktree_file_mode(file_stat, index_entries.get(name))
                else:
                    raise GitError(f"Unsupported deliverable file type: {name!r}")
                if len(data) > max_file_bytes:
                    raise GitError(f"Deliverable file exceeds size limit: {name!r}")
                if mode == "120000":
                    oid = _capture_git(wt, ["hash-object", "-w", "--stdin"], env=env, input_bytes=data).strip().decode("ascii")
                    canonical = data
                else:
                    oid = _canonical_blob(wt, name, data, env=env)
                    canonical = _bounded_blob(wt, oid, max_file_bytes, env)
                if (oid in secret_blobs or _raw_blob_oid(data, algorithm) in secret_blobs
                        or contains_private_key_content(data) or contains_private_key_content(canonical)):
                    secret_blobs.add(oid)
                    sensitive.add(name)
                    continue
                if (mode, oid) == old_entry:
                    continue
                dst = _safe_entry(files, name)
                dst.parent.mkdir(parents=True, exist_ok=True)
                _write_durable(dst, data)
                additions.append(f"{mode} {oid}".encode() + b"\t" + os.fsencode(name) + b"\0")
                records.append({
                    "path": name, "status": "M" if old_mode else "A", "size_bytes": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(), "mode": mode, "canonical_oid": oid,
                })

            if (require_changes and not sensitive and not (ignored - tool_cache)
                    and not any(not _OKSOKO_PATHS.intersection(Path(row["path"]).parts) for row in records)):
                raise NoWorktreeChanges()

            _capture_git(wt, ["update-index", "-z", "--index-info"], env=env,
                         input_bytes=b"".join(updates + additions))
            diff_args = ["diff", "--cached", "--no-renames", "--no-ext-diff", "--no-textconv"]
            actual_paths = _git_paths(_capture_git(wt, [*diff_args, "--name-only", "-z", base], env=env))
            if actual_paths != {record["path"] for record in records}:
                raise GitError("Patch and deliverable manifest disagree on the changed paths")
            patch = _capture_git(wt, [*diff_args, "--binary", base], env=env)
            summary = _capture_git(wt, [*diff_args, base], env=env)
            diff_stats = None
            if include_diff_stats:
                numstat = _capture_git(wt, [*diff_args, "--numstat", "-z", base], env=env)
                diff_stats = {"files_changed": len(records), "insertions": 0, "deletions": 0, "binary_files": 0}
                for row in numstat.rstrip(b"\0").split(b"\0") if numstat else ():
                    added, deleted, _ = row.split(b"\t", 2)
                    if added == b"-":
                        diff_stats["binary_files"] += 1
                    else:
                        diff_stats["insertions"] += int(added)
                        diff_stats["deletions"] += int(deleted)
            _write_durable(staging / "changes.patch", patch)
            manifest = {
                "format_version": 3, "task_id": task_id, "created_at": utc_now_iso(), "base_ref": base,
                "branch_name": handle.branch_name, "project_rel_path": handle.project_rel_path.as_posix(),
                "main_tree_was_dirty": handle.main_tree_was_dirty, "files": records,
                "skipped_sensitive_files": sorted(sensitive), "ignored_files": sorted(ignored - sensitive - tool_cache),
                "tool_cache_files": sorted(tool_cache),
                "patch_sha256": hashlib.sha256(patch).hexdigest(),
                **({"unfinished": True} if unfinished else {}),
            }
            index.unlink()
        finally:
            if objects.exists():
                _rmtree_readonly(objects)
        manifest_bytes = (json.dumps(manifest, indent=2) + "\n").encode()
        manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
        _write_durable(staging / "manifest.json", manifest_bytes)
        _write_durable(staging / "manifest.sha256", manifest_sha256.encode())
        if verify_deliverable(staging) != manifest:
            raise GitError("Deliverable manifest differs from captured worktree")

        for directory, _, _ in os.walk(staging, topdown=False):
            _sync_dir(Path(directory))
        try:
            _publish_move(staging, final_dir)
        except OSError as exc:
            if exc.errno in (errno.EEXIST, errno.ENOTEMPTY):
                raise GitError("Deliverable already published; worktree retained") from exc
            raise
        try:
            _sync_dir(deliverables_root)
        except OSError:
            _publish_move(final_dir, staging)
            raise

    safe_summary = redact_secrets(summary.decode("utf-8", errors="replace")).encode("utf-8")
    diff_summary = safe_summary[:max_diff_summary_bytes].decode("utf-8", errors="ignore")
    if len(safe_summary) > max_diff_summary_bytes:
        diff_summary += "\n...[diff summary truncated; full artifact in deliverable_dir]"
    return DeliverableBundle(
        deliverable_dir=final_dir, manifest_path=final_dir / "manifest.json",
        patch_path=final_dir / "changes.patch", base_ref=base, branch_name=handle.branch_name,
        files=tuple(records), skipped_sensitive_files=tuple(sorted(sensitive)),
        ignored_files=tuple(sorted(ignored - sensitive - tool_cache)), diff_summary=diff_summary, verified=True,
        tool_cache_files=tuple(sorted(tool_cache)),
        manifest_sha256=manifest_sha256, diff_stats=diff_stats,
    )


class DeliverySnapshot:
    """Compare metadata before and after verification and again before publication."""

    def __init__(self) -> None:
        self._entries: dict[Path, tuple[int, ...] | None] = {}

    @staticmethod
    def _identity(path: Path) -> tuple[int, ...] | None:
        try:
            info = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return None
        return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def observe(self, path: Path) -> None:
        if path not in self._entries:
            self._entries[path] = self._identity(path)

    def require_unchanged(self) -> None:
        if any(self._identity(path) != identity for path, identity in self._entries.items()):
            raise GitError("Deliverable or link target changed during verification")


def verify_deliverable(
    deliverable_dir: Path, *, checkout_root: Path | None = None,
    sensitive_excludes: list[str] | None = None, snapshot: DeliverySnapshot | None = None,
) -> dict[str, Any]:
    """Verify manifest integrity and SHA-256 digests of every stored deliverable file."""
    manifest, _ = verify_deliverable_with_digest(
        deliverable_dir, checkout_root=checkout_root, sensitive_excludes=sensitive_excludes, snapshot=snapshot,
    )
    return manifest


def verify_deliverable_with_digest(
    deliverable_dir: Path, *, checkout_root: Path | None = None,
    sensitive_excludes: list[str] | None = None, snapshot: DeliverySnapshot | None = None,
) -> tuple[dict[str, Any], str]:
    """Verify a deliverable and hash the exact manifest bytes used for verification."""
    deliverable_dir = get_platform().canonical_state_path(deliverable_dir)
    if os.name == "nt":
        platform = get_platform()
        for name in ("manifest.json", "manifest.sha256", "changes.patch", "files"):
            try:
                platform.lstat(deliverable_dir / name)
            except FileNotFoundError:
                pass
            except UnsafePathError as exc:
                raise GitError("Deliverable contains an unsafe Windows path") from exc
    excludes = [*DEFAULT_SENSITIVE_EXCLUDES, *(sensitive_excludes or [])]
    observe = snapshot.observe if snapshot is not None else lambda _: None
    manifest_path = deliverable_dir / "manifest.json"
    observe(deliverable_dir)
    observe(manifest_path)
    if deliverable_dir.is_symlink() or manifest_path.is_symlink() or not manifest_path.is_file():
        raise GitError("Deliverable manifest is missing or unsafe")
    raw = _bounded_file(manifest_path, _MAX_DELIVERABLE_FILE_BYTES)
    digest = hashlib.sha256(raw).hexdigest()
    try:
        manifest = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise GitError("Invalid deliverable manifest JSON") from exc
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), list):
        raise GitError("Invalid deliverable manifest structure")
    checksum = deliverable_dir / "manifest.sha256"
    observe(checksum)
    version = manifest.get("format_version")
    if version not in (None, 1, 2, 3):
        raise GitError("Unsupported deliverable format")
    if version in (2, 3) or checksum.exists() or checksum.is_symlink():
        if (checksum.is_symlink() or not checksum.is_file()
                or digest.encode("ascii") != _bounded_file(checksum, 64)):
            raise GitError("Deliverable manifest checksum mismatch")
    project = _project_scope(manifest.get("project_rel_path", "."))
    files_dir = deliverable_dir / "files"
    observe(files_dir)
    if files_dir.is_symlink():
        raise GitError("Unsafe deliverable files directory")
    seen: set[str] = set()
    links: dict[str, str] = {}
    for entry in manifest["files"]:
        if not isinstance(entry, dict) or entry.get("status") not in ("A", "M", "D"):
            raise GitError("Invalid deliverable file record")
        name = entry.get("path")
        _check_project_paths((name,), project)
        if name in seen:
            raise GitError("Duplicate deliverable file record")
        seen.add(name)
        if _sensitive_entry(name, excludes):
            raise GitError(f"Deliverable uses a protected path: {name!r}")
        if entry["status"] == "D":
            continue
        oid = entry.get("canonical_oid")
        if version == 3 and (not isinstance(oid, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid)):
            raise GitError("Invalid canonical Git blob in deliverable")
        if entry.get("mode", "100644") not in ("100644", "100755", "120000"):
            raise GitError("Invalid deliverable file mode")
        stored = _safe_entry(files_dir, name)
        for parent in reversed(Path(name).parents):
            observe(files_dir / parent)
        observe(stored)
        if stored.is_symlink() or not stored.is_file():
            raise GitError(f"Deliverable file missing on disk: {name}")
        is_link = entry.get("mode") == "120000"
        _, data = _read_delivery_entry(files_dir, name, 4096 if is_link else _MAX_DELIVERABLE_FILE_BYTES)
        if len(data) != entry.get("size_bytes") or hashlib.sha256(data).hexdigest() != entry.get("sha256"):
            raise GitError(f"Deliverable SHA-256 mismatch for {name}")
        if is_link:
            links[name] = os.fsdecode(data)
        elif contains_private_key_content(data):
            raise GitError(f"Deliverable contains private-key material: {name!r}")

    _check_windows_entries(seen)

    def proposed_link(name: str) -> str | None:
        if name in seen or checkout_root is None:
            return links.get(name)
        observe(checkout_root / name)
        return _read_link(checkout_root, name)

    for name, target in links.items():
        _verify_link_target(name, target, proposed_link, excludes, project)
    for key in ("skipped_sensitive_files", "ignored_files", "tool_cache_files"):
        names = manifest.get(key, [])
        if not isinstance(names, list):
            raise GitError("Invalid deliverable exclusions")
        _check_project_paths(names, project)
        if key == "tool_cache_files" and any(
            not _TOOL_CACHE_DIRS.intersection(Path(name).parts[:-1])
            or name in seen or _sensitive_entry(name, excludes)
            for name in names
        ):
            raise GitError("Invalid deliverable tool cache exclusions")
    patch_path = deliverable_dir / "changes.patch"
    observe(patch_path)
    if patch_path.is_symlink() or not patch_path.is_file() or _sha256_file(patch_path) != manifest.get("patch_sha256"):
        raise GitError("Deliverable patch missing or corrupted")
    if snapshot is not None:
        snapshot.require_unchanged()
    return manifest, digest


def read_verified_patch_preview(deliverable_dir: Path, expected_sha256: object, limit: int) -> tuple[bytes, int]:
    """Read a bounded prefix of changes.patch after proving the whole file matches the verified digest.

    The file is opened without following links and must be a regular file. It is hashed while it is read, so the
    returned bytes come from the same stream the digest covers. Returns the first ``limit`` bytes and the file size.
    """
    if not isinstance(expected_sha256, str) or limit < 0:
        raise GitError("Deliverable patch missing or corrupted")
    try:
        fd = get_platform().open_nofollow(deliverable_dir / "changes.patch", os.O_RDONLY, nonblocking=True)
    except (OSError, UnsafePathError) as exc:
        raise GitError("Deliverable patch missing or corrupted") from exc
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise GitError("Deliverable patch missing or corrupted")
        digest = hashlib.sha256()
        head = bytearray()
        size = 0
        while chunk := fh.read(65536):
            digest.update(chunk)
            size += len(chunk)
            if len(head) < limit:
                head += chunk[: limit - len(head)]
    if digest.hexdigest() != expected_sha256:
        raise GitError("Deliverable patch missing or corrupted")
    return bytes(head), size


def _posix_access_acl(path: Path | int) -> bytes | None:
    if not sys.platform.startswith("linux"):
        return None
    try:
        if isinstance(path, int):
            return os.getxattr(path, "system.posix_acl_access")
        return os.getxattr(path, "system.posix_acl_access", follow_symlinks=False)
    except OSError as exc:
        if exc.errno not in (errno.ENODATA, errno.ENOTSUP):
            raise
        return None


def _restore_identity(
    path: Path, algorithm: str, *, permissions: bool = False, git_root: Path | None = None,
    git_entries: dict[str, tuple[str, str]] | None = None,
) -> dict[str, list[str]] | None:
    """Fingerprint a subtree as raw recovery evidence or as canonical Git content."""
    try:
        info = get_platform().lstat(path) if os.name == "nt" else path.lstat()
    except FileNotFoundError:
        return None
    metadata = []
    if permissions and stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
        raise GitError("Cannot safely restore a multiply-linked file")
    if permissions and os.name == "nt":
        metadata = [hashlib.sha256(get_platform().verified_acl(path)).hexdigest(), str(stat.S_IMODE(info.st_mode))]
    elif permissions:
        acl = None if stat.S_ISLNK(info.st_mode) else _posix_access_acl(path)
        metadata = [str(stat.S_IMODE(info.st_mode)), str(info.st_uid), str(info.st_gid),
                    hashlib.sha256(acl).hexdigest() if acl is not None else ""]
    if stat.S_ISDIR(info.st_mode):
        result = {"": ["dir", "", *metadata]}
        for child in path.iterdir():
            children = _restore_identity(
                child, algorithm, permissions=permissions, git_root=git_root, git_entries=git_entries,
            )
            for name, identity in (children or {}).items():
                result[child.name + ("/" + name if name else "")] = identity
        return result
    if git_root is not None and stat.S_ISREG(info.st_mode):
        name = path.relative_to(git_root).as_posix()
        _, raw = _read_delivery_entry(git_root, name)
        oid = _canonical_blob(git_root, name, raw)
    else:
        oid = _blob_id(path, info, algorithm)
    if oid is None:
        raise GitError("Unsupported destination file type")
    indexed = git_entries.get(path.relative_to(git_root).as_posix()) if git_entries is not None else None
    mode = _worktree_file_mode(info, indexed)
    return {"": [mode, oid, *metadata]}


def _restore_file_mode(destination: Path, previous: list[str] | None, executable: bool) -> None:
    if os.name == "nt":
        acl = get_platform().verified_acl(destination)
        if previous and previous[0] in ("100644", "100755"):
            if hashlib.sha256(acl).hexdigest() != previous[2]:
                raise GitError("Restore cannot preserve the destination Windows DACL")
        with destination.open("r+b") as output:
            os.fsync(output.fileno())
        if previous and previous[0] in ("100644", "100755"):
            destination.chmod(int(previous[3]))
        return
    with destination.open("rb") as output:
        fd = output.fileno()
        mode = 0o700 if executable else 0o600
        if previous and previous[0] in ("100644", "100755"):
            _, _, old_mode, owner, group, acl = previous
            if acl:
                raise GitError("Restore cannot safely replace a file with an extended access ACL")
            info = os.fstat(fd)
            if info.st_uid != int(owner):
                raise GitError("Restore cannot preserve destination ownership")
            if info.st_gid != int(group):
                os.fchown(fd, -1, int(group))
            mode = int(old_mode)
            if executable and previous[0] == "100644":
                mode |= stat.S_IXUSR
            elif not executable and previous[0] == "100755":
                mode &= ~0o111
            mode &= 0o777
        if _posix_access_acl(fd) is not None:
            os.removexattr(fd, "system.posix_acl_access")
        os.fchmod(fd, mode)
        os.fsync(fd)


def _publish_move(source: Path, target: Path) -> None:
    if os.name == "nt":
        from oksoko._windows import move

        move(source, target)
    else:
        os.rename(source, target)


def _directory_identity(info: os.stat_result) -> str:
    return f"{info.st_dev}:{info.st_ino}"


def _require_directory(
    info: os.stat_result | None, identity: str,
    message: str = "The project directory was replaced while the delivery was being applied. "
                   "Put the original directory back and apply the delivery again.",
) -> None:
    if info is None or _directory_identity(info) != identity:
        raise GitError(message)


def _require_directories(directories: Mapping[Path, str], *message: str) -> None:
    """Raise if another directory has taken the place of an approved one."""
    for path, identity in directories.items():
        try:
            info = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            info = None
        _require_directory(info, identity, *message)


def _restore_move(
    root: Path, source: Path, target: Path, directories: Mapping[Path, str] | None = None,
) -> None:
    """Move a directory entry without replacing an entry created by another writer.

    Nothing is moved into or out of a directory that is not the one in ``directories`` any more.
    """
    directories = directories or {}
    if os.name == "nt":
        platform = get_platform()
        for path in (source, target):
            path.relative_to(root)
            platform.verified_acl(path.parent, private=False)
        # The move goes by path. Nobody can replace the directories, or one above them, while they are held.
        with platform.hold_directory(source.parent), platform.hold_directory(target.parent):
            _require_directories(directories)
            platform.lstat(source)
            _publish_move(source, target)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform.startswith("linux"):
        rename, flags = getattr(libc, "renameat2", None), 1  # RENAME_NOREPLACE
    elif sys.platform == "darwin":
        rename, flags = getattr(libc, "renameatx_np", None), 4  # RENAME_EXCL
    else:
        rename, flags = None, 0
    if rename is None:
        raise GitError("Atomic no-replace rename is unavailable on this platform")
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    with ExitStack() as stack:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, root_fd)

        def parent_fd(path: Path) -> int:
            fd, current = root_fd, root
            for part in (None, *path.relative_to(root).parts[:-1]):
                if part is not None:
                    fd, current = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd), current / part
                    stack.callback(os.close, fd)
                if current in directories:
                    _require_directory(os.fstat(fd), directories[current])
            return fd

        src_fd, dst_fd = parent_fd(source), parent_fd(target)
        if rename(src_fd, os.fsencode(source.name), dst_fd, os.fsencode(target.name), flags):
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), str(target))
        os.fsync(dst_fd)
        os.fsync(src_fd)


def _rollback_restore(
    root: Path, journal: Path, plan: dict[str, Any], directories: Mapping[Path, str] | None = None,
    *, published: int | None = None,
) -> None:
    """Undo every move. If a directory was replaced meanwhile, the journal stays for the original one.

    A failed apply names its last published entry. After a crash this is unknown, so every entry can hold an edit.
    """
    move_root = Path(os.path.commonpath((root, journal)))
    _require_directories(directories or {})

    def matches(path: Path, entry: dict[str, Any], actual: dict[str, list[str]]) -> bool:
        info = path.lstat()
        return actual == entry["after"] and [info.st_dev, info.st_ino] == entry["new_inode"]

    for number, entry in reversed(list(enumerate(plan["entries"]))):
        target = _safe_entry(root, entry["path"])
        backup = journal / f"old-{number}"
        staged = journal / f"new-{number}"
        actual = _restore_identity(target, plan["algorithm"], permissions=plan.get("permissions", False))
        staged_present = os.path.lexists(staged)
        has_backup = os.path.lexists(backup)
        installed = entry["after"] is not None and not staged_present
        if installed and actual is not None:
            if not matches(target, entry, actual):
                raise GitError(f"Concurrent change during restore recovery. Original retained in {journal}")
            _restore_move(move_root, target, staged, directories)
            staged_present = True
        if staged_present and (published is None or number <= published):
            # A prior rollback can have moved an edited file here before it stopped.
            staged_actual = _restore_identity(staged, plan["algorithm"], permissions=plan.get("permissions", False))
            if staged_actual is None or not matches(staged, entry, staged_actual):
                if entry["after"] is not None and staged_actual is not None and not os.path.lexists(target):
                    with suppress(FileExistsError):
                        _restore_move(move_root, staged, target, directories)
                raise GitError(f"Concurrent change during restore recovery. Original retained in {journal}")
        if has_backup:
            if os.path.lexists(target):
                raise GitError(f"Restore destination changed. Original retained in {journal}")
            _restore_move(move_root, backup, target, directories)
        # A previous recovery may have completed a rename before its fsync.
        _sync_dir(target.parent)
    _require_directories(directories or {})  # A file that is missing in another directory was not undone.
    _sync_dir(journal)


def _retire_restore(journal: Path, restore_id: str | None = None, *, keep: bool = False) -> Path | None:
    if (journal / "committed").exists() and (restore_id is not None or any(journal.glob("old-*"))):
        # An editor may still hold an open descriptor to an original inode.
        # Keep those inodes recoverable even after a successful publish.
        archive = journal.with_name(f"committed-{restore_id or uuid.uuid4().hex}")
        _publish_move(journal, archive)
        _sync_dir(journal.parent)
        return None
    garbage = journal.with_name(f"retired-{restore_id}" if restore_id is not None else f"cleanup-{uuid.uuid4().hex}")
    _publish_move(journal, garbage)
    _sync_dir(journal.parent)
    if restore_id is not None:
        # Keep the retired plan until the database acknowledges retirement.
        return garbage
    if not keep:
        _rmtree_readonly(garbage)
    return None


def _finish_restore(
    journal: Path, application: RestoreApplication | None, pending_id: str | None,
    *, restore_id: str | None = None, committed: bool = False, retired: bool = False, legacy: bool = False,
) -> None:
    if retired:
        # The previous process may have stopped before syncing the retirement rename.
        _sync_dir(journal.parent)
        garbage = journal if journal.name.startswith("retired-") else None
    else:
        garbage = _retire_restore(journal, restore_id if committed else pending_id)
    if pending_id is not None:
        # Backup removal consults the pending ID under the same checkout lock.
        application.set_pending_id(pending_id, None, committed=committed, **({"legacy_journal": True} if legacy else {}))
    if garbage is not None:
        # Only a cleanup name tells another installation that retirement was recorded.
        _retire_restore(garbage)


def _restore_receipt(
    application: RestoreApplication | None, receipt: object, *, committed: bool, restore_id: str | None = None,
) -> tuple[str, str, list[str], bool]:
    """Validate and dispatch a receipt according to the interrupted restore's metadata."""
    if (not isinstance(receipt, dict) or application is None
            or receipt.get("project_id") != application.project_id):
        raise GitError("Interrupted restore requires apply from its original project")
    if set(receipt) not in (
        {"project_id", "task_id", "manifest_sha256", "applied_files"},
        {"project_id", "task_id", "manifest_sha256", "applied_files", "metadata"},
    ):
        raise GitError("Invalid restore receipt metadata")

    def is_digest(value: object) -> bool:
        return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None

    def valid_paths(value: object) -> bool:
        if not isinstance(value, list) or any(not isinstance(path, str) for path in value):
            return False
        for path in value:
            _relative_entry(path)
        return len(value) == len(set(value))

    task, digest, paths = receipt["task_id"], receipt["manifest_sha256"], receipt["applied_files"]
    if (not isinstance(task, str) or not task or any(not (ch.isalnum() or ch in "-_") for ch in task)
            or not is_digest(digest) or not valid_paths(paths)):
        raise GitError("Invalid restore receipt metadata")
    approval = digest
    if "metadata" in receipt:
        metadata = receipt["metadata"]
        if (not isinstance(metadata, dict) or set(metadata) != {
                "source_manifest_sha256", "staged_manifest_sha256", "approval_sha256", "include_paths",
            } or not is_digest(metadata["source_manifest_sha256"])
                or metadata["staged_manifest_sha256"] != digest
                or not valid_paths(metadata["include_paths"]) or not metadata["include_paths"]
                or metadata["include_paths"] != sorted(metadata["include_paths"])
                or not set(metadata["include_paths"]).issubset(paths)
                or metadata["approval_sha256"] != _include_approval(
                    metadata["source_manifest_sha256"], digest, metadata["include_paths"],
                ) or application.write_receipt is None):
            raise GitError("Invalid included restore receipt metadata")
        approval = metadata["approval_sha256"]

    if application.write_receipt is not None:
        exists = application.write_receipt(dict(receipt, restore_id=restore_id) if restore_id else receipt, committed)
        if committed and not exists:
            raise GitError("Committed restore receipt was not recorded or verified")
    elif application.check_or_record is not None:
        exists = application.check_or_record(task, digest, paths if committed else None)
    else:
        raise GitError("Restore receipt writer is unavailable")
    return task, approval, paths, exists


def _journal_changed(journal: Path) -> bool:
    """Return whether a journal can have changed the checkout.

    An apply moves no file before its plan is published. A journal without a plan, a commit marker or originals
    cannot have changed files. The next apply sets it aside, and nothing waits for it.
    """
    return any(entry in ("plan.json", "committed") or entry.startswith("old-") for entry in os.listdir(journal))


def _read_restore_plan(journal: Path) -> tuple[dict[str, Any], str]:
    descriptor = get_platform().open_nofollow(journal / "plan.json", os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(descriptor, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise GitError("Unsafe restore journal plan")
        raw = source.read()
    try:
        plan = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise GitError("Invalid restore journal plan") from exc
    if not isinstance(plan, dict):
        raise GitError("Invalid restore journal plan")
    # Legacy journals predate restore IDs. Their durable plan identifies the same
    # transaction both at migration time and when Apply opens it again.
    restore_id = plan["restore_id"] if "restore_id" in plan else hashlib.sha256(raw).hexdigest()[:32]
    if not isinstance(restore_id, str) or re.fullmatch(r"[0-9a-f]{32}", restore_id) is None:
        raise GitError("Invalid restore journal identifier")
    return plan, restore_id


def _recover_restore(
    root: Path, state: Path, application: RestoreApplication | None, directories: Mapping[Path, str], *,
    own: str | None = None, unmoved: bool = False, published: int | None = None,
    project_rel_path: Path = Path("."),
) -> tuple[str, str, list[str]] | None:
    """Finish or roll back a journal. A failed apply may recover only the journal it created."""
    journal = state / "active"
    if own is not None:
        try:
            _require_directory(journal.lstat(), own)
        except FileNotFoundError:
            return None
    pending_id = application.pending_id() if application is not None and application.pending_id else None
    retired = own is None and not os.path.lexists(journal)
    if retired:
        if pending_id is None:
            return None
        if re.fullmatch(r"[0-9a-f]{32}", pending_id) is None:
            raise GitError("Invalid pending restore identifier")
        archive = state / f"committed-{pending_id}"
        journal = archive if os.path.lexists(archive) else state / f"retired-{pending_id}"
        if not os.path.lexists(journal):
            return None
    if not is_real_directory(journal.lstat()):
        raise GitError("Unsafe restore journal directory")
    try:
        marker = (journal / "committed").lstat()
    except FileNotFoundError:
        committed = False
    else:
        if not stat.S_ISREG(marker.st_mode) or marker.st_size:
            raise GitError("Invalid restore commit marker")
        committed = True
    try:
        plan, restore_id = _read_restore_plan(journal)
    except FileNotFoundError:
        # Without its plan, nobody can tell where an original belongs.
        if not retired and pending_id is None and not _journal_changed(journal):
            if own is not None:
                _require_directories({journal: own})
            _retire_restore(journal, keep=own is None)
            return None
        raise GitError("Cannot verify the restore journal plan")
    if ((pending_id is not None and restore_id != pending_id)
            or (retired and journal.name.startswith("committed-") and not committed)):
        raise GitError("Cannot verify the pending restore journal")
    receipt = plan.get("application")
    if "application" not in plan:
        try:
            paths = [entry["path"] for entry in plan["entries"]]
            _check_project_paths(paths, project_rel_path)
            for name in paths:
                _safe_entry(root, name)
        except (GitError, OSError, KeyError, TypeError) as exc:
            raise GitError(f"Cannot recover {journal} within the registered project. "
                           "Review the journal and recover it from the checkout that owns all its paths.") from exc
    if ("application" in plan or pending_id is not None) and (
        application is None or not isinstance(receipt, dict) or receipt.get("project_id") != application.project_id
    ):
        raise GitError("Interrupted restore requires apply from its original project")
    recovered = None
    if not committed and not retired:
        if pending_id is None and own is None and receipt is not None and application.set_pending_id is not None:
            # The ledger does not know this journal yet. Without its ID, the restore that wrote it would stay open.
            application.set_pending_id(None, restore_id)
            pending_id = restore_id
        if not unmoved:
            _rollback_restore(root, journal, plan, directories, published=published)
    elif committed and receipt is not None:
        # Establish durability even if the original commit marker sync failed.
        _sync_dir(journal)
        task, approval, paths, _ = _restore_receipt(application, receipt, committed=True, restore_id=restore_id)
        recovered = task, approval, paths
        if pending_id is None and application.set_pending_id is not None:
            application.set_pending_id(None, restore_id, receipt=receipt)
            pending_id = restore_id
    if own is not None:
        _require_directories({journal: own})
    _finish_restore(journal, application, pending_id, restore_id=restore_id if receipt is not None else None,
                    committed=committed, retired=retired, legacy=not committed and "restore_id" not in plan)
    return recovered


def _base_subtree(base: dict[str, tuple[str, str]], name: str) -> dict[str, list[str]] | None:
    if name in base:
        return {"": list(base[name])}
    nested = {p[len(name) + 1:]: list(entry) for p, entry in base.items() if p.startswith(name + "/")}
    if not nested:
        return None
    for path in list(nested):
        for parent in Path(path).parents:
            nested["" if parent == Path(".") else parent.as_posix()] = ["dir", ""]
    return nested


def _restore_attribute_view(
    bundle: Path, root: Path, journal: Path, rows: list[dict[str, Any]],
    index: dict[str, tuple[str, str]], env: dict[str, str], included: dict[str, bytes],
) -> dict[str, str]:
    """Use the proposed native rules when a bundle updates .gitattributes."""
    attribute_edits = {entry["path"]: entry for entry in rows if Path(entry["path"]).name == ".gitattributes"}
    if not attribute_edits:
        return env
    view = journal / "attributes"
    view.mkdir(mode=0o700)
    view_env = {
        **env, "GIT_WORK_TREE": str(view), "GIT_INDEX_FILE": str(journal / "attributes.index"),
        "GIT_DIR": os.fsdecode(_capture_git(root, ["rev-parse", "--absolute-git-dir"]).removesuffix(b"\n")),
    }
    _capture_git(view, ["read-tree", "--empty"], env=view_env)
    attribute_paths = {parent / ".gitattributes" for entry in rows for parent in Path(entry["path"]).parents}
    for relative in sorted(attribute_paths):
        name = relative.as_posix()
        proposed = attribute_edits.get(name)
        if proposed is not None:
            if proposed["status"] == "D":
                continue
            if proposed["mode"] == "120000":
                raise GitError("Symlink cannot supply projected Git attributes")
            raw = included[name] if name in included else _read_delivery_entry(bundle / "files", name)[1]
            if hashlib.sha256(raw).hexdigest() != proposed["sha256"]:
                raise GitError("Git attributes changed during restore staging")
        else:
            existing = _safe_entry(root, name)
            if existing.is_symlink():
                raise GitError("Cannot project symlinked Git attributes")
            if existing.is_file():
                _, raw = _read_delivery_entry(root, name)
            elif name in index and index[name][0] in ("100644", "100755"):
                raw = _bounded_blob(root, index[name][1], _MAX_DELIVERABLE_FILE_BYTES, env)
            else:
                continue
        target = view / relative
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _write_durable(target, raw)
    return view_env


def _include_source(root: Path, name: str, excludes: list[str], project: Path,
                    protected: set[str], algorithm: str) -> tuple[str, bytes]:
    _check_project_paths((name,), project)
    if (_sensitive_entry(name, excludes) or _TOOL_CACHE_DIRS.intersection(Path(name).parts[:-1])
            or _OKSOKO_PATHS.intersection(Path(name).parts)
            or any(unicodedata.category(character) in {"Cc", "Cf", "Cs"} for character in name)
            or redact_secrets(name) != name):
        raise GitError("Excluded delivery path is protected")
    info, raw = _read_delivery_entry(root, name, allow_link=True)
    mode = _worktree_file_mode(info, None)
    if mode == "120000":
        _verify_link_target(name, os.fsdecode(raw), lambda path: _read_link(root, path), excludes, project)
    _check_include_content(raw, protected, algorithm)
    return mode, raw


def _check_include_content(data: bytes, protected: set[str], algorithm: str) -> None:
    decoded = data.decode("utf-8", errors="replace")
    if (_raw_blob_oid(data, algorithm) in protected or contains_private_key_content(data)
            or redact_secrets(decoded) != decoded):
        raise GitError("Included delivery data violates sensitive-file policy")


def _include_protected_blobs(root: Path, worktree: Path, base_ref: str, excludes: list[str]) -> set[str]:
    if (not isinstance(base_ref, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base_ref)
            or root == worktree or worktree.resolve(strict=True) != worktree
            or git_checkout_root(worktree) != worktree):
        raise GitError("Retained worker worktree is unavailable")
    admin = _restore_state_path(worktree).parent
    destination = _restore_state_path(root).parent
    if admin == worktree / ".git" or admin.parent != (
        destination / "worktrees" if destination == root / ".git" else destination.parent
    ):
        raise GitError("Retained worker worktree does not belong to this repository")
    return _protected_blobs(root, base_ref, excludes) | _protected_blobs(worktree, base_ref, excludes)


def excluded_delivery_paths(root: Path, worktree: Path | None, manifest: dict[str, Any],
                            sensitive_excludes: list[str]) -> list[dict[str, Any]]:
    """Describe current inclusion eligibility without exposing excluded bytes."""
    excludes = [*DEFAULT_SENSITIVE_EXCLUDES, *sensitive_excludes]
    base_ref = manifest.get("base_ref")
    sensitive = set(manifest.get("skipped_sensitive_files", ()))
    ignored = set(manifest.get("ignored_files", ()))
    if not sensitive and not ignored:
        return []
    protected = None
    if ignored - sensitive and worktree is not None and manifest.get("format_version") == 3:
        try:
            protected = _include_protected_blobs(root, worktree, base_ref, excludes)
        except (GitError, OSError, ValueError):
            pass
    result = []
    for name in sorted(sensitive | ignored):
        reason = "sensitive_or_secret" if name in sensitive else "protected_or_unavailable"
        if name not in sensitive and protected is not None:
            try:
                _include_source(worktree, name, excludes, _project_scope(manifest.get("project_rel_path", ".")),
                                protected, "sha256" if len(base_ref) == 64 else "sha1")
            except (GitError, OSError, ValueError):
                pass
            else:
                reason = "safe_to_include"
        result.append({"path": name, "reason": reason, "includable": reason == "safe_to_include"})
    return result


def _combined_inclusion(
    root: Path, journal: Path, env: dict[str, str], manifest: dict[str, Any], rows: list[dict[str, Any]],
    source_digest: str, selected: dict[str, bytes],
) -> StagedInclusion:
    """Verify the combined Git patch and bind the manifest to the staged checkout payloads."""
    base = manifest["base_ref"]
    env = {**env, "GIT_INDEX_FILE": str(journal / "combined.index")}
    _capture_git(root, ["read-tree", base], env=env)
    updates = []
    for row in rows:
        prefix = f'{row["mode"]} {row["canonical_oid"]}' if row["status"] != "D" else "0 " + "0" * len(base)
        updates.append(prefix.encode("ascii") + b"\t" + os.fsencode(row["path"]) + b"\0")
    _capture_git(root, ["update-index", "-z", "--index-info"], env=env, input_bytes=b"".join(updates))
    args = ["diff", "--cached", "--no-renames", "--no-ext-diff", "--no-textconv"]
    fields = _capture_git(root, [*args, "--name-status", "-z", base], env=env).split(b"\0")[:-1]
    actual = {("M" if status == b"T" else status.decode("ascii"), os.fsdecode(name))
              for status, name in zip(fields[::2], fields[1::2])}
    if len(fields) != 2 * len(rows) or actual != {(row["status"], row["path"]) for row in rows}:
        raise GitError("Combined patch and deliverable manifest disagree")
    patch = _capture_git(
        root, [*args, "--binary", "--full-index", "--src-prefix=a/", "--dst-prefix=b/", base], env=env,
    )
    combined_tree = _capture_git(root, ["write-tree"], env=env)
    _capture_git(root, ["read-tree", base], env=env)
    _capture_git(root, ["apply", "--cached", "--whitespace=nowarn", "-"], env=env, input_bytes=patch)
    if _capture_git(root, ["write-tree"], env=env) != combined_tree:
        raise GitError("Combined patch does not reproduce the verified Git tree")
    (journal / "combined.index").unlink()
    combined = {**manifest, "files": sorted(rows, key=lambda row: row["path"]),
                "ignored_files": sorted(set(manifest["ignored_files"]) - selected.keys()),
                "patch_sha256": hashlib.sha256(patch).hexdigest()}
    digest = hashlib.sha256(json.dumps(combined, sort_keys=True, ensure_ascii=True).encode("ascii")).hexdigest()
    return StagedInclusion(combined, digest, patch, _include_approval(source_digest, digest, selected))


def preview_excluded_inclusion(
    bundle: Path, root: Path, manifest: dict[str, Any], source_digest: str, include: ExcludedInclusion,
    sensitive_excludes: list[str],
) -> StagedInclusion:
    """Stage checkout bytes for approval without changing the destination."""
    with tempfile.TemporaryDirectory(prefix="oksoko-include-") as temp:
        plan = _stage_restore(bundle, root, Path(temp).resolve(), manifest,
                              [*DEFAULT_SENSITIVE_EXCLUDES, *sensitive_excludes],
                              include=include, source_digest=source_digest, preview=True)
        return plan["inclusion"]


def _stage_restore(
    bundle: Path, root: Path, journal: Path, manifest: dict[str, Any], excludes: list[str],
    *, include: ExcludedInclusion | None = None, source_digest: str = "", preview: bool = False,
    journal_identity: str | None = None,
) -> dict[str, Any]:
    bundle = get_platform().canonical_state_path(bundle)
    project = _project_scope(manifest.get("project_rel_path", "."))
    base_ref = manifest.get("base_ref")
    if not isinstance(base_ref, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base_ref):
        raise GitError("Invalid restore base object")
    base = _tree_entries(_capture_git(root, ["ls-tree", "-r", "-z", base_ref]))
    index = {name: (mode, oid) for name, mode, oid, stage in _index_entries(root) if stage == "0"}
    algorithm = "sha256" if len(base_ref) == 64 else "sha1"
    identity_algorithm = "sha256" if include is not None else algorithm
    base_dirs = {parent.as_posix() for name in base for parent in Path(name).parents}
    groups: dict[str, list[dict[str, Any]]] = {}
    rows = list(manifest["files"])
    included: dict[str, bytes] = {}
    protected: set[str] = set()
    if include is not None:
        selected = set(include.paths)
        existing = set(base) | {row["path"] for row in rows}
        if (manifest.get("format_version") != 3 or not selected or len(selected) != len(include.paths)
                or not selected.issubset(manifest.get("ignored_files", ()))
                or selected.intersection(set(manifest.get("skipped_sensitive_files", ())) | existing)):
            raise GitError("Only omitted Git-ignored additions can be included")
        protected = _include_protected_blobs(root, include.worktree, base_ref, excludes)
        total = 0
        for name in sorted(selected):
            mode, raw = _include_source(include.worktree, name, excludes, project, protected, algorithm)
            total += len(raw)
            if total > 2 * _MAX_DELIVERABLE_FILE_BYTES:
                raise GitError("Included files exceed the combined size limit")
            included[name] = raw
            rows.append({"path": name, "status": "A", "mode": mode,
                         "sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw)})
    changed = {entry["path"] for entry in rows}
    _check_windows_entries(set(base) | set(index) | changed)
    for entry in rows:
        name = entry["path"]
        _relative_entry(name)
        if _sensitive_entry(name, excludes):
            raise GitError(f"Deliverable uses a protected path: {name!r}")
        for parent in reversed(Path(name).parents):
            prefix = parent.as_posix()
            if (parent != project and parent.is_relative_to(project)
                    and (prefix not in base_dirs or prefix in changed)):
                name = prefix
                break
        groups.setdefault(name, []).append(entry)

    if _check_new_ignored_entries(root, changed - set(base), base) - included.keys():
        raise GitError("Deliverable would introduce ignored files")
    if journal_identity is not None:
        _require_directories({journal: journal_identity})
    plan = {"algorithm": identity_algorithm, "permissions": True, "entries": []}
    objects = journal / "objects"
    env = _private_git_objects(root, objects) if manifest.get("format_version") == 3 else None
    if env is not None:
        env = _restore_attribute_view(bundle, root, journal, rows, index, env, included)
    conversion_root = Path(env["GIT_WORK_TREE"]) if env is not None and "GIT_WORK_TREE" in env else root
    links: dict[str, str] = {}
    final_rows = []
    for number, (name, entries) in enumerate(sorted(groups.items())):
        target = _safe_entry(root, name)
        before = _base_subtree(base, name)
        raw_before = _restore_identity(target, identity_algorithm, permissions=True)
        before_info = target.lstat() if raw_before is not None else None
        canonical = _restore_identity(target, algorithm, git_root=root, git_entries=index if os.name == "nt" else None)
        if (canonical != before or _base_subtree(index, name) != before
                or _restore_identity(target, identity_algorithm, permissions=True) != raw_before):
            raise GitError(f"Restore conflict at {name!r}")
        if before is not None and before[""][0] == "dir":
            old_paths = {f"{name}/{path}" for path, identity in before.items() if identity[0] != "dir"}
            deleted = {entry["path"] for entry in entries if entry["status"] == "D"}
            if old_paths != deleted:
                raise GitError(f"Incomplete directory replacement at {name!r}")
        staged = journal / f"new-{number}"
        approved_stage = {}
        for entry in entries:
            path = entry["path"]
            if entry["status"] == "D":
                if include is not None and path in base and base[path][1] in protected:
                    raise GitError("Combined patch deletes protected content")
                final_rows.append(entry)
                continue
            rel = Path(path).relative_to(name)
            destination = staged / rel
            _prepare_storage(destination.parent)
            raw = included[path] if path in included else _read_delivery_entry(bundle / "files", path)[1]
            if len(raw) != entry["size_bytes"] or hashlib.sha256(raw).hexdigest() != entry["sha256"]:
                raise GitError("Restore payload changed during staging")
            mode = entry.get("mode", "100644")
            checkout = canonical = raw
            oid = entry.get("canonical_oid")
            if mode == "120000":
                if os.name == "nt":
                    raise GitError("Windows restore cannot safely publish a Git symlink")
                if env is not None and include is not None:
                    computed = _capture_git(conversion_root, ["hash-object", "-w", "--stdin"],
                                            env=env, input_bytes=raw).strip().decode("ascii")
                    if path not in included and computed != oid:
                        raise GitError(f"Restore canonical Git link differs at {path!r}")
                    oid = computed
                link = os.fsdecode(raw)
                links[path] = link
                destination.symlink_to(link)
            else:
                if contains_private_key_content(raw):
                    raise GitError(f"Restore payload violates sensitive-file policy: {path!r}")
                if env is not None:
                    computed = _canonical_blob(conversion_root, path, raw, env=env)
                    if path not in included and computed != oid:
                        raise GitError(f"Restore Git attributes or encoding differ at {path!r}")
                    oid = computed
                    canonical = _bounded_blob(conversion_root, oid, _MAX_DELIVERABLE_FILE_BYTES, env)
                    checkout = _capture_git(conversion_root, ["cat-file", "--filters", f"--path={path}", oid], env=env)
                    if (len(checkout) > _MAX_DELIVERABLE_FILE_BYTES or contains_private_key_content(canonical)
                            or contains_private_key_content(checkout)):
                        raise GitError(f"Restore checkout violates sensitive-file policy: {path!r}")
                    if include is not None and _canonical_blob(conversion_root, path, checkout, env=env) != oid:
                        raise GitError(f"Restore checkout conversion does not round trip at {path!r}")
                _write_durable(destination, checkout)
                old_path = "" if rel == Path(".") else rel.as_posix()
                previous = raw_before.get(old_path) if raw_before is not None else None
                # Preview uses temporary storage with its own inherited Windows DACL.
                # Publication still requires the original destination DACL to be preserved.
                _restore_file_mode(destination, None if preview and os.name == "nt" else previous, mode == "100755")
            if include is not None:
                if path in included:
                    for payload in (raw, canonical, checkout):
                        _check_include_content(payload, protected, algorithm)
                elif (oid in protected or _raw_blob_oid(raw, algorithm) in protected
                      or _raw_blob_oid(checkout, algorithm) in protected
                      or (path in base and base[path][1] in protected)):
                    raise GitError("Combined delivery aliases protected content")
                final_rows.append({**entry, "mode": mode, "canonical_oid": oid,
                                   "size_bytes": len(checkout), "sha256": hashlib.sha256(checkout).hexdigest()})
            disk_mode = "100644" if os.name == "nt" and mode == "100755" else mode
            key = "" if rel == Path(".") else rel.as_posix()
            approved_stage[key] = [disk_mode, _raw_blob_oid(checkout, identity_algorithm)]
        # Only the parents of the approved files may be directories, and a deletion stages nothing at all.
        directories = {parent.as_posix() for key in approved_stage if key for parent in Path(key).parents}
        approved_stage.update(dict.fromkeys(("" if key == "." else key for key in directories), ["dir", ""]))
        after = _restore_identity(staged, identity_algorithm, permissions=True)
        if {key: identity[:2] for key, identity in (after or {}).items()} != approved_stage:
            raise GitError("Staged checkout bytes or modes differ from the approval records")
        info = staged.lstat() if after is not None else None
        plan["entries"].append({"path": name, "before": raw_before, "after": after,
                                "new_inode": [info.st_dev, info.st_ino] if info else None,
                                "old_inode": [before_info.st_dev, before_info.st_ino] if before_info else None})

    def future_link(name: str) -> str | None:
        if name in links:
            return links[name]
        path = Path(name)
        if name in groups or any(parent.as_posix() in groups for parent in path.parents):
            return None
        return _read_link(root, name)

    for name, target in links.items():
        _verify_link_target(name, target, future_link, excludes, project)
    if include is not None:
        plan["inclusion"] = _combined_inclusion(conversion_root, journal, env, manifest, final_rows,
                                                source_digest, included)
    if env is not None:
        _rmtree_readonly(objects)
        if conversion_root != root:
            _rmtree_readonly(conversion_root)
            (journal / "attributes.index").unlink()
    return plan


def restore_checkout_changes(
    root: Path, delivery_paths: Iterable[str], *, reject_conflicts: bool = False,
) -> list[str]:
    """Report unrelated checkout changes and optionally reject overlapping paths."""
    status = _capture_git(root, [
        *_safe_status_options(root),
        "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all", "--ignore-submodules=dirty",
    ])
    if status and not status.endswith(b"\0"):
        raise GitError("Cannot read Git checkout status")
    affected = tuple(Path(name) for name in delivery_paths)
    unrelated = set()
    for entry in status.split(b"\0")[:-1]:
        if len(entry) < 4 or entry[2:3] != b" ":
            raise GitError("Cannot read Git checkout status")
        path = Path(os.fsdecode(entry[3:]))
        if any(path.is_relative_to(target) or target.is_relative_to(path) for target in affected):
            if reject_conflicts:
                raise GitError(f"Restore conflict at {path.as_posix()!r}")
        else:
            unrelated.add(path.as_posix())
    return sorted(unrelated)


def _safe_status_options(root: Path, *, isolated_config: bool = False) -> list[str]:
    """Refuse filters selected by tracked files, and disable unused drivers for status."""
    def read(args: list[str], *, paths: bytes | None = None) -> subprocess.CompletedProcess:
        return _run_git(args, cwd=root, text=False, isolated_config=isolated_config, input_bytes=paths)

    # Status only uses clean/process filters. _run_git disables fsmonitor.
    config = read(["config", "--null", "--get-regexp", r"^filter\..*\.(clean|process)$"])
    if config.returncode == 1:
        return []
    if config.returncode != 0:
        raise GitError("Cannot verify Git filter configuration")
    drivers = set()
    for entry in config.stdout.split(b"\0")[:-1]:
        key, _, command = entry.partition(b"\n")
        driver = key.split(b".", 1)[1].rsplit(b".", 1)[0]
        if command:
            drivers.add(driver)
    if not drivers:
        return []
    index = read(["ls-files", "--stage", "-z"])
    if index.returncode != 0:
        raise GitError("Cannot check tracked paths for external Git filters")
    paths = [entry.partition(b"\t")[2] for entry in index.stdout.split(b"\0") if entry.startswith(b"100")]
    if paths:
        attrs = read(["check-attr", "--stdin", "-z", "filter"], paths=b"\0".join(paths) + b"\0")
        fields = attrs.stdout.split(b"\0")
        if (attrs.returncode != 0 or fields[-1] != b"" or len(fields) != 3 * len(paths) + 1
                or fields[0:-1:3] != paths or any(attr != b"filter" for attr in fields[1::3])):
            raise GitError("Cannot verify Git filter attributes")
        if drivers.intersection(fields[2::3]):
            raise GitError("Git status was skipped because tracked paths use external Git filters")
    if any(b"=" in driver for driver in drivers):
        raise GitError("Cannot safely disable external Git filters")
    return [
        argument for driver in sorted(drivers)
        for key, value in (("clean", ""), ("process", ""), ("required", "false"))
        for argument in ("-c", f"filter.{os.fsdecode(driver)}.{key}={value}")
    ]


def _restore_state_path(root: Path) -> Path:
    def git_directory(option: str) -> Path:
        raw = _capture_git(root, ["rev-parse", "--path-format=absolute", option])
        path = Path(os.fsdecode(raw.removesuffix(b"\n")))
        if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_dir():
            raise GitError("Cannot verify the Git administrative directory")
        return path

    root = root.resolve(strict=True)
    git_dir = git_directory("--absolute-git-dir")
    common_dir = git_directory("--git-common-dir")
    if git_dir != common_dir:
        backlink = git_dir / "gitdir"
        marker = root / ".git"
        if (git_dir.parent != common_dir / "worktrees" or not stat.S_ISREG(backlink.lstat().st_mode)
                or not stat.S_ISREG(marker.lstat().st_mode)):
            raise GitError("Cannot verify the linked worktree administrative directory")
        recorded = Path(os.fsdecode(_bounded_file(backlink, 8192).rstrip(b"\r\n")))
        if (git_dir / recorded).resolve(strict=True) != marker:
            raise GitError("Cannot verify the linked worktree administrative directory")
    return git_dir / _RESTORE_STATE


@contextmanager
def _restore_state_lock(state: Path, *, create: bool = True) -> Iterator[None]:
    platform = get_platform()
    if os.name == "nt":
        platform.verified_acl(state.parent, private=False)
        if create:
            _mkdir_private(state, exist_ok=True)
        platform.verified_acl(state)
        if not state.is_dir():
            raise GitError("Unsafe restore state directory")
        lock = platform.open_nofollow(state / "lock", os.O_RDWR | os.O_CREAT)
    else:
        if create:
            state.mkdir(mode=0o700, exist_ok=True)
        state_info = state.lstat()
        if (not stat.S_ISDIR(state_info.st_mode) or state_info.st_uid != os.getuid()
                or stat.S_IMODE(state_info.st_mode) not in (0o700, 0o2700)):
            raise GitError("Unsafe restore state directory")
        lock = os.open(state / "lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    _sync_dir(state.parent)
    with os.fdopen(lock, "rb+") as lock_file:
        platform.lock_file(lock_file)
        yield


def restore_backups(
    target_root: Path, *, remove: Iterable[str] = (),
    pending_ids: Callable[[], set[str] | None] | None = None,
) -> dict[str, int | None]:
    """List backup and set-aside journal sizes and remove only explicitly selected archives."""
    root = target_root.resolve(strict=True)
    if git_checkout_root(root) != root:
        raise GitError("Restore backup target must be the Git checkout root")
    state = _restore_state_path(root)
    legacy = root / _RESTORE_STATE
    selected = set(remove)

    def size(path: Path) -> int:
        info = path.lstat()
        if is_real_directory(info):
            return sum(size(child) for child in path.iterdir())
        return info.st_size

    with ExitStack() as locks:
        archives: dict[str, list[Path]] = {}
        directories = []
        if os.path.lexists(state):
            locks.enter_context(_restore_state_lock(state, create=False))
            directories.append(state)
        if os.path.lexists(legacy) and not _is_restore_downgrade_marker(legacy):
            locks.enter_context(_restore_state_lock(legacy, create=False))
            directories.append(legacy)
        for directory in directories:
            for path in directory.iterdir():
                if not re.fullmatch(r"cleanup|(?:committed|cleanup|retired)-[0-9a-f]{32}", path.name):
                    continue
                if not is_real_directory(path.lstat()):
                    continue
                if path.name.startswith("committed-"):
                    try:
                        if not stat.S_ISREG((path / "committed").lstat().st_mode):
                            continue
                    except FileNotFoundError:
                        continue
                archives.setdefault(path.name, []).append(path)
        if selected - archives.keys():
            raise GitError("Selected restore backup is unavailable")
        tracked = {name: name.split("-", 1)[1] for name in selected if not name.startswith("cleanup")}
        pending = pending_ids() if tracked and pending_ids is not None else None
        if any((name.startswith("retired-") if pending is None else key in pending)
               for name, key in tracked.items()):
            raise GitError("Selected backup has a pending restore. Complete it with deliverables apply first.")
        if any(len(archives[name]) > 1 for name in selected):
            raise GitError("Multiple restore backups have the same identifier")
        for name in sorted(selected):
            path, = archives.pop(name)
            _rmtree_readonly(path)
            _sync_dir(path.parent)
        sizes: dict[str, int | None] = {}
        for name, paths in sorted(archives.items()):
            try:
                sizes[name] = sum(size(path) for path in paths)
            except OSError:
                sizes[name] = None
        return sizes


def _is_restore_downgrade_marker(path: Path) -> bool:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size != len(_RESTORE_DOWNGRADE_MARKER):
        return False
    descriptor = get_platform().open_nofollow(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(descriptor, "rb") as marker:
        return stat.S_ISREG(os.fstat(marker.fileno()).st_mode) and marker.read(info.st_size + 1) == _RESTORE_DOWNGRADE_MARKER


def inspect_restore_journals(
    project_path: Path, pending_id: str | None = None, *, project_id: str | None = None,
) -> tuple[bool, list[Path]]:
    """Return whether the checkout is verifiable and list its active journal paths.

    A journal with ``pending_id`` also counts under the names it gets before the database records its end, and
    in every repository around this checkout, because a later ``git init`` can hide the one that holds it.
    With ``project_id``, so does an active journal that names this project, which can be older than the record of
    pending IDs, and one that names another project does not count in any repository.
    Other journals there, and repositories that this account cannot read, belong to other projects.
    A directory without ``.git`` is searched at the older place, where a linked checkout that lost its ``.git`` file
    during a restore can still hold a journal. Above the project, only one that belongs to it counts there.
    """
    verified, journals = None, []
    for directory in (project_path, *project_path.parents):
        try:
            git_entry = get_platform().lstat(directory / ".git")
        except (FileNotFoundError, NotADirectoryError):
            git_entry = None
        except UnsafePathError:
            # On Windows the adapter can refuse the link before the OS reports the loop.
            try:
                os.stat(directory)
            except OSError as exc:
                if is_symlink_loop(exc):
                    continue
            raise
        except OSError as exc:
            if not is_symlink_loop(exc):
                raise
            continue  # It leads to no directory, so no journal can be there.
        if git_entry is None:
            around, root, state = directory != project_path, directory, directory / ".git" / _RESTORE_STATE
        else:
            around = verified is not None
            try:
                top = _run_git(["rev-parse", "--show-toplevel"], directory, text=False)
                if top.returncode == 0:
                    root = Path(os.fsdecode(top.stdout.removesuffix(b"\n"))).resolve()
                    state = _restore_state_path(root)
                elif around or (stat.S_ISDIR(git_entry.st_mode) and top.stderr.strip()
                                == b"fatal: not a git repository (or any of the parent directories): .git"):
                    # An empty .git directory can be a sandbox placeholder. Check for a journal
                    # at the standard paths even if Git cannot recognize the administrative directory.
                    root = directory
                    state = root / ".git" / _RESTORE_STATE
                else:
                    raise GitError("Cannot verify the Git checkout")
            except GitError:
                if not around:
                    raise
                root, state = directory, directory / ".git" / _RESTORE_STATE
            if not around:
                verified = top.returncode == 0 and project_path.is_dir()
        try:
            found = _restore_journals(root, state, pending_id)
        except (OSError, UnsafePathError):
            if not around:
                raise
            continue
        journals += [path for path in found if (
            _belongs_to(path, pending_id, project_id) if around else not _names_another(path, pending_id, project_id))]
        if journals or git_entry is not None and pending_id is None and project_id is None:
            break
    return bool(verified), journals


def _restore_owner(journal: Path) -> tuple[str, object]:
    """Return the ID of an active journal and the project that its receipt names, if there is one."""
    plan, restore_id = _read_restore_plan(journal)
    receipt = plan.get("application")
    return restore_id, receipt.get("project_id") if isinstance(receipt, dict) else None


def _belongs_to(journal: Path, restore_id: str | None, project_id: str | None) -> bool:
    if journal.name != "active":
        return journal.name.endswith(f"-{restore_id}")
    try:
        found, owner = _restore_owner(journal)
    except (GitError, OSError, ValueError):
        return False  # The plan of a pending restore was complete before the database learned its ID.
    return found == restore_id or owner is not None and owner == project_id


def _names_another(journal: Path, restore_id: str | None, project_id: str | None) -> bool:
    if project_id is None or journal.name != "active":
        return False
    try:
        found, owner = _restore_owner(journal)
    except (GitError, OSError, ValueError):
        return False  # It can be the one of this project.
    return found != restore_id and owner not in (None, project_id)


def _restore_journals(root: Path, state: Path, pending_id: str | None) -> list[Path]:
    lstat, journals, legacy = get_platform().lstat, [], root / _RESTORE_STATE
    for location in (state, legacy):
        try:
            info = lstat(location)
        except (FileNotFoundError, NotADirectoryError):
            continue
        if not stat.S_ISDIR(info.st_mode):
            if location == legacy and _is_restore_downgrade_marker(legacy):
                continue
            raise GitError("Unsafe restore state directory")
        for name in ("active", *((f"committed-{pending_id}", f"retired-{pending_id}") if pending_id else ())):
            try:
                found = lstat(location / name)
            except FileNotFoundError:
                continue
            if name == "active" and pending_id is None and stat.S_ISDIR(found.st_mode) and not _journal_changed(
                    location / name):
                continue
            journals.append(location / name)
    return journals


def has_pending_restore(project_path: Path) -> bool:
    """Check for an active journal without taking the restore lock or changing files."""
    return bool(inspect_restore_journals(project_path)[1])


def active_restore_id(project_path: Path, project_id: str) -> str | None:
    _, journals = inspect_restore_journals(project_path)
    if len(journals) != 1:
        return None
    journal = journals[0]
    if not stat.S_ISDIR(get_platform().lstat(journal).st_mode):
        raise GitError("Unsafe restore journal directory")
    plan, restore_id = _read_restore_plan(journal)
    receipt = plan.get("application")
    if isinstance(receipt, dict) and receipt.get("project_id") == project_id:
        return restore_id
    return None


@contextmanager
def _linked_restore_guard(marker: Path, state: Path) -> Iterator[None]:
    """Keep legacy restore code out while an administrative journal may need recovery."""
    if not os.path.lexists(marker):
        fd, name = tempfile.mkstemp(prefix=f"{marker.name}-", dir=marker.parent)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(_RESTORE_DOWNGRADE_MARKER)
                output.flush()
                os.fsync(output.fileno())
            try:
                if os.name == "nt":
                    _publish_move(temporary, marker)
                else:
                    try:
                        os.link(temporary, marker, follow_symlinks=False)
                    except FileExistsError:
                        raise
                    except OSError:  # A file system without hard links
                        with marker.open("xb") as output:
                            output.write(_RESTORE_DOWNGRADE_MARKER)
                            output.flush()
                            os.fsync(output.fileno())
            except FileExistsError:
                if not _is_restore_downgrade_marker(marker):
                    raise GitError("Cannot verify the linked-worktree recovery marker") from None
        finally:
            with suppress(FileNotFoundError):
                temporary.unlink()
        _sync_dir(marker.parent)
    elif not _is_restore_downgrade_marker(marker):
        raise GitError("Cannot verify the linked-worktree recovery marker")
    try:
        yield
    finally:
        # The marker is gone with its directory if that was replaced meanwhile.
        if (not os.path.lexists(state / "active") and os.path.lexists(marker)
                and _is_restore_downgrade_marker(marker)):
            marker.unlink()
            _sync_dir(marker.parent)


def restore_deliverable(
    deliverable_dir: Path, target_root: Path, *, project_rel_path: Path | None = None,
    sensitive_excludes: list[str] | None = None, expected_manifest_sha256: str | None = None,
    application: RestoreApplication | None = None, include: ExcludedInclusion | None = None,
    expected_include_sha256: str | None = None,
    accept_inclusion: Callable[[StagedInclusion], None] | None = None,
    directories: Mapping[Path, str] | None = None,
) -> list[str]:
    """Restore against Git base identities with durable, restartable rollback."""
    root = target_root.resolve(strict=True)
    if git_checkout_root(root) != root:
        raise GitError("Deliverable restore target must be the Git checkout root")
    if include is not None and (application is None or application.write_receipt is None
                                or not isinstance(expected_include_sha256, str)
                                or re.fullmatch(r"[0-9a-f]{64}", expected_include_sha256) is None
                                or accept_inclusion is None):
        raise GitError("Included restore requires a confirmed approval and acceptance check")
    if application is not None and bool(application.pending_id) != bool(application.set_pending_id):
        raise GitError("Restore tracking requires both read and update access")
    directories = directories or (application.directories if application is not None else {})
    state = _restore_state_path(root)
    scope = _project_scope(project_rel_path.as_posix()) if project_rel_path is not None else Path(".")
    with ExitStack() as locks:
        _require_directories(directories)  # Before the first write
        locks.enter_context(_restore_state_lock(state))
        _require_directories(directories)
        legacy = root / _RESTORE_STATE
        linked = state.parent != root / ".git"
        legacy_journal = os.path.lexists(legacy) and not _is_restore_downgrade_marker(legacy)
        if legacy_journal:
            locks.enter_context(_restore_state_lock(legacy, create=False))
            if os.path.lexists(legacy / "active") and os.path.lexists(state / "active"):
                raise GitError("Multiple active restore journals require manual review")
        elif linked:
            # The regular-file marker prevents legacy restore from proceeding.
            locks.enter_context(_linked_restore_guard(legacy, state))
        if expected_manifest_sha256 is None:
            if application is not None:
                raise GitError("Managed restore requires an approved manifest digest")
            if legacy_journal:
                _recover_restore(root, legacy, application, directories, project_rel_path=scope)
            _recover_restore(root, state, application, directories, project_rel_path=scope)
        try:
            manifest, digest = verify_deliverable_with_digest(deliverable_dir, sensitive_excludes=sensitive_excludes)
        except (GitError, OSError) as exc:
            if expected_manifest_sha256 is not None:
                raise DeliverableManifestChanged() from exc
            raise
        if expected_manifest_sha256 is not None:
            if digest != expected_manifest_sha256:
                raise DeliverableManifestChanged()
        if project_rel_path is not None and manifest.get("project_rel_path") != project_rel_path.as_posix():
            raise GitError("Deliverable was captured for a different project path within the checkout")
        applied_files = [entry["path"] for entry in manifest["files"]]
        receipt = None
        already_applied = False
        if application is not None:
            task_id = manifest["task_id"]
            receipt = {"project_id": application.project_id, "task_id": task_id,
                       "manifest_sha256": digest, "applied_files": applied_files}
            if include is None:
                *_, already_applied = _restore_receipt(application, receipt, committed=False)
        if expected_manifest_sha256 is not None:
            if legacy_journal and os.path.lexists(legacy / "active"):
                recovered = _recover_restore(root, legacy, application, directories, project_rel_path=scope)
            else:
                recovered = _recover_restore(root, state, application, directories, project_rel_path=scope)
                if recovered is None and legacy_journal:
                    recovered = _recover_restore(root, legacy, application, directories, project_rel_path=scope)
            if (application is not None and application.pending_id is not None
                    and application.verified_receipt is not None
                    and recovered is None
                    and not os.path.lexists(state / "active")
                    and not os.path.lexists(legacy / "active")
                    and (pending_id := application.pending_id()) is not None):
                expected_delivery = (task_id, expected_include_sha256 or digest)
                recovered = application.verified_receipt(pending_id, expected_delivery)
                if recovered is not None:
                    application.set_pending_id(
                        pending_id, None, committed=True, allow_legacy_receipt=True,
                        expected_delivery=expected_delivery,
                    )
            if application is not None:
                if application.pending_id is not None and application.pending_id() is not None:
                    raise GitError("Pending restore journal is unavailable. Recover it from the original checkout.")
                if recovered is not None and recovered[:2] == (task_id, expected_include_sha256 or digest):
                    return recovered[2]
                if already_applied:
                    raise DeliverableAlreadyApplied()
        restore_checkout_changes(root, [*applied_files, *(include.paths if include else ())], reject_conflicts=True)
        if linked and legacy_journal:
            # Keep using the compatible location when a legacy directory already exists.
            state = legacy
        move_root = Path(os.path.commonpath((root, state)))
        journal = state / "active"
        restore_id = uuid.uuid4().hex if application is not None and application.set_pending_id else None
        _require_directories(directories)
        unmoved = True
        published = -1
        _mkdir_private(journal)
        own = _directory_identity(journal.lstat())
        _sync_dir(state)
        try:
            plan = _stage_restore(
                deliverable_dir, root, journal, manifest, [*DEFAULT_SENSITIVE_EXCLUDES, *(sensitive_excludes or [])],
                include=include, source_digest=digest, journal_identity=own,
            )
            if include is not None:
                staged = plan.pop("inclusion")
                if staged.approval_sha256 != expected_include_sha256:
                    raise DeliverableManifestChanged()
                accept_inclusion(staged)
                applied_files = [entry["path"] for entry in staged.manifest["files"]]
                receipt.update(manifest_sha256=staged.manifest_sha256, applied_files=applied_files, metadata={
                    "source_manifest_sha256": digest, "staged_manifest_sha256": staged.manifest_sha256,
                    "approval_sha256": staged.approval_sha256, "include_paths": sorted(include.paths),
                })
                *_, already_applied = _restore_receipt(application, receipt, committed=False)
                if already_applied:
                    raise DeliverableAlreadyApplied()
            if receipt is not None:
                plan["application"] = receipt
            if restore_id is not None:
                plan["restore_id"] = restore_id
            _write_durable(journal / "plan.tmp", json.dumps(plan).encode())
            _publish_move(journal / "plan.tmp", journal / "plan.json")
            for directory, _, _ in os.walk(journal, topdown=False):
                _sync_dir(Path(directory))
            restore_checkout_changes(root, (entry["path"] for entry in plan["entries"]), reject_conflicts=True)
            _require_directories(directories)
            unmoved = False
            if restore_id is not None:
                application.set_pending_id(None, restore_id, receipt=receipt)
            for number, entry in enumerate(plan["entries"]):
                target = _safe_entry(root, entry["path"])
                backup = journal / f"old-{number}"
                if entry["before"] is not None:
                    _restore_move(move_root, target, backup, directories)
                    info = backup.lstat()
                    if ([info.st_dev, info.st_ino] != entry["old_inode"]
                            or _restore_identity(backup, plan["algorithm"], permissions=True) != entry["before"]):
                        raise GitError(f"Restore conflict at {entry['path']!r}")
                if entry["after"] is not None:
                    staged_path = journal / f"new-{number}"
                    info = staged_path.lstat()
                    if ([info.st_dev, info.st_ino] != entry["new_inode"]
                            or _restore_identity(staged_path, plan["algorithm"], permissions=True) != entry["after"]):
                        raise GitError("Approved staging changed before publication")
                    published = number
                    _restore_move(move_root, staged_path, target, directories)
                    info = target.lstat()
                    if ([info.st_dev, info.st_ino] != entry["new_inode"]
                            or _restore_identity(target, plan["algorithm"], permissions=True) != entry["after"]):
                        raise GitError("Approved staging changed during publication")
                elif os.path.lexists(target):
                    raise GitError(f"Restore conflict at {entry['path']!r}")
            _write_durable(journal / "commit.tmp", b"")
            # The marker, like the files, must not reach a directory that took the place of the approved one.
            _restore_move(move_root, journal / "commit.tmp", journal / "committed", directories)
            _sync_dir(journal)
        except BaseException as exc:
            if (journal / "committed").exists():
                _require_directories({journal: own})
                # A failed sync leaves the outcome uncertain. Keep the journal.
                raise
            try:
                _recover_restore(root, state, application, directories, own=own, unmoved=unmoved,
                                 published=published, project_rel_path=scope)
            except (GitError, OSError):
                _require_directories(directories)  # This reason says more than a missing file or a conflict with it.
                raise
            if isinstance(exc, (GitError, OSError)):
                _require_directories(directories)
            raise
        _require_directories(directories)  # Otherwise the next apply in the original directory records the result.
        if receipt is not None:
            # Keep the committed journal until the fenced receipt is durable.
            _restore_receipt(application, receipt, committed=True, restore_id=restore_id)
        _finish_restore(journal, application, restore_id, restore_id=restore_id, committed=True)
    return applied_files


def capture_worktree_diff(handle: WorktreeHandle, max_bytes: int = 65_536) -> str:
    """Use the same exclusion and verification policy as durable capture."""
    with tempfile.TemporaryDirectory(prefix="oksoko-diff-") as directory:
        return capture_worktree_deliverable(
            handle, Path(directory), "diff", max_diff_summary_bytes=max_bytes,
        ).diff_summary


def _raise_walk_error(exc: OSError) -> None:
    raise exc


def _entry_identity(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def project_file_snapshot(
    root: Path, *, state_roots: Iterable[Path], sensitive_excludes: Iterable[str],
) -> dict[Path, tuple[int, ...]]:
    """Fingerprint project files without opening them or running Git filters."""
    excludes = [*DEFAULT_SENSITIVE_EXCLUDES, *sensitive_excludes]
    private_roots = {path for path in state_roots if path.is_relative_to(root)}

    def excluded(path: Path) -> bool:
        relative = path.relative_to(root)
        return bool(
            _OKSOKO_PATHS.intersection(relative.parts) or relative.name == ".git"
            or _TOOL_CACHE_DIRS.intersection(relative.parts)
            or _sensitive_entry(relative.as_posix(), excludes)
            or any(path.is_relative_to(private) for private in private_roots)
        )

    try:
        checkout = _run_git(["rev-parse", "--is-inside-work-tree"], cwd=root)
    except GitExecutableMissing:
        checkout = None
    if checkout is not None and checkout.returncode == 0 and checkout.stdout.strip() == "true":
        # Use the same tracked and non-ignored untracked paths as deliverable capture.
        names = _git_paths(_capture_git(root, ["ls-files", "--cached", "--others", "--exclude-standard", "-z"]))
        paths = (_safe_entry(root, name) for name in names if not excluded(root / _relative_entry(name)))
    else:
        if checkout is not None and "not a git repository" not in checkout.stderr:
            raise GitError("Cannot verify the project checkout")

        def walk_files() -> Iterator[Path]:
            for directory, dirs, files in os.walk(root, onerror=_raise_walk_error):
                parent = Path(directory)
                dirs[:] = [name for name in dirs if not excluded(parent / name)]
                yield from (parent / name for name in dirs)
                yield from (parent / name for name in files if not excluded(parent / name))

        paths = walk_files()

    snapshot = {}
    for path in paths:
        try:
            info = get_platform().lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except UnsafePathError as exc:
            raise GitError("Cannot verify an unsafe project path") from exc
        if not stat.S_ISDIR(info.st_mode):
            snapshot[path.relative_to(root)] = _entry_identity(info)
    return snapshot


def is_real_directory(info: os.stat_result) -> bool:
    return stat.S_ISDIR(info.st_mode) and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT


def existing_checkout(path: str | Path | None) -> str | None:
    if path:
        try:
            if is_real_directory(Path(path).lstat()):
                return str(path)
        except (OSError, ValueError):
            pass
    return None


def worktree_contents(handle: WorktreeHandle) -> WorktreeContents:
    """Fingerprint checkout entries, including ignored files and empty directories."""
    path = handle.worktree_path
    contents: WorktreeContents = {}
    pending = [path]
    while pending:
        entry = pending.pop()
        info = entry.lstat()
        if is_real_directory(info):
            pending.extend(entry.iterdir())
        elif entry == path:
            raise GitError("Unexpected entry in the isolated checkout")
        if entry in contents:
            raise GitError("Ambiguous path in the isolated checkout")
        identity = _entry_identity(info)
        contents[entry] = (
            (identity, _sha256_file(entry)) if os.name == "nt" and stat.S_ISREG(info.st_mode) else identity
        )
    for field, args in (
        ("HEAD", ["rev-parse", "HEAD"]),
        ("branch", ["rev-parse", "--symbolic-full-name", "HEAD"]),
        ("index", ["ls-files", "--stage", "-v", "-z"]),
    ):
        result = _run_git(args, cwd=path, text=False)
        if result.returncode:
            raise GitError("Cannot verify the isolated worktree's Git state")
        contents[Path(field)] = result.stdout.strip()
    for name in ("config.worktree", "info/sparse-checkout", "logs/HEAD", f"logs/refs/heads/{handle.branch_name}"):
        location = _capture_git(path, ["rev-parse", "--git-path", name]).removesuffix(b"\n")
        try:
            contents[Path(name)] = (path / os.fsdecode(location)).read_bytes()
        except FileNotFoundError:
            contents[Path(name)] = None
    return contents


def worktree_unchanged(handle: WorktreeHandle) -> bool:
    """Check whether execution can continue without this checkout."""
    try:
        return handle.initial_contents is not None and worktree_contents(handle) == handle.initial_contents
    except (GitError, OSError, ValueError, RecursionError):
        return False
