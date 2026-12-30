"""Connection-local, advisory memory reads. No persisted cursors or text cache."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from collections import OrderedDict, defaultdict, deque
from collections.abc import Callable, Iterable
from contextlib import closing, nullcontext
from dataclasses import asdict, dataclass, replace
from itertools import zip_longest
from pathlib import Path
from typing import TYPE_CHECKING

from oksoko.memory import without_managed_blocks
from oksoko.memory_layers import redact_memory_entries, search_workspace_memory
from oksoko.memory_projection import REFERENCE_PREFIX, live_decisions
from oksoko.models import CheckpointRecord, ProjectRecord, WorkspaceType
from oksoko.security import SecurityError, redact_data, redact_secrets

if TYPE_CHECKING:
    from oksoko.core import OksokoEngine

MAX_PROJECTS = 8
MAX_ITEMS = 24
EXCERPT_CHARS = 320
AUTO_FULL_MAX_CHARS = 1024
MAX_EDIT_CHARS = 512
MAX_SECTION_CHARS = 32_768
BLOCK = 64
TTL_SECONDS = 1800
_FIELDS = ("next_step", "open_issues", "pending_items", "decisions", "summary",
           "failed_attempts", "test_evidence", "completed_items")
_IMPORTANT = re.compile(
    r"^[ \t#*>+-]*(?:(?P<task>\[ \])|\[?(?:"
    r"(?P<pin>pinned|pin|sabit|sabitlenmiş)|(?P<risk>critical|risk|blocker|kritik|engel)|"
    r"(?P<approved>approved|onaylı|onaylanan)|(?P<decision>decision|karar)|"
    r"(?P<open>todo|open|pending|next|bekleyen|açık|yapılacak)"
    r")\b)[^\r\n]*", re.IGNORECASE | re.MULTILINE,
)


def _excerpt(text: str) -> str:
    if len(text) <= EXCERPT_CHARS:
        return text
    # Bound each history even when every line is marked. Keep the most recent
    # approval separate from later decisions that may still be proposals.
    groups = defaultdict(lambda: deque(maxlen=EXCERPT_CHARS))
    for match in _IMPORTANT.finditer(text):
        groups[match.lastgroup].append((match.start(), match.group()))
    if not groups:
        return text[:EXCERPT_CHARS - 1] + "…"

    # Reserve space for the current approval and multiple lines of each
    # safety/work category even when the priorities alone exceed the budget.
    approvals = groups.pop("approved", deque())
    drafts = groups.pop("decision", deque())
    current = [approvals.pop()] if approvals else []
    for group in groups.values():
        current.append(group.pop())
        if group:
            current.append(group.pop())

    # Fit short lines first so long ones can share all the space left over.
    # Charge one newline per line, with a credit for the final newline.
    remaining = EXCERPT_CHARS + 1
    parts = {}

    def add(start: int, line: str, width: int) -> None:
        nonlocal remaining
        parts[start] = line if len(line) <= width else line[:width - 1] + "…"
        remaining -= len(parts[start]) + 1

    def add_whole_lines(histories: Iterable[deque[tuple[int, str]]]) -> None:
        for batch in zip_longest(*(reversed(group) for group in histories)):
            if remaining < 2:
                break
            for entry in batch:
                if entry and len(entry[1]) + 1 <= remaining:
                    add(*entry, len(entry[1]))

    current.sort(key=lambda entry: len(entry[1]))
    for index, entry in enumerate(current):
        add(*entry, remaining // (len(current) - index) - 1)

    # Every additional pin, risk or open task that fits precedes the latest
    # unapproved decision. Only older approvals and drafts rank below it.
    add_whole_lines(groups.values())
    if drafts and remaining >= 2:
        add(*drafts.pop(), remaining - 1)
    add_whole_lines((approvals, drafts))
    return "\n".join(parts[start] for start in sorted(parts))


@dataclass(frozen=True)
class _Fingerprint:
    version: str
    length: int
    prefix: bytes
    suffix: bytes


@dataclass
class _Baseline:
    scope: bytes
    cursor: str
    seen: float
    versions: dict[str, _Fingerprint]
    checkpoint: str | None
    overflow: bytes
    baseline_mode: str = "summary"
    full_digest: bytes | None = None


def _matching_blocks(old: bytes, new: bytes) -> int:
    for offset in range(0, min(len(old), len(new)), 16):
        if old[offset:offset + 16] != new[offset:offset + 16]:
            return offset // 16
    return min(len(old), len(new)) // 16


def _edit(previous: _Fingerprint, current: _Fingerprint, text: str) -> dict | None:
    """A reversible single splice, computed only from hashes and current text."""
    if not previous.prefix or not current.prefix:
        return None
    start = BLOCK * _matching_blocks(previous.prefix, current.prefix)
    tail = min(BLOCK * _matching_blocks(previous.suffix, current.suffix),
               min(previous.length, current.length) - start)
    end = current.length - tail
    if end - start > MAX_EDIT_CHARS:
        return None
    return {"base_version": previous.version, "start": start,
            "delete": previous.length - start - tail, "insert": text[start:end]}


def _full(project: ProjectRecord, checkpoint: CheckpointRecord | None, text: str) -> dict:
    """Keep legacy full-read keys and hash semantics, including non-development projects."""
    if project.workspace_type != WorkspaceType.DEVELOPMENT:
        return {"project_id": project.project_id, "sha256": hashlib.sha256(b"").hexdigest(),
                "devam_md": "", "checkpoint": redact_data(asdict(checkpoint)) if checkpoint else None}
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return {"project_id": project.project_id, "sha256": sha, "devam_md": redact_secrets(text)}


def _checkpoint_sections(checkpoint: CheckpointRecord) -> tuple[dict, bool]:
    """Limit even a long collection of individually valid checkpoint items."""
    fields, incomplete = {}, False
    for field in _FIELDS:
        value = getattr(checkpoint, field)
        if isinstance(value, str):
            fields[field] = redact_secrets(value)[:MAX_SECTION_CHARS]
            incomplete |= len(value) > MAX_SECTION_CHARS
            continue
        items, remaining = [], MAX_SECTION_CHARS
        for item in value:
            if len(item) + 1 > remaining:
                incomplete = True
                break
            items.append(item)
            remaining -= len(item) + 1
        fields[field] = items
    return fields, incomplete


def _sources(entries: list[dict], sections: dict, notes: str) -> list[dict]:
    sources = []
    for field, value in sections.items():
        if value:
            text = value if isinstance(value, str) else "\n".join(value)
            sources.append({"source": f"checkpoint:{field}", "text": redact_secrets(text)})
    if notes:
        sources.append({"source": "devam.md", "text": redact_secrets(notes)})
    for raw in entries:
        entry, = redact_memory_entries([raw])
        kind = entry["kind"]
        item = {"source": f"workspace:{entry['id']}", "identity": raw["id"], "text": entry["value"],
                "kind": kind, "stale": entry["stale"], "revision": entry["version"]}
        sources.append(item)
    return sources


def _file_stamp(path: Path) -> tuple[int, ...] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _data_version(db: sqlite3.Connection | None) -> int | None:
    if db is None:
        return None
    # Exhaust the statement so the next sample sees commits even in WAL mode.
    return db.execute("PRAGMA data_version").fetchall()[0][0]


@dataclass
class MemoryRead:
    """Only validation and cursor publication survive response construction."""

    verify: Callable[[Callable[[], None]], None] | None = None
    commit: Callable[[], None] | None = None


class MemorySync:
    """One instance per initialized stdio connection, dispatched serially by MCP."""

    def __init__(self) -> None:
        self._key = secrets.token_bytes(32)
        self._projects: OrderedDict[str, _Baseline] = OrderedDict()

    def _digest(self, text: str) -> bytes:
        return hashlib.blake2b(text.encode(), key=self._key, digest_size=16).digest()

    def _fingerprint(self, text: str, version: str) -> _Fingerprint:
        if len(text) <= EXCERPT_CHARS:
            return _Fingerprint(version, len(text), b"", b"")
        # Align independently from both ends so a single insertion near the
        # start does not invalidate every subsequent block. Never cache bytes
        # from the actual source, its name, or a removed slice.
        offsets = range(0, len(text) - BLOCK + 1, BLOCK)
        prefix = b"".join(self._digest(text[i:i + BLOCK]) for i in offsets)
        suffix = b"".join(self._digest(text[len(text) - i - BLOCK:len(text) - i]) for i in offsets)
        return _Fingerprint(version, len(text), prefix, suffix)

    @staticmethod
    def _snapshot(engine: OksokoEngine, project_id: str, mode: str, allow_entries: bool,
                  include_stale: bool) -> tuple[CheckpointRecord | None, list[dict], bool, bool]:
        checkpoint = engine.store.get_latest_checkpoint(project_id)
        entries, incomplete = [], False
        linked = checkpoint and any(item.startswith(REFERENCE_PREFIX) for item in checkpoint.decisions)
        if allow_entries and mode != "full":
            entries, incomplete = engine._private_memory.sync_entries(project_id, include_stale=include_stale)
        if linked:
            decisions = (engine._private_memory.resolve_decisions(project_id, checkpoint.decisions)
                         if mode == "full" and allow_entries else live_decisions(checkpoint.decisions, entries))
            checkpoint = replace(checkpoint, decisions=decisions)
        return checkpoint, entries, incomplete, allow_entries and (mode != "full" or bool(linked))

    def read(self, engine: OksokoEngine, project: ProjectRecord, args: dict, *,
             connection: tuple, allow_entries: bool, pending: MemoryRead) -> dict:
        project_id = project.project_id
        mode = args.get("mode", "full")
        root = Path(project.canonical_path)
        if engine.paths.is_conversation_workspace(root):
            raise SecurityError("Internal conversation workspaces are private to the conversation service")
        include_stale = args.get("include_stale", False)

        def snapshot():
            checkpoint, entries, incomplete, uses_private = self._snapshot(
                engine, project_id, mode, allow_entries, include_stale,
            )
            notes = ""
            raw_notes = ""
            if project.workspace_type == WorkspaceType.DEVELOPMENT:
                if mode == "full":
                    notes, _ = engine.memory.read_committed(root, checkpoint)
                else:
                    raw_notes = engine.memory.read_notes(root)
                    incomplete |= raw_notes.endswith("\n...[devam.md truncated by Oksoko]")
                    notes = without_managed_blocks(raw_notes)
                    if not notes.strip():
                        notes = ""
            return checkpoint, entries, incomplete, notes, raw_notes, uses_private

        def fingerprint(checkpoint, entries, incomplete, notes, raw_notes, uses_private):
            data = [asdict(checkpoint) if checkpoint else None, entries, incomplete, uses_private]
            note_payload = raw_notes if mode == "auto" else notes
            return self._digest(json.dumps(data, sort_keys=True)), self._digest(note_payload)

        # Render from the same bounded view we fingerprint. Only digests survive the read.
        checkpoint, entries, incomplete, notes, raw_notes, watch_entries = snapshot()
        expected = fingerprint(checkpoint, entries, incomplete, notes, raw_notes, watch_entries)

        state_path = engine.store.db_path
        paths = [state_path]
        # Immutable state readers cannot observe a newly created WAL through
        # data_version. Windows may use immutable reads on checkpointed state.
        wal = state_path.with_name(state_path.name + "-wal")
        if engine.store._immutable or (os.name == "nt" and engine.store._read_only):
            paths.append(wal)
        if watch_entries:
            paths.append(engine._private_memory.path)
        if project.workspace_type == WorkspaceType.DEVELOPMENT:
            paths.append(root / "devam.md")

        def verify(authorize: Callable[[], None]) -> None:
            # Pin connections, never transactions or writer locks, across notes I/O.
            # data_version is comparable only on the same live connection. File
            # stamps also cover replacement and creation of an absent memory DB.
            stamps = {path: _file_stamp(path) for path in paths}
            if stamps[state_path] is None or (engine.store._immutable and stamps[wal] is not None):
                raise SecurityError("Cannot verify live project state")
            watcher = engine._private_memory.watch_changes() if watch_entries else nullcontext()
            with closing(engine.store._connect(busy_timeout_ms=250)) as state, watcher as private:
                versions = _data_version(state), _data_version(private)
                if fingerprint(*snapshot()) != expected:
                    raise SecurityError("Project memory changed during read")
                # Linearize at the final admission and connection scope check.
                # Both version intervals must span that point. Later commits
                # can follow this read, including while the output pipe blocks.
                authorize()
                if (versions != (_data_version(state), _data_version(private))
                        or any(_file_stamp(path) != stamp for path, stamp in stamps.items())):
                    raise SecurityError("Project memory changed during read")

        pending.verify = verify
        if mode == "full":
            return _full(project, checkpoint, notes)
        sections = {}
        if checkpoint:
            sections, clipped = _checkpoint_sections(checkpoint)
            incomplete |= clipped
        if mode == "search":
            workspace = entries.copy()
            if notes:
                workspace.append({"id": "devam.md", "value": notes})
            if checkpoint:
                workspace.append({"id": f"checkpoint:{checkpoint.checkpoint_id}", "checkpoint": sections})
            hits = search_workspace_memory(project_id, {"workspace": workspace}, args["query"])
            return {"mode": "search", "project_id": project_id, "results": hits[:MAX_ITEMS],
                    "truncated": incomplete or len(hits) > MAX_ITEMS or any(
                        hit["snippet"].startswith("…") or hit["snippet"].endswith("…") for hit in hits[:MAX_ITEMS]
                    )}

        full_payload: dict | None = None
        if mode == "auto" and not entries and not incomplete:
            if project.workspace_type == WorkspaceType.DEVELOPMENT:
                committed_notes, _ = engine.memory.merge_committed(raw_notes, checkpoint)
                candidate = _full(project, checkpoint, committed_notes)
                if len(candidate["devam_md"]) <= AUTO_FULL_MAX_CHARS:
                    full_payload = candidate
            else:
                candidate = _full(project, checkpoint, "")
                cp_size = (
                    len(json.dumps(candidate["checkpoint"], ensure_ascii=False, separators=(",", ":")))
                    if candidate["checkpoint"] is not None else 0
                )
                if cp_size <= AUTO_FULL_MAX_CHARS:
                    full_payload = candidate

        # Scope is derived from trusted host state, never from a claimed
        # owner, provider, or session in a tool argument or in the cursor.
        lease = engine.store.get_lease(project_id)
        scope = self._digest(json.dumps([
            os.getpid(), os.geteuid() if hasattr(os, "geteuid") else None,
            str(engine.paths.data_dir), connection, project_id, str(root),
            engine.store.project_directory_identity(root), project.workspace_type.value,
            project.allowed_providers, project.updated_at, allow_entries, include_stale,
            [lease.session_id, lease.provider, lease.fencing_token, lease.active] if lease else None,
        ]))
        # Dispatch is serial. Stage the LRU and publish it only after successful delivery.
        projects = self._projects.copy()
        result = self._respond(project_id, scope, args, _sources(entries, sections, notes),
                               checkpoint.checkpoint_id if checkpoint else None, incomplete, projects,
                               full_payload=full_payload)

        def commit() -> None:
            self._projects = projects

        pending.commit = commit
        return result

    def _respond(self, project: str, scope: bytes, args: dict, sources: list[dict],
                 checkpoint: str | None, incomplete: bool, projects: OrderedDict[str, _Baseline],
                 *, full_payload: dict | None = None) -> dict:
        now = time.monotonic()
        old = projects.pop(project, None)
        req_mode = args["mode"]
        delta = req_mode == "delta"
        auto = req_mode == "auto"
        cursor = args.get("cursor", "")
        compacted = bool(args.get("context_compacted"))
        attempt_continue = delta or (auto and bool(cursor))
        reset_requested = delta or compacted or (auto and ("cursor" in args or "context_retained" in args))
        valid = (attempt_continue and args.get("context_retained") is True and not compacted
                 and old is not None and old.scope == scope and now - old.seen <= TTL_SECONDS
                 and secrets.compare_digest(cursor.encode(errors="replace"), old.cursor.encode()))
        items, versions, edits = [], {}, {}
        for source in sources[:MAX_ITEMS]:
            text = source.pop("text")
            revision = source.pop("revision", "")
            identity = source.pop("identity", None)
            key = self._digest(json.dumps([project, identity, source["source"]])).hex()
            version = self._digest(json.dumps([revision, source.get("stale"), text], ensure_ascii=False)).hex()
            before = old.versions.get(key) if valid and old.baseline_mode == "summary" else None
            if before and before.version == version:
                versions[key] = before
            else:
                versions[key] = self._fingerprint(text, version)
                if before and (edit := _edit(before, versions[key], text)):
                    edits[key] = edit
            items.append({**source, "key": key, "version": version,
                          "text": _excerpt(text), "truncated": len(text) > EXCERPT_CHARS})
        omitted = len(sources) - len(items)
        truncated = incomplete or bool(omitted) or any(item["truncated"] for item in items)
        # A missing source may simply be outside the budget. Refuse to
        # infer deletions when the input scan or the visible set changed.
        common = {"project_id": project, "checkpoint_id": checkpoint, "truncated": truncated}
        if incomplete:
            return {**common, "mode": "summary", "reset": reset_requested, "items": items,
                    "omitted": omitted, "source_limit": incomplete}
        overflow = self._digest(json.dumps(sources[MAX_ITEMS:], ensure_ascii=False, sort_keys=True))
        if valid and old.overflow != overflow:
            valid = False
        full_digest = (
            self._digest(json.dumps(full_payload, ensure_ascii=False, sort_keys=True))
            if full_payload is not None else None
        )
        unchanged = (
            valid and old.versions == versions and old.checkpoint == checkpoint
            and (old.baseline_mode != "full" or (full_digest is not None and old.full_digest == full_digest))
        )
        if unchanged:
            projects[project] = replace(old, seen=now)
            return {"mode": "unchanged", "project_id": project, "cursor": old.cursor,
                    "truncated": False if old.baseline_mode == "full" else truncated}

        if auto and full_payload is not None:
            current = _Baseline(scope, secrets.token_hex(32), now, versions, checkpoint, overflow,
                                baseline_mode="full", full_digest=full_digest)
            projects[project] = current
            if len(projects) > MAX_PROJECTS:
                projects.popitem(last=False)
            response = {**full_payload, "mode": "full", "cursor": current.cursor, "truncated": False}
            if (not valid and reset_requested) or (valid and old.baseline_mode != "full"):
                response["reset"] = True
            return response

        if omitted:
            common["omitted"] = omitted
        current = _Baseline(scope, secrets.token_hex(32), now, versions, checkpoint, overflow,
                            baseline_mode="summary", full_digest=None)
        projects[project] = current
        if len(projects) > MAX_PROJECTS:
            projects.popitem(last=False)
        common["cursor"] = current.cursor
        if not valid or old.baseline_mode != "summary":
            return {**common, "mode": "summary",
                    "reset": reset_requested or (valid and old.baseline_mode != "summary"),
                    "items": items}
        added, changed = [], []
        for item in items:
            key = item["key"]
            if key not in old.versions:
                added.append(item)
            elif old.versions[key] != versions[key]:
                if key in edits:
                    item["edit"] = edits[key]
                changed.append(item)
        return {**common, "mode": "delta", "added": added, "changed": changed,
                "deleted": sorted(old.versions.keys() - versions.keys())}
