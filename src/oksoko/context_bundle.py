"""Bounded context for prompts and private, project-scoped failure signatures."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from oksoko.config import DEFAULT_SENSITIVE_EXCLUDES
from oksoko.models import utc_now_iso
from oksoko.platform import WindowsPlatform, get_platform
from oksoko.security import (
    SecurityError, contains_private_key_content, is_sensitive_path, redact_data, redact_secrets, validate_path_within,
)

_MAX_SOURCE_BYTES = 1024 * 1024
_MAX_FAILURES = 100
_FAILURE_SCHEMA = """
CREATE TABLE IF NOT EXISTS failures (
    project_id TEXT NOT NULL,
    error_kind TEXT NOT NULL,
    signature_hash TEXT NOT NULL,
    summary TEXT NOT NULL,
    resolution_hint TEXT NOT NULL,
    occurrences INTEGER NOT NULL,
    last_seen_at TEXT NOT NULL,
    PRIMARY KEY (project_id, signature_hash)
)
"""


@dataclass(frozen=True)
class ContextSource:
    """Caller-provided text with a provenance label, such as a scoped failure summary."""

    source_kind: str
    source_ref: str
    content: str


def _json_size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def read_context_file(root: Path, relative: Path, limit: int = _MAX_SOURCE_BYTES) -> bytes:
    """Walk the resolved path using directory handles so a swapped link cannot redirect a read.

    A longer file gives one byte more than ``limit``.
    """
    platform = get_platform()
    if isinstance(platform, WindowsPlatform):
        fd = platform.open_nofollow(root / relative, os.O_RDONLY, private=False)
        with os.fdopen(fd, "rb") as file:
            return file.read(limit + 1)
    parent = platform.open_directory(root)
    try:
        for part in relative.parts[:-1]:
            child = platform.open_directory(part, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = platform.open_nofollow(relative.name, os.O_RDONLY, dir_fd=parent, nonblocking=True)
        with os.fdopen(fd, "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise SecurityError("Context source must be a regular file")
            return file.read(limit + 1)
    finally:
        os.close(parent)


def _excluded_source(relative: Path) -> bool:
    return any(part.name.lower() in {".git", "token.json"}
               or is_sensitive_path(part.as_posix(), DEFAULT_SENSITIVE_EXCLUDES)
               for part in (relative, *relative.parents))


def _source_content(root: Path, source: str | Path | ContextSource) -> tuple[str, str, str, bool]:
    if isinstance(source, ContextSource):
        if not source.source_kind or source.source_kind == "file":
            raise ValueError("Inline context requires a non-file source kind")
        return source.source_kind, source.source_ref, source.content, False

    path = Path(source)
    if ".." in path.parts or (path.anchor and not path.is_absolute()):
        raise SecurityError("Context source contains parent traversal")
    if path.is_absolute() and not path.is_relative_to(root):
        raise SecurityError("Context source is outside the project")
    requested = (path if path.is_absolute() else root / path).relative_to(root)
    if not requested.parts:
        raise SecurityError("Context source must be a regular file")
    platform = get_platform()
    try:
        if isinstance(platform, WindowsPlatform):
            if _excluded_source(requested):
                return "file", requested.as_posix(), "", True
            long_root = platform.resolve_long_path(root)
            resolved = platform.resolve_long_path(root / requested).relative_to(long_root)
            root = long_root
        else:
            resolved = validate_path_within(root, path).relative_to(root)
    except (OSError, RuntimeError, ValueError) as exc:
        raise SecurityError("Cannot resolve context source safely") from exc
    if not resolved.parts:
        raise SecurityError("Context source must be a regular file")
    if _excluded_source(resolved) or (requested != resolved and _excluded_source(requested)):
        return "file", requested.as_posix(), "", True

    try:
        raw = read_context_file(root, resolved)
    except (OSError, ValueError) as exc:
        raise SecurityError("Cannot safely read context source") from exc
    if len(raw) > _MAX_SOURCE_BYTES:
        return "file", requested.as_posix(), "", True
    # Invalid UTF-8 and NULs indicate this is unsuitable as prompt text.
    try:
        content = raw.decode("utf-8")
    except UnicodeDecodeError:
        return "file", requested.as_posix(), "", True
    if "\x00" in content:
        return "file", requested.as_posix(), "", True
    return "file", requested.as_posix(), content, False


def _context_entry(kind: str, ref: str, content: str, omitted: bool, budget: int) -> dict | None:
    # Filesystem paths can contain surrogate escapes. Replace those before emitting UTF-8 JSON.
    kind, ref, content = (
        value.encode("utf-8", errors="replace").decode("utf-8") for value in (kind, ref, content)
    )
    if len(content.encode("utf-8")) > _MAX_SOURCE_BYTES:
        content, omitted = "", True
    clean = redact_secrets(content)
    if contains_private_key_content(clean.encode("utf-8")):
        clean, omitted = "", True

    entry = {
        "source_kind": redact_secrets(kind),
        "source_ref": redact_secrets(ref),
        "sha256": "0" * 64,
        "truncated": omitted,
        "byte_length": 0,
        "content": "",
    }

    def set_prefix(length: int) -> int:
        entry["content"] = clean[:length]
        entry["byte_length"] = len(entry["content"].encode("utf-8"))
        return _json_size(entry)

    if set_prefix(len(clean)) > budget:
        if not clean:
            return None
        entry["truncated"] = True
        if set_prefix(0) > budget:
            return None
        low, high = 0, min(len(clean) - 1, budget)
        while low < high:
            middle = (low + high + 1) // 2
            if set_prefix(middle) <= budget:
                low = middle
            else:
                high = middle - 1
        set_prefix(low)
    entry["sha256"] = hashlib.sha256(entry["content"].encode("utf-8")).hexdigest()
    return entry


def build_context_bundle(
    project_root: Path, sources: Iterable[str | Path | ContextSource], *, max_bytes: int = 16_000,
) -> list[dict]:
    """Return entries in source order, bounded as compact UTF-8 JSON including provenance.

    Digests and byte lengths describe the included, redacted UTF-8 content. An entry
    is marked truncated when content is omitted or shortened. Sources over 1 MiB
    are omitted so redaction always sees complete input. The bundle stops at the
    first entry whose provenance cannot fit.
    """
    if type(max_bytes) is not int or max_bytes < 2:
        raise ValueError("Context bundle needs at least two bytes for the JSON array")
    platform = get_platform()
    if isinstance(platform, WindowsPlatform):
        try:
            root = platform.canonical_state_path(Path(project_root))
            if not stat.S_ISDIR(platform.lstat(root).st_mode):
                raise SecurityError("Context project root must be a directory")
        except (OSError, ValueError) as exc:
            raise SecurityError("Cannot safely open context project root") from exc
    else:
        root = Path(project_root).resolve(strict=True)
        if not root.is_dir():
            raise SecurityError("Context project root must be a directory")
    entries: list[dict] = []
    remaining = max_bytes - 2
    for source in sources:
        separator = int(bool(entries))
        entry = _context_entry(*_source_content(root, source), remaining - separator)
        if entry is None:
            break
        entries.append(entry)
        remaining -= _json_size(entry) + separator
    return entries


class FailureMemoryStore:
    """Keep deduplicated failure evidence in a private database owned by Oksoko."""

    def __init__(self, data_dir: Path, *, read_only: bool = False) -> None:
        self.path = Path(data_dir).absolute() / "failure-memory.db"
        self.read_only = read_only

    @contextmanager
    def _database(self, *, write: bool = False) -> Iterator[sqlite3.Connection | None]:
        platform = get_platform()
        if write:
            if self.read_only:
                raise SecurityError("Failure memory is read-only")
            if isinstance(platform, WindowsPlatform):
                platform.ensure_private_directory(self.path.parent, parents=True)
            else:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR if write else os.O_RDONLY
        try:
            fd = platform.open_nofollow(self.path, flags, 0o600, nonblocking=True)
        except FileNotFoundError:
            if write:
                raise
            yield None
            return
        except (OSError, ValueError) as exc:
            raise SecurityError("Cannot safely open the failure memory database") from exc
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or not platform.verify_private_path(self.path, info, 0o600)):
                raise SecurityError("Unsafe failure memory database")
            if isinstance(platform, WindowsPlatform):
                try:
                    platform.verify_sqlite_sidecars(self.path)
                except (OSError, ValueError) as exc:
                    raise SecurityError("Unsafe failure memory database directory or sidecar") from exc
        finally:
            os.close(fd)

        mode = "rw" if write else "ro"
        with closing(sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute("BEGIN IMMEDIATE")
                db.execute(_FAILURE_SCHEMA)
                yield db
            elif db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'failures' AND type = 'table'").fetchone():
                yield db
            else:
                yield None

    @staticmethod
    def _validate_project_id(project_id: str) -> None:
        # Redacting scope keys could merge distinct projects into a single bucket.
        if (not isinstance(project_id, str) or not project_id or len(project_id) > 256
                or "\x00" in project_id or redact_secrets(project_id) != project_id):
            raise ValueError("Invalid failure memory project ID")

    def record_failure(
        self, project_id: str, error_kind: str, summary: str, resolution_hint: str = "",
        *, signature: str | None = None,
    ) -> dict:
        """Record an occurrence, using the summary as the signature unless supplied."""
        self._validate_project_id(project_id)
        if not error_kind or not all(isinstance(value, str) for value in (error_kind, summary, resolution_hint)):
            raise ValueError("Failure memory requires text fields and a non-empty error kind")
        if signature is not None and not isinstance(signature, str):
            raise ValueError("Failure signature must be text")

        clean = redact_data({"error_kind": error_kind, "summary": summary, "resolution_hint": resolution_hint})
        evidence = json.dumps([clean["error_kind"], redact_secrets(summary if signature is None else signature)])
        digest = hashlib.sha256(evidence.encode("ascii")).hexdigest()
        values = (project_id, clean["error_kind"][:128], digest, clean["summary"][:1024],
                  clean["resolution_hint"][:1024])
        with self._database(write=True) as db:
            db.execute(
                """INSERT INTO failures VALUES (?, ?, ?, ?, ?, 1, ?)
                   ON CONFLICT(project_id, signature_hash) DO UPDATE SET
                     summary = excluded.summary, resolution_hint = excluded.resolution_hint,
                     occurrences = failures.occurrences + 1, last_seen_at = excluded.last_seen_at""",
                (*values, utc_now_iso()),
            )
            row = db.execute(
                "SELECT * FROM failures WHERE project_id = ? AND signature_hash = ?", (project_id, digest),
            ).fetchone()
            return dict(row)

    def list_failures(self, project_id: str, limit: int = 10) -> list[dict]:
        """Read up to 100 recent signatures from exactly one project."""
        self._validate_project_id(project_id)
        if type(limit) is not int or limit < 0:
            raise ValueError("Failure memory limit must be a non-negative integer")
        if limit == 0:
            return []
        with self._database() as db:
            if db is None:
                return []
            rows = db.execute(
                """SELECT * FROM failures WHERE project_id = ?
                   ORDER BY last_seen_at DESC, signature_hash LIMIT ?""",
                (project_id, min(limit, _MAX_FAILURES)),
            )
            return redact_data([dict(row) for row in rows])
