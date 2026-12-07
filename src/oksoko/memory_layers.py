"""Private owner-approved facts and workspace entries."""

from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

from oksoko.memory import MemoryConflictError
from oksoko.platform import WindowsPlatform, get_platform
from oksoko.security import SecurityError, redact_data

MEMORY_LAYERS = ("personal", "workspace", "conversation", "operational")
EDITABLE_MEMORY_LAYERS = ("personal", "workspace")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    layer TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    id TEXT NOT NULL,
    value TEXT NOT NULL,
    version TEXT NOT NULL,
    PRIMARY KEY (layer, workspace_id, id),
    CHECK ((layer = 'personal' AND workspace_id = '') OR
           (layer = 'workspace' AND workspace_id <> ''))
)
"""


def redact_memory_entries(entries: list[dict]) -> list[dict]:
    return redact_data([
        {**entry, "value": next(iter(redact_data({entry["id"]: entry["value"]}).values()))}
        if "version" in entry else entry
        for entry in entries
    ])


class PrivateMemoryStore:
    def __init__(self, data_dir: Path, *, read_only: bool = False) -> None:
        self.path = data_dir / "memory.db"
        self.read_only = read_only

    @contextmanager
    def _database(self, *, write: bool = False) -> Iterator[sqlite3.Connection | None]:
        if write and self.read_only:
            raise SecurityError("Private memory is read-only")
        platform = get_platform()
        flags = os.O_CREAT | os.O_RDWR if write else os.O_RDONLY
        try:
            fd = platform.open_nofollow(self.path, flags, nonblocking=True)
        except FileNotFoundError:
            if write:
                raise
            yield None
            return
        except (OSError, ValueError) as exc:
            raise SecurityError("Cannot open the private memory database safely") from exc
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or not platform.verify_private_path(self.path, info, 0o600)):
                raise SecurityError("Unsafe private memory database")
            if isinstance(platform, WindowsPlatform):
                try:
                    platform.verify_sqlite_sidecars(self.path)
                except (OSError, ValueError) as exc:
                    raise SecurityError("Unsafe private memory database directory or sidecar") from exc
        finally:
            os.close(fd)

        mode = "rw" if write else "ro"
        with closing(sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True)) as db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute("PRAGMA journal_mode = WAL")
                db.execute("PRAGMA secure_delete = ON")
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                if write:
                    db.execute(_SCHEMA)
                    yield db
                elif db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'entries' AND type = 'table'").fetchone():
                    yield db
                else:
                    yield None

    def list(self, layer: str, workspace_id: str, entry_id: str | None = None) -> list[dict]:
        with self._database() as db:
            if db is None:
                return []
            query = "SELECT id, value, version FROM entries WHERE layer = ? AND workspace_id = ?"
            scope = (layer, workspace_id)
            rows = (db.execute(query + " ORDER BY id", scope) if entry_id is None
                    else db.execute(query + " AND id = ?", (*scope, entry_id)))
            return [dict(row) for row in rows]

    def set(self, layer: str, workspace_id: str, entry_id: str, value: str,
            *, expected_version: str | None) -> dict:
        version = uuid4().hex
        with self._database(write=True) as db:
            scope = (layer, workspace_id, entry_id)
            if expected_version is None:
                result = db.execute(
                    "INSERT INTO entries VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                    (*scope, value, version),
                )
            else:
                result = db.execute(
                    "UPDATE entries SET value = ?, version = ? "
                    "WHERE layer = ? AND workspace_id = ? AND id = ? AND version = ?",
                    (value, version, *scope, expected_version),
                )
            if result.rowcount != 1:
                raise MemoryConflictError("Memory version mismatch. Read the entry in this scope before updating it.")
        return {"id": entry_id, "value": value, "version": version}

    def delete(self, layer: str, workspace_id: str, entry_id: str) -> bool:
        with self._database(write=True) as db:
            result = db.execute(
                "DELETE FROM entries WHERE layer = ? AND workspace_id = ? AND id = ?",
                (layer, workspace_id, entry_id),
            )
            return result.rowcount == 1
