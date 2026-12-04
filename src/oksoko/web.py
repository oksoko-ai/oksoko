"""Authenticated loopback browser panel for the local Oksoko operator."""

from __future__ import annotations

import hmac
import html
import http.server
import json
import os
import re
import secrets
import tempfile
import threading
import uuid
import webbrowser
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from oksoko.chat_ui import CHAT_ASSETS
from oksoko.claude_statusline import SOURCE as CLAUDE_STATUSLINE_SOURCE, read_last_reading
from oksoko.conversation import ConversationError, ConversationService, is_conversation_project
from oksoko.core import OksokoEngine, PolicyViolationError, parse_mode_prefix
from oksoko.models import Mode, PermissionScope, ProjectRecord, TaskRecord, TaskStatus
from oksoko.security import sanitize_persisted_text
from oksoko.store import LeaseConflictError
from oksoko.telegram_miniapp import summarize_quota_snapshots
from oksoko.web_ui import PANEL_ASSETS
from oksoko.work import MAX_WORK_BODY_BYTES, WorkService
from oksoko.work_execution import work_providers
from oksoko.work_folders import FolderError

LOOPBACK = "127.0.0.1"
MAX_BODY = 16_384
MAX_PROMPT = 2_000
MAX_WAITING = 8
ATTEMPT_TIMEOUT = 120
RECENT_LIMIT = 25
OPEN_STATUSES = [TaskStatus.PENDING, TaskStatus.LEASED, TaskStatus.RUNNING,
                 TaskStatus.PAUSED_QUOTA, TaskStatus.BLOCKED, TaskStatus.NEEDS_REVIEW]
PROJECT_ID = re.compile(r"[\w-]{1,64}")
CHAT_PATH = re.compile(r"/api/chats/([0-9a-f]{32})(/messages|/work)?")
WORK_PATH = re.compile(r"/api/work/([0-9a-f]{32})(/(?:cancel|resume|approve|review|share|share/confirm))?")
LOGO_PATH = Path(__file__).with_name("assets") / "oksoko-symbol-transparent.png"
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; "
       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class RequestError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Submission:
    key: str
    project_id: str
    prompt: str
    provider: str | None = None


def _text(value: str | None, limit: int = 240) -> str:
    return sanitize_persisted_text(value, limit) or ""


def _project_providers(project: ProjectRecord) -> list[str]:
    return [provider for provider in project.allowed_providers if _text(provider) == provider]


def _task_payload(task: TaskRecord) -> dict[str, Any]:
    return {
        "id": task.task_id,
        "status": task.status.value,
        "title": _text(task.description),
        "result": _text(task.result_summary, 8_000),
        "error": _text(task.error_message, 1_000),
        "provider": _text(task.assigned_provider),
        "updated_at": task.updated_at,
        "next_retry_at": task.next_retry_at,
    }


class PanelJobs:
    """Bounded FIFO for submissions that have yet to enter the engine."""

    def __init__(self, engine: OksokoEngine) -> None:
        self.engine = engine
        self.waiting: deque[Submission] = deque()
        self.active: Submission | None = None
        self.failures: deque[tuple[str, dict[str, Any]]] = deque(maxlen=RECENT_LIMIT)
        self.changed = threading.Condition()
        self.quota_refresh = threading.Lock()
        self.closing = False
        self.worker = threading.Thread(target=self._work, name="oksoko-web-jobs")
        self.worker.start()

    def submit(self, project: ProjectRecord, prompt: str, provider: str | None = None) -> str:
        with self.changed:
            if self.closing or len(self.waiting) >= MAX_WAITING:
                raise RequestError(503, "The panel queue is full or closing. Try again later.")
            key = f"web-{uuid.uuid4().hex}"
            self.waiting.append(Submission(key, project.project_id, prompt, provider))
            self.changed.notify()
            return key

    def stop_accepting(self) -> None:
        with self.changed:
            self.closing = True
            self.waiting.clear()
            self.changed.notify_all()

    def _dispatch(self, job: Submission) -> str | None:
        try:
            project = self.engine.store.get_project(job.project_id)
            if project is None:
                return "Proje artık kayıtlı değil."
            self.engine.run_managed_task(
                project_path=Path(project.canonical_path), prompt=job.prompt,
                director_provider=job.provider,
                mode=Mode.SOLO, permission_scope=PermissionScope.READ_ONLY,
                timeout_seconds=ATTEMPT_TIMEOUT, idempotency_key=job.key,
                allow_paid_api_fallback=False,
            )
        except LeaseConflictError:
            return "Projede çalışan bir iş var. Tamamlandığında tekrar dene."
        except PolicyViolationError:
            return "Oksoko bu isteği engelledi. Proje ve ajan ayarlarını kontrol et."
        except Exception:
            return "Oksoko işi tamamlayamadı. Ayrıntılar için yerel Oksoko durumunu kontrol et."
        return None

    def _work(self) -> None:
        while True:
            with self.changed:
                self.changed.wait_for(lambda: self.closing or self.waiting)
                if self.closing:
                    return
                job = self.waiting.popleft()
                self.active = job
            error = self._dispatch(job)
            with self.changed:
                if error:
                    self.failures.appendleft((job.project_id, self._submission_payload(job, "failed", error)))
                self.active = None

    @staticmethod
    def _submission_payload(job: Submission, status: str, error: str = "") -> dict[str, Any]:
        return {"id": job.key, "title": _text(job.prompt), "status": status, "error": error}

    def state(self, project: ProjectRecord) -> dict[str, Any]:
        with self.changed:
            submissions = []
            if self.active and self.active.project_id == project.project_id:
                submissions.append(self._submission_payload(self.active, "starting"))
            submissions.extend(self._submission_payload(job, "queued") for job in self.waiting
                               if job.project_id == project.project_id)
            submissions.extend(job for project_id, job in self.failures if project_id == project.project_id)

        store = self.engine.store
        open_tasks = store.list_tasks(project_id=project.project_id, statuses=OPEN_STATUSES, limit=RECENT_LIMIT)
        recent = store.list_tasks(project_id=project.project_id, limit=RECENT_LIMIT)
        tasks = {task.task_id: task for task in (*open_tasks, *recent)}
        admitted = {task.idempotency_key for task in tasks.values()}
        jobs = [job for job in submissions if job["id"] not in admitted]
        jobs.extend(_task_payload(task) for task in tasks.values())

        return {"jobs": jobs, **self.quota_state(project)}

    def quota_state(self, project: ProjectRecord | None = None, *, refresh: bool = False) -> dict[str, Any]:
        providers = _project_providers(project) if project else work_providers(self.engine)
        if refresh:
            if not self.quota_refresh.acquire(blocking=False):
                raise RequestError(409, "Quota refresh is already running.")
            try:
                self.engine.refresh_quotas(providers)
            finally:
                self.quota_refresh.release()
        snapshots = self.engine.store.list_quota_snapshots()
        snapshots = {name: snapshots[name] for name in providers if name in snapshots}
        now = datetime.now(timezone.utc)
        for name in providers:
            saved = snapshots.get(name)
            if saved is not None and not saved.source.startswith(CLAUDE_STATUSLINE_SOURCE):
                continue
            profile = self.engine.registry.get_profile(name)
            if profile is not None and profile.agent == "claude":
                reading = read_last_reading(self.engine.paths.state_dir, name, profile.auth_profile,
                                            profile.effective_quota_pool, now=now)
                if reading.windows:
                    snapshots[name] = reading
        summary, skew = summarize_quota_snapshots(snapshots, now=now)
        quotas = [{"name": _text(item["name"]), "status": item["availability"],
                   "remaining_pct": item["remaining_pct"], "reset_at": item["reset_at"]} for item in summary]
        quotas.extend({"name": _text(name), "status": "unknown", "remaining_pct": None, "reset_at": None}
                      for name in sorted(set(providers) - snapshots.keys()))
        return {"quotas": quotas, "clock_skew_suspected": skew}


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON fields")
    return result


class PanelServer(http.server.ThreadingHTTPServer):
    """Serve only the exact IPv4 loopback origin and cap concurrent handlers."""

    allow_reuse_address = False
    daemon_threads = False
    request_queue_size = 16

    def __init__(self, engine: OksokoEngine, *, port: int = 0) -> None:
        engine.require_control_context()
        if not 0 <= port <= 65535:
            raise ValueError("Web port must be between 0 and 65535")
        self.token = secrets.token_hex(32)
        self.slots = threading.BoundedSemaphore(8)
        super().__init__((LOOPBACK, port), _PanelHandler)
        self.host = LOOPBACK if self.server_port == 80 else f"{LOOPBACK}:{self.server_port}"
        self.origin = f"http://{self.host}"
        try:
            self.conversations = ConversationService(engine)
            try:
                self.work = WorkService(self.conversations)
            except ConversationError:
                self.work = None
            self.jobs = PanelJobs(engine)
        except BaseException:
            if (work := getattr(self, "work", None)) is not None:
                work.close()
            super().server_close()
            raise

    def process_request(self, request, client_address) -> None:
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address) -> None:
        # Do not log raw requests, credentials, or provider output.
        pass

    def server_close(self) -> None:
        jobs = getattr(self, "jobs", None)
        if jobs is not None:
            jobs.stop_accepting()
        try:
            super().server_close()
        finally:
            if (work := getattr(self, "work", None)) is not None:
                work.close()
            if jobs is not None:
                jobs.worker.join()


class _PanelHandler(http.server.BaseHTTPRequestHandler):
    server: PanelServer

    def setup(self) -> None:
        self.request.settimeout(3)
        super().setup()

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self._json(code, {"error": "Request rejected."})

    def _send(self, status: int, content: bytes, media: str) -> None:
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def _json(self, status: int, data: dict[str, Any]) -> None:
        body = json.dumps(data, allow_nan=False).replace(self.server.token, "[REDACTED]")
        self._send(status, body.encode("ascii"), "application/json; charset=utf-8")

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        if self.client_address[0] != LOOPBACK or self.headers.get_all("Host") != [self.server.host]:
            self.send_error(403)
            return False
        target = self.raw_requestline.split()[1]
        if (len(self.raw_requestline) > 512 or not target.startswith(b"/") or target.startswith(b"//")
                or self.headers.get_all("Transfer-Encoding")):
            self.send_error(400)
            return False
        if self.command == "POST" and self.headers.get_all("Origin") != [self.server.origin]:
            self._json(403, {"error": "The request origin did not match the panel."})
            return False
        return True

    def _authenticate(self) -> None:
        values = self.headers.get_all("Authorization", [])
        expected = f"Bearer {self.server.token}"
        if (len(values) != 1 or len(values[0]) != len(expected) or not values[0].isascii()
                or not hmac.compare_digest(values[0], expected)):
            raise RequestError(401, "Enter the access key to unlock the panel.")

    def _project(self, project_id: str) -> ProjectRecord:
        if not PROJECT_ID.fullmatch(project_id):
            raise RequestError(400, "Invalid project ID.")
        project = self.server.jobs.engine.store.get_project(project_id)
        if project is None or is_conversation_project(project.canonical_path, self.server.jobs.engine.paths):
            raise RequestError(404, "Project is no longer registered.")
        return project

    def _read_json(self, limit: int = MAX_BODY) -> dict[str, Any]:
        if self.headers.get_all("Content-Type") != ["application/json"]:
            raise RequestError(415, "Expected application/json.")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
            raise RequestError(400, "Invalid request length.")
        length = int(lengths[0])
        if length > limit:
            raise RequestError(413, "Request body is too large.")
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Incomplete body")
            data = json.loads(body.decode("utf-8"), object_pairs_hook=_json_object)
        except (ValueError, RecursionError, TimeoutError):
            raise RequestError(400, "Invalid JSON body.") from None
        if not isinstance(data, dict):
            raise RequestError(400, "Expected a JSON object.")
        return data

    def _read_submission(self) -> tuple[ProjectRecord, str, str | None]:
        data = self._read_json()
        if (data.keys() not in ({"project_id", "prompt"}, {"project_id", "prompt", "provider"})
                or not all(isinstance(value, str) for value in data.values())):
            raise RequestError(400, "Provide a project ID, prompt and optional starting provider.")
        prompt = data["prompt"]
        if (len(prompt) > MAX_PROMPT or not parse_mode_prefix(prompt, explicit_mode=Mode.SOLO)[1]
                or any((ord(char) < 32 and char not in "\t\r\n") or ord(char) == 127
                       or 0xD800 <= ord(char) <= 0xDFFF for char in prompt)):
            raise RequestError(400, f"Enter a prompt of 1 to {MAX_PROMPT} characters without control characters.")
        if self.server.token in prompt:
            raise RequestError(400, "Remove the panel access key from the prompt.")
        project = self._project(data["project_id"])
        provider = data.get("provider")
        if provider is not None and provider not in project.allowed_providers:
            raise RequestError(400, "The selected provider is outside the project allowlist.")
        return project, prompt.strip(), provider

    def _chat_api(self) -> tuple[int, dict[str, Any]]:
        service = self.server.conversations
        if self.path == "/api/chat/status" and self.command == "GET":
            return 200, service.status()
        if self.path == "/api/chats":
            if self.command == "GET":
                return 200, {"chats": service.list_chats()}
            if self._read_json():
                raise RequestError(400, "Yeni sohbet için boş bir istek gönder.")
            return 201, {"chat": service.create_chat()}

        match = CHAT_PATH.fullmatch(self.path)
        if match is None:
            raise RequestError(404, "Sohbet bulunamadı.")
        chat_id, action = match.groups()
        if self.command == "GET" and not action:
            return 200, {"chat": service.get_chat(chat_id)}
        if self.command == "POST" and action == "/messages":
            data = self._read_json()
            if data.keys() != {"text", "request_id"} or not all(isinstance(value, str) for value in data.values()):
                raise RequestError(400, "Mesaj metni veya istek kimliği geçersiz.")
            if self.server.token in data["text"]:
                raise RequestError(400, "Erişim anahtarını mesajdan çıkar.")
            return 200, {"chat": service.send(chat_id, data["text"], data["request_id"])}
        if self.command == "POST" and action == "/work":
            return self._submit_work(chat_id)
        raise RequestError(405, "Bu işlem burada kullanılamıyor.")

    def _submit_work(self, chat_id: str | None) -> tuple[int, dict[str, Any]]:
        if self.server.work is None:
            raise RequestError(503, "Yerel iş geçmişine ulaşılamadı.")
        data = self._read_json(MAX_WORK_BODY_BYTES)
        if self.server.token in json.dumps(data):
            raise RequestError(400, "Erişim anahtarını iş isteğinden çıkar.")
        return 202, {"job": self.server.work.submit(chat_id, data)}

    def _work_api(self) -> tuple[int, dict[str, Any]]:
        service = self.server.work
        if service is None:
            raise RequestError(503, "Yerel iş geçmişine ulaşılamadı.")
        target = urlsplit(self.path)
        if target.path == "/api/work/folders" and self.command == "GET":
            search = parse_qs(target.query, keep_blank_values=True)
            parents = search.get("parent", [""])
            if search.keys() - {"parent"} or len(parents) != 1:
                raise RequestError(400, "Klasör adresi geçersiz.")
            try:
                return 200, service.folders.list(parents[0])
            except FolderError as exc:
                raise RequestError(400, str(exc)) from None
        if self.path == "/api/work":
            if self.command == "GET":
                return 200, {"jobs": service.list()}
            return self._submit_work(None)
        match = WORK_PATH.fullmatch(self.path)
        if match is None:
            raise RequestError(404, "İş bulunamadı.")
        key, action = match.groups()
        if self.command == "GET" and action is None:
            return 200, {"job": service.get(key)}
        if self.command == "POST" and action:
            data = self._read_json()
            if action == "/approve" and set(data) == {"digest"}:
                return 200, {"job": service.approve(key, data["digest"])}
            if action == "/cancel" and not data:
                return 200, {"job": service.cancel(key)}
            if action == "/resume" and not data:
                return 200, {"job": service.resume(key)}
            if action == "/review" and set(data) == {"digest", "passed"}:
                return 200, {"job": service.review(key, data["digest"], data["passed"])}
            if action == "/share" and not data:
                return 200, {"share": service.share(key, access_key=self.server.token)}
            if action == "/share/confirm" and set(data) == {"digest"}:
                return 200, {"job": service.share(key, confirm=True, digest=data["digest"],
                                                  access_key=self.server.token)}
            raise RequestError(400, "İş işlemi geçersiz.")
        raise RequestError(405, "Bu işlem burada kullanılamıyor.")

    def _api(self) -> None:
        try:
            self._authenticate()
            if self.path == "/api/chat/status" or self.path == "/api/chats" or self.path.startswith("/api/chats/"):
                status, payload = self._chat_api()
            elif self.path == "/api/work" or self.path.startswith("/api/work/"):
                status, payload = self._work_api()
            elif self.path == "/api/quota":
                project = None
                refresh = self.command == "POST"
                if refresh:
                    data = self._read_json()
                    if data:
                        if data.keys() != {"project_id"} or not isinstance(data["project_id"], str):
                            raise RequestError(400, "Provide an optional project ID for quota refresh.")
                        project = self._project(data["project_id"])
                status, payload = 200, self.server.jobs.quota_state(project, refresh=refresh)
            elif self.command == "POST" and self.path == "/api/jobs":
                project, prompt, provider = self._read_submission()
                key = self.server.jobs.submit(project, prompt, provider)
                status, payload = 202, {"id": key, "status": "queued"}
            elif self.command == "GET" and self.path == "/api/projects":
                projects = self.server.jobs.engine.store.list_projects()
                status, payload = 200, {"projects": [
                    {"id": project.project_id, "name": _text(project.name), "path": _text(project.canonical_path),
                     "providers": _project_providers(project)}
                    for project in projects if not is_conversation_project(project.canonical_path, self.server.jobs.engine.paths)
                ]}
            elif self.command == "GET" and self.path.startswith("/api/projects/"):
                project = self._project(unquote(self.path.removeprefix("/api/projects/")))
                status, payload = 200, self.server.jobs.state(project)
            else:
                raise RequestError(404, "Page not found.")
        except ConversationError as exc:
            status, payload = exc.status, {"error": str(exc), "retryable": exc.retryable}
        except RequestError as exc:
            status, payload = exc.status, {"error": str(exc)}
        except Exception:
            status, payload = 500, {"error": "Could not read or update local Oksoko state."}
        self._json(status, payload)

    def do_GET(self) -> None:
        if self.path == "/oksoko-symbol.png":
            self._send(200, LOGO_PATH.read_bytes(), "image/png")
            return
        asset = CHAT_ASSETS.get(self.path)
        if asset is None and self.path != "/":
            asset = PANEL_ASSETS.get("/" if self.path == "/projects" else self.path)
        if asset is None:
            self._api()
        else:
            self._send(200, *asset)

    def do_POST(self) -> None:
        self._api()


def serve_panel(engine: OksokoEngine, port: int, *, open_browser: bool = False) -> int:
    with tempfile.TemporaryDirectory(prefix="oksoko-web-") as directory:
        with PanelServer(engine, port=port) as server:
            key_path = Path(directory) / "access-key"
            with open(key_path, "x", encoding="ascii", opener=_private_file) as key_file:
                key_file.write(server.token + "\n")
            print(f"Oksoko panel: {server.origin}", flush=True)
            print(f"Open the panel and paste the access key stored in {key_path}", flush=True)
            if open_browser:
                launcher = Path(directory) / "open-oksoko.html"
                url = html.escape(f"{server.origin}/#access={server.token}", quote=True)
                with open(launcher, "x", encoding="utf-8", opener=_private_file) as file:
                    file.write(f'<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="0;url={url}">')
                if not webbrowser.open(launcher.as_uri()):
                    print("Open the local address above in your browser.", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                print("\nStopping the panel. Active requests will finish and waiting project submissions will be discarded.",
                      flush=True)
    return 0


def _private_file(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)
