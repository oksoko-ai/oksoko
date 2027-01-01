"""Durable local workflows and explicit approvals shared by user interfaces."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from itertools import islice
from pathlib import Path
from typing import Any
from uuid import uuid4

from oksoko.client_evidence import client_action_message, model_label, model_labels, reported_models
from oksoko.auth_profiles import PROFILE_NAME_RE
from oksoko.conversation import (
    MAX_MESSAGE_BYTES, ConversationError, ConversationService, _checked_text,
    _private_directory, _timestamp, recent_context,
)
from oksoko.core import PolicyViolationError
from oksoko.models import (
    ErrorKind, Mode, PermissionScope, ProjectRecord, ReadLimit, TaskRecord, TaskStatus,
    normalize_read_limit, parse_iso, team_recipe, team_worker_key,
)
from oksoko.outcomes import OutcomeEvidence, workflow_attempt
from oksoko.smart_routing import CandidateEvidence, attribution_label as _attribution_label
from oksoko.panel_i18n import translate, translate_service_text
from oksoko.platform import get_platform
from oksoko.security import sanitize_persisted_text
from oksoko.store import (
    reported_counts,
    FencingTokenError, ProjectAdmission, ProjectIdentityError, StateStore, StoreError, default_pid_alive,
    is_sqlite_contention, safe_error_detail,
)
from oksoko.telegram_bot import (
    BotError, TelegramAPI, bot_binding as telegram_bot_binding, load_config as load_telegram_config,
)
from oksoko.verification import UNVERIFIED_INPUT_REASON
from oksoko.work_execution import (
    DEFAULT_TOURNAMENT_CANDIDATES, INDEPENDENT_AGENT_COUNTS, MAX_TOURNAMENT_CANDIDATES,
    MIN_TOURNAMENT_CANDIDATES, MODES, WORK_ID, WORKSPACE_IDENTITY_STAGE,
    IncompleteStage, WorkCanceled, WorkExecution, WorkFailed, build_review_summary, is_stage_key,
    normalize_autopilot_config, phase_label, phase_labels,
    older_copy_sizes, private_copy_bytes, recovered_stage,
    attachment_file, blocked_stage_message, check_stage_output, cut_legacy_report, quota_stage_message,
    remove_attachment, remove_folder_copy, stage_context_intact, stage_key, work_directory_name, work_providers,
    work_workspace,
)
from oksoko.work_folders import FolderError, WorkFolders, project_root_for_folder

MAX_ATTACHMENT_TEXT = 20_000
MAX_IMAGE_BYTES = 2_000_000
MAX_WORK_BODY_BYTES = 2_800_000
MAX_PENDING = 24
TEXT_SUFFIXES = {".txt", ".md", ".csv", ".json", ".log"}
IMAGE_MEDIA = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
}
PENDING = ("awaiting_approval", "scheduled", "queued", "running", "canceling")
TERMINAL = ("succeeded", "failed", "canceled")
ACTIVE = ("running", "canceling")
_APPROVAL_EXPIRED = translate("tr", "error.schedule_expired")
_RECOVERY_REVIEW = translate("tr", "error.human_review")
_UNCONFIRMED = translate("tr", "error.work_request_unconfirmed")
_RECOVERY_RUNNING = "Core bu adımı hâlâ çalıştırıyor. Sonuç yeniden kontrol edilecek."
_RECOVERY_CANCELING = "Core bu adımı hâlâ çalıştırıyor. İptal doğrulanmalı."
_FILE_REFERENCE = re.compile(r"\b[\w./-]+\.(?:md|txt|csv|json|ya?ml|py|tsx?|jsx?)\b", re.IGNORECASE)
_DOCUMENT_COMMAND = re.compile(
    r"^\s*(?:please\s+)?(?:read|open|inspect|review)\b|\b(?:incele|oku|aç)(?=\s*(?:[,;:]|ve\b|ardından\b|$))",
    re.IGNORECASE,
)


def continues_after_restart(job: Mapping[str, Any]) -> bool:
    """Tell whether the next start of the panel can continue or must end a job that does not count as pending."""
    return (job["status"] == "interrupted" and job.get("phase", "") is not None
            or job["status"] == "needs_review" and job.get("error") in (_RECOVERY_RUNNING, _RECOVERY_CANCELING))


def _cancel_change(row: sqlite3.Row, *, single: bool = True, has_copy: bool = False) -> tuple[str, str | None] | None:
    status, error = row["status"], row["error"]
    if status == "running":
        return "canceling", error
    if status == "needs_review" and error == _RECOVERY_RUNNING:
        # Core can still run its step. Recovery ends the job after that.
        return status, _RECOVERY_CANCELING
    if (single and status in ("blocked", "needs_review") and error != _RECOVERY_CANCELING
            and (row["folder"] or has_copy)):
        return "canceled", error
    if status in ("awaiting_approval", "scheduled", "queued", "paused_quota") or (
        status == "interrupted" and row["phase"] is not None
    ):
        return "canceled", error
    return None


_SCHEMA = """
CREATE TABLE IF NOT EXISTS panel_work (
    id TEXT PRIMARY KEY,
    chat_id TEXT NOT NULL REFERENCES chats(id),
    request_key TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    text TEXT NOT NULL,
    title TEXT NOT NULL,
    mode TEXT NOT NULL,
    context TEXT NOT NULL,
    context_guard TEXT,
    attachment TEXT,
    attachment_name TEXT,
    folder TEXT,
    status TEXT NOT NULL,
    run_at TEXT,
    phase TEXT,
    steps TEXT NOT NULL DEFAULT '[]',
    selection TEXT,
    result TEXT,
    verification TEXT NOT NULL DEFAULT '[]',
    error TEXT,
    review INTEGER,
    share_state TEXT,
    owner_scope TEXT,
    owner_project_id TEXT,
    chat_workspace_id TEXT,
    candidate_count INTEGER,
    requested_model TEXT,
    requested_effort TEXT,
    autopilot_config TEXT,
    read_limit TEXT,
    review_summary TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (chat_id, request_key)
);
CREATE TABLE IF NOT EXISTS panel_work_ack (
    work_id TEXT PRIMARY KEY REFERENCES panel_work(id) ON DELETE CASCADE,
    acknowledged_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS panel_work_queue ON panel_work(status, run_at, created_at);
CREATE INDEX IF NOT EXISTS panel_work_request ON panel_work(request_key);
CREATE TABLE IF NOT EXISTS panel_work_stages (
    work_id TEXT NOT NULL REFERENCES panel_work(id),
    stage TEXT NOT NULL,
    result TEXT NOT NULL,
    PRIMARY KEY (work_id, stage)
);
CREATE TABLE IF NOT EXISTS panel_work_dispatches (
    work_id TEXT NOT NULL REFERENCES panel_work(id),
    stage TEXT NOT NULL,
    project_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    PRIMARY KEY (work_id, stage)
);
CREATE TABLE IF NOT EXISTS panel_work_metrics (
    attempt_id TEXT PRIMARY KEY,
    work_id TEXT NOT NULL REFERENCES panel_work(id),
    stage TEXT NOT NULL,
    task_id TEXT NOT NULL,
    category TEXT NOT NULL,
    role TEXT NOT NULL,
    provider TEXT NOT NULL,
    duration_seconds REAL NOT NULL,
    quota_points REAL,
    tokens INTEGER,
    input_tokens INTEGER,
    cached_input_tokens INTEGER,
    cache_read_input_tokens INTEGER,
    cache_creation_input_tokens INTEGER,
    output_tokens INTEGER,
    verification INTEGER,
    created_at TEXT NOT NULL,
    model TEXT,
    effort TEXT,
    verifier TEXT,
    reported_model TEXT,
    reported_models TEXT,
    model_warning TEXT,
    reported_effort TEXT,
    selection_reason TEXT,
    registration TEXT
);
CREATE INDEX IF NOT EXISTS panel_work_metrics_category
    ON panel_work_metrics(category, role, created_at);
CREATE TABLE IF NOT EXISTS telegram_thread_links (
    chat_id INTEGER NOT NULL,
    telegram_message_id INTEGER NOT NULL,
    owner_user_id INTEGER NOT NULL,
    bot_binding TEXT NOT NULL,
    owner_scope TEXT,
    workspace_id TEXT,
    conversation_id TEXT NOT NULL REFERENCES chats(id),
    work_job_id TEXT NOT NULL REFERENCES panel_work(id),
    shared_digest TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (chat_id, telegram_message_id)
);
CREATE INDEX IF NOT EXISTS telegram_thread_links_by_job ON telegram_thread_links(work_job_id);
CREATE TABLE IF NOT EXISTS telegram_thread_updates (
    owner_user_id INTEGER NOT NULL,
    update_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    telegram_message_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (owner_user_id, update_id)
);
"""
TELEGRAM_THREAD_ACTIONS = ("follow_up", "status", "cancel")
_SUMMARY_COLUMNS = (
    "id, chat_id, title, text, mode, status, phase, run_at, result, error, selection, share_state, "
    "created_at, updated_at, steps, verification, attachment_name, request_digest, review, folder, owner_project_id, "
    "chat_workspace_id, candidate_count, requested_model, requested_effort, autopilot_config, read_limit, "
    "review_summary"
)
_METRIC_COLUMNS = (
    "stage, role, provider, duration_seconds, quota_points, tokens, verification, model, effort, "
    "reported_model, reported_models, model_warning, reported_effort, selection_reason, "
    "input_tokens, cached_input_tokens, output_tokens, "
    "cache_read_input_tokens, cache_creation_input_tokens"
)


def _may_exist(path: Path) -> bool:
    """Tell whether a path exists. One that cannot be checked counts as existing."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except (OSError, ValueError):
        pass
    return True


def _stage_record(raw: bytes | None) -> dict[str, Any] | None:
    try:
        record = json.loads(raw.decode("utf-8")) if raw is not None else None
    except (ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) and record else None


def _workspace_identity(raw: bytes | None) -> str | None:
    identity = (_stage_record(raw) or {}).get("identity")
    # Some filesystems cannot report an inode.
    return identity if isinstance(identity, str) and not identity.endswith(":0") else None


def _digest(data: Any) -> str:
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _valid_digest(value: Any, expected: str) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value)) and hmac.compare_digest(value, expected)


def _load_steps(encoded: str) -> list[dict[str, Any]]:
    # The steps are only a display, so damaged ones must not stop the reader of a job.
    try:
        steps = json.loads(encoded)
    except (TypeError, ValueError, RecursionError):
        return []
    if not isinstance(steps, list) or not all(
        isinstance(step, dict) and isinstance(step.get("phase"), str) and "label" in step for step in steps
    ):
        return []
    labels = phase_labels.copy()
    seen_dynamic: set[str] = set()
    # The first step of each phase is the stage itself, followed by its numbered subtasks.
    for step in steps:
        phase = step["phase"]
        if phase in labels:
            step["label"] = labels.pop(phase)
        elif phase not in phase_labels and phase not in seen_dynamic:
            seen_dynamic.add(phase)
            step["label"] = phase_label(phase)
    return steps


def _explicit_file_request(text: str) -> bool:
    # Keep ordinary questions and pasted source material project-free.
    if any(marker in text for marker in ("https://", "http://", "```")):
        return False
    return any(
        _FILE_REFERENCE.search(line) and _DOCUMENT_COMMAND.search(line)
        for line in re.split(r"[.!?](?=\s|$)|\n", text)
    )


def _image_type(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR":
        return "image/png"
    if data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
        return "image/jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _attachment(value: Any) -> dict[str, str] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ConversationError(400, "Geçerli bir dosya ekleyin.")
    name = _checked_text(value.get("name"), "file name", 180)
    if name.startswith(".") or any(char in name for char in "/\\") or any(ord(char) < 32 for char in name):
        raise ConversationError(400, "Dosya adı geçersiz.")
    suffix = Path(name).suffix.lower()
    name = sanitize_persisted_text(name, 180) or "attachment" + suffix
    if value.keys() == {"name", "text"} and suffix in TEXT_SUFFIXES:
        text = _checked_text(value["text"], "attachment", MAX_ATTACHMENT_TEXT)
        return {"name": name, "text": sanitize_persisted_text(text, MAX_ATTACHMENT_TEXT) or ""}
    if value.keys() == {"name", "media_type", "data"} and suffix in IMAGE_MEDIA:
        encoded = value["data"]
        if not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_IMAGE_BYTES + 2) // 3):
            raise ConversationError(413, "Görsel en fazla 2 MB olabilir.")
        try:
            image = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            raise ConversationError(400, "Görsel verisi geçersiz.") from None
        media = _image_type(image)
        if media is None or media != value["media_type"] or media != IMAGE_MEDIA[suffix]:
            raise ConversationError(400, "PNG, JPEG veya WebP biçiminde bir görsel ekleyin.")
        if len(image) > MAX_IMAGE_BYTES:
            raise ConversationError(413, "Görsel en fazla 2 MB olabilir.")
        return {"name": name, "media_type": media, "data": base64.b64encode(image).decode("ascii")}
    raise ConversationError(400, "Desteklenen bir metin dosyası veya görsel ekleyin.")


_TOKEN_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens",
                 "cache_read_input_tokens", "cache_creation_input_tokens")


def _reported_count(value: Any) -> int | str:
    return value if type(value) is int and 0 <= value < 2**60 else "unknown"


def team_work_summary(store: StateStore, director: TaskRecord) -> list[dict[str, Any]]:
    if director.mode != Mode.TEAM or director.parent_task_id is not None:
        return []
    children = store.list_child_tasks(director.task_id, project_id=director.project_id)
    recipe = team_recipe(director.execution_spec)
    if recipe:
        by_key = {child.idempotency_key: child for child in children}
        workers = [by_key.get(team_worker_key(director.task_id, index, spec.get("idempotency_key")))
                   for index, spec in enumerate(recipe)]
    else:
        workers = children
    if not workers:
        return []
    return [_summarize_attempts(store, task, index) for index, task in enumerate((director, *workers))]


def effort_evidence(
    task: TaskRecord | None, attempts: Iterable[dict[str, Any]], store: StateStore | None = None,
) -> dict[str, str | None]:
    """Separate the selected effort from the launched and reported one. A blank selection is the provider default."""
    requested = _attribution_label((task.execution_spec or {}).get("effort")) if task else None
    planned = reported = attempt_id = recommended = None
    for attempt in attempts:
        if attempt.get("launch_acknowledged", attempt.get("launch_authorized")):
            attempt_id = attempt.get("attempt_id")
            planned = _attribution_label(attempt.get("effort"))
            reported = _attribution_label(json.loads(attempt.get("report") or "{}").get("reasoning_effort"))
    if (reported or "").lower() in {"default", "unknown", "auto"}:
        reported = None
    if store and task and attempt_id:
        for event in store.list_events(project_id=task.project_id, task_id=task.task_id,
                                       event_type="attempt.started", limit=500):
            payload = event["payload"]
            if isinstance(payload, dict) and payload.get("attempt_id") == attempt_id:
                route = payload.get("routing")
                if isinstance(route, dict):
                    recommended = _attribution_label(route.get("recommended_effort"))
                break
    return {"requested": requested, "recommended": recommended, "planned": planned, "sent": planned,
            "reported": reported,
            "source": "requested" if requested else "smart_routing" if planned else "provider_default"}


def _summarize_attempts(store: StateStore, task: TaskRecord | None, subtask: int) -> dict[str, Any]:
    fields = {key: "unknown" for key in ("profile", "model", "effort", *_TOKEN_FIELDS)}
    history = []
    previous_profile = None
    attempts = store.list_attributed_attempts(task.task_id) if task else ()
    for attempt in attempts:
        if not attempt.get("launch_acknowledged", attempt.get("launch_authorized")):
            continue
        profile = attempt["provider"]
        report = json.loads(attempt.get("report") or "{}")
        counts = reported_counts(report)
        models = reported_models(report)
        fields = {
            "profile": _attribution_label(profile) or "unknown",
            "model": ("mixed" if len(models) > 1 else (model_label(report.get("model"))
                      or _attribution_label(report.get("model")) or _attribution_label(attempt.get("model")) or "unknown")),
            "planned_model": model_label(attempt.get("model")) or _attribution_label(attempt.get("model")),
            "reported_model": models[0] if len(models) == 1 else None,
            "reported_models": models,
            "passed_model": model_label(report.get("passed_model")),
            "effort": (_attribution_label(report.get("reasoning_effort")) or _attribution_label(attempt.get("effort"))
                       or "unknown"),
            **{key: counts.get(key, "unknown") for key in _TOKEN_FIELDS},
        }
        observations = []
        for phase, column in (("before", "before_quota"), ("after", "after_quota")):
            saved = json.loads(attempt.get(column) or "null")
            observations.append({
                "kind": "account_quota_observation", "phase": phase,
                "observed_at": saved["observed_at"] if saved else None,
                "windows": saved["windows"] if saved else [],
            })
        history.append({
            **fields, "number": attempt["attempt_number"], "status": attempt["status"],
            "error_kind": attempt["error_kind"], "error_message": client_action_message(report),
            "retry": bool(history), "provider_switch": bool(history) and profile != previous_profile,
            "account_quota_observations": observations,
        })
        previous_profile = profile
    return {"subtask": subtask, "status": task.status.value if task else "pending", **fields,
            "effort_evidence": effort_evidence(task, attempts, store), "attempts": history}


class WorkService:
    def __init__(self, conversations: ConversationService, *, start: bool = True) -> None:
        self.conversations = conversations
        self.engine = conversations.engine
        self.outcomes = OutcomeEvidence(conversations._database, self._agent_family)
        self.folders = WorkFolders(
            self.engine.config.sensitive_excludes, self.engine._expected_state_roots(), self.engine.store,
        )
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._serve, name="oksoko-work")
        if conversations.read_only:
            return
        with conversations._database() as connection:
            connection.executescript(_SCHEMA)
            connection.execute("BEGIN IMMEDIATE")
            columns = {column[1] for column in connection.execute("PRAGMA table_info(panel_work)")}
            if "folder" not in columns:
                connection.execute("ALTER TABLE panel_work ADD COLUMN folder TEXT")
            if "owner_scope" not in columns:
                connection.execute("ALTER TABLE panel_work ADD COLUMN owner_scope TEXT")
            if "owner_project_id" not in columns:
                connection.execute("ALTER TABLE panel_work ADD COLUMN owner_project_id TEXT")
            if "chat_workspace_id" not in columns:
                connection.execute("ALTER TABLE panel_work ADD COLUMN chat_workspace_id TEXT")
                connection.execute(
                    """UPDATE panel_work SET chat_workspace_id =
                       (SELECT workspace_id FROM chats WHERE chats.id = panel_work.chat_id)"""
                )
            for column in ("requested_model", "requested_effort"):
                if column not in columns:
                    connection.execute(f"ALTER TABLE panel_work ADD COLUMN {column} TEXT")
            if "candidate_count" not in columns:
                connection.execute("ALTER TABLE panel_work ADD COLUMN candidate_count INTEGER")
            if "autopilot_config" not in columns:
                connection.execute("ALTER TABLE panel_work ADD COLUMN autopilot_config TEXT")
            if "read_limit" not in columns:
                connection.execute("ALTER TABLE panel_work ADD COLUMN read_limit TEXT")
            if "review_summary" not in columns:
                connection.execute("ALTER TABLE panel_work ADD COLUMN review_summary TEXT")
            metric_columns = {column[1] for column in connection.execute("PRAGMA table_info(panel_work_metrics)")}
            for column in _TOKEN_FIELDS:
                if column not in metric_columns:
                    connection.execute(f"ALTER TABLE panel_work_metrics ADD COLUMN {column} INTEGER")
            for column in ("model", "effort", "verifier", "reported_model", "reported_models", "model_warning", "reported_effort",
                           "selection_reason", "registration"):
                if column not in metric_columns:
                    connection.execute(f"ALTER TABLE panel_work_metrics ADD COLUMN {column} TEXT")
        if start:
            self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread.ident is not None:
            self._thread.join()

    @staticmethod
    def _row(
        connection: sqlite3.Connection, job_id: str, owner_scope: str | None = None, *,
        columns: str = _SUMMARY_COLUMNS,
    ) -> sqlite3.Row:
        row = None
        if isinstance(job_id, str) and WORK_ID.fullmatch(job_id):
            scope = " AND owner_scope = ?" if owner_scope is not None else ""
            params = (job_id, owner_scope) if owner_scope is not None else (job_id,)
            row = connection.execute(
                f"SELECT {columns} FROM panel_work WHERE id = ?{scope}", params,
            ).fetchone()
        if row is None:
            raise ConversationError(404, "İş bulunamadı.")
        return row

    @staticmethod
    def _expire_approvals(connection: sqlite3.Connection, now: str) -> None:
        connection.execute(
            """UPDATE panel_work SET status = 'canceled', error = ?, updated_at = ?
               WHERE status = 'awaiting_approval' AND julianday(run_at) <= julianday(?)""",
            (_APPROVAL_EXPIRED, now, now),
        )

    @staticmethod
    def _autopilot_config(row: sqlite3.Row) -> dict[str, Any] | None:
        raw = row["autopilot_config"] if "autopilot_config" in row.keys() else None
        if not raw:
            return None
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
            return normalize_autopilot_config(parsed)
        except (TypeError, ValueError, RecursionError):
            return None

    @staticmethod
    def _approval(row: sqlite3.Row) -> dict[str, Any]:
        autopilot = WorkService._autopilot_config(row)
        if autopilot is None:
            return {
                "digest": _digest(["schedule", row["id"], row["request_digest"], "chat_only", False, 1]),
                "scope": "read_only", "runs": 1,
            }
        return {
            "digest": _digest(["schedule", row["id"], row["request_digest"], "chat_only", False, 1, autopilot]),
            "scope": "read_only", "runs": 1, "autopilot": autopilot,
        }

    def _private_copy_path(self, row: sqlite3.Row) -> Path | None:
        attached = isinstance(row["attachment_name"], str)
        if ((row["folder"] or attached) and row["status"] not in (*PENDING, "paused_quota")
                and not continues_after_restart(dict(row))
                and isinstance(row["id"], str) and WORK_ID.fullmatch(row["id"])):
            image = work_workspace(self.engine, row["id"], "image")
            return image.parent if row["folder"] else image / attachment_file(row["attachment_name"])
        return None

    def _public(
        self, connection: sqlite3.Connection, row: sqlite3.Row, *, metric_columns: str = _METRIC_COLUMNS,
        listed: bool = False,
    ) -> dict[str, Any]:
        data = {key: row[key] for key in (
            "id", "chat_id", "title", "text", "mode", "status", "phase", "run_at",
            "result", "error", "selection", "share_state", "created_at", "updated_at",
        )}
        data["workspace_id"] = row["chat_workspace_id"]
        data["terminal"] = row["status"] in TERMINAL
        # Shared stages operate on chat context or isolated copies.
        data["delivery"] = {"state": "not_applicable", "changed_files": [], "applied": False}
        data["test_result"] = None
        data["quota_scope"] = "account_observations_only"
        data["access_scope"] = self.engine.describe_launch_access(PermissionScope.READ_ONLY)
        for column in ("requested_model", "requested_effort", "read_limit"):
            if row[column] is not None:
                data[column] = row[column]
        copy = self._private_copy_path(row)
        has_copy = copy is not None and _may_exist(copy)
        change = _cancel_change(row, has_copy=has_copy)
        data["cancelable"] = change is not None or has_copy
        if change and change[0] == "canceled" and row["status"] in ("blocked", "needs_review"):
            data["deletes_folder_copy"] = True
        data["project_id"] = row["owner_project_id"] or row["chat_workspace_id"]
        if row["mode"] == "tournament":
            data["candidate_count"] = row["candidate_count"] or DEFAULT_TOURNAMENT_CANDIDATES
        if (autopilot := self._autopilot_config(row)) is not None:
            data["autopilot"] = autopilot
        if data["error"]:
            data["error"] = translate_service_text("tr", data["error"])
        steps = _load_steps(row["steps"])
        data["steps"] = self._active_steps(connection, row, steps)
        # Like the steps, these values are only shown here. A damaged one must not hide the job or the list.
        try:
            verification = json.loads(row["verification"])
            json.dumps(verification, allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            verification = None
        data["verification"] = verification if isinstance(verification, list) and all(
            isinstance(check, dict) for check in verification) else []
        data["attachment"] = {"name": row["attachment_name"]} if row["attachment_name"] else None
        try:
            folder = json.loads(row["folder"]) if row["folder"] else None
        except (TypeError, ValueError, RecursionError):
            folder = None
        data["folder"] = folder["path"] if isinstance(folder, dict) and isinstance(folder.get("path"), str) else None
        if not data["project_id"] and isinstance(folder, dict) and isinstance(folder.get("project_id"), str):
            data["project_id"] = folder["project_id"] or None
        data.update(private_copy=str(copy) if has_copy else None, older_copies=[])
        if copy is not None and row["folder"]:
            data["older_copies"] = [str(path) for path in self.engine.store.workspace_checkouts(copy)
                                    if copy not in path.parents and _may_exist(path)]
        data["approval"] = self._approval(row) if row["status"] == "awaiting_approval" else None
        data["error_detail"] = None
        if (row["error"] and row["phase"] and (
            not self.conversations.read_only or
            {"work_id", "stage", "project_id", "idempotency_key"} <= self._columns(connection, "panel_work_dispatches")
        )):
            dispatch = connection.execute(
                "SELECT project_id, idempotency_key FROM panel_work_dispatches WHERE work_id = ? AND stage = ?",
                (row["id"], row["phase"]),
            ).fetchone()
            if dispatch is not None:
                task = self.engine.store.find_task_by_idempotency_key(dispatch["project_id"], dispatch["idempotency_key"])
                if task is not None:
                    data["error_detail"] = safe_error_detail(task.error_kind.value, task.error_message)
        data["metrics"] = []
        if metric_columns:
            data["metrics"] = [dict(item) for item in connection.execute(
                f"""SELECT {metric_columns} FROM panel_work_metrics
                    WHERE work_id = ? ORDER BY created_at, attempt_id""", (row["id"],),
            )]
        data["warnings"] = list(dict.fromkeys(
            f"{metric['stage']} · {metric['role']} {metric['provider']}. {metric['model_warning']}"
            for metric in data["metrics"] if metric.get("model_warning")
        ))
        for metric in data["metrics"]:
            try:
                models = json.loads(metric.get("reported_models") or "null")
            except (ValueError, TypeError, RecursionError):
                models = None
            metric["reported_models"] = model_labels(models)
        data["review"] = None
        if row["status"] == "succeeded" and row["mode"] not in ("court", "tournament"):
            data["review"] = {"digest": _digest(["review", row["id"], row["result"]]), "passed": row["review"]}
        data["review_summary"] = self._review_summary(row, data)
        data["wait_reason"] = self._wait_reason(connection, row, project_id=data["project_id"])
        data["recovery"] = (self._recovery_info(connection, row, verify_copy=not listed)
                            if row["status"] == "needs_review" else None)
        if (row["status"] == "needs_review" and data["recovery"] is not None
                and row["error"] in (None, _RECOVERY_REVIEW)):
            data["error"] = data["recovery"]["message"]
        return data

    def _review_summary(self, row: sqlite3.Row, data: dict[str, Any]) -> dict[str, Any] | None:
        raw = row["review_summary"] if "review_summary" in row.keys() else None
        if isinstance(raw, str) and raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and isinstance(parsed.get("subjects"), list):
                    return parsed
            except (TypeError, ValueError, RecursionError):
                pass
        if row["status"] not in TERMINAL and row["status"] != "needs_review":
            return None
        verification = data.get("verification") or []
        if not verification:
            return None
        # Fallback for legacy jobs saved before review_summary was recorded.
        subjects: list[dict[str, Any]] = []
        required = row["mode"] in ("court", "tournament") or (
            isinstance(data.get("autopilot"), dict)
            and data["autopilot"].get("verification") in ("independent_agent", "both")
        )
        missing_check = next(
            (check for check in verification if check.get("passed") is None),
            None,
        )
        if missing_check is not None:
            subjects.append({
                "subject": "final_answer",
                "stage": "verify",
                "required": required,
                "state": "required_missing" if required else "optional_missing",
                "provider": missing_check.get("provider"),
                "reason_code": "no_other_eligible_profile",
            })
        elif any(check.get("provider") for check in verification):
            passed_all = all(check.get("passed") is True for check in verification if check.get("provider"))
            provider = next((check.get("provider") for check in verification if check.get("provider")), None)
            subjects.append({
                "subject": "final_answer",
                "stage": "verify",
                "required": required,
                "state": "passed" if passed_all else "failed",
                "provider": provider,
                "reason_code": None,
            })
        else:
            subjects.append({
                "subject": "final_answer",
                "stage": None,
                "required": False,
                "state": "not_requested",
                "provider": None,
                "reason_code": None,
            })
        return build_review_summary(subjects, answer_status=row["status"])

    def _runner_active(self) -> bool:
        if self._thread.is_alive():
            return True
        path = self.conversations._history_dir / "work-runner"
        if not path.is_dir():
            return False
        try:
            with get_platform().directory_lock(path):
                return False
        except BlockingIOError:
            return True
        except (OSError, ValueError):
            return False

    def _quota_reset_at(self, row: sqlite3.Row, project_id: str | None) -> tuple[str | None, int | None]:
        now = datetime.now(timezone.utc)
        providers: list[str] = []
        try:
            folder = json.loads(row["folder"]) if row["folder"] else None
            providers, _ = self.folder_policy(
                folder if isinstance(folder, dict) else None,
                row["owner_project_id"],
                chat_workspace_id=row["chat_workspace_id"],
            )
        except Exception:
            providers = list(self.engine.config.allowed_providers)
        earliest: tuple[datetime, str] | None = None
        for name in providers:
            snapshot = self.engine.store.get_quota_snapshot(name)
            if snapshot is None:
                continue
            for window in snapshot.windows:
                if window.remaining_pct is not None and window.remaining_pct > 0:
                    continue
                if window.reset_at and (dt := parse_iso(window.reset_at)) is not None and dt > now:
                    if earliest is None or dt < earliest[0]:
                        earliest = (dt, window.reset_at)
        if earliest is None:
            return None, None
        return earliest[1], max(0, int((earliest[0] - now).total_seconds()))

    def _wait_reason(
        self, connection: sqlite3.Connection, row: sqlite3.Row, *, project_id: str | None,
    ) -> dict[str, Any] | None:
        status = row["status"]
        now = datetime.now(timezone.utc)
        now_iso = _timestamp()
        if status == "awaiting_approval":
            run_at = row["run_at"] or ""
            return {
                "code": "awaiting_approval",
                "queue_position": None,
                "estimated_wait_seconds": None,
                "run_at": row["run_at"],
                "message": translate("tr", "wait.awaiting_approval", run_at=run_at),
                "message_en": translate("en", "wait.awaiting_approval", run_at=run_at),
            }
        if status == "scheduled":
            run_at = row["run_at"]
            dt = parse_iso(run_at) if isinstance(run_at, str) else None
            if dt is not None and dt > now:
                wait_seconds = max(0, int((dt - now).total_seconds()))
                return {
                    "code": "scheduled",
                    "queue_position": None,
                    "estimated_wait_seconds": wait_seconds,
                    "run_at": run_at,
                    "message": translate("tr", "wait.scheduled", run_at=run_at),
                    "message_en": translate("en", "wait.scheduled", run_at=run_at),
                }
        elif status == "paused_quota":
            reset_at, wait_seconds = self._quota_reset_at(row, project_id)
            if reset_at is not None:
                return {
                    "code": "quota",
                    "queue_position": None,
                    "estimated_wait_seconds": wait_seconds,
                    "reset_at": reset_at,
                    "message": translate("tr", "wait.quota_reset", reset_at=reset_at),
                    "message_en": translate("en", "wait.quota_reset", reset_at=reset_at),
                }
            return {
                "code": "quota",
                "queue_position": None,
                "estimated_wait_seconds": None,
                "reset_at": None,
                "message": translate("tr", "wait.quota"),
                "message_en": translate("en", "wait.quota"),
            }
        elif status != "queued":
            return None

        # Compute 1-based queue position without exposing any details of other jobs.
        ahead = connection.execute(
            """SELECT COUNT(*) FROM panel_work
               WHERE (status = 'queued' OR (status = 'scheduled' AND julianday(run_at) <= julianday(?)))
               AND (created_at < ? OR (created_at = ? AND id < ?))""",
            (now_iso, row["created_at"], row["created_at"], row["id"]),
        ).fetchone()[0]
        position = int(ahead) + 1
        running_exists = connection.execute(
            "SELECT 1 FROM panel_work WHERE status IN ('running', 'canceling') AND id != ? LIMIT 1",
            (row["id"],),
        ).fetchone() is not None
        if running_exists:
            return {
                "code": "another_job_running",
                "queue_position": position,
                "estimated_wait_seconds": None,
                "message": translate("tr", "wait.another_job_running_pos", position=position),
                "message_en": translate("en", "wait.another_job_running_pos", position=position),
            }
        if project_id is not None:
            lease = self.engine.store.get_lease(project_id)
            if lease is not None and lease.active:
                return {
                    "code": "project_lock",
                    "queue_position": position,
                    "estimated_wait_seconds": None,
                    "message": translate("tr", "wait.project_lock", position=position),
                    "message_en": translate("en", "wait.project_lock", position=position),
                }
        if not self._runner_active():
            return {
                "code": "no_runner_active",
                "queue_position": position,
                "estimated_wait_seconds": None,
                "message": translate("tr", "wait.no_runner_active", position=position),
                "message_en": translate("en", "wait.no_runner_active", position=position),
            }
        if position > 1:
            return {
                "code": "queued_behind_others",
                "queue_position": position,
                "estimated_wait_seconds": None,
                "message": translate("tr", "wait.queued_behind_others", ahead=position - 1, position=position),
                "message_en": translate("en", "wait.queued_behind_others", ahead=position - 1, position=position),
            }
        return {
            "code": "ready",
            "queue_position": 1,
            "estimated_wait_seconds": None,
            "message": translate("tr", "wait.ready"),
            "message_en": translate("en", "wait.ready"),
        }

    @staticmethod
    def _snapshot_copy_matches(snapshot: Path, copy_dir: Path) -> bool:
        """Check that a stage's copied folder still matches its snapshot byte-for-byte."""
        def walk_files(root: Path) -> dict[str, bytes] | None:
            entries: dict[str, bytes] = {}
            try:
                for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                    dirnames.sort()
                    filenames.sort()
                    base = Path(dirpath)
                    for name in filenames:
                        full = base / name
                        info = os.lstat(full)
                        if not os.path.isfile(full) or full.is_symlink() or info.st_nlink != 1:
                            return None
                        rel = full.relative_to(root).as_posix()
                        entries[rel] = hashlib.sha256(full.read_bytes()).digest()
            except (OSError, ValueError):
                return None
            return entries

        snap_files = walk_files(snapshot)
        copy_files = walk_files(copy_dir)
        return snap_files is not None and copy_files is not None and snap_files == copy_files

    def _recovery_info(
        self, connection: sqlite3.Connection, row: sqlite3.Row, *, verify_copy: bool = True,
    ) -> dict[str, Any]:
        """Tell what was interrupted and whether the step can restart. A list skips the reading of folder copies;
        the preview of `resume` and the confirmed resume always verify them.
        """
        job_id = row["id"]
        phase = row["phase"]
        steps = _load_steps(row["steps"])
        completed_steps = [
            step["phase"] for step in steps
            if step.get("status") == "succeeded" and isinstance(step.get("phase"), str)
        ]
        if {"work_id", "stage", "result"} <= self._columns(connection, "panel_work_stages"):
            for saved_row in connection.execute(
                "SELECT stage FROM panel_work_stages WHERE work_id = ?", (job_id,),
            ):
                stage = saved_row["stage"]
                if (isinstance(stage, str) and ":" not in stage and stage not in ("roles",)
                        and stage not in completed_steps):
                    completed_steps.append(stage)
        completed_text = ", ".join(completed_steps) if completed_steps else "none"
        completed_text_tr = ", ".join(completed_steps) if completed_steps else "yok"
        next_preview_cmd = f"oksoko work resume {job_id}"
        next_confirm_cmd = f"oksoko work resume {job_id} --confirm"
        cancel_cmd = f"oksoko work cancel {job_id}"

        could_write = False
        may_incur_cost = True
        old_attempt_ended = True
        context_intact = True
        reason_key: str | None = None

        if row["error"] in (_RECOVERY_RUNNING, _RECOVERY_CANCELING):
            old_attempt_ended = False
            reason_key = "recovery.cannot_resume_running"
        elif not isinstance(phase, str) or not phase:
            context_intact = False
            reason_key = "recovery.cannot_resume_context"
        else:
            # Check if stage already saved a damaged or cut result.
            saved_stage_row = None
            if {"work_id", "stage", "result"} <= self._columns(connection, "panel_work_stages"):
                saved_stage_row = connection.execute(
                    "SELECT CAST(result AS BLOB) FROM panel_work_stages WHERE work_id = ? AND stage = ?",
                    (job_id, phase),
                ).fetchone()
            if saved_stage_row is not None:
                parsed_saved = _stage_record(saved_stage_row[0])
                if parsed_saved is None:
                    context_intact = False
                    reason_key = "recovery.cannot_resume_context"
                else:
                    try:
                        check_stage_output(parsed_saved, cut_legacy_report)
                    except IncompleteStage:
                        reason_key = "recovery.cannot_resume_cut"

            # Check folder & snapshot integrity if this job has a folder.
            if reason_key is None and verify_copy and row["folder"]:
                try:
                    folder = json.loads(row["folder"])
                    if not isinstance(folder, dict):
                        raise FolderError("Invalid folder")
                    self.folders.check(folder)
                    snapshot = work_workspace(self.engine, job_id, "snapshot")
                    ws = work_workspace(self.engine, job_id, phase)
                    if os.path.lexists(snapshot):
                        # The project that a run finds for the folder, also if the job does not name one.
                        owner = self.folder_project(
                            folder, row["owner_project_id"], chat_workspace_id=row["chat_workspace_id"],
                        )
                        self.folders.snapshot(
                            folder, snapshot, project_id=owner.project_id if owner else None, reuse_only=True,
                        )
                    if os.path.lexists(ws / "project"):
                        if not stage_context_intact(self.engine, ws):
                            raise FolderError("Stage context changed")
                        if os.path.isdir(snapshot) and not self._snapshot_copy_matches(snapshot, ws / "project"):
                            raise FolderError("Saved copy changed")
                except (ConversationError, FolderError, StoreError, ValueError, TypeError, OSError):
                    context_intact = False
                    reason_key = "recovery.cannot_resume_copy_changed"

            # Inspect Core project, lease, task, and attempts for the interrupted stage.
            if reason_key is None:
                store = self.engine.store
                ws = work_workspace(self.engine, job_id, phase)
                dispatch = None
                if {"work_id", "stage", "project_id", "idempotency_key"} <= self._columns(connection, "panel_work_dispatches"):
                    dispatch = connection.execute(
                        "SELECT project_id, idempotency_key FROM panel_work_dispatches WHERE work_id = ? AND stage = ?",
                        (job_id, phase),
                    ).fetchone()
                try:
                    project = store.get_project_by_path(ws)
                except (ProjectIdentityError, ValueError):
                    project = None
                    context_intact = False
                    reason_key = "recovery.cannot_resume_context"
                if reason_key is None and dispatch is not None and (
                    project is None or project.project_id != dispatch["project_id"]
                ):
                    context_intact = False
                    reason_key = "recovery.cannot_resume_context"
                if reason_key is None and project is not None:
                    if not self.conversations.read_only:
                        with suppress(StoreError, sqlite3.Error):
                            store.reconcile_stale_leases(project_id=project.project_id)
                    lease = store.get_lease(project.project_id)
                    if lease is not None and lease.active:
                        old_attempt_ended = False
                        reason_key = "recovery.cannot_resume_running"
                    key = dispatch["idempotency_key"] if dispatch is not None else self._dispatch_key(connection, job_id, phase)
                    task = store.find_task_by_idempotency_key(project.project_id, key)
                    if task is not None:
                        children = store.list_child_tasks(task.task_id, project_id=project.project_id)
                        all_tasks = (task, *children)
                        if any(
                            item.permission_scope not in (PermissionScope.CHAT_ONLY, PermissionScope.READ_ONLY)
                            for item in all_tasks
                        ):
                            could_write = True
                            reason_key = "recovery.cannot_resume_write"
                        if reason_key is None:
                            for item in all_tasks:
                                for att in store.list_attempts(item.task_id):
                                    pid = att.get("pid")
                                    if att.get("status") == "running" and (pid is None or default_pid_alive(pid)):
                                        old_attempt_ended = False
                                        reason_key = "recovery.cannot_resume_running"
                                        break
                                if reason_key is not None:
                                    break
                        if reason_key is None:
                            # A succeeded task only enters needs_review when its output was cut or unverified.
                            if task.status == TaskStatus.SUCCEEDED or any(
                                UNVERIFIED_INPUT_REASON in (item.error_message or "") for item in all_tasks
                            ) or any(
                                child.status == TaskStatus.SUCCEEDED and not store.completion_verified(child.task_id)
                                for child in children
                            ):
                                reason_key = "recovery.cannot_resume_cut"
                            elif (row["error"] or "").strip() and any(
                                marker in (row["error"] or "").lower()
                                for marker in ("truncat", "unverified", "cut", "kesil", "start time")
                            ):
                                reason_key = "recovery.cannot_resume_cut"

        can_resume = reason_key is None and not could_write and old_attempt_ended and context_intact
        reason_tr = translate("tr", reason_key) if reason_key else None
        reason_en = translate("en", reason_key) if reason_key else None
        if can_resume:
            message_tr = translate(
                "tr", "recovery.interrupted_step",
                step=phase, completed=completed_text_tr, command=next_preview_cmd,
            )
            message_en = translate(
                "en", "recovery.interrupted_step",
                step=phase, completed=completed_text, command=next_preview_cmd,
            )
        else:
            message_tr = f"{reason_tr or translate('tr', 'recovery.cannot_resume_other')} ({cancel_cmd})"
            message_en = f"{reason_en or translate('en', 'recovery.cannot_resume_other')} ({cancel_cmd})"
        return {
            "interrupted_step": phase,
            "completed_steps": completed_steps,
            "could_write": could_write,
            "may_incur_cost": may_incur_cost,
            "old_attempt_ended": old_attempt_ended,
            "context_intact": context_intact,
            "can_resume": can_resume,
            "reason": reason_tr,
            "reason_en": reason_en,
            "next_command": next_confirm_cmd if can_resume else cancel_cmd,
            "preview_command": next_preview_cmd if can_resume else cancel_cmd,
            "message": message_tr,
            "message_en": message_en,
            "digest": _digest(["resume-review", job_id, phase, row["updated_at"]]) if can_resume else None,
        }

    def stage_dispatch_key(self, job_id: str, stage: str) -> str:
        with self.conversations._database() as connection:
            return self._dispatch_key(connection, job_id, stage)

    def _dispatch_key(self, connection: sqlite3.Connection, job_id: str, stage: str) -> str:
        """Return the key of the newest confirmed attempt. An open connection holds the admission lock, so a second
        one in the same process would wait for itself.
        """
        if {"work_id", "stage", "result"} <= self._columns(connection, "panel_work_stages"):
            row = connection.execute(
                "SELECT CAST(result AS BLOB) FROM panel_work_stages WHERE work_id = ? AND stage = ?",
                (job_id, f"{stage}:resume"),
            ).fetchone()
            record = _stage_record(row[0]) if row is not None else None
            if isinstance(record, dict) and type(record.get("attempt")) is int and record["attempt"] >= 1:
                return stage_key(job_id, stage, record["attempt"])
        return stage_key(job_id, stage)

    def _active_steps(
        self, connection: sqlite3.Connection, row: sqlite3.Row, steps: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        phase = row["phase"]
        if row["status"] not in ACTIVE or phase is None:
            return steps
        try:
            project = self.engine.store.get_project_by_path(work_workspace(self.engine, row["id"], phase))
        except (ProjectIdentityError, ValueError):
            return steps
        if project is None:
            return steps
        task = self.engine.store.find_task_by_idempotency_key(
            project.project_id, self._dispatch_key(connection, row["id"], phase),
        )
        if task is None:
            return steps
        children = self.engine.store.list_child_tasks(task.task_id)
        return steps + [
            {"label": f"Alt görev {index}", "status": child.status.value, "provider": child.assigned_provider}
            for index, child in enumerate(children, start=1)
        ]

    @staticmethod
    def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
        return {row["name"] for row in connection.execute("SELECT name FROM pragma_table_info(?)", (table,))}

    @contextmanager
    def _job_database(
        self, owner_scope: str | None, *, require_owner: bool = False,
    ) -> Iterator[tuple[sqlite3.Connection | None, str, str]]:
        if not self.conversations.read_only:
            with self.conversations._database() as connection:
                yield connection, _SUMMARY_COLUMNS, _METRIC_COLUMNS
            return
        with self.conversations._read_database() as connection:
            available = self._columns(connection, "panel_work") if connection is not None else set()
            if not available or ((require_owner or owner_scope is not None) and "owner_scope" not in available):
                yield None, "", ""
                return
            columns = _SUMMARY_COLUMNS
            if "folder" not in available:
                columns = columns.replace(", folder", ", NULL AS folder")
            if "owner_project_id" not in available:
                columns = columns.replace(", owner_project_id", ", NULL AS owner_project_id")
            if "chat_workspace_id" not in available:
                columns = columns.replace(", chat_workspace_id", ", NULL AS chat_workspace_id")
            for column in ("requested_model", "requested_effort"):
                if column not in available:
                    columns = columns.replace(f", {column}", f", NULL AS {column}")
            if "candidate_count" not in available:
                columns = columns.replace(", candidate_count", ", NULL AS candidate_count")
            if "autopilot_config" not in available:
                columns = columns.replace(", autopilot_config", ", NULL AS autopilot_config")
            if "read_limit" not in available:
                columns = columns.replace(", read_limit", ", NULL AS read_limit")
            if "review_summary" not in available:
                columns = columns.replace(", review_summary", ", NULL AS review_summary")
            available_metrics = self._columns(connection, "panel_work_metrics")
            metrics = ", ".join(
                column if column in available_metrics else f"NULL AS {column}"
                for column in _METRIC_COLUMNS.split(", ")
            ) if available_metrics else ""
            yield connection, columns, metrics

    def _folder_matches_project(
        self, row: sqlite3.Row, project_id: str, projects: list[ProjectRecord],
    ) -> bool:
        if any(row[field] not in (None, project_id) for field in ("owner_project_id", "chat_workspace_id")):
            return False
        if row["folder"] is None:
            return True  # Folderless jobs are part of the shared operator queue.
        try:
            folder = json.loads(row["folder"])
            path = self.folders.root.resolve() / folder["path"]
        except (TypeError, ValueError, KeyError, RecursionError):
            return False  # A damaged folder cannot show that the job belongs to this project.
        project = self._project_for_folder(path, projects)
        if project is None or project.project_id != project_id:
            return False
        try:
            self.folders.check(folder)
        except FolderError:
            return False
        return True

    @staticmethod
    def _project_for_folder(path: Path, projects: list[ProjectRecord]) -> ProjectRecord | None:
        by_path = {Path(project.canonical_path): project for project in projects}
        return by_path.get(project_root_for_folder(path, by_path))

    def get(
        self, job_id: str, *, owner_scope: str | None = None, project_id: str | None = None,
        include_attribution: bool = False, require_binding: bool = False,
    ) -> dict[str, Any]:
        with self._job_database(owner_scope, require_owner=require_binding) as (connection, columns, metrics):
            if connection is None:
                raise ConversationError(404, "İş bulunamadı.")
            if require_binding:
                row = self._bound_row(connection, job_id, project_id, owner_scope, columns=columns)
            else:
                row = self._row(connection, job_id, owner_scope, columns=columns)
                if project_id is not None and not self._folder_matches_project(
                    row, project_id, self.engine.store.list_projects(),
                ):
                    raise ConversationError(404, "İş bulunamadı.")
            job = self._public(connection, row, metric_columns=metrics)
            if job["private_copy"]:
                job["private_copy_bytes"] = private_copy_bytes(self.engine, job_id, Path(job["private_copy"]))
            elif job["terminal"] and (row["folder"] or row["attachment_name"]):
                job["private_copy_bytes"] = 0
            if job["older_copies"]:
                job["older_copy_bytes"] = older_copy_sizes(self.engine, job["older_copies"])
            job["who_did_the_work"] = self._who_did_the_work(connection, job)
            if include_attribution:
                job["attribution"] = self._team_attribution(connection, job)
            return job

    def present(
        self, job: dict[str, Any], *, owner_scope: str | None = None, project_id: str | None = None,
        detailed: bool = False,
    ) -> dict[str, Any]:
        """Attach only stored evidence to an already authorized CLI or MCP receipt."""
        from oksoko.mcp_attribution import evidence_warnings, workflow_evidence

        rows = workflow_evidence(self, job["id"], owner_scope, project_id)
        job["job_id"] = job["id"]
        job["warnings"] = evidence_warnings(rows)
        if detailed:
            job["task_evidence"] = rows
        job["task_attribution"] = []
        assignments = []
        for row in rows:
            stage = row["stage"]
            role = stage.split("-")[0]
            if stage == "team":
                role = row["role"]
            elif stage == "verify" and job["mode"] == "court":
                role = "judge"
            else:
                role = {"watch": "observer", "plan": "planner", "verify": "reviewer"}.get(role, role)
            assignments.append({"stage": stage, "role": role, "profile": row["assigned_profile"]})
            job["task_attribution"].append({
                **{key: row[key] for key in ("task_id", "stage", "role", "status", "assigned_profile",
                                             "requested", "latest_handover", "handover_reason")},
                "workflow_role": role,
                "attempts": [{key: attempt[key] for key in (
                    "number", "status", "error_kind", "launch_acknowledged", "completion_verified",
                    "started_at", "finished_at", "elapsed_seconds", "planned", "passed", "reported", "selection",
                    "model_match", "model_warning", "error_message", "denied_actions", "reported_tokens", "reported_cache", "account_quota_observations",
                )} for attempt in row["attempts"]],
            })
        # Historical metrics contain account-wide changes and unsplit usage counts.
        for metric in job["metrics"]:
            metric.pop("quota_points", None)
            metric.pop("tokens", None)
        pending = job["status"] in PENDING
        state = "recorded" if rows else "pending" if pending else "unknown"
        reason = {
            "Ajan, geçerli kota ve izin kurallarına göre seçildi.": "Quota and permission rules",
            "Ajan, kota ve izin koşullarını sağlayan benzer işlerdeki doğrulanmış sonuçlara göre seçildi.":
                "Verified performance on similar work within quota and permission rules",
        }.get(job["selection"], job["selection"])
        if rows and job["mode"] in ("court", "tournament", "council"):
            reason = "Separate eligible profiles for independent roles" + (f". {reason}" if reason else "")
        plan = {
            "analysis": "Plan, one worker per planned step, synthesis and available reviews",
            "auto": "Summary or team analysis based on the request",
            "autopilot": "Scheduled automatic routing after approval",
            "court": "Author, critic and independent judge",
            "council": "Two independent perspectives and synthesis",
            "tournament": f"{job.get('candidate_count')} candidates and independent judging",
            "shadow": "Read-only risk observer and available review",
        }
        job["plan"] = {"state": state, "description": plan.get(job["mode"]), "assignments": assignments,
                       "selection_reason": reason or ("pending" if state == "pending" else "unknown")}
        job["selection"] = reason
        job["handovers"] = [
            {"stage": row["stage"], "role": row["workflow_role"], **row["latest_handover"],
             "reason": row["handover_reason"]} for row in job["task_attribution"] if row["latest_handover"]
        ]
        return job

    def feedback(
        self, job_id: str, *, owner_scope: str | None = None, project_id: str | None = None,
        include_attribution: bool = False, follow_seconds: int = 0, canceled: threading.Event | None = None,
        require_binding: bool = False,
    ) -> dict[str, Any]:
        if type(follow_seconds) is not int or not 0 <= follow_seconds <= 30:
            raise ConversationError(400, "Follow duration must be between 0 and 30 seconds.")
        deadline = time.monotonic() + follow_seconds
        delay = 0.5
        stop = canceled or threading.Event()
        while True:
            job = self.get(job_id, owner_scope=owner_scope, project_id=project_id,
                           include_attribution=include_attribution, require_binding=require_binding)
            remaining = deadline - time.monotonic()
            if job["status"] not in ("queued", "running", "canceling") or remaining <= 0:
                break
            if stop.wait(min(delay, remaining)):
                break
            delay = min(delay * 2, 4)
        return self.present(job, owner_scope=owner_scope, project_id=project_id, detailed=include_attribution)

    def _delivery_matches(self, row: sqlite3.Row, project_id: str | None, projects: list[ProjectRecord]) -> bool:
        bound = row["owner_project_id"] or row["chat_workspace_id"]
        if row["folder"]:
            try:
                bound = bound or json.loads(row["folder"])["project_id"]
            except (ValueError, KeyError, TypeError, RecursionError):
                return False
        return (bound or None) == project_id and (
            project_id is None or self._folder_matches_project(row, project_id, projects)
        )

    def missed(self, *, owner_scope: str | None = None, project_id: str | None = None) -> list[dict[str, Any]]:
        """Read a bounded batch. Only explicit acknowledgement consumes a result."""
        with self.conversations._database() as connection:
            projects = self.engine.store.list_projects() if project_id else []
            rows = connection.execute(
                f"""SELECT {_SUMMARY_COLUMNS} FROM panel_work w
                    WHERE owner_scope IS ? AND status IN (?,?,?)
                    AND (owner_scope IS NOT NULL OR share_state IS NOT 'sent' OR NOT EXISTS (
                        SELECT 1 FROM telegram_thread_links t WHERE t.work_job_id = w.id
                        AND t.owner_scope IS NULL AND t.conversation_id = w.chat_id
                        AND t.workspace_id IS w.chat_workspace_id AND t.telegram_message_id > 0
                    ))
                    AND NOT EXISTS (SELECT 1 FROM panel_work_ack a WHERE a.work_id = w.id)
                    ORDER BY updated_at, id""", (owner_scope, *TERMINAL),
            )
            ids = list(islice((row["id"] for row in rows if self._delivery_matches(row, project_id, projects)), 10))
        return [self.feedback(job_id, owner_scope=owner_scope, project_id=project_id) for job_id in ids]

    def reconnect(
        self, *, owner_scope: str | None = None, project_id: str | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Separate actionable stops from terminal deliveries. Never resume or acknowledge on read."""
        with self.conversations._database() as connection:
            projects = self.engine.store.list_projects() if project_id else []
            rows = connection.execute(
                f"""SELECT {_SUMMARY_COLUMNS} FROM panel_work WHERE owner_scope IS ?
                    AND status IN ('paused_quota', 'blocked', 'needs_review', 'interrupted')
                    ORDER BY updated_at DESC, id""", (owner_scope,),
            )
            attention = list(islice(({
                "job_id": row["id"], "status": row["status"], "phase": row["phase"],
                "project_id": project_id, "updated_at": row["updated_at"],
            } for row in rows if not continues_after_restart(dict(row))
                and self._delivery_matches(row, project_id, projects)), 10))
        return {"jobs": self.missed(owner_scope=owner_scope, project_id=project_id), "attention": attention}

    def acknowledge(
        self, job_id: str, *, owner_scope: str | None = None, project_id: str | None = None,
    ) -> dict[str, Any]:
        # A job has one immutable owner/project binding. NULL is the local queue only.
        with self.conversations._database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, job_id, owner_scope, columns=_SUMMARY_COLUMNS + ", owner_scope")
            if row["owner_scope"] != owner_scope or not self._delivery_matches(
                row, project_id, self.engine.store.list_projects() if project_id else [],
            ):
                raise ConversationError(404, "İş bulunamadı.")
            if row["status"] not in TERMINAL:
                raise ConversationError(409, "Only terminal results can be acknowledged.")
            inserted = connection.execute("INSERT OR IGNORE INTO panel_work_ack VALUES (?, ?)", (job_id, _timestamp()))
            return {"job_id": job_id, "acknowledged": True, "already_acknowledged": not inserted.rowcount}

    def _who_did_the_work(self, connection: sqlite3.Connection, job: dict[str, Any]) -> list[dict[str, Any]]:
        if not any(step.get("phase") == "team" for step in job["steps"]):
            return []
        store = self.engine.store
        key = self._dispatch_key(connection, job["id"], "team")
        director = None
        if {"work_id", "stage", "project_id", "idempotency_key"} <= self._columns(connection, "panel_work_dispatches"):
            dispatch = connection.execute(
                "SELECT project_id, idempotency_key FROM panel_work_dispatches WHERE work_id = ? AND stage = 'team'",
                (job["id"],),
            ).fetchone()
            if dispatch is not None and is_stage_key(job["id"], "team", dispatch["idempotency_key"]):
                director = store.find_task_by_idempotency_key(dispatch["project_id"], dispatch["idempotency_key"])
        if director is None and {"work_id", "stage", "result"} <= self._columns(connection, "panel_work_stages"):
            saved = connection.execute(
                "SELECT result FROM panel_work_stages WHERE work_id = ? AND stage = 'team'", (job["id"],),
            ).fetchone()
            if saved is not None and (task_id := json.loads(saved["result"]).get("task_id")):
                director = store.get_task(task_id)
        return team_work_summary(store, director) if director and is_stage_key(job["id"], "team", director.idempotency_key or "") else []

    def _team_attribution(self, connection: sqlite3.Connection, job: dict[str, Any]) -> list[dict[str, Any]]:
        stage = next((step for step in job["steps"] if step.get("phase") == "team"), None)
        if stage is None or stage["status"] != "succeeded":
            return []
        if not {"work_id", "stage", "result"} <= self._columns(connection, "panel_work_stages"):
            return []
        saved = connection.execute(
            "SELECT result FROM panel_work_stages WHERE work_id = ? AND stage = 'team'", (job["id"],),
        ).fetchone()
        if saved is None:
            return []
        result = json.loads(saved["result"])
        store = self.engine.store
        task_id = result.get("task_id")
        director = store.get_task(task_id) if task_id else None
        if (director is None or director.mode != Mode.TEAM or director.parent_task_id is not None
                or not is_stage_key(job["id"], "team", director.idempotency_key or "")):
            return []
        workers = {task.task_id: task for task in store.list_child_tasks(director.task_id, project_id=director.project_id)}
        tokens = {}
        if {"work_id", "stage", "task_id", "attempt_id", "tokens"} <= self._columns(connection, "panel_work_metrics"):
            tokens = {
                (row["task_id"], row["attempt_id"]): row["tokens"]
                for row in connection.execute(
                    "SELECT task_id, attempt_id, tokens FROM panel_work_metrics WHERE work_id = ? AND stage = 'team'",
                    (job["id"],),
                )
            }
        rows = [self._attempt_attribution(director, 0, tokens)]
        rows.extend(
            self._attempt_attribution(workers.get(worker.get("task_id")), index, tokens)
            for index, worker in enumerate(result.get("worker_results") or (), start=1)
        )
        now = datetime.now(timezone.utc)
        quotas = {}
        for row in rows:
            profiles = dict.fromkeys(attempt["profile"] for attempt in row["attempts"] if attempt["profile"])
            for profile in profiles:
                if profile not in quotas:
                    quotas[profile] = self._cached_account_quota(profile, now)
            row["account_quota"] = [quotas[profile] for profile in profiles]
        return rows

    def _cached_account_quota(self, profile: str, now: datetime) -> dict[str, Any]:
        snapshot = self.engine.store.get_quota_snapshot(profile)
        result = {"profile": profile, "observed_at": None, "windows": []}
        if snapshot is None or not snapshot.windows:
            return result
        observed = parse_iso(snapshot.observed_at)
        result["observed_at"] = observed.isoformat() if observed else None
        fresh = snapshot.is_fresh(now)
        for window in snapshot.windows:
            reset = parse_iso(window.reset_at)
            result["windows"].append({
                "name": sanitize_persisted_text(window.name, 120),
                "remaining_pct": window.remaining_pct,
                "reset_at": reset.isoformat() if reset else None,
                "stale": not fresh or (reset is not None and reset <= now),
            })
        return result

    def _attempt_attribution(
        self, task: TaskRecord | None, subtask: int, tokens: dict[tuple[str, str], int | None],
    ) -> dict[str, Any]:
        history = []
        values = {"subtask": subtask, "profile": None, "model": None, "effort": None, "tokens": None,
                  "attempts": history}
        if task is None:
            return values
        attempts = self.engine.store.list_attempts(task.task_id)
        previous_provider = None
        for attempt in attempts:
            provider = attempt["provider"]
            count = tokens.get((task.task_id, attempt["attempt_id"]))
            fields = {
                "profile": _attribution_label(provider),
                "model": _attribution_label(attempt.get("model")),
                "effort": _attribution_label(attempt.get("effort")),
                "tokens": count if type(count) is int and count >= 0 else None,
            }
            if (attempt is attempts[-1] and task.status == TaskStatus.SUCCEEDED
                    and attempt["status"] == "succeeded" and attempt.get("completion_verified")
                    and attempt["session_id"] == task.session_id and provider == task.assigned_provider):
                values.update(fields)
            # Legacy stores used launch_authorized only after receiving the launch acknowledgement.
            if attempt.get("launch_acknowledged", attempt.get("launch_authorized")):
                history.append({
                    **fields, "number": attempt["attempt_number"], "status": _attribution_label(attempt["status"]),
                    "error_kind": _attribution_label(attempt["error_kind"]),
                    "retry": bool(history), "provider_switch": bool(history) and provider != previous_provider,
                })
                previous_provider = provider
        return values

    def _bound_row(
        self, connection: sqlite3.Connection, job_id: str, project_id: str | None, owner_scope: str | None,
        *, columns: str = _SUMMARY_COLUMNS,
    ) -> sqlite3.Row:
        """Authorize the same row used for the receipt, including on each follow poll."""
        row = self._row(connection, job_id, owner_scope, columns=columns + ", owner_scope")
        if row["owner_scope"] != owner_scope or (project_id is not None and not self._delivery_matches(
            row, project_id, self.engine.store.list_projects(),
        )):
            raise ConversationError(404, "İş bulunamadı.")
        return row

    def require_bound_job(self, job_id: str, project_id: str | None, *, owner_scope: str | None = None) -> None:
        """Check the immutable job binding before actions."""
        with self.conversations._database() as connection:
            self._bound_row(connection, job_id, project_id, owner_scope)

    def list(
        self, *, owner_scope: str | None = None, project_id: str | None = None, exact_project: bool = False,
        local_only: bool = False,
    ) -> list[dict[str, Any]]:
        with self._job_database(owner_scope, require_owner=local_only) as (connection, columns, metrics):
            if connection is None:
                return []
            scope = "AND owner_scope = ?" if owner_scope is not None else ""
            params = (owner_scope,) if owner_scope is not None else ()
            if local_only:
                scope += " AND owner_scope IS NULL"
            limit = "LIMIT 100" if project_id is None else ""
            rows = connection.execute(
                f"""SELECT {columns} FROM panel_work WHERE typeof(id) = 'text' {scope} ORDER BY
                   CASE WHEN status IN ('awaiting_approval','scheduled','queued','running','canceling')
                        THEN 0 ELSE 1 END, created_at DESC, id {limit}""", params,
            )
            if project_id is not None:
                projects = self.engine.store.list_projects()
                matches = self._delivery_matches if exact_project else self._folder_matches_project
                rows = islice((row for row in rows if matches(row, project_id, projects)), 100)
            return [self._public(connection, row, metric_columns=metrics, listed=True) for row in rows]

    def folder_policy(
        self, folder: dict[str, str] | None, owner_project_id: str | None = None, *,
        chat_workspace_id: str | None = None,
    ) -> tuple[list[str], dict[str, float]]:
        config = self.engine.refresh_config()
        project = self.folder_project(folder, owner_project_id, chat_workspace_id=chat_workspace_id)
        policy = project or config
        return work_providers(self.engine, policy.allowed_providers, has_folder=bool(folder)), policy.quota_reserves

    def folder_project(
        self, folder: dict[str, str] | None, owner_project_id: str | None, *,
        chat_workspace_id: str | None = None,
    ) -> ProjectRecord | None:
        if chat_workspace_id is not None:
            project = self.conversations._validate_workspace(chat_workspace_id)
            if folder:
                self.folders.check(folder)
                path = self.folders.root.resolve() / folder["path"]
                projects = self.engine.store.list_projects()
                selected = self._project_for_folder(path, projects)
                if selected is None or selected.project_id != chat_workspace_id or any(
                    other.project_id != chat_workspace_id and Path(other.canonical_path).is_relative_to(path)
                    for other in projects
                ):
                    raise ConversationError(409, translate("en", "error.work_chat_folder"))
                return self.engine.require_project(Path(project.canonical_path), expected_project_id=chat_workspace_id)
            return project
        if owner_project_id is not None:
            project = self.engine.store.get_project(owner_project_id)
            selected = self.folders.root.resolve() / folder["path"] if folder else None
            if project is None or selected != Path(project.canonical_path):
                raise ConversationError(409, "Project authorization changed for this workflow.")
            self.folders.check(folder)
            return self.engine.require_project(selected, expected_project_id=owner_project_id)
        if folder:
            path = self.folders.root.resolve() / folder["path"]
            project = self._project_for_folder(path, self.engine.store.list_projects())
            if project is not None:
                return self.engine.require_project(Path(project.canonical_path), expected_project_id=project.project_id)
        return None

    def folder_for_project(self, project_path: Path) -> str:
        try:
            return project_path.resolve().relative_to(self.folders.root.resolve()).as_posix()
        except ValueError:
            raise ConversationError(400, "Registered project is outside the configured workflow folder root.") from None

    def submit(
        self, chat_id: str | None, data: dict[str, Any], *, owner_scope: str | None = None,
        owner_project_id: str | None = None, admission: ProjectAdmission | None = None,
    ) -> dict[str, Any]:
        if (owner_scope is None) != (owner_project_id is None) or (owner_scope is not None and chat_id is not None):
            raise ConversationError(400, "Scoped workflows require a bound project and a new conversation.")
        if not {"text", "mode", "request_id"} <= data.keys() <= {
            "text", "mode", "request_id", "run_at", "attachment", "folder", "candidate_count", "workspace_id",
            "model", "effort", "autopilot", "read_limit",
        } or ("workspace_id" in data and (owner_scope is not None or not isinstance(data["workspace_id"], str))):
            raise ConversationError(400, "İş isteği geçersiz.")
        workspace_id = data.get("workspace_id")
        text = _checked_text(data["text"], "request", MAX_MESSAGE_BYTES)
        text = sanitize_persisted_text(text.strip(), MAX_MESSAGE_BYTES) or ""
        request_id = _checked_text(data["request_id"], "request ID", 128)
        mode = data["mode"]
        if not isinstance(mode, str) or mode not in MODES:
            raise ConversationError(400, "Geçerli bir çalışma biçimi seçin.")
        preferences = {key: data[key] for key in ("model", "effort") if data.get(key) is not None}
        if any(_attribution_label(value) is None for value in preferences.values()):
            raise ConversationError(400, "Invalid model or effort preference.")
        try:
            read_limit = normalize_read_limit(data.get("read_limit"))
        except ValueError as exc:
            raise ConversationError(400, str(exc)) from None
        candidate_count = data.get("candidate_count", DEFAULT_TOURNAMENT_CANDIDATES)
        if "candidate_count" in data and (
            mode != "tournament" or type(candidate_count) is not int
            or not MIN_TOURNAMENT_CANDIDATES <= candidate_count <= MAX_TOURNAMENT_CANDIDATES
        ):
            raise ConversationError(
                400, f"candidate_count requires Tournament mode and an integer from "
                f"{MIN_TOURNAMENT_CANDIDATES} to {MAX_TOURNAMENT_CANDIDATES}.",
            )
        raw_time = data.get("run_at")
        stamp = None
        autopilot_config = None
        if mode == "autopilot":
            if not isinstance(raw_time, str) or len(raw_time) > 40:
                raise ConversationError(400, "Autopilot için bir zaman seçin.")
            selected = parse_iso(raw_time)
            if selected is None or not (raw_time.endswith("Z") or re.search(r"[+-]\d\d:\d\d$", raw_time)):
                raise ConversationError(400, "Çalıştırma zamanı geçersiz.")
            stamp = selected.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            if data.get("autopilot") is not None:
                try:
                    autopilot_config = normalize_autopilot_config(data["autopilot"])
                except ValueError as exc:
                    raise ConversationError(400, str(exc)) from None
        elif raw_time is not None:
            raise ConversationError(400, "Zamanlama yalnızca Autopilot için kullanılabilir.")
        elif data.get("autopilot") is not None:
            raise ConversationError(400, "Autopilot limits can only be used with Autopilot mode.")
        attachment = _attachment(data.get("attachment"))
        key = _digest(request_id if owner_scope is None else ["owner", owner_scope, request_id])

        def verify_binding(binding: dict[str, str] | None, saved: sqlite3.Row | None = None) -> None:
            if admission is None:
                return
            if (not binding or admission.directory is None or admission.project_id != owner_project_id
                    or binding.get("project_id") != admission.project_id
                    or binding.get("canonical_path") != str(admission.directory[0])
                    or binding.get("identity") != admission.directory[1]
                    or (saved is not None and (saved["owner_project_id"] != admission.project_id
                                               or json.loads(saved["folder"] or "null") != binding))):
                raise FencingTokenError("Workflow project binding changed")
            self.engine.store.verify_admission(admission)

        if admission is not None:
            self.engine.store.verify_admission(admission)
        with self.conversations._database() as connection:

            def earlier() -> sqlite3.Row | None:
                if chat_id is None:
                    return connection.execute(
                        f"""SELECT {_SUMMARY_COLUMNS} FROM panel_work WHERE request_key = ?
                            AND owner_scope IS ? AND chat_workspace_id IS ? LIMIT 1""",
                        (key, owner_scope, workspace_id),
                    ).fetchone()
                return connection.execute(
                    f"SELECT {_SUMMARY_COLUMNS} FROM panel_work WHERE chat_id = ? AND request_key = ?", (chat_id, key),
                ).fetchone()

            try:
                # Work from a project chat names that project, like its messages.
                if workspace_id is not None:
                    self.conversations._validate_workspace(workspace_id)
                if chat_id is not None:
                    chat = self.conversations._chat_row(connection, chat_id, workspace_id=workspace_id)
                    workspace_id = chat["workspace_id"]
                folder = None
                if data.get("folder") is not None:
                    try:
                        folder = self.folders.bind(_checked_text(data["folder"], "folder", 1024))
                    except FolderError as exc:
                        raise ConversationError(400, str(exc)) from None
                verify_binding(folder)
                if owner_project_id is not None or workspace_id is not None:
                    self.folder_project(folder, owner_project_id, chat_workspace_id=workspace_id)
            except ConversationError:
                # The answer to an earlier copy of this request may have been lost. Then its ID must stay usable.
                if earlier() is None:
                    raise
                raise ConversationError(409, _UNCONFIRMED, code="work_request_unconfirmed") from None

            def request_digest(binding: dict[str, str] | None) -> str:
                inputs = [mode, text, stamp, attachment]
                if binding:
                    inputs.append(binding)
                if candidate_count != DEFAULT_TOURNAMENT_CANDIDATES:
                    inputs.append({"candidate_count": candidate_count})
                if preferences:
                    inputs.append(preferences)
                if autopilot_config is not None:
                    inputs.append({"autopilot": autopilot_config})
                if read_limit is not None:
                    inputs.append({"read_limit": read_limit.value})
                return _digest(inputs)

            digest = request_digest(folder)
            connection.execute("BEGIN IMMEDIATE")
            verify_binding(folder)
            prev = earlier()
            if prev is not None:
                if not hmac.compare_digest(prev["request_digest"], digest):
                    if folder and prev["folder"]:
                        saved = json.loads(prev["folder"])
                        if isinstance(saved, dict) and saved.get("path") == folder["path"] and hmac.compare_digest(
                            prev["request_digest"], request_digest(saved)
                        ):
                            raise ConversationError(409, _UNCONFIRMED, code="work_request_unconfirmed")
                    raise ConversationError(409, "Bu iş isteği daha önce başka bilgilerle gönderildi.")
                verify_binding(folder, prev)
                replay = self._public(connection, prev)
                verify_binding(folder, prev)
                return replay
            context = "" if chat_id is None or mode == "autopilot" else recent_context(connection, chat_id)
            if not (folder or context or (attachment and "text" in attachment)) and _explicit_file_request(text):
                raise ConversationError(400, "Bu iş dosya incelemesi istiyor. Proje veya klasör seçin ya da dosyayı ekleyin.")
            if read_limit == ReadLimit.PROJECT:
                providers, _ = self.folder_policy(folder, owner_project_id, chat_workspace_id=workspace_id)
                try:
                    self.engine._require_read_limit(
                        read_limit, PermissionScope.READ_ONLY, allowed_providers=providers,
                    )
                except PolicyViolationError as exc:
                    raise ConversationError(409, str(exc)) from None
            required = candidate_count + 1 if mode == "tournament" else INDEPENDENT_AGENT_COUNTS.get(mode)
            if required:
                profiles = self.engine.registry.profiles_map()
                enabled = self.engine.registry.names(only_enabled=True)
                providers, _ = self.folder_policy(folder, owner_project_id, chat_workspace_id=workspace_id)
                families = {profiles[name].agent for name in providers
                            if name in enabled and name in profiles}
                if len(families) < required:
                    raise ConversationError(
                        409, f"Bu çalışma biçimi için {required} farklı ajan gerekiyor. "
                             "Tek ajanla Analiz ekibi seçeneğini kullanabilirsiniz.",
                    )
            if stamp is not None:
                now = datetime.now(timezone.utc)
                if not now < selected <= now + timedelta(days=30):
                    raise ConversationError(400, "Önümüzdeki 30 gün içinde bir zaman seçin.")
            verify_binding(folder)
            self._expire_approvals(connection, _timestamp())
            placeholders = ",".join("?" for _ in PENDING)
            if connection.execute(
                f"SELECT COUNT(*) FROM panel_work WHERE status IN ({placeholders})", PENDING,
            ).fetchone()[0] >= MAX_PENDING:
                raise ConversationError(409, "İş sırası dolu. Bir iş tamamlandığında tekrar deneyin.")
            job_id, now_text = uuid4().hex, _timestamp()
            title = " ".join(text.split())[:80]
            if chat_id is None:
                chat_id = uuid4().hex
                connection.execute("INSERT INTO chats (id, title, updated_at, workspace_id) VALUES (?, ?, ?, ?)",
                                   (chat_id, title, now_text, workspace_id))
            status = "awaiting_approval" if stamp else "queued"
            connection.execute(
                """INSERT INTO panel_work (id, chat_id, request_key, request_digest, text, title, mode, context,
                   attachment, attachment_name, folder, status, run_at, created_at, updated_at, owner_scope,
                   owner_project_id, chat_workspace_id, candidate_count, requested_model, requested_effort,
                   autopilot_config, read_limit)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (job_id, chat_id, key, digest, text, title, mode, context,
                 json.dumps(attachment, ensure_ascii=False), attachment["name"] if attachment else None,
                 json.dumps(folder, ensure_ascii=False) if folder else None, status, stamp, now_text, now_text,
                 owner_scope, owner_project_id, workspace_id, candidate_count if mode == "tournament" else None,
                 preferences.get("model"), preferences.get("effort"),
                 json.dumps(autopilot_config, ensure_ascii=False, sort_keys=True)
                 if autopilot_config is not None else None,
                 read_limit.value if read_limit is not None else None),
            )
            connection.execute(
                """UPDATE chats SET updated_at = ?, title = CASE
                   WHEN title = 'New chat' THEN ? ELSE title END WHERE id = ?""", (now_text, title, chat_id),
            )
            row = self._row(connection, job_id)
            if admission is not None:
                # History already excludes forget and rebind. Grant edits use the
                # project startup lock, so keep it through the actual history commit.
                with self.engine.store.project_settings_lock(admission.project_id):
                    verify_binding(folder, row)
                    connection.commit()
        self._wake.set()
        with self.conversations._database() as connection:
            return self._public(connection, row)

    def approve(self, job_id: str, digest: Any, *, owner_scope: str | None = None) -> dict[str, Any]:
        with self.conversations._database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, job_id, owner_scope)
            if not _valid_digest(digest, self._approval(row)["digest"]):
                raise ConversationError(409, "Bu zamanlama onayı geçersiz veya daha önce kullanıldı.")
            now = _timestamp()
            if row["status"] == "awaiting_approval":
                self._expire_approvals(connection, now)
                row = self._row(connection, job_id, owner_scope)
            expired = row["status"] == "canceled" and row["error"] == _APPROVAL_EXPIRED
            if not expired:
                if row["status"] != "awaiting_approval":
                    raise ConversationError(409, "Bu zamanlama onayı geçersiz veya daha önce kullanıldı.")
                connection.execute(
                    "UPDATE panel_work SET status = 'scheduled', updated_at = ? WHERE id = ?", (now, job_id),
                )
        if expired:
            raise ConversationError(409, _APPROVAL_EXPIRED)
        self._wake.set()
        return self.get(job_id, owner_scope=owner_scope)

    def cancel(
        self, job_id: str, *, owner_scope: str | None = None, delete_copy: bool | None = None,
    ) -> dict[str, Any]:
        self._cancel(job_id, owner_scope, single=True, delete_copy=delete_copy)
        return self.get(job_id, owner_scope=owner_scope)

    def _cancel(
        self, job_id: str, owner_scope: str | None, *, single: bool, delete_copy: bool | None = None,
    ) -> str | None:
        with self.conversations._database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, job_id, owner_scope)
            status = row["status"]
            copy = self._private_copy_path(row) if single else None
            has_copy = copy is not None and _may_exist(copy)
            if change := _cancel_change(row, single=single, has_copy=has_copy):
                if delete_copy is False and change[0] == "canceled" and status in ("blocked", "needs_review"):
                    raise ConversationError(409, translate("tr", "error.confirm_copy_deletion"))
                status, error = change
                connection.execute("UPDATE panel_work SET status = ?, error = ?, updated_at = ? WHERE id = ?",
                                   (status, error, _timestamp(), job_id))
        if has_copy or status == "canceled" and (row["folder"] or row["attachment_name"]):
            confirmed = has_copy and delete_copy is True
            with suppress(ConversationError, StoreError, sqlite3.Error):
                self._remove_private_copy(
                    job_id, row["folder"], row["attachment_name"], confirmed_by_user=confirmed,
                    identity=None if confirmed else self.private_workspace_identity(job_id),
                )
        self._wake.set()
        return status if change else None

    def resume(
        self, job_id: str, *, owner_scope: str | None = None, confirm: bool = False, digest: Any = None,
    ) -> dict[str, Any]:
        with self.conversations._database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, job_id, owner_scope)
            if row["status"] == "paused_quota":
                self._expire_approvals(connection, _timestamp())
                pending = connection.execute(
                    """SELECT COUNT(*) FROM panel_work
                       WHERE status IN ('awaiting_approval','scheduled','queued','running','canceling')""",
                ).fetchone()[0]
                if pending >= MAX_PENDING:
                    raise ConversationError(409, "İş sırası dolu. Bir iş tamamlandığında tekrar deneyin.")
                connection.execute(
                    "UPDATE panel_work SET status = 'queued', error = NULL, updated_at = ? WHERE id = ?",
                    (_timestamp(), job_id),
                )
            elif row["status"] == "needs_review":
                info = self._recovery_info(connection, row)
                if not confirm:
                    return {
                        **info,
                        "job_id": job_id,
                        "id": job_id,
                        "status": "needs_review",
                        "preview": True,
                        "confirm_required": True,
                    }
                if not info["can_resume"]:
                    raise ConversationError(409, info["reason"] or translate("tr", "recovery.cannot_resume_other"))
                if digest is not None and (not info["digest"] or not _valid_digest(digest, info["digest"])):
                    raise ConversationError(409, "Sürdürme önizlemesi değişti. Yeniden kontrol edin.")
                self._expire_approvals(connection, _timestamp())
                pending = connection.execute(
                    """SELECT COUNT(*) FROM panel_work
                       WHERE status IN ('awaiting_approval','scheduled','queued','running','canceling')""",
                ).fetchone()[0]
                if pending >= MAX_PENDING:
                    raise ConversationError(409, "İş sırası dolu. Bir iş tamamlandığında tekrar deneyin.")
                phase = row["phase"]
                resume_stage = f"{phase}:resume"
                prev_row = connection.execute(
                    "SELECT CAST(result AS BLOB) FROM panel_work_stages WHERE work_id = ? AND stage = ?",
                    (job_id, resume_stage),
                ).fetchone()
                prev_record = _stage_record(prev_row[0]) if prev_row else {}
                attempt_num = (int(prev_record.get("attempt", 0)) if isinstance(prev_record, dict) else 0) + 1
                previous_keys = list(prev_record.get("previous_keys") or []) if isinstance(prev_record, dict) else []
                old_dispatch = connection.execute(
                    "SELECT project_id, idempotency_key FROM panel_work_dispatches WHERE work_id = ? AND stage = ?",
                    (job_id, phase),
                ).fetchone()
                if old_dispatch is not None and old_dispatch["idempotency_key"] not in previous_keys:
                    previous_keys.append(old_dispatch["idempotency_key"])
                new_key = stage_key(job_id, phase, attempt_num)
                connection.execute(
                    "INSERT OR REPLACE INTO panel_work_stages VALUES (?, ?, ?)",
                    (job_id, resume_stage, json.dumps({
                        "attempt": attempt_num, "previous_keys": previous_keys, "resumed_at": _timestamp(),
                    }, ensure_ascii=False)),
                )
                if old_dispatch is not None:
                    connection.execute(
                        "UPDATE panel_work_dispatches SET idempotency_key = ? WHERE work_id = ? AND stage = ?",
                        (new_key, job_id, phase),
                    )
                updated = connection.execute(
                    """UPDATE panel_work SET status = 'queued', error = NULL, updated_at = ?
                       WHERE id = ? AND status = 'needs_review'""",
                    (_timestamp(), job_id),
                )
                if not updated.rowcount:
                    raise ConversationError(409, "Bu iş zaten sürdürüldü veya durumu değişti.")
            else:
                raise ConversationError(409, "Yalnızca kota bekleyen iş sürdürülebilir.")
        self._wake.set()
        return self.get(job_id, owner_scope=owner_scope)

    def review(self, job_id: str, digest: Any, passed: Any) -> dict[str, Any]:
        if type(passed) is not bool:
            raise ConversationError(400, "Geçerli bir değerlendirme seçin.")
        with self.conversations._database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, job_id)
            if (row["status"] != "succeeded" or row["mode"] in ("court", "tournament")
                    or row["review"] is not None or not _valid_digest(digest, _digest(["review", job_id, row["result"]]))):
                raise ConversationError(409, "Bu sonuç için değerlendirme kaydedilemiyor.")
            connection.execute("UPDATE panel_work SET review = ?, updated_at = ? WHERE id = ?",
                               (int(passed), _timestamp(), job_id))
            attempt = connection.execute(
                """SELECT attempt_id FROM panel_work_metrics WHERE work_id = ? AND role = 'director'
                   AND (stage IN ('team','author','watch')
                        OR stage LIKE 'autopilot-step-%' OR stage LIKE 'autopilot-repair-%')
                   ORDER BY rowid DESC LIMIT 1""",
                (job_id,),
            ).fetchone()
            if attempt is not None:
                self.outcomes.record_verdict(connection, attempt[0], passed, verifier="owner")
        return self.get(job_id)

    def share(self, job_id: str, *, confirm: bool = False, digest: Any = None,
              access_key: str = "") -> dict[str, Any]:
        try:
            config = load_telegram_config(self.engine.paths)
        except (BotError, OSError):
            raise ConversationError(503, "Telegram paylaşımı için bu Oksoko kurulumunda bot ayarlanmalı.") from None
        with self.conversations._database() as connection:
            if confirm:
                connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, job_id)
            if row["status"] != "succeeded" or not row["result"]:
                raise ConversationError(409, "Yalnızca tamamlanmış bir iş paylaşılabilir.")
            if row["share_state"] is not None:
                raise ConversationError(409, "Bu paylaşım daha önce başlatıldı.")
            destination = f"Telegram sahibi ({config.allowed_user_id})"
            message = (row["title"] + "\n\n" + row["result"]).replace(config.token, "[REDACTED]")
            if access_key:
                message = message.replace(access_key, "[REDACTED]")
            bot_binding = telegram_bot_binding(config.token)
            expected = _digest(["telegram", job_id, config.allowed_user_id, bot_binding, message])
            if not confirm:
                return {"destination": destination, "channel": "Telegram", "message": message, "digest": expected}
            if not _valid_digest(digest, expected):
                raise ConversationError(409, "Paylaşım önizlemesi değişti. Yeniden kontrol edin.")
            connection.execute("UPDATE panel_work SET share_state = 'sending', updated_at = ? WHERE id = ?",
                               (_timestamp(), job_id))
        try:
            api = TelegramAPI(config.token)
            if len(message.encode("utf-16-le")) <= 7600:
                sent = api.call("sendMessage", chat_id=config.allowed_user_id, text=message)
            else:
                sent = api.call("sendDocument", chat_id=config.allowed_user_id,
                                files={"document": ("oksoko-rapor.txt", message.encode("utf-8"))})
        except (BotError, OSError):
            # The message may or may not have arrived. Leave it for owner review; never resend it.
            self._share_status(job_id, "unknown")
            raise ConversationError(502, "Telegram gönderiminin sonucu doğrulanamadı. Tekrar gönderilmedi.") from None
        message_id = sent.get("message_id") if isinstance(sent, dict) else None
        self._share_status(job_id, "sent", link=None if type(message_id) is not int else {
            "chat_id": config.allowed_user_id, "telegram_message_id": message_id,
            "owner_user_id": config.allowed_user_id, "bot_binding": bot_binding, "shared_digest": expected,
        })
        return self.get(job_id)

    def _share_status(self, job_id: str, status: str, *, link: dict[str, Any] | None = None) -> None:
        with self.conversations._database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("UPDATE panel_work SET share_state = ?, updated_at = ? WHERE id = ?",
                               (status, _timestamp(), job_id))
            if link is not None:
                row = connection.execute(
                    """SELECT panel_work.chat_id, panel_work.owner_scope, chats.workspace_id FROM panel_work
                       JOIN chats ON chats.id = panel_work.chat_id WHERE panel_work.id = ?""", (job_id,),
                ).fetchone()
                self._insert_thread_link(connection, {
                    **link, "owner_scope": row["owner_scope"], "workspace_id": row["workspace_id"],
                    "conversation_id": row["chat_id"], "work_job_id": job_id,
                })

    @staticmethod
    def _insert_thread_link(connection: sqlite3.Connection, link: dict[str, Any]) -> None:
        # Message IDs are unique per chat, so a link is never silently rebound to another thread.
        connection.execute(
            """INSERT OR IGNORE INTO telegram_thread_links (chat_id, telegram_message_id, owner_user_id,
               bot_binding, owner_scope, workspace_id, conversation_id, work_job_id, shared_digest, created_at)
               VALUES (:chat_id, :telegram_message_id, :owner_user_id, :bot_binding, :owner_scope,
               :workspace_id, :conversation_id, :work_job_id, :shared_digest, :created_at)""",
            {**link, "created_at": _timestamp()},
        )

    # ---- Telegram continuity: replies to an explicitly shared panel report

    def _thread_link(
        self, connection: sqlite3.Connection, *, user_id: int, chat_id: int, message_id: int, bot_binding: str,
    ) -> sqlite3.Row:
        """Resolve a shared report link, fail-closed unless the owner and bot both match."""
        if not all(type(value) is int for value in (user_id, chat_id, message_id)) or user_id <= 0:
            raise ConversationError(404, "Bağlantılı paylaşım bulunamadı.")
        row = connection.execute(
            "SELECT * FROM telegram_thread_links WHERE chat_id = ? AND telegram_message_id = ?",
            (chat_id, message_id),
        ).fetchone()
        if (row is None or chat_id != user_id or row["owner_user_id"] != user_id
                or not isinstance(bot_binding, str) or not hmac.compare_digest(row["bot_binding"], bot_binding)):
            raise ConversationError(404, "Bağlantılı paylaşım bulunamadı.")
        job = connection.execute(
            "SELECT chat_id, owner_scope, share_state FROM panel_work WHERE id = ?", (row["work_job_id"],),
        ).fetchone()
        chat = connection.execute("SELECT workspace_id FROM chats WHERE id = ?", (row["conversation_id"],)).fetchone()
        # A link whose job or conversation moved scope is treated as tampered.
        if (job is None or chat is None or job["chat_id"] != row["conversation_id"]
                or job["owner_scope"] != row["owner_scope"] or chat["workspace_id"] != row["workspace_id"]
                or job["share_state"] != "sent"):
            raise ConversationError(404, "Bağlantılı paylaşım bulunamadı.")
        return row

    def telegram_thread(self, *, user_id: int, chat_id: int, message_id: int, bot_binding: str) -> dict[str, Any] | None:
        """Return the owner's linked panel thread for a Telegram message, or None if it is not linked."""
        try:
            with self.conversations._database() as connection:
                row = self._thread_link(connection, user_id=user_id, chat_id=chat_id, message_id=message_id,
                                        bot_binding=bot_binding)
                return {key: row[key] for key in (
                    "chat_id", "telegram_message_id", "owner_scope", "workspace_id", "conversation_id",
                    "work_job_id", "shared_digest", "created_at",
                )}
        except ConversationError as exc:
            if exc.status == 404:
                return None
            raise

    def _claim_update(
        self, *, user_id: int, update_id: int, chat_id: int, message_id: int, action: str, bot_binding: str,
    ) -> sqlite3.Row | None:
        """Claim one Telegram update for one linked thread. A repeated update_id returns None."""
        if type(update_id) is not int or update_id < 0 or action not in TELEGRAM_THREAD_ACTIONS:
            raise ConversationError(400, "Telegram güncellemesi geçersiz.")
        with self.conversations._database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            link = self._thread_link(connection, user_id=user_id, chat_id=chat_id, message_id=message_id,
                                     bot_binding=bot_binding)
            claimed = connection.execute(
                """INSERT OR IGNORE INTO telegram_thread_updates
                   (owner_user_id, update_id, chat_id, telegram_message_id, action, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (user_id, update_id, chat_id, message_id, action, _timestamp()),
            ).rowcount
            return link if claimed else None

    def _thread_jobs(self, link: sqlite3.Row) -> tuple[list[dict[str, Any]], list[str]]:
        """Return the newest jobs of the conversation and every job of it that can still be canceled."""
        thread = (link["conversation_id"], link["owner_scope"])
        with self.conversations._database() as connection:
            rows = connection.execute(
                f"""SELECT {_SUMMARY_COLUMNS} FROM panel_work WHERE chat_id = ? AND owner_scope IS ?
                    ORDER BY created_at DESC, id LIMIT 20""", thread,
            ).fetchall()
            # A job that waits for its time or its quota can be older than the shown ones.
            cancelable = [row["id"] for row in connection.execute(
                """SELECT id, status, error, phase FROM panel_work WHERE chat_id = ? AND owner_scope IS ?
                   ORDER BY created_at DESC, id""", thread,
            ) if _cancel_change(row, single=False) is not None]
            return [self._public(connection, row, metric_columns="", listed=True) for row in rows], cancelable

    def telegram_follow_up(
        self, *, user_id: int, update_id: int, chat_id: int, message_id: int, text: str, bot_binding: str,
    ) -> dict[str, Any]:
        """Continue the linked panel conversation with one turn per Telegram update."""
        link = self._claim_update(user_id=user_id, update_id=update_id, chat_id=chat_id, message_id=message_id,
                                  action="follow_up", bot_binding=bot_binding)
        if link is None:
            return {"duplicate": True}
        # The request ID is also bound to the update, so a bypassed claim still yields one turn.
        conversation = self.conversations.send(
            link["conversation_id"], text, f"telegram:{user_id}:{update_id}", workspace_id=link["workspace_id"],
        )
        reply = conversation["messages"][-1]["text"] if conversation["messages"] else ""
        return {"duplicate": False, "conversation_id": link["conversation_id"], "work_job_id": link["work_job_id"],
                "workspace_id": link["workspace_id"], "reply": reply}

    def telegram_status(
        self, *, user_id: int, update_id: int | None, chat_id: int, message_id: int, bot_binding: str,
    ) -> dict[str, Any]:
        """Report the linked report and the newest workflow in its conversation."""
        if update_id is None:
            with self.conversations._database() as connection:
                link = self._thread_link(connection, user_id=user_id, chat_id=chat_id, message_id=message_id,
                                         bot_binding=bot_binding)
        else:
            link = self._claim_update(user_id=user_id, update_id=update_id, chat_id=chat_id, message_id=message_id,
                                      action="status", bot_binding=bot_binding)
            if link is None:
                return {"duplicate": True}
        jobs, cancelable = self._thread_jobs(link)
        return {"duplicate": False, "conversation_id": link["conversation_id"], "work_job_id": link["work_job_id"],
                "jobs": [{
                    "id": job["id"],
                    "title": job["title"],
                    "status": job["status"],
                    "wait_reason": job.get("wait_reason"),
                    "review_summary": job.get("review_summary"),
                    "recovery": job.get("recovery"),
                } for job in jobs],
                "cancelable": cancelable}

    def telegram_cancel(
        self, *, user_id: int, update_id: int | None, chat_id: int, message_id: int, bot_binding: str,
    ) -> dict[str, Any]:
        """Cancel pending workflows that belong to the linked conversation and owner scope."""
        if update_id is None:
            with self.conversations._database() as connection:
                link = self._thread_link(connection, user_id=user_id, chat_id=chat_id, message_id=message_id,
                                         bot_binding=bot_binding)
        else:
            link = self._claim_update(user_id=user_id, update_id=update_id, chat_id=chat_id, message_id=message_id,
                                      action="cancel", bot_binding=bot_binding)
            if link is None:
                return {"duplicate": True}
        scope = link["owner_scope"]
        # A selected job can settle before the transaction that cancels it.
        canceled = [{"id": job_id, "status": status} for job_id in self._thread_jobs(link)[1]
                    if (status := self._cancel(job_id, scope, single=False))]
        return {"duplicate": False, "conversation_id": link["conversation_id"], "work_job_id": link["work_job_id"],
                "canceled": canceled}

    def link_telegram_reply(
        self, *, user_id: int, chat_id: int, source_message_id: int, reply_message_id: int, text: str,
        bot_binding: str,
    ) -> None:
        """Link the bot's answer so replying to it continues the same panel thread."""
        with self.conversations._database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            link = self._thread_link(connection, user_id=user_id, chat_id=chat_id, message_id=source_message_id,
                                     bot_binding=bot_binding)
            if type(reply_message_id) is not int:
                return
            self._insert_thread_link(connection, {
                "chat_id": chat_id, "telegram_message_id": reply_message_id, "owner_user_id": user_id,
                "bot_binding": bot_binding, "owner_scope": link["owner_scope"], "workspace_id": link["workspace_id"],
                "conversation_id": link["conversation_id"], "work_job_id": link["work_job_id"],
                "shared_digest": _digest(["telegram-reply", link["shared_digest"], reply_message_id, text]),
            })

    def _claim(self) -> dict[str, Any] | None:
        with self.conversations._database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            # Run only the exact inputs of an approved scheduled job.
            now = _timestamp()
            self._expire_approvals(connection, now)
            row = connection.execute(
                """SELECT * FROM panel_work WHERE typeof(id) = 'text'
                   AND (status = 'queued' OR (status = 'scheduled' AND julianday(run_at) <= julianday(?)))
                   ORDER BY COALESCE(run_at, created_at), created_at LIMIT 1""", (now,),
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                "UPDATE panel_work SET status = 'running', updated_at = ? WHERE id = ?", (now, row["id"]),
            )
            return dict(row)

    def _recover(self) -> bool:
        with self.conversations._database() as connection:
            jobs = connection.execute(
                """SELECT w.id, w.phase, w.status, w.error, w.steps, w.folder, d.project_id, d.idempotency_key,
                   CAST(s.result AS BLOB) AS result, CAST(f.result AS BLOB) AS frame FROM panel_work w
                   LEFT JOIN panel_work_dispatches d ON d.work_id = w.id AND d.stage = w.phase
                   LEFT JOIN panel_work_stages s ON s.work_id = w.id AND s.stage = w.phase
                   LEFT JOIN panel_work_stages f ON f.work_id = w.id AND f.stage = w.phase || ':frame'
                   WHERE typeof(w.id) = 'text' AND (w.status IN ('running', 'canceling', 'interrupted')
                   OR (w.status = 'needs_review' AND w.error IN (?, ?)))""",
                (_RECOVERY_RUNNING, _RECOVERY_CANCELING),
            ).fetchall()
            connection.execute("UPDATE panel_work SET share_state = 'unknown' WHERE share_state = 'sending'")
        waiting = False
        for job in jobs:
            try:
                try:
                    status, error, result = self._recover_stage(job)
                except ProjectIdentityError:
                    status, error, result = "needs_review", _RECOVERY_REVIEW, None
                waiting |= error in (_RECOVERY_RUNNING, _RECOVERY_CANCELING)
                if status == job["status"] and error == job["error"] and result is None:
                    continue
                steps = _load_steps(job["steps"])
                phase = job["phase"]
                label = phase_label(phase) if phase else None
                for step in steps:
                    if step["phase"] == phase and step["label"] == label:
                        if result is not None:
                            step.update(status="succeeded", provider=result["director_provider"])
                        elif status != "queued":
                            step["status"] = status
                if result is not None:
                    steps = [step for step in steps if step["phase"] != phase or step["label"] == label]
                    steps.extend({"phase": phase, "label": f"Alt görev {index}", "status": child["status"],
                                  "provider": child["provider"]}
                                 for index, child in enumerate(result["worker_results"], start=1))
                steps = json.dumps(steps)
            except (ValueError, TypeError, KeyError, RecursionError):
                # A damaged job must not keep the others from their recovery.
                status, error, result, steps = "needs_review", _RECOVERY_REVIEW, None, job["steps"]
            with self.conversations._database() as connection:
                updated = connection.execute(
                    """UPDATE panel_work SET status = ?, error = ?, steps = ?, updated_at = ?
                       WHERE id = ? AND status = ? AND error IS ?""",
                    (status, error, steps, _timestamp(), job["id"], job["status"], job["error"]),
                )
                waiting |= not updated.rowcount
                if result is not None and updated.rowcount:
                    connection.execute("INSERT OR IGNORE INTO panel_work_stages VALUES (?, ?, ?)",
                                       (job["id"], job["phase"], json.dumps(result, ensure_ascii=False)))
        self._cleanup_stopped_jobs()
        return waiting

    def _cleanup_stopped_jobs(self) -> None:
        # A process can stop after saving a status but before removing the folder copy or the image. A job that
        # stopped before its first step is not continued. The image step writes its copy again when it runs.
        with self.conversations._database() as connection:
            stopped = connection.execute(
                f"""SELECT id, folder IS NOT NULL AND (status IN ('succeeded', 'failed', 'canceled')
                                                       OR status = 'interrupted' AND phase IS NULL), attachment_name,
                          CAST(s.result AS BLOB)
                   FROM panel_work w LEFT JOIN panel_work_stages s ON s.work_id = w.id AND s.stage = ?
                   WHERE (folder IS NOT NULL OR attachment_name IS NOT NULL)
                   AND status NOT IN ({", ".join("?" * len(PENDING))})
                   AND NOT (status = 'needs_review' AND COALESCE(error, '') IN (?, ?))""",
                (WORKSPACE_IDENTITY_STAGE, *PENDING, _RECOVERY_RUNNING, _RECOVERY_CANCELING),
            ).fetchall()
        for job_id, folder, attachment, record in stopped:
            if isinstance(job_id, str) and WORK_ID.fullmatch(job_id):
                self._remove_private_copy(job_id, folder, attachment, identity=_workspace_identity(record))

    def _remove_private_copy(
        self, job_id: str, folder: object, attachment: object, *,
        identity: str | None = None, confirmed_by_user: bool = False,
    ) -> None:
        if folder:
            remove_folder_copy(self.engine, job_id, identity=identity, confirmed_by_user=confirmed_by_user)
        if isinstance(attachment, str):
            with suppress(OSError, ValueError):
                remove_attachment(
                    self.engine, job_id, attachment, identity=identity, confirmed_by_user=confirmed_by_user,
                )

    def _recover_stage(self, job: sqlite3.Row) -> tuple[str, str | None, dict[str, Any] | None]:
        canceling = job["status"] == "canceling" or job["error"] == _RECOVERY_CANCELING
        idle = ("canceled" if canceling else "queued", None, None)
        phase = job["phase"]
        if phase is None:
            return ("canceled" if canceling else "interrupted",
                    None if canceling else "Önceki çalıştırma kesildi.", None)
        if job["result"] is not None:
            if _stage_record(job["result"]) is None:
                return "needs_review", _RECOVERY_REVIEW, None
            return idle
        store = self.engine.store
        project = store.get_project_by_path(work_workspace(self.engine, job["id"], phase))
        if job["project_id"] is not None and (project is None or project.project_id != job["project_id"]):
            return "needs_review", _RECOVERY_REVIEW, None
        if project is None:
            return idle
        store.reconcile_stale_leases(project_id=project.project_id)
        key = job["idempotency_key"] or stage_key(job["id"], phase)
        lease = store.get_lease(project.project_id)
        task = store.find_task_by_idempotency_key(project.project_id, key)
        if lease is not None and lease.active:
            return "needs_review", _RECOVERY_CANCELING if canceling else _RECOVERY_RUNNING, None
        if task is None:
            return idle
        attempts = store.list_attempts(task.task_id)
        children = store.list_child_tasks(task.task_id, project_id=project.project_id)
        if task.status == TaskStatus.NEEDS_REVIEW or any(
            attempt["launch_authorized"]
            and (not attempt["launch_acknowledged"] or attempt["status"] in {"running", "launch_uncertain"})
            for attempt in attempts
        ) or any(child.status == TaskStatus.NEEDS_REVIEW or store.has_uncertain_launch(child.task_id)
                 for child in children):
            return "needs_review", _RECOVERY_REVIEW, None
        if not canceling:
            frame = _stage_record(job["frame"]) or {}
            result = recovered_stage(
                self.engine, task, attempts, children, complete_frame=frame.get("complete") is True,
            )
            if result is not None:
                # The program can stop before the check that follows the last agent.
                if job["folder"] is not None and not stage_context_intact(
                    self.engine, work_workspace(self.engine, job["id"], phase),
                ):
                    return "failed", translate("tr", "error.folder_context_changed"), None
                return "queued", None, asdict(result)
        if canceling or task.status == TaskStatus.CANCELED:
            return "canceled", None, None
        if task.status == TaskStatus.BLOCKED:
            return "blocked", blocked_stage_message(task.error_kind), None
        if task.status == TaskStatus.FAILED:
            error = (translate("tr", "error.member_policy_refusal") if task.error_kind == ErrorKind.POLICY_REFUSAL
                     else "Ajan bu adımı tamamlayamadı.")
            return "failed", error, None
        if task.status == TaskStatus.PAUSED_QUOTA:
            return "paused_quota", quota_stage_message(task.error_message), None
        if (task.status != TaskStatus.PENDING or any(attempt["launch_authorized"] for attempt in attempts)
                or any(store.count_attempts(child.task_id) for child in children)):
            return "needs_review", _RECOVERY_REVIEW, None
        return idle

    def _serve(self) -> None:
        path = self.conversations._history_dir / "work-runner"
        try:
            _private_directory(path)
        except (OSError, ValueError):
            return
        with ExitStack() as lock:
            while not self._stop.is_set():
                try:
                    lock.enter_context(get_platform().directory_lock(path))
                    break
                except BlockingIOError:
                    self._stop.wait(0.4)
                except (OSError, ValueError):
                    return
            while not self._stop.is_set():
                try:
                    waiting = self._recover()
                    break
                except (ConversationError, StoreError, sqlite3.Error):
                    self._stop.wait(0.4)
            unfinished: set[str] = set()  # Jobs that a busy history stopped. Core has ended every step they started.
            while not self._stop.is_set():
                self._wake.clear()
                job = None
                try:
                    if waiting:
                        if unfinished:
                            # Recovery ends a job that stopped before its first step, as after a crash. This one
                            # started nothing, so it runs again.
                            with self.conversations._database() as connection:
                                connection.executemany(
                                    """UPDATE panel_work SET status = 'queued', updated_at = ?
                                       WHERE id = ? AND status = 'running' AND phase IS NULL""",
                                    [(_timestamp(), job_id) for job_id in unfinished],
                                )
                            unfinished.clear()
                        waiting = self._recover()
                    job = self._claim()
                    if job is not None:
                        self._run(job)
                        # A busy history can postpone cleanup without putting the finished job back in recovery.
                        with suppress(ConversationError, StoreError, sqlite3.Error):
                            self._cleanup_stopped_jobs()
                        continue
                except (ConversationError, StoreError, sqlite3.Error) as exc:
                    # A job whose end was not written would stay running. Its saved stages let recovery end it.
                    waiting = True
                    if job is not None and (getattr(exc, "code", None) == "chat_busy" or is_sqlite_contention(exc)):
                        unfinished.add(job["id"])
                    self._stop.wait(0.4)  # New work must not end this pause, or the job could start again at once.
                    continue
                except (ValueError, TypeError, KeyError, RecursionError):
                    # A damaged job must not end the thread that runs all the others.
                    waiting = True
                    if job is not None:
                        with suppress(ConversationError, StoreError, sqlite3.Error), \
                                self.conversations._database() as connection:
                            connection.execute(
                                """UPDATE panel_work SET status = 'needs_review', error = ?, updated_at = ?
                                   WHERE id = ? AND status IN ('running', 'canceling')""",
                                (_RECOVERY_REVIEW, _timestamp(), job["id"]),
                            )
                    self._stop.wait(0.4)
                    continue
                self._wake.wait(0.4)

    def _run(self, job: dict[str, Any]) -> None:
        job_id = job["id"]
        work_directory_name(job_id)  # A damaged row must not reach any file.
        execution = None
        try:
            execution = WorkExecution(self, job)
            result, verification = execution.run()
            status, error = "succeeded", None
        except WorkCanceled:
            result, verification, status, error = None, [], "interrupted", None
        except WorkFailed as exc:
            result, verification, status, error = None, exc.verification, exc.status, str(exc)
        except ConversationError as exc:
            if exc.code == "chat_busy":
                raise  # Core has kept what the step did. Recovery continues the job from there.
            result, verification, status, error = None, [], "failed", str(exc)
        except FolderError as exc:
            result, verification, status, error = None, [], "failed", str(exc)
        except Exception as exc:
            if is_sqlite_contention(exc):
                raise
            result, verification, status, error = None, [], "failed", "İş tamamlanamadı. Yeniden deneyebilirsiniz."
        review_summary_json = None
        if execution is not None and execution._review_subjects:
            review_summary_json = json.dumps(
                build_review_summary(execution._review_subjects, answer_status=status),
                ensure_ascii=False,
            )
        with self.conversations._database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if self._row(connection, job_id)["status"] == "canceling":
                result, verification, status, error = None, [], "canceled", None
            connection.execute(
                """UPDATE panel_work SET status = ?, result = ?, verification = ?, error = ?,
                   review_summary = COALESCE(?, review_summary), updated_at = ?
                   WHERE id = ?""",
                (status, result, json.dumps(verification), error, review_summary_json, _timestamp(), job_id),
            )
            if status == "succeeded" and result:
                connection.execute(
                    "INSERT INTO work_context(chat_id,work_id,request,result) VALUES (?,?,?,?)",
                    (job["chat_id"], job_id, job["text"][:1500], result[:3500]),
                )
        if job.get("folder") and status not in {"blocked", "paused_quota", "interrupted", "needs_review"}:
            with suppress(ConversationError, StoreError, sqlite3.Error):
                remove_folder_copy(self.engine, job_id, identity=self.private_workspace_identity(job_id))

    def stopping(self, job_id: str) -> bool:
        if self._stop.is_set():
            return True
        with self.conversations._database() as connection:
            return self._row(connection, job_id)["status"] == "canceling"

    def progress(self, job_id: str, phase: str, status: str, *, provider: str | None = None,
                 selection: str | None = None, children: list[dict[str, Any]] | None = None) -> None:
        with self.conversations._database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, job_id)
            steps = _load_steps(row["steps"])
            entry = {"phase": phase, "label": phase_label(phase), "status": status, "provider": provider}
            steps = [step for step in steps if step["phase"] != phase] + [entry]
            if children:
                steps.extend({"phase": phase, "label": f"Alt görev {index}", "status": child["status"],
                              "provider": child["provider"]}
                             for index, child in enumerate(children, start=1))
            connection.execute(
                """UPDATE panel_work SET phase = ?, steps = ?, selection = COALESCE(?,selection),
                   updated_at = ? WHERE id = ?""", (phase, json.dumps(steps), selection, _timestamp(), job_id),
            )

    def work_usage(self, job_id: str) -> dict[str, int | float | None]:
        """Return complete per-work totals, or None for an unmeasured budget."""
        with self.conversations._database() as connection:
            dispatches = connection.execute(
                "SELECT stage, project_id, idempotency_key FROM panel_work_dispatches WHERE work_id = ?", (job_id,),
            ).fetchall()
            tokens = {
                (stage, task_id, attempt_id): count
                for stage, task_id, attempt_id, count in connection.execute(
                    "SELECT stage, task_id, attempt_id, tokens FROM panel_work_metrics WHERE work_id = ?", (job_id,),
                )
            }

        # Core commits launches before panel metrics. Recovery can restore a result
        # without ever running _metrics, including for a stage earlier than the current one.
        store = self.engine.store
        launches = set()
        for stage, project_id, key in dispatches:
            root = store.find_task_by_idempotency_key(project_id, key)
            if root is None:
                continue  # Binding precedes Core admission.
            for task in (root, *store.list_child_tasks(root.task_id, project_id=project_id)):
                for attempt in store.list_attempts(task.task_id):
                    if attempt["launch_authorized"]:
                        launches.add((stage, task.task_id, attempt["attempt_id"]))

        if not launches and not tokens:
            return {"tokens": 0, "quota_points": 0.0}
        complete = launches == tokens.keys() and all(type(n) is int and 0 <= n < 2**62 for n in tokens.values())
        # panel_work_metrics.quota_points is an account observation, even when
        # the observed change is zero. There is no per-attempt quota report.
        return {"tokens": sum(tokens.values()) if complete else None, "quota_points": None}

    def record_metrics(self, entries: list[dict[str, Any]]) -> None:
        with self.conversations._database() as connection:
            self._insert_metrics(connection, entries)

    @staticmethod
    def _insert_metrics(connection: sqlite3.Connection, entries: list[dict[str, Any]]) -> None:
        connection.executemany(
            """INSERT OR IGNORE INTO panel_work_metrics
               (attempt_id,work_id,stage,task_id,category,role,provider,duration_seconds,quota_points,
                tokens,created_at,model,effort,reported_model,reported_models,model_warning,reported_effort,selection_reason,registration,
                input_tokens,cached_input_tokens,output_tokens,cache_read_input_tokens,cache_creation_input_tokens)
                VALUES (:attempt_id,:work_id,:stage,:task_id,:category,:role,
                :provider,:duration_seconds,:quota_points,:tokens,:created_at,:model,:effort,
                :reported_model,:reported_models,:model_warning,:reported_effort,:selection_reason,:registration,
                :input_tokens,:cached_input_tokens,:output_tokens,:cache_read_input_tokens,:cache_creation_input_tokens)""",
            ({"model": None, "effort": None, "reported_model": None, "reported_effort": None,
              "reported_models": None, "model_warning": None,
              "selection_reason": None, "registration": None, **dict.fromkeys(_TOKEN_FIELDS), **entry} for entry in entries),
        )

    def private_workspace_identity(self, job_id: str) -> str | None:
        with self.conversations._database() as connection:
            row = connection.execute(
                "SELECT CAST(result AS BLOB) FROM panel_work_stages WHERE work_id = ? AND stage = ?",
                (job_id, WORKSPACE_IDENTITY_STAGE),
            ).fetchone()
        return _workspace_identity(row[0]) if row else None

    def completed_stage(self, job_id: str, phase: str) -> dict[str, Any] | None:
        with self.conversations._database() as connection:
            row = connection.execute(
                "SELECT CAST(result AS BLOB) FROM panel_work_stages WHERE work_id = ? AND stage = ?",
                (job_id, phase),
            ).fetchone()
            if row is None:
                return None
            result = _stage_record(row[0])
            if result is None:
                raise IncompleteStage(_RECOVERY_REVIEW, status="needs_review")
            if result.get("complete") is not True:
                check_stage_output(result, cut_legacy_report)
            return result

    def bind_stage(self, job_id: str, phase: str, project_id: str, key: str) -> None:
        with self.conversations._database() as connection:
            connection.execute("INSERT OR IGNORE INTO panel_work_dispatches VALUES (?, ?, ?, ?)",
                               (job_id, phase, project_id, key))
            binding = connection.execute(
                "SELECT project_id, idempotency_key FROM panel_work_dispatches WHERE work_id = ? AND stage = ?",
                (job_id, phase),
            ).fetchone()
            if tuple(binding) != (project_id, key):
                raise WorkFailed(_RECOVERY_REVIEW, status="needs_review")

    def save_stage(self, job_id: str, phase: str, result: dict[str, Any]) -> None:
        with self.conversations._database() as connection:
            connection.execute("INSERT OR IGNORE INTO panel_work_stages VALUES (?, ?, ?)",
                               (job_id, phase, json.dumps(result, ensure_ascii=False)))

    def evaluated_attempt(self, job_id: str, task_id: str) -> dict | None:
        """Require a verified launch belonging to this job, even for a restored stage."""
        with self.engine.store.read_transaction() as tx:
            attempt = workflow_attempt(tx, task_id)
        if not attempt:
            return None
        with self.conversations._read_database() as connection:
            if connection is None:
                return None
            dispatch = connection.execute(
                """SELECT d.stage, CAST(s.result AS BLOB) FROM panel_work_dispatches d
                   JOIN panel_work_stages s USING (work_id, stage)
                   WHERE d.work_id = ? AND d.project_id = ? AND d.idempotency_key = ?""",
                (job_id, attempt["project_id"], attempt["idempotency_key"]),
            ).fetchone()
        if not dispatch or not is_stage_key(job_id, dispatch[0], attempt["idempotency_key"]):
            return None
        if attempt["registration"] not in (None, self.engine.registration_binding(attempt["provider"])):
            return None
        saved = _stage_record(dispatch[1]) or {}
        if attempt["role"] == "worker":
            workers = saved.get("worker_results")
            if not isinstance(workers, list):
                return None
            saved = next((item for item in workers if isinstance(item, dict) and item.get("task_id") == task_id), {})
            provider, output = saved.get("provider"), saved.get("final_message") or saved.get("output")
        else:
            provider, output = saved.get("director_provider"), saved.get("output")
        if (saved.get("task_id") != task_id or provider != attempt["provider"] or not isinstance(output, str)
                or sanitize_persisted_text(output.strip()) != attempt["answer"].strip()):
            return None
        return dict(attempt, work_id=job_id, stage=dispatch[0])

    def record_evaluation(
        self, job_id: str, task_id: str, category: str, passed: bool, *, reviewer: str | None = None,
    ) -> None:
        attempt = self.evaluated_attempt(job_id, task_id)
        if not attempt or (reviewer and self._agent_family(reviewer) == self._agent_family(attempt["provider"])):
            return
        # A crash can leave a completed task without panel metrics. Reuse its original
        # attempt and time, without probing the account or attributing a quota delta.
        with self.conversations._database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            entry = dict(attempt, category=category, tokens=None, quota_points=None)
            self._insert_metrics(connection, [entry])
            if not connection.execute(
                """SELECT 1 FROM panel_work_metrics WHERE attempt_id = :attempt_id AND work_id = :work_id
                   AND task_id = :task_id AND provider = :provider AND role = :role AND stage = :stage
                   AND category = :category AND model IS :model AND effort IS :effort""", entry,
            ).fetchone():
                return
            self.outcomes.record_verdict(
                connection, attempt["attempt_id"], passed,
                verifier="independent_agent" if reviewer else "fixed_tests", verifier_provider=reviewer,
            )

    def record_verdict(
        self, job_id: str, task_id: str, passed: bool, *, verifier: str | None = None,
        verifier_provider: str | None = None,
    ) -> None:
        with self.conversations._database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            attempt = connection.execute(
                """SELECT attempt_id FROM panel_work_metrics WHERE work_id = ? AND task_id = ?
                   ORDER BY created_at DESC, attempt_id DESC LIMIT 1""", (job_id, task_id),
            ).fetchone()
            if attempt is not None:
                self.outcomes.record_verdict(
                    connection, attempt[0], passed, verifier=verifier, verifier_provider=verifier_provider,
                )

    def _agent_family(self, provider: str) -> str:
        profile = self.engine.registry.get_profile(provider)
        if profile is not None:
            return profile.agent
        # Historical rows can refer to a named account that has since been removed.
        match = PROFILE_NAME_RE.fullmatch(provider)
        return match[1] if match else provider

    def smart_choices(
        self, category: str, role: str, providers: list[str], **preferences: Any,
    ) -> dict[str, CandidateEvidence]:
        return self.engine.smart_choices(category, role, providers, scope=PermissionScope.CHAT_ONLY, **preferences)

    def performance(self, category: str, role: str) -> dict[str, tuple[float, float, int]]:
        evidence = self.outcomes.lookup(category, role, by=("agent", "model"))
        performance = {}
        for provider, profile in self.engine.registry.profiles_map().items():
            # Match the model that WorkExecution will use for this profile.
            key = (profile.agent, self.engine._resolve_attempt_model(provider))
            if key in evidence:
                performance[provider] = evidence[key]
        return performance
