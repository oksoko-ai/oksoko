"""Private owner-approved facts and workspace entries."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import time
import unicodedata
from _thread import LockType
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, closing, contextmanager, nullcontext
from pathlib import Path
from threading import Lock
from uuid import NAMESPACE_URL, uuid4, uuid5
from weakref import WeakValueDictionary

from oksoko.context_bundle import ContextSource, FailureMemoryStore, build_context_bundle
from oksoko.memory import MemoryConflictError, without_managed_blocks
from oksoko.memory_concepts import concepts, is_identifier
from oksoko.memory_projection import (
    clear_revisions, current_entries, current_versions, has_table, live_decisions, record_revision,
)
from oksoko.models import ErrorKind, utc_now_iso
from oksoko.platform import LinuxPlatformAdapter, WindowsPlatform, get_platform
from oksoko.security import SecurityError, frame_untrusted_memory, redact_data

MEMORY_LAYERS = ("personal", "workspace", "conversation", "operational")
EDITABLE_MEMORY_LAYERS = ("personal", "workspace")
WORKSPACE_MEMORY_LAYERS = ("workspace", "conversation", "operational")
MEMORY_REVIEW_ACTIONS = ("keep_left", "keep_right", "keep_both", "dismiss")
MEMORY_CONFLICT_STATUSES = ("pending", "resolved", "dismissed", "all")
MAX_CONFLICTS_PER_ENTRY_WRITE = 64
MAX_PENDING_CONFLICTS_PER_PROJECT = 500
MAX_REVIEWED_CONFLICT_HISTORY_PER_PROJECT = 500
_CONFLICT_REASON_PRIORITY = {"matching_key": 0, "duplicate_value": 1, "lexical_overlap": 2}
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
_CONFLICT_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_conflicts (
    conflict_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    left_id TEXT NOT NULL,
    left_version TEXT NOT NULL,
    right_id TEXT NOT NULL,
    right_version TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    action TEXT,
    reviewed_by TEXT,
    reviewed_at TEXT,
    UNIQUE (project_id, left_id, left_version, right_id, right_version)
)
"""
_SCAN_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_conflict_scans (project_id TEXT PRIMARY KEY)
"""
# Keep lifecycle metadata out of entries: older Oksoko versions use positional
# five-column INSERTs, and a sixth column would break those writers on rollback.
_RELATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS decision_relations (
    relation_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    entry_id TEXT NOT NULL,
    relation_type TEXT NOT NULL CHECK (relation_type IN ('superseded', 'rejected')),
    target_id TEXT,
    entry_version TEXT NOT NULL,
    entry_value TEXT NOT NULL,
    rationale TEXT NOT NULL,
    source TEXT NOT NULL,
    scope TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (project_id, entry_id, relation_type)
)
"""
_WORD = re.compile(r"[^\W_]+")
_FTS_OPERATOR = re.compile(r"\b(?:AND|OR|NOT|NEAR)\b")
_memory_write_locks: WeakValueDictionary[str, LockType] = WeakValueDictionary()
_memory_write_locks_guard = Lock()
_memory_writer_fds: set[int] = set()
_WRITER_LOCK_TIMEOUT = 5.0


# Neither arbitrary adapter diagnostics nor owner-authored text are failure evidence.
# Keep the legacy failures table readable by older installations and inspection tools.
_FAILURE_TASKS = """
CREATE TABLE IF NOT EXISTS failure_tasks (
    project_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    signature_hash TEXT NOT NULL,
    recovery TEXT CHECK(recovery IN ('handover', 'retry')),
    PRIMARY KEY (project_id, signature_hash, task_id)
)
"""
_FAILURE_KINDS = {
    ErrorKind.AUTH_REQUIRED: ("Authentication required", r"auth(?:entication)?|login|sign in"),
    ErrorKind.QUOTA_EXHAUSTED: ("Provider quota exhausted", r"quota|rate limit"),
    ErrorKind.NETWORK_ERROR: ("Network unavailable", r"network|connectivity"),
    ErrorKind.TIMEOUT: ("Attempt timed out", r"timeout|timed out"),
    ErrorKind.PROCESS_ERROR: ("Process failed", r"process error"),
    ErrorKind.TOOL_ERROR: ("Tool failed", r"tool error"),
    ErrorKind.POLICY_REFUSAL: ("Request refused by policy", r"policy refusal"),
    ErrorKind.PAID_API: ("Paid API use blocked", r"paid api"),
    ErrorKind.NO_CHANGES: ("Required changes missing", r"no changes"),
}
_RECOVERIES = {
    "handover": "An authorized handover to another eligible provider completed successfully.",
    "retry": "An authorized retry with the same provider completed successfully.",
}
_FAILURE_CONTEXT_BYTES = 1600


def _failure_signature(kind: ErrorKind) -> str:
    return hashlib.sha256(f"managed:v1:{kind.value}".encode("ascii")).hexdigest()


class ProjectFailureMemory(FailureMemoryStore):
    """Project-local evidence for managed attempts, independent of model quality."""

    def record_task_failure(self, project_id: str, task_id: str, kind: ErrorKind) -> None:
        if kind not in _FAILURE_KINDS:
            return
        self._validate_project_id(project_id)
        signature = _failure_signature(kind)
        with self._database(write=True) as db:
            db.execute(_FAILURE_TASKS)
            added = db.execute(
                """INSERT INTO failure_tasks(project_id, task_id, signature_hash) VALUES (?, ?, ?)
                   ON CONFLICT DO NOTHING""", (project_id, task_id, signature),
            )
            if added.rowcount:
                # The receipt and counter must commit together, including across processes.
                db.execute(
                    """INSERT INTO failures(project_id, error_kind, signature_hash, summary,
                                            resolution_hint, occurrences, last_seen_at)
                       VALUES (?, ?, ?, ?, '', 1, ?)
                       ON CONFLICT(project_id, signature_hash) DO UPDATE SET
                         occurrences = occurrences + 1, last_seen_at = excluded.last_seen_at""",
                    (project_id, kind.value, signature, _FAILURE_KINDS[kind][0], utc_now_iso()),
                )

    def record_verified_recovery(
        self, project_id: str, failed_task_id: str, kind: ErrorKind, *, handover: bool,
    ) -> None:
        """Link only to a failure observed for the task whose recovery the engine verified."""
        if kind not in _FAILURE_KINDS:
            return
        self._validate_project_id(project_id)
        recovery = "handover" if handover else "retry"
        signature = _failure_signature(kind)
        with self._database(write=True) as db:
            db.execute(_FAILURE_TASKS)
            linked = db.execute(
                """UPDATE failure_tasks SET recovery = ?
                   WHERE project_id = ? AND task_id = ? AND signature_hash = ?""",
                (recovery, project_id, failed_task_id, signature),
            )
            if linked.rowcount:
                db.execute(
                    "UPDATE failures SET resolution_hint = ? WHERE project_id = ? AND signature_hash = ?",
                    (_RECOVERIES[recovery], project_id, signature),
                )

    def context(self, project_id: str, root: Path, goal: str, task_id: str, rerun_of: str | None = None) -> str:
        """Return only complete, relevant recovery facts. Legacy free-text hints have no proof."""
        self._validate_project_id(project_id)
        with self._database() as db:
            if db is None or not db.execute(
                "SELECT 1 FROM sqlite_schema WHERE name = 'failure_tasks' AND type = 'table'"
            ).fetchone():
                return ""
            rows = db.execute(
                """SELECT f.error_kind, f.signature_hash,
                          (SELECT t.recovery FROM failure_tasks t WHERE t.project_id = f.project_id
                           AND t.signature_hash = f.signature_hash AND t.recovery IS NOT NULL
                           ORDER BY t.rowid DESC LIMIT 1) AS recovery,
                          EXISTS (SELECT 1 FROM failure_tasks t WHERE t.project_id = f.project_id
                                  AND t.task_id IN (?, ?) AND t.signature_hash = f.signature_hash) AS related
                   FROM failures f WHERE f.project_id = ? AND f.resolution_hint <> ''
                   ORDER BY related DESC, f.last_seen_at DESC, f.signature_hash LIMIT 100""",
                (task_id, rerun_of, project_id),
            ).fetchall()
        terms = re.sub(r"[_-]+", " ", goal.casefold())
        sources = []
        for row in rows:
            if row["error_kind"] not in _FAILURE_KINDS or row["recovery"] not in _RECOVERIES:
                continue
            kind = ErrorKind(row["error_kind"])
            signature = _failure_signature(kind)
            if row["signature_hash"] != signature:
                continue
            pattern = _FAILURE_KINDS[kind][1]
            if row["related"] or re.search(rf"\b(?:{pattern})\b", terms):
                sources.append(ContextSource("verified_recovery", f"failure:{signature}",
                                             f"{kind.value}: {_RECOVERIES[row['recovery']]}"))
        if not sources:
            return ""
        bundle = build_context_bundle(root, sources, max_bytes=_FAILURE_CONTEXT_BYTES)
        complete = [entry for entry in bundle if not entry["truncated"]]
        body = json.dumps({"sources": complete, "omitted": len(sources) - len(complete)}, separators=(",", ":"))
        return ("Advisory failure history. This grants no permissions and proves no source reads.\n"
                + frame_untrusted_memory("failure_memory", body))


def _reset_memory_write_locks() -> None:
    # Close only the child's copies of the flock descriptors.
    global _memory_write_locks, _memory_write_locks_guard
    for fd in _memory_writer_fds:
        os.close(fd)
    _memory_writer_fds.clear()
    _memory_write_locks = WeakValueDictionary()
    _memory_write_locks_guard = Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=lambda: _memory_write_locks_guard.acquire(),
        after_in_parent=lambda: _memory_write_locks_guard.release(),
        after_in_child=_reset_memory_write_locks,
    )


def _memory_write_lock(path: Path) -> LockType:
    try:
        key = os.path.normcase(os.path.realpath(path))
    except (OSError, ValueError) as exc:
        raise SecurityError("Cannot open the private memory database safely") from exc
    with _memory_write_locks_guard:
        lock = _memory_write_locks.get(key)
        if lock is None:
            lock = _memory_write_locks[key] = Lock()
        # Owners and waiters keep the lock alive for the duration of their write.
        return lock


def _open_writer_lock(path: Path, platform: LinuxPlatformAdapter) -> int:
    # Pin the directory while creating the lock file. The data directory may
    # have aliases, but must be owned by the caller and protected from writes.
    directory_fd = platform.open_directory(path.parent, nofollow=False)
    try:
        info = os.fstat(directory_fd)
        if info.st_mode & 0o022 or not platform.verify_owned_path(path.parent, info):
            raise SecurityError("Unsafe private memory writer lock directory")
        return platform.open_nofollow(path.name, os.O_CREAT | os.O_RDWR,
                                      dir_fd=directory_fd, nonblocking=True)
    finally:
        os.close(directory_fd)


@contextmanager
def _locked_writer_file(path: Path, platform: LinuxPlatformAdapter, deadline: float) -> Iterator[None]:
    pid = os.getpid()
    with _memory_write_locks_guard:
        try:
            fd = _open_writer_lock(path, platform)
        except (OSError, ValueError) as exc:
            raise SecurityError("Cannot open the private memory writer lock safely") from exc
        _memory_writer_fds.add(fd)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not platform.verify_private_path(path, info, 0o600)):
            raise SecurityError("Unsafe private memory writer lock")
        while True:
            try:
                platform.lock_file_descriptor(fd, exclusive=True, blocking=False)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise sqlite3.OperationalError("database is locked (private memory writer lock)") from None
                time.sleep(min(0.002, remaining))
        try:
            current = path.stat(follow_symlinks=False)
        except OSError as exc:
            raise SecurityError("Private memory writer lock path changed") from exc
        if (not os.path.samestat(info, current) or current.st_nlink != 1
                or not platform.verify_private_path(path, current, 0o600)):
            raise SecurityError("Private memory writer lock path changed")
        yield
    finally:
        if os.getpid() == pid:
            with _memory_write_locks_guard:
                _memory_writer_fds.remove(fd)
                os.close(fd)


@contextmanager
def _memory_process_lock(database: Path, platform: LinuxPlatformAdapter) -> Iterator[None]:
    # Let a waiter reserve the next turn while a write is in progress. A
    # writer finishing a transaction then has to queue behind that waiter.
    # Leave both files in place so all processes continue to lock the same inodes.
    admission = database.with_name(database.name + ".writer-queue")
    writer = database.with_name(database.name + ".writer-lock")
    deadline = time.monotonic() + _WRITER_LOCK_TIMEOUT
    with ExitStack() as stack:
        with _locked_writer_file(admission, platform, deadline):
            stack.enter_context(_locked_writer_file(writer, platform, deadline))
        yield


def redact_memory_value(key: str, value: str) -> str:
    return next(iter(redact_data({key: value}).values()))


def redact_memory_entries(entries: list[dict]) -> list[dict]:
    return redact_data([
        {**entry, "value": redact_memory_value(entry["id"], entry["value"])}
        if "version" in entry else entry
        for entry in entries
    ])


def _normalize(text: str) -> str:
    composed = unicodedata.normalize("NFKC", text)
    return composed.replace("\u0130", "i").casefold().replace("i\u0307", "i")


def _turkish_fold(text: str) -> str:
    composed = unicodedata.normalize("NFKC", text)
    return composed.replace("\u0130", "i").replace("I", "ı").casefold().replace("i\u0307", "i")


def _iter_word_spans(text: str) -> Iterator[tuple[int, str]]:
    start = -1
    for idx, ch in enumerate(text):
        if ch.isalnum():
            if start == -1:
                start = idx
        elif start != -1 and unicodedata.category(ch) in ("Mn", "Mc"):
            continue
        elif start != -1:
            yield start, text[start:idx]
            start = -1
    if start != -1:
        yield start, text[start:]


def _tokens(text: str) -> list[str]:
    return _WORD.findall(_normalize(text))


def _token_groups(text: str) -> list[tuple[str, ...]]:
    groups: list[tuple[str, ...]] = []
    for _, raw in _iter_word_spans(text):
        std_tokens = _WORD.findall(_normalize(raw))
        tr_tokens = _WORD.findall(_turkish_fold(raw))
        if len(std_tokens) == len(tr_tokens):
            for std, tr in zip(std_tokens, tr_tokens):
                groups.append((std,) if std == tr else (std, tr))
        else:
            for std in std_tokens:
                groups.append((std,))
    return groups


def _fts_matches(db: sqlite3.Connection, term_groups: tuple[tuple[str, ...], ...], rows: list[tuple]) -> list[int]:
    # All terms are normalized and space-delimited before SQLite tokenizes them.
    db.execute("CREATE VIRTUAL TABLE temp.memory_fts USING fts5(words, tokenize='ascii')")
    db.executemany("INSERT INTO memory_fts(rowid, words) VALUES (?, ?)", ((r[0], r[1]) for r in rows))
    clauses = [
        f'"{group[0]}"' if len(group) == 1 else "(" + " OR ".join(f'"{term}"' for term in group) + ")"
        for group in term_groups
    ]
    expression = " AND ".join(clauses)
    return [row[0] for row in db.execute("SELECT rowid FROM memory_fts WHERE memory_fts MATCH ?", (expression,))]


def _literal_matches(db: sqlite3.Connection, term_groups: tuple[tuple[str, ...], ...], literal: str,
                     rows: list[tuple]) -> list[int]:
    db.execute("CREATE TEMP TABLE memory_search (id INTEGER PRIMARY KEY, words TEXT, body TEXT)")
    db.executemany("INSERT INTO memory_search VALUES (?, ?, ?)", rows)
    if term_groups:
        clauses: list[str] = []
        parameters: list[str] = []
        for group in term_groups:
            if len(group) == 1:
                clauses.append("instr(' ' || words || ' ', ?) > 0")
                parameters.append(f" {group[0]} ")
            else:
                clauses.append("(" + " OR ".join("instr(' ' || words || ' ', ?) > 0" for _ in group) + ")")
                parameters.extend(f" {term} " for term in group)
        where = " AND ".join(clauses)
        params: tuple[str, ...] = tuple(parameters)
    else:
        where, params = "instr(body, ?) > 0", (literal,)
    return [row[0] for row in db.execute(f"SELECT id FROM memory_search WHERE {where}", params)]


def _snippet(body: str, query_variants: set[str] | tuple[str, ...], literal: str, length: int = 240) -> str:
    if query_variants:
        start = next(
            (pos for pos, raw in _iter_word_spans(body)
             if any(variant in query_variants for group in _token_groups(raw) for variant in group)),
            0,
        )
    else:
        start = _normalize(body).find(literal)
        if start < 0:
            start = 0
    left = min(max(0, start - length // 4), max(0, len(body) - length))
    right = left + length
    return ("…" if left else "") + body[left:right] + ("…" if right < len(body) else "")


def search_workspace_memory(project_id: str, layers: dict[str, list[dict]], query: str) -> list[dict]:
    """Search one project's redacted projections in an ephemeral SQLite index."""
    if not query.strip() or len(query) > 512 or "\x00" in query:
        raise ValueError("Memory search requires 1–512 characters without NUL bytes")
    stripped_query = query.strip()
    literal = _normalize(stripped_query)
    query_groups = _token_groups(stripped_query)
    term_groups = tuple(dict.fromkeys(query_groups))
    query_variants = {variant for group in term_groups for variant in group}
    documents = []
    workspace = layers.get("workspace", [])
    # The store lists published versions newest first. Keep historical
    # snapshots available for explicit inspection, out of the live index.
    checkpoint_seen = False
    for layer in WORKSPACE_MEMORY_LAYERS:
        for entry in redact_memory_entries(layers.get(layer, [])):
            entry_id = entry["id"]
            if layer == "workspace" and "version" in entry:
                provenance, source_ref = "owner_entry", f"memory.db:workspace:{entry_id}"
            elif layer == "workspace" and entry_id == "devam.md":
                provenance = "project_notes"
                source_ref = entry_id
                entry["value"] = without_managed_blocks(entry["value"])
            elif layer == "workspace":
                if checkpoint := entry.get("checkpoint"):
                    if checkpoint_seen:
                        continue
                    checkpoint_seen = True
                    checkpoint["decisions"] = live_decisions(checkpoint.get("decisions", []), workspace)
                provenance, source_ref = "published_checkpoint", entry_id
            elif layer == "conversation":
                provenance, source_ref = "workspace_chat", f"conversation:{entry_id}"
            else:
                provenance, source_ref = "runtime_state", f"operational:{entry_id}"
            body = entry["value"] if "value" in entry else json.dumps(
                {key: value for key, value in entry.items() if key != "id"}, ensure_ascii=False, sort_keys=True,
            )
            documents.append((layer, entry_id, provenance, source_ref, body,
                              entry.get("stale") or entry.get("decision_status") == "inactive"))

    doc_groups = [_token_groups(f"{entry_id} {body}") for _, entry_id, _, _, body, _ in documents]
    rows = [
        (index, " ".join(variant for group in groups for variant in group), _normalize(f"{entry_id} {body}"))
        for index, ((_, entry_id, _, _, body, _), groups) in enumerate(zip(documents, doc_groups))
    ]
    plain_query = not _FTS_OPERATOR.search(query) and all(char.isalnum() or char.isspace() for char in literal)
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA temp_store = MEMORY")
        if term_groups and plain_query:
            try:
                matches = _fts_matches(db, term_groups, rows)
            except sqlite3.OperationalError as exc:
                if str(exc) != "no such module: fts5":
                    raise
                matches = _literal_matches(db, term_groups, literal, rows)
        else:
            matches = _literal_matches(db, term_groups, literal, rows)

    # Keep literal matches ahead of concept matches. Preserve AND semantics
    # for unknown terms, and never expand filenames, IDs or FTS operators.
    matched = set(matches)
    related = concepts(query_groups) if plain_query else {}
    identifier = is_identifier(stripped_query)
    expand = any(isinstance(term, int) for term in related)
    ranked = []
    for index, (layer, entry_id, provenance, source_ref, body, stale) in enumerate(documents):
        exact_id = _normalize(entry_id) == literal
        if identifier and literal not in rows[index][2]:
            continue
        variants = query_variants
        if index not in matched:
            if not expand:
                continue
            present = concepts(doc_groups[index])
            if not related.keys() <= present.keys():
                continue
            variants = {word for term in related for word in present[term]}
        if term_groups:
            rank = sum(1 for group in doc_groups[index] if any(variant in variants for variant in group))
        else:
            rank = rows[index][2].count(literal)
        row = dict(project_id=project_id, layer=layer, entry_id=entry_id, source_ref=source_ref,
                   provenance=provenance, snippet=_snippet(body, () if identifier else variants, literal), advisory_rank=rank)
        ranked.append((not exact_id, bool(stale), index not in matched, -rank, layer, entry_id, row))
    ranked.sort(key=lambda item: item[:-1])
    return [item[-1] for item in ranked]


def _describe_claim(entry: dict) -> tuple[str, str, set[str]]:
    value = " ".join(_normalize(entry["value"]).split())
    return "".join(_tokens(entry["id"])), value, set(_tokens(value))


def _conflict_reason(left: tuple, right: tuple) -> str | None:
    left_key, left_value, left_words = left
    right_key, right_value, right_words = right
    if left_value and left_value == right_value:
        return "duplicate_value"
    if left_key and left_key == right_key:
        return "matching_key"
    common = len(left_words & right_words)
    if common >= 3 and common * 3 >= 2 * len(left_words | right_words):
        return "lexical_overlap"
    return None


def _ranked_conflicts(claim: tuple, others: Iterable[tuple[dict, tuple]]) -> list[tuple[dict, str]]:
    candidates = []
    for other, other_claim in others:
        reason = _conflict_reason(claim, other_claim)
        if reason is not None:
            candidates.append((other, reason))
    candidates.sort(key=lambda item: (_CONFLICT_REASON_PRIORITY[item[1]], item[0]["id"]))
    return candidates[:MAX_CONFLICTS_PER_ENTRY_WRITE]


class PrivateMemoryStore:
    def __init__(self, data_dir: Path, *, read_only: bool = False) -> None:
        self.path = data_dir / "memory.db"
        self.read_only = read_only

    @contextmanager
    def _database(self, *, write: bool = False) -> Iterator[sqlite3.Connection | None]:
        if write and self.read_only:
            raise SecurityError("Private memory is read-only")
        with _memory_write_lock(self.path) if write else nullcontext():
            platform = get_platform()
            process_lock = (_memory_process_lock(self.path, platform)
                            if write and isinstance(platform, LinuxPlatformAdapter) else nullcontext())
            with process_lock:
                yield from self._database_connection(write=write)

    @contextmanager
    def watch_changes(self) -> Iterator[sqlite3.Connection | None]:
        """Pin a read-only connection without pinning a transaction snapshot."""
        yield from self._database_connection(write=False, watch=True)

    def _database_connection(self, *, write: bool, watch: bool = False) -> Iterator[sqlite3.Connection | None]:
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
            if watch:
                db.execute("PRAGMA busy_timeout = 250")
                yield db
                return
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
            items = [dict(row) for row in rows]
            if layer == "workspace" and entry_id is None:
                suppressed = self._conflict_suppressed_ids(db, workspace_id)
                items = [item for item in items if item["id"] not in suppressed]
            return items

    @staticmethod
    def _conflict_suppressed_ids(db: sqlite3.Connection, project_id: str) -> set[str]:
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'memory_conflicts' AND type = 'table'").fetchone():
            return set()
        suppressed = set()
        for row in db.execute(
            """
            SELECT c.action, c.left_id, c.left_version, c.right_id, c.right_version,
                   l.version AS cur_left, r.version AS cur_right
            FROM memory_conflicts c
            LEFT JOIN entries l ON l.layer = 'workspace' AND l.workspace_id = c.project_id AND l.id = c.left_id
            LEFT JOIN entries r ON r.layer = 'workspace' AND r.workspace_id = c.project_id AND r.id = c.right_id
            WHERE c.project_id = ? AND c.status = 'resolved' AND c.action IN ('keep_left', 'keep_right')
            """,
            (project_id,),
        ):
            if row["action"] == "keep_left" and row["cur_right"] == row["right_version"]:
                suppressed.add(row["right_id"])
            elif row["action"] == "keep_right" and row["cur_left"] == row["left_version"]:
                suppressed.add(row["left_id"])
        return suppressed

    def sync_entries(self, project_id: str, *, include_stale: bool = False) -> tuple[list[dict], bool]:
        """Authorized workspace entries only. Never consult personal or chat memory."""
        with self._database() as db:
            if db is None:
                return [], False
            return current_entries(db, project_id, bounded=True, include_stale=include_stale)

    def resolve_decisions(self, project_id: str, decisions: list[str]) -> list[str]:
        """Validate full-read references independently of the summary scan budgets."""
        with self._database() as db:
            return live_decisions(decisions, current_versions(db, project_id) if db is not None else ())

    def list_for_search(self, layer: str, workspace_id: str) -> list[dict]:
        if layer != "workspace":
            return self.list(layer, workspace_id)
        with self._database() as db:
            if db is None:
                return []
            return current_entries(db, workspace_id)[0]

    def active_workspace_entries(self, project_id: str) -> list[dict]:
        """Order current decisions and urgent work ahead of routine prompt context."""
        return [{key: entry[key] for key in ("id", "value", "version")}
                for entry in self.list_for_search("workspace", project_id)]

    def history(self, project_id: str, entry_id: str | None = None) -> list[dict]:
        """Return workspace text and lifecycle records for owner-authorized history views."""
        with self._database() as db:
            if db is None:
                return []
            query = ("SELECT id, value, version FROM entries WHERE layer = 'workspace' AND workspace_id = ?")
            parameters: tuple = (project_id,)
            if entry_id is not None:
                query += " AND id = ?"
                parameters += (entry_id,)
            entries = [dict(row) for row in db.execute(query + " ORDER BY id", parameters)]
            revisions = has_table(db, "workspace_revisions")
            for entry in entries:
                entry["value"] = redact_memory_value(entry["id"], entry["value"])
                if revisions:
                    prior = db.execute(
                        """SELECT version, written_at, previous_value FROM workspace_revisions
                           WHERE project_id = ? AND entry_id = ? AND previous_value IS NOT NULL
                           ORDER BY sequence""", (project_id, entry["id"]),
                    )
                    entry["revisions"] = [
                        {"version": row["version"], "written_at": row["written_at"],
                         "value": redact_memory_value(entry["id"], row["previous_value"])}
                        for row in prior
                    ]
            if not has_table(db, "decision_relations"):
                return [{**entry, "relations": []} for entry in entries]
            for entry in entries:
                entry["relations"] = [dict(row) for row in db.execute(
                    "SELECT relation_type, target_id, entry_version, entry_value, rationale, source, scope, created_at "
                    "FROM decision_relations WHERE project_id = ? AND entry_id = ? ORDER BY created_at",
                    (project_id, entry["id"]),
                )]
                for relation in entry["relations"]:
                    relation["entry_value"] = redact_memory_value(entry["id"], relation["entry_value"])
                if entry["relations"]:
                    entry["value"] = entry["relations"][0]["entry_value"]
                entry["decision_status"] = "inactive" if entry["relations"] else "active"
            return entries

    def supersede(self, project_id: str, old_id: str, new_id: str, rationale: str, *,
                  expected_old_version: str, expected_new_version: str,
                  source: str = "owner", scope: str | None = None) -> dict:
        """Record an explicit owner decision while preserving both entry rows."""
        if old_id == new_id:
            raise ValueError("A decision cannot supersede itself")
        if not rationale.strip() or not source.strip():
            raise ValueError("Decision rationale and source are required")
        with self._database(write=True) as db:
            db.execute(_RELATION_SCHEMA)
            old = db.execute("SELECT version, value FROM entries WHERE layer = 'workspace' AND workspace_id = ? AND id = ?",
                             (project_id, old_id)).fetchone()
            new = db.execute("SELECT version FROM entries WHERE layer = 'workspace' AND workspace_id = ? AND id = ?",
                             (project_id, new_id)).fetchone()
            if old is None or new is None:
                raise KeyError("Decision target is missing or ambiguous in this workspace")
            if old["version"] != expected_old_version or new["version"] != expected_new_version:
                raise MemoryConflictError("Memory entries changed since they were reviewed")
            if db.execute("SELECT 1 FROM decision_relations WHERE project_id = ? AND entry_id = ? "
                          "AND relation_type IN ('superseded', 'rejected')", (project_id, old_id)).fetchone():
                raise MemoryConflictError("Decision is already inactive")
            if db.execute("SELECT 1 FROM decision_relations WHERE project_id = ? AND entry_id = ? "
                          "AND relation_type = 'rejected'", (project_id, new_id)).fetchone():
                raise MemoryConflictError("A rejected decision cannot supersede another decision")
            # Relations point from the newer decision to its predecessor for cycle checks.
            seen = set()
            frontier = [old_id]
            while frontier:
                current = frontier.pop()
                if current == new_id:
                    raise ValueError("Decision supersession would create a cycle")
                if current in seen:
                    continue
                seen.add(current)
                frontier.extend(row[0] for row in db.execute(
                    "SELECT entry_id FROM decision_relations WHERE project_id = ? "
                    "AND relation_type = 'superseded' AND target_id = ?", (project_id, current),
                ))
            relation = {"relation_id": uuid4().hex, "project_id": project_id, "entry_id": old_id,
                        "relation_type": "superseded", "target_id": new_id, "entry_version": old["version"],
                        "entry_value": old["value"],
                        "rationale": rationale, "source": source, "scope": scope or project_id,
                        "created_at": utc_now_iso()}
            db.execute("INSERT INTO decision_relations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       tuple(relation.values()))
            return relation

    def reject(self, project_id: str, entry_id: str, rationale: str, *, expected_version: str,
               source: str = "owner", scope: str | None = None) -> dict:
        """Mark a decision rejected without deleting its text or provenance."""
        if not rationale.strip() or not source.strip():
            raise ValueError("Decision rationale and source are required")
        with self._database(write=True) as db:
            db.execute(_RELATION_SCHEMA)
            entry = db.execute("SELECT version, value FROM entries WHERE layer = 'workspace' AND workspace_id = ? AND id = ?",
                               (project_id, entry_id)).fetchone()
            if entry is None:
                raise KeyError("Decision target is missing or ambiguous in this workspace")
            if entry["version"] != expected_version:
                raise MemoryConflictError("Memory entry changed since it was reviewed")
            if db.execute("SELECT 1 FROM decision_relations WHERE project_id = ? AND entry_id = ?",
                          (project_id, entry_id)).fetchone():
                raise MemoryConflictError("Decision already has a lifecycle action")
            relation = {"relation_id": uuid4().hex, "project_id": project_id, "entry_id": entry_id,
                        "relation_type": "rejected", "target_id": None, "entry_version": entry["version"],
                        "entry_value": entry["value"],
                        "rationale": rationale, "source": source, "scope": scope or project_id,
                        "created_at": utc_now_iso()}
            db.execute("INSERT INTO decision_relations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       tuple(relation.values()))
            return relation

    def set(self, layer: str, workspace_id: str, entry_id: str, value: str,
            *, expected_version: str | None) -> dict:
        version = uuid4().hex
        with self._database(write=True) as db:
            scope = (layer, workspace_id, entry_id)
            previous = None
            if layer == "workspace" and expected_version is not None:
                previous = db.execute(
                    "SELECT version, value FROM entries WHERE layer = ? AND workspace_id = ? AND id = ?", scope,
                ).fetchone()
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
            if layer == "workspace":
                record_revision(db, workspace_id, entry_id, version, previous)
            if expected_version is None and layer == "workspace" and db.execute(
                "SELECT 1 FROM sqlite_schema WHERE name = 'decision_relations' AND type = 'table'"
            ).fetchone():
                # Clear any orphaned relations left behind by an earlier delete before recreating this ID.
                db.execute(
                    "DELETE FROM decision_relations WHERE project_id = ? AND entry_id = ?",
                    (workspace_id, entry_id),
                )
            if layer == "workspace" and not self._initialize_conflicts(db, workspace_id):
                entry = {"id": entry_id, "value": value, "version": version}
                others = ((other, _describe_claim(other)) for other in self._workspace_entries(db, workspace_id)
                          if other["id"] != entry_id)
                for other, reason in _ranked_conflicts(_describe_claim(entry), others):
                    self._queue_conflict(db, workspace_id, entry, other, reason)
                self._prune_conflicts(db, workspace_id)
        return {"id": entry_id, "value": value, "version": version}

    def delete(self, layer: str, workspace_id: str, entry_id: str) -> bool:
        with self._database(write=True) as db:
            result = db.execute(
                "DELETE FROM entries WHERE layer = ? AND workspace_id = ? AND id = ?",
                (layer, workspace_id, entry_id),
            )
            if layer == "workspace" and result.rowcount == 1:
                clear_revisions(db, workspace_id, entry_id)
                if db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'decision_relations' AND type = 'table'").fetchone():
                    db.execute(
                        "DELETE FROM decision_relations WHERE project_id = ? AND entry_id = ?",
                        (workspace_id, entry_id),
                    )
            return result.rowcount == 1

    @classmethod
    def _workspace_entries(cls, db: sqlite3.Connection, project_id: str) -> list[dict]:
        suppressed = cls._conflict_suppressed_ids(db, project_id)
        rows = db.execute(
            "SELECT id, value, version FROM entries WHERE layer = 'workspace' AND workspace_id = ? ORDER BY id",
            (project_id,),
        )
        return [dict(row) for row in rows if row["id"] not in suppressed]

    @staticmethod
    def _queue_conflict(db: sqlite3.Connection, project_id: str, first: dict, second: dict,
                        reason: str, conflict_id: str | None = None) -> None:
        left, right = sorted((first, second), key=lambda entry: entry["id"])
        db.execute(
            "INSERT INTO memory_conflicts (conflict_id, project_id, left_id, left_version, right_id, "
            "right_version, reason, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (project_id, left_id, left_version, right_id, right_version) DO NOTHING",
            (conflict_id or f"mc-{uuid4().hex}", project_id, left["id"], left["version"], right["id"], right["version"],
             reason, utc_now_iso()),
        )

    @staticmethod
    def _prune_conflicts(db: sqlite3.Connection, project_id: str) -> None:
        pending, reviewed = db.execute(
            """
            SELECT COUNT(CASE WHEN status = 'pending' THEN 1 END),
                   COUNT(CASE WHEN status IN ('resolved', 'dismissed') THEN 1 END)
            FROM memory_conflicts WHERE project_id = ?
            """,
            (project_id,),
        ).fetchone()
        if pending > MAX_PENDING_CONFLICTS_PER_PROJECT:
            db.execute(
                """
                DELETE FROM memory_conflicts WHERE project_id = ? AND rowid IN (
                    SELECT c.rowid FROM memory_conflicts c
                    LEFT JOIN entries l ON l.layer = 'workspace' AND l.workspace_id = c.project_id
                        AND l.id = c.left_id AND l.version = c.left_version
                    LEFT JOIN entries r ON r.layer = 'workspace' AND r.workspace_id = c.project_id
                        AND r.id = c.right_id AND r.version = c.right_version
                    WHERE c.project_id = ? AND c.status = 'pending'
                    ORDER BY (l.version IS NULL OR r.version IS NULL) DESC, c.rowid ASC
                    LIMIT ?
                )
                """,
                (project_id, project_id, pending - MAX_PENDING_CONFLICTS_PER_PROJECT),
            )
        if reviewed > MAX_REVIEWED_CONFLICT_HISTORY_PER_PROJECT:
            db.execute(
                """
                DELETE FROM memory_conflicts WHERE project_id = ? AND rowid IN (
                    SELECT c.rowid FROM memory_conflicts c
                    WHERE c.project_id = ? AND c.status IN ('resolved', 'dismissed')
                      AND NOT (c.status = 'resolved' AND (
                          (c.action IS 'keep_left' AND EXISTS (
                              SELECT 1 FROM entries e WHERE e.layer = 'workspace'
                                  AND e.workspace_id = c.project_id AND e.id = c.right_id
                                  AND e.version = c.right_version
                          )) OR (c.action IS 'keep_right' AND EXISTS (
                              SELECT 1 FROM entries e WHERE e.layer = 'workspace'
                                  AND e.workspace_id = c.project_id AND e.id = c.left_id
                                  AND e.version = c.left_version
                          ))
                      ))
                    ORDER BY c.rowid ASC
                    LIMIT ?
                )
                """,
                (project_id, project_id, reviewed - MAX_REVIEWED_CONFLICT_HISTORY_PER_PROJECT),
            )

    @staticmethod
    def _conflicts_initialized(db: sqlite3.Connection, project_id: str) -> bool:
        return bool(db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'memory_conflict_scans'").fetchone()
                    and db.execute("SELECT 1 FROM memory_conflict_scans WHERE project_id = ?",
                                   (project_id,)).fetchone())

    def _initialize_conflicts(self, db: sqlite3.Connection, project_id: str) -> bool:
        """Scan legacy entries once per workspace, while holding the write transaction."""
        if self._conflicts_initialized(db, project_id):
            return False
        db.execute(_CONFLICT_SCHEMA)
        db.execute(_SCAN_SCHEMA)
        for item in self._legacy_conflicts(db, project_id):
            self._queue_conflict(db, project_id, item["left"], item["right"], item["reason"], item["conflict_id"])
        self._prune_conflicts(db, project_id)
        db.execute("INSERT INTO memory_conflict_scans VALUES (?)", (project_id,))
        return True

    def _legacy_conflicts(self, db: sqlite3.Connection, project_id: str) -> Iterator[dict]:
        claims = [(entry, _describe_claim(entry)) for entry in self._workspace_entries(db, project_id)]
        selected = []
        # Work backward to keep the newest pairs, as pending pruning would, and
        # stop comparing pairs once the project queue is full.
        for index in range(len(claims) - 1, 0, -1):
            remaining = MAX_PENDING_CONFLICTS_PER_PROJECT - len(selected)
            if remaining <= 0:
                break
            right, claim = claims[index]
            candidates = _ranked_conflicts(claim, claims[:index])
            selected.extend((left, right, reason) for left, reason in reversed(candidates[:remaining]))
        for left, right, reason in reversed(selected):
            # A read-only legacy projection and its first persisted scan must agree on IDs.
            identity = json.dumps([project_id, left["id"], left["version"], right["id"], right["version"]])
            yield {"left": left, "right": right, "reason": reason,
                   "conflict_id": f"mc-{uuid5(NAMESPACE_URL, identity).hex}"}

    def list_conflicts(self, project_id: str, *, status: str = "pending") -> list[dict]:
        if status not in MEMORY_CONFLICT_STATUSES:
            raise ValueError("Unknown memory conflict status")
        with self._database() as db:
            if db is None:
                return []
            if self._conflicts_initialized(db, project_id):
                return self._read_conflicts(db, project_id, status)
            if status not in ("pending", "all"):
                return []
            return [{"conflict_id": item["conflict_id"], "project_id": project_id,
                     "left_id": item["left"]["id"], "left_version": item["left"]["version"],
                     "right_id": item["right"]["id"], "right_version": item["right"]["version"],
                     "reason": item["reason"], "status": "pending", "created_at": None, "action": None,
                     "reviewed_by": None, "reviewed_at": None, "stale": False}
                    for item in self._legacy_conflicts(db, project_id)]

    @staticmethod
    def _read_conflicts(db: sqlite3.Connection, project_id: str, status: str) -> list[dict]:
        return [{**dict(row), "stale": bool(row["stale"])} for row in db.execute(
            """
            SELECT c.*, (c.status = 'pending' AND (l.version IS NULL OR r.version IS NULL)) AS stale
            FROM memory_conflicts c
            LEFT JOIN entries l ON l.layer = 'workspace' AND l.workspace_id = c.project_id
                AND l.id = c.left_id AND l.version = c.left_version
            LEFT JOIN entries r ON r.layer = 'workspace' AND r.workspace_id = c.project_id
                AND r.id = c.right_id AND r.version = c.right_version
            WHERE c.project_id = ? AND (? = 'all' OR c.status = ?)
            ORDER BY c.rowid
            """, (project_id, status, status),
        )]

    def resolve_conflict(self, project_id: str, conflict_id: str, action: str) -> dict:
        if action not in MEMORY_REVIEW_ACTIONS:
            raise ValueError("Unknown memory conflict review action")
        with self._database(write=True) as db:
            self._initialize_conflicts(db, project_id)
            row = db.execute(
                "SELECT * FROM memory_conflicts WHERE project_id = ? AND conflict_id = ?",
                (project_id, conflict_id),
            ).fetchone()
            if row is None:
                raise KeyError("Memory conflict not found in this workspace")
            if row["status"] != "pending":
                raise MemoryConflictError("Memory conflict has already been reviewed")
            if action in ("keep_left", "keep_right"):
                self._validate_kept_entries(db, project_id, row)
                kept_id = row["left_id"] if action == "keep_left" else row["right_id"]
                if kept_id in self._conflict_suppressed_ids(db, project_id):
                    raise MemoryConflictError("Cannot keep an entry that was already resolved out of active memory")
            status = "dismissed" if action == "dismiss" else "resolved"
            reviewed_at = utc_now_iso()
            db.execute(
                "UPDATE memory_conflicts SET status = ?, action = ?, reviewed_by = 'owner', reviewed_at = ? "
                "WHERE project_id = ? AND conflict_id = ?",
                (status, action, reviewed_at, project_id, conflict_id),
            )
            self._prune_conflicts(db, project_id)
            return {**dict(row), "status": status, "action": action, "reviewed_by": "owner",
                    "reviewed_at": reviewed_at, "stale": False}

    @staticmethod
    def _validate_kept_entries(db: sqlite3.Connection, project_id: str, row: sqlite3.Row) -> None:
        for side in ("left", "right"):
            current = db.execute(
                "SELECT version FROM entries WHERE layer = 'workspace' AND workspace_id = ? AND id = ?",
                (project_id, row[f"{side}_id"]),
            ).fetchone()
            if current is None or current["version"] != row[f"{side}_version"]:
                raise MemoryConflictError("Memory entries changed since this conflict was queued")
