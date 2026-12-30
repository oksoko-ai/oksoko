"""Owner note revisions and read-only projections of live project memory."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone

from oksoko.models import utc_now_iso
from oksoko.security import sanitize_persisted_text

# Keep the five-column entries table compatible with older writers. Only
# replaced workspace values are copied. Personal entries have no revision log.
_REVISIONS = """
CREATE TABLE IF NOT EXISTS workspace_revisions (
    sequence INTEGER PRIMARY KEY,
    project_id TEXT NOT NULL,
    entry_id TEXT NOT NULL,
    version TEXT NOT NULL,
    written_at TEXT,
    previous_value TEXT,
    UNIQUE (project_id, entry_id, version)
)
"""
REFERENCE_PREFIX = "Rationale source (owner memory, content not copied): "
STALE_DAYS = 90
MAX_SYNC_ENTRIES = 128
MAX_SYNC_BYTES = 1_048_576
MAX_ENTRY_BYTES = 262_144


def has_table(db: sqlite3.Connection, name: str) -> bool:
    return bool(db.execute("SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?", (name,)).fetchone())


def record_revision(db: sqlite3.Connection, project: str, entry: str, version: str,
                    previous: sqlite3.Row | None) -> None:
    """Run inside the same transaction as a successful compare-and-swap."""
    db.execute(_REVISIONS)
    # Older five-column writers also fire this trigger when deleting an
    # entry. Recreating the ID must never expose a previous lifetime.
    db.execute("""CREATE TRIGGER IF NOT EXISTS erase_workspace_revisions
                  AFTER DELETE ON entries WHEN OLD.layer = 'workspace'
                  BEGIN
                      DELETE FROM workspace_revisions
                      WHERE project_id = OLD.workspace_id AND entry_id = OLD.id;
                  END""")
    if previous is None:
        # An older writer may have deleted and recreated this ID.
        clear_revisions(db, project, entry)
    else:
        db.execute(
            """INSERT INTO workspace_revisions(project_id, entry_id, version, previous_value)
               VALUES (?, ?, ?, ?) ON CONFLICT(project_id, entry_id, version)
               DO UPDATE SET previous_value = excluded.previous_value""",
            (project, entry, previous["version"], previous["value"]),
        )
    db.execute(
        "INSERT INTO workspace_revisions(project_id, entry_id, version, written_at) VALUES (?, ?, ?, ?)",
        (project, entry, version, utc_now_iso()),
    )


def clear_revisions(db: sqlite3.Connection, project: str, entry: str) -> None:
    if has_table(db, "workspace_revisions"):
        db.execute("DELETE FROM workspace_revisions WHERE project_id = ? AND entry_id = ?", (project, entry))


def priority_kind(entry_id: str) -> str:
    """Owner labels follow the existing decision:<topic> convention."""
    folded = entry_id.replace("\u0130", "i").casefold().replace("i\u0307", "i")
    tag = re.split(r"[:_.\- ]", folded, maxsplit=1)[0]
    if tag in {"pin", "pinned", "sabit", "sabitlenmiş"}:
        return "pinned"
    if tag in {"decision", "approved", "karar", "onaylı"}:
        return "decision"
    if tag in {"risk", "critical", "kritik", "blocker", "engel"}:
        return "risk"
    if tag in {"open", "todo", "pending", "next", "açık", "bekleyen", "yapılacak"}:
        return "open"
    return "note"


def _live_workspace_filter(db: sqlite3.Connection) -> str:
    """Share project scoping and revocation rules across values and references."""
    conditions = ["e.layer = 'workspace'", "e.workspace_id = ?"]
    if has_table(db, "decision_relations"):
        conditions.append("""NOT EXISTS (SELECT 1 FROM decision_relations r
            WHERE r.project_id = e.workspace_id AND r.entry_id = e.id)""")
    if has_table(db, "memory_conflicts"):
        conditions.append("""NOT EXISTS (SELECT 1 FROM memory_conflicts c
            WHERE c.project_id = e.workspace_id AND c.status = 'resolved' AND
            ((c.action = 'keep_left' AND c.right_id = e.id AND c.right_version = e.version)
            OR (c.action = 'keep_right' AND c.left_id = e.id AND c.left_version = e.version)))""")
    return " AND ".join(conditions)


def current_versions(db: sqlite3.Connection, project: str) -> Iterable[dict]:
    """Stream live identities without loading any workspace values or revision history."""
    query = f"SELECT e.id, e.version FROM entries e WHERE {_live_workspace_filter(db)}"
    for row in db.execute(query, (project,)):
        yield dict(row)


def current_entries(db: sqlite3.Connection, project: str, *, bounded: bool = False,
                    include_stale: bool = True) -> tuple[list[dict], bool]:
    """Read metadata and values in one snapshot, excluding revoked rows before ranking.

    The bounded MCP modes cap both metadata and payloads. Never redact an arbitrary
    prefix of a large value, which could break a credential across the cut.
    """
    joins, conditions = "", _live_workspace_filter(db)
    if has_table(db, "workspace_revisions"):
        joins = """LEFT JOIN workspace_revisions v ON v.project_id = e.workspace_id
                   AND v.entry_id = e.id AND v.version = e.version"""
        written, sequence = "v.written_at", "v.sequence"
    else:
        written, sequence = "NULL", "NULL"
    db.create_function("memory_kind", 1, priority_kind)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=STALE_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if not include_stale:
        conditions += " AND (kind <> 'note' OR NOT stale)"
    # Reserve one place per priority category before applying either budget.
    # Use rowid only to break ties between undated legacy entries.
    query = f"""
        SELECT e.id, e.version, memory_kind(e.id) AS kind, length(CAST(e.value AS BLOB)) AS size,
               COALESCE({written} < ?, 0) AS stale, COALESCE({sequence}, 0) AS revision
        FROM entries e {joins}
        WHERE {conditions}
        ORDER BY kind = 'note',
                 ROW_NUMBER() OVER (PARTITION BY memory_kind(e.id)
                                    ORDER BY COALESCE({sequence}, 0) DESC, e.rowid DESC) > 1,
                 kind <> 'pinned', stale, revision DESC, e.rowid DESC
    """
    if bounded:
        query += " LIMIT ?"
    rows = db.execute(query, (cutoff, project, MAX_SYNC_ENTRIES + 1) if bounded else (cutoff, project))
    entries, size, omitted = [], 0, False
    for index, row in enumerate(rows):
        if bounded and index == MAX_SYNC_ENTRIES:
            omitted = True
            break
        if bounded and (row["size"] > MAX_ENTRY_BYTES or size + row["size"] > MAX_SYNC_BYTES):
            omitted = True
            continue
        size += row["size"]
        value = db.execute(
            "SELECT value FROM entries WHERE layer = 'workspace' AND workspace_id = ? AND id = ?",
            (project, row["id"]),
        ).fetchone()[0]
        entries.append({"id": row["id"], "value": value, "version": row["version"],
                        "kind": row["kind"], "stale": bool(row["stale"])})
    return entries, omitted


_MORE_SUFFIX = re.compile(r", \+\d+ more$")


def live_decisions(decisions: list[str], entries: Iterable[dict]) -> list[str]:
    """Resolve generated references only against currently visible versions."""
    bodies = {
        item: item[len(REFERENCE_PREFIX):]
        for item in decisions if item.startswith(REFERENCE_PREFIX)
    }
    if not bodies:
        return decisions
    # Keep only matches for this checkpoint, even on an unbounded metadata scan.
    body_values = tuple(bodies.values())
    allowed: set[str] = set()
    for entry in entries:
        if "version" not in entry or priority_kind(entry["id"]) != "decision":
            continue
        ref = f"workspace:{sanitize_persisted_text(entry['id'], 64)} (version {entry['version'][:12]})"
        if any(ref in body for body in body_values):
            allowed.add(ref)
    ordered_allowed = sorted(allowed, key=len, reverse=True)
    result = []
    for item in decisions:
        body = bodies.get(item)
        if body is None:
            result.append(item)
            continue
        matched_spans: list[tuple[int, int, str]] = []
        occupied: list[tuple[int, int]] = []
        for ref in ordered_allowed:
            start = 0
            while (idx := body.find(ref, start)) != -1:
                end = idx + len(ref)
                start = end
                left_ok = idx == 0 or body[idx - 2:idx] == ", "
                right_ok = (
                    end == len(body)
                    or body.startswith(", workspace:", end)
                    or bool(_MORE_SUFFIX.fullmatch(body[end:]))
                )
                if not (left_ok and right_ok):
                    continue
                if any(not (end <= os_ or idx >= oe_) for os_, oe_ in occupied):
                    continue
                occupied.append((idx, end))
                matched_spans.append((idx, end, ref))
        matched_spans.sort(key=lambda span: span[0])
        current = [ref for _, _, ref in matched_spans]
        result.append(REFERENCE_PREFIX + ", ".join(current) if current else "No rationale recorded")
    return result
