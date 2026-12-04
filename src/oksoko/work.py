"""Durable local workflows and explicit approvals shared by user interfaces."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from oksoko.conversation import (
    MAX_MESSAGE_BYTES, ConversationError, ConversationService, _checked_text,
    _private_directory, _timestamp, recent_context,
)
from oksoko.models import parse_iso
from oksoko.platform import get_platform
from oksoko.security import sanitize_persisted_text
from oksoko.telegram_bot import BotError, TelegramAPI, load_config as load_telegram_config
from oksoko.work_execution import (
    INDEPENDENT_AGENT_COUNTS, MODES, WorkCanceled, WorkExecution, WorkFailed, phase_labels, stage_key,
    work_providers, work_workspace,
)
from oksoko.work_folders import FolderError, WorkFolders

MAX_ATTACHMENT_TEXT = 20_000
MAX_IMAGE_BYTES = 2_000_000
MAX_WORK_BODY_BYTES = 2_800_000
MAX_PENDING = 24
WORK_ID = re.compile(r"[0-9a-f]{32}")
TEXT_SUFFIXES = {".txt", ".md", ".csv", ".json", ".log"}
IMAGE_MEDIA = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
}
PENDING = ("awaiting_approval", "scheduled", "queued", "running", "canceling")
ACTIVE = ("running", "canceling")
_FILE_REFERENCE = re.compile(r"\b[\w./-]+\.(?:md|txt|csv|json|ya?ml|py|tsx?|jsx?)\b", re.IGNORECASE)
_DOCUMENT_COMMAND = re.compile(
    r"^\s*(?:please\s+)?(?:read|open|inspect|review)\b|\b(?:incele|oku|aç)(?=\s*(?:[,;:]|ve\b|ardından\b|$))",
    re.IGNORECASE,
)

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
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (chat_id, request_key)
);
CREATE INDEX IF NOT EXISTS panel_work_queue ON panel_work(status, run_at, created_at);
CREATE INDEX IF NOT EXISTS panel_work_request ON panel_work(request_key);
CREATE TABLE IF NOT EXISTS panel_work_stages (
    work_id TEXT NOT NULL REFERENCES panel_work(id),
    stage TEXT NOT NULL,
    result TEXT NOT NULL,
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
    verification INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS panel_work_metrics_category
    ON panel_work_metrics(category, role, created_at);
"""
_SUMMARY_COLUMNS = (
    "id, chat_id, title, text, mode, status, phase, run_at, result, error, selection, share_state, "
    "created_at, updated_at, steps, verification, attachment_name, request_digest, review, folder"
)


def _digest(data: Any) -> str:
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _valid_digest(value: Any, expected: str) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value)) and hmac.compare_digest(value, expected)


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
        raise ConversationError(400, "Geçerli bir dosya ekle.")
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
            raise ConversationError(400, "PNG, JPEG veya WebP biçiminde bir görsel ekle.")
        if len(image) > MAX_IMAGE_BYTES:
            raise ConversationError(413, "Görsel en fazla 2 MB olabilir.")
        return {"name": name, "media_type": media, "data": base64.b64encode(image).decode("ascii")}
    raise ConversationError(400, "Desteklenen bir metin dosyası veya görsel ekle.")


class WorkService:
    def __init__(self, conversations: ConversationService, *, start: bool = True) -> None:
        self.conversations = conversations
        self.engine = conversations.engine
        self.folders = WorkFolders(self.engine.config.sensitive_excludes, self.engine._expected_state_roots())
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._serve, name="oksoko-work")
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
        if start:
            self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread.ident is not None:
            self._thread.join()

    @staticmethod
    def _row(connection: sqlite3.Connection, job_id: str, owner_scope: str | None = None) -> sqlite3.Row:
        row = None
        if isinstance(job_id, str) and WORK_ID.fullmatch(job_id):
            row = connection.execute(
                f"SELECT {_SUMMARY_COLUMNS} FROM panel_work WHERE id = ? AND (? IS NULL OR owner_scope = ?)",
                (job_id, owner_scope, owner_scope),
            ).fetchone()
        if row is None:
            raise ConversationError(404, "İş bulunamadı.")
        return row

    @staticmethod
    def _approval(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "digest": _digest(["schedule", row["id"], row["request_digest"], "chat_only", False, 1]),
            "scope": "read_only", "runs": 1,
        }

    def _public(self, connection: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        data = {key: row[key] for key in (
            "id", "chat_id", "title", "text", "mode", "status", "phase", "run_at",
            "result", "error", "selection", "share_state", "created_at", "updated_at",
        )}
        steps = json.loads(row["steps"])
        data["steps"] = self._active_steps(row, steps)
        data["verification"] = json.loads(row["verification"])
        data["attachment"] = {"name": row["attachment_name"]} if row["attachment_name"] else None
        data["folder"] = json.loads(row["folder"])["path"] if row["folder"] else None
        data["approval"] = self._approval(row) if row["status"] == "awaiting_approval" else None
        data["metrics"] = [dict(item) for item in connection.execute(
            """SELECT stage, role, provider, duration_seconds, quota_points, tokens, verification
               FROM panel_work_metrics WHERE work_id = ? ORDER BY created_at, attempt_id""", (row["id"],),
        )]
        data["review"] = None
        if row["status"] == "succeeded" and row["mode"] not in ("court", "tournament"):
            data["review"] = {"digest": _digest(["review", row["id"], row["result"]]), "passed": row["review"]}
        return data

    def _active_steps(self, row: sqlite3.Row, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        phase = row["phase"]
        if row["status"] not in ACTIVE or phase is None:
            return steps
        project = self.engine.store.get_project_by_path(work_workspace(self.engine, row["id"], phase))
        if project is None:
            return steps
        task = self.engine.store.find_task_by_idempotency_key(project.project_id, stage_key(row["id"], phase))
        if task is None:
            return steps
        children = self.engine.store.list_child_tasks(task.task_id)
        return steps + [
            {"label": f"Alt görev {index}", "status": child.status.value, "provider": child.assigned_provider}
            for index, child in enumerate(children, start=1)
        ]

    def get(self, job_id: str, *, owner_scope: str | None = None) -> dict[str, Any]:
        with self.conversations._database() as connection:
            return self._public(connection, self._row(connection, job_id, owner_scope))

    def list(self, *, owner_scope: str | None = None) -> list[dict[str, Any]]:
        with self.conversations._database() as connection:
            rows = connection.execute(
                f"""SELECT {_SUMMARY_COLUMNS} FROM panel_work WHERE (? IS NULL OR owner_scope = ?) ORDER BY
                   CASE WHEN status IN ('awaiting_approval','scheduled','queued','running','canceling')
                        THEN 0 ELSE 1 END, created_at DESC LIMIT 100""",
                (owner_scope, owner_scope),
            ).fetchall()
            return [self._public(connection, row) for row in rows]

    def folder_policy(
        self, folder: dict[str, str] | None, owner_project_id: str | None = None,
    ) -> tuple[list[str], dict[str, float]]:
        if owner_project_id is not None:
            project = self.engine.store.get_project(owner_project_id)
            selected = self.folders.root.resolve() / folder["path"] if folder else None
            if project is None or selected != Path(project.canonical_path):
                raise ConversationError(409, "Project authorization changed for this workflow.")
            self.folders.check(folder)
            return work_providers(self.engine, project.allowed_providers), project.quota_reserves
        if folder:
            path = self.folders.root / folder["path"]
            projects = [project for project in self.engine.store.list_projects()
                        if path.is_relative_to(project.canonical_path)]
            if projects:
                project = max(projects, key=lambda item: len(Path(item.canonical_path).parts))
                return work_providers(self.engine, project.allowed_providers), project.quota_reserves
        return work_providers(self.engine), self.engine.config.quota_reserves

    def folder_for_project(self, project_path: Path) -> str:
        try:
            return project_path.resolve().relative_to(self.folders.root.resolve()).as_posix()
        except ValueError:
            raise ConversationError(400, "Registered project is outside the configured workflow folder root.") from None

    def submit(
        self, chat_id: str | None, data: dict[str, Any], *, owner_scope: str | None = None,
        owner_project_id: str | None = None,
    ) -> dict[str, Any]:
        if (owner_scope is None) != (owner_project_id is None) or (owner_scope is not None and chat_id is not None):
            raise ConversationError(400, "Scoped workflows require a bound project and a new conversation.")
        if not {"text", "mode", "request_id"} <= data.keys() <= {
            "text", "mode", "request_id", "run_at", "attachment", "folder",
        }:
            raise ConversationError(400, "İş isteği geçersiz.")
        text = _checked_text(data["text"], "request", MAX_MESSAGE_BYTES)
        text = sanitize_persisted_text(text.strip(), MAX_MESSAGE_BYTES) or ""
        request_id = _checked_text(data["request_id"], "request ID", 128)
        mode = data["mode"]
        if not isinstance(mode, str) or mode not in MODES:
            raise ConversationError(400, "Geçerli bir çalışma biçimi seç.")
        raw_time = data.get("run_at")
        stamp = None
        if mode == "autopilot":
            if not isinstance(raw_time, str) or len(raw_time) > 40:
                raise ConversationError(400, "Autopilot için bir zaman seç.")
            selected = parse_iso(raw_time)
            if selected is None or not (raw_time.endswith("Z") or re.search(r"[+-]\d\d:\d\d$", raw_time)):
                raise ConversationError(400, "Çalıştırma zamanı geçersiz.")
            stamp = selected.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        elif raw_time is not None:
            raise ConversationError(400, "Zamanlama yalnızca Autopilot için kullanılabilir.")
        attachment = _attachment(data.get("attachment"))
        folder = None
        if data.get("folder") is not None:
            try:
                folder = self.folders.bind(_checked_text(data["folder"], "folder", 1024))
            except FolderError as exc:
                raise ConversationError(400, str(exc)) from None
        if owner_project_id is not None:
            self.folder_policy(folder, owner_project_id)
        key = _digest(request_id if owner_scope is None else ["owner", owner_scope, request_id])
        digest_inputs = [mode, text, stamp, attachment]
        if folder:
            digest_inputs.append(folder)
        digest = _digest(digest_inputs)
        with self.conversations._database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if chat_id is None:
                prev = connection.execute(
                    f"""SELECT {_SUMMARY_COLUMNS} FROM panel_work WHERE request_key = ?
                         AND owner_scope IS ? LIMIT 1""", (key, owner_scope),
                ).fetchone()
            else:
                self.conversations._chat_row(connection, chat_id)
                prev = connection.execute(
                    f"SELECT {_SUMMARY_COLUMNS} FROM panel_work WHERE chat_id = ? AND request_key = ?", (chat_id, key),
                ).fetchone()
            if prev is not None:
                if not hmac.compare_digest(prev["request_digest"], digest):
                    raise ConversationError(409, "Bu iş isteği daha önce başka bilgilerle gönderildi.")
                return self._public(connection, prev)
            context = "" if chat_id is None or mode == "autopilot" else recent_context(connection, chat_id)
            if not (folder or context or (attachment and "text" in attachment)) and _explicit_file_request(text):
                raise ConversationError(400, "Bu iş dosya incelemesi istiyor. Proje veya klasör seç ya da dosyayı ekle.")
            if required := INDEPENDENT_AGENT_COUNTS.get(mode):
                profiles = self.engine.registry.profiles_map()
                enabled = self.engine.registry.names(only_enabled=True)
                families = {profiles[name].agent for name in self.folder_policy(folder, owner_project_id)[0]
                            if name in enabled and name in profiles}
                if len(families) < required:
                    raise ConversationError(
                        409, f"Bu çalışma biçimi için {required} farklı ajan gerekiyor. "
                             "Tek ajanla Analiz ekibi seçeneğini kullanabilirsin.",
                    )
            if stamp is not None:
                now = datetime.now(timezone.utc)
                if not now < selected <= now + timedelta(days=30):
                    raise ConversationError(400, "Önümüzdeki 30 gün içinde bir zaman seç.")
            placeholders = ",".join("?" for _ in PENDING)
            if connection.execute(
                f"SELECT COUNT(*) FROM panel_work WHERE status IN ({placeholders})", PENDING,
            ).fetchone()[0] >= MAX_PENDING:
                raise ConversationError(409, "İş sırası dolu. Bir iş tamamlandığında tekrar dene.")
            job_id, now_text = uuid4().hex, _timestamp()
            title = " ".join(text.split())[:80]
            if chat_id is None:
                chat_id = uuid4().hex
                connection.execute("INSERT INTO chats VALUES (?, ?, ?)", (chat_id, title, now_text))
            status = "awaiting_approval" if stamp else "queued"
            connection.execute(
                """INSERT INTO panel_work (id, chat_id, request_key, request_digest, text, title, mode, context,
                   attachment, attachment_name, folder, status, run_at, created_at, updated_at, owner_scope,
                   owner_project_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (job_id, chat_id, key, digest, text, title, mode, context,
                 json.dumps(attachment, ensure_ascii=False), attachment["name"] if attachment else None,
                 json.dumps(folder, ensure_ascii=False) if folder else None, status, stamp, now_text, now_text,
                 owner_scope, owner_project_id),
            )
            connection.execute(
                """UPDATE chats SET updated_at = ?, title = CASE
                   WHEN title = 'New chat' THEN ? ELSE title END WHERE id = ?""", (now_text, title, chat_id),
            )
            row = self._row(connection, job_id)
        self._wake.set()
        with self.conversations._database() as connection:
            return self._public(connection, row)

    def approve(self, job_id: str, digest: Any, *, owner_scope: str | None = None) -> dict[str, Any]:
        with self.conversations._database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, job_id, owner_scope)
            if row["status"] != "awaiting_approval" or not _valid_digest(digest, self._approval(row)["digest"]):
                raise ConversationError(409, "Bu zamanlama onayı geçersiz veya daha önce kullanıldı.")
            if parse_iso(row["run_at"]) <= datetime.now(timezone.utc):
                raise ConversationError(409, "Seçilen zaman geçti. Yeni bir iş planla.")
            connection.execute(
                "UPDATE panel_work SET status = 'scheduled', updated_at = ? WHERE id = ?", (_timestamp(), job_id),
            )
        self._wake.set()
        return self.get(job_id, owner_scope=owner_scope)

    def cancel(self, job_id: str, *, owner_scope: str | None = None) -> dict[str, Any]:
        with self.conversations._database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, job_id, owner_scope)
            if row["status"] in (*PENDING, "paused_quota"):
                status = "canceling" if row["status"] in ACTIVE else "canceled"
                connection.execute("UPDATE panel_work SET status = ?, updated_at = ? WHERE id = ?",
                                   (status, _timestamp(), job_id))
        self._wake.set()
        return self.get(job_id, owner_scope=owner_scope)

    def resume(self, job_id: str, *, owner_scope: str | None = None) -> dict[str, Any]:
        with self.conversations._database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, job_id, owner_scope)
            if row["status"] != "paused_quota":
                raise ConversationError(409, "Yalnızca kota bekleyen iş sürdürülebilir.")
            pending = connection.execute(
                """SELECT COUNT(*) FROM panel_work
                   WHERE status IN ('awaiting_approval','scheduled','queued','running','canceling')""",
            ).fetchone()[0]
            if pending >= MAX_PENDING:
                raise ConversationError(409, "İş sırası dolu. Bir iş tamamlandığında tekrar dene.")
            connection.execute(
                "UPDATE panel_work SET status = 'queued', error = NULL, updated_at = ? WHERE id = ?",
                (_timestamp(), job_id),
            )
        self._wake.set()
        return self.get(job_id, owner_scope=owner_scope)

    def review(self, job_id: str, digest: Any, passed: Any) -> dict[str, Any]:
        if type(passed) is not bool:
            raise ConversationError(400, "Geçerli bir değerlendirme seç.")
        with self.conversations._database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._row(connection, job_id)
            if (row["status"] != "succeeded" or row["mode"] in ("court", "tournament")
                    or row["review"] is not None or not _valid_digest(digest, _digest(["review", job_id, row["result"]]))):
                raise ConversationError(409, "Bu sonuç için değerlendirme kaydedilemiyor.")
            connection.execute("UPDATE panel_work SET review = ?, updated_at = ? WHERE id = ?",
                               (int(passed), _timestamp(), job_id))
            connection.execute(
                """UPDATE panel_work_metrics SET verification = ? WHERE attempt_id = (
                     SELECT attempt_id FROM panel_work_metrics WHERE work_id = ? AND role = 'director'
                     AND stage IN ('team','author','watch') ORDER BY created_at DESC, attempt_id DESC LIMIT 1
                   )""", (int(passed), job_id),
            )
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
            bot_binding = hashlib.sha256(config.token.encode()).hexdigest()
            expected = _digest(["telegram", job_id, config.allowed_user_id, bot_binding, message])
            if not confirm:
                return {"destination": destination, "channel": "Telegram", "message": message, "digest": expected}
            if not _valid_digest(digest, expected):
                raise ConversationError(409, "Paylaşım önizlemesi değişti. Yeniden kontrol et.")
            connection.execute("UPDATE panel_work SET share_state = 'sending', updated_at = ? WHERE id = ?",
                               (_timestamp(), job_id))
        try:
            api = TelegramAPI(config.token)
            if len(message.encode("utf-16-le")) <= 7600:
                api.call("sendMessage", chat_id=config.allowed_user_id, text=message)
            else:
                api.call("sendDocument", chat_id=config.allowed_user_id,
                         files={"document": ("oksoko-rapor.txt", message.encode("utf-8"))})
        except (BotError, OSError):
            self._share_status(job_id, "unknown")
            raise ConversationError(502, "Telegram gönderiminin sonucu doğrulanamadı. Tekrar gönderilmedi.") from None
        self._share_status(job_id, "sent")
        return self.get(job_id)

    def _share_status(self, job_id: str, status: str) -> None:
        with self.conversations._database() as connection:
            connection.execute("UPDATE panel_work SET share_state = ?, updated_at = ? WHERE id = ?",
                               (status, _timestamp(), job_id))

    def _claim(self) -> dict[str, Any] | None:
        with self.conversations._database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            # Run only the exact inputs of an approved scheduled job.
            now = _timestamp()
            row = connection.execute(
                """SELECT * FROM panel_work WHERE status = 'queued' OR
                   (status = 'scheduled' AND julianday(run_at) <= julianday(?))
                   ORDER BY COALESCE(run_at, created_at), created_at LIMIT 1""", (now,),
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                "UPDATE panel_work SET status = 'running', updated_at = ? WHERE id = ?", (now, row["id"]),
            )
            return dict(row)

    def _recover(self) -> None:
        self.engine.store.reconcile_stale_leases()
        with self.conversations._database() as connection:
            connection.execute(
                """UPDATE panel_work SET status = CASE status
                   WHEN 'canceling' THEN 'canceled' ELSE 'interrupted' END, updated_at = ?
                   WHERE status IN ('running','canceling')""", (_timestamp(),),
            )
            connection.execute("UPDATE panel_work SET share_state = 'unknown' WHERE share_state = 'sending'")

    def _serve(self) -> None:
        path = self.conversations._history_dir / "work-runner"
        try:
            _private_directory(path)
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
        except OSError:
            return
        try:
            while not self._stop.is_set():
                try:
                    get_platform().lock_directory(fd, exclusive=True, blocking=False)
                    break
                except BlockingIOError:
                    self._stop.wait(0.4)
            while not self._stop.is_set():
                try:
                    self._recover()
                    break
                except (ConversationError, sqlite3.Error):
                    self._stop.wait(0.4)
            while not self._stop.is_set():
                self._wake.clear()
                try:
                    job = self._claim()
                    if job is not None:
                        self._run(job)
                        continue
                except (ConversationError, sqlite3.Error):
                    pass
                self._wake.wait(0.4)
        finally:
            os.close(fd)

    def _run(self, job: dict[str, Any]) -> None:
        job_id = job["id"]
        try:
            result, verification = WorkExecution(self, job).run()
            status, error = "succeeded", None
        except WorkCanceled:
            result, verification, status, error = None, [], "interrupted", None
        except WorkFailed as exc:
            result, verification, status, error = None, [], exc.status, str(exc)
        except FolderError as exc:
            result, verification, status, error = None, [], "failed", str(exc)
        except Exception:
            result, verification, status, error = None, [], "failed", "İş tamamlanamadı. Yeniden deneyebilirsin."
        with self.conversations._database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if self._row(connection, job_id)["status"] == "canceling":
                result, verification, status, error = None, [], "canceled", None
            connection.execute(
                """UPDATE panel_work SET status = ?, result = ?, verification = ?, error = ?, updated_at = ?
                   WHERE id = ?""", (status, result, json.dumps(verification), error, _timestamp(), job_id),
            )
            if status == "succeeded" and result:
                connection.execute(
                    "INSERT INTO work_context(chat_id,work_id,request,result) VALUES (?,?,?,?)",
                    (job["chat_id"], job_id, job["text"][:1500], result[:3500]),
                )
        if job.get("folder") and status not in {"paused_quota", "interrupted"}:
            shutil.rmtree(work_workspace(self.engine, job_id, "snapshot").parent, ignore_errors=True)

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
            steps = json.loads(row["steps"])
            entry = {"phase": phase, "label": phase_labels[phase], "status": status, "provider": provider}
            steps = [step for step in steps if step["phase"] != phase] + [entry]
            if children:
                steps.extend({"phase": phase, "label": f"Alt görev {index}", "status": child["status"],
                              "provider": child["provider"]}
                             for index, child in enumerate(children, start=1))
            connection.execute(
                """UPDATE panel_work SET phase = ?, steps = ?, selection = COALESCE(?,selection),
                   updated_at = ? WHERE id = ?""", (phase, json.dumps(steps), selection, _timestamp(), job_id),
            )

    def record_metrics(self, entries: list[dict[str, Any]]) -> None:
        with self.conversations._database() as connection:
            connection.executemany(
                """INSERT OR IGNORE INTO panel_work_metrics
                   (attempt_id,work_id,stage,task_id,category,role,provider,duration_seconds,quota_points,
                    tokens,created_at) VALUES (:attempt_id,:work_id,:stage,:task_id,:category,:role,
                    :provider,:duration_seconds,:quota_points,:tokens,:created_at)""", entries,
            )

    def completed_stage(self, job_id: str, phase: str) -> dict[str, Any] | None:
        with self.conversations._database() as connection:
            row = connection.execute("SELECT result FROM panel_work_stages WHERE work_id = ? AND stage = ?",
                                     (job_id, phase)).fetchone()
            return json.loads(row["result"]) if row is not None else None

    def save_stage(self, job_id: str, phase: str, result: dict[str, Any]) -> None:
        with self.conversations._database() as connection:
            connection.execute("INSERT OR IGNORE INTO panel_work_stages VALUES (?, ?, ?)",
                               (job_id, phase, json.dumps(result, ensure_ascii=False)))

    def record_verdict(self, job_id: str, task_id: str, passed: bool) -> None:
        with self.conversations._database() as connection:
            connection.execute(
                """UPDATE panel_work_metrics SET verification = ? WHERE attempt_id = (
                     SELECT attempt_id FROM panel_work_metrics WHERE work_id = ? AND task_id = ?
                     ORDER BY created_at DESC, attempt_id DESC LIMIT 1)""", (int(passed), job_id, task_id),
            )

    def performance(self, category: str, role: str) -> dict[str, tuple[float, float, int]]:
        since = (datetime.now(timezone.utc) - timedelta(days=60)).isoformat().replace("+00:00", "Z")
        with self.conversations._database() as connection:
            rows = connection.execute(
                """SELECT provider, AVG(success), AVG(duration), COUNT(*) AS jobs FROM (
                       SELECT provider, AVG(verification) AS success, AVG(duration_seconds) AS duration
                       FROM panel_work_metrics WHERE category = ? AND role = ? AND verification IS NOT NULL
                       AND julianday(created_at) >= julianday(?) GROUP BY provider, work_id
                   ) GROUP BY provider HAVING jobs >= 3""", (category, role, since),
            )
            return {name: (success, seconds, count) for name, success, seconds, count in rows}
