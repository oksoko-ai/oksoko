"""Authoritative SQLite WAL state store for Oksoko Core.

Enforces single-writer project leases with monotonic fencing tokens, separates
supervisor owner PID/start-id from child execution PID/PGID, enforces fencing on
durable writes, redacts secrets BEFORE JSON serialization, and recovers stale
leases + orphaned sessions/tasks/attempts atomically.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import sqlite3
import stat
import threading
import time
import uuid
from contextlib import AbstractContextManager, ExitStack, closing, contextmanager, nullcontext
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any, Callable, Iterator, Self

from oksoko.client_evidence import action_labels, model_label, model_labels
from oksoko.attempt_spool import RecoveredSpool
from oksoko.campaign_schema import ensure_campaign_schema, has_campaign_schema
from oksoko.git_utils import GitError, active_restore_id, inspect_restore_journals
from oksoko.models import (
    MAX_SQLITE_INTEGER,
    CheckpointRecord,
    ErrorKind,
    LeaseRecord,
    Mode,
    PermissionScope,
    ProjectRecord,
    QuotaSnapshot,
    Role,
    RoutingPolicy,
    SessionRecord,
    TaskPriority,
    TaskRecord,
    TaskStatus,
    VALID_TASK_TRANSITIONS,
    WorkspaceType,
    Availability,
    parse_iso,
    scope_allows,
    utc_now_iso,
    team_recipe,
    team_worker_gate,
    team_worker_key,
    validate_task_timeout,
    validate_worker_limit,
)
from oksoko.auth_profiles import is_agy_provider_name
from oksoko.heartbeat_recovery import HeartbeatInterruption, HeartbeatLoss, clean_checkout_signature
from oksoko.owner_diagnostics import build_owner_termination_diagnostic, validate_owner_termination_diagnostic
from oksoko.platform import (
    PosixPlatformAdapter, ProcessIdentity, UnsafePathError, WindowsPlatform, compare_process_identity, get_platform,
    is_symlink_loop,
)
from oksoko.quota import quota_identity
from oksoko.security import (
    MAX_PERSISTED_TEXT_CHARS, REDACTION_PREFIX, redact_data, redact_secrets, sanitize_persisted_text,
)


class StoreError(Exception):
    """Base error for state store failures."""


# Work that `resume` can still start for its project.
_WAITING_TASK = "t.status IN ('pending', 'paused_quota', 'blocked')"
_RESUMABLE_TASK = f"t.role = 'director' AND t.cancel_requested = 0 AND {_WAITING_TASK}"


def delivery_manifest_digest(payload: object, key: str = "manifest_sha256") -> str | None:
    digest = payload.get(key) if isinstance(payload, dict) else None
    return digest if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) else None


def applied_delivery_digests(payload: object) -> set[str]:
    """Return the validated receipt digests for plain and Include Apply."""
    return {
        digest for key in ("manifest_sha256", "source_manifest_sha256")
        if (digest := delivery_manifest_digest(payload, key)) is not None
    }


class CheckpointedReadBusyError(StoreError):
    """The state database changed or has an active WAL."""


class LeaseConflictError(StoreError):
    """Raised when a second writer attempts to acquire an active project lease."""


class TaskAdmissionError(StoreError):
    """A durable execution recipe conflicts with another task or cannot be verified."""


class EffortBindingError(TaskAdmissionError):
    """An idempotency key already has a different reasoning effort."""


# For an activity that was requested without a directory to compare.
ANY_DIRECTORY = object()


class ProjectIdentityError(StoreError):
    """The requested project cannot be safely identified."""


class ProjectDirectoryChangedError(ProjectIdentityError):
    """An existing directory no longer matches its recorded registration."""


class ProjectApprovalChanged(StoreError):
    """The approved project state no longer matches the registration."""


class CheckpointEvidenceError(StoreError):
    """A staged or cached completion needs review."""


class FencingTokenError(StoreError):
    """Raised when a stale or unauthorized session attempts a privileged write."""


@dataclass(frozen=True)
class QuotaTargets:
    """Registration checks for one probe batch, independent of director registration."""

    policy_lock: Callable[[], AbstractContextManager[None]]
    verify: Callable[[str | None], None]


@dataclass(frozen=True)
class ProjectAdmission:
    """The project grants visible at the start of a bound request."""

    project_id: str
    request_grants: frozenset[tuple[str, str]] | None = field(default=None, kw_only=True)
    directory: tuple[Path, str] | None = field(default=None, kw_only=True)

    @staticmethod
    def _grants(project: ProjectRecord) -> frozenset[tuple[str, str]]:
        return frozenset((name, project.provider_grants.get(name, "")) for name in project.allowed_providers)

    def for_request(self, project: ProjectRecord) -> Self:
        self.verify(project)
        if self.request_grants is not None:
            return self
        return replace(self, request_grants=self._grants(project))

    def allows(self, name: str) -> bool:
        return self.request_grants is None or any(profile == name for profile, _ in self.request_grants)

    def verify(self, project: ProjectRecord, provider: str | None = None, *, target: str | None = None) -> None:
        if (project.project_id != self.project_id
                or (target is not None and target not in project.allowed_providers)
                or (self.request_grants is not None and self.request_grants != self._grants(project))):
            raise FencingTokenError("The project provider scope has changed")


@dataclass(frozen=True)
class DirectorAdmission(ProjectAdmission):
    """A client director's pinned registration and the policy that can revoke it."""

    provider: str
    binding: str
    policy_lock: Callable[[], AbstractContextManager[None]]
    profile_current: Callable[[], bool]
    grant: str = ""
    lease: tuple[str, int] | None = field(default=None, kw_only=True)

    def verify(self, project: ProjectRecord, provider: str | None = None, *, target: str | None = None) -> None:
        super().verify(project, provider, target=target)
        if (self.provider not in project.allowed_providers
                or project.provider_grants.get(self.provider, "") != self.grant
                or provider not in (None, self.provider) or not self.profile_current()):
            raise FencingTokenError("The registered director is no longer authorized")


class TaskCanceledError(StoreError):
    """Task admission stopped after a durable cancellation request."""


class WorkerCapacityFull(StoreError):
    """A worker session or quota pool is at its concurrency limit."""


class InvalidTransitionError(StoreError):
    """Raised on an illegal task state machine transition."""


class ContinuityReplayBlockedError(StoreError):
    """A turn with this idempotency key cannot be submitted again."""


class ContinuityState(StrEnum):
    PREPARED = "prepared"
    SUBMITTING = "submitting"
    ACCEPTED = "accepted"
    OUTCOME_UNKNOWN = "outcome_unknown"
    COMPLETED = "completed"
    FAILED = "failed"
    RECONCILED = "reconciled"


@dataclass(frozen=True)
class ContinuityReceipt:
    receipt_id: str
    state: ContinuityState
    binding_digest: str = field(repr=False)
    account_digest: str | None = field(repr=False)
    thread_id: str | None
    turn_id: str | None
    sequence: int
    updated_at: str


_CONTINUITY_TRANSITIONS = {
    ContinuityState.PREPARED: {ContinuityState.SUBMITTING, ContinuityState.FAILED},
    ContinuityState.SUBMITTING: {ContinuityState.ACCEPTED, ContinuityState.OUTCOME_UNKNOWN},
    ContinuityState.ACCEPTED: {
        ContinuityState.COMPLETED, ContinuityState.FAILED, ContinuityState.OUTCOME_UNKNOWN,
    },
}


def _validate_task_transition(row: sqlite3.Row, new_status: TaskStatus) -> TaskStatus:
    current = TaskStatus(row["status"])
    if new_status != current and new_status not in VALID_TASK_TRANSITIONS[current]:
        raise InvalidTransitionError(
            f"Invalid task transition for {row['task_id']}: {current.value} -> {new_status.value}"
        )
    return current


SCHEMA_VERSION = 9
_RESTORE_TRACKING_COLUMNS = {
    "projects": {
        "pending_restore_id": "TEXT",
        "pending_restore_task_id": "TEXT",
        "pending_restore_manifest_sha256": "TEXT",
    },
    "sessions": {"restore_id": "TEXT", "restore_retired": "INTEGER NOT NULL DEFAULT 0"},
    "events": {"restore_retired": "INTEGER NOT NULL DEFAULT 0"},
}
# A restore session keeps this value in restore_retired until it registers a journal. No file changes before that,
# so one that ends earlier leaves nothing open. 1 means that its journal is retired. 0 is an open or an older restore.
_NO_JOURNAL = 2
_PROJECT_ACTIVITIES_SQL = """
CREATE TABLE IF NOT EXISTS project_activities (
    activity_id TEXT PRIMARY KEY,
    project_id TEXT REFERENCES projects(project_id),
    kind TEXT NOT NULL,
    pid INTEGER NOT NULL,
    process_start_id TEXT
)
"""
SQLITE_BUSY_TIMEOUT_MS = 5000
HEARTBEAT_BUSY_TIMEOUT_MS = 200
# v0.7.5 (FIELD-V073-01): bounded retry of write-transaction acquisition
# (connect + PRAGMA busy_timeout + BEGIN IMMEDIATE) on SQLite contention only.
# The transaction body is never re-run. Total budget when busy_timeout_ms is None:
SQLITE_ACQUIRE_BUDGET_MS = 30000
# Total budget floor when a caller passes an explicit busy_timeout_ms (the budget is
# max(busy_timeout_ms, this)), so a 200 ms heartbeat probe waits ~2 s in total, not 30 s.
SQLITE_EXPLICIT_ACQUIRE_BUDGET_MS = 2000
# Jittered exponential backoff between attempts: base * 2**n capped, then uniform(d/2, d).
SQLITE_RETRY_BACKOFF_BASE_S = 0.01
SQLITE_RETRY_BACKOFF_MAX_S = 0.25
# Pause between deletions of an activity record that a busy database kept at the end of the activity.
ACTIVITY_RETRY_SECONDS = 1.0
EXTERNAL_DIRECTOR_PROVIDER = "external_mcp"
SHARED_READ_DIRECTOR = "shared_read_pool"
WORKER_REPORT_KINDS = ("checkpoint", "needs_input", "stuck", "done")
MAX_WORKER_REPORT_CHARS = 2000

_CONTINUITY_RECEIPTS_SQL = """
CREATE TABLE IF NOT EXISTS continuity_receipts (
    receipt_id TEXT PRIMARY KEY,
    key_digest TEXT NOT NULL,
    binding_digest TEXT NOT NULL,
    state TEXT NOT NULL,
    owner_pid INTEGER NOT NULL,
    owner_start_id TEXT,
    account_digest TEXT,
    thread_id TEXT,
    turn_id TEXT,
    sequence INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
)
"""
_CONTINUITY_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_continuity_receipts_key ON continuity_receipts(key_digest)"
)

_ATTEMPT_ATTRIBUTION_SQL = """
CREATE TABLE IF NOT EXISTS attempt_attribution (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id) ON DELETE CASCADE,
    before_quota TEXT,
    after_quota TEXT,
    report TEXT
)
"""

_WORKER_REPORTS_SQL = """
CREATE TABLE IF NOT EXISTS worker_reports (
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('checkpoint', 'needs_input', 'stuck', 'done')),
    message TEXT NOT NULL,
    latest_report_id TEXT NOT NULL,
    coalesced_count INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    event_id INTEGER NOT NULL,
    PRIMARY KEY (task_id, attempt_id, kind)
)
"""

_QUOTA_HISTORY_SQL = """
CREATE TABLE IF NOT EXISTS quota_history (
    attempt_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    parent_task_id TEXT,
    profile_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    quota_pool TEXT,
    started_at TEXT NOT NULL,
    before_json TEXT,
    finished_at TEXT,
    after_json TEXT,
    outcome TEXT NOT NULL DEFAULT 'running'
)
"""
_QUOTA_HISTORY_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_quota_history_started ON quota_history(started_at DESC, attempt_id)
"""
_QUOTA_HISTORY_RETENTION = 10000

_HEARTBEAT_RETRIES_SQL = """
CREATE TABLE IF NOT EXISTS heartbeat_retries (
    task_id TEXT PRIMARY KEY REFERENCES tasks(task_id),
    interrupted_attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id),
    checkout_signature TEXT NOT NULL,
    retry_session_id TEXT REFERENCES sessions(session_id)
)
"""
# A process initialized on schema 7 can still issue its original SQL after migration.
_HEARTBEAT_RETRY_REBIND_SQL = """
CREATE TRIGGER IF NOT EXISTS heartbeat_retry_rebind_requires_claim
BEFORE UPDATE OF session_id ON tasks
WHEN NEW.session_id IS NOT OLD.session_id AND EXISTS (
    SELECT 1 FROM heartbeat_retries r WHERE r.task_id = NEW.task_id
    AND r.retry_session_id IS NOT NEW.session_id
)
BEGIN
    SELECT RAISE(ABORT, 'Heartbeat retry rebind requires a session claim');
END
"""
_HEARTBEAT_RETRY_ATTEMPT_SQL = """
CREATE TRIGGER IF NOT EXISTS heartbeat_retry_attempt_requires_claim
BEFORE INSERT ON attempts
WHEN EXISTS (
    SELECT 1 FROM heartbeat_retries r WHERE r.task_id = NEW.task_id
    AND (r.retry_session_id IS NOT NEW.session_id OR EXISTS (
        SELECT 1 FROM attempts a WHERE a.task_id = NEW.task_id AND a.session_id = NEW.session_id
    ))
)
BEGIN
    SELECT RAISE(ABORT, 'Heartbeat retry requires an unused session claim');
END
"""
_HEARTBEAT_RETRY_LAUNCH_SQL = """
CREATE TRIGGER IF NOT EXISTS heartbeat_retry_launch_requires_claim
BEFORE UPDATE OF launch_authorized ON attempts
WHEN NEW.launch_authorized = 1 AND OLD.launch_authorized = 0 AND EXISTS (
    SELECT 1 FROM heartbeat_retries r WHERE r.task_id = NEW.task_id
    AND (r.retry_session_id IS NOT NEW.session_id OR EXISTS (
        SELECT 1 FROM attempts a WHERE a.task_id = NEW.task_id AND a.launch_authorized = 1
        AND a.attempt_id NOT IN (r.interrupted_attempt_id, NEW.attempt_id)
    ))
)
BEGIN
    SELECT RAISE(ABORT, 'Heartbeat retry launch requires an unused session claim');
END
"""

SCHEMA_SQL = """

CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    canonical_path TEXT NOT NULL UNIQUE,
    workspace_type TEXT NOT NULL DEFAULT 'development',
    guardian_enabled INTEGER NOT NULL DEFAULT 0,
    allowed_providers_json TEXT NOT NULL,
    auto_failover INTEGER NOT NULL DEFAULT 1,
    auto_resume INTEGER NOT NULL DEFAULT 0,
    routing_policy TEXT NOT NULL DEFAULT 'SMART_ROUTING',
    quota_reserves_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    provider TEXT NOT NULL,
    role TEXT NOT NULL,
    mode TEXT NOT NULL,
    parent_session_id TEXT,
    delegation_depth INTEGER NOT NULL DEFAULT 0,
    fencing_token INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    pid INTEGER,
    owner_pid INTEGER,
    owner_start_id TEXT,
    child_pid INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS leases (
    project_id TEXT PRIMARY KEY REFERENCES projects(project_id),
    session_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    fencing_token INTEGER NOT NULL,
    pid INTEGER,
    owner_pid INTEGER,
    owner_start_id TEXT,
    child_pid INTEGER,
    heartbeat_at TEXT,
    acquired_at TEXT NOT NULL,
    expires_at TEXT,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    parent_task_id TEXT,
    director_provider TEXT NOT NULL,
    assigned_provider TEXT NOT NULL,
    role TEXT NOT NULL,
    mode TEXT NOT NULL,
    priority TEXT NOT NULL,
    permission_scope TEXT NOT NULL,
    description TEXT NOT NULL,
    acceptance_criteria TEXT NOT NULL DEFAULT '',
    working_dir TEXT NOT NULL,
    status TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    timeout_seconds INTEGER NOT NULL,
    retry_budget INTEGER NOT NULL,
    retry_count INTEGER NOT NULL DEFAULT 0,
    has_external_side_effects INTEGER NOT NULL DEFAULT 0,
    idempotent INTEGER NOT NULL DEFAULT 0,
    mandatory INTEGER NOT NULL DEFAULT 1,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    execution_spec_json TEXT,
    deliverable_path TEXT,
    account_switch_json TEXT,
    next_retry_at TEXT,
    result_summary TEXT,
    error_kind TEXT NOT NULL DEFAULT 'none',
    error_message TEXT,
    worktree_path TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    session_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    attempt_number INTEGER NOT NULL,
    pid INTEGER,
    pgid INTEGER,
    status TEXT NOT NULL,
    error_kind TEXT NOT NULL DEFAULT 'none',
    error_message TEXT,
    output_summary TEXT,
    log_path TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    model TEXT,
    effort TEXT,
    exit_receipt_sha256 TEXT,
    recovered_output TEXT
);

CREATE TABLE IF NOT EXISTS team_key_claims (
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    idempotency_key TEXT NOT NULL,
    parent_task_id TEXT NOT NULL REFERENCES tasks(task_id),
    PRIMARY KEY (project_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS external_job_receipts (
    job_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    owner_fingerprint TEXT NOT NULL,
    request_id TEXT NOT NULL,
    worker_profile TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'reserved',
    runner_pid INTEGER,
    runner_start_id TEXT,
    task_id TEXT REFERENCES tasks(task_id),
    result_text TEXT,
    error_text TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (project_id, owner_fingerprint, request_id)
);

CREATE TABLE IF NOT EXISTS quota_snapshots (
    provider TEXT PRIMARY KEY,
    snapshot_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checkpoints (
    checkpoint_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    session_id TEXT NOT NULL,
    task_id TEXT,
    director_provider TEXT NOT NULL,
    workers_json TEXT NOT NULL,
    summary TEXT NOT NULL,
    completed_json TEXT NOT NULL,
    pending_json TEXT NOT NULL,
    decisions_json TEXT NOT NULL,
    test_evidence_json TEXT NOT NULL,
    failed_attempts_json TEXT NOT NULL,
    open_issues_json TEXT NOT NULL,
    next_step TEXT NOT NULL,
    git_snapshot_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT,
    session_id TEXT,
    task_id TEXT,
    event_type TEXT NOT NULL,
    actor TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_project_status ON tasks(project_id, status);
CREATE INDEX IF NOT EXISTS idx_tasks_parent ON tasks(parent_task_id);
CREATE INDEX IF NOT EXISTS idx_events_project_id ON events(project_id, event_id DESC);
CREATE INDEX IF NOT EXISTS idx_checkpoints_project ON checkpoints(project_id, created_at DESC);
"""


def is_user_project(project: ProjectRecord, paths: Any | None = None) -> bool:
    """Return True for user-registered projects, excluding internal workspaces."""
    if project.internal_workspace:
        return False
    if paths is not None and paths.is_conversation_workspace(project.canonical_path):
        return False
    return True


def is_sqlite_contention(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    return str(exc).lower().startswith(("database is locked", "database table is locked"))


def sqlite_error_message(exc: sqlite3.DatabaseError) -> str:
    if is_sqlite_contention(exc):
        return "State database is busy. Another Oksoko process may hold the writer lock. Retry shortly."
    return "State database is unavailable. Check its location, ownership and integrity."


class _SqliteAcquireDeadline(sqlite3.OperationalError):
    """The write acquisition budget expired between SQLite operations."""


def _remaining_busy_timeout_ms(deadline: float, limit_ms: int) -> int:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _SqliteAcquireDeadline("database is locked: write acquisition deadline expired")
    return min(limit_ms, int(remaining * 1000))


def default_pid_alive(pid: int | None) -> bool:
    return get_platform().is_pid_alive(pid)


def make_project_id(canonical_path: Path) -> str:
    digest = hashlib.sha256(str(canonical_path).encode("utf-8")).hexdigest()[:12]
    slug = "".join(ch if ch.isalnum() else "-" for ch in canonical_path.name.lower()).strip("-")
    slug = slug[:24] or "project"
    return f"{slug}-{digest}"


_STRUCTURAL_SPEC_PATH_KEYS = frozenset({"working_dir", "working_subdir"})


def _safe_json_dumps(obj: Any, *, text_limit: int | None = None) -> str:
    """Redact secrets BEFORE JSON serialization so output is always valid JSON (P2-06)."""
    return json.dumps(redact_data(obj, text_limit=text_limit), sort_keys=True)


def sanitize_execution_spec(
    execution_spec: dict[str, Any] | None,
    *,
    working_dir: str | None = None,
) -> dict[str, Any] | None:
    """Redact free-text spec fields while preserving validated structural working paths verbatim."""
    if execution_spec is None:
        return None
    if not isinstance(execution_spec, dict):
        raise TaskAdmissionError("Execution spec must be a JSON object")
    sanitized: dict[str, Any] = {}
    for key, value in execution_spec.items():
        if key in _STRUCTURAL_SPEC_PATH_KEYS:
            if value is not None and (not isinstance(value, str) or "\x00" in value):
                raise TaskAdmissionError(f"Invalid structural path field in execution spec: {key}")
            sanitized[key] = value
        else:
            sanitized[redact_secrets(str(key))] = redact_data(value)
    spec_wd = sanitized.get("working_dir")
    if working_dir is not None and spec_wd is not None and spec_wd != working_dir:
        raise TaskAdmissionError("Execution spec working_dir does not match task working_dir")
    return sanitized


def _execution_spec_free_text_json(spec: dict[str, Any] | None) -> str | None:
    """Serialize only non-path fields of execution_spec for prompt-redaction review checks."""
    if not isinstance(spec, dict):
        return None
    non_path = {k: v for k, v in spec.items() if k not in _STRUCTURAL_SPEC_PATH_KEYS}
    return json.dumps(non_path, sort_keys=True)


def _legacy_director_recipe(spec: dict[str, Any], task: sqlite3.Row) -> dict[str, Any]:
    recipe = {
        "version": 1, "working_subdir": None, "model": None, "effort": None,
        "allow_paid_api_fallback": False, **spec,
    }
    if recipe.get("working_dir") is None:
        recipe["working_dir"] = task["working_dir"]
    # Older recipes can duplicate fields already bound by the task row. Keep
    # inconsistent data in the comparison so that replay fails closed.
    row_fields = {
        "mode": task["mode"], "permission_scope": task["permission_scope"],
        "prompt": task["description"], "description": task["description"],
        "acceptance_criteria": task["acceptance_criteria"], "preferred_provider": None,
        "priority": task["priority"], "timeout_seconds": task["timeout_seconds"],
    }
    for key, expected in row_fields.items():
        if key in recipe and recipe[key] == expected:
            del recipe[key]
    return recipe


def has_managed_worker_marker() -> bool:
    return (os.environ.get("OKSOKO_MANAGED") == "1"
            or os.environ.get("OKSOKO_MANAGED_ROLE", "").strip().lower() == Role.WORKER.value)


# How long the managed worker check waits for a concurrent writer to finish.
MANAGED_CHECK_WAIT_SECONDS = 1.0


def is_managed_worker_readonly(db_path: Path, *, no_state_writes: bool = False) -> bool:
    """Detect managed WORKER context strictly read-only without creating state dirs or DB files."""
    if has_managed_worker_marker():
        return True
    platform = get_platform()
    windows = platform.os_family == "windows"
    try:
        parent_info = platform.lstat(db_path.parent)
        info = platform.lstat(db_path)
    except FileNotFoundError:
        return False
    except OSError:
        if windows:
            raise StoreError("Cannot verify managed worker status from the Windows state path")
        return False
    if not stat.S_ISDIR(parent_info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        if windows:
            raise StoreError("Cannot verify managed worker status from an unsafe Windows state path")
        return False

    sql = (
        "SELECT 1 FROM attempts a "
        "JOIN sessions s ON s.session_id = a.session_id "
        "WHERE a.status = 'running' AND s.role = 'worker' "
    )
    params = ()
    # Until Windows can verify worker ancestry, treat any recorded running worker as a match.
    if not windows:
        pids = platform.ancestor_pids()
        group = platform.current_process_group()
        if group is not None:
            pids.append(group)
        clean = sorted({int(p) for p in pids if isinstance(p, int) and p > 0})
        if not clean:
            return False
        ph = ",".join("?" for _ in clean)
        sql += f"AND (a.pid IN ({ph}) OR a.pgid IN ({ph})) "
        params = (*clean, *clean)
    sql += "LIMIT 1"
    wal_path = db_path.with_name(db_path.name + "-wal")
    base_uri = db_path.absolute().as_uri()

    def _query(uri: str) -> bool:
        conn = sqlite3.connect(uri, uri=True, timeout=SQLITE_BUSY_TIMEOUT_MS / 1000, isolation_level=None)
        try:
            row = conn.execute(sql, params).fetchone()
            return row is not None
        finally:
            conn.close()

    def _is_missing_schema(exc: sqlite3.DatabaseError) -> bool:
        return "no such table" in str(exc).lower()

    if no_state_writes or windows:
        wal_exists = (lambda: os.path.lexists(wal_path)) if windows else wal_path.exists
        identity = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")

        def checked_stat() -> os.stat_result:
            try:
                info = platform.lstat(db_path)
            except OSError as exc:
                raise StoreError(
                    "Cannot verify managed worker status without a stable, checkpointed Oksoko database"
                ) from exc
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise StoreError("Cannot verify managed worker status from an unsafe Oksoko database")
            return info

        def _checkpointed_query() -> bool | None:
            """Read a checkpointed file. Return None if a writer was active meanwhile."""
            before = checked_stat()

            def changed() -> bool:
                current = checked_stat()
                return wal_exists() or any(getattr(current, attr) != getattr(before, attr) for attr in identity)

            if wal_exists():
                return None
            try:
                found = _query(base_uri + "?mode=ro&immutable=1")
            except sqlite3.DatabaseError as exc:
                if changed():
                    return None
                if not _is_missing_schema(exc):
                    raise
                found = False
            return None if changed() else found

        # SQLite mode=ro can create a shared-memory sidecar for a WAL database.
        # An immutable connection does not see the WAL, so discard a read that
        # overlaps a write and retry. Fail closed if the file never settles.
        deadline = time.monotonic() + MANAGED_CHECK_WAIT_SECONDS
        while True:
            if windows and not no_state_writes and wal_exists():
                # Verify Windows ACLs and sidecars while retaining the conservative
                # match against any running worker when ancestry is unavailable.
                with StateStore.live_read(db_path).read_transaction() as conn:
                    return conn.execute(sql, params).fetchone() is not None
            found = _checkpointed_query()
            if found is not None:
                return found
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise StoreError("Cannot verify managed worker status without a stable, checkpointed Oksoko database")
            time.sleep(min(0.05, remaining))

    if wal_path.exists():
        try:
            return _query(base_uri + "?mode=ro")
        except sqlite3.DatabaseError as exc:
            if _is_missing_schema(exc):
                return False
            raise

    # Avoid creating transient -shm files on quiescent WAL databases while falling back safely on concurrent writes.
    try:
        found = _query(base_uri + "?mode=ro&immutable=1")
    except sqlite3.DatabaseError as exc:
        if _is_missing_schema(exc):
            return False
        try:
            return _query(base_uri + "?mode=ro")
        except sqlite3.DatabaseError as retry_exc:
            if _is_missing_schema(retry_exc):
                return False
            raise
    if not found and wal_path.exists():
        try:
            return _query(base_uri + "?mode=ro")
        except sqlite3.DatabaseError as exc:
            if _is_missing_schema(exc):
                return False
            raise
    return found


def safe_error_detail(kind: str | None, message: str | None) -> str | None:
    """Format an Oksoko-authored or classified reason for display."""
    detail = " ".join(redact_secrets(message).split())[:300] if message else None
    return detail if detail and detail != kind else None


def reported_counts(report: dict[str, Any]) -> dict[str, int]:
    """Codex reads are included in input. Claude reports reads and writes separately."""
    from oksoko.runner import reported_token_counts

    inclusive = "cached_input_tokens" in report
    separate = "cache_read_input_tokens" in report or "cache_creation_input_tokens" in report
    provider = None if inclusive == separate else ("codex" if inclusive else "claude")
    return reported_token_counts(report, provider)


class StateStore:
    """Thread/process-safe transactional SQLite store."""

    _allow_missing: bool = False
    _schema_verified: bool = False

    def __init__(
        self, db_path: Path, *, verify_delivery: Callable[[TaskRecord], Callable[[], None]] | None = None,
        create: bool = True, read_only: bool = False, immutable: bool = False, allow_missing: bool = False,
        worktrees_dir: Path | None = None,
    ) -> None:
        platform = get_platform()
        self.db_path = db_path
        self._worktrees_dir = worktrees_dir
        self._verify_delivery = verify_delivery
        self._refused_launches: set[str] = set()  # Granted attempts whose agent a last check kept from starting.
        self._immutable = immutable
        self._read_only = read_only or immutable
        if allow_missing and not self._read_only:
            raise ValueError("allow_missing requires read_only=True")
        self._allow_missing = bool(allow_missing)
        self._schema_verified = False
        if self._read_only:
            create = False
        else:
            platform.require_state_writes()
            if isinstance(platform, WindowsPlatform):
                platform.verified_acl(self.db_path.parent)
        self._create = create
        if create:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                fd = platform.open_nofollow(self.db_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
            except FileExistsError:
                pass
        if self._allow_missing:
            self._db_ready_if_exists()
            return
        try:
            info = platform.lstat(self.db_path)
        except FileNotFoundError as exc:
            raise StoreError(f"State database is missing: {self.db_path}") from exc
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise StoreError("Unsafe state database path")
        self._init_schema()
        self._schema_verified = True

    def _db_ready_if_exists(self) -> bool:
        if self._schema_verified:
            return True
        platform = get_platform()
        try:
            info = platform.lstat(self.db_path)
        except FileNotFoundError:
            return False
        except UnsafePathError as exc:
            raise StoreError("Unsafe state database path") from exc
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise StoreError("Unsafe state database path")
        self._init_schema()
        self._schema_verified = True
        return True

    def _connect(
        self, *, deadline: float | None = None, busy_timeout_ms: int | None = None,
        _allow_unverified: bool = False,
    ) -> sqlite3.Connection:
        if self._allow_missing and not _allow_unverified and not self._db_ready_if_exists():
            raise StoreError(f"State database is missing: {self.db_path}")
        timeout_ms = SQLITE_BUSY_TIMEOUT_MS if busy_timeout_ms is None else busy_timeout_ms
        platform = get_platform()
        use_immutable = False
        if self._read_only:
            database = self.db_path.absolute().as_uri() + "?mode=ro"
            use_immutable = self._immutable
            if platform.os_family == "windows":
                wal_exists = os.path.lexists(self.db_path.with_name(self.db_path.name + "-wal"))
                if self._immutable:
                    if wal_exists:
                        raise StoreError("Windows read-only state requires an immutable, checkpointed database")
                elif not wal_exists:
                    use_immutable = True
            if use_immutable:
                database += "&immutable=1"
            use_uri = True
        elif self._create:
            database = str(self.db_path)
            use_uri = False
        else:
            database = self.db_path.absolute().as_uri() + "?mode=rw"
            use_uri = True
        if isinstance(platform, WindowsPlatform):
            if not use_immutable:
                path = self.db_path
                try:
                    info = platform.lstat(path)
                    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                            or not platform.verify_owned_path(path, info)):
                        raise StoreError(f"Unsafe Windows state database file: {path}")
                except UnsafePathError as exc:
                    raise StoreError(f"Unsafe Windows state database file: {path}: {exc}") from exc
                for suffix in ("-wal", "-shm", "-journal"):
                    path = self.db_path.with_name(self.db_path.name + suffix)
                    try:
                        platform.verify_sqlite_sidecar(path)
                    except UnsafePathError as exc:
                        raise StoreError(f"Unsafe Windows state database file: {path}: {exc}") from exc
                    except OSError as exc:
                        raise StoreError(f"Cannot verify Windows SQLite sidecar: {path}: {exc}") from exc
        elif isinstance(platform, PosixPlatformAdapter):
            for suffix in ("-wal", "-shm", "-journal"):
                path = self.db_path.with_name(self.db_path.name + suffix)
                for attempt in range(10):
                    try:
                        info = platform.lstat(path)
                    except FileNotFoundError:
                        break
                    if (not stat.S_ISREG(info.st_mode) or info.st_nlink > 1
                            or not platform.is_owned_by_current_user(info)):
                        raise StoreError(f"Unsafe state database sidecar: {path}")
                    if info.st_nlink == 0 or (info.st_mode & 0o022):
                        # SQLite unlinks -wal/-shm on checkpoint (st_nlink == 0 VFS race)
                        # or briefly opens 0666 before fchmod 0600 under umask 0002.
                        if attempt < 9:
                            pause_ms = 25 if deadline is None else _remaining_busy_timeout_ms(deadline, 25)
                            time.sleep(pause_ms / 1000)
                            continue
                        if info.st_nlink == 0 and not os.path.lexists(path):
                            break
                        raise StoreError(f"Unsafe state database sidecar: {path}")
                    break
        initial_ms = timeout_ms if deadline is None else _remaining_busy_timeout_ms(deadline, timeout_ms)
        conn = sqlite3.connect(database, uri=use_uri, timeout=initial_ms / 1000, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            settings = ("PRAGMA foreign_keys = ON",
                        "PRAGMA query_only = ON" if self._read_only else "PRAGMA synchronous = FULL")
            for pragma in settings:
                if deadline is not None:
                    remaining_ms = _remaining_busy_timeout_ms(deadline, timeout_ms)
                    if remaining_ms != initial_ms:
                        conn.execute(f"PRAGMA busy_timeout = {remaining_ms:d}")
                        initial_ms = remaining_ms
                conn.execute(pragma)
            return conn
        except BaseException:
            conn.close()
            raise

    def _ensure_column(
        self, conn: sqlite3.Connection, table: str, column: str, definition: str
    ) -> None:
        cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def _ensure_restore_tracking(self, conn: sqlite3.Connection) -> None:
        for table, columns in _RESTORE_TRACKING_COLUMNS.items():
            for column, definition in columns.items():
                self._ensure_column(conn, table, column, definition)

    def _find_pending_restores(self, conn: sqlite3.Connection) -> list[tuple[str, str]]:
        found: list[tuple[str, str]] = []
        for row in conn.execute(
            """SELECT p.project_id, p.canonical_path, p.directory_identity, l.session_id,
                      l.owner_pid, l.owner_start_id
               FROM projects p LEFT JOIN leases l ON l.project_id = p.project_id AND l.active = 1
               WHERE p.archived_path IS NULL AND p.pending_restore_id IS NULL
                 AND (l.project_id IS NULL OR l.provider = 'deliverable-restore')"""
        ).fetchall():
            if row["session_id"] is not None and not self.process_gone(
                row["owner_pid"], row["owner_start_id"],
            ):
                continue
            path = Path(row["canonical_path"])
            try:
                identity = self._directory_identity(path)
                if identity is None or row["directory_identity"] not in (None, identity):
                    continue
                restore_id = active_restore_id(path, row["project_id"])
            except (GitError, OSError, UnsafePathError, RuntimeError):
                # Keep startup available when a checkout cannot be inspected.
                # Forget checks the journal and restore history before discarding.
                continue
            if restore_id is not None:
                found.append((restore_id, row["project_id"]))
        return found

    def _backfill_pending_restores(self, conn: sqlite3.Connection) -> None:
        for restore_id, project_id in self._find_pending_restores(conn):
            conn.execute("UPDATE projects SET pending_restore_id = ? WHERE project_id = ? AND pending_restore_id IS NULL",
                         (restore_id, project_id))

    def _init_schema(self) -> None:
        conn = self._connect(_allow_unverified=True)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == SCHEMA_VERSION:
                if not self._read_only and not self._has_attempt_attribution(conn):
                    conn.execute(_ATTEMPT_ATTRIBUTION_SQL)
                if not self._read_only and not conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_continuity_receipts_key'"
                ).fetchone():
                    conn.execute(_CONTINUITY_RECEIPTS_SQL)
                    conn.execute(_CONTINUITY_INDEX_SQL)
                if not self._read_only and not self._has_worker_reports(conn):
                    conn.execute(_WORKER_REPORTS_SQL)
                if not self._read_only:
                    conn.execute(_QUOTA_HISTORY_SQL)
                    conn.execute(_QUOTA_HISTORY_INDEX_SQL)
                    self._ensure_column(conn, "attempts", "exit_receipt_sha256", "TEXT")
                    self._ensure_column(conn, "attempts", "recovered_output", "TEXT")
                    needs_marker = not {"internal_workspace_identity", "provider_grants_json"}.issubset(
                        row["name"] for row in conn.execute("PRAGMA table_info(projects)")
                    )
                    needs_campaign = not has_campaign_schema(conn)
                    needs_restore_tracking = any(
                        columns.keys() - {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
                        for table, columns in _RESTORE_TRACKING_COLUMNS.items()
                    )
                    needs_pending_backfill = (not needs_restore_tracking) and bool(self._find_pending_restores(conn))
                    if needs_marker or needs_campaign or needs_restore_tracking or needs_pending_backfill:
                        with self.transaction() as tx:
                            if needs_marker:
                                # A second service can upgrade the same v9 database at startup.
                                self._ensure_column(tx, "projects", "internal_workspace_identity", "TEXT")
                                self._ensure_column(tx, "projects", "provider_grants_json", "TEXT")
                            if needs_campaign:
                                ensure_campaign_schema(tx)
                            if needs_restore_tracking:
                                self._ensure_restore_tracking(tx)
                            if needs_restore_tracking or needs_pending_backfill:
                                self._backfill_pending_restores(tx)
                return
            # Readers can inspect the pre-migration ledger. Schema 9 archives projects
            # under a synthetic unique path to retain foreign keys and free the checkout.
            # Stop older services before migration and use a pre-upgrade backup to roll back.
            # Immutable readers also support schema 6, where the opt-in defaults off.
            if (self._read_only and version in (7, 8)) or (self._immutable and version == 6):
                return
            if version > SCHEMA_VERSION:
                raise StoreError("State database was created by a newer version of Oksoko")
            if self._read_only:
                raise StoreError("State database requires schema initialization or migration before read-only access")

            if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("BEGIN IMMEDIATE")
            try:
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version > SCHEMA_VERSION:
                    raise StoreError("State database was created by a newer version of Oksoko")
                if version == SCHEMA_VERSION:
                    conn.execute(_ATTEMPT_ATTRIBUTION_SQL)
                    conn.execute(_CONTINUITY_RECEIPTS_SQL)
                    conn.execute(_CONTINUITY_INDEX_SQL)
                    conn.execute(_WORKER_REPORTS_SQL)
                    conn.execute(_QUOTA_HISTORY_SQL)
                    conn.execute(_QUOTA_HISTORY_INDEX_SQL)
                    self._ensure_column(conn, "attempts", "exit_receipt_sha256", "TEXT")
                    self._ensure_column(conn, "attempts", "recovered_output", "TEXT")
                    self._ensure_column(conn, "projects", "internal_workspace_identity", "TEXT")
                    self._ensure_column(conn, "projects", "provider_grants_json", "TEXT")
                    ensure_campaign_schema(conn)
                    self._ensure_restore_tracking(conn)
                    self._backfill_pending_restores(conn)
                    conn.commit()
                    return
                for statement in SCHEMA_SQL.split(";"):
                    if statement.strip():
                        conn.execute(statement)
                self._ensure_column(conn, "projects", "directory_identity", "TEXT")
                self._ensure_column(conn, "projects", "internal_workspace_identity", "TEXT")
                self._ensure_column(conn, "projects", "provider_grants_json", "TEXT")
                self._ensure_column(conn, "projects", "workspace_type", "TEXT NOT NULL DEFAULT 'development'")
                self._ensure_column(conn, "projects", "max_parallel_workers", "INTEGER")
                self._ensure_column(conn, "projects", "guardian_enabled", "INTEGER NOT NULL DEFAULT 0")
                self._ensure_column(conn, "sessions", "owner_pid", "INTEGER")
                self._ensure_column(conn, "sessions", "owner_start_id", "TEXT")
                self._ensure_column(conn, "sessions", "child_pid", "INTEGER")
                self._ensure_column(conn, "sessions", "permission_scope", "TEXT NOT NULL DEFAULT 'read_only'")
                self._ensure_column(conn, "attempts", "process_start_id", "TEXT")
                self._ensure_column(conn, "leases", "owner_pid", "INTEGER")
                self._ensure_column(conn, "leases", "owner_start_id", "TEXT")
                self._ensure_column(conn, "leases", "child_pid", "INTEGER")
                self._ensure_column(conn, "leases", "heartbeat_at", "TEXT")
                self._ensure_column(conn, "tasks", "idempotent", "INTEGER NOT NULL DEFAULT 0")
                self._ensure_column(conn, "tasks", "mandatory", "INTEGER NOT NULL DEFAULT 1")
                self._ensure_column(conn, "tasks", "cancel_requested", "INTEGER NOT NULL DEFAULT 0")
                self._ensure_column(conn, "tasks", "execution_spec_json", "TEXT")
                self._ensure_column(conn, "tasks", "deliverable_path", "TEXT")
                self._ensure_column(conn, "tasks", "account_switch_json", "TEXT")
                self._ensure_column(conn, "attempts", "pgid", "INTEGER")
                self._ensure_column(conn, "attempts", "worker_quota_pool", "TEXT")
                self._ensure_column(conn, "attempts", "model", "TEXT")
                self._ensure_column(conn, "attempts", "effort", "TEXT")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_worker_sessions_active ON sessions(project_id) "
                    "WHERE role = 'worker' AND status = 'active'"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_attempts_running_pool ON attempts(worker_quota_pool, provider) "
                    "WHERE status = 'running'"
                )
                self._ensure_column(conn, "attempts", "completion_verified", "INTEGER NOT NULL DEFAULT 0")
                self._ensure_column(conn, "attempts", "launch_authorized", "INTEGER NOT NULL DEFAULT 0")
                if not any(row["name"] == "launch_acknowledged" for row in conn.execute("PRAGMA table_info(attempts)")):
                    self._ensure_column(conn, "attempts", "launch_acknowledged", "INTEGER NOT NULL DEFAULT 0")
                    # Earlier versions set the flag only after receiving the acknowledgement.
                    conn.execute("UPDATE attempts SET launch_acknowledged = launch_authorized")
                self._ensure_column(conn, "checkpoints", "pending_publication", "INTEGER NOT NULL DEFAULT 0")
                self._ensure_column(conn, "checkpoints", "publication_issue", "TEXT")
                self._ensure_column(conn, "external_job_receipts", "status", "TEXT NOT NULL DEFAULT 'reserved'")
                self._ensure_column(conn, "external_job_receipts", "runner_pid", "INTEGER")
                self._ensure_column(conn, "external_job_receipts", "runner_start_id", "TEXT")
                self._ensure_column(conn, "external_job_receipts", "task_id", "TEXT REFERENCES tasks(task_id)")
                self._ensure_column(conn, "external_job_receipts", "result_text", "TEXT")
                self._ensure_column(conn, "external_job_receipts", "error_text", "TEXT")
                conn.execute(_ATTEMPT_ATTRIBUTION_SQL)
                conn.execute(_CONTINUITY_RECEIPTS_SQL)
                conn.execute(_CONTINUITY_INDEX_SQL)
                conn.execute(_WORKER_REPORTS_SQL)
                conn.execute(_QUOTA_HISTORY_SQL)
                conn.execute(_QUOTA_HISTORY_INDEX_SQL)
                self._ensure_column(conn, "attempts", "exit_receipt_sha256", "TEXT")
                self._ensure_column(conn, "attempts", "recovered_output", "TEXT")
                conn.execute(_HEARTBEAT_RETRIES_SQL)
                conn.execute(_HEARTBEAT_RETRY_REBIND_SQL)
                conn.execute(_HEARTBEAT_RETRY_ATTEMPT_SQL)
                conn.execute(_HEARTBEAT_RETRY_LAUNCH_SQL)
                ensure_campaign_schema(conn)
                self._ensure_column(conn, "projects", "archived_path", "TEXT")
                self._ensure_restore_tracking(conn)
                conn.execute(_PROJECT_ACTIVITIES_SQL)
                if any(row["name"] == "forgotten_at" for row in conn.execute("PRAGMA table_info(projects)")):
                    # Preserve tombstones from v0.6.9's variant of schema 8.
                    conn.execute("""UPDATE projects SET archived_path = canonical_path,
                                 canonical_path = 'archived:' || project_id WHERE forgotten_at IS NOT NULL""")
                self._backfill_pending_restores(conn)
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                conn.commit()
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
        finally:
            conn.close()

    @classmethod
    @contextmanager
    def checkpointed_read(
        cls,
        db_path: Path,
        *,
        client: str = "Guardian",
        wait_seconds: float = 0.0,
        poll_interval_seconds: float = 0.05,
    ) -> Iterator[StateStore]:
        """Read a stable database without SQLite creating or updating WAL sidecars."""
        wal_path = db_path.with_name(db_path.name + "-wal")
        busy = f"{client} requires checkpointed Oksoko state. Retry when the state database is idle."
        deadline = time.monotonic() + max(0.0, float(wait_seconds))
        step = max(0.005, float(poll_interval_seconds))
        while True:
            try:
                before = get_platform().lstat(db_path)
            except FileNotFoundError as exc:
                raise StoreError(f"{client} requires existing Oksoko state. Run `oksoko init` first.") from exc
            if not os.path.lexists(wal_path):
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CheckpointedReadBusyError(busy)
            time.sleep(min(step, remaining))
        yield cls(db_path, immutable=True)
        try:
            after = get_platform().lstat(db_path)
        except FileNotFoundError as exc:
            raise CheckpointedReadBusyError(busy) from exc
        identity = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        if os.path.lexists(wal_path) or any(getattr(before, attr) != getattr(after, attr) for attr in identity):
            raise CheckpointedReadBusyError(busy)

    @classmethod
    def live_read(cls, db_path: Path) -> StateStore:
        """Read committed state through SQLite, including an existing WAL."""
        return cls(db_path, read_only=True)

    def _acquire_write_transaction(self, busy_timeout_ms: int | None, *, acquire_budget_ms: int | None = None) -> sqlite3.Connection:
        """Open a connection and BEGIN IMMEDIATE, retrying SQLite contention only.

        Returns a connection inside an open write transaction. Non-contention errors
        propagate immediately; after the budget is spent the last contention error is
        re-raised. No connection is leaked and no lock is held while sleeping.
        """
        if busy_timeout_ms is None:
            budget_s = SQLITE_ACQUIRE_BUDGET_MS / 1000
            per_attempt_ms = SQLITE_BUSY_TIMEOUT_MS
        else:
            budget_s = max(busy_timeout_ms, SQLITE_EXPLICIT_ACQUIRE_BUDGET_MS) / 1000
            per_attempt_ms = max(1, busy_timeout_ms)
        deadline = time.monotonic() + (budget_s if acquire_budget_ms is None else acquire_budget_ms / 1000)
        delay = SQLITE_RETRY_BACKOFF_BASE_S
        last_contention = None
        while True:
            conn: sqlite3.Connection | None = None
            try:
                conn = self._connect(deadline=deadline, busy_timeout_ms=per_attempt_ms)
                attempt_ms = _remaining_busy_timeout_ms(deadline, per_attempt_ms)
                conn.execute(f"PRAGMA busy_timeout = {attempt_ms:d}")
                conn.execute("BEGIN IMMEDIATE;")
                return conn
            except BaseException as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
                if isinstance(exc, _SqliteAcquireDeadline) and last_contention is not None:
                    raise last_contention from None
                remaining = deadline - time.monotonic()
                if not is_sqlite_contention(exc) or remaining <= 0:
                    raise
                last_contention = exc
                time.sleep(min(random.uniform(delay / 2, delay), remaining))
                if time.monotonic() >= deadline:
                    raise
                delay = min(delay * 2, SQLITE_RETRY_BACKOFF_MAX_S)

    @contextmanager
    def read_transaction(self) -> Iterator[sqlite3.Connection]:
        """Hold one consistent SQLite snapshot without acquiring a writer lock."""
        with closing(self._connect()) as conn:
            conn.execute("BEGIN")
            yield conn

    @contextmanager
    def transaction(self, *, busy_timeout_ms: int | None = None, acquire_budget_ms: int | None = None) -> Iterator[sqlite3.Connection]:
        budget = {} if acquire_budget_ms is None else {"acquire_budget_ms": acquire_budget_ms}
        conn = self._acquire_write_transaction(busy_timeout_ms, **budget)
        try:
            yield conn
            if conn.in_transaction:
                conn.execute("COMMIT;")
        except BaseException:
            # P3-01: a failing ROLLBACK must never mask the original (e.g. lock) error.
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def verify_admission(self, director: ProjectAdmission, target: str | None = None) -> ProjectRecord:
        if director.directory is not None:
            # A rebind keeps the project ID and grants. Check the original physical
            # directory and lease in the same read snapshot, even between probes.
            with self.read_transaction() as tx:
                self._verify_admission_binding_tx(tx, director, for_dispatch=False)
                project = self._row_to_project(self._require_active_project_tx(tx, director.project_id))
        else:
            project = self.get_project(director.project_id)
        if project is None:
            raise FencingTokenError("The registered project is no longer available")
        director.verify(project, target=target)
        return project

    def _verify_admission_binding_tx(
        self, tx: sqlite3.Connection, admission: ProjectAdmission, *, for_dispatch: bool = True,
    ) -> None:
        try:
            directory = self._verify_project_identity_tx(
                tx, admission.project_id, record=False, for_dispatch=for_dispatch,
            )
            if admission.directory is not None and directory != admission.directory:
                raise ProjectDirectoryChangedError("Project binding changed")
            if isinstance(admission, DirectorAdmission) and admission.lease is not None:
                self._verify_fencing_tx(tx, admission.project_id, *admission.lease, require_exclusive=True)
                if self._project_lease_row(tx, admission.project_id)["provider"] != admission.provider:
                    raise FencingTokenError("Director provider changed")
        except StoreError as exc:
            # A read request need not have supplied (or received) session credentials.
            raise FencingTokenError("The project or director lease is no longer authorized") from exc

    @contextmanager
    def _admission_transaction(
        self, director: ProjectAdmission | None, project_id: str | None = None, provider: str | None = None,
        *, target: str | None = None, busy_timeout_ms: int | None = None,
        quota_targets: QuotaTargets | None = None,
    ) -> Iterator[sqlite3.Connection]:
        # Match launch lock ordering. Hold operator policy through commit and read
        # the current allowlist under the same SQLite writer as the mutation.
        guard = director if isinstance(director, DirectorAdmission) else quota_targets
        policy = guard.policy_lock() if guard else nullcontext()
        with policy, self.transaction(busy_timeout_ms=busy_timeout_ms) as tx:
            if director:
                if project_id is None:
                    project_id = director.project_id
                if director.directory is not None:
                    self._verify_admission_binding_tx(tx, director)
                else:
                    self._verify_project_identity_tx(tx, project_id, record=False)
                project = self._row_to_project(self._require_active_project_tx(tx, project_id))
                director.verify(project, provider, target=target)
            if quota_targets:
                quota_targets.verify(target)
            yield tx
            if director:
                # In-process registry edits do not take the operator's file lock.
                director.verify(project, provider, target=target)
            if quota_targets:
                quota_targets.verify(target)
            if director and director.directory is not None:
                self._verify_admission_binding_tx(tx, director)

    @contextmanager
    def _startup_lock(self, project_id: str) -> Iterator[None]:
        """Order gate release, cancellation and policy changes for a project."""
        if self._read_only:
            raise StoreError("State store is read-only")
        platform = get_platform()
        platform.require_managed_process_groups()
        folder = self.db_path.parent / ".startup-locks"
        folder.mkdir(mode=0o700, exist_ok=True)
        key = hashlib.sha256(project_id.encode()).hexdigest()
        fd = platform.open_nofollow(folder / key, os.O_CREAT | os.O_RDWR)
        with os.fdopen(fd, "rb+") as lock:
            platform.lock_file(lock)
            try:
                yield
            finally:
                platform.unlock_file(lock)

    @staticmethod
    def _uncertain_launch_tx(tx: sqlite3.Connection, task_id: str) -> bool:
        return tx.execute(
            """SELECT 1 FROM attempts WHERE task_id = ? AND launch_authorized = 1
               AND (launch_acknowledged = 0 OR status = 'launch_uncertain') LIMIT 1""",
            (task_id,),
        ).fetchone() is not None

    def has_uncertain_launch(self, task_id: str) -> bool:
        conn = self._connect()
        try:
            return self._uncertain_launch_tx(conn, task_id)
        finally:
            conn.close()

    # --- Internal Fencing & Stale Lease Helpers ---

    @staticmethod
    def _verify_fencing_tx(
        tx: sqlite3.Connection,
        project_id: str,
        expected_session_id: str,
        expected_fencing_token: int,
        *,
        require_exclusive: bool = False,
    ) -> None:
        sess = tx.execute(
            "SELECT role, status, parent_session_id, permission_scope FROM sessions WHERE session_id = ? AND project_id = ?",
            (expected_session_id, project_id),
        ).fetchone()
        if not sess or sess["role"] != Role.DIRECTOR.value or sess["status"] != "active":
            raise FencingTokenError(f"Session {expected_session_id} is not an active DIRECTOR")
        lease = tx.execute(
            "SELECT session_id, provider, fencing_token, active FROM leases WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        if (
            not lease
            or int(lease["active"]) != 1
            or (
                lease["provider"] == SHARED_READ_DIRECTOR
                and (require_exclusive or sess["parent_session_id"] != lease["session_id"]
                     or sess["permission_scope"] not in (PermissionScope.READ_ONLY.value, PermissionScope.CHAT_ONLY.value))
            )
            or (lease["provider"] != SHARED_READ_DIRECTOR and lease["session_id"] != expected_session_id)
            or int(lease["fencing_token"]) != expected_fencing_token
        ):
            raise FencingTokenError(
                f"Stale fencing token {expected_fencing_token} for session {expected_session_id}"
            )

    @staticmethod
    def _check_task_not_canceled_tx(tx: sqlite3.Connection, task: sqlite3.Row) -> None:
        parent = None
        if task["parent_task_id"]:
            parent = tx.execute("SELECT cancel_requested, status FROM tasks WHERE task_id = ?",
                                (task["parent_task_id"],)).fetchone()
        if any(row and (row["cancel_requested"] or row["status"] == TaskStatus.CANCELED.value)
               for row in (task, parent)):
            raise TaskCanceledError(f"Task {task['task_id']} is canceled")

    def _verify_execution_session_tx(
        self, tx: sqlite3.Connection, session_id: str, *, require_exclusive: bool = False,
    ) -> sqlite3.Row:
        session = tx.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        if not session or session["status"] != "active":
            raise FencingTokenError(f"Execution session {session_id} is inactive")
        director_id = session["parent_session_id"] if session["role"] == Role.WORKER.value else session_id
        self._verify_fencing_tx(tx, session["project_id"], director_id, session["fencing_token"],
                                require_exclusive=require_exclusive)
        return session

    @staticmethod
    def _is_lease_stale(
        lease_row: sqlite3.Row,
        pid_alive_fn: Callable[[int | None], bool] = default_pid_alive,
        *,
        session_owner_pid: int | None = None,
    ) -> tuple[bool, str]:
        """Check owner identity; a delayed heartbeat cannot revoke a live owner's lease."""
        owner_pid = lease_row["owner_pid"] or lease_row["pid"] or session_owner_pid
        if owner_pid is None and "session_owner_pid" in lease_row.keys():
            owner_pid = lease_row["session_owner_pid"]
        if owner_pid is None:
            # Legacy broken NULL-PID active lease -> stale if no active heartbeat or expired
            return True, "missing_owner_pid"

        if not pid_alive_fn(owner_pid):
            return True, "owner_process_dead"

        identity = compare_process_identity(lease_row["owner_start_id"], get_platform().process_start_id(owner_pid))
        if identity is ProcessIdentity.REUSED:
            return True, "owner_pid_reused_or_rebooted"
        return False, "alive" if identity is ProcessIdentity.MATCH else "owner_identity_uncertain"

    @staticmethod
    def _active_shared_read_members(conn: sqlite3.Connection, pool_id: str) -> list[sqlite3.Row]:
        return conn.execute(
            """SELECT * FROM sessions WHERE parent_session_id = ? AND role = 'director' AND status = 'active'
               ORDER BY created_at, session_id""",
            (pool_id,),
        ).fetchall()

    def _shared_read_owners(
        self, conn: sqlite3.Connection, pool_id: str, pid_alive_fn: Callable[[int | None], bool],
    ) -> tuple[list[sqlite3.Row], list[tuple[sqlite3.Row, str]]]:
        live = []
        stale = []
        for member in self._active_shared_read_members(conn, pool_id):
            is_stale, reason = self._is_lease_stale(member, pid_alive_fn)
            if is_stale:
                stale.append((member, reason))
            else:
                live.append(member)
        return live, stale

    @staticmethod
    def _set_shared_read_owner_tx(
        tx: sqlite3.Connection, pool_id: str, pid: int | None, start_id: str | None, now: str,
    ) -> None:
        tx.execute("UPDATE leases SET pid = ?, owner_pid = ?, owner_start_id = ? WHERE session_id = ?",
                   (pid, pid, start_id, pool_id))
        tx.execute("UPDATE sessions SET pid = ?, owner_pid = ?, owner_start_id = ?, updated_at = ? WHERE session_id = ?",
                   (pid, pid, start_id, now, pool_id))

    @staticmethod
    def _close_shared_read_pool_tx(tx: sqlite3.Connection, pool_id: str, status: str, now: str) -> None:
        tx.execute("UPDATE sessions SET status = ?, child_pid = NULL, updated_at = ? WHERE session_id = ?",
                   (status, now, pool_id))
        tx.execute("UPDATE leases SET active = 0, child_pid = NULL WHERE session_id = ?", (pool_id,))

    @staticmethod
    def _shared_read_owner_matches(lease: sqlite3.Row, member: sqlite3.Row) -> bool:
        return (lease["owner_pid"] == member["owner_pid"]
                and lease["owner_start_id"] == member["owner_start_id"])

    def _reclaim_shared_read_members_tx(
        self, tx: sqlite3.Connection, lease: sqlite3.Row, stale: list[tuple[sqlite3.Row, str]], now: str,
    ) -> list[str]:
        orphans = []
        for member, reason in stale:
            orphans.extend(self._reclaim_session_orphans_tx(
                tx, lease["project_id"], member["session_id"], now, reason, verify_only=True,
            ))
        return orphans

    def _stop_stale_director_groups(
        self, conn: sqlite3.Connection, lease: sqlite3.Row,
        pid_alive_fn: Callable[[int | None], bool], *, allow_live_siblings: bool,
    ) -> bool:
        if lease["provider"] == SHARED_READ_DIRECTOR:
            live, stale = self._shared_read_owners(conn, lease["session_id"], pid_alive_fn)
            if live and not allow_live_siblings:
                return False
            for member, _ in stale:
                self._stop_session_groups(conn, member["session_id"], workers_only=True)
            return bool(stale) or not any(self._shared_read_owner_matches(lease, member) for member in live)
        if self._is_lease_stale(lease, pid_alive_fn)[0]:
            self._stop_session_groups(conn, lease["session_id"])
            return True
        return False

    @staticmethod
    def _stop_attempt_group(attempt: sqlite3.Row, grace_seconds: float, *, verify_only: bool = False) -> None:
        pgid = attempt["pgid"] or attempt["pid"]
        if not pgid:
            return
        platform = get_platform()
        if isinstance(platform, WindowsPlatform):
            if attempt["pid"] != pgid or not platform.verify_or_stop_attempt(
                pgid, attempt["process_start_id"], grace_seconds, verify_only=verify_only,
            ):
                raise LeaseConflictError(f"Cannot verify shutdown of Windows process group {pgid}")
            return
        if not platform.is_process_group_alive(pgid):
            return
        identity = compare_process_identity(attempt["process_start_id"], platform.process_start_id(pgid))
        if identity is ProcessIdentity.REUSED:
            return
        if identity is not ProcessIdentity.MATCH or attempt["pid"] != pgid:
            # The runner may have drained the group while cancellation was reading its identity.
            if not platform.is_process_group_alive(pgid):
                return
            raise LeaseConflictError(f"Cannot verify ownership of live process group {pgid}")
        if verify_only:
            raise LeaseConflictError(f"Process group {pgid} is still active")
        if (not platform.terminate_process_group(pgid, grace_seconds=grace_seconds)
                or platform.is_process_group_alive(pgid)):
            raise LeaseConflictError(f"Cannot verify termination of process group {pgid}")

    def _stop_attempt_groups(self, attempts: list[sqlite3.Row], grace_seconds: float) -> None:
        failure = None
        for attempt in attempts:
            try:
                self._stop_attempt_group(attempt, grace_seconds)
            except LeaseConflictError as exc:
                if failure is None:
                    failure = exc
        if failure is not None:
            raise failure

    def _stop_session_groups(
        self, conn: sqlite3.Connection, session_id: str, *, workers_only: bool = False,
    ) -> None:
        attempts = conn.execute(
            """SELECT a.* FROM attempts a JOIN sessions s ON s.session_id = a.session_id
               WHERE (s.session_id = ? OR (s.parent_session_id = ? AND (NOT ? OR s.role = 'worker')))
                 AND a.status = 'running'""",
            (session_id, session_id, workers_only),
        ).fetchall()
        self._stop_attempt_groups(attempts, 0.5)

    def _stop_session_attempts_tx(self, tx: sqlite3.Connection, session_ids: list[str], *, verify_only: bool = False) -> None:
        placeholders = ",".join("?" for _ in session_ids)
        attempts = tx.execute(
            f"SELECT * FROM attempts WHERE session_id IN ({placeholders}) AND status = 'running'",
            session_ids,
        ).fetchall()
        for attempt in attempts:
            self._stop_attempt_group(attempt, 0.5, verify_only=verify_only)
        recorded_groups = {attempt["pgid"] or attempt["pid"] for attempt in attempts}
        children = tx.execute(
            f"SELECT child_pid FROM sessions WHERE session_id IN ({placeholders}) AND child_pid IS NOT NULL",
            session_ids,
        ).fetchall()
        for child in children:
            pid = child["child_pid"]
            if pid not in recorded_groups and get_platform().is_process_group_alive(pid):
                raise LeaseConflictError(f"Cannot verify ownership of legacy process group {pid}")

    def _inspect_orphan_spools(
        self,
        conn: sqlite3.Connection,
        project_id: str,
        director_session_id: str,
        fencing_token: int | None,
    ) -> tuple[dict[str, RecoveredSpool], dict[str, str]]:
        """Inspect durable spool receipts outside the SQLite write lock (TD-05)."""
        from oksoko.attempt_spool import inspect_attempt_spool

        sess_rows = conn.execute(
            "SELECT session_id FROM sessions WHERE project_id = ? AND (session_id = ? OR parent_session_id = ?)",
            (project_id, director_session_id, director_session_id),
        ).fetchall()
        session_ids = [r["session_id"] for r in sess_rows] or [director_session_id]
        placeholders = ",".join("?" for _ in session_ids)
        rows = conn.execute(
            f"SELECT attempt_id, task_id, pgid, process_start_id FROM attempts "
            f"WHERE session_id IN ({placeholders}) AND status = 'running' AND launch_authorized = 1",
            tuple(session_ids),
        ).fetchall()
        recovered: dict[str, RecoveredSpool] = {}
        diagnostics: dict[str, str] = {}
        for row in rows:
            inspection = inspect_attempt_spool(
                self.db_path.parent,
                row["attempt_id"],
                expected_task_id=row["task_id"],
                expected_fencing_token=fencing_token,
                expected_pgid=row["pgid"],
                expected_process_start_id=row["process_start_id"],
            )
            if inspection.status == "recovered" and inspection.recovered is not None:
                recovered[row["attempt_id"]] = inspection.recovered
            elif inspection.status != "missing":
                diagnostics[row["attempt_id"]] = f"{inspection.status}:{inspection.reason or ''}"
        return recovered, diagnostics

    def _record_recovered_spool_tx(
        self, tx: sqlite3.Connection, project_id: str, session_id: str, task_id: str,
        receipt: RecoveredSpool, now: str, reason: str, *, interrupted: bool = False,
        result_output: str | None = None,
    ) -> None:
        tx.execute(
            """UPDATE attempts SET status = ?, error_kind = 'process_error', error_message = ?,
               finished_at = ?, exit_receipt_sha256 = ?, recovered_output = ?,
               output_summary = COALESCE(?, output_summary)
               WHERE attempt_id = ? AND status = 'running'""",
            ("interrupted" if interrupted else "recovered",
             f"Recovered orphaned attempt output (exit={receipt.returncode}) {reason}", receipt.finished_at or now,
             receipt.receipt_sha256, receipt.redacted_stdout, result_output, receipt.attempt_id),
        )
        self.append_event(
            "recovery.orphan_output_recovered", "oksoko.core",
            {"attempt_id": receipt.attempt_id, "task_id": task_id, "returncode": receipt.returncode,
             "receipt_sha256": receipt.receipt_sha256, "stdout_bytes": receipt.stdout_bytes,
             "stderr_bytes": receipt.stderr_bytes},
            project_id=project_id, session_id=session_id, task_id=task_id, conn=tx,
        )

    def _record_owner_diagnostics_tx(
        self, tx: sqlite3.Connection, session: sqlite3.Row, lease: sqlite3.Row | None,
        task_ids: list[str], now: str, reason: str, receipts: dict[str, RecoveredSpool],
        *, exit_evidence: dict[str, Any] | None = None,
    ) -> None:
        # Shared readers renew their own member timestamp. A sibling may have
        # advanced the pool heartbeat since this owner was last seen.
        director_id = session["parent_session_id"] if session["role"] == Role.WORKER.value else session["session_id"]
        if lease is not None and lease["session_id"] == director_id:
            owner = lease
            heartbeat = lease["heartbeat_at"]
        else:
            owner = session
            if session["role"] == Role.WORKER.value:
                # Fencing already verified the worker's active parent in this transaction.
                owner = tx.execute("SELECT * FROM sessions WHERE session_id = ?", (director_id,)).fetchone()
            heartbeat = owner["updated_at"]
        for task_id in task_ids or [None]:
            payload = build_owner_termination_diagnostic(
                session_id=session["session_id"], project_id=session["project_id"], task_id=task_id,
                mode=session["mode"], role=session["role"], provider=session["provider"],
                owner_pid=owner["owner_pid"] or owner["pid"] or session["owner_pid"] or session["pid"],
                owner_start_id=owner["owner_start_id"], last_confirmed_heartbeat_at=heartbeat,
                detected_at=now, liveness_reason=reason, exit_evidence=exit_evidence,
                adapter_receipt=receipts.get(task_id) if task_id else None,
            )
            self.append_event(
                "recovery.owner_termination_diagnostic", "oksoko.core", payload,
                project_id=session["project_id"], session_id=session["session_id"], task_id=task_id, conn=tx,
            )

    def _reclaim_session_orphans_tx(
        self,
        tx: sqlite3.Connection,
        project_id: str,
        director_session_id: str,
        now: str,
        reason: str,
        *,
        verify_only: bool = False,
        recovered_spools: dict[str, RecoveredSpool] | None = None,
    ) -> list[str]:
        """Atomically close dead director + child worker sessions, open attempts, and running tasks."""
        # Collect director session + any child worker sessions
        sess_rows = tx.execute(
            "SELECT * FROM sessions WHERE project_id = ? AND (session_id = ? OR parent_session_id = ?)",
            (project_id, director_session_id, director_session_id),
        ).fetchall()
        session_ids = [r["session_id"] for r in sess_rows] or [director_session_id]
        placeholders = ",".join("?" for _ in session_ids)
        self._stop_session_attempts_tx(tx, session_ids, verify_only=verify_only)
        self._withdraw_refused_launches_tx(tx)
        lease = tx.execute("SELECT * FROM leases WHERE session_id = ?", (director_session_id,)).fetchone()
        if lease and lease["child_pid"] and get_platform().is_process_group_alive(lease["child_pid"]):
            known = tx.execute(
                "SELECT 1 FROM attempts WHERE session_id = ? AND pgid = ? AND process_start_id IS NOT NULL",
                (director_session_id, lease["child_pid"]),
            ).fetchone()
            if not known:
                raise LeaseConflictError("Cannot verify ownership of legacy lease child")

        orphaned = tx.execute(
            f"SELECT t.*, s.child_pid FROM tasks t JOIN sessions s USING (session_id) "
            f"WHERE t.session_id IN ({placeholders}) AND t.status IN ('running', 'leased')",
            tuple(session_ids),
        ).fetchall()

        tx.execute(
            f"UPDATE sessions SET status = 'failed', child_pid = NULL, updated_at = ? "
            f"WHERE session_id IN ({placeholders}) AND status = 'active'",
            (now, *session_ids),
        )

        # Apply any verified durable spool recoveries (fail-closed: tasks still enter NEEDS_REVIEW).
        recovered_by_task: dict[str, RecoveredSpool] = {}
        if recovered_spools:
            running_attempts = tx.execute(
                f"SELECT attempt_id, task_id FROM attempts "
                f"WHERE session_id IN ({placeholders}) AND status = 'running' AND launch_authorized = 1",
                tuple(session_ids),
            ).fetchall()
            for att in running_attempts:
                rec = recovered_spools.get(att["attempt_id"])
                if rec is None:
                    continue
                self._record_recovered_spool_tx(tx, project_id, director_session_id, att["task_id"], rec, now,
                                                f"after stale lease ({reason})")
                recovered_by_task[att["task_id"]] = rec

        # Close any remaining still-running attempts belonging to those sessions
        tx.execute(
            f"UPDATE attempts SET status = CASE WHEN launch_authorized = 1 THEN 'launch_uncertain' ELSE 'failed' END, "
            f"error_kind = 'process_error', "
            f"error_message = ?, finished_at = ? "
            f"WHERE session_id IN ({placeholders}) AND status = 'running'",
            (f"Reconciled after stale lease ({reason})", now, *session_ids),
        )

        orphaned_ids: list[str] = []
        for task in orphaned:
            rec = recovered_by_task.get(task["task_id"])
            if rec is not None and not task["cancel_requested"]:
                tx.execute(
                    "UPDATE tasks SET status = ?, error_kind = 'process_error', "
                    "error_message = ?, result_summary = COALESCE(NULLIF(result_summary, ''), ?), updated_at = ? "
                    "WHERE task_id = ?",
                    (
                        TaskStatus.NEEDS_REVIEW.value,
                        f"Recovered orphaned attempt output (exit={rec.returncode}); operator review required.",
                        rec.redacted_stdout,
                        now,
                        task["task_id"],
                    ),
                )
                orphaned_ids.append(task["task_id"])
                continue
            unstarted = self._unstarted_solo_write_tx(tx, task) and not (lease and lease["child_pid"])
            is_risky = self._orphan_requires_review_tx(tx, task, unstarted)
            new_status = (TaskStatus.CANCELED.value if task["cancel_requested"] else
                          TaskStatus.NEEDS_REVIEW.value if is_risky else TaskStatus.PENDING.value)
            tx.execute(
                "UPDATE tasks SET status = ?, error_kind = 'process_error', error_message = ?, updated_at = ? WHERE task_id = ?",
                (
                    new_status,
                    "No agent started. This job is ready to resume." if unstarted and not task["cancel_requested"]
                    else f"Recovered after unexpected process termination ({reason})",
                    now,
                    task["task_id"],
                ),
            )
            orphaned_ids.append(task["task_id"])
        director = next((row for row in sess_rows if row["session_id"] == director_session_id), None)
        if director is not None and director["provider"] != SHARED_READ_DIRECTOR:
            self._record_owner_diagnostics_tx(
                tx, director, lease, orphaned_ids, now, reason, recovered_by_task,
            )
        return orphaned_ids

    def _unstarted_solo_write_tx(self, tx: sqlite3.Connection, task: sqlite3.Row) -> bool:
        if (task["mode"] != Mode.SOLO.value or task["role"] != Role.DIRECTOR.value
                or task["permission_scope"] != PermissionScope.WORKSPACE_WRITE.value
                or task["worktree_path"] is not None or task["deliverable_path"] is not None
                or task["has_external_side_effects"] != 0 or task["child_pid"] is not None):
            return False
        spec = self._decode_execution_spec(task["execution_spec_json"])
        return bool(
            spec and type(spec.get("version")) is int and spec["version"] == 1
            and spec.get("has_external_side_effects") is False and spec.get("subtasks") == []
            and spec.get("working_dir") == task["working_dir"]
            and not tx.execute("SELECT 1 FROM attempts WHERE task_id = ? LIMIT 1", (task["task_id"],)).fetchone()
            and not tx.execute("SELECT 1 FROM tasks WHERE parent_task_id = ? LIMIT 1", (task["task_id"],)).fetchone()
        )

    @staticmethod
    def _quota_result_recorded_tx(tx: sqlite3.Connection, task_id: str) -> bool:
        return tx.execute(
            "SELECT 1 FROM attempts WHERE task_id = ? AND error_kind = 'quota_exhausted' "
            "AND error_message = 'quota_after_result' LIMIT 1",
            (task_id,),
        ).fetchone() is not None

    def _orphan_requires_review_tx(self, tx: sqlite3.Connection, task: sqlite3.Row, unstarted: bool) -> bool:
        if unstarted:
            return False
        return bool(
            self._uncertain_launch_tx(tx, task["task_id"])
            or self._verified_attempt_tx(tx, task["task_id"])
            or tx.execute(
                "SELECT 1 FROM attempts WHERE task_id = ? AND launch_authorized = 1 AND status = 'running'",
                (task["task_id"],),
            ).fetchone()
            or tx.execute("SELECT 1 FROM heartbeat_retries WHERE task_id = ?", (task["task_id"],)).fetchone()
            or task["worktree_path"] is not None or task["has_external_side_effects"]
            or (task["permission_scope"] == PermissionScope.WORKSPACE_WRITE.value and not task["idempotent"])
            or self._quota_result_recorded_tx(tx, task["task_id"])
        )

    # --- Events ---

    def append_event(
        self,
        event_type: str,
        actor: str,
        payload: dict[str, Any] | None = None,
        *,
        project_id: str | None = None,
        session_id: str | None = None,
        task_id: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> int:
        safe_json = _safe_json_dumps(payload or {}, text_limit=MAX_PERSISTED_TEXT_CHARS)
        now = utc_now_iso()
        sql = (
            "INSERT INTO events(project_id, session_id, task_id, event_type, actor, payload_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)"
        )
        params = (project_id, session_id, task_id, event_type, actor, safe_json, now)
        if conn is not None:
            cur = conn.execute(sql, params)
            return int(cur.lastrowid)
        with self.transaction() as tx:
            cur = tx.execute(sql, params)
            return int(cur.lastrowid)

    @staticmethod
    def _event_from_row(row: sqlite3.Row) -> dict[str, Any]:
        event = dict(row)
        event.pop("restore_retired", None)
        try:
            event["payload"] = json.loads(event.pop("payload_json"))
        except (ValueError, RecursionError):
            event["payload"] = {"_corrupt_payload_quarantined": True}
        return event

    def list_events(
        self,
        *,
        project_id: str | None = None,
        event_type: str | None = None,
        task_id: str | None = None,
        session_id: str | None = None,
        after_id: int | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return newest events, or page forward from an exclusive event ID."""
        if type(limit) is not int:
            raise ValueError("Event limit must be an integer")
        if after_id is not None and (type(after_id) is not int or not 0 <= after_id <= MAX_SQLITE_INTEGER):
            raise ValueError(f"Event cursor (after_id) must be an integer from 0 to {MAX_SQLITE_INTEGER}")
        clauses: list[str] = []
        params: list[Any] = []
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        if event_type:
            clauses.append("event_type = ?")
            params.append(event_type)
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id)
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if after_id is not None:
            clauses.append("event_id > ?")
            params.append(after_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order = "DESC" if after_id is None else "ASC"
        sql = f"SELECT * FROM events {where} ORDER BY event_id {order} LIMIT ?"
        params.append(max(1, min(limit, 500)))
        conn = self._connect()
        try:
            return [self._event_from_row(row) for row in conn.execute(sql, params)]
        finally:
            conn.close()

    def get_task_owner_diagnostics(self, task_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        """Read newest owner observations independently of the project's current lease."""
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("Owner diagnostics require a task ID")
        events = self.list_events(event_type="recovery.owner_termination_diagnostic", task_id=task_id, limit=limit)
        return [
            event["payload"] for event in events
            if validate_owner_termination_diagnostic(event["payload"])
            and all(event["payload"][key] == event[key] for key in ("project_id", "session_id", "task_id"))
        ]

    def iter_export_events(self, project_id: str | None, task_id: str | None) -> Iterator[dict[str, Any]]:
        """Stream the selected journal in ID order from a single read snapshot."""
        clauses = []
        params = []
        for column, value in (("project_id", project_id), ("task_id", task_id)):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        conn = self._connect()
        try:
            for row in conn.execute(f"SELECT * FROM events {where} ORDER BY event_id", params):
                yield self._event_from_row(row)
        finally:
            conn.close()

    def prune_events(self, before: datetime, *, project_id: str | None, confirm: bool) -> int:
        """Count or delete expired events belonging to irrevocably terminal tasks."""
        statuses = tuple(status.value for status, transitions in VALID_TASK_TRANSITIONS.items() if not transitions)
        placeholders = ",".join("?" for _ in statuses)
        where = f"""WHERE EXISTS (
            SELECT 1 FROM tasks t WHERE t.task_id = events.task_id AND t.project_id = events.project_id
                AND t.status IN ({placeholders})
        ) AND event_type NOT IN (
            'deliverable.applied', 'deliverable.discarded', 'checkpoint.review_required', 'worktree.cleanup_pending', 'worktree.cleanup_completed'
        )
          AND NOT (event_type = 'task.transitioned' AND instr(payload_json, '"manifest_sha256"') > 0)
          AND NOT (event_type = 'worktree.cleanup_fingerprint' AND COALESCE((
              SELECT cleanup.event_type FROM events cleanup
              WHERE cleanup.project_id = events.project_id AND cleanup.task_id = events.task_id
                  AND cleanup.event_id > events.event_id
                  AND cleanup.event_type IN ('worktree.cleanup_pending', 'worktree.cleanup_completed')
              ORDER BY cleanup.event_id DESC LIMIT 1
          ), '') != 'worktree.cleanup_completed')
          AND journal_expired(created_at)"""
        params = statuses
        if project_id is not None:
            where += " AND project_id = ?"
            params += (project_id,)

        def expired(value: str) -> bool:
            timestamp = parse_iso(value)
            return timestamp is not None and timestamp < before

        if confirm:
            with self.transaction() as conn:
                conn.create_function("journal_expired", 1, expired, deterministic=True)
                return conn.execute(f"DELETE FROM events {where}", params).rowcount
        conn = self._connect()
        try:
            conn.create_function("journal_expired", 1, expired, deterministic=True)
            return conn.execute(f"SELECT COUNT(*) FROM events {where}", params).fetchone()[0]
        finally:
            conn.close()

    def delivery_applied(
        self, session: SessionRecord, task_id: str, manifest_sha256: str, applied_files: list[str] | None,
    ) -> bool:
        """Check for a receipt or record a committed restore under the current fence."""
        with self.transaction() as tx:
            self._verify_fencing_tx(tx, session.project_id, session.session_id, session.fencing_token,
                                    require_exclusive=True)
            rows = tx.execute(
                """SELECT payload_json FROM events
                   WHERE project_id = ? AND task_id = ? AND event_type = 'deliverable.applied'""",
                (session.project_id, task_id),
            )
            for row in rows:
                try:
                    payload = json.loads(row["payload_json"])
                except (ValueError, RecursionError):
                    return True
                previous = payload.get("manifest_sha256") if isinstance(payload, dict) else None
                # Pre-v0.2 application events did not record a digest. Retain their replay protection.
                if previous is None or previous == manifest_sha256:
                    return True
            if applied_files is not None:
                self.append_event(
                    "deliverable.applied", "oksoko.user",
                    {"task_id": task_id, "manifest_sha256": manifest_sha256, "applied_files": applied_files},
                    project_id=session.project_id, task_id=task_id, session_id=session.session_id, conn=tx,
                )
            return False

    def pending_restore_id(self, project_id: str) -> str | None:
        with closing(self._connect()) as conn:
            return self._require_active_project_tx(conn, project_id)["pending_restore_id"]

    def pending_restore_ids(self) -> set[str] | None:
        with self.read_transaction() as conn:
            if not any(row["name"] == "pending_restore_id" for row in conn.execute("PRAGMA table_info(projects)")):
                return None
            return {row[0] for row in conn.execute(
                "SELECT pending_restore_id FROM projects WHERE pending_restore_id IS NOT NULL"
            )}

    def verified_restore_receipt(
        self, session: SessionRecord, restore_id: str, expected_delivery: tuple[str, str],
    ) -> tuple[str, str, list[str]] | None:
        with closing(self._connect()) as conn:
            return self._verified_restore_receipt(
                conn, session, restore_id, allow_legacy=True, expected_delivery=expected_delivery,
            )

    def _verified_restore_receipt(
        self, conn: sqlite3.Connection, session: SessionRecord, restore_id: str,
        *, allow_legacy: bool, expected_delivery: tuple[str, str] | None,
    ) -> tuple[str, str, list[str]] | None:
        project_id = session.project_id
        pending = self._require_active_project_tx(conn, project_id)
        if pending["pending_restore_id"] != restore_id:
            return None
        pending_delivery = (pending["pending_restore_task_id"], pending["pending_restore_manifest_sha256"])
        has_pending_metadata = pending_delivery != (None, None)
        legacy = None
        for row in conn.execute(
            """SELECT e.* FROM events e JOIN sessions s
               ON s.session_id = e.session_id AND s.project_id = e.project_id
               WHERE e.project_id = ? AND e.event_type = 'deliverable.applied'
                 AND e.actor = 'oksoko.user' AND s.provider = 'deliverable-restore'
               ORDER BY e.event_id DESC""", (project_id,),
        ):
            payload = self._event_from_row(row)["payload"]
            task_id = row["task_id"]
            digest = delivery_manifest_digest(payload)
            if not isinstance(payload, dict) or not task_id or payload.get("task_id") != task_id or not digest:
                continue
            files = payload.get("applied_files")
            if not isinstance(files, list) or any(not isinstance(path, str) for path in files):
                continue
            receipt_id = payload.get("restore_id")
            if receipt_id == restore_id:
                return task_id, digest, files
            if (not allow_legacy or not has_pending_metadata or receipt_id is not None
                    or row["restore_retired"] or legacy is not None):
                continue
            delivery = (task_id, digest)
            if delivery == pending_delivery and (expected_delivery is None or delivery == expected_delivery):
                legacy = task_id, digest, files
        return legacy

    def set_pending_restore(
        self, session: SessionRecord, expected: str | None, restore_id: str | None,
        *, receipt: dict[str, Any] | None = None, committed: bool = False, allow_legacy_receipt: bool = False,
        expected_delivery: tuple[str, str] | None = None, legacy_journal: bool = False,
    ) -> None:
        with self.transaction() as tx:
            self._verify_fencing_tx(tx, session.project_id, session.session_id, session.fencing_token,
                                    require_exclusive=True)
            if committed and expected is not None:
                match = self._verified_restore_receipt(
                    tx, session, expected, allow_legacy=allow_legacy_receipt, expected_delivery=expected_delivery,
                )
                if match is None:
                    raise StoreError("Cannot verify the committed restore receipt.")
            metadata = (receipt.get("metadata") or {}) if receipt else {}
            task_id = receipt.get("task_id") if receipt else None
            digest = metadata.get("approval_sha256", receipt.get("manifest_sha256")) if receipt else None
            # A pending ID without a task was found in a journal of an older version, whose session names no ID.
            found_later = tx.execute("SELECT pending_restore_task_id IS NULL FROM projects WHERE project_id = ?",
                                     (session.project_id,)).fetchone()
            updated = tx.execute(
                """UPDATE projects SET pending_restore_id = ?, pending_restore_task_id = ?,
                       pending_restore_manifest_sha256 = ? WHERE project_id = ? AND pending_restore_id IS ?""",
                (restore_id, task_id, digest, session.project_id, expected),
            )
            if updated.rowcount != 1:
                raise StoreError("Project has an unresolved restore journal. Recover it from the original checkout.")
            if restore_id is not None:
                tx.execute("UPDATE sessions SET restore_id = ?, restore_retired = 0 WHERE session_id = ?",
                           (restore_id, session.session_id))
            elif committed:
                # The caller has synced retirement. The write transaction excludes new receipts.
                tx.execute(
                    """UPDATE events SET restore_retired = 1 WHERE project_id = ?
                       AND event_type = 'deliverable.applied' AND restore_retired = 0""",
                    (session.project_id,),
                )
                tx.execute(
                    """UPDATE sessions SET restore_retired = 1 WHERE project_id = ?
                       AND provider = 'deliverable-restore' AND restore_retired != 1 AND fencing_token <= ?""",
                    (session.project_id, session.fencing_token),
                )
            else:
                # A rollback settles its own restore only. An older journal can lie in a replaced Git directory.
                # The journal that was found later belongs to the last session before this one that names no ID.
                # Journals of versions that wrote no ID belong to no session that this version started.
                own = """SELECT session_id FROM sessions WHERE project_id = :project
                         AND provider = 'deliverable-restore' AND fencing_token <= :token
                         AND (restore_id = :restore OR :found_later AND restore_id IS NULL AND (
                              fencing_token = :token OR fencing_token = (
                                  SELECT MAX(fencing_token) FROM sessions WHERE project_id = :project
                                  AND provider = 'deliverable-restore' AND restore_id IS NULL
                                  AND restore_retired NOT IN (1, :foreign) AND fencing_token < :token)))"""
                values = {"foreign": _NO_JOURNAL if legacy_journal else 1, "project": session.project_id, "token": session.fencing_token, "restore": expected,
                          "found_later": found_later is not None and found_later[0]}
                tx.execute(
                    f"""UPDATE events SET restore_retired = 1 WHERE project_id = :project
                        AND event_type = 'deliverable.applied' AND session_id IN ({own})""", values)
                tx.execute(f"UPDATE sessions SET restore_retired = 1 WHERE session_id IN ({own})", values)

    def settle_failed_restore(self, session: SessionRecord) -> bool:
        """Retire the record of a failed apply that left no journal in the registered checkout.

        It proves nothing about an older restore, whose journal can lie in a Git directory that was replaced.
        The caller still holds the exclusive restore lease, so no other restore can start in between.
        """
        project = self.get_project(session.project_id)
        if project is None:
            return False
        with self.transaction() as tx:
            self._verify_fencing_tx(tx, session.project_id, session.session_id, session.fencing_token,
                                    require_exclusive=True)
            # It failed before it wrote a journal of its own. The pending one is all that it leaves open.
            tx.execute(
                """UPDATE sessions SET restore_id = (SELECT pending_restore_id FROM projects WHERE project_id = ?)
                   WHERE session_id = ? AND restore_id IS NULL""", (session.project_id, session.session_id))
        verified, journals = inspect_restore_journals(Path(project.canonical_path))
        if not verified or journals:
            return False
        with self.transaction() as tx:
            self._verify_fencing_tx(tx, session.project_id, session.session_id, session.fencing_token,
                                    require_exclusive=True)
            self._verify_project_identity_tx(tx, session.project_id, record=False)
            if self._require_active_project_tx(tx, session.project_id)["pending_restore_id"] is not None:
                return False
            tx.execute("UPDATE sessions SET restore_retired = 1 WHERE session_id = ?", (session.session_id,))
        return True

    def delivery_discarded(self, project_id: str, task_id: str, manifest_sha256: str) -> bool:
        with closing(self._connect()) as conn:
            return any(
                self._event_from_row(row)["payload"].get("manifest_sha256") == manifest_sha256
                for row in conn.execute(
                    """SELECT * FROM events WHERE project_id = ? AND task_id = ?
                       AND event_type = 'deliverable.discarded'""", (project_id, task_id),
                )
            )

    def discard_delivery(
        self, project_id: str, task_id: str, manifest_sha256: str,
        *, pid_alive_fn: Callable[[int | None], bool] = default_pid_alive,
    ) -> bool:
        """Record the operator's rejection of one manifest. Return False when it is already recorded."""
        with self.transaction() as tx:
            if self._require_active_project_tx(tx, project_id)["pending_restore_id"] is not None:
                raise LeaseConflictError("An interrupted restore is pending. Complete it with deliverables apply first.")
            # Apply looks for a rejection only after it takes the lease, so a running Apply must finish first.
            lease = self._project_lease_row(tx, project_id)
            if (lease is not None and int(lease["active"]) == 1 and lease["provider"] == "deliverable-restore"
                    and not self._is_lease_stale(lease, pid_alive_fn)[0]):
                raise LeaseConflictError("A deliverable is being applied to this project. Try again when it finishes.")
            already_discarded = False
            for row in tx.execute(
                """SELECT * FROM events WHERE project_id = ? AND task_id = ?
                   AND event_type IN ('deliverable.applied', 'deliverable.discarded')""", (project_id, task_id),
            ):
                payload = self._event_from_row(row)["payload"]
                if row["event_type"] == "deliverable.discarded":
                    already_discarded = already_discarded or delivery_manifest_digest(payload) == manifest_sha256
                # Receipts from before v0.2 have no digest and cover every manifest of the task.
                elif manifest_sha256 in (digests := applied_delivery_digests(payload)) or not digests:
                    raise StoreError("This deliverable was already applied.")
            if already_discarded:
                return False
            self.append_event("deliverable.discarded", "oksoko.user", {"manifest_sha256": manifest_sha256},
                              project_id=project_id, task_id=task_id, conn=tx)
            return True

    # --- Projects ---

    @staticmethod
    def _is_forgotten(row: sqlite3.Row) -> bool:
        if "archived_path" in row.keys():
            return row["archived_path"] is not None
        return "forgotten_at" in row.keys() and row["forgotten_at"] is not None

    @classmethod
    def _require_active_project_tx(cls, tx: sqlite3.Connection, project_id: str) -> sqlite3.Row:
        row = tx.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
        if row is None or cls._is_forgotten(row):
            raise StoreError("Project is no longer registered.")
        return row

    def project_settings_lock(self, project_id: str) -> AbstractContextManager[None]:
        """Serialize a bound history commit with registration and provider grant changes."""
        return self._startup_lock(project_id)

    def project_admission(self) -> AbstractContextManager[None]:
        """Acquire before history or bot writers, or the state writer used by forget.

        Core launch can hold project startup locks before its state writer.
        Neither launch nor activity cleanup acquires the admission lock.
        """
        return self._startup_lock("project-admission")

    def start_project_activity(
        self, project_id: str | None, kind: str, *, directory_identity: str | None | object = ANY_DIRECTORY,
    ) -> str:
        """Record an activity that blocks forget and rebind.

        ``directory_identity`` is the recorded directory for which the activity was requested, or None if the
        project had no recorded one. A rebind since then refuses it.
        """
        activity_id = uuid.uuid4().hex
        pid = os.getpid()
        with self.transaction() as tx:
            if project_id is not None:
                row = self._require_active_project_tx(tx, project_id)
                if directory_identity is not ANY_DIRECTORY and row["directory_identity"] != directory_identity:
                    raise ProjectDirectoryChangedError("Registered project directory identity has changed")
            tx.execute("INSERT INTO project_activities VALUES (?, ?, ?, ?, ?)",
                       (activity_id, project_id, kind, pid, get_platform().process_start_id(pid)))
        return activity_id

    def finish_project_activity(self, activity_id: str, *, acquire_budget_ms: int | None = 100) -> None:
        timeout_ms = 50 if acquire_budget_ms is not None else None
        with self.transaction(busy_timeout_ms=timeout_ms, acquire_budget_ms=acquire_budget_ms) as tx:
            tx.execute("DELETE FROM project_activities WHERE activity_id = ?", (activity_id,))

    @contextmanager
    def project_activity(self, project_id: str | None, kind: str) -> Iterator[None]:
        activity_id = self.start_project_activity(project_id, kind)
        try:
            yield
        finally:
            try:
                self.finish_project_activity(activity_id, acquire_budget_ms=None)
            except (OSError, sqlite3.OperationalError):
                # The finished work keeps its result. The record goes later, or with its process if that ends first.
                threading.Thread(target=self._finish_activity_later, args=(activity_id,), daemon=True,
                                 name="oksoko-activity-cleanup").start()

    def _finish_activity_later(self, activity_id: str) -> None:
        while True:
            time.sleep(ACTIVITY_RETRY_SECONDS)
            try:
                self.finish_project_activity(activity_id, acquire_budget_ms=None)
                return
            except (OSError, sqlite3.OperationalError):
                continue

    def _leases_using_project(self, conn: sqlite3.Connection, project_id: str) -> list[sqlite3.Row]:
        """Return the active leases of a project and of the work that another registration does for it."""
        related = {project_id}
        for task in conn.execute(
            """SELECT t.* FROM tasks t JOIN leases l ON l.project_id = t.project_id
               JOIN sessions s ON s.session_id = t.session_id
               WHERE l.active = 1 AND s.status = 'active' AND t.project_id != ?""", (project_id,),
        ):
            try:
                uses = self._launch_source_project(conn, task) == project_id
            except FencingTokenError:
                uses = True  # A damaged recipe could name this project.
            if uses:
                related.add(task["project_id"])
        return conn.execute(
            f"""SELECT l.*, COALESCE(s.owner_pid, s.pid) AS session_owner_pid FROM leases l
                LEFT JOIN sessions s ON s.session_id = l.session_id
                WHERE l.active = 1 AND l.project_id IN ({", ".join("?" * len(related))}) ORDER BY l.project_id""",
            tuple(related),
        ).fetchall()

    def _lease_has_live_owner(self, conn: sqlite3.Connection, lease: sqlite3.Row) -> bool:
        if lease["provider"] == SHARED_READ_DIRECTOR:
            return bool(self._shared_read_owners(conn, lease["session_id"], default_pid_alive)[0])
        return not self._is_lease_stale(lease)[0]

    def _release_dead_owners(self, project_id: str) -> None:
        """Reconcile the leases of dead owners, also at a path that is gone or holds another directory."""
        with closing(self._connect()) as conn:
            related = [lease["project_id"] for lease in self._leases_using_project(conn, project_id)]
        for item in dict.fromkeys((project_id, *related)):
            self.reconcile_stale_leases(project_id=item)

    def _forget_target(self, conn: sqlite3.Connection, selector: str | Path) -> sqlite3.Row | None:
        path = Path(selector).expanduser()
        named = path.absolute()
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError):  # A symlink loop
            resolved = named
        row = conn.execute(
            """SELECT * FROM projects WHERE project_id = ? OR canonical_path IN (?, ?)
               ORDER BY project_id = ? DESC, canonical_path = ? DESC LIMIT 1""",
            (str(selector), str(named), str(resolved), str(selector), str(named)),
        ).fetchone()
        if row is None:
            try:
                identity = self._directory_identity(resolved)
            except OSError:  # Python 3.13 and later resolve a symlink loop without an error
                identity = None
            if identity is not None:
                row = self._single_project_alias(self._project_aliases(conn, resolved, identity))
        if row is None:
            row = conn.execute("SELECT * FROM projects WHERE archived_path IN (?, ?) "
                               "ORDER BY rowid DESC LIMIT 1", (str(named), str(resolved))).fetchone()
        return row

    def forget_project(
        self, selector: str | Path, external_blockers: Callable[[str, Path], list[str]],
        unresolved_deliveries: Callable[[sqlite3.Connection, str], list[dict[str, str | None]]],
        *, discard_deliverables: bool = False, abandon_restore: bool = False,
    ) -> dict[str, Any]:
        with closing(self._connect()) as conn:
            target = self._forget_target(conn, selector)
        if target is not None and not self._is_forgotten(target):
            # A dead owner's lease otherwise keeps its task running. The checkout may already be gone,
            # which rules out the commands that reconcile a project by path.
            self._release_dead_owners(target["project_id"])
        with self.project_admission(), self.transaction() as tx:
            row = self._forget_target(tx, selector)
            if ((row and row["project_id"]) != (target and target["project_id"])
                    or (target and target["directory_identity"] != row["directory_identity"])):
                raise StoreError("The project at this path changed during the request. Check it and retry the command.")
            if row is None:
                return {"status": "not_registered"}
            project_id = row["project_id"]
            path = Path(row["archived_path"] or row["canonical_path"])
            result = {"project_id": project_id, "canonical_path": str(path)}
            if self._is_forgotten(row):
                return {"status": "forgotten", **result, "discarded_deliverables": []}
            pending_error = ("An interrupted restore is pending. Complete it with deliverables apply "
                             "from the original project before forgetting it.")
            pending_id = row["pending_restore_id"]
            # The state transaction excludes new managed Apply sessions while we inspect the checkout.
            try:
                checkout_verified, journals = inspect_restore_journals(path, pending_id, project_id=project_id)
                identity = self._directory_identity(path)
                identity_verified = identity is not None and row["directory_identity"] == identity
                checkout_verified = checkout_verified and identity_verified
                replaced = None not in (identity, row["directory_identity"]) and not identity_verified
                still_there = path.is_dir() and not replaced
            except (GitError, OSError, UnsafePathError, RuntimeError) as exc:
                raise StoreError("Cannot verify restore journal state before forgetting this project.") from exc
            if journals:
                # A repository around the project can hold the journal of a directory that is gone.
                raise StoreError(pending_error if identity_verified else
                                 f"{pending_error} If the original directory no longer exists, first move its journal "
                                 f"{journals[0]} to another place, then add --abandon-restore.")
            # At a missing or replaced path, even a legacy event without a
            # recognized receipt author leaves retirement unverified.
            abandoned = pending_id is not None or (
                not checkout_verified and self._has_unretired_restore_tx(tx, project_id, identity_verified))
            if abandoned and still_there:
                # Its files can be half restored while only the journal is out of sight, for example with its .git.
                raise StoreError(f"{pending_error} The registered directory still exists, but its journal cannot be "
                                 "found there. Put its .git directory back first. If nothing in the directory is needed "
                                 "for the restore any more, move or rename the directory and repeat the command with "
                                 "--abandon-restore.")
            if abandoned and not abandon_restore:
                raise StoreError(f"{pending_error} If the original checkout no longer exists, add --abandon-restore.")
            blockers, waiting = self._forget_activity_blockers(tx, project_id, identity_verified)
            blockers += external_blockers(project_id, path)
            if blockers:
                return {"status": "blocked", **result, "blockers": blockers, "waiting_tasks": waiting}
            deliveries = unresolved_deliveries(tx, project_id)
            # Changes that were not captured exist only in the checkout of their task, also after a cancel.
            checkouts = [
                dict(task) for task in tx.execute(
                    """SELECT task_id, worktree_path FROM tasks WHERE project_id = ?
                       AND status IN ('needs_review', 'failed', 'canceled')
                       AND permission_scope = 'workspace_write' AND worktree_path IS NOT NULL
                       AND deliverable_path IS NULL ORDER BY task_id""", (project_id,))
                if os.path.lexists(task["worktree_path"])
            ]
            unverified = [item["task_id"] for item in deliveries if item["manifest_sha256"] is None]
            if (deliveries or checkouts) and not discard_deliverables:
                blockers = (["unverified_deliverable"] if unverified else ["deliverable"] * bool(deliveries))
                return {"status": "blocked", **result,
                        "blockers": blockers + ["retained_checkout"] * bool(checkouts),
                        "unresolved_deliverables": deliveries, "retained_checkouts": checkouts}
            for item in deliveries:
                if item["manifest_sha256"] is not None:
                    self.append_event("deliverable.discarded", "oksoko.user",
                                      {"manifest_sha256": item["manifest_sha256"]},
                                      project_id=project_id, task_id=item["task_id"], conn=tx)
            self._cancel_reserved_jobs_tx(tx, project_id, "forget")
            if tx.execute("SELECT 1 FROM sqlite_master WHERE name='project_preferences' AND type='table'").fetchone():
                tx.execute("DELETE FROM project_preferences WHERE project_id=?", (project_id,))
            now = utc_now_iso()
            tx.execute("UPDATE projects SET archived_path = canonical_path, canonical_path = ?, "
                       "pending_restore_id = NULL, pending_restore_task_id = NULL, "
                       "pending_restore_manifest_sha256 = NULL, updated_at = ? WHERE project_id = ?",
                       ("archived:" + project_id, now, project_id))
            details = {"retained_checkouts": [item["task_id"] for item in checkouts]} if checkouts else {}
            if unverified:
                details["unverified_deliverables"] = unverified
            if abandoned:
                details["abandoned_restore"] = pending_id or "unidentified"
            self.append_event("project.forgotten", "oksoko.user", details, project_id=project_id, conn=tx)
            return {"status": "forgotten", **result, "discarded_deliverables": deliveries,
                    "retained_checkouts": checkouts, "abandoned_restore": abandoned}

    @staticmethod
    def _has_unretired_restore_tx(tx: sqlite3.Connection, project_id: str, identity_verified: bool) -> bool:
        # A restore session completes only after its journal is retired, and a restore cannot start
        # until earlier journals are recovered. A completed session therefore settles itself and
        # older restore sessions, including those recorded before restore_retired existed. Those from
        # before v0.7.7 did not record their Git directory, so a journal that left with a replaced .git
        # goes unnoticed (KNOWN_LIMITATIONS.md). Later ones keep pending_restore_id, which blocks.
        settled = tx.execute(
            """SELECT COALESCE(MAX(fencing_token), -1) FROM sessions
               WHERE project_id = ? AND provider = 'deliverable-restore' AND status = 'completed'""", (project_id,),
        ).fetchone()[0]
        return tx.execute(
            """WITH retired AS (
                   SELECT session_id FROM sessions WHERE project_id = :project AND provider = 'deliverable-restore'
                       AND (restore_retired != 0 OR fencing_token <= :settled))
               SELECT 1 FROM sessions WHERE project_id = :project AND provider = 'deliverable-restore'
                   AND session_id NOT IN (SELECT session_id FROM retired)
               UNION ALL
               SELECT 1 FROM leases WHERE project_id = :project AND provider = 'deliverable-restore'
                   AND session_id NOT IN (SELECT session_id FROM retired)
               UNION ALL
               SELECT 1 FROM events WHERE project_id = :project
                   AND (session_id IS NULL OR session_id NOT IN (SELECT session_id FROM retired))
                   AND ((event_type = 'deliverable.applied' AND restore_retired = 0
                         AND (actor = 'oksoko.user' OR NOT :verified))
                        OR actor = 'deliverable-restore')
               LIMIT 1""", {"project": project_id, "settled": settled, "verified": identity_verified},
        ).fetchone() is not None

    def _forget_activity_blockers(
        self, tx: sqlite3.Connection, project_id: str, identity_verified: bool,
    ) -> tuple[list[str], list[dict[str, str]]]:
        """Return what still uses the project, and its own tasks that block and that the owner can cancel."""
        blockers = set()
        lease_ids = {row[0] for row in tx.execute("SELECT project_id FROM leases WHERE active = 1")}
        if project_id in lease_ids:
            blockers.add("lease")
        # A task of another registration, such as a chat, counts while its lease is active. Without one it can only
        # wait. The caller checks the jobs that can still continue it, and no launch is admitted for a forgotten project.
        for task in tx.execute(
            """SELECT * FROM tasks WHERE project_id = ? AND status IN ('pending', 'queued', 'leased', 'running')
               OR project_id IN (SELECT project_id FROM leases WHERE active = 1)""", (project_id,),
        ):
            try:
                related = task["project_id"] == project_id or self._launch_source_project(tx, task) == project_id
            except FencingTokenError:
                # A damaged recipe could name this project, so the owner must settle that task first.
                blockers.add(f"damaged_task_recipe:{task['project_id']}:{task['task_id']}")
                continue
            if related:
                if task["project_id"] in lease_ids:
                    blockers.add("lease")
                if task["status"] in {"pending", "queued", "leased", "running"}:
                    blockers.add(("queued" if task["status"] == "pending" else task["status"]) + "_task")
        # An archived project cannot resume its work, so the owner first cancels each of its tasks that blocks,
        # also a worker task that a stopped runner left before its lease.
        waiting = [dict(row) for row in tx.execute(
            f"""SELECT t.task_id, t.status FROM tasks t WHERE t.project_id = ?
                AND (t.status IN ('pending', 'leased', 'running')
                     OR {_WAITING_TASK} AND (t.role = 'director' OR t.cancel_requested = 1))
                ORDER BY t.created_at, t.task_id""", (project_id,))]
        blockers.update(f"{task['status']}_task" for task in waiting if task["status"] != "pending")
        reserved, running, settled = self._external_jobs_tx(tx, project_id)
        tx.executemany("UPDATE external_job_receipts SET status = ? WHERE job_id = ?", settled)
        # At a missing or replaced path nobody can cancel a reservation, so archiving the project does it.
        if reserved and identity_verified or running:
            blockers.add("external_job")
        live, gone = self._project_activities_tx(tx, project_id)
        tx.executemany("DELETE FROM project_activities WHERE activity_id = ?", [(activity_id,) for activity_id in gone])
        return sorted(blockers | live), waiting

    def _project_activities_tx(self, tx: sqlite3.Connection, project_id: str) -> tuple[set[str], list[str]]:
        """Return the kinds of live activities that can use a project, and the IDs whose owner is gone."""
        live, gone = set(), []
        for activity in tx.execute("SELECT * FROM project_activities WHERE project_id IS NULL OR project_id = ?",
                                   (project_id,)):
            if self.process_gone(activity["pid"], activity["process_start_id"]):
                gone.append(activity["activity_id"])
            else:
                live.add(activity["kind"])
        return live, gone

    def _row_to_project(self, row: sqlite3.Row) -> ProjectRecord:
        wt_raw = row["workspace_type"] if "workspace_type" in row.keys() else "development"
        try:
            wt = WorkspaceType(wt_raw)
        except ValueError:
            wt = WorkspaceType.DEVELOPMENT
        name = row["name"]
        try:
            raw_grants = row["provider_grants_json"] if "provider_grants_json" in row.keys() else None
            raw_policy = (row["allowed_providers_json"], "{}" if raw_grants in (None, "") else raw_grants,
                          row["quota_reserves_json"])
            if not all(isinstance(raw, str) for raw in raw_policy):
                raise ValueError("Invalid project policy encoding")
            allowed, grants, reserves = map(json.loads, raw_policy)
            if (not isinstance(allowed, list) or not all(isinstance(item, str) for item in allowed)
                    or not isinstance(grants, dict) or not all(isinstance(grant, str) for grant in grants.values())
                    or not isinstance(reserves, dict)
                    or not all(type(value) in (float, int) and math.isfinite(value) for value in reserves.values())):
                raise ValueError("Invalid project policy")
        except (TypeError, ValueError, RecursionError, OverflowError):
            name = f"{name} (damaged)"
            allowed, grants, reserves = [], {}, {}
        return ProjectRecord(
            project_id=row["project_id"],
            name=name,
            canonical_path=row["canonical_path"],
            allowed_providers=allowed,
            provider_grants=grants,
            auto_failover=bool(row["auto_failover"]),
            auto_resume=bool(row["auto_resume"]),
            routing_policy=row["routing_policy"],
            quota_reserves=reserves,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            workspace_type=wt,
            max_parallel_workers=row["max_parallel_workers"],
            guardian_enabled=bool(row["guardian_enabled"]) if "guardian_enabled" in row.keys() else False,
            internal_workspace=(bool(row["internal_workspace_identity"])
                                if "internal_workspace_identity" in row.keys() else False),
        )

    @staticmethod
    def _directory_identity(path: Path, *, follow_symlinks: bool = True) -> str | None:
        """Use the directory reached by the OS, without folding path text."""
        try:
            info = path.stat() if follow_symlinks else path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as exc:
            if not is_symlink_loop(exc):
                raise
            return None
        if (not stat.S_ISDIR(info.st_mode) or not info.st_ino
                or (not follow_symlinks
                    and getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)):
            return None
        return f"{info.st_dev}:{info.st_ino}"

    @classmethod
    def _identify_project(cls, path: Path) -> tuple[Path, str]:
        try:
            resolved = path.resolve(strict=True)
            identity = cls._directory_identity(resolved)
        except (OSError, RuntimeError) as exc:
            raise ProjectIdentityError("Cannot verify the requested project directory") from exc
        if identity is None:
            raise ProjectIdentityError("Cannot verify the requested project directory")
        return resolved, identity

    def _project_aliases(self, conn: sqlite3.Connection, resolved: Path, identity: str,
                         *, for_dispatch: bool = False) -> list[sqlite3.Row]:
        aliases = []
        for row in conn.execute(
            """SELECT p.*, COALESCE(l.active, 0) AS lease_active FROM projects p
               LEFT JOIN leases l ON p.project_id = l.project_id"""
        ):
            if self._is_forgotten(row):
                continue
            path = Path(row["canonical_path"])
            if path == resolved:
                aliases.append(row)
                continue
            try:
                current_identity = self._directory_identity(path)
            except OSError:
                current_identity = None
            if current_identity == identity:
                aliases.append(row)
                continue
            if not for_dispatch or not row["lease_active"]:
                continue
            recorded = row["directory_identity"]
            if recorded == identity or (recorded is None and current_identity is None):
                raise LeaseConflictError("Cannot rule out an existing active lease for the project directory")
        return aliases

    def _verify_project_identity_tx(
        self, tx: sqlite3.Connection, project_id: str, *, record: bool = True, directory_identity: str | None = None,
        for_dispatch: bool = True,
    ) -> tuple[Path, str]:
        row = self._require_active_project_tx(tx, project_id)
        path, identity = self._identify_project(Path(row["canonical_path"]))
        alias = self._single_project_alias(self._project_aliases(tx, path, identity, for_dispatch=for_dispatch))
        if alias is None or alias["project_id"] != project_id or (
            row["directory_identity"] not in (None, identity)
        ):
            raise ProjectIdentityError("Registered project directory identity has changed")
        if directory_identity not in (None, identity):
            raise ProjectDirectoryChangedError("Registered project directory identity has changed")
        if record and row["directory_identity"] is None:
            tx.execute("UPDATE projects SET directory_identity = ? WHERE project_id = ?", (identity, project_id))
        return path, identity

    @staticmethod
    def _single_project_alias(rows: list[sqlite3.Row]) -> sqlite3.Row | None:
        if len(rows) > 1:
            raise LeaseConflictError(
                "Multiple existing registrations refer to the same physical project. "
                "Resolve the duplicate registrations before dispatch; all history has been retained."
            )
        return rows[0] if rows else None

    @staticmethod
    def project_approval_state(project: ProjectRecord) -> dict[str, Any]:
        state = asdict(project)
        state["workspace_type"] = project.workspace_type.value
        return state

    @staticmethod
    def _update_provider_grants(tx: sqlite3.Connection, row: sqlite3.Row, allowed: list[str]) -> None:
        # Existing and legacy grants start at "". A newly added provider always
        # receives a fresh grant, even if no client observed its absence.
        previous = set(json.loads(row["allowed_providers_json"]))
        if previous == set(allowed):
            return
        grants = json.loads(row["provider_grants_json"] or "{}")
        current = {name: grants.get(name, "") if name in previous else uuid.uuid4().hex for name in allowed}
        tx.execute("UPDATE projects SET provider_grants_json = ? WHERE project_id = ?",
                   (json.dumps(current), row["project_id"]))

    def register_project(
        self,
        canonical_path: Path,
        *,
        allowed_providers: list[str],
        auto_failover: bool = True,
        auto_resume: bool = False,
        routing_policy: str | None = None,
        quota_reserves: dict[str, float | None] | None = None,
        workspace_type: WorkspaceType = WorkspaceType.DEVELOPMENT,
        approved_workspace: tuple[str, dict[str, Any] | None] | None = None,
        approval_lock: AbstractContextManager[None] | None = None,
        _internal_workspace: bool = False,
    ) -> ProjectRecord:
        try:
            if routing_policy is not None:
                RoutingPolicy(routing_policy)
        except ValueError as exc:
            raise ValueError(f"Invalid routing_policy: {routing_policy!r}") from exc
        reserves: dict[str, float] = {}
        for k, v in (quota_reserves or {}).items():
            fv = float(v)
            if not math.isfinite(fv):
                raise ValueError(f"Quota reserve for {k!r} must be a finite number")
            reserves[str(k)] = max(0.0, min(95.0, fv))
        resolved, identity = self._identify_project(canonical_path)
        project_id = make_project_id(resolved)
        with closing(self._connect()) as conn:
            existing = self._single_project_alias(self._project_aliases(conn, resolved, identity))
        lock_id = existing["project_id"] if existing else project_id
        with self._startup_lock(lock_id), approval_lock or nullcontext(), self.transaction() as tx:
            if self._identify_project(canonical_path) != (resolved, identity):
                raise ProjectIdentityError("Project directory changed during registration")
            existing = self._single_project_alias(self._project_aliases(tx, resolved, identity, for_dispatch=True))
            if (existing["project_id"] if existing else project_id) != lock_id:
                raise ProjectIdentityError("Project registration changed while waiting for its startup lock")
            now = utc_now_iso()
            if routing_policy is None:
                routing_policy = existing["routing_policy"] if existing else RoutingPolicy.SMART_ROUTING.value
            if existing:
                self._update_provider_grants(tx, existing, allowed_providers)
            if approved_workspace is not None:
                expected_identity, expected_state = approved_workspace
                actual_state = self.project_approval_state(self._row_to_project(existing)) if existing else None
                if identity != expected_identity or actual_state != expected_state:
                    raise ProjectApprovalChanged("Workspace changed since approval")
                if existing is not None:
                    if existing["directory_identity"] not in (None, identity):
                        raise ProjectApprovalChanged("Workspace directory changed since approval")
                    tx.execute(
                        """UPDATE projects SET workspace_type = ?, allowed_providers_json = ?,
                           routing_policy = ?, updated_at = ?, directory_identity = ?,
                           internal_workspace_identity = NULL WHERE project_id = ?""",
                        (workspace_type.value, json.dumps(allowed_providers), routing_policy, now, identity,
                         existing["project_id"]),
                    )
                    row = tx.execute("SELECT * FROM projects WHERE project_id = ?", (existing["project_id"],)).fetchone()
                    return self._row_to_project(row)
            if existing:
                if existing["directory_identity"] not in (None, identity):
                    raise ProjectIdentityError("Registered project directory identity has changed")
                # An internal retry may preserve its own registration, never adopt a user or legacy one.
                internal_identity = existing["internal_workspace_identity"] if _internal_workspace else None
                tx.execute(
                    """
                    UPDATE projects
                    SET workspace_type = ?, allowed_providers_json = ?, auto_failover = ?, auto_resume = ?,
                        routing_policy = ?, quota_reserves_json = ?, updated_at = ?, directory_identity = ?,
                        internal_workspace_identity = ?
                    WHERE project_id = ?
                    """,
                    (
                        workspace_type.value,
                        json.dumps(allowed_providers),
                        int(auto_failover),
                        int(auto_resume),
                        routing_policy,
                        json.dumps(reserves),
                        now,
                        identity,
                        internal_identity,
                        existing["project_id"],
                    ),
                )
                row = tx.execute(
                    "SELECT * FROM projects WHERE project_id = ?", (existing["project_id"],)
                ).fetchone()
            else:
                archived = tx.execute(
                    "SELECT project_id, directory_identity FROM projects WHERE archived_path = ? ORDER BY rowid DESC LIMIT 1",
                    (str(resolved),),
                ).fetchone()
                if archived is not None or tx.execute("SELECT 1 FROM projects WHERE project_id = ?",
                                                      (project_id,)).fetchone():
                    project_id = f"{project_id}-{uuid.uuid4().hex[:16]}"
                restored = archived is not None and archived["directory_identity"] == identity
                tx.execute(
                    """
                    INSERT INTO projects(
                        project_id, name, canonical_path, workspace_type, allowed_providers_json,
                        auto_failover, auto_resume, routing_policy, quota_reserves_json,
                        created_at, updated_at, directory_identity, internal_workspace_identity
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        project_id,
                        resolved.name,
                        str(resolved),
                        workspace_type.value,
                        json.dumps(allowed_providers),
                        int(auto_failover),
                        int(auto_resume),
                        routing_policy,
                        json.dumps(reserves),
                        now,
                        now,
                        identity,
                        identity if _internal_workspace and not restored else None,
                    ),
                )
                row = tx.execute(
                    "SELECT * FROM projects WHERE project_id = ?", (project_id,)
                ).fetchone()
                self.append_event(
                    "project.restored" if restored else "project.registered",
                    "oksoko.core",
                    {
                        "canonical_path": str(resolved),
                        **({"archived_project_id": archived["project_id"]} if restored else {}),
                        "workspace_type": workspace_type.value,
                        "allowed_providers": allowed_providers,
                    },
                    project_id=project_id,
                    conn=tx,
                )
        return self._row_to_project(row)

    def get_project_by_path(self, path: Path) -> ProjectRecord | None:
        resolved, identity = self._identify_project(path)
        if self._allow_missing and not self._db_ready_if_exists():
            return None
        conn = self._project_read_connection()
        try:
            row = self._single_project_alias(self._project_aliases(conn, resolved, identity))
            if row and row["directory_identity"] not in (None, identity):
                raise ProjectDirectoryChangedError("Registered project directory identity has changed")
            return self._row_to_project(row) if row else None
        finally:
            conn.close()

    def get_stranded_project(
        self, path: Path, task_id: str | None = None, *, request_key: str | None = None,
    ) -> ProjectRecord | None:
        """Return the registration of exactly this path that owns the task, if its directory is gone or replaced.

        The task is named by its ID or by its exact request key. The result serves lookups and cancellation only.
        Nothing may be started from it, because its directory is not verified.
        """
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError):  # A symlink loop
            resolved = path.absolute()
        with closing(self._connect()) as conn:
            row = conn.execute(
                """SELECT p.* FROM projects p JOIN tasks t ON t.project_id = p.project_id
                   WHERE (t.task_id = ? OR t.idempotency_key = ?) AND p.canonical_path IN (?, ?)
                   ORDER BY p.canonical_path = ? DESC""",
                (task_id, request_key, str(path.absolute()), str(resolved), str(path.absolute())),
            ).fetchone()
        if row is None or self._is_forgotten(row):
            return None
        try:
            present = self._directory_identity(Path(row["canonical_path"]), follow_symlinks=False)
        except OSError:
            return None
        verified = present is not None and row["directory_identity"] in (None, present)
        return None if verified else self._row_to_project(row)

    def project_directory_identity(self, path: Path) -> str:
        """Identify the directory that is at this path now."""
        return self._identify_project(path)[1]

    @classmethod
    def _project_rebind_target(cls, path: Path) -> tuple[Path, str | None, str | None]:
        try:
            try:
                info = path.lstat()
            except (FileNotFoundError, NotADirectoryError):
                return path.parent.resolve() / path.name, None, "missing"
            if (stat.S_ISLNK(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                return path.parent.resolve() / path.name, None, "symlink_refused"
            resolved = path.resolve(strict=True)
            identity = cls._directory_identity(resolved, follow_symlinks=False)
            if identity != f"{info.st_dev}:{info.st_ino}" or identity != cls._directory_identity(
                path, follow_symlinks=False,
            ):
                raise ProjectIdentityError("The rebind target must be a stable, real directory")
        except (OSError, RuntimeError) as exc:
            raise ProjectIdentityError("Cannot verify the requested rebind directory") from exc
        return resolved, identity, None

    def _inspect_project_rebind_tx(
        self, tx: sqlite3.Connection, path: Path, external_blockers: Callable[[str, Path], list[str]] | None,
        *, preview=False,
    ) -> dict[str, Any]:
        resolved, identity, path_status = self._project_rebind_target(path)
        row = tx.execute("SELECT * FROM projects WHERE canonical_path = ?", (str(resolved),)).fetchone()
        if row is not None and self._is_forgotten(row):
            row = None
        project_id = row["project_id"] if row is not None else None
        recorded = row["directory_identity"] if row is not None else None
        status = path_status or "not_registered"
        blockers = []
        counts = {"tasks_count": 0, "waiting_tasks_count": 0, "running_tasks_count": 0, "reserved_jobs_count": 0,
                  "checkpoints_count": 0, "deliverables_count": 0}
        if project_id is not None:
            counts = dict(tx.execute(
                f"""SELECT (SELECT COUNT(*) FROM tasks WHERE project_id = ?) AS tasks_count,
                          (SELECT COUNT(*) FROM tasks t WHERE t.project_id = ? AND {_RESUMABLE_TASK}) AS waiting_tasks_count,
                          (SELECT COUNT(*) FROM tasks WHERE project_id = ?
                           AND status IN ('leased', 'running')) AS running_tasks_count,
                          (SELECT COUNT(*) FROM external_job_receipts
                           WHERE project_id = ? AND status = 'reserved') AS reserved_jobs_count,
                          (SELECT COUNT(*) FROM checkpoints WHERE project_id = ?) AS checkpoints_count,
                          (SELECT COUNT(deliverable_path) FROM tasks WHERE project_id = ?) AS deliverables_count""",
                (project_id,) * 6,
            ).fetchone())
        if project_id is not None and identity is not None:
            status = "ok" if recorded == identity else "changed_identity"
            owners = tx.execute("SELECT * FROM projects WHERE directory_identity = ? AND project_id != ?",
                                (identity, project_id))
            if (any(not self._is_forgotten(owner) for owner in owners)
                    or any(alias["project_id"] != project_id for alias in self._project_aliases(tx, resolved, identity))):
                blockers.append("identity_conflict")
                status = "conflict"
            # The confirmed command first releases the leases of dead owners. The preview only leaves them out.
            if any(not preview or self._lease_has_live_owner(tx, lease)
                   for lease in self._leases_using_project(tx, project_id)):
                blockers.append("active_lease")
            # Work that has no lease yet would later run in the replacement directory.
            blockers.extend(sorted(self._project_activities_tx(tx, project_id)[0]))
            if self._external_jobs_tx(tx, project_id)[1]:
                blockers.append("external_job")
            if external_blockers is not None:
                blockers.extend(external_blockers(project_id, resolved))
            if row["pending_restore_id"] is not None:
                blockers.append("pending_restore_journal")
            else:
                if recorded != identity and self._has_unretired_restore_tx(tx, project_id, False):
                    blockers.append("unverified_restore_history")
                try:
                    # Any journal in this checkout counts, and one in the repositories around it that names the project.
                    journals = (inspect_restore_journals(resolved)[1]
                                or inspect_restore_journals(resolved, project_id=project_id)[1])
                except (GitError, OSError, UnsafePathError, RuntimeError):
                    blockers.append("restore_journal_unverified")
                else:
                    if journals:
                        blockers.append("pending_restore_journal")
        return {
            "status": status, "project_id": project_id, "canonical_path": str(resolved),
            "recorded_identity": recorded, "current_identity": identity,
            "can_rebind": status == "changed_identity" and not blockers, "blockers": blockers,
            **counts,
        }

    def inspect_project_rebind(
        self, path: Path, external_blockers: Callable[[str, Path], list[str]] | None = None,
    ) -> dict[str, Any]:
        """Preview recovery from a single read snapshot of the registration ledger."""
        with self.read_transaction() as tx:
            # A read-only store does not migrate, and the preview needs the restore and activity records.
            present = {table: {row["name"] for row in tx.execute(f"PRAGMA table_info({table})")}
                       for table in (*_RESTORE_TRACKING_COLUMNS, "project_activities")}
            if not present["project_activities"] or any(
                columns.keys() - present[table] for table, columns in _RESTORE_TRACKING_COLUMNS.items()
            ):
                raise StoreError("An older version of Oksoko last used this state database. "
                                 "Run `oksoko status` in this directory to update it first.")
            return self._inspect_project_rebind_tx(tx, path, external_blockers, preview=True)

    def rebind_project_directory(
        self, path: Path, external_blockers: Callable[[str, Path], list[str]] | None = None,
    ) -> dict[str, Any]:
        """Rebind an idle registration and audit the change in the same transaction."""
        found = self.inspect_project_rebind(path)
        if found["status"] == "changed_identity":
            self._release_dead_owners(found["project_id"])
        with self.project_admission(), self.transaction() as tx:
            result = self._inspect_project_rebind_tx(tx, path, external_blockers)
            # Waiting for dead owners and for admission leaves time for another directory to take the place.
            if any(result[key] != found[key]
                   for key in ("project_id", "canonical_path", "recorded_identity", "current_identity")):
                raise ProjectIdentityError("Project directory changed during rebind")
            if result["status"] == "ok":
                return {**result, "rebound": False}
            if not result["can_rebind"]:
                reason = ", ".join(result["blockers"]) or result["status"]
                hint = ("" if not {"pending_restore_journal", "unverified_restore_history"} & set(result["blockers"]) else
                        ". Complete the restore in the original checkout. If that no longer exists, archive this "
                        "registration with `oksoko forget PROJECT_ID --confirm --abandon-restore` and register the "
                        "directory again")
                raise ProjectIdentityError(f"Cannot rebind project directory ({reason}){hint}")
            project_id = result["project_id"]
            old_identity = result["recorded_identity"]
            new_identity = result["current_identity"]
            if self._project_rebind_target(path) != (Path(result["canonical_path"]), new_identity, None):
                raise ProjectIdentityError("Project directory changed during rebind")
            tx.execute("UPDATE projects SET directory_identity = ?, updated_at = ?, "
                       "internal_workspace_identity = NULL WHERE project_id = ?",
                       (new_identity, utc_now_iso(), project_id))
            self._cancel_reserved_jobs_tx(tx, project_id, "rebind")
            self.append_event(
                "project.directory_rebound", "oksoko.user",
                {
                    "old_identity_sha256": hashlib.sha256(old_identity.encode()).hexdigest()
                    if old_identity is not None else None,
                    "new_identity_sha256": hashlib.sha256(new_identity.encode()).hexdigest(),
                },
                project_id=project_id, conn=tx,
            )
            return {**result, "status": "ok", "recorded_identity": new_identity, "can_rebind": False, "rebound": True}

    def registered_directory_identity(self, canonical_path: Path) -> str | None:
        """Return the recorded identity for an exact, still-valid registration."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT project_id, directory_identity FROM projects WHERE canonical_path = ?",
                (str(canonical_path),),
            ).fetchone()
            if row is None or row["directory_identity"] is None:
                return None
            self._verify_project_identity_tx(conn, row["project_id"], record=False)
            return row["directory_identity"]
        finally:
            conn.close()

    def recorded_project_directory_identity(self, project_id: str, canonical_path: Path) -> str | None:
        """Get the recorded identity for comparison with a directory opened without following links."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT directory_identity FROM projects WHERE project_id = ? AND canonical_path = ?",
                (project_id, str(canonical_path)),
            ).fetchone()
            if row is None:
                raise ProjectIdentityError("Project no longer matches its registered path")
            return row["directory_identity"]
        finally:
            conn.close()

    def get_project(self, project_id: str) -> ProjectRecord | None:
        with closing(self._project_read_connection()) as conn:
            row = conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            return self._row_to_project(row) if row and not self._is_forgotten(row) else None

    def get_project_and_directory(self, project_id: str) -> tuple[ProjectRecord, str | None] | None:
        """Return a project with its recorded directory identity, as one snapshot."""
        with closing(self._project_read_connection()) as conn:
            row = conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            if row is None or self._is_forgotten(row):
                return None
            return self._row_to_project(row), row["directory_identity"] if "directory_identity" in row.keys() else None

    def _project_read_connection(self) -> sqlite3.Connection:
        # Let project readers report damaged policy text instead of aborting iteration.
        def decode(raw: bytes) -> str | bytes:
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError:
                return raw

        conn = self._connect()
        conn.text_factory = decode
        return conn

    def list_projects(self) -> list[ProjectRecord]:
        if self._allow_missing and not self._db_ready_if_exists():
            return []
        with closing(self._project_read_connection()) as conn:
            return [self._row_to_project(row) for row in conn.execute("SELECT * FROM projects ORDER BY updated_at DESC")
                    if not self._is_forgotten(row)]

    def list_user_projects(self, paths: Any | None = None) -> list[ProjectRecord]:
        """List user-registered projects, excluding internal job and conversation workspaces."""
        return [project for project in self.list_projects() if is_user_project(project, paths)]

    def list_project_directories(self) -> list[tuple[str, Path, str | None]]:
        """Read active paths and recorded identities together for context filtering."""
        return [(pid, path, identity) for pid, path, identity, _, _ in self.project_directory_records()]

    def project_directory_records(self) -> list[tuple[str, Path, str | None, str, str | None]]:
        """Read each active directory with its purpose and optional internal registration evidence."""
        with closing(self._project_read_connection()) as conn:
            return [(row["project_id"], Path(row["canonical_path"]), row["directory_identity"],
                     row["workspace_type"] if "workspace_type" in row.keys() else "development",
                     row["internal_workspace_identity"] if "internal_workspace_identity" in row.keys() else None)
                    for row in conn.execute("SELECT * FROM projects") if not self._is_forgotten(row)]

    def archived_project_directories(self) -> list[tuple[str, Path, str | None]]:
        """Retain origin metadata for stale context and exact-digest delivery receipts."""
        with closing(self._project_read_connection()) as conn:
            return [(row["project_id"], Path(row["archived_path"] if "archived_path" in row.keys()
                                              else row["canonical_path"]), row["directory_identity"])
                    for row in conn.execute("SELECT * FROM projects") if self._is_forgotten(row)]

    def update_project_settings(
        self,
        project_id: str,
        *,
        allowed_providers: list[str] | None = None,
        auto_failover: bool | None = None,
        auto_resume: bool | None = None,
        routing_policy: str | None = None,
        quota_reserves: dict[str, float] | None = None,
        max_parallel_workers: int | str | None = None,
        guardian_enabled: bool | None = None,
        merge_quota_reserves: bool = False,
    ) -> ProjectRecord:
        if guardian_enabled is not None and type(guardian_enabled) is not bool:
            raise ValueError("guardian_enabled must be a boolean")
        if max_parallel_workers is not None and max_parallel_workers != "default":
            validate_worker_limit(max_parallel_workers, "Project max_parallel_workers")
        with self._startup_lock(project_id), self.transaction() as tx:
            row = tx.execute(
                "SELECT * FROM projects WHERE project_id = ?", (project_id,)
            ).fetchone()
            if not row or self._is_forgotten(row):
                raise StoreError(f"Project not found: {project_id}")
            proj = self._row_to_project(row)
            new_allowed = allowed_providers if allowed_providers is not None else proj.allowed_providers
            self._update_provider_grants(tx, row, new_allowed)
            new_failover = auto_failover if auto_failover is not None else proj.auto_failover
            new_resume = auto_resume if auto_resume is not None else proj.auto_resume
            new_policy = routing_policy if routing_policy is not None else proj.routing_policy
            try:
                RoutingPolicy(new_policy)
            except ValueError as exc:
                raise ValueError(f"Invalid routing_policy: {new_policy!r}") from exc
            if quota_reserves is not None:
                new_reserves = dict(proj.quota_reserves) if merge_quota_reserves else {}
                for k, v in quota_reserves.items():
                    if v is None:
                        new_reserves.pop(str(k), None)
                        continue
                    fv = float(v)
                    if not math.isfinite(fv):
                        raise ValueError(f"Quota reserve for {k!r} must be a finite number")
                    new_reserves[str(k)] = max(0.0, min(95.0, fv))
            else:
                new_reserves = proj.quota_reserves
            worker_limit = proj.max_parallel_workers if max_parallel_workers is None else max_parallel_workers
            if worker_limit == "default":
                worker_limit = None
            guardian = proj.guardian_enabled if guardian_enabled is None else guardian_enabled
            now = utc_now_iso()
            tx.execute(
                """
                UPDATE projects
                SET allowed_providers_json = ?, auto_failover = ?, auto_resume = ?,
                    routing_policy = ?, quota_reserves_json = ?, max_parallel_workers = ?,
                    guardian_enabled = ?, updated_at = ?, internal_workspace_identity = NULL
                WHERE project_id = ?
                """,
                (
                    json.dumps(new_allowed),
                    int(new_failover),
                    int(new_resume),
                    new_policy,
                    json.dumps(new_reserves),
                    worker_limit,
                    int(guardian),
                    now,
                    project_id,
                ),
            )
            self.append_event(
                "project.config_updated",
                "oksoko.core",
                {
                    "allowed_providers": new_allowed,
                    "auto_failover": new_failover,
                    "auto_resume": new_resume,
                    "routing_policy": new_policy,
                    "quota_reserves": new_reserves,
                    "max_parallel_workers": worker_limit,
                    "guardian_enabled": guardian,
                },
                project_id=project_id,
                conn=tx,
            )
            updated = tx.execute(
                "SELECT * FROM projects WHERE project_id = ?", (project_id,)
            ).fetchone()
        return self._row_to_project(updated)

    # --- Sessions & Single-Writer Leases with Fencing Tokens ---

    def _row_to_session(self, row: sqlite3.Row) -> SessionRecord:
        return SessionRecord(
            session_id=row["session_id"],
            project_id=row["project_id"],
            provider=row["provider"],
            role=Role(row["role"]),
            mode=Mode(row["mode"]),
            parent_session_id=row["parent_session_id"],
            delegation_depth=int(row["delegation_depth"]),
            fencing_token=int(row["fencing_token"]),
            status=row["status"],
            pid=row["owner_pid"] if row["owner_pid"] is not None else row["pid"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            permission_scope=PermissionScope(row["permission_scope"]),
        )

    def _row_to_lease(self, row: sqlite3.Row) -> LeaseRecord:
        owner_pid = row["owner_pid"] if row["owner_pid"] is not None else row["pid"]
        return LeaseRecord(
            project_id=row["project_id"],
            session_id=row["session_id"],
            provider=row["provider"],
            fencing_token=int(row["fencing_token"]),
            pid=owner_pid,
            acquired_at=row["acquired_at"],
            expires_at=row["expires_at"],
            active=bool(row["active"]),
            owner_pid=owner_pid,
            owner_start_id=row["owner_start_id"],
            child_pid=row["child_pid"],
            heartbeat_at=row["heartbeat_at"],
        )

    def get_lease(self, project_id: str) -> LeaseRecord | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM leases WHERE project_id = ?", (project_id,)
            ).fetchone()
            return self._row_to_lease(row) if row else None
        finally:
            conn.close()

    @staticmethod
    def _insert_director_tx(
        tx: sqlite3.Connection, session_id: str, project_id: str, provider: str,
        mode: Mode, permission_scope: PermissionScope, fencing_token: int,
        owner_pid: int, owner_start_id: str | None, now: str, *, parent_session_id: str | None = None,
    ) -> None:
        tx.execute(
            """INSERT INTO sessions(
                session_id, project_id, provider, role, mode, parent_session_id, delegation_depth,
                fencing_token, status, pid, owner_pid, owner_start_id, child_pid, created_at, updated_at,
                permission_scope
            ) VALUES (?, ?, ?, 'director', ?, ?, 0, ?, 'active', ?, ?, ?, NULL, ?, ?, ?)""",
            (session_id, project_id, provider, mode.value, parent_session_id, fencing_token,
             owner_pid, owner_pid, owner_start_id, now, now, permission_scope.value),
        )

    @staticmethod
    def _activate_lease_tx(
        tx: sqlite3.Connection, project_id: str, session_id: str, provider: str, fencing_token: int,
        owner_pid: int, owner_start_id: str | None, now: str, expires: str,
    ) -> None:
        tx.execute(
            """
            INSERT INTO leases(
                project_id, session_id, provider, fencing_token, pid,
                owner_pid, owner_start_id, child_pid, heartbeat_at,
                acquired_at, expires_at, active
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, 1)
            ON CONFLICT(project_id) DO UPDATE SET
                session_id = excluded.session_id,
                provider = excluded.provider,
                fencing_token = excluded.fencing_token,
                pid = excluded.pid,
                owner_pid = excluded.owner_pid,
                owner_start_id = excluded.owner_start_id,
                child_pid = NULL,
                heartbeat_at = excluded.heartbeat_at,
                acquired_at = excluded.acquired_at,
                expires_at = excluded.expires_at,
                active = 1
            """,
            (
                project_id,
                session_id,
                provider,
                fencing_token,
                owner_pid,
                owner_pid,
                owner_start_id,
                now,
                now,
                expires,
            ),
        )

    @staticmethod
    def _project_lease_row(conn: sqlite3.Connection, project_id: str) -> sqlite3.Row | None:
        return conn.execute(
            """SELECT l.*, COALESCE(s.owner_pid, s.pid) AS session_owner_pid FROM leases l
               LEFT JOIN sessions s ON s.session_id = l.session_id WHERE l.project_id = ?""",
            (project_id,),
        ).fetchone()

    def _prepare_director_acquisition(
        self, project_id: str, pid_alive_fn: Callable[[int | None], bool],
        *, reclaim_stale: bool, shared_read: bool,
    ) -> None:
        conn = self._connect()
        try:
            self._verify_project_identity_tx(conn, project_id, record=False)
            incumbent = self._project_lease_row(conn, project_id)
            if reclaim_stale and incumbent and incumbent["active"]:
                self._stop_stale_director_groups(conn, incumbent, pid_alive_fn, allow_live_siblings=shared_read)
        finally:
            conn.close()

    def create_director_session(
        self,
        project_id: str,
        provider: str,
        mode: Mode,
        *,
        pid: int | None = None,
        lease_ttl_seconds: int = 3600,
        permission_scope: PermissionScope = PermissionScope.READ_ONLY,
        pid_alive_fn: Callable[[int | None], bool] = default_pid_alive,
        reclaim_stale: bool = True,
        directory_identity: str | None = None,
        director: DirectorAdmission | None = None,
    ) -> SessionRecord:
        """Create a DIRECTOR session and acquire the exclusive project write lease.

        ``directory_identity`` is the directory for which the work was approved. A rebind since then refuses it.
        """
        if provider == SHARED_READ_DIRECTOR:
            raise ValueError("The shared read pool provider is reserved")
        session_id = f"ses-{uuid.uuid4().hex[:12]}"
        now_dt = datetime.now(timezone.utc)
        now = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        expires = (now_dt + timedelta(seconds=lease_ttl_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
        owner_pid = pid if pid is not None else os.getpid()
        owner_start_id = get_platform().process_start_id(owner_pid)

        self._prepare_director_acquisition(project_id, pid_alive_fn, reclaim_stale=reclaim_stale, shared_read=False)

        with self._admission_transaction(director, project_id, provider) as tx:
            self._verify_project_identity_tx(tx, project_id, directory_identity=directory_identity)
            lease_row = self._project_lease_row(tx, project_id)

            next_token = 1
            if lease_row:
                next_token = int(lease_row["fencing_token"]) + 1
                if int(lease_row["active"]) == 1:
                    stale_members = []
                    if lease_row["provider"] == SHARED_READ_DIRECTOR:
                        live, stale_members = self._shared_read_owners(tx, lease_row["session_id"], pid_alive_fn)
                        is_stale, stale_reason = not live, "no_live_shared_read_members"
                    else:
                        is_stale, stale_reason = self._is_lease_stale(lease_row, pid_alive_fn)
                    if not is_stale or not reclaim_stale:
                        raise LeaseConflictError(
                            f"Project {project_id} already has active director session "
                            f"{lease_row['session_id']} ({lease_row['provider']})"
                        )
                    # P1-03: Reclaim stale lease AND recover its orphaned sessions/tasks/attempts atomically!
                    orphans = self._reclaim_shared_read_members_tx(tx, lease_row, stale_members, now)
                    orphans.extend(self._reclaim_session_orphans_tx(
                        tx, project_id, lease_row["session_id"], now, stale_reason, verify_only=True,
                    ))
                    self.append_event(
                        "lease.stale_reclaimed",
                        "oksoko.core",
                        {
                            "stale_session_id": lease_row["session_id"],
                            "stale_owner_pid": lease_row["owner_pid"] or lease_row["pid"],
                            "reason": stale_reason,
                            "orphaned_tasks": orphans,
                            "new_fencing_token": next_token,
                        },
                        project_id=project_id,
                        session_id=session_id,
                        conn=tx,
                    )

            self._insert_director_tx(
                tx, session_id, project_id, provider, mode,
                PermissionScope.CHAT_ONLY if mode == Mode.CHAT else permission_scope,
                next_token, owner_pid, owner_start_id, now,
            )
            if provider == "deliverable-restore":
                pending = tx.execute("SELECT pending_restore_id FROM projects WHERE project_id = ?",
                                     (project_id,)).fetchone()[0]
                tx.execute("UPDATE sessions SET restore_id = ?, restore_retired = ? WHERE session_id = ?",
                           (pending, _NO_JOURNAL if pending is None else 0, session_id))
            self._activate_lease_tx(
                tx, project_id, session_id, provider, next_token, owner_pid, owner_start_id, now, expires,
            )
            self.append_event(
                "session.director_started",
                provider,
                {"mode": mode.value, "fencing_token": next_token, "owner_pid": owner_pid},
                project_id=project_id,
                session_id=session_id,
                conn=tx,
            )
            row = tx.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        return self._row_to_session(row)

    def acquire_shared_read_session(
        self,
        project_id: str,
        provider: str,
        mode: Mode,
        *,
        pid: int | None = None,
        lease_ttl_seconds: int = 3600,
        permission_scope: PermissionScope = PermissionScope.READ_ONLY,
        max_parallel_readers: int = 3,
        pid_alive_fn: Callable[[int | None], bool] = default_pid_alive,
        reclaim_stale: bool = True,
        directory_identity: str | None = None,
    ) -> SessionRecord:
        """Acquire a read-only member slot while the pool holds the project lease."""
        if permission_scope not in (PermissionScope.READ_ONLY, PermissionScope.CHAT_ONLY):
            raise ValueError("Shared execution requires read_only or chat_only scope")
        if type(max_parallel_readers) is not int or max_parallel_readers < 1:
            raise ValueError("max_parallel_readers must be a positive integer")
        if provider == SHARED_READ_DIRECTOR:
            raise ValueError("The shared read pool provider is reserved")
        self._prepare_director_acquisition(project_id, pid_alive_fn, reclaim_stale=reclaim_stale, shared_read=True)
        session_id = f"ses-{uuid.uuid4().hex[:12]}"
        owner_pid = pid if pid is not None else os.getpid()
        owner_start_id = get_platform().process_start_id(owner_pid)

        with self.transaction() as tx:
            self._verify_project_identity_tx(tx, project_id, directory_identity=directory_identity)
            now_dt = datetime.now(timezone.utc)
            now = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            expires = (now_dt + timedelta(seconds=lease_ttl_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
            lease = self._project_lease_row(tx, project_id)
            pool_token = int(lease["fencing_token"]) + 1 if lease else 1
            pool_id = None
            if lease and lease["active"] and lease["provider"] == SHARED_READ_DIRECTOR:
                incumbent_id = lease["session_id"]
                live, stale = self._shared_read_owners(tx, incumbent_id, pid_alive_fn)
                if reclaim_stale:
                    self._reclaim_shared_read_members_tx(tx, lease, stale, now)
                active = self._active_shared_read_members(tx, incumbent_id)
                if not active:
                    self._close_shared_read_pool_tx(tx, incumbent_id, "completed", now)
                else:
                    if len(active) >= max_parallel_readers:
                        raise LeaseConflictError(
                            f"Project {project_id} reached max concurrent read-only sessions ({max_parallel_readers})"
                        )
                    pool_id, pool_token = incumbent_id, int(lease["fencing_token"])
                    tx.execute("UPDATE leases SET heartbeat_at = ?, expires_at = ? WHERE session_id = ?",
                               (now, expires, pool_id))
                    if not any(self._shared_read_owner_matches(lease, member) for member in live):
                        self._set_shared_read_owner_tx(tx, pool_id, owner_pid, owner_start_id, now)
            elif lease and lease["active"]:
                stale, reason = self._is_lease_stale(lease, pid_alive_fn)
                if not reclaim_stale or not stale:
                    raise LeaseConflictError(
                        f"Project {project_id} already has active director session "
                        f"{lease['session_id']} ({lease['provider']})"
                    )
                orphans = self._reclaim_session_orphans_tx(tx, project_id, lease["session_id"], now, reason,
                                                           verify_only=True)
                self.append_event(
                    "lease.stale_reclaimed", "oksoko.core",
                    {"stale_session_id": lease["session_id"], "stale_owner_pid": lease["owner_pid"] or lease["pid"],
                     "reason": reason, "orphaned_tasks": orphans, "new_fencing_token": pool_token},
                    project_id=project_id, session_id=session_id, conn=tx,
                )

            if pool_id is None:
                pool_id = f"ses-{uuid.uuid4().hex[:12]}"
                self._insert_director_tx(tx, pool_id, project_id, SHARED_READ_DIRECTOR, Mode.TEAM,
                                         PermissionScope.READ_ONLY, pool_token, owner_pid, owner_start_id, now)
                self._activate_lease_tx(tx, project_id, pool_id, SHARED_READ_DIRECTOR, pool_token,
                                        owner_pid, owner_start_id, now, expires)

            self._insert_director_tx(
                tx, session_id, project_id, provider, mode,
                PermissionScope.CHAT_ONLY if mode == Mode.CHAT else permission_scope,
                pool_token, owner_pid, owner_start_id, now, parent_session_id=pool_id,
            )
            self.append_event(
                "session.director_started", provider,
                {"mode": mode.value, "fencing_token": pool_token, "owner_pid": owner_pid,
                 "shared_read": True, "pool_session_id": pool_id},
                project_id=project_id, session_id=session_id, conn=tx,
            )
            row = tx.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        return self._row_to_session(row)

    def active_shared_read_providers(self, project_id: str) -> list[str]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """SELECT s.provider FROM leases l JOIN sessions s ON s.parent_session_id = l.session_id
                   WHERE l.project_id = ? AND l.active = 1 AND l.provider = ?
                     AND s.role = 'director' AND s.status = 'active'""",
                (project_id, SHARED_READ_DIRECTOR),
            ).fetchall()
            return [row["provider"] for row in rows]
        finally:
            conn.close()

    def create_worker_session(
        self,
        project_id: str,
        parent_session_id: str,
        parent_fencing_token: int,
        provider: str,
        max_delegation_depth: int = 1,
        *,
        permission_scope: PermissionScope = PermissionScope.READ_ONLY,
        parent_task_id: str | None = None,
        max_parallel_workers: int | None = None,
        director: DirectorAdmission | None = None,
    ) -> SessionRecord:
        """Create a bounded WORKER session strictly authorized by the active DIRECTOR lease."""
        session_id = f"wrk-{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        with self._admission_transaction(director, project_id, target=provider) as tx:
            parent = tx.execute(
                "SELECT * FROM sessions WHERE session_id = ? AND project_id = ?",
                (parent_session_id, project_id),
            ).fetchone()
            if not parent:
                raise FencingTokenError(f"Parent session not found in project: {parent_session_id}")
            if director and parent["provider"] != director.provider:
                raise FencingTokenError("Worker parent does not match the registered director")
            if parent["role"] != Role.DIRECTOR.value:
                raise FencingTokenError(
                    f"Session {parent_session_id} has role={parent['role']}; WORKER cannot delegate"
                )
            if int(parent["delegation_depth"]) + 1 > max_delegation_depth:
                raise FencingTokenError(
                    f"Delegation depth limit ({max_delegation_depth}) exceeded"
                )
            self._verify_fencing_tx(tx, project_id, parent_session_id, parent_fencing_token)
            if parent["mode"] != Mode.TEAM.value or not scope_allows(
                PermissionScope(parent["permission_scope"]), permission_scope
            ):
                raise FencingTokenError("Worker scope exceeds its director authorization")
            if parent_task_id is not None:
                parent_task = tx.execute("SELECT * FROM tasks WHERE task_id = ?", (parent_task_id,)).fetchone()
                if (not parent_task or parent_task["session_id"] != parent_session_id
                        or parent_task["role"] != Role.DIRECTOR.value):
                    raise FencingTokenError("Worker parent task does not belong to the active director")
                if not scope_allows(PermissionScope(parent_task["permission_scope"]), permission_scope):
                    raise FencingTokenError("Worker scope exceeds its parent task authorization")
                self._check_task_not_canceled_tx(tx, parent_task)
            if max_parallel_workers is not None:
                workers = tx.execute(
                    """SELECT COUNT(*), COUNT(CASE WHEN project_id = ? THEN 1 END)
                       FROM sessions WHERE role = 'worker' AND status = 'active'""", (project_id,),
                ).fetchone()
                project_limit = tx.execute(
                    "SELECT max_parallel_workers FROM projects WHERE project_id = ?", (project_id,),
                ).fetchone()[0]
                if workers[0] >= max_parallel_workers or workers[1] >= (project_limit or max_parallel_workers):
                    raise WorkerCapacityFull("Worker session limit reached")

            tx.execute(
                """
                INSERT INTO sessions(
                    session_id, project_id, provider, role, mode, parent_session_id,
                    delegation_depth, fencing_token, status, pid, owner_pid, owner_start_id,
                    child_pid, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', NULL, ?, ?, NULL, ?, ?)
                """,
                (
                    session_id,
                    project_id,
                    provider,
                    Role.WORKER.value,
                    parent["mode"],
                    parent_session_id,
                    int(parent["delegation_depth"]) + 1,
                    parent_fencing_token,
                    parent["owner_pid"],
                    parent["owner_start_id"],
                    now,
                    now,
                ),
            )
            tx.execute("UPDATE sessions SET permission_scope = ? WHERE session_id = ?",
                       (permission_scope.value, session_id))
            self.append_event(
                "session.worker_created",
                parent["provider"],
                {
                    "worker_provider": provider,
                    "parent_session_id": parent_session_id,
                    "delegation_depth": int(parent["delegation_depth"]) + 1,
                },
                project_id=project_id,
                session_id=session_id,
                conn=tx,
            )
            row = tx.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        return self._row_to_session(row)

    def transfer_director_lease(
        self,
        project_id: str,
        old_session_id: str,
        new_provider: str,
        reason: str,
        *,
        new_pid: int | None = None,
        require_old_stopped: bool = True,
        directory_identity: str | None = None,
        rebind_task_id: str | None = None,
        rebind_error_kind: ErrorKind | None = None,
        rebind_error_message: str | None = None,
        rebind_increment_retry: bool = False,
        account_switch: bool = False,
        handoff_details: dict[str, Any] | None = None,
        pid_alive_fn: Callable[[int | None], bool] = default_pid_alive,
    ) -> SessionRecord:
        """Atomically fence out old director, transfer lease, and optionally rebind active task."""
        if new_provider == SHARED_READ_DIRECTOR:
            raise ValueError("The shared read pool provider is reserved")
        new_session_id = f"ses-{uuid.uuid4().hex[:12]}"
        now_dt = datetime.now(timezone.utc)
        now = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        expires = (now_dt + timedelta(seconds=3600)).strftime("%Y-%m-%dT%H:%M:%SZ")
        owner_pid = new_pid if new_pid is not None else os.getpid()
        owner_start_id = get_platform().process_start_id(owner_pid)

        reason = sanitize_persisted_text(reason)
        rebind_error_message = safe_error_detail(None, rebind_error_message) or (
            rebind_error_kind.value if rebind_error_kind not in (None, ErrorKind.NONE) else None
        )

        with self.transaction() as tx:
            old_session = tx.execute(
                "SELECT * FROM sessions WHERE session_id = ? AND project_id = ?",
                (old_session_id, project_id),
            ).fetchone()
            if not old_session:
                raise StoreError(f"Old session not found: {old_session_id}")

            lease = tx.execute(
                "SELECT * FROM leases WHERE project_id = ?", (project_id,)
            ).fetchone()
            shared_read = bool(lease and lease["provider"] == SHARED_READ_DIRECTOR)
            if shared_read and lease["session_id"] == old_session_id:
                raise LeaseConflictError("Shared read pool handover requires a member session")
            if not lease or (not shared_read and lease["session_id"] != old_session_id):
                raise FencingTokenError(
                    f"Cannot transfer lease: {old_session_id} does not hold the current lease"
                )

            self._verify_fencing_tx(tx, project_id, old_session_id, int(lease["fencing_token"]))
            if old_session["provider"] == "deliverable-restore":
                raise LeaseConflictError("Refusing handover while deliverable restore is active")
            if tx.execute(
                "SELECT 1 FROM attempts WHERE session_id = ? AND status = 'running'", (old_session_id,)
            ).fetchone() or tx.execute(
                "SELECT 1 FROM sessions WHERE parent_session_id = ? AND role = 'worker' AND status = 'active'",
                (old_session_id,),
            ).fetchone():
                raise LeaseConflictError("Refusing handover while an attempt or worker is active")
            # Check both old child process AND (if different supervisor) old owner process!
            old_owner_row = old_session if shared_read else lease
            old_child = old_owner_row["child_pid"] or old_session["child_pid"]
            session_owner_pid = old_session["owner_pid"] or old_session["pid"]
            old_owner = old_owner_row["owner_pid"] or old_owner_row["pid"] or session_owner_pid
            if old_child is not None and get_platform().is_process_group_alive(old_child):
                raise LeaseConflictError("Refusing handover while the previous child group is live")
            self._verify_project_identity_tx(tx, project_id, directory_identity=directory_identity)
            stale, stale_reason = self._is_lease_stale(old_owner_row, pid_alive_fn, session_owner_pid=session_owner_pid)
            if not stale and not (
                old_owner == os.getpid() == owner_pid
                and compare_process_identity(old_owner_row["owner_start_id"], owner_start_id) is ProcessIdentity.MATCH
            ):
                raise LeaseConflictError("Refusing handover while director ownership is live or uncertain")

            if stale and rebind_task_id is None:
                self._reclaim_session_orphans_tx(tx, project_id, old_session_id, now, stale_reason, verify_only=True)

            next_token = int(lease["fencing_token"]) + (0 if shared_read else 1)
            tx.execute(
                "UPDATE sessions SET status = 'handed_over', child_pid = NULL, updated_at = ? WHERE session_id = ?",
                (now, old_session_id),
            )
            self._insert_director_tx(
                tx, new_session_id, project_id, new_provider, Mode(old_session["mode"]),
                PermissionScope(old_session["permission_scope"]), next_token, owner_pid, owner_start_id, now,
                parent_session_id=lease["session_id"] if shared_read else old_session_id,
            )
            if not shared_read:
                self._activate_lease_tx(
                    tx, project_id, new_session_id, new_provider, next_token, owner_pid, owner_start_id, now, expires,
                )

            # P1-03: Atomically rebind the task to the new session inside the SAME transaction!
            if rebind_task_id is not None:
                t_row = tx.execute(
                    "SELECT * FROM tasks WHERE task_id = ? AND project_id = ?",
                    (rebind_task_id, project_id),
                ).fetchone()
                if not t_row or t_row["session_id"] != old_session_id or t_row["role"] != Role.DIRECTOR.value:
                    raise FencingTokenError("Transfer requires a director task owned by the previous lease")
                if tx.execute("SELECT 1 FROM heartbeat_retries WHERE task_id = ?", (rebind_task_id,)).fetchone():
                    raise FencingTokenError("Heartbeat retry cannot transfer to another lease")
                self._check_task_not_canceled_tx(tx, t_row)
                _validate_task_transition(t_row, TaskStatus.PENDING)
                new_retry = int(t_row["retry_count"]) + (1 if rebind_increment_retry else 0)
                tx.execute(
                    """
                    UPDATE tasks
                    SET status = 'pending', session_id = ?, director_provider = ?,
                        assigned_provider = ?, error_kind = COALESCE(?, error_kind),
                        error_message = COALESCE(?, error_message), retry_count = ?, updated_at = ?
                    WHERE task_id = ?
                    """,
                    (
                        new_session_id,
                        new_provider,
                        new_provider,
                        rebind_error_kind.value if rebind_error_kind else None,
                        rebind_error_message or None,
                        new_retry,
                        now,
                        rebind_task_id,
                    ),
                )
                if account_switch:
                    self._record_account_switch_tx(tx, t_row, new_provider, new_session_id)

            self.append_event(
                "lease.transferred",
                "oksoko.core",
                {
                    **(handoff_details or {}),
                    "from_session": old_session_id,
                    "from_provider": old_session["provider"],
                    "to_session": new_session_id,
                    "to_provider": new_provider,
                    "fencing_token": next_token,
                    "rebind_task_id": rebind_task_id,
                    "reason": reason,
                },
                project_id=project_id,
                session_id=new_session_id,
                task_id=rebind_task_id,
                conn=tx,
            )
            row = tx.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (new_session_id,)
            ).fetchone()
        return self._row_to_session(row)

    def verify_director_lease(
        self, project_id: str, session_id: str, fencing_token: int
    ) -> None:
        conn = self._connect()
        try:
            self._verify_fencing_tx(conn, project_id, session_id, fencing_token)
        finally:
            conn.close()

    def release_session(
        self, session_id: str, status: str = "completed", *, heartbeat: HeartbeatInterruption | None = None,
        exit_evidence: dict[str, Any] | None = None,
    ) -> None:
        """Optionally record a normal release or an observed supervisor exit.

        Pass {"type": "normal_release"} for a clean close without an observed
        process status, or {"type": "observed_supervisor_exit", "exit_code": 0}
        with one integer exit_code, signal number or subprocess returncode.
        """
        session = self.get_session(session_id)
        if session is None or session.status != "active":
            return
        with self._startup_lock(session.project_id):
            receipt = None
            clean_checkout = False
            conn = self._connect()
            try:
                # Fence-check the session before sending signals. The writer
                # transaction below rechecks which groups are still open.
                row = conn.execute("SELECT status FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
                if row is None or row["status"] != "active":
                    return
                sess = self._verify_execution_session_tx(conn, session_id)
                lease = self._project_lease_row(conn, sess["project_id"])
                self._stop_session_groups(conn, session_id, workers_only=lease["provider"] == SHARED_READ_DIRECTOR)
                if heartbeat is not None:
                    spools, _ = self._inspect_orphan_spools(conn, session.project_id, session_id, sess["fencing_token"])
                    receipt = spools.get(heartbeat.attempt_id)
                    if (heartbeat.reason == HeartbeatLoss.CONTENTION_EXHAUSTED and heartbeat.checkout_signature
                            and heartbeat.result_output is None
                            and receipt is not None and receipt.interrupted_by_signal):
                        root = conn.execute("SELECT canonical_path FROM projects WHERE project_id = ?",
                                            (session.project_id,)).fetchone()[0]
                        clean_checkout = clean_checkout_signature(Path(root)) == heartbeat.checkout_signature
            finally:
                conn.close()
            self._release_stopped_session(session_id, status, heartbeat, receipt, clean_checkout,
                                          exit_evidence=exit_evidence)

    def _settle_heartbeat_loss_tx(
        self, tx: sqlite3.Connection, session: sqlite3.Row, heartbeat: HeartbeatInterruption,
        receipt: RecoveredSpool | None, clean_checkout: bool, now: str,
    ) -> None:
        attempt = tx.execute(
            "SELECT * FROM attempts WHERE attempt_id = ? AND session_id = ?",
            (heartbeat.attempt_id, session["session_id"]),
        ).fetchone()
        if not attempt:
            return
        task = tx.execute("SELECT * FROM tasks WHERE task_id = ?", (attempt["task_id"],)).fetchone()
        if (not task or task["session_id"] != session["session_id"] or task["status"] != TaskStatus.RUNNING.value
                or attempt["provider"] != task["assigned_provider"]):
            return

        # A committed success is stronger evidence than an exit receipt. A plain
        # process exit cannot establish provider-level completion or verify delivery.
        if attempt["status"] == "succeeded" and self._verified_attempt_tx(tx, task["task_id"]):
            if not task["cancel_requested"] and task["mode"] == Mode.SOLO.value and not task["worktree_path"]:
                tx.execute(
                    """UPDATE tasks SET status = 'succeeded', result_summary = ?, error_kind = 'none',
                       error_message = NULL, updated_at = ? WHERE task_id = ?""",
                    (attempt["output_summary"], now, task["task_id"]),
                )
            return
        if attempt["status"] != "running":
            return

        result_output = sanitize_persisted_text(heartbeat.result_output)
        spec = self._decode_execution_spec(task["execution_spec_json"])
        retry = bool(
            heartbeat.reason == HeartbeatLoss.CONTENTION_EXHAUSTED and heartbeat.adapter_interrupted
            and result_output is None
            and heartbeat.checkout_signature
            and clean_checkout and receipt is not None and receipt.interrupted_by_signal
            and attempt["launch_authorized"] == attempt["launch_acknowledged"] == 1
            and attempt["pid"] and attempt["pgid"] == attempt["pid"] and attempt["process_start_id"]
            and compare_process_identity(attempt["process_start_id"], attempt["process_start_id"])
                is ProcessIdentity.MATCH
            and not get_platform().is_process_group_alive(attempt["pgid"])
            and task["role"] == Role.DIRECTOR.value and task["mode"] == Mode.SOLO.value
            and not task["cancel_requested"] and not task["has_external_side_effects"]
            and task["worktree_path"] is None and task["deliverable_path"] is None
            and spec and type(spec.get("version")) is int and spec["version"] == 1
            and spec.get("has_external_side_effects") is False and spec.get("subtasks") == []
            and spec.get("working_dir") == task["working_dir"] and not spec.get("source_project_id")
            and (task["permission_scope"] == PermissionScope.READ_ONLY.value
                 or (task["permission_scope"] == PermissionScope.WORKSPACE_WRITE.value
                     and task["idempotent"] == 1 and spec.get("idempotent") is True))
            and not tx.execute("SELECT 1 FROM heartbeat_retries WHERE task_id = ?", (task["task_id"],)).fetchone()
            and not tx.execute(
                """SELECT 1 FROM attempts WHERE task_id = ? AND attempt_id != ?
                   AND (launch_authorized = 1 OR status = 'canceled') LIMIT 1""",
                (task["task_id"], attempt["attempt_id"]),
            ).fetchone()
        )
        if receipt is not None and (result_output is not None or not task["cancel_requested"]):
            self._record_recovered_spool_tx(
                tx, task["project_id"], session["session_id"], task["task_id"], receipt, now,
                "after heartbeat loss", interrupted=retry, result_output=result_output,
            )
        elif result_output is not None:
            tx.execute(
                """UPDATE attempts SET status = 'recovered', error_kind = 'process_error', error_message = ?,
                   output_summary = ?, recovered_output = ?, finished_at = ? WHERE attempt_id = ?""",
                ("Recovered provider output after heartbeat loss", result_output, result_output, now,
                 attempt["attempt_id"]),
            )
        if retry:
            self._verify_project_identity_tx(tx, task["project_id"])
            tx.execute(
                "INSERT INTO heartbeat_retries (task_id, interrupted_attempt_id, checkout_signature) VALUES (?, ?, ?)",
                (task["task_id"], attempt["attempt_id"], heartbeat.checkout_signature),
            )
            tx.execute(
                """UPDATE tasks SET status = 'pending', error_kind = 'process_error', error_message = ?,
                   next_retry_at = NULL, updated_at = ? WHERE task_id = ?""",
                ("Execution stopped after heartbeat loss. One retry is available on resume.", now, task["task_id"]),
            )
        elif (receipt is not None or result_output is not None) and not task["cancel_requested"]:
            tx.execute(
                """UPDATE tasks SET status = 'needs_review', error_kind = 'process_error', error_message = ?,
                   result_summary = COALESCE(NULLIF(result_summary, ''), NULLIF(?, ''), ?),
                   updated_at = ? WHERE task_id = ?""",
                ("Recovered attempt output after heartbeat loss. Operator review required.",
                 result_output, receipt.redacted_stdout if receipt else None, now, task["task_id"]),
            )
        self.append_event(
            "recovery.heartbeat_loss", "oksoko.core",
            {"attempt_id": attempt["attempt_id"], "reason": heartbeat.reason.value, "retry_queued": retry},
            project_id=task["project_id"], session_id=session["session_id"], task_id=task["task_id"], conn=tx,
        )

    def _release_stopped_session(
        self, session_id: str, status: str, heartbeat: HeartbeatInterruption | None = None,
        receipt: RecoveredSpool | None = None, clean_checkout: bool = False,
        *, exit_evidence: dict[str, Any] | None = None,
    ) -> None:
        now = utc_now_iso()
        with self.transaction() as tx:
            sess = tx.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
            if not sess or sess["status"] != "active":
                return
            self._verify_execution_session_tx(tx, session_id)
            lease = self._project_lease_row(tx, sess["project_id"])
            shared_read = lease["provider"] == SHARED_READ_DIRECTOR
            children = tx.execute(
                """SELECT session_id FROM sessions WHERE parent_session_id = ? AND status = 'active'
                   AND (NOT ? OR role = 'worker')""",
                (session_id, shared_read),
            ).fetchall()
            session_ids = [session_id, *(child["session_id"] for child in children)]
            self._stop_session_attempts_tx(tx, session_ids, verify_only=True)
            self._withdraw_refused_launches_tx(tx)
            if heartbeat is not None:
                self._settle_heartbeat_loss_tx(tx, sess, heartbeat, receipt, clean_checkout, now)
            for active_id in session_ids:
                if active_id != session_id:
                    tx.execute(
                        "UPDATE sessions SET status = 'failed', child_pid = NULL, updated_at = ? WHERE session_id = ?",
                        (now, active_id),
                    )
                tx.execute(
                    "UPDATE attempts SET status = CASE WHEN launch_authorized = 1 THEN 'launch_uncertain' ELSE 'failed' END, "
                    "error_kind = 'process_error', error_message = 'process_error', finished_at = ? "
                    "WHERE session_id = ? AND status = 'running'",
                    (now, active_id),
                )
            placeholders = ",".join("?" for _ in session_ids)
            if exit_evidence is not None:
                # Completed tasks have already left the open-task set at normal release.
                task_ids = [row["task_id"] for row in tx.execute(
                    f"SELECT task_id FROM tasks WHERE session_id IN ({placeholders})", session_ids,
                )]
                receipts = {}
                if receipt is not None:
                    recovered = tx.execute(
                        "SELECT task_id FROM attempts WHERE attempt_id = ? AND exit_receipt_sha256 = ?",
                        (receipt.attempt_id, receipt.receipt_sha256),
                    ).fetchone()
                    if recovered:
                        receipts[recovered["task_id"]] = receipt
                self._record_owner_diagnostics_tx(
                    tx, sess, lease, task_ids, now, "normal_release", receipts, exit_evidence=exit_evidence,
                )
            open_tasks = tx.execute(
                f"SELECT task_id, has_external_side_effects, permission_scope, idempotent, "
                f"worktree_path, cancel_requested FROM tasks "
                f"WHERE session_id IN ({placeholders}) AND status IN ('running', 'leased')",
                tuple(session_ids),
            ).fetchall()
            for open_task in open_tasks:
                had_attempt = tx.execute(
                    "SELECT 1 FROM attempts WHERE task_id = ? LIMIT 1", (open_task["task_id"],)
                ).fetchone() is not None
                is_risky = (
                    self._uncertain_launch_tx(tx, open_task["task_id"])
                    or self._verified_attempt_tx(tx, open_task["task_id"])
                    or self._quota_result_recorded_tx(tx, open_task["task_id"])
                    or tx.execute("SELECT 1 FROM heartbeat_retries WHERE task_id = ?",
                                  (open_task["task_id"],)).fetchone() is not None
                    or open_task["worktree_path"] is not None
                    or (
                        had_attempt
                        and (
                            int(open_task["has_external_side_effects"]) == 1
                            or (
                                open_task["permission_scope"] == PermissionScope.WORKSPACE_WRITE.value
                                and int(open_task["idempotent"]) == 0
                            )
                        )
                    )
                )
                closed_task_status = (
                    TaskStatus.CANCELED.value
                    if open_task["cancel_requested"]
                    else TaskStatus.NEEDS_REVIEW.value
                    if is_risky
                    else TaskStatus.FAILED.value
                )
                tx.execute(
                    "UPDATE tasks SET status = ?, error_kind = CASE WHEN error_kind = 'none' THEN 'process_error' ELSE error_kind END, "
                    "error_message = COALESCE(error_message, ?), updated_at = ? WHERE task_id = ?",
                    (closed_task_status, f"Session closed ({status}) while task was active", now, open_task["task_id"]),
                )
            tx.execute(
                "UPDATE sessions SET status = ?, child_pid = NULL, updated_at = ? WHERE session_id = ?",
                (status, now, session_id),
            )
            if sess["role"] == Role.DIRECTOR.value:
                if shared_read:
                    pool_id = lease["session_id"]
                    remaining = self._active_shared_read_members(tx, pool_id)
                    if not remaining:
                        self._close_shared_read_pool_tx(tx, pool_id, "completed", now)
                    elif lease["owner_pid"] == sess["owner_pid"]:
                        member = remaining[0]
                        self._set_shared_read_owner_tx(tx, pool_id, member["owner_pid"], member["owner_start_id"], now)
                else:
                    tx.execute(
                        "UPDATE leases SET active = 0, child_pid = NULL WHERE project_id = ? AND session_id = ?",
                        (sess["project_id"], session_id),
                    )
            self.append_event(
                "session.closed",
                "oksoko.core",
                {"status": status},
                project_id=sess["project_id"],
                session_id=session_id,
                conn=tx,
            )

    def renew_execution_lease(self, session_id: str, ttl_seconds: int = 3600) -> None:
        with self.transaction(busy_timeout_ms=HEARTBEAT_BUSY_TIMEOUT_MS) as tx:
            session = self._verify_execution_session_tx(tx, session_id)
            now = datetime.now(timezone.utc)
            expires = now + timedelta(seconds=ttl_seconds)
            heartbeat = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            lease = self._project_lease_row(tx, session["project_id"])
            tx.execute(
                "UPDATE leases SET heartbeat_at = ?, expires_at = ? WHERE session_id = ?",
                (heartbeat, expires.strftime("%Y-%m-%dT%H:%M:%SZ"), lease["session_id"]),
            )
            if lease["provider"] == SHARED_READ_DIRECTOR:
                member_id = session["parent_session_id"] if session["role"] == Role.WORKER.value else session_id
                tx.execute("UPDATE sessions SET updated_at = ? WHERE session_id = ?", (heartbeat, member_id))

    def update_session_child_pid(self, session_id: str, child_pid: int | None) -> None:
        """Compatibility entry point; only registered process groups may be attached."""
        with self.transaction() as tx:
            self._verify_execution_session_tx(tx, session_id)
            running = tx.execute(
                "SELECT * FROM attempts WHERE session_id = ? AND status = 'running' AND pid IS NOT NULL",
                (session_id,),
            ).fetchall()
            if child_pid is not None:
                if not any(attempt["pid"] == child_pid and attempt["process_start_id"] for attempt in running):
                    raise FencingTokenError("A child process must be registered to an active attempt")
            elif any(get_platform().is_process_group_alive(attempt["pgid"]) for attempt in running):
                raise LeaseConflictError("Cannot clear a live child process")
            tx.execute("UPDATE sessions SET child_pid = ? WHERE session_id = ?", (child_pid, session_id))
            tx.execute("UPDATE leases SET child_pid = ? WHERE session_id = ?", (child_pid, session_id))

    def update_session_pid(self, session_id: str, pid: int | None) -> None:
        self.update_session_child_pid(session_id, pid)

    def get_session(self, session_id: str) -> SessionRecord | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            return self._row_to_session(row) if row else None
        finally:
            conn.close()

    def _active_lease_rows(self, project_id: str | None) -> list[sqlite3.Row]:
        conn = self._connect()
        try:
            return conn.execute(
                """SELECT l.*, COALESCE(s.owner_pid, s.pid) AS session_owner_pid FROM leases l
                   LEFT JOIN sessions s ON s.session_id = l.session_id
                   WHERE l.active = 1 AND (? IS NULL OR l.project_id = ?)
                   ORDER BY l.project_id""",
                (project_id, project_id),
            ).fetchall()
        finally:
            conn.close()

    def inspect_stale_leases(self, project_id: str) -> list[dict[str, Any]]:
        """Inspect lease ownership and recorded orphan groups without recovery or signaling."""
        findings: list[dict[str, Any]] = []
        live_sessions = set()
        legacy_children = set()
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            lease = self._project_lease_row(conn, project_id)
            if lease and lease["active"]:
                session_id = lease["session_id"]
                if lease["provider"] == SHARED_READ_DIRECTOR:
                    live, _ = self._shared_read_owners(conn, session_id, default_pid_alive)
                    stale, reason = not live, "no_live_shared_read_members"
                    live_sessions.update(member["session_id"] for member in live)
                else:
                    stale, reason = self._is_lease_stale(lease)
                if stale:
                    findings.append({"kind": "stale_lease", "session_id": session_id, "reason": reason})
                    if lease["child_pid"]:
                        legacy_children.add((session_id, lease["child_pid"]))
                else:
                    live_sessions.add(session_id)
            sessions = conn.execute(
                """SELECT session_id, parent_session_id, role, status, child_pid FROM sessions
                   WHERE project_id = ?""",
                (project_id,),
            ).fetchall()
            attempts = conn.execute(
                """SELECT a.* FROM attempts a
                   JOIN sessions s ON s.session_id = a.session_id
                   WHERE a.status = 'running' AND s.project_id = ? ORDER BY a.attempt_id""",
                (project_id,),
            ).fetchall()
        finally:
            conn.close()
        healthy_sessions = {
            row["session_id"] for row in sessions
            if row["status"] == "active"
            and (row["parent_session_id"] if row["role"] == Role.WORKER.value else row["session_id"]) in live_sessions
        }
        for row in sessions:
            if row["session_id"] not in healthy_sessions and row["child_pid"]:
                legacy_children.add((row["session_id"], row["child_pid"]))
        recorded_groups = {(attempt["session_id"], attempt["pgid"] or attempt["pid"]) for attempt in attempts}
        for attempt in attempts:
            if attempt["session_id"] in healthy_sessions:
                continue
            try:
                self._stop_attempt_group(attempt, 0, verify_only=True)
            except LeaseConflictError as exc:
                findings.append({
                    "kind": "orphan_process_group", "session_id": attempt["session_id"],
                    "task_id": attempt["task_id"], "pgid": attempt["pgid"] or attempt["pid"], "reason": str(exc),
                })
        for session_id, pgid in sorted(legacy_children - recorded_groups):
            if get_platform().is_process_group_alive(pgid):
                findings.append({
                    "kind": "orphan_process_group", "session_id": session_id, "pgid": pgid,
                    "reason": "Cannot verify ownership of legacy process group",
                })
        return findings

    def reconcile_stale_leases(
        self, pid_alive_fn: Callable[[int | None], bool] = default_pid_alive,
        *, project_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Reconcile stale/expired leases AND orphaned running tasks/attempts per project without holding a global write lock during process termination."""
        recovered: list[dict[str, Any]] = []
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        requested_project = project_id
        for lease in self._active_lease_rows(requested_project):
            project_id = lease["project_id"]
            session_id = lease["session_id"]
            try:
                # Verify shutdown again in the transaction, without signaling under the writer lock.
                recovered_spools: dict[str, Any] = {}
                spool_diagnostics: dict[str, str] = {}
                conn = self._connect()
                try:
                    if not self._stop_stale_director_groups(conn, lease, pid_alive_fn, allow_live_siblings=True):
                        continue
                    if lease["provider"] != SHARED_READ_DIRECTOR:
                        recovered_spools, spool_diagnostics = self._inspect_orphan_spools(
                            conn, project_id, session_id, lease["fencing_token"],
                        )
                finally:
                    conn.close()
                with self.transaction() as tx:
                    cur_lease = self._project_lease_row(tx, project_id)
                    if not cur_lease or not cur_lease["active"] or cur_lease["session_id"] != session_id:
                        continue
                    info = {
                        "project_id": project_id,
                        "session_id": session_id,
                        "stale_owner_pid": cur_lease["owner_pid"] or cur_lease["pid"],
                    }
                    if cur_lease["provider"] == SHARED_READ_DIRECTOR:
                        live, stale = self._shared_read_owners(tx, session_id, pid_alive_fn)
                        orphans = self._reclaim_shared_read_members_tx(tx, cur_lease, stale, now)
                        if live:
                            if not any(self._shared_read_owner_matches(cur_lease, member) for member in live):
                                member = live[0]
                                self._set_shared_read_owner_tx(
                                    tx, session_id, member["owner_pid"], member["owner_start_id"], now,
                                )
                            if not stale:
                                continue
                        else:
                            self._close_shared_read_pool_tx(tx, session_id, "failed", now)
                        reason = "stale_shared_read_members" if live else "no_live_shared_read_members"
                        info.update(stale_members=[member["session_id"] for member, _ in stale],
                                    lease_released=not live)
                    else:
                        cur_stale, reason = self._is_lease_stale(cur_lease, pid_alive_fn)
                        if not cur_stale:
                            continue
                        orphans = self._reclaim_session_orphans_tx(
                            tx, project_id, session_id, now, reason, verify_only=True,
                            recovered_spools=recovered_spools,
                        )
                        if recovered_spools:
                            info["recovered_attempts"] = sorted(recovered_spools)
                        if spool_diagnostics:
                            info["spool_diagnostics"] = spool_diagnostics
                        tx.execute("UPDATE leases SET active = 0, child_pid = NULL WHERE project_id = ?", (project_id,))
                    info.update(reason=reason, orphaned_tasks=orphans)
                    recovered.append(info)
                    self.append_event(
                        "recovery.stale_lease_reconciled",
                        "oksoko.core",
                        info,
                        project_id=project_id,
                        session_id=session_id,
                        conn=tx,
                    )
            except LeaseConflictError as exc:
                self.append_event(
                    "recovery.stale_lease_skipped",
                    "oksoko.core",
                    {"project_id": project_id, "session_id": session_id, "error": str(exc)},
                    project_id=project_id,
                    session_id=session_id,
                )

        # Reconcile any orphaned running tasks whose session is already closed/failed (per task)
        conn = self._connect()
        try:
            stray_tasks = conn.execute(
                """
                SELECT t.task_id, t.project_id, t.session_id, t.has_external_side_effects,
                       t.permission_scope, t.idempotent, t.worktree_path, t.cancel_requested,
                       s.fencing_token
                FROM tasks t
                JOIN sessions s ON s.session_id = t.session_id
                WHERE t.status IN ('running', 'leased') AND s.status != 'active'
                  AND (? IS NULL OR t.project_id = ?)
                """, (requested_project, requested_project),
            ).fetchall()
        finally:
            conn.close()

        for st in stray_tasks:
            conn = self._connect()
            try:
                stray_atts = conn.execute(
                    "SELECT * FROM attempts WHERE session_id = ? AND status = 'running'",
                    (st["session_id"],),
                ).fetchall()
            finally:
                conn.close()
            try:
                from oksoko.attempt_spool import inspect_attempt_spool

                for att in stray_atts:
                    self._stop_attempt_group(att, 0.5)
                stray_recovered: dict[str, Any] = {}
                for att in stray_atts:
                    if att["launch_authorized"]:
                        insp = inspect_attempt_spool(
                            self.db_path.parent,
                            att["attempt_id"],
                            expected_task_id=att["task_id"],
                            expected_fencing_token=st["fencing_token"],
                            expected_pgid=att["pgid"],
                            expected_process_start_id=att["process_start_id"],
                        )
                        if insp.status == "recovered" and insp.recovered is not None:
                            stray_recovered[att["attempt_id"]] = insp.recovered
                with self.transaction() as tx:
                    row = tx.execute(
                        """
                        SELECT t.*, s.child_pid
                        FROM tasks t
                        JOIN sessions s ON s.session_id = t.session_id
                        WHERE t.task_id = ? AND t.session_id = ? AND t.status IN ('running', 'leased') AND s.status != 'active'
                        """,
                        (st["task_id"], st["session_id"]),
                    ).fetchone()
                    if not row:
                        continue
                    self._stop_session_attempts_tx(tx, [row["session_id"]], verify_only=True)
                    self._withdraw_refused_launches_tx(tx)
                    matched_rec = None
                    if stray_recovered:
                        for att in stray_atts:
                            rec = stray_recovered.get(att["attempt_id"])
                            if rec is not None and att["task_id"] == row["task_id"]:
                                tx.execute(
                                    "UPDATE attempts SET status = 'recovered', error_kind = 'process_error', "
                                    "error_message = ?, finished_at = ?, exit_receipt_sha256 = ?, recovered_output = ? "
                                    "WHERE attempt_id = ? AND status = 'running'",
                                    (
                                        f"Recovered orphaned attempt output (exit={rec.returncode}) from closed session",
                                        rec.finished_at or now,
                                        rec.receipt_sha256,
                                        rec.redacted_stdout,
                                        att["attempt_id"],
                                    ),
                                )
                                matched_rec = rec
                                self.append_event(
                                    "recovery.orphan_output_recovered",
                                    "oksoko.core",
                                    {
                                        "attempt_id": att["attempt_id"],
                                        "task_id": row["task_id"],
                                        "returncode": rec.returncode,
                                        "receipt_sha256": rec.receipt_sha256,
                                        "stdout_bytes": rec.stdout_bytes,
                                        "stderr_bytes": rec.stderr_bytes,
                                    },
                                    project_id=row["project_id"],
                                    session_id=row["session_id"],
                                    task_id=row["task_id"],
                                    conn=tx,
                                )
                    if matched_rec is not None and not row["cancel_requested"]:
                        tx.execute(
                            "UPDATE tasks SET status = ?, error_kind = 'process_error', "
                            "error_message = ?, result_summary = COALESCE(NULLIF(result_summary, ''), ?), updated_at = ? "
                            "WHERE task_id = ?",
                            (
                                TaskStatus.NEEDS_REVIEW.value,
                                f"Recovered orphaned attempt output (exit={matched_rec.returncode}); operator review required.",
                                matched_rec.redacted_stdout,
                                now,
                                row["task_id"],
                            ),
                        )
                    else:
                        unstarted = self._unstarted_solo_write_tx(tx, row) and not tx.execute(
                            "SELECT 1 FROM leases WHERE session_id = ? AND child_pid IS NOT NULL",
                            (row["session_id"],),
                        ).fetchone()
                        is_risky = self._orphan_requires_review_tx(tx, row, unstarted)
                        new_status = (TaskStatus.CANCELED.value if row["cancel_requested"] else
                                      TaskStatus.NEEDS_REVIEW.value if is_risky else TaskStatus.PENDING.value)
                        tx.execute(
                            "UPDATE tasks SET status = ?, error_kind = 'process_error', error_message = ?, updated_at = ? WHERE task_id = ?",
                            (new_status,
                             "No agent started. This job is ready to resume." if unstarted and not row["cancel_requested"]
                             else "Recovered orphaned task from closed session", now, row["task_id"]),
                        )
                    tx.execute(
                        "UPDATE attempts SET status = CASE WHEN launch_authorized = 1 THEN 'launch_uncertain' ELSE 'failed' END, "
                        "error_kind = 'process_error', error_message = 'process_error', finished_at = ? "
                        "WHERE task_id = ? AND status = 'running'",
                        (now, row["task_id"]),
                    )
                    recovered.append(
                        {
                            "project_id": row["project_id"],
                            "session_id": row["session_id"],
                            "reason": "orphaned_task_closed_session",
                            "orphaned_tasks": [row["task_id"]],
                            **({"recovered_attempts": sorted(stray_recovered)} if stray_recovered else {}),
                        }
                    )
            except LeaseConflictError as exc:
                self.append_event(
                    "recovery.orphan_task_skipped",
                    "oksoko.core",
                    {"task_id": st["task_id"], "session_id": st["session_id"], "error": str(exc)},
                    project_id=st["project_id"],
                    session_id=st["session_id"],
                    task_id=st["task_id"],
                )
        return recovered

    # --- Tasks, Cross-Process Cancel & Attempts ---

    @staticmethod
    def _decode_execution_spec(raw: str | None) -> dict[str, Any] | None:
        try:
            spec = json.loads(raw) if raw else None
        except (ValueError, TypeError, RecursionError):
            return None
        return spec if isinstance(spec, dict) else None

    @staticmethod
    def _verified_attempt_tx(tx: sqlite3.Connection, task_id: str) -> bool:
        attempt = tx.execute(
            """SELECT a.status, a.completion_verified FROM attempts a
               JOIN tasks t ON t.task_id = a.task_id AND t.session_id = a.session_id
                          AND t.assigned_provider = a.provider
               WHERE a.task_id = ? ORDER BY a.rowid DESC LIMIT 1""",
            (task_id,),
        ).fetchone()
        return bool(attempt and attempt["status"] == "succeeded" and attempt["completion_verified"])

    def _team_evidence_tx(
        self, tx: sqlite3.Connection, task: sqlite3.Row,
    ) -> list[tuple[dict[str, Any], sqlite3.Row | None]] | None:
        spec = self._decode_execution_spec(task["execution_spec_json"])
        plan = team_recipe(spec)
        if plan is None or spec is None or spec["allow_paid_api_fallback"] or (
            spec["idempotent"] != bool(task["idempotent"])
            or spec["has_external_side_effects"] != bool(task["has_external_side_effects"])
            or (spec.get("working_dir") is not None and spec["working_dir"] != task["working_dir"])
            or (
                spec.get("working_subdir") is not None
                and (not isinstance(spec["working_subdir"], str) or "\x00" in spec["working_subdir"])
            )
        ):
            return None
        children = tx.execute("SELECT * FROM tasks WHERE parent_task_id = ?", (task["task_id"],)).fetchall()
        if any(child["role"] != Role.WORKER.value or child["mode"] != Mode.TEAM.value
               or child["project_id"] != task["project_id"] for child in children):
            return None
        by_key = {child["idempotency_key"]: child for child in children}
        recipe = {team_worker_key(task["task_id"], index, item.get("idempotency_key")): item
                  for index, item in enumerate(plan)}
        if len(recipe) != len(plan) or by_key.keys() - recipe.keys():
            return None
        for key, item in recipe.items():
            child = by_key.get(key)
            if not scope_allows(PermissionScope(task["permission_scope"]), PermissionScope(item["permission_scope"])):
                return None
            if child is None:
                continue
            child_spec = self._decode_execution_spec(child["execution_spec_json"])
            requested = (child_spec.get("requested_provider") if child_spec is not None else
                         child["assigned_provider"] if item.get("provider") is not None else None)
            if (
                (child_spec and (child_spec.get("allow_paid_api_fallback") or child_spec.get("subtasks")))
                or child["description"] != item["description"] or child["permission_scope"] != item["permission_scope"]
                or bool(child["mandatory"]) != item["mandatory"]
                or bool(child["idempotent"]) != item["idempotent"]
                or bool(child["has_external_side_effects"]) != (
                    item["has_external_side_effects"] or bool(task["has_external_side_effects"])
                )
                or child["acceptance_criteria"] != (item.get("acceptance_criteria") or "")
                or child["working_dir"] != task["working_dir"] or child["priority"] != task["priority"]
                or requested != item.get("provider")
                or (item.get("timeout_seconds") is not None and child["timeout_seconds"] != item["timeout_seconds"])
            ):
                return None
        if any(child["status"] == TaskStatus.SUCCEEDED.value
               and not self._verified_attempt_tx(tx, child["task_id"]) for child in children):
            return None
        return [(item, by_key.get(key)) for key, item in recipe.items()]

    def _team_ready_tx(self, tx: sqlite3.Connection, task: sqlite3.Row) -> bool:
        if task["role"] != Role.DIRECTOR.value or task["mode"] != Mode.TEAM.value:
            return True
        evidence = self._team_evidence_tx(tx, task)
        return evidence is not None and all(
            not item["mandatory"] if child is None else team_worker_gate(
                TaskStatus(child["status"]), mandatory=item["mandatory"], retained=bool(child["worktree_path"]),
            ) is None for item, child in evidence
        )

    def settle_interrupted_team(self, project_id: str, task_id: str) -> TaskRecord | None:
        """Project a persisted child stop onto an idle director without dispatching anything."""
        with self.transaction() as tx:
            task = tx.execute(
                """SELECT t.* FROM tasks t JOIN sessions s ON s.session_id = t.session_id
                   WHERE t.task_id = ? AND t.project_id = ? AND t.role = 'director' AND t.mode = 'team'
                     AND t.status IN ('pending', 'paused_quota', 'blocked') AND t.cancel_requested = 0
                     AND s.status != 'active'
                     AND NOT EXISTS (SELECT 1 FROM leases WHERE project_id = t.project_id AND active = 1)
                     AND NOT EXISTS (SELECT 1 FROM attempts WHERE task_id = t.task_id AND status = 'running')""",
                (task_id, project_id),
            ).fetchone()
            if task is None:
                return None
            evidence = self._team_evidence_tx(tx, task)
            if evidence is None:
                status, error = TaskStatus.NEEDS_REVIEW, ErrorKind.PROCESS_ERROR
                reason = "TEAM recipe or worker completion requires manual review"
            else:
                for item, child in evidence:
                    if child is None:
                        if item["mandatory"]:
                            return None
                        continue
                    state = TaskStatus(child["status"])
                    status = team_worker_gate(state, mandatory=item["mandatory"], retained=bool(child["worktree_path"]))
                    if status is None:
                        continue
                    if (state in (TaskStatus.PENDING, TaskStatus.PAUSED_QUOTA, TaskStatus.BLOCKED)
                            and not child["worktree_path"]):
                        return None
                    error = ErrorKind.CANCELED if status == TaskStatus.CANCELED else ErrorKind(child["error_kind"])
                    if error == ErrorKind.NONE:
                        error = ErrorKind.PROCESS_ERROR
                    reason = f"Recovered persisted worker outcome: {child['task_id']}={state.value}"
                    if error == ErrorKind.NO_CHANGES:
                        reason = safe_error_detail(error.value, child["error_message"]) or reason
                    break
                else:
                    return None
            tx.execute(
                "UPDATE tasks SET status = ?, error_kind = ?, error_message = ?, next_retry_at = NULL, updated_at = ? "
                "WHERE task_id = ?", (status.value, error.value, reason, utc_now_iso(), task_id),
            )
            self.append_event(
                "recovery.team_settled", "oksoko.core", {"status": status.value, "reason": reason},
                project_id=project_id, session_id=task["session_id"], task_id=task_id, conn=tx,
            )
            return self._row_to_task(tx.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone())

    def completion_verified(self, task_id: str, *, before_dispatch: bool = False) -> bool:
        with self.transaction() as tx:
            task = tx.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            return bool(task and self._team_ready_tx(tx, task)
                        and (before_dispatch or self._verified_attempt_tx(tx, task_id)))

    def block_prompt_replay(self, project_id: str, task_id: str, *, reason: str) -> None:
        """Record prompt review on an idle director before any new dispatch."""
        clean_reason = safe_error_detail(None, reason) or ErrorKind.PROCESS_ERROR.value
        with self.transaction() as tx:
            row = tx.execute(
                """SELECT t.* FROM tasks t JOIN sessions s ON s.session_id = t.session_id
                   WHERE t.project_id = ? AND t.task_id = ? AND t.role = 'director'
                     AND t.status IN ('pending', 'paused_quota', 'blocked') AND t.cancel_requested = 0
                     AND s.status != 'active'
                     AND NOT EXISTS (SELECT 1 FROM leases WHERE project_id = t.project_id AND active = 1)
                     AND NOT EXISTS (SELECT 1 FROM attempts WHERE task_id = t.task_id AND status = 'running')""",
                (project_id, task_id),
            ).fetchone()
            if row is None or (row["status"] == TaskStatus.BLOCKED.value and row["error_message"] == clean_reason):
                return
            _validate_task_transition(row, TaskStatus.BLOCKED)
            tx.execute(
                """UPDATE tasks SET status = 'blocked', error_kind = 'process_error', error_message = ?,
                   next_retry_at = NULL, updated_at = ? WHERE task_id = ?""",
                (clean_reason, utc_now_iso(), task_id),
            )
            self.append_event(
                "recovery.prompt_resubmission_required", "oksoko.core", {"reason": clean_reason},
                project_id=project_id, task_id=task_id, session_id=row["session_id"], conn=tx,
            )

    def quarantine_legacy_team(
        self, task_id: str, project_id: str, *,
        reason: str = "TEAM recipe or worker completion requires manual review",
        block: bool = False,
    ) -> TaskRecord | None:
        """Record review or a retryable block without changing active or terminal work."""
        reason = safe_error_detail(None, reason) or ErrorKind.PROCESS_ERROR.value
        status = TaskStatus.BLOCKED if block else TaskStatus.NEEDS_REVIEW
        with self.transaction() as tx:
            updated = tx.execute(
                """UPDATE tasks SET status = ?, error_kind = 'process_error',
                   error_message = ?, next_retry_at = NULL, updated_at = ?
                   WHERE task_id = ? AND project_id = ? AND role = 'director' AND mode = 'team'
                     AND status IN ('pending', 'paused_quota', 'blocked') AND cancel_requested = 0
                     AND (status != ? OR error_message IS NOT ?)
                     AND session_id NOT IN (SELECT session_id FROM sessions WHERE status = 'active')
                     AND NOT EXISTS (SELECT 1 FROM leases WHERE project_id = tasks.project_id AND active = 1)
                     AND NOT EXISTS (SELECT 1 FROM attempts WHERE task_id = tasks.task_id AND status = 'running')""",
                (status.value, reason, utc_now_iso(), task_id, project_id, status.value, reason),
            )
            if not updated.rowcount:
                return None
            row = tx.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            self.append_event(
                "recovery.task_blocked" if block else "recovery.team_review", "oksoko.core", {"reason": reason},
                project_id=project_id, task_id=task_id, session_id=row["session_id"], conn=tx,
            )
            return self._row_to_task(row)

    def _row_to_task(self, row: sqlite3.Row) -> TaskRecord:
        spec_raw = row["execution_spec_json"] if "execution_spec_json" in row.keys() else None
        spec = self._decode_execution_spec(spec_raw)
        return TaskRecord(
            task_id=row["task_id"],
            project_id=row["project_id"],
            session_id=row["session_id"],
            parent_task_id=row["parent_task_id"],
            director_provider=row["director_provider"],
            assigned_provider=row["assigned_provider"],
            role=Role(row["role"]),
            mode=Mode(row["mode"]),
            priority=TaskPriority(row["priority"]),
            permission_scope=PermissionScope(row["permission_scope"]),
            description=row["description"],
            acceptance_criteria=row["acceptance_criteria"],
            working_dir=row["working_dir"],
            status=TaskStatus(row["status"]),
            idempotency_key=row["idempotency_key"],
            timeout_seconds=int(row["timeout_seconds"]),
            retry_budget=int(row["retry_budget"]),
            retry_count=int(row["retry_count"]),
            has_external_side_effects=bool(row["has_external_side_effects"]),
            next_retry_at=row["next_retry_at"],
            result_summary=row["result_summary"],
            error_kind=ErrorKind(row["error_kind"]),
            error_message=row["error_message"],
            worktree_path=row["worktree_path"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            cancel_requested=bool(row["cancel_requested"]) if "cancel_requested" in row.keys() else False,
            execution_spec=spec,
            idempotent=bool(row["idempotent"]) if "idempotent" in row.keys() else False,
            mandatory=bool(row["mandatory"]) if "mandatory" in row.keys() else True,
            deliverable_path=row["deliverable_path"] if "deliverable_path" in row.keys() else None,
            account_switch=json.loads(row["account_switch_json"]) if row["account_switch_json"] else None,
        )

    def find_task_by_idempotency_key(
        self, project_id: str, idempotency_key: str
    ) -> TaskRecord | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND idempotency_key = ?",
                (project_id, idempotency_key),
            ).fetchone()
            return self._row_to_task(row) if row else None
        finally:
            conn.close()

    def task_status_by_key(self, project_id: str, key: str) -> tuple[TaskRecord | None, bool]:
        """Read the exact task alongside its current fenced owner in one snapshot."""
        conn = self._connect()
        try:
            row = conn.execute(
                """SELECT t.*, l.active AS lease_active,
                          CASE WHEN l.provider = :shared THEN d.owner_pid ELSE l.owner_pid END AS owner_pid,
                          CASE WHEN l.provider = :shared THEN d.owner_start_id ELSE l.owner_start_id END AS owner_start_id,
                          CASE WHEN l.provider = :shared THEN d.pid ELSE l.pid END AS pid,
                          COALESCE(d.owner_pid, d.pid) AS session_owner_pid
                   FROM tasks t
                   JOIN sessions s ON s.session_id = t.session_id
                   LEFT JOIN sessions d ON d.session_id = CASE WHEN s.role = 'worker'
                     THEN s.parent_session_id ELSE s.session_id END AND d.status = 'active'
                   LEFT JOIN leases l ON l.project_id = t.project_id AND s.status = 'active' AND l.active = 1
                     AND l.fencing_token = s.fencing_token
                     AND ((l.provider != :shared AND l.session_id = d.session_id)
                       OR (l.provider = :shared AND l.session_id = d.parent_session_id
                           AND d.permission_scope IN ('read_only', 'chat_only')))
                   WHERE t.project_id = :project AND t.idempotency_key = :key""",
                {"shared": SHARED_READ_DIRECTOR, "project": project_id, "key": key},
            ).fetchone()
            if row is None:
                return None, False
            return self._row_to_task(row), bool(row["lease_active"] and not self._is_lease_stale(row)[0])
        finally:
            conn.close()

    def _claim_team_keys(self, tx: sqlite3.Connection, project_id: str, parent_id: str,
                         parent_key: str, execution_spec: dict[str, Any] | None) -> None:
        recipe = team_recipe(execution_spec)
        if recipe is None:
            raise TaskAdmissionError("Invalid TEAM execution recipe")
        keys = [team_worker_key(parent_id, index, item.get("idempotency_key"))
                for index, item in enumerate(recipe)]
        if parent_key in keys or len(set(keys)) != len(keys):
            raise TaskAdmissionError("TEAM task idempotency keys must be distinct")
        for key in keys:
            task = tx.execute(
                "SELECT role, parent_task_id FROM tasks WHERE project_id = ? AND idempotency_key = ?",
                (project_id, key),
            ).fetchone()
            if task is not None and (task["role"] != Role.WORKER.value or task["parent_task_id"] != parent_id):
                raise TaskAdmissionError("TEAM worker idempotency key belongs to a different task")
            tx.execute("INSERT INTO team_key_claims VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                       (project_id, key, parent_id))
            claim = tx.execute(
                "SELECT parent_task_id FROM team_key_claims WHERE project_id = ? AND idempotency_key = ?",
                (project_id, key),
            ).fetchone()
            if claim["parent_task_id"] != parent_id:
                raise TaskAdmissionError("TEAM worker idempotency key is reserved by a different task")

    def create_task(
        self,
        *,
        project_id: str,
        session_id: str,
        director_provider: str,
        assigned_provider: str,
        role: Role,
        mode: Mode,
        description: str,
        working_dir: str,
        parent_task_id: str | None = None,
        priority: TaskPriority = TaskPriority.NORMAL,
        permission_scope: PermissionScope = PermissionScope.READ_ONLY,
        acceptance_criteria: str = "",
        idempotency_key: str | None = None,
        timeout_seconds: int = 600,
        retry_budget: int = 2,
        has_external_side_effects: bool = False,
        idempotent: bool = False,
        mandatory: bool = True,
        execution_spec: dict[str, Any] | None = None,
        worktree_path: str | None = None,
        external_job_id: str | None = None,
        rerun_of: str | None = None,
        from_checkpoint_id: str | None = None,
        director: DirectorAdmission | None = None,
    ) -> tuple[TaskRecord, bool]:
        """Create a task idempotently. Returns (task, created_new)."""
        validate_task_timeout(timeout_seconds)
        if timeout_seconds is None or type(retry_budget) is not int or not 0 <= retry_budget <= MAX_SQLITE_INTEGER:
            raise ValueError("Invalid task timeout or retry budget")
        if not isinstance(working_dir, str) or not working_dir or "\x00" in working_dir:
            raise TaskAdmissionError("Invalid task working directory")
        idem = idempotency_key or f"idem-{uuid.uuid4().hex[:16]}"
        task_id = f"tsk-{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        safe_desc = redact_secrets(description)
        safe_criteria = redact_secrets(acceptance_criteria)
        clean_spec = sanitize_execution_spec(execution_spec, working_dir=working_dir)
        spec_json = json.dumps(clean_spec, sort_keys=True) if clean_spec is not None else None

        with self._admission_transaction(director, project_id, director_provider, target=assigned_provider) as tx:
            if rerun_of is not None and tx.execute(
                "SELECT 1 FROM tasks WHERE project_id = ? AND task_id = ?", (project_id, rerun_of),
            ).fetchone() is None:
                raise TaskAdmissionError("Original task not found in the requested project")
            session = self._verify_execution_session_tx(
                tx, session_id, require_exclusive=has_external_side_effects or rerun_of is not None,
            )
            if session["project_id"] != project_id or session["role"] != role.value:
                raise FencingTokenError("Task does not match its execution session")
            if not scope_allows(PermissionScope(session["permission_scope"]), permission_scope):
                raise FencingTokenError("Task scope exceeds its execution session authorization")
            if external_job_id is not None:
                receipt = tx.execute(
                    "SELECT * FROM external_job_receipts WHERE job_id = ? AND project_id = ?",
                    (external_job_id, project_id),
                ).fetchone()
                if receipt is not None and receipt["status"] == "canceled":
                    raise TaskCanceledError("External job was canceled before dispatch")
                if (receipt is None or receipt["status"] != "claimed" or receipt["task_id"] is not None
                        or receipt["runner_pid"] != os.getpid() or receipt["worker_profile"] != assigned_provider
                        or receipt["request_sha256"] != hashlib.sha256(description.encode("utf-8")).hexdigest()
                        or director_provider != EXTERNAL_DIRECTOR_PROVIDER or session["provider"] != assigned_provider
                        or idem != external_job_id
                        or role != Role.WORKER or parent_task_id is not None
                        or mode != Mode.TEAM or permission_scope != PermissionScope.READ_ONLY
                        or priority != TaskPriority.NORMAL or retry_budget or idempotent or has_external_side_effects):
                    raise TaskAdmissionError("Task does not match the claimed external job")
            elif director_provider == EXTERNAL_DIRECTOR_PROVIDER:
                raise TaskAdmissionError("External task requires a claimed job receipt")
            if role == Role.DIRECTOR and parent_task_id is not None:
                raise FencingTokenError("Director task cannot have a worker parent")
            if role == Role.WORKER and parent_task_id is not None:
                parent = tx.execute("SELECT * FROM tasks WHERE task_id = ?", (parent_task_id,)).fetchone()
                if (not parent or parent["session_id"] != session["parent_session_id"]
                        or parent["role"] != Role.DIRECTOR.value):
                    raise FencingTokenError("Worker task is not bound to the active parent")
                self._check_task_not_canceled_tx(tx, parent)
                if not scope_allows(PermissionScope(parent["permission_scope"]), permission_scope):
                    raise FencingTokenError("Worker scope exceeds its parent task authorization")
                if parent["has_external_side_effects"] and not has_external_side_effects:
                    raise FencingTokenError("Worker side-effect policy is weaker than its parent")
            claim = tx.execute(
                "SELECT parent_task_id FROM team_key_claims WHERE project_id = ? AND idempotency_key = ?",
                (project_id, idem),
            ).fetchone()
            if claim is not None and (role != Role.WORKER or claim["parent_task_id"] != parent_task_id):
                raise TaskAdmissionError("Idempotency key is reserved for a TEAM worker")
            recipe = self._decode_execution_spec(spec_json)
            is_team_recipe = role == Role.DIRECTOR and mode == Mode.TEAM and team_recipe(recipe) is not None
            existing = tx.execute(
                "SELECT * FROM tasks WHERE project_id = ? AND idempotency_key = ?",
                (project_id, idem),
            ).fetchone()
            if existing:
                if rerun_of is not None:
                    raise TaskAdmissionError("A re-run requires a fresh idempotency key")
                if external_job_id is not None:
                    raise TaskAdmissionError("External job ID is already in use by another task")
                existing_spec = self._decode_execution_spec(existing["execution_spec_json"])
                fields = (
                    safe_desc,
                    safe_criteria,
                    _execution_spec_free_text_json(recipe),
                    existing["description"],
                    existing["acceptance_criteria"],
                    _execution_spec_free_text_json(existing_spec),
                )
                if any(field and REDACTION_PREFIX in field for field in fields):
                    raise TaskAdmissionError("Stored prompt needs manual review before another execution")
                if (role == Role.DIRECTOR and existing_spec is not None and recipe is not None
                        and existing_spec.get("effort") != recipe.get("effort")):
                    raise EffortBindingError("Idempotency key is already bound to a different effort")
                compatible_spec = existing_spec == recipe
                if (role == Role.DIRECTOR and existing_spec is not None and recipe is not None
                        and recipe.get("version") == 1 and existing_spec.get("version", 1) == 1):
                    compatible_spec = compatible_spec or _legacy_director_recipe(existing_spec, existing) == recipe
                elif role == Role.WORKER and existing_spec is None and recipe is not None:
                    compatible_spec = recipe in (
                        {"requested_provider": None}, {"requested_provider": existing["assigned_provider"]},
                    )
                if (existing["role"] != role.value or existing["parent_task_id"] != parent_task_id
                    or existing["mode"] != mode.value or existing["permission_scope"] != permission_scope.value
                    or existing["description"] != safe_desc or existing["acceptance_criteria"] != safe_criteria
                    or existing["priority"] != priority.value or existing["working_dir"] != working_dir
                    or existing["timeout_seconds"] != timeout_seconds
                    or (existing["execution_spec_json"] is not None and existing_spec is None)
                    or not compatible_spec
                    or bool(existing["has_external_side_effects"]) != has_external_side_effects
                    or bool(existing["idempotent"]) != idempotent
                    or bool(existing["mandatory"]) != mandatory):
                    raise TaskAdmissionError("Idempotency key is bound to a different task")
                if is_team_recipe:
                    self._claim_team_keys(tx, project_id, existing["task_id"], idem, recipe)
                return self._row_to_task(existing), False

            tx.execute(
                """
                INSERT INTO tasks(
                    task_id, project_id, session_id, parent_task_id, director_provider,
                    assigned_provider, role, mode, priority, permission_scope,
                    description, acceptance_criteria, working_dir, status,
                    idempotency_key, timeout_seconds, retry_budget, retry_count,
                    has_external_side_effects, idempotent, mandatory, cancel_requested,
                    execution_spec_json, deliverable_path,
                    next_retry_at, result_summary,
                    error_kind, error_message, worktree_path, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, 0, ?, NULL, NULL, NULL, 'none', NULL, ?, ?, ?)
                """,
                (
                    task_id,
                    project_id,
                    session_id,
                    parent_task_id,
                    director_provider,
                    assigned_provider,
                    role.value,
                    mode.value,
                    priority.value,
                    permission_scope.value,
                    safe_desc,
                    safe_criteria,
                    working_dir,
                    TaskStatus.PENDING.value,
                    idem,
                    timeout_seconds,
                    retry_budget,
                    int(has_external_side_effects),
                    int(idempotent),
                    int(mandatory),
                    spec_json,
                    worktree_path,
                    now,
                    now,
                ),
            )
            if external_job_id is not None:
                tx.execute("UPDATE external_job_receipts SET task_id = ? WHERE job_id = ?", (task_id, external_job_id))
            if is_team_recipe:
                self._claim_team_keys(tx, project_id, task_id, idem, recipe)
            self.append_event(
                "task.created",
                director_provider,
                {
                    "assigned_provider": assigned_provider,
                    "role": role.value,
                    "mode": mode.value,
                    "priority": priority.value,
                    "permission_scope": permission_scope.value,
                    "idempotency_key": idem,
                    "mandatory": mandatory,
                },
                project_id=project_id,
                session_id=session_id,
                task_id=task_id,
                conn=tx,
            )
            if rerun_of is not None:
                self.append_event(
                    "task.rerun_of", "oksoko.core",
                    {"original_task_id": rerun_of, "checkpoint_id": from_checkpoint_id},
                    project_id=project_id, session_id=session_id, task_id=task_id, conn=tx,
                )
            row = tx.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return self._row_to_task(row), True

    def transition_task(
        self,
        task_id: str,
        new_status: TaskStatus,
        *,
        assigned_provider: str | None = None,
        session_id: str | None = None,
        director_provider: str | None = None,
        result_summary: str | None = None,
        error_kind: ErrorKind | None = None,
        error_message: str | None = None,
        next_retry_at: str | None = None,
        increment_retry: bool = False,
        account_switch: bool = False,
        worktree_path: str | None = None,
        clear_worktree: bool = False,
        completion_checkpoint: CheckpointRecord | None = None,
        deliverable_path: str | None = None,
        deliverable_manifest_sha256: str | None = None,
        delivery_proof: dict[str, Any] | None = None,
        observed_changes: dict[str, Any] | None = None,
        retained_checkout: bool = False,
        heartbeat_checkout_signature: str | None = None,
        expected_session_id: str | None = None,
        expected_fencing_token: int | None = None,
    ) -> TaskRecord:
        now = utc_now_iso()
        clean_result = sanitize_persisted_text(result_summary)
        clean_error = safe_error_detail(None, error_message)
        checkpoint_values = self._checkpoint_values(completion_checkpoint) if completion_checkpoint else None
        with self.transaction() as tx:
            row = tx.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not row:
                raise StoreError(f"Task not found: {task_id}")
            if expected_session_id is None or expected_fencing_token is None:
                raise FencingTokenError("Task transition requires director fencing credentials")
            self._verify_fencing_tx(
                tx, row["project_id"], expected_session_id, expected_fencing_token,
                require_exclusive=(row["permission_scope"] == PermissionScope.WORKSPACE_WRITE.value
                                   or bool(row["has_external_side_effects"])
                                   or (session_id is not None and session_id != row["session_id"])),
            )
            execution = self._verify_execution_session_tx(tx, session_id or row["session_id"])
            director_id = (execution["parent_session_id"] if execution["role"] == Role.WORKER.value
                           else execution["session_id"])
            if director_id != expected_session_id or execution["role"] != row["role"]:
                raise FencingTokenError("Task transition targets another execution session")
            current = TaskStatus(row["status"])
            if session_id and session_id != row["session_id"]:
                previous = tx.execute("SELECT status, fencing_token FROM sessions WHERE session_id = ?",
                                      (row["session_id"],)).fetchone()
                if (previous and previous["status"] == "active") or current not in (
                    TaskStatus.PENDING, TaskStatus.PAUSED_QUOTA, TaskStatus.BLOCKED,
                ):
                    raise FencingTokenError("Task cannot be rebound from its current execution")
                recovery = tx.execute(
                    "SELECT * FROM heartbeat_retries WHERE task_id = ?", (task_id,),
                ).fetchone()
                if recovery is not None:
                    self._check_task_not_canceled_tx(tx, row)
                    interrupted = tx.execute(
                        "SELECT session_id, status FROM attempts WHERE attempt_id = ? AND task_id = ?",
                        (recovery["interrupted_attempt_id"], task_id),
                    ).fetchone()
                    if (current != TaskStatus.PENDING or new_status != TaskStatus.PENDING
                            or recovery["retry_session_id"] is not None or previous is None
                            or execution["fencing_token"] <= previous["fencing_token"] or interrupted is None
                            or interrupted["session_id"] != row["session_id"] or interrupted["status"] != "interrupted"):
                        raise FencingTokenError("Heartbeat retry requires a fresh director lease")
                    if heartbeat_checkout_signature != recovery["checkout_signature"]:
                        tx.execute(
                            """UPDATE tasks SET status = 'needs_review', error_kind = 'process_error',
                               error_message = ?, updated_at = ? WHERE task_id = ?""",
                            ("Checkout changed or could not be verified before heartbeat retry.", now, task_id),
                        )
                        reviewed = tx.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
                        return self._row_to_task(reviewed)
                    tx.execute("UPDATE heartbeat_retries SET retry_session_id = ? WHERE task_id = ?",
                               (session_id, task_id))
                    new_status = TaskStatus.RUNNING
                    self.append_event(
                        "recovery.heartbeat_retry_claimed", "oksoko.core", {"attempt_id": recovery["interrupted_attempt_id"]},
                        project_id=row["project_id"], session_id=session_id, task_id=task_id, conn=tx,
                    )
            # A concurrent cancel may have finalized the attempt before the
            # fenced executor could report that its checkout was changed.
            retained_review = (
                retained_checkout and new_status == TaskStatus.NEEDS_REVIEW
                and row["permission_scope"] == PermissionScope.WORKSPACE_WRITE.value
                and row["worktree_path"] and row["assigned_provider"] == "opencode"
                and row["cancel_requested"] and current in (TaskStatus.RUNNING, TaskStatus.CANCELED)
            )
            if not retained_review:
                if new_status != TaskStatus.CANCELED:
                    self._check_task_not_canceled_tx(tx, row)
                _validate_task_transition(row, new_status)
            if current == new_status and not VALID_TASK_TRANSITIONS[current]:
                return self._row_to_task(row)
            if tx.execute(
                "SELECT 1 FROM attempts WHERE task_id = ? AND status = 'running'", (task_id,),
            ).fetchone():
                raise LeaseConflictError("Task has an open execution attempt")
            if new_status == TaskStatus.SUCCEEDED and (
                not self._verified_attempt_tx(tx, task_id) or not self._team_ready_tx(tx, row)
            ):
                raise StoreError("Task lacks verified completion evidence")
            released_agy_worktree = (
                clear_worktree and current == new_status == TaskStatus.RUNNING
                and is_agy_provider_name(row["assigned_provider"]) and row["worktree_path"] is not None
                and (row["role"] == Role.DIRECTOR.value
                     or row["permission_scope"] != PermissionScope.WORKSPACE_WRITE.value)
                and not self._uncertain_launch_tx(tx, task_id)
            )
            if clear_worktree and not released_agy_worktree and (
                                   new_status not in (TaskStatus.PAUSED_QUOTA, TaskStatus.BLOCKED, TaskStatus.FAILED)
                                   or tx.execute(
                                       "SELECT 1 FROM attempts WHERE task_id = ? AND launch_authorized = 1",
                                       (task_id,),
                                   ).fetchone()):
                raise StoreError("Cannot clear the path of a retained or launched worktree")
            if completion_checkpoint is not None:
                cp = completion_checkpoint
                if (new_status != TaskStatus.SUCCEEDED or row["role"] != Role.DIRECTOR.value
                        or cp.project_id != row["project_id"] or cp.task_id != task_id
                        or cp.session_id != expected_session_id or cp.director_provider != row["assigned_provider"]):
                    raise FencingTokenError("Completion checkpoint is outside the executing task")
                self._insert_checkpoint_tx(tx, checkpoint_values, pending=True)
            new_retry = int(row["retry_count"]) + (1 if increment_retry else 0)
            tx.execute(
                """
                UPDATE tasks
                SET status = ?,
                    assigned_provider = COALESCE(?, assigned_provider),
                    session_id = COALESCE(?, session_id),
                    director_provider = COALESCE(?, director_provider),
                    result_summary = COALESCE(?, result_summary),
                    error_kind = COALESCE(?, error_kind),
                    error_message = ?,
                    next_retry_at = ?,
                    retry_count = ?,
                    worktree_path = CASE WHEN ? THEN NULL ELSE COALESCE(?, worktree_path) END,
                    deliverable_path = COALESCE(?, deliverable_path),
                    updated_at = ?
                WHERE task_id = ?
                """,
                (
                    new_status.value,
                    assigned_provider,
                    session_id,
                    director_provider,
                    clean_result,
                    error_kind.value if error_kind is not None else None,
                    None if new_status == TaskStatus.SUCCEEDED else (
                        clean_error if clean_error is not None else (
                            (error_kind.value if error_kind != ErrorKind.NONE else None)
                            if error_kind is not None else row["error_message"]
                        )
                    ),
                    next_retry_at,
                    new_retry,
                    clear_worktree,
                    worktree_path,
                    deliverable_path,
                    now,
                    task_id,
                ),
            )
            self.append_event(
                "task.transitioned",
                assigned_provider or row["assigned_provider"],
                {
                    "from": current.value,
                    "to": new_status.value,
                    "error_kind": error_kind.value if error_kind else row["error_kind"],
                    "retry_count": new_retry,
                    **({"manifest_sha256": deliverable_manifest_sha256} if deliverable_manifest_sha256 else {}),
                    **({"checkpoint_id": completion_checkpoint.checkpoint_id} if completion_checkpoint else {}),
                    **({"observed_changes": observed_changes} if observed_changes else {}),
                    **({"proof": delivery_proof} if deliverable_manifest_sha256 and delivery_proof else {}),
                },
                project_id=row["project_id"],
                session_id=session_id or row["session_id"],
                task_id=task_id,
                conn=tx,
            )
            if account_switch and assigned_provider and assigned_provider != row["assigned_provider"]:
                self._record_account_switch_tx(tx, row, assigned_provider, session_id or row["session_id"])
            updated = tx.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return self._row_to_task(updated)

    def _record_account_switch_tx(
        self, tx: sqlite3.Connection, task: sqlite3.Row, target: str, session_id: str,
    ) -> None:
        switch = {"from": task["assigned_provider"], "to": target}
        tx.execute("UPDATE tasks SET account_switch_json = ? WHERE task_id = ?",
                   (json.dumps(switch), task["task_id"]))
        self.append_event(
            "task.account_switched", "oksoko.core", switch, project_id=task["project_id"],
            session_id=session_id, task_id=task["task_id"], conn=tx,
        )

    def request_task_cancel(self, task_id: str, *, project_id: str | None = None) -> TaskRecord:
        """Order durable cancellation against the project's pending gate release."""
        task = self.get_task(task_id)
        if task is None:
            raise StoreError(f"Task not found: {task_id}")
        if project_id is not None and task.project_id != project_id:
            raise FencingTokenError(f"Task {task_id} does not belong to project {project_id}")
        with self._startup_lock(task.project_id):
            return self._request_task_cancel_locked(task_id, project_id=project_id)

    def _request_task_cancel_locked(self, task_id: str, *, project_id: str | None) -> TaskRecord:
        now = utc_now_iso()
        with self.transaction() as tx:
            row = tx.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not row:
                raise StoreError(f"Task not found: {task_id}")
            if project_id is not None and row["project_id"] != project_id:
                raise FencingTokenError(
                    f"Task {task_id} does not belong to project {project_id}"
                )
            if row["status"] in (
                TaskStatus.SUCCEEDED.value,
                TaskStatus.FAILED.value,
                TaskStatus.CANCELED.value,
            ):
                return self._row_to_task(row)
            tx.execute(
                """UPDATE tasks SET cancel_requested = 1, updated_at = ?
                   WHERE (task_id = ? OR parent_task_id = ?)
                     AND status NOT IN ('succeeded', 'failed', 'canceled')""",
                (now, task_id, task_id),
            )
            self.append_event(
                "task.cancel_requested",
                "oksoko.cli",
                {"task_id": task_id},
                project_id=row["project_id"],
                session_id=row["session_id"],
                task_id=task_id,
                conn=tx,
            )
            updated = tx.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return self._row_to_task(updated)

    def finalize_task_cancel(self, task_id: str) -> TaskRecord:
        now = utc_now_iso()
        with self.transaction() as tx:
            task = tx.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not task or not task["cancel_requested"]:
                raise StoreError("Task cancellation was not requested")
            attempts = tx.execute(
                """SELECT a.* FROM attempts a JOIN tasks t ON t.task_id = a.task_id
                   WHERE (t.task_id = ? OR t.parent_task_id = ?) AND a.status = 'running'
                     AND t.cancel_requested = 1""",
                (task_id, task_id),
            ).fetchall()
            for attempt in attempts:
                self._stop_attempt_group(attempt, 0, verify_only=True)
            groups = {attempt["pgid"] or attempt["pid"] for attempt in attempts}
            children = tx.execute(
                """SELECT DISTINCT s.child_pid FROM sessions s JOIN tasks t ON s.session_id = t.session_id
                   WHERE (t.task_id = ? OR t.parent_task_id = ?) AND t.cancel_requested = 1
                     AND s.child_pid IS NOT NULL""", (task_id, task_id),
            ).fetchall()
            for row in children:
                pid = row["child_pid"]
                if pid not in groups and get_platform().is_process_group_alive(pid):
                    raise LeaseConflictError(f"Cannot verify ownership of legacy process group {pid}")
            for attempt in attempts:
                tx.execute(
                    """UPDATE attempts SET status = 'canceled', error_kind = 'canceled', error_message = 'canceled',
                       completion_verified = 0, finished_at = ? WHERE attempt_id = ?""",
                    (now, attempt["attempt_id"]),
                )
                group = attempt["pgid"] or attempt["pid"]
                tx.execute("UPDATE sessions SET child_pid = NULL WHERE session_id = ? AND child_pid = ?",
                           (attempt["session_id"], group))
                tx.execute("UPDATE leases SET child_pid = NULL WHERE session_id = ? AND child_pid = ?",
                           (attempt["session_id"], group))
            tx.execute(
                """UPDATE tasks SET status = 'canceled', error_kind = 'canceled',
                   error_message = 'Canceled by user', updated_at = ?
                   WHERE (task_id = ? OR parent_task_id = ?)
                     AND cancel_requested = 1
                     AND NOT (status = 'needs_review' AND assigned_provider IS 'opencode'
                              AND permission_scope = 'workspace_write' AND worktree_path IS NOT NULL)
                     AND status IN ('pending', 'leased', 'running', 'paused_quota', 'blocked', 'needs_review')""",
                (now, task_id, task_id),
            )
            return self._row_to_task(tx.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone())

    def is_task_cancel_requested(self, task_id: str) -> bool:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT cancel_requested, status, parent_task_id FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if not row:
                return False
            if int(row["cancel_requested"]) == 1 or row["status"] == TaskStatus.CANCELED.value:
                return True
            if row["parent_task_id"]:
                prow = conn.execute(
                    "SELECT cancel_requested, status FROM tasks WHERE task_id = ?",
                    (row["parent_task_id"],),
                ).fetchone()
                if prow and (
                    int(prow["cancel_requested"]) == 1 or prow["status"] == TaskStatus.CANCELED.value
                ):
                    return True
            return False
        finally:
            conn.close()

    def stop_canceled_task_processes(self, task_id: str, grace_seconds: float) -> None:
        conn = self._connect()
        try:
            attempts = conn.execute(
                """SELECT a.* FROM attempts a JOIN tasks t ON a.task_id = t.task_id
                   WHERE (t.task_id = ? OR t.parent_task_id = ?) AND a.status = 'running'
                     AND t.cancel_requested = 1""",
                (task_id, task_id),
            ).fetchall()
        finally:
            conn.close()
        self._stop_attempt_groups(attempts, grace_seconds)

    def is_pid_in_active_worker_tree(self, pids: list[int]) -> bool:
        """Return True if any PID/PGID in `pids` matches an active running WORKER attempt."""
        if self._allow_missing and not self._db_ready_if_exists():
            return False
        clean = sorted({int(p) for p in pids if isinstance(p, int) and p > 0})
        if not clean:
            return False
        ph = ",".join("?" for _ in clean)
        conn = self._connect()
        try:
            row = conn.execute(
                f"""SELECT 1 FROM attempts a
                    JOIN sessions s ON s.session_id = a.session_id
                    WHERE a.status = 'running' AND s.role = 'worker'
                      AND (a.pid IN ({ph}) OR a.pgid IN ({ph}))
                    LIMIT 1""",
                (*clean, *clean),
            ).fetchone()
            return row is not None
        finally:
            conn.close()

    def get_active_attempt_pgids(self, task_id: str) -> list[int]:
        """Return all active running PGIDs/PIDs for `task_id` and its child tasks."""
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT a.pgid, a.pid
                FROM attempts a
                JOIN tasks t ON t.task_id = a.task_id
                WHERE (t.task_id = ? OR t.parent_task_id = ?) AND a.status = 'running'
                """,
                (task_id, task_id),
            ).fetchall()
            pgids: list[int] = []
            for r in rows:
                g = r["pgid"] if r["pgid"] is not None else r["pid"]
                if g is not None and g > 0 and g not in pgids:
                    pgids.append(int(g))
            return pgids
        finally:
            conn.close()

    def get_task(self, task_id: str, *, project_id: str | None = None) -> TaskRecord | None:
        conn = self._connect()
        try:
            sql = "SELECT * FROM tasks WHERE task_id = ?"
            if project_id is None:
                row = conn.execute(sql, (task_id,)).fetchone()
            else:
                row = conn.execute(sql + " AND project_id = ?", (task_id, project_id)).fetchone()
            return self._row_to_task(row) if row else None
        finally:
            conn.close()

    @staticmethod
    def _continuity_receipt(row: sqlite3.Row) -> ContinuityReceipt:
        return ContinuityReceipt(
            row["receipt_id"], ContinuityState(row["state"]), row["binding_digest"],
            row["account_digest"], row["thread_id"], row["turn_id"], row["sequence"], row["updated_at"],
        )

    @staticmethod
    def _continuity_key(idempotency_key: str) -> str:
        if not isinstance(idempotency_key, str) or not 0 < len(idempotency_key) <= 1024:
            raise ValueError("A bounded idempotency key is required for warm Codex turns")
        return hashlib.sha256(idempotency_key.encode()).hexdigest()

    @staticmethod
    def _latest_continuity_row(conn: sqlite3.Connection, key_digest: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM continuity_receipts WHERE key_digest = ? ORDER BY rowid DESC LIMIT 1",
            (key_digest,),
        ).fetchone()

    def prepare_continuity_receipt(self, idempotency_key: str, binding_digest: str) -> ContinuityReceipt:
        """Reserve a turn before sending anything that could submit its prompt."""
        key_digest = self._continuity_key(idempotency_key)
        if not re.fullmatch(r"[0-9a-f]{64}", binding_digest):
            raise ValueError("Invalid warm Codex binding digest")
        with self.transaction() as tx:
            latest = self._latest_continuity_row(tx, key_digest)
            if latest is not None and latest["state"] not in (ContinuityState.FAILED, ContinuityState.RECONCILED):
                raise ContinuityReplayBlockedError(f"Warm Codex turn replay blocked ({latest['state']})")
            if latest is not None and latest["binding_digest"] != binding_digest:
                raise ContinuityReplayBlockedError("The warm Codex idempotency key belongs to a different binding")
            receipt_id = f"warm-{uuid.uuid4().hex}"
            now = utc_now_iso()
            owner_pid = os.getpid()
            tx.execute(
                "INSERT INTO continuity_receipts "
                "(receipt_id, key_digest, binding_digest, state, owner_pid, owner_start_id, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (receipt_id, key_digest, binding_digest, ContinuityState.PREPARED, owner_pid,
                 get_platform().process_start_id(owner_pid), now),
            )
        return ContinuityReceipt(receipt_id, ContinuityState.PREPARED, binding_digest, None, None, None, 0, now)

    def get_continuity_receipt(self, receipt_id: str) -> ContinuityReceipt | None:
        with closing(self._connect()) as conn:
            if self._read_only and not self._has_continuity_receipts(conn):
                return None
            row = conn.execute("SELECT * FROM continuity_receipts WHERE receipt_id = ?", (receipt_id,)).fetchone()
            return self._continuity_receipt(row) if row else None

    def latest_continuity_receipt(self, idempotency_key: str) -> ContinuityReceipt | None:
        key_digest = self._continuity_key(idempotency_key)
        with closing(self._connect()) as conn:
            if self._read_only and not self._has_continuity_receipts(conn):
                return None
            row = self._latest_continuity_row(conn, key_digest)
            return self._continuity_receipt(row) if row else None

    @staticmethod
    def _has_continuity_receipts(conn: sqlite3.Connection) -> bool:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'continuity_receipts'"
        ).fetchone() is not None

    def transition_continuity_receipt(
        self, receipt_id: str, state: ContinuityState, *,
        thread_id: str | None = None, account_digest: str | None = None,
        turn_id: str | None = None, sequence: int = 0,
    ) -> ContinuityReceipt:
        with self.transaction() as tx:
            row = tx.execute("SELECT * FROM continuity_receipts WHERE receipt_id = ?", (receipt_id,)).fetchone()
            if row is None or state not in _CONTINUITY_TRANSITIONS.get(ContinuityState(row["state"]), ()):
                raise InvalidTransitionError("Invalid continuity receipt transition")
            if state == ContinuityState.SUBMITTING:
                if not thread_id or not account_digest or not re.fullmatch(r"[0-9a-f]{64}", account_digest):
                    raise InvalidTransitionError("Submitting requires a provider thread and verified account")
            elif thread_id is not None or account_digest is not None:
                raise InvalidTransitionError("Continuity receipt thread and account are already fixed")
            if (state == ContinuityState.ACCEPTED) != bool(turn_id):
                raise InvalidTransitionError("A provider turn ID is required on acceptance only")
            if sequence < row["sequence"] or sequence > MAX_SQLITE_INTEGER:
                raise InvalidTransitionError("Invalid continuity receipt cursor")
            now = utc_now_iso()
            tx.execute(
                "UPDATE continuity_receipts SET state = ?, thread_id = COALESCE(?, thread_id), "
                "account_digest = COALESCE(?, account_digest), turn_id = COALESCE(?, turn_id), "
                "sequence = ?, updated_at = ? WHERE receipt_id = ?",
                (state, thread_id, account_digest, turn_id, sequence, now, receipt_id),
            )
            return replace(
                self._continuity_receipt(row), state=state, sequence=sequence, updated_at=now,
                thread_id=thread_id or row["thread_id"], account_digest=account_digest or row["account_digest"],
                turn_id=turn_id or row["turn_id"],
            )

    def reconcile_continuity_receipt(self, receipt_id: str) -> ContinuityReceipt:
        """Release a receipt after confirming that another submission is appropriate."""
        with self.transaction() as tx:
            row = tx.execute("SELECT * FROM continuity_receipts WHERE receipt_id = ?", (receipt_id,)).fetchone()
            if row is None or self._latest_continuity_row(tx, row["key_digest"])["receipt_id"] != receipt_id:
                raise InvalidTransitionError("Only the latest continuity receipt can be reconciled")
            state = ContinuityState(row["state"])
            if state in _CONTINUITY_TRANSITIONS:
                # A killed supervisor cannot mark its in-flight receipt outcome_unknown.
                platform = get_platform()
                pid = row["owner_pid"]
                if platform.is_pid_alive(pid) and compare_process_identity(
                    row["owner_start_id"], platform.process_start_id(pid),
                ) is not ProcessIdentity.REUSED:
                    raise InvalidTransitionError("Cannot reconcile a continuity receipt owned by a live process")
            elif state != ContinuityState.OUTCOME_UNKNOWN:
                raise InvalidTransitionError("Only unresolved continuity receipts can be reconciled")
            now = utc_now_iso()
            tx.execute(
                "UPDATE continuity_receipts SET state = ?, updated_at = ? WHERE receipt_id = ?",
                (ContinuityState.RECONCILED, now, receipt_id),
            )
            return replace(self._continuity_receipt(row), state=ContinuityState.RECONCILED, updated_at=now)

    def reserve_external_job(
        self, *, project_id: str, owner_fingerprint: str, request_id: str,
        worker_profile: str, request_sha256: str,
    ) -> dict[str, Any]:
        """Reserve one stable job ID and reject conflicting reuse before any dispatch."""
        with self.transaction() as tx:
            self._require_active_project_tx(tx, project_id)
            row = tx.execute(
                "SELECT job_id, worker_profile, request_sha256 FROM external_job_receipts "
                "WHERE project_id = ? AND owner_fingerprint = ? AND request_id = ?",
                (project_id, owner_fingerprint, request_id),
            ).fetchone()
            if row is not None:
                if row["worker_profile"] != worker_profile or row["request_sha256"] != request_sha256:
                    raise TaskAdmissionError("External request ID is already bound to a different job")
                receipt = self._external_job_view(tx, (project_id, owner_fingerprint, worker_profile, row["job_id"]))
                assert receipt is not None
                return receipt
            job_id = f"ext-{uuid.uuid4().hex}"
            tx.execute(
                "INSERT INTO external_job_receipts "
                "(job_id, project_id, owner_fingerprint, request_id, worker_profile, request_sha256, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (job_id, project_id, owner_fingerprint, request_id, worker_profile, request_sha256, utc_now_iso()),
            )
            self.append_event(
                "external_job.reserved", "oksoko.mcp",
                {"job_id": job_id, "worker_profile": worker_profile}, project_id=project_id, conn=tx,
            )
            return {"job_id": job_id, "worker_profile": worker_profile, "status": "reserved"}

    def get_external_job_receipt(
        self, *, project_id: str, owner_fingerprint: str, worker_profile: str, job_id: str,
    ) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            return self._external_job_view(conn, (project_id, owner_fingerprint, worker_profile, job_id))
        finally:
            conn.close()

    @staticmethod
    def process_gone(pid: int | None, start_id: str | None) -> bool:
        if type(pid) is not int or pid <= 0:
            return False
        platform = get_platform()
        try:
            return (not platform.is_pid_alive(pid)
                    or compare_process_identity(start_id, platform.process_start_id(pid)) is ProcessIdentity.REUSED)
        except (OSError, OverflowError, ValueError):
            return False

    def _external_jobs_tx(
        self, tx: sqlite3.Connection, project_id: str,
    ) -> tuple[list[str], bool, list[tuple[str, str]]]:
        """Return the reserved job IDs, whether a claimed job still runs, and the new status of dead claims."""
        reserved, running, settled = [], False, []
        rows = tx.execute(
            """SELECT r.job_id, r.status, r.runner_pid, r.runner_start_id, t.status AS task_status
               FROM external_job_receipts r
               LEFT JOIN tasks t ON t.task_id = r.task_id AND t.project_id = r.project_id
               WHERE r.project_id = ? AND r.status IN ('reserved', 'claimed')""", (project_id,)
        ).fetchall()
        for row in rows:
            if row["status"] == "reserved":
                reserved.append(row["job_id"])
            elif row["task_status"] == TaskStatus.CANCELED.value:
                settled.append(("canceled", row["job_id"]))
            elif self.process_gone(row["runner_pid"], row["runner_start_id"]):
                settled.append(("needs_review", row["job_id"]))
            else:
                running = True
        return reserved, running, settled

    def _cancel_reserved_jobs_tx(self, tx: sqlite3.Connection, project_id: str, reason: str) -> None:
        """Cancel jobs that were approved for a directory that is gone.

        Their client cannot do it, because every request of that client needs a verified project.
        """
        for job_id in self._external_jobs_tx(tx, project_id)[0]:
            tx.execute("UPDATE external_job_receipts SET status = 'canceled' WHERE job_id = ?", (job_id,))
            self.append_event("external_job.canceled", "oksoko.user", {"job_id": job_id, "reason": reason},
                              project_id=project_id, conn=tx)

    @staticmethod
    def _external_job_view(conn: sqlite3.Connection, binding: tuple[str, str, str, str]) -> dict[str, Any] | None:
        row = conn.execute(
            """SELECT r.*, t.status AS task_status, t.cancel_requested,
                      (SELECT COUNT(*) FROM attempts WHERE task_id = t.task_id AND launch_authorized = 1) AS launches,
                      (SELECT worker_quota_pool FROM attempts WHERE task_id = t.task_id
                       ORDER BY attempt_number DESC LIMIT 1) AS quota_pool
               FROM external_job_receipts r LEFT JOIN tasks t ON t.task_id = r.task_id
               WHERE r.project_id = ? AND r.owner_fingerprint = ? AND r.worker_profile = ? AND r.job_id = ?""",
            binding,
        ).fetchone()
        if row is None:
            return None
        status = row["status"]
        if status == "claimed":
            if row["task_status"] == TaskStatus.CANCELED.value:
                status = "canceled"
            elif StateStore.process_gone(row["runner_pid"], row["runner_start_id"]):
                status = "needs_review"
            elif row["cancel_requested"]:
                status = "canceling"
            elif row["task_status"] == TaskStatus.RUNNING.value:
                status = "running"
            else:
                status = "starting"
        result = {"job_id": row["job_id"], "worker_profile": row["worker_profile"], "status": status}
        if row["task_id"] is not None:
            result.update(task_id=row["task_id"], authorized_launches=row["launches"], quota_pool=row["quota_pool"])
        if row["result_text"] is not None:
            result["result"] = row["result_text"]
        if row["error_text"] is not None:
            result["message"] = row["error_text"]
        return result

    def claim_external_job(
        self, *, project_id: str, owner_fingerprint: str, worker_profile: str, job_id: str, request_sha256: str,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Transfer a reservation to one supervisor, without replaying a previous claim."""
        binding = (project_id, owner_fingerprint, worker_profile, job_id)
        with self.transaction() as tx:
            self._require_active_project_tx(tx, project_id)
            row = tx.execute(
                "SELECT status, request_sha256 FROM external_job_receipts "
                "WHERE project_id = ? AND owner_fingerprint = ? AND worker_profile = ? AND job_id = ?",
                binding,
            ).fetchone()
            if row is None:
                return None, False
            if row["request_sha256"] != request_sha256:
                raise TaskAdmissionError("External job description does not match its reservation")
            claimed = row["status"] == "reserved"
            if claimed:
                pid = os.getpid()
                tx.execute(
                    "UPDATE external_job_receipts SET status = 'claimed', runner_pid = ?, runner_start_id = ? "
                    "WHERE job_id = ?",
                    (pid, get_platform().process_start_id(pid), job_id),
                )
                self.append_event(
                    "external_job.claimed", "oksoko.mcp",
                    {"job_id": job_id, "worker_profile": worker_profile}, project_id=project_id, conn=tx,
                )
            return self._external_job_view(tx, binding), claimed

    def finish_external_job(
        self, *, job_id: str, status: TaskStatus, result: str | None = None, message: str | None = None,
    ) -> None:
        if status not in (
            TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELED, TaskStatus.NEEDS_REVIEW,
            TaskStatus.PAUSED_QUOTA, TaskStatus.BLOCKED,
        ):
            raise StoreError("External job completion requires a settled status")
        with self.transaction() as tx:
            tx.execute(
                """UPDATE external_job_receipts SET
                       status = CASE WHEN (SELECT status FROM tasks WHERE tasks.task_id = external_job_receipts.task_id)
                                          = 'canceled' THEN 'canceled' ELSE ? END,
                       result_text = ?, error_text = ?
                   WHERE job_id = ? AND status = 'claimed' AND runner_pid = ?""",
                (status.value, sanitize_persisted_text(result), sanitize_persisted_text(message), job_id, os.getpid()),
            )

    def cancel_external_job_receipt(
        self, *, project_id: str, owner_fingerprint: str, worker_profile: str, job_id: str,
    ) -> dict[str, Any] | None:
        """Cancel before task creation, or return the bound task for managed cancellation."""
        binding = (project_id, owner_fingerprint, worker_profile, job_id)
        with self.transaction() as tx:
            canceled = tx.execute(
                "UPDATE external_job_receipts SET status = 'canceled' "
                "WHERE project_id = ? AND owner_fingerprint = ? AND worker_profile = ? AND job_id = ? "
                "AND status IN ('reserved', 'claimed') AND task_id IS NULL",
                binding,
            ).rowcount
            if canceled:
                self.append_event(
                    "external_job.canceled", "oksoko.mcp",
                    {"job_id": job_id, "worker_profile": worker_profile}, project_id=project_id, conn=tx,
                )
            return self._external_job_view(tx, binding)

    def list_child_tasks(self, parent_task_id: str, *, project_id: str | None = None) -> list[TaskRecord]:
        conn = self._connect()
        try:
            sql = "SELECT * FROM tasks WHERE parent_task_id = ?"
            params = (parent_task_id,) if project_id is None else (parent_task_id, project_id)
            if project_id is not None:
                sql += " AND project_id = ?"
            rows = conn.execute(sql + " ORDER BY rowid ASC", params).fetchall()
            return [self._row_to_task(r) for r in rows]
        finally:
            conn.close()

    def list_tasks(
        self,
        *,
        project_id: str | None = None,
        statuses: list[TaskStatus] | None = None,
        role: Role | None = None,
        due_before: str | None = None,
        limit: int = 50,
    ) -> list[TaskRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(s.value for s in statuses)
        if role is not None:
            clauses.append("role = ?")
            params.append(role.value)
        if due_before is not None:
            clauses.append("(next_retry_at IS NULL OR next_retry_at <= ?)")
            params.append(due_before)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM tasks {where} ORDER BY rowid DESC LIMIT ?"
        params.append(limit)
        conn = self._connect()
        try:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_task(r) for r in rows]
        finally:
            conn.close()

    def recorded_delivery_event(self, project_id: str, task_id: str) -> dict[str, Any] | None:
        """Read the latest capture from the project's task journal."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                """SELECT * FROM events WHERE project_id = ? AND task_id = ?
                   AND event_type = 'task.transitioned' AND instr(payload_json, '"manifest_sha256"') > 0
                   ORDER BY event_id DESC LIMIT 1""",
                (project_id, task_id),
            ).fetchone()
        return self._event_from_row(row) if row is not None else None

    def recorded_delivery_digest(self, project_id: str, task_id: str) -> str | None:
        """Read the digest recorded at capture from the project's task journal."""
        event = self.recorded_delivery_event(project_id, task_id)
        if event is None:
            return None
        digest = delivery_manifest_digest(event["payload"])
        if digest is None:
            raise StoreError("Invalid recorded deliverable digest")
        return digest

    def project_worktrees(self, project_id: str) -> dict[Path, tuple[str, str]]:
        """Include active checkouts and tasks older than the recent status page."""
        conn = self._connect()
        try:
            return {Path(path): (task_id, status) for path, task_id, status in conn.execute(
                """SELECT worktree_path, task_id, status FROM tasks
                   WHERE project_id = ? AND typeof(worktree_path) = 'text'
                   ORDER BY status IN ('leased', 'running')""",
                (project_id,),
            )}
        finally:
            conn.close()

    def workspace_checkouts(self, directory: Path) -> list[Path]:
        """Return the recorded checkouts of the internal projects in a private workspace."""
        if self._worktrees_dir is None or (self._allow_missing and not self._db_ready_if_exists()):
            return []
        prefix = os.path.join(os.path.realpath(directory), "")
        root = self._worktrees_dir.absolute()
        checkouts = []
        with closing(self._connect()) as conn:
            for project_id, raw in conn.execute(
                """SELECT projects.project_id, CAST(tasks.worktree_path AS BLOB)
                   FROM projects JOIN tasks USING (project_id)
                   WHERE substr(projects.canonical_path, 1, ?) = ? AND typeof(tasks.worktree_path) = 'text'
                   ORDER BY tasks.worktree_path""", (len(prefix), prefix),
            ):
                try:
                    path_text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                path = Path(path_text)
                if ("\x00" not in path_text and path.is_absolute() and path_text == os.path.normpath(path_text)
                        and str(path) == path_text and str(path.parent.parent) == str(root)
                        and path.parent.name == project_id):
                    checkouts.append(path)
        return checkouts

    def inspect_project_queue(self, project_id: str) -> list[dict[str, Any]]:
        """Read queue entries and identify unapplied deliveries by their recorded digests."""
        conn = self._connect()
        try:
            tasks = conn.execute(
                """SELECT task_id, status, updated_at, next_retry_at, worktree_path, deliverable_path,
                          error_kind, error_message
                   FROM tasks WHERE project_id = ? AND (
                       status IN ('paused_quota', 'needs_review', 'blocked') OR deliverable_path IS NOT NULL
                       OR (worktree_path IS NOT NULL AND status NOT IN ('leased', 'running'))
                   ) ORDER BY task_id""",
                (project_id,),
            ).fetchall()
            events = conn.execute(
                """SELECT e.* FROM events e JOIN tasks t ON t.task_id = e.task_id
                   WHERE e.project_id = ? AND t.project_id = e.project_id AND t.deliverable_path IS NOT NULL
                   AND (e.event_type = 'deliverable.applied'
                     OR (e.event_type = 'task.transitioned' AND instr(e.payload_json, '"manifest_sha256"') > 0))
                   ORDER BY e.event_id""",
                (project_id,),
            ).fetchall()
        finally:
            conn.close()

        captures: dict[str, str | None] = {}
        receipts: dict[str, set[str]] = {}
        legacy_receipts: set[str] = set()
        for row in events:
            event = self._event_from_row(row)
            task_id = event["task_id"]
            payload = event["payload"]
            if event["event_type"] == "deliverable.applied":
                receipts.setdefault(task_id, set()).update(applied_delivery_digests(payload))
                if (isinstance(payload, dict) and not payload.get("_corrupt_payload_quarantined")
                        and payload.get("manifest_sha256") is None and "source_manifest_sha256" not in payload):
                    legacy_receipts.add(task_id)
            else:
                captures[task_id] = delivery_manifest_digest(payload)

        result = []
        for task in tasks:
            task_id = task["task_id"]
            applied = receipts.get(task_id, set())
            result.append({
                **dict(task),
                "error_message": safe_error_detail(task["error_kind"], task["error_message"]) or task["error_kind"],
                "delivery_applied": task_id in legacy_receipts or (
                    captures[task_id] in applied if task_id in captures else bool(applied)
                ),
            })
        return result

    def iter_resume_candidates(self, project_id: str, *, task_id: str | None = None) -> Iterator[TaskRecord]:
        """Scan oldest first with bounded pages and a fixed upper bound for this pass."""
        conn = self._connect()
        try:
            last = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM tasks").fetchone()[0]
        finally:
            conn.close()
        after = 0
        while after < last:
            conn = self._connect()
            try:
                task_filter = "AND t.task_id = ?" if task_id is not None else ""
                params = (project_id, after, last) if task_id is None else (project_id, after, last, task_id)
                rows = conn.execute(
                    f"""SELECT t.rowid AS queue_position, t.* FROM tasks t
                       JOIN sessions s ON s.session_id = t.session_id
                       WHERE t.project_id = ? AND {_RESUMABLE_TASK} AND s.status != 'active'
                         AND t.rowid > ? AND t.rowid <= ?
                         {task_filter}
                       ORDER BY t.rowid LIMIT 64""", params,
                ).fetchall()
            finally:
                conn.close()
            if not rows:
                return
            after = rows[-1]["queue_position"]
            yield from (self._row_to_task(row) for row in rows)

    def has_heartbeat_retry(self, task_id: str) -> bool:
        with closing(self._connect()) as conn:
            if self._read_only and conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'heartbeat_retries'",
            ).fetchone() is None:
                return False
            return conn.execute(
                "SELECT 1 FROM heartbeat_retries WHERE task_id = ?", (task_id,),
            ).fetchone() is not None

    def count_active_tasks_by_provider(self) -> dict[str, int]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT assigned_provider, COUNT(*) AS cnt FROM tasks WHERE status IN ('leased', 'running') GROUP BY assigned_provider"
            ).fetchall()
            return {r["assigned_provider"]: int(r["cnt"]) for r in rows}
        finally:
            conn.close()

    def record_attempt_start(
        self,
        task_id: str,
        session_id: str,
        provider: str,
        attempt_number: int,
        pid: int | None,
        *,
        model: str | None = None,
        effort: str | None = None,
        pgid: int | None = None,
        worker_quota_pool: str | None = None,
        max_parallel_workers_per_pool: int = 1,
        auth_profile: str | None = None,
        routing: dict[str, str] | None = None,
    ) -> str:
        attempt_id = f"att-{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        eff_pgid = pgid if pgid is not None else pid
        with self.transaction() as tx:
            self._verify_execution_session_tx(tx, session_id)
            task = tx.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not task or task["session_id"] != session_id or task["status"] != TaskStatus.RUNNING.value:
                raise FencingTokenError("Attempt is not bound to a running task")
            self._check_task_not_canceled_tx(tx, task)
            if provider != task["assigned_provider"]:
                raise FencingTokenError("Attempt provider does not match the assigned task")
            recovery = tx.execute(
                "SELECT retry_session_id FROM heartbeat_retries WHERE task_id = ?", (task_id,),
            ).fetchone()
            if recovery is not None and (recovery["retry_session_id"] != session_id or tx.execute(
                "SELECT 1 FROM attempts WHERE task_id = ? AND session_id = ? LIMIT 1", (task_id, session_id),
            ).fetchone()):
                raise FencingTokenError("Heartbeat retry cannot dispatch more than once")
            if tx.execute(
                "SELECT 1 FROM attempts WHERE session_id = ? AND status = 'running'", (session_id,),
            ).fetchone():
                raise LeaseConflictError("Execution session already has an open attempt")
            if not self._team_ready_tx(tx, task):
                raise StoreError("Mandatory worker completion is unverified")
            if worker_quota_pool is not None:
                in_pool = tx.execute(
                    """SELECT COUNT(*) FROM attempts a JOIN sessions s USING (session_id)
                       WHERE a.status = 'running' AND s.role = 'worker'
                         AND (a.worker_quota_pool = ? OR (a.worker_quota_pool IS NULL AND a.provider = ?))""",
                    (worker_quota_pool, provider),
                ).fetchone()[0]
                if in_pool >= max_parallel_workers_per_pool:
                    raise WorkerCapacityFull("Worker quota pool limit reached")
            tx.execute(
                """
                INSERT INTO attempts(
                    attempt_id, task_id, session_id, provider, model, effort, attempt_number,
                    pid, pgid, process_start_id, status, error_kind, started_at, worker_quota_pool
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', 'none', ?, ?)
                """,
                (attempt_id, task_id, session_id, provider, model, effort, attempt_number, pid, eff_pgid,
                 get_platform().process_start_id(pid), now, worker_quota_pool),
            )
            self.append_event(
                "attempt.started", provider,
                {"attempt_id": attempt_id, "auth_profile": auth_profile, "model": model,
                 **({"routing": routing} if routing else {})},
                project_id=task["project_id"], session_id=session_id, task_id=task_id, conn=tx,
            )
        return attempt_id

    @staticmethod
    def _has_worker_reports(conn: sqlite3.Connection) -> bool:
        return conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'worker_reports'",
        ).fetchone() is not None

    def record_worker_report(
        self, project_id: str, task_id: str, attempt_id: str, kind: str, message: str,
        *, expected_session_id: str | None = None,
    ) -> dict[str, Any]:
        """Keep the latest advisory message and one director event per attempt and kind."""
        if kind not in WORKER_REPORT_KINDS:
            raise ValueError("Invalid worker report kind")
        if not isinstance(message, str) or not message.strip():
            raise ValueError("A worker report requires a message")
        clean_message = redact_secrets(message.strip())[:MAX_WORKER_REPORT_CHARS]

        with self.transaction() as tx:
            task = tx.execute(
                """SELECT t.* FROM tasks t JOIN attempts a ON a.task_id = t.task_id
                      AND a.session_id = t.session_id AND a.provider = t.assigned_provider
                   WHERE t.project_id = ? AND t.task_id = ? AND a.attempt_id = ?
                     AND t.role = 'worker' AND t.status = 'running' AND a.status = 'running'""",
                (project_id, task_id, attempt_id),
            ).fetchone()
            if not task or (expected_session_id is not None and task["session_id"] != expected_session_id):
                raise FencingTokenError("Report is not bound to the project's active worker attempt")
            session = self._verify_execution_session_tx(tx, task["session_id"])
            if session["project_id"] != project_id or session["role"] != Role.WORKER.value:
                raise FencingTokenError("Report is not bound to the project's active worker session")
            self._check_task_not_canceled_tx(tx, task)

            key = (task_id, attempt_id, kind)
            previous = tx.execute(
                "SELECT event_id, coalesced_count FROM worker_reports WHERE task_id = ? AND attempt_id = ? AND kind = ?",
                key,
            ).fetchone()
            report = {
                "project_id": project_id, "task_id": task_id, "attempt_id": attempt_id, "kind": kind,
                "message": clean_message, "latest_report_id": f"rpt-{uuid.uuid4().hex}",
                "coalesced_count": previous["coalesced_count"] + 1 if previous else 1,
                "updated_at": utc_now_iso(), "advisory_only": kind == "done",
            }
            if previous:
                event_id = previous["event_id"]
                tx.execute("UPDATE events SET payload_json = ? WHERE event_id = ?",
                           (_safe_json_dumps(report, text_limit=MAX_PERSISTED_TEXT_CHARS), event_id))
            else:
                event_id = self.append_event(
                    "worker.reported", task["assigned_provider"], report,
                    project_id=project_id, task_id=task_id, session_id=session["parent_session_id"], conn=tx,
                )
            tx.execute(
                """INSERT INTO worker_reports(project_id, task_id, attempt_id, kind, message, latest_report_id,
                                              coalesced_count, updated_at, event_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (task_id, attempt_id, kind) DO UPDATE SET message = excluded.message,
                       latest_report_id = excluded.latest_report_id, coalesced_count = excluded.coalesced_count,
                       updated_at = excluded.updated_at""",
                (project_id, *key, clean_message, report["latest_report_id"], report["coalesced_count"],
                 report["updated_at"], event_id),
            )
        return report

    def list_worker_reports(self, project_id: str, task_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            if not conn.execute("SELECT 1 FROM tasks WHERE project_id = ? AND task_id = ?",
                                (project_id, task_id)).fetchone():
                raise StoreError("Task not found in this project")
            if not self._has_worker_reports(conn):
                return []
            rows = conn.execute(
                """SELECT project_id, task_id, attempt_id, kind, message, latest_report_id, coalesced_count, updated_at
                   FROM worker_reports WHERE project_id = ? AND task_id = ? ORDER BY updated_at DESC, event_id DESC""",
                (project_id, task_id),
            )
            return [dict(row, advisory_only=row["kind"] == "done") for row in rows]

    def get_attempt_task_id(self, attempt_id: str) -> str | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT task_id FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
            return str(row["task_id"]) if row else None

    def update_attempt_pid(self, attempt_id: str, pid: int, pgid: int | None = None) -> None:
        eff_pgid = pgid if pgid is not None else pid
        platform = get_platform()
        start_id = platform.process_start_id(pid)
        if not start_id or eff_pgid != pid or not platform.is_managed_process_group(pid, start_id):
            raise StoreError("Cannot identify managed child process group")
        with self.transaction() as tx:
            attempt = tx.execute("SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
            if not attempt or attempt["status"] != "running" or attempt["pid"] is not None:
                raise FencingTokenError("Attempt cannot register a process")
            session = self._verify_execution_session_tx(tx, attempt["session_id"])
            task = tx.execute("SELECT * FROM tasks WHERE task_id = ?", (attempt["task_id"],)).fetchone()
            self._check_task_not_canceled_tx(tx, task)
            if task["session_id"] != session["session_id"]:
                raise FencingTokenError("Attempt lost task ownership")
            tx.execute("UPDATE attempts SET pid = ?, pgid = ?, process_start_id = ? WHERE attempt_id = ?",
                       (pid, eff_pgid, start_id, attempt_id))
            tx.execute("UPDATE sessions SET child_pid = ? WHERE session_id = ?", (pid, session["session_id"]))
            tx.execute("UPDATE leases SET child_pid = ? WHERE session_id = ? AND active = 1",
                       (pid, session["session_id"]))

    @staticmethod
    def _launch_source_project(conn: sqlite3.Connection, task: sqlite3.Row) -> str | None:
        # TEAM members inherit the policy owner bound to their director's recipe.
        recipe_task = task
        if task["parent_task_id"] is not None:
            recipe_task = conn.execute("SELECT execution_spec_json FROM tasks WHERE task_id = ?",
                                       (task["parent_task_id"],)).fetchone()
            if recipe_task is None:
                raise FencingTokenError("Attempt has no parent task")
        raw = recipe_task["execution_spec_json"]
        spec = StateStore._decode_execution_spec(raw) if raw else {}
        source = spec.get("source_project_id") if spec is not None else None
        if spec is None or not (source is None or isinstance(source, str)):
            # The recipe could name a source project whose policy counts, so it must not be left out.
            raise FencingTokenError("The saved recipe of this task is damaged, so its source project is unknown.")
        return source

    def task_source_project(self, project_id: str, idempotency_key: str) -> str | None:
        with closing(self._connect()) as conn:
            task = conn.execute("SELECT * FROM tasks WHERE project_id = ? AND idempotency_key = ?",
                                (project_id, idempotency_key)).fetchone()
            return self._launch_source_project(conn, task) if task is not None else None

    def authorize_attempt_launch(
        self, attempt_id: str, launch: Callable[[], None],
        admit: Callable[[dict[str, QuotaSnapshot], ProjectRecord], None],
        *, admission_lock: AbstractContextManager[None] | None = None,
        pre_commit_check: Callable[[], None] | None = None,
        in_process: bool = False,
        hold_policy_through_launch: bool = False,
    ) -> None:
        """Durably admit a launch before invoking the callback that starts it."""
        with closing(self._connect()) as conn:
            task = conn.execute(
                """SELECT t.project_id, t.parent_task_id, t.execution_spec_json
                   FROM attempts a JOIN tasks t ON a.task_id = t.task_id
                   WHERE a.attempt_id = ?""", (attempt_id,),
            ).fetchone()
            if task is None:
                raise FencingTokenError("Unknown attempt")
            project_id = task["project_id"]
            source_id = self._launch_source_project(conn, task)
        project_ids = {project_id}
        if source_id is not None:
            project_ids.add(source_id)
        with ExitStack() as locks:
            # Acquire all project locks before taking the global policy or SQLite writer lock.
            for locked_id in sorted(project_ids):
                locks.enter_context(self._startup_lock(locked_id))
            # A bound council registration must remain stable through the startup gate.
            # Keep the project -> policy -> transaction order. Commit before gate release.
            if hold_policy_through_launch and admission_lock is not None:
                locks.enter_context(admission_lock)
                admission_lock = None
            with (admission_lock if admission_lock is not None else nullcontext()), self.transaction() as tx:
                attempt = tx.execute("SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
                if not attempt or attempt["status"] != "running" or attempt["launch_authorized"]:
                    raise FencingTokenError("Attempt is no longer eligible to launch")
                if in_process:
                    if any(attempt[key] is not None for key in ("pid", "pgid", "process_start_id")):
                        raise FencingTokenError("In-process launch cannot own a child process group")
                elif not attempt["process_start_id"]:
                    raise FencingTokenError("Attempt has no identified process to launch")
                self._verify_execution_session_tx(tx, attempt["session_id"])
                task = tx.execute("SELECT * FROM tasks WHERE task_id = ?", (attempt["task_id"],)).fetchone()
                self._check_task_not_canceled_tx(tx, task)
                if (task["session_id"] != attempt["session_id"] or task["status"] != TaskStatus.RUNNING.value
                        or task["assigned_provider"] != attempt["provider"] or not self._team_ready_tx(tx, task)):
                    raise FencingTokenError("Attempt no longer matches an admitted task")
                if task["project_id"] != project_id or self._launch_source_project(tx, task) != source_id:
                    raise FencingTokenError("Source project authorization changed")
                project = tx.execute("SELECT * FROM projects WHERE project_id = ?",
                                     (task["project_id"],)).fetchone()
                checkout, _ = self._verify_project_identity_tx(tx, project_id)
                recovery = tx.execute(
                    "SELECT retry_session_id, checkout_signature FROM heartbeat_retries WHERE task_id = ?",
                    (task["task_id"],),
                ).fetchone()
                if recovery is not None and recovery["retry_session_id"] != attempt["session_id"]:
                    raise FencingTokenError("Heartbeat retry launch requires a session claim")
                snapshots = self.list_quota_snapshots(conn=tx)
                current = self._row_to_project(project)
                admit(snapshots, current)
                if source_id is not None:
                    source = tx.execute("SELECT * FROM projects WHERE project_id = ?", (source_id,)).fetchone()
                    if source is None or self._is_forgotten(source) or (current.auto_failover and not source["auto_failover"]):
                        raise FencingTokenError("Source project authorization changed")
                    admit(snapshots, self._row_to_project(source))
                if pre_commit_check is not None:
                    pre_commit_check()
                if recovery is not None and clean_checkout_signature(checkout) != recovery["checkout_signature"]:
                    raise TaskAdmissionError("Checkout changed or could not be verified before heartbeat retry.")
                tx.execute("UPDATE attempts SET launch_authorized = 1 WHERE attempt_id = ?", (attempt_id,))
                # SOLO and direct delegation need the same planned vs reported evidence as TEAM.
                tx.execute(
                    "INSERT INTO attempt_attribution (attempt_id, before_quota) VALUES (?, ?)",
                    (attempt_id, self._quota_evidence(snapshots.get(attempt["provider"]), attempt["model"])),
                )
            # This callback may wait for a child. The grant has committed and
            # unrelated projects remain free to write to SQLite.
            try:
                launch()
            except BaseException as exc:
                if getattr(exc, "launch_refused", False):
                    self._refused_launches.add(attempt_id)  # Closing the attempt takes back the grant.
                raise
            with self.transaction() as tx:
                updated = tx.execute(
                    """UPDATE attempts SET launch_acknowledged = 1
                       WHERE attempt_id = ? AND status = 'running' AND launch_authorized = 1""",
                    (attempt_id,),
                )
                if not updated.rowcount:
                    raise FencingTokenError("Launch acknowledgement no longer belongs to an open attempt")

    def _withdraw_refused_launches_tx(self, tx: sqlite3.Connection) -> None:
        """Take back the grants of launches that a last check refused, before their attempts are closed."""
        for attempt_id in tuple(self._refused_launches):
            if tx.execute(
                """UPDATE attempts SET launch_authorized = 0 WHERE attempt_id = ? AND launch_acknowledged = 0
                   AND status IN ('running', 'canceled')""", (attempt_id,),
            ).rowcount:
                tx.execute("DELETE FROM attempt_attribution WHERE attempt_id = ?", (attempt_id,))

    def record_attempt_finish(
        self,
        attempt_id: str,
        *,
        status: str,
        error_kind: ErrorKind = ErrorKind.NONE,
        error_message: str | None = None,
        output_summary: str | None = None,
        log_path: str | None = None,
        completion_verified: bool = False,
        report: dict[str, Any] | None = None,
        quota_after_result: bool = False,
        on_verified: Callable[[str], None] | None = None,
    ) -> bool:
        """Close an attempt. ``on_verified`` receives its ID after the ledger holds it as a verified completion."""
        verified = False
        now = utc_now_iso()
        clean_error = safe_error_detail(None, error_message)
        clean_output = sanitize_persisted_text(output_summary)
        early_canceled_launched: bool | None = None
        with self.transaction() as tx:
            self._withdraw_refused_launches_tx(tx)
            attempt = tx.execute("SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
            if attempt and attempt["status"] == "canceled":
                task = tx.execute("SELECT cancel_requested FROM tasks WHERE task_id = ?",
                                  (attempt["task_id"],)).fetchone()
                if task and task["cancel_requested"]:
                    early_canceled_launched = bool(attempt["launch_authorized"])
            if early_canceled_launched is None:
                if not attempt or attempt["status"] != "running":
                    raise FencingTokenError("Attempt is inactive")
                session = self._verify_execution_session_tx(tx, attempt["session_id"])
                if attempt_id in self._refused_launches and status == "failed":
                    status = "not_started"
                elif attempt["launch_authorized"] and not attempt["launch_acknowledged"] and status != "canceled":
                    status = "launch_uncertain"
                elif status == "not_started" and attempt["launch_authorized"]:
                    status = "failed"
                if (quota_after_result and status == "failed" and attempt["launch_authorized"]
                        and error_kind == ErrorKind.QUOTA_EXHAUSTED):
                    # Persist the replay prohibition with the attempt, before updating the task.
                    clean_error = "quota_after_result"
                self._stop_attempt_group(attempt, 0, verify_only=True)
                tx.execute("UPDATE sessions SET child_pid = NULL WHERE session_id = ?", (session["session_id"],))
                tx.execute("UPDATE leases SET child_pid = NULL WHERE session_id = ?", (session["session_id"],))
                verified = status == "succeeded" and completion_verified and bool(attempt["launch_authorized"])
                tx.execute(
                    """
                    UPDATE attempts
                    SET status = ?, error_kind = ?, error_message = ?,
                        output_summary = ?, log_path = ?, finished_at = ?, completion_verified = ?
                    WHERE attempt_id = ?
                    """,
                    (
                        status,
                        error_kind.value,
                        clean_error or (error_kind.value if error_kind != ErrorKind.NONE else None),
                        clean_output or None,
                        log_path,
                        now,
                        int(verified),
                        attempt_id,
                    ),
                )
                if tx.execute("SELECT 1 FROM attempt_attribution WHERE attempt_id = ?", (attempt_id,)).fetchone():
                    row = tx.execute("SELECT snapshot_json FROM quota_snapshots WHERE provider = ?",
                                     (attempt["provider"],)).fetchone()
                    quota = self._decode_quota_snapshot(attempt["provider"], row[0]) if row else None
                    reported = reported_counts(report or {})
                    for key in ("model", "reasoning_effort"):
                        label = (report or {}).get(key)
                        if isinstance(label, str) and len(label) <= 240:
                            reported[key] = sanitize_persisted_text(label, 240)
                    for key in ("passed_model", "passed_effort"):
                        if label := model_label((report or {}).get(key)):
                            reported[key] = label
                    if ((report or {}).get("model_source") == "modelUsage"
                            and (models := model_labels((report or {}).get("models")))
                            and reported.get("model") == (models[0] if len(models) == 1 else None)):
                        reported.update(models=models, model_source="modelUsage")
                    for key in ("tool_denied", "denied_actions_unreadable"):
                        if (report or {}).get(key) is True:
                            reported[key] = True
                    if reported.get("tool_denied"):
                        reported["denied_action_names"] = action_labels((report or {}).get("denied_action_names"))
                    tx.execute(
                        "UPDATE attempt_attribution SET after_quota = ?, report = ? WHERE attempt_id = ?",
                        (self._quota_evidence(quota, attempt["model"]), json.dumps(reported), attempt_id),
                    )
                launched_result = bool(attempt["launch_authorized"])
            else:
                launched_result = early_canceled_launched
        self._refused_launches.discard(attempt_id)
        # Clean up per-attempt spool ONLY after SQLite transaction has committed (including canceled early-return).
        from oksoko.attempt_spool import cleanup_attempt_spool, valid_attempt_id

        if valid_attempt_id(attempt_id):
            cleanup_attempt_spool(self.db_path.parent / "attempts" / attempt_id)
        if verified and on_verified is not None:
            on_verified(attempt_id)
        return launched_result

    @staticmethod
    def _quota_evidence(snapshot: QuotaSnapshot | None, model: str | None) -> str | None:
        if snapshot is None or not snapshot.windows or snapshot.model_scope not in ("default", model):
            return None
        observed = parse_iso(snapshot.observed_at)
        windows = []
        for window in snapshot.windows:
            reset = parse_iso(window.reset_at)
            windows.append({
                "name": sanitize_persisted_text(window.name, 120),
                "remaining_pct": window.remaining_pct,
                "reset_at": reset.isoformat() if reset else None,
            })
        return json.dumps({"observed_at": observed.isoformat() if observed else None, "windows": windows})

    @staticmethod
    def _has_attempt_attribution(conn: sqlite3.Connection) -> bool:
        return conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'attempt_attribution'",
        ).fetchone() is not None

    def list_attributed_attempts(self, task_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            if not self._has_attempt_attribution(conn):
                return self.list_attempts(task_id)
            rows = conn.execute(
                """SELECT a.*, e.before_quota, e.after_quota, e.report FROM attempts AS a
                   LEFT JOIN attempt_attribution AS e USING (attempt_id)
                   WHERE a.task_id = ? ORDER BY a.attempt_number, a.rowid""",
                (task_id,),
            )
            return [dict(row) for row in rows]

    def list_attempts(self, task_id: str) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM attempts WHERE task_id = ? ORDER BY attempt_number ASC, rowid ASC",
                (task_id,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def count_attempts(self, task_id: str) -> int:
        """Count actual authorized launches, independent of gate diagnostics."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM attempts WHERE task_id = ? AND launch_authorized = 1", (task_id,)
            ).fetchone()
            return int(row["cnt"]) if row else 0
        finally:
            conn.close()

    def last_attempt_number(self, task_id: str) -> int:
        conn = self._connect()
        try:
            return conn.execute(
                "SELECT COALESCE(MAX(attempt_number), 0) FROM attempts WHERE task_id = ?", (task_id,),
            ).fetchone()[0]
        finally:
            conn.close()

    # --- Quota Snapshots ---

    def quota_snapshot_records(
        self, *, conn: sqlite3.Connection | None = None,
    ) -> dict[str, tuple[str, str]]:
        """Return raw observations and write timestamps for optimistic revalidation."""
        connection = conn or self._connect()
        try:
            return {row["provider"]: (row["snapshot_json"], row["updated_at"])
                    for row in connection.execute("SELECT * FROM quota_snapshots")}
        finally:
            if conn is None:
                connection.close()

    @staticmethod
    def _write_quota_snapshot(tx: sqlite3.Connection, snapshot: QuotaSnapshot) -> None:
        tx.execute(
            """
            INSERT INTO quota_snapshots(provider, snapshot_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(provider) DO UPDATE SET
                snapshot_json = excluded.snapshot_json,
                updated_at = excluded.updated_at
            """,
            (snapshot.provider, _safe_json_dumps(snapshot.to_dict(include_seat_scope=True)),
             datetime.now(timezone.utc).isoformat(timespec="microseconds")),
        )

    def save_quota_snapshot(
        self, snapshot: QuotaSnapshot, *,
        merge: Callable[[QuotaSnapshot | None], QuotaSnapshot] | None = None,
        director: ProjectAdmission | None = None,
        quota_targets: QuotaTargets | None = None,
    ) -> QuotaSnapshot:
        with self._admission_transaction(director, target=snapshot.provider, quota_targets=quota_targets) as tx:
            if merge is not None:
                row = tx.execute("SELECT snapshot_json FROM quota_snapshots WHERE provider = ?",
                                 (snapshot.provider,)).fetchone()
                current = self._decode_quota_snapshot(snapshot.provider, row[0]) if row else None
                candidate = merge(current)
                if (director or quota_targets) and candidate.provider != snapshot.provider:
                    raise FencingTokenError("Quota observation changed profile")
                if candidate is current:
                    return candidate
                snapshot = candidate
            self._write_quota_snapshot(tx, snapshot)
        return snapshot

    def record_quota_measurement(
        self, attempt_id: str, *, task_id: str, parent_task_id: str | None, profile_id: str,
        provider: str, quota_pool: str | None, before: QuotaSnapshot | None, started_at: str,
        director: DirectorAdmission | None = None, quota_targets: QuotaTargets | None = None,
    ) -> None:
        """Create one durable pre-call measurement without retaining raw provider output."""
        if self._read_only:
            return
        from oksoko.quota_history import quota_evidence
        evidence = quota_evidence(before)
        with self._admission_transaction(director, target=profile_id, quota_targets=quota_targets) as tx:
            binding = tx.execute(
                """SELECT t.task_id, t.parent_task_id FROM attempts a
                   JOIN tasks t ON t.task_id = a.task_id WHERE a.attempt_id = ?""", (attempt_id,),
            ).fetchone()
            if binding:
                task_id, parent_task_id = binding["task_id"], binding["parent_task_id"]
            tx.execute(
                """INSERT OR IGNORE INTO quota_history
                   (attempt_id, task_id, parent_task_id, profile_id, provider, quota_pool,
                    started_at, before_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (attempt_id, task_id, parent_task_id, profile_id, provider, quota_pool, started_at,
                 json.dumps(evidence, sort_keys=True, separators=(",", ":")) if evidence else None),
            )
            self._prune_quota_measurements_tx(tx, keep=_QUOTA_HISTORY_RETENTION)

    def finish_quota_measurement(
        self, attempt_id: str, *, after: QuotaSnapshot | None, outcome: str, finished_at: str,
        director: DirectorAdmission | None = None, quota_targets: QuotaTargets | None = None,
    ) -> None:
        """Finish a measurement; a crash leaves an explicit pending row."""
        if self._read_only:
            return
        from oksoko.quota_history import quota_evidence
        allowed = {"succeeded", "failed", "canceled", "exception", "interrupted"}
        outcome = outcome if outcome in allowed else "failed"
        evidence = quota_evidence(after)
        with self._admission_transaction(
            director, target=after.provider if after else None, busy_timeout_ms=500, quota_targets=quota_targets,
        ) as tx:
            tx.execute(
                """UPDATE quota_history SET finished_at = ?, after_json = ?, outcome = ?
                   WHERE attempt_id = ? AND outcome = 'running'""",
                (finished_at, json.dumps(evidence, sort_keys=True, separators=(",", ":")) if evidence else None,
                 outcome, attempt_id),
            )
            self._prune_quota_measurements_tx(tx, keep=_QUOTA_HISTORY_RETENTION)

    def list_quota_measurements(
        self, *, task_id: str | None = None, parent_task_id: str | None = None,
        attempt_id: str | None = None, limit: int = 1000,
        project_id: str | None = None, root_task_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return safe per-attempt measurements, newest first."""
        if not 0 <= limit <= 10000:
            raise ValueError("limit must be between 0 and 10000")
        with closing(self._connect()) as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='quota_history'").fetchone():
                return []
            clauses, params = [], []
            if project_id is not None:
                clauses.append("task_id IN (SELECT task_id FROM tasks WHERE project_id = ?)")
                params.append(project_id)
            if root_task_id is not None:
                clauses.append("(task_id = ? OR parent_task_id = ?)")
                params.extend((root_task_id, root_task_id))
            for column, value in (("task_id", task_id), ("parent_task_id", parent_task_id),
                                  ("attempt_id", attempt_id)):
                if value is not None:
                    clauses.append(f"{column} = ?")
                    params.append(value)
            where = " WHERE " + " AND ".join(clauses) if clauses else ""
            rows = conn.execute(
                """SELECT q.*, t.project_id, a.model AS requested_model, attr.report AS attribution_json
                   FROM (SELECT * FROM quota_history""" + where + """
                         ORDER BY started_at DESC, attempt_id LIMIT ?) q
                   LEFT JOIN tasks t ON t.task_id = q.task_id
                   LEFT JOIN attempts a ON a.attempt_id = q.attempt_id AND a.task_id = q.task_id
                   LEFT JOIN attempt_attribution attr ON attr.attempt_id = a.attempt_id
                   ORDER BY q.started_at DESC, q.attempt_id""",
                (*params, limit),
            ).fetchall()
        from oksoko.quota_history import compare_snapshots, parse_quota_evidence
        result = []
        for row in rows:
            item = dict(row)
            raw_report = item.pop("attribution_json")
            try:
                attribution = json.loads(raw_report) if raw_report else {}
            except (ValueError, TypeError):
                attribution = {}
            runtime = attribution.get("model") if isinstance(attribution, dict) else None
            requested = item.pop("requested_model")
            model = runtime if isinstance(runtime, str) and runtime.strip() else requested
            item["attempt_model"] = sanitize_persisted_text(model, 240) if isinstance(model, str) else None
            invalid_observations = []
            for name in ("before", "after"):
                raw = item.pop(name + "_json")
                try:
                    item[name] = parse_quota_evidence(raw) if raw is not None else None
                except (ValueError, TypeError, RecursionError):
                    item[name] = None
                    invalid_observations.append(f"invalid_{name}_observation")
            item["comparison"] = compare_snapshots(
                item["before"], item["after"], started=parse_iso(item["started_at"]),
                now=parse_iso(item["finished_at"]) or parse_iso(item["started_at"]),
            )
            item["comparison"]["signals"].extend(invalid_observations)
            if item["outcome"] == "running":
                item["comparison"]["signals"].append("incomplete_interrupted_or_in_flight")
            result.append(item)
        return result

    @staticmethod
    def _prune_quota_measurements_tx(tx: sqlite3.Connection, *, keep: int) -> int:
        return tx.execute(
            """DELETE FROM quota_history WHERE outcome != 'running' AND attempt_id IN (
                   SELECT attempt_id FROM quota_history WHERE outcome != 'running'
                   ORDER BY started_at DESC, attempt_id LIMIT -1 OFFSET ?)""", (keep,),
        ).rowcount

    def prune_quota_measurements(self, *, keep: int = _QUOTA_HISTORY_RETENTION) -> int:
        """Retain only the newest rows; the delete is serialized with other writers."""
        if self._read_only:
            return 0
        if keep < 0:
            raise ValueError("keep must be non-negative")
        with self.transaction() as tx:
            if not tx.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='quota_history'").fetchone():
                return 0
            return self._prune_quota_measurements_tx(tx, keep=keep)

    def recover_runtime_quota_pool(
        self, provider: str, pool: str, registered_pools: dict[str, str],
        expected: dict[str, tuple[str, str]], live: dict[str, QuotaSnapshot], reason: str,
    ) -> list[str]:
        """Compare and reset the complete pool in one writer transaction."""
        def members(records: dict[str, tuple[str, str]]) -> dict[str, tuple[str, str]]:
            return {name: raw for name, raw in records.items()
                    if (registered_pools.get(name) == pool or
                        self._decode_quota_snapshot(name, raw[0]).effective_quota_pool == pool)}

        with self.transaction() as tx:
            current = members(self.quota_snapshot_records(conn=tx))
            if current != members(expected):
                raise StoreError("Quota pool changed during live checks. Review telemetry before confirming again")
            recovered = []
            for name, (raw, _) in current.items():
                snapshot = self._decode_quota_snapshot(name, raw)
                if snapshot.availability != Availability.EXHAUSTED and not snapshot.has_provider_denial:
                    continue
                if snapshot.source != "runtime_error_signal" or snapshot.has_provider_denial:
                    raise StoreError("Quota pool still has an authoritative exhaustion hold")
                observed = live.get(name)
                identity = quota_identity(snapshot)
                if (observed is None or snapshot.effective_quota_pool != pool
                        or observed.effective_quota_pool != pool or observed.source == "scope_mismatch"
                        or observed.has_provider_denial or observed.availability in
                            (Availability.EXHAUSTED, Availability.AUTH_REQUIRED, Availability.OFFLINE)
                        or (snapshot.auth_profile and observed.auth_profile != snapshot.auth_profile)
                        or (snapshot.model_scope not in ("default", "unknown") and
                            observed.model_scope != snapshot.model_scope)
                        or (observed.availability == Availability.AVAILABLE and observed.confidence != "high")
                        or (identity is not None and (quota_identity(observed) != identity
                            or observed.confidence != "high" or not observed.is_fresh()))):
                    raise StoreError("Live verification cannot confirm the scope of the runtime quota hold")
                self._write_quota_snapshot(tx, QuotaSnapshot(
                    provider=name, availability=Availability.UNKNOWN, source="manual_user_recovery",
                    confidence="unknown", quota_pool=pool, quota_model=snapshot.quota_model,
                ))
                recovered.append(name)
            self.append_event(
                "quota.manual_recovered", "oksoko.user",
                {"provider": provider, "quota_pool": pool, "recovered_members": recovered, "reason": reason},
                conn=tx,
            )
            return recovered

    @staticmethod
    def _decode_quota_snapshot(provider: str, payload: str) -> QuotaSnapshot:
        try:
            snapshot = QuotaSnapshot.from_dict(json.loads(payload))
            if snapshot.provider != provider:
                raise ValueError("Quota profile mismatch")
            return snapshot
        except (ValueError, AttributeError, TypeError, KeyError, OverflowError, RecursionError):
            return QuotaSnapshot(
                provider=provider, availability=Availability.UNKNOWN,
                source="store", error_message="Stored quota snapshot is invalid",
            )

    def get_quota_snapshot(self, provider: str) -> QuotaSnapshot | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT snapshot_json FROM quota_snapshots WHERE provider = ?", (provider,),
            ).fetchone()
            return self._decode_quota_snapshot(provider, row["snapshot_json"]) if row else None
        finally:
            conn.close()

    def list_quota_snapshots(
        self, *, conn: sqlite3.Connection | None = None, profiles: list[str] | None = None,
    ) -> dict[str, QuotaSnapshot]:
        connection = conn or self._connect()
        try:
            sql = "SELECT provider, snapshot_json FROM quota_snapshots"
            if profiles is not None:
                sql += " WHERE provider IN (" + ",".join("?" for _ in profiles) + ")"
            rows = connection.execute(sql, profiles or ()).fetchall()
            return {r["provider"]: self._decode_quota_snapshot(r["provider"], r["snapshot_json"]) for r in rows}
        finally:
            if conn is None:
                connection.close()

    # --- Checkpoints ---

    @staticmethod
    def _checkpoint_values(checkpoint: CheckpointRecord) -> tuple[Any, ...]:
        def encode(value: Any) -> str:
            return _safe_json_dumps(value, text_limit=MAX_PERSISTED_TEXT_CHARS)

        return (
            checkpoint.checkpoint_id, checkpoint.project_id, checkpoint.session_id, checkpoint.task_id,
            checkpoint.director_provider, encode(checkpoint.workers), sanitize_persisted_text(checkpoint.summary),
            encode(checkpoint.completed_items), encode(checkpoint.pending_items), encode(checkpoint.decisions),
            encode(checkpoint.test_evidence), encode(checkpoint.failed_attempts), encode(checkpoint.open_issues),
            sanitize_persisted_text(checkpoint.next_step), encode(checkpoint.git_snapshot), checkpoint.created_at,
        )

    @staticmethod
    def _insert_checkpoint_tx(tx: sqlite3.Connection, values: tuple[Any, ...], *, pending: bool = False) -> None:
        tx.execute(
            """
            INSERT INTO checkpoints(
                checkpoint_id, project_id, session_id, task_id, director_provider,
                workers_json, summary, completed_json, pending_json, decisions_json,
                test_evidence_json, failed_attempts_json, open_issues_json, next_step,
                git_snapshot_json, created_at, pending_publication
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (*values, pending),
        )

    def save_checkpoint(
        self,
        checkpoint: CheckpointRecord,
        *,
        expected_session_id: str | None = None,
        expected_fencing_token: int | None = None,
        director: DirectorAdmission | None = None,
    ) -> CheckpointRecord:
        if expected_session_id != checkpoint.session_id or expected_fencing_token is None:
            raise FencingTokenError("Checkpoint requires its director's fencing credentials")
        credentials = (expected_session_id, expected_fencing_token)
        values = self._checkpoint_values(checkpoint)
        clean_next_step = sanitize_persisted_text(checkpoint.next_step)
        with self._admission_transaction(director, checkpoint.project_id, checkpoint.director_provider) as tx:
            self._verify_fencing_tx(tx, checkpoint.project_id, *credentials)
            existing = tx.execute(
                """SELECT pending_publication FROM checkpoints WHERE checkpoint_id = ? AND project_id = ?
                   AND session_id = ? AND task_id IS ?""",
                (checkpoint.checkpoint_id, checkpoint.project_id, checkpoint.session_id, checkpoint.task_id),
            ).fetchone()
            if existing is None:
                task = tx.execute("SELECT status FROM tasks WHERE task_id = ? AND project_id = ?",
                                  (checkpoint.task_id, checkpoint.project_id)).fetchone()
                if task and task["status"] == TaskStatus.SUCCEEDED.value:
                    raise CheckpointEvidenceError("Completion checkpoint must be staged by verified execution")
                self._insert_checkpoint_tx(tx, values)
                self.append_event(
                    "checkpoint.saved", checkpoint.director_provider,
                    {"checkpoint_id": checkpoint.checkpoint_id, "next_step": clean_next_step},
                    project_id=checkpoint.project_id, session_id=checkpoint.session_id,
                    task_id=checkpoint.task_id, conn=tx,
                )
                return checkpoint
            if not existing["pending_publication"]:
                return checkpoint
        self._publish_completion(checkpoint.project_id, checkpoint.task_id, checkpoint.checkpoint_id,
                                 credentials=credentials)
        return checkpoint

    def _completion_evidence(self, tx: sqlite3.Connection, project_id: str, task_id: str | None,
                             checkpoint: sqlite3.Row | None) -> tuple[sqlite3.Row, ...]:
        task = tx.execute(
            "SELECT * FROM tasks WHERE project_id = ? AND task_id = ?", (project_id, task_id),
        ).fetchone()
        if (task is None or task["role"] != Role.DIRECTOR.value or task["status"] != TaskStatus.SUCCEEDED.value
                or (checkpoint is not None and (checkpoint["session_id"] != task["session_id"]
                    or checkpoint["director_provider"] != task["director_provider"]))
                or not self._verified_attempt_tx(tx, task_id) or not self._team_ready_tx(tx, task)):
            raise CheckpointEvidenceError("Completion checkpoint lacks verified task evidence and requires manual review")
        if checkpoint is not None:
            try:
                collections = [json.loads(checkpoint[key]) for key in (
                    "workers_json", "completed_json", "pending_json", "decisions_json",
                    "test_evidence_json", "failed_attempts_json", "open_issues_json",
                )]
                snapshot = json.loads(checkpoint["git_snapshot_json"])
            except (ValueError, TypeError, RecursionError) as exc:
                raise CheckpointEvidenceError("Completion checkpoint contains malformed data") from exc
            if (not isinstance(snapshot, dict)
                    or any(not isinstance(items, list) or any(not isinstance(item, str) for item in items)
                           for items in collections)
                    or any(not isinstance(checkpoint[key], str) for key in ("summary", "next_step", "created_at"))):
                raise CheckpointEvidenceError("Completion checkpoint contains invalid data")
        children = tx.execute(
            """SELECT * FROM tasks WHERE parent_task_id = ? AND role = 'worker' AND status = 'succeeded'
               AND permission_scope = 'workspace_write' ORDER BY task_id""", (task_id,),
        ).fetchall()
        if any(child["project_id"] != project_id or not self._verified_attempt_tx(tx, child["task_id"])
               for child in children):
            raise CheckpointEvidenceError("Completion checkpoint has unverified worker evidence")
        return task, *children

    def _publish_completion(self, project_id: str, task_id: str | None, checkpoint_id: str | None = None, *,
                            credentials: tuple[str, int] | None = None) -> str | None:
        row = None
        try:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                if checkpoint_id is None:
                    row = conn.execute(
                        """SELECT c.* FROM checkpoints c JOIN tasks t ON c.task_id = t.task_id
                             AND c.project_id = t.project_id
                           WHERE c.project_id = ? AND c.task_id = ? AND (c.pending_publication = 1
                             OR (c.session_id = t.session_id AND c.director_provider = t.director_provider))
                           ORDER BY c.rowid DESC LIMIT 1""", (project_id, task_id),
                    ).fetchone()
                else:
                    row = conn.execute(
                        "SELECT * FROM checkpoints WHERE project_id = ? AND checkpoint_id = ? AND task_id IS ?",
                        (project_id, checkpoint_id, task_id),
                    ).fetchone()
                    if row is None:
                        raise CheckpointEvidenceError("Staged checkpoint disappeared")
                evidence = self._completion_evidence(conn, project_id, task_id, row)
            finally:
                conn.close()

            guards = []
            for worker in evidence[1:]:
                if self._verify_delivery is None:
                    raise CheckpointEvidenceError("Delivery verifier unavailable for checkpoint publication")
                guards.append(self._verify_delivery(self._row_to_task(worker)))

            with self.transaction() as tx:
                if credentials is not None:
                    self._verify_fencing_tx(tx, project_id, *credentials)
                current = tx.execute(
                    "SELECT * FROM checkpoints WHERE checkpoint_id = ? AND project_id = ?",
                    (row["checkpoint_id"], project_id),
                ).fetchone() if row is not None else None
                if (row is not None and (current is None or any(
                    current[key] != row[key] for key in row.keys() if key not in ("pending_publication", "publication_issue")
                ))) or evidence != self._completion_evidence(tx, project_id, task_id, current):
                    raise CheckpointEvidenceError("Checkpoint or task evidence changed during verification")
                for guard in guards:
                    guard()
                if current is None:
                    return None
                if current["pending_publication"]:
                    tx.execute(
                        """UPDATE checkpoints SET pending_publication = 0, publication_issue = NULL
                           WHERE checkpoint_id = ?""", (current["checkpoint_id"],),
                    )
                    self.append_event(
                        "checkpoint.saved" if credentials else "checkpoint.recovered", current["director_provider"],
                        {"checkpoint_id": current["checkpoint_id"]}, project_id=project_id,
                        session_id=current["session_id"], task_id=task_id, conn=tx,
                    )
                return current["checkpoint_id"]
        except CheckpointEvidenceError as exc:
            if row is not None and row["pending_publication"]:
                reason = sanitize_persisted_text(str(exc))
                with self.transaction() as tx:
                    result = tx.execute(
                        """UPDATE checkpoints SET publication_issue = ? WHERE checkpoint_id = ?
                           AND project_id = ? AND pending_publication = 1 AND publication_issue IS NULL""",
                        (reason, row["checkpoint_id"], project_id),
                    )
                    if result.rowcount:
                        self.append_event(
                            "checkpoint.review_required", "oksoko.core",
                            {"checkpoint_id": row["checkpoint_id"], "reason": reason}, project_id=project_id,
                            session_id=row["session_id"], task_id=task_id, conn=tx,
                        )
            raise

    def repair_completion_checkpoint(self, project_id: str, task_id: str) -> str | None:
        """Validate cached completion and recover its staged checkpoint without a new execution."""
        return self._publish_completion(project_id, task_id)

    def repair_project_checkpoints(self, project_id: str) -> None:
        conn = self._connect()
        try:
            rows = conn.execute(
                """SELECT checkpoint_id, task_id FROM checkpoints WHERE project_id = ? AND pending_publication = 1
                   AND publication_issue IS NULL ORDER BY rowid""", (project_id,),
            ).fetchall()
        finally:
            conn.close()
        for row in rows:
            try:
                self._publish_completion(project_id, row["task_id"], row["checkpoint_id"])
            except CheckpointEvidenceError:
                continue

    # Use the same current checkpoint for search and handover. Match the
    # persisted shape of manual notices, including rows from older releases.
    _MEMORY_ORDER = """
        ORDER BY CASE WHEN task_id IS NULL
            AND summary GLOB 'Manual leadership handover from *'
            AND next_step = 'Continue project work with ' || director_provider || ' as DIRECTOR.'
            AND decisions_json LIKE '["Handover reason: %'
            AND completed_json = '[]' AND pending_json = '[]' AND test_evidence_json = '[]'
            AND failed_attempts_json = '[]' AND open_issues_json = '[]'
        THEN 1 ELSE 0 END, rowid DESC
    """

    def list_memory_checkpoints(self, project_id: str, checkpoint_id: str | None = None) -> list[CheckpointRecord]:
        with closing(self._connect()) as conn:
            query = ("SELECT * FROM checkpoints WHERE project_id = ? "
                     "AND pending_publication = 0 AND publication_issue IS NULL")
            if checkpoint_id is not None:
                rows = conn.execute(query + " AND checkpoint_id = ?", (project_id, checkpoint_id))
            else:
                rows = conn.execute(query + self._MEMORY_ORDER, (project_id,))
            return [self._row_to_checkpoint(row) for row in rows]

    def operational_memory(self, project_id: str) -> dict[str, Any]:
        """Project-filtered runtime metadata, without prompts, outputs or account secrets."""
        with closing(self._connect()) as conn:
            conn.execute("BEGIN")
            lease = conn.execute(
                "SELECT session_id, provider, fencing_token, active, acquired_at, expires_at "
                "FROM leases WHERE project_id = ?", (project_id,),
            ).fetchone()
            tasks = conn.execute(
                "SELECT task_id, parent_task_id, status, role, assigned_provider, next_retry_at "
                "FROM tasks WHERE project_id = ? ORDER BY rowid DESC", (project_id,),
            )
            jobs = conn.execute(
                "SELECT job_id, task_id, status, worker_profile, created_at "
                "FROM external_job_receipts WHERE project_id = ? ORDER BY rowid DESC", (project_id,),
            )
            return {"lease": dict(lease) if lease else None,
                    "tasks": [dict(row) for row in tasks], "external_jobs": [dict(row) for row in jobs]}

    def get_latest_checkpoint(self, project_id: str) -> CheckpointRecord | None:
        """Return project state, falling back to a manual handover notice if it is the only state."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                """SELECT * FROM checkpoints WHERE project_id = ? AND pending_publication = 0
                   AND publication_issue IS NULL
                   """ + self._MEMORY_ORDER + " LIMIT 1",
                (project_id,),
            ).fetchone()
            return self._row_to_checkpoint(row) if row else None

    def get_latest_task_checkpoint(
        self, project_id: str, task_id: str, *, session_id: str | None = None,
    ) -> CheckpointRecord | None:
        """Read the newest published checkpoint for a task or its outgoing director session."""
        with closing(self._connect()) as conn:
            query = """SELECT * FROM checkpoints WHERE project_id = ? AND task_id = ?
                       AND pending_publication = 0 AND publication_issue IS NULL"""
            params = (project_id, task_id)
            if session_id is not None:
                query += " AND session_id = ?"
                params += (session_id,)
            row = conn.execute(query + " ORDER BY rowid DESC LIMIT 1", params).fetchone()
            return self._row_to_checkpoint(row) if row else None

    def get_task_checkpoint(self, project_id: str, task_id: str, checkpoint_id: str) -> CheckpointRecord | None:
        """Read a published checkpoint belonging to the specified task."""
        conn = self._connect()
        try:
            row = conn.execute(
                """SELECT * FROM checkpoints WHERE project_id = ? AND task_id = ? AND checkpoint_id = ?
                   AND pending_publication = 0 AND publication_issue IS NULL""",
                (project_id, task_id, checkpoint_id),
            ).fetchone()
            return self._row_to_checkpoint(row) if row else None
        finally:
            conn.close()

    @staticmethod
    def _row_to_checkpoint(row: sqlite3.Row) -> CheckpointRecord:
        return CheckpointRecord(
            checkpoint_id=row["checkpoint_id"],
            project_id=row["project_id"],
            session_id=row["session_id"],
            task_id=row["task_id"],
            director_provider=row["director_provider"],
            workers=json.loads(row["workers_json"]),
            summary=row["summary"],
            completed_items=json.loads(row["completed_json"]),
            pending_items=json.loads(row["pending_json"]),
            decisions=json.loads(row["decisions_json"]),
            test_evidence=json.loads(row["test_evidence_json"]),
            failed_attempts=json.loads(row["failed_attempts_json"]),
            open_issues=json.loads(row["open_issues_json"]),
            next_step=row["next_step"],
            git_snapshot=json.loads(row["git_snapshot_json"]),
            created_at=row["created_at"],
        )

    def list_task_checkpoints(self, project_id: str, task_id: str) -> list[dict[str, Any]]:
        """Read all checkpoints for a task, including staged completion evidence."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM checkpoints WHERE project_id = ? AND task_id = ? ORDER BY rowid",
                (project_id, task_id),
            )
            return [
                {
                    **asdict(self._row_to_checkpoint(row)),
                    "pending_publication": bool(row["pending_publication"]),
                    "publication_issue": row["publication_issue"],
                }
                for row in rows
            ]
        finally:
            conn.close()
