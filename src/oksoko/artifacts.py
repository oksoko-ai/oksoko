"""Project-scoped metadata for validated local artifacts."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from oksoko.models import utc_now_iso
from oksoko.platform import WindowsPlatform, get_platform
from oksoko.security import SecurityError
from oksoko.store import StateStore

MAX_ARTIFACT_BYTES = 10 * 1024 * 1024

_SCHEMA = """
CREATE TABLE IF NOT EXISTS artifacts (
    project_id TEXT NOT NULL,
    artifact_id TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    mime_type TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, artifact_id)
)
"""
_SUFFIX_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".pdf": "application/pdf", ".txt": "text/plain",
}
_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"%PDF-", "application/pdf"),
)


class ArtifactError(SecurityError):
    """An artifact or its metadata could not be accepted safely."""


def _mime_type(path: Path, content: bytes) -> str:
    mime = next((kind for signature, kind in _SIGNATURES if content.startswith(signature)), None)
    if mime is None:
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise ArtifactError("Unsupported artifact signature or text encoding") from None
        if any((ord(char) < 32 and char not in "\t\n\r\f") or 127 <= ord(char) <= 159 for char in text):
            raise ArtifactError("Unsupported artifact signature or text encoding")
        mime = "text/plain"
    if _SUFFIX_TYPES.get(path.suffix.lower(), mime) != mime:
        raise ArtifactError("Artifact signature does not match its file extension")
    return mime


def _read_artifact(root: Path, relative: Path, identity: str, limit: int) -> bytes:
    """Read from a pinned project directory without following filesystem links."""
    platform = get_platform()
    try:
        with ExitStack() as stack:
            if isinstance(platform, WindowsPlatform):
                root_info = stack.enter_context(platform.pin_directory(root, private=False))
                path, directory = root / relative, None
            else:
                directory = platform.open_directory(root.anchor)
                stack.callback(os.close, directory)
                for part in root.parts[1:]:
                    directory = platform.open_directory(part, dir_fd=directory)
                    stack.callback(os.close, directory)
                root_info = os.fstat(directory)
                path = relative.name
            if identity != f"{root_info.st_dev}:{root_info.st_ino}":
                raise ArtifactError("Registered project directory changed during intake")
            if directory is not None:
                for part in relative.parts[:-1]:
                    directory = platform.open_directory(part, dir_fd=directory)
                    stack.callback(os.close, directory)
            fd = platform.open_nofollow(path, os.O_RDONLY, dir_fd=directory, nonblocking=True)
            with os.fdopen(fd, "rb") as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                    raise ArtifactError("Artifact must be a regular file with a single link")
                if before.st_size > limit:
                    raise ArtifactError(f"Artifact exceeds the {limit}-byte size limit")
                content = stream.read(limit + 1)
                after = os.fstat(stream.fileno())
            if len(content) > limit:
                raise ArtifactError(f"Artifact exceeds the {limit}-byte size limit")
            if (len(content) != before.st_size or after.st_nlink != 1
                    or after.st_mtime_ns != before.st_mtime_ns or after.st_ctime_ns != before.st_ctime_ns):
                raise ArtifactError("Artifact changed during intake")
            return content
    except (OSError, ValueError):
        raise ArtifactError("Cannot safely open artifact inside the registered project") from None


class ArtifactRegistry:
    """Metadata only. Removing a registration leaves the project file in place."""

    def __init__(
        self, data_dir: Path, projects: StateStore, *, max_size_bytes: int = MAX_ARTIFACT_BYTES,
        read_only: bool = False,
    ) -> None:
        if type(max_size_bytes) is not int or not 0 < max_size_bytes <= MAX_ARTIFACT_BYTES:
            raise ValueError(f"Artifact size limit must be between 1 and {MAX_ARTIFACT_BYTES} bytes")
        self.path = data_dir.absolute() / "artifacts.db"
        self._projects = projects
        self._max_size_bytes = max_size_bytes
        self._read_only = read_only

    @contextmanager
    def _database(self, *, write: bool = False) -> Iterator[sqlite3.Connection | None]:
        if write and self._read_only:
            raise ArtifactError("Artifact registry is read-only")
        platform = get_platform()
        flags = os.O_CREAT | os.O_RDWR if write else os.O_RDONLY
        try:
            fd = platform.open_nofollow(self.path, flags, nonblocking=True)
        except FileNotFoundError:
            if write:
                raise ArtifactError("Artifact data directory is missing") from None
            yield None
            return
        except (OSError, ValueError):
            raise ArtifactError("Cannot safely open the private artifact database") from None
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or not platform.verify_private_path(self.path, info, 0o600)):
                raise ArtifactError("Unsafe private artifact database")
            if isinstance(platform, WindowsPlatform):
                try:
                    platform.verify_sqlite_sidecars(self.path)
                except (OSError, ValueError):
                    raise ArtifactError("Unsafe private artifact database directory or sidecar") from None
        finally:
            os.close(fd)

        mode = "rw" if write else "ro"
        with closing(sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True)) as db:
            db.row_factory = sqlite3.Row
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                if write:
                    db.execute(_SCHEMA)
                    yield db
                elif db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'artifacts' AND type = 'table'").fetchone():
                    yield db
                else:
                    yield None

    def register_artifact(self, project_id: str, path: Path) -> dict[str, Any]:
        """Validate a project-relative or absolute path and record its current digest."""
        if self._read_only:
            raise ArtifactError("Artifact registry is read-only")
        project = self._projects.get_project(project_id)
        if project is None:
            raise ArtifactError("Artifact project is not registered")
        root = Path(project.canonical_path)
        path = Path(path)
        if ".." in path.parts or "\x00" in os.fspath(path):
            raise ArtifactError("Artifact path must be inside the registered project")
        if path.is_absolute():
            try:
                path = path.relative_to(root)
            except ValueError:
                raise ArtifactError("Artifact path must be inside the registered project") from None
        if not path.parts or path.anchor:
            raise ArtifactError("Artifact path must name a file inside the registered project")
        identity = self._projects.registered_directory_identity(root)
        if identity is None:
            raise ArtifactError("Project directory identity is missing. Run `oksoko init` to refresh it.")
        content = _read_artifact(root, path, identity, self._max_size_bytes)
        record = {
            "project_id": project_id,
            "artifact_id": uuid4().hex,
            "relative_path": path.as_posix(),
            "size_bytes": len(content),
            "mime_type": _mime_type(path, content),
            "sha256": hashlib.sha256(content).hexdigest(),
            "created_at": utc_now_iso(),
        }
        with self._database(write=True) as db:
            db.execute(
                """INSERT INTO artifacts (project_id, artifact_id, relative_path, size_bytes, mime_type, sha256, created_at)
                   VALUES (:project_id, :artifact_id, :relative_path, :size_bytes, :mime_type, :sha256, :created_at)""",
                record,
            )
        return record

    def list_artifacts(self, project_id: str) -> list[dict[str, Any]]:
        with self._database() as db:
            if db is None:
                return []
            rows = db.execute(
                "SELECT * FROM artifacts WHERE project_id = ? ORDER BY created_at, artifact_id", (project_id,),
            )
            return [dict(row) for row in rows]

    def get_artifact(self, project_id: str, artifact_id: str) -> dict[str, Any] | None:
        """Return metadata for an ID within this project."""
        with self._database() as db:
            row = None if db is None else db.execute(
                "SELECT * FROM artifacts WHERE project_id = ? AND artifact_id = ?", (project_id, artifact_id),
            ).fetchone()
            return dict(row) if row is not None else None

    def remove_artifact(self, project_id: str, artifact_id: str) -> bool:
        with self._database(write=True) as db:
            result = db.execute(
                "DELETE FROM artifacts WHERE project_id = ? AND artifact_id = ?", (project_id, artifact_id),
            )
            return result.rowcount == 1
