"""Conservative checkout evidence for replay after an interrupted heartbeat."""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from oksoko.git_utils import GitError, _entry_identity, _run_git, _safe_status_options


class HeartbeatLoss(StrEnum):
    CONTENTION_EXHAUSTED = "contention_exhausted"
    FENCE_LOST = "fence_lost"
    RENEWAL_FAILED = "renewal_failed"


@dataclass(frozen=True)
class HeartbeatInterruption:
    attempt_id: str
    reason: HeartbeatLoss
    checkout_signature: str | None
    adapter_interrupted: bool
    # An empty string represents a terminal result with no displayable answer.
    result_output: str | None = None


def clean_checkout_signature(root: Path) -> str | None:
    """Fingerprint a clean Git root, including ignored files and empty directories."""
    try:
        def git(*args: str) -> bytes:
            result = _run_git(list(args), cwd=root, timeout=5, text=False, isolated_config=True)
            if result.returncode:
                raise GitError("Cannot verify the recovery checkout")
            return result.stdout

        if Path(os.fsdecode(git("rev-parse", "--show-toplevel").rstrip(b"\r\n"))).resolve() != root:
            return None
        index = git("ls-files", "--stage", "-v", "-z")
        # Skip-worktree, assume-unchanged and nested repositories hide dirty state.
        if any(not entry.startswith((b"H 100", b"H 120")) for entry in index.split(b"\0") if entry):
            return None
        options = _safe_status_options(root, isolated_config=True)
        if git(*options, "-c", "core.trustctime=true", "-c", "core.untrackedCache=false",
               "status", "--porcelain", "-z", "--untracked-files=all", "--ignore-submodules=none"):
            return None

        digest = hashlib.sha256(git("rev-parse", "HEAD", "--symbolic-full-name", "HEAD") + index)
        paths = [(root, root.lstat())]
        visited = 1
        while paths:
            path, info = paths.pop()
            digest.update(repr((path.relative_to(root).parts, _entry_identity(info))).encode("utf-8"))
            if stat.S_ISDIR(info.st_mode):
                with os.scandir(path) as entries:
                    children = []
                    for entry in entries:
                        if path == root and entry.name == ".git":
                            continue
                        visited += 1
                        if visited > 10_000 or entry.name == ".git":
                            return None
                        children.append((Path(entry.path), entry.stat(follow_symlinks=False)))
                paths.extend(sorted(children, reverse=True))
            elif not stat.S_ISREG(info.st_mode):
                return None
        return digest.hexdigest()
    except (GitError, OSError, ValueError):
        return None
