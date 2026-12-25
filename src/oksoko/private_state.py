"""Small private JSON files in the state directory, with owner checks and atomic replacement."""

from __future__ import annotations

import json
import os
import secrets
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from oksoko.platform import get_platform


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate key")
    return value


class PrivateJsonState:
    """One bounded advisory file. Reading never creates it and treats bad content as absent.

    Content above ``max_bytes`` counts as damage, and the next write replaces it. So a later format that needs more
    room must use another file name. The formats of this version never write more.

    An unsafe file, such as a link or one that others can read, raises OSError and is never replaced.
    """

    max_bytes = 192 * 1024
    # A record is written after a run has ended. Losing it is better than holding up the result.
    lock_seconds = 0.5
    # Whether a record must survive a power failure right after it was written.
    durable = True

    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def _directory(self) -> Iterator[int | None]:
        """Verify and hold the directory, so that an exchange of it or of one above it cannot redirect a later step.

        On POSIX every file is reached through the yielded descriptor. On Windows a directory handle
        prevents renames while separate handles verify the path and its ACLs.
        """
        platform = get_platform()
        directory = self.path.parent
        if platform.os_family == "windows":
            with platform.hold_directory(directory), platform.pin_directory(directory):
                yield None
            return
        fd = platform.open_directory(directory)
        try:
            info = os.fstat(fd)
            if not platform.verify_owned_path(directory, info) or info.st_mode & 0o022:
                raise OSError("Unsafe private state directory")
            yield fd
        finally:
            os.close(fd)

    def _open(self, name: str, flags: int, directory: int | None) -> int:
        path = self.path.with_name(name) if directory is None else name
        return get_platform().open_nofollow(path, flags, dir_fd=directory, nonblocking=True)

    def _check_file(self, name: str, info: os.stat_result) -> None:
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not get_platform().verify_private_path(self.path.with_name(name), info, 0o600)):
            raise OSError("Unsafe private state file")

    def _load(self, directory: int | None) -> Any:
        """Return the decoded content, or None when it is missing, too large or not unambiguous JSON."""
        name = self.path.name
        try:
            if directory is None:
                self._check_file(name, get_platform().lstat(self.path))
            fd = self._open(name, os.O_RDONLY, directory)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as source:
            self._check_file(name, os.fstat(source.fileno()))
            content = source.read(self.max_bytes + 1)
        if len(content) > self.max_bytes:
            return None
        try:
            return json.loads(content, object_pairs_hook=_unique)
        except (ValueError, RecursionError):
            return None

    @contextmanager
    def _locked(self) -> Iterator[int | None]:
        platform = get_platform()
        name = self.path.with_suffix(".lock").name
        with self._directory() as directory:
            with os.fdopen(self._open(name, os.O_RDWR | os.O_CREAT, directory), "r+b") as lock:
                self._check_file(name, os.fstat(lock.fileno()))
                deadline = time.monotonic() + self.lock_seconds
                while True:
                    try:
                        platform.lock_file(lock, blocking=False)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.02)
                try:
                    yield directory
                finally:
                    platform.unlock_file(lock)

    @staticmethod
    def _encoded(value: Any) -> bytes:
        return json.dumps(value, separators=(",", ":")).encode("ascii")

    def _replace(self, value: Any, directory: int | None) -> None:
        content = self._encoded(value)
        if len(content) > self.max_bytes:  # The next read would refuse it, so the present content stays.
            raise ValueError("Private state exceeds its size limit")
        name = f".{self.path.stem}-{secrets.token_hex(8)}"
        fd = self._open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, directory)
        temp = self.path.with_name(name) if directory is None else name
        target = self.path if directory is None else self.path.name
        try:
            with os.fdopen(fd, "wb") as stream:
                self._check_file(name, os.fstat(stream.fileno()))
                stream.write(content)
                stream.flush()
                if self.durable:
                    os.fsync(stream.fileno())
            os.replace(temp, target, src_dir_fd=directory, dst_dir_fd=directory)
            if self.durable and directory is not None:
                # The new content is in place. A caller that saw an error would report a record as lost.
                with suppress(OSError):
                    os.fsync(directory)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=directory)
