"""Authenticated loopback browser panel for the local Oksoko operator."""

from __future__ import annotations

import codecs
import hmac
import html
import http.server
import ipaddress
import json
import os
import re
import secrets
import tempfile
import threading
import uuid
import webbrowser
from collections import Counter, deque
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from oksoko.adapters.local_openai import (
    DEFAULT_OLLAMA_URL, OllamaDiscoveryError, discover_ollama_models, ollama_origin,
)
from oksoko.chat_ui import CHAT_ASSETS
from oksoko.claude_statusline import SOURCE as CLAUDE_STATUSLINE_SOURCE, read_last_reading
from oksoko.conversation import PROJECT_ID, ConversationError, ConversationService, is_conversation_project
from oksoko.core import (
    BillingAdmissionDenied, OksokoEngine, PolicyViolationError, ProviderAdmissionDenied, QuotaAdmissionDenied, SubtaskSpec,
    WorkerUnavailable, parse_mode_prefix,
)
from oksoko.git_utils import GitError
from oksoko.models import (
    Mode, PermissionScope, ProjectRecord, QuotaSnapshot, Role, RoutingPolicy, TaskRecord, TaskStatus, utc_now_iso,
)
from oksoko.observability import TaskTimelineNotFoundError
from oksoko.onboarding import OnboardingError, OnboardingFolderError, OnboardingService
from oksoko.panel_i18n import (
    BROWSER_I18N, DEFAULT_LANGUAGE, DEFAULT_UI_MODE, LANGUAGES, UI_MODES, get_catalog,
    normalize_language, normalize_ui_mode, translate, translate_service_text,
)
from oksoko.security import redact_data, redact_secrets, sanitize_persisted_text
from oksoko.setup_wizard import SetupError, SetupWizard, TelegramSetupWizard
from oksoko.store import LeaseConflictError, StoreError
from oksoko.telegram_miniapp import summarize_quota_snapshots
from oksoko.web_ui import PANEL_ASSETS
from oksoko.work import MAX_WORK_BODY_BYTES, WorkService, team_work_summary
from oksoko.work_execution import work_providers
from oksoko.work_folders import FolderError

LOOPBACK = "127.0.0.1"
MAX_BODY = 16_384
MAX_PROMPT = 2_000
MAX_WAITING = 8
ATTEMPT_TIMEOUT = 120
WRITE_TIMEOUT = 1800
SUBMISSION_SCOPES = (PermissionScope.READ_ONLY.value, PermissionScope.WORKSPACE_WRITE.value)
# A Panel write job is a TEAM: one worker edits an isolated worktree, and the read-only coordinator reports.
WRITE_COORDINATOR_PROMPT = (
    "Review the worker's verified deliverable and summarize the result for the owner. Write in the language "
    "of the owner's request. Say plainly which files changed and what, or that nothing changed. If the request "
    "asked for something the worker could not do, such as starting a server, say so and tell the owner how to "
    "do it themselves. Do not edit any files. The owner reviews and applies the deliverable in the Panel."
)
WRITE_WORKER_NOTE = (
    "\n\nWork on the project's files only. Do not install dependencies, start servers, or copy environment "
    "files such as .env.local into the checkout: the run ends when you finish, so nothing stays running for the "
    "owner, and generated or sensitive files block the deliverable."
)
RECENT_LIMIT = 25
PREVIEW_BYTES = 65_536
PREVIEW_LINE_CHARS = 400
PREVIEW_LINES = 1_500
OPEN_STATUSES = [TaskStatus.PENDING, TaskStatus.LEASED, TaskStatus.RUNNING,
                 TaskStatus.PAUSED_QUOTA, TaskStatus.BLOCKED, TaskStatus.NEEDS_REVIEW]
PROVIDER_REFUSAL_KEYS = {
    "disabled": "error.project_provider_disabled",
    "unavailable": "error.project_provider_unavailable",
    "project_context": "error.project_provider_context",
    "settings_override": "error.project_provider_settings",
}
CHAT_PATH = re.compile(r"/api/chats/([0-9a-f]{32})(/messages|/work)?")
WORK_PATH = re.compile(r"/api/work/([0-9a-f]{32})(/(?:cancel|resume|approve|review|share|share/confirm))?")
TRACE_PATH = re.compile(r"/api/projects/([^/]+)/tasks/([^/]+)/trace")
DELIVERABLES_PATH = re.compile(r"/api/projects/([^/]+)/deliverables(?:/([^/]+))?")
DELIVERABLE_PREVIEW_PATH = re.compile(r"/api/projects/([^/]+)/deliverables/([^/]+)/preview")
DELIVERABLE_APPLY_PATH = re.compile(r"/api/projects/([^/]+)/deliverables/([^/]+)/apply")
LOGO_PATH = Path(__file__).with_name("assets") / "oksoko-symbol-transparent.png"
ONBOARDING_PATHS = {"/api/onboarding/status", "/api/onboarding/verify", "/api/onboarding/plan", "/api/onboarding/complete"}
OLLAMA_MODELS_PATH = "/api/setup/ollama/models"
SETUP_PATHS = {
    OLLAMA_MODELS_PATH,
    "/api/setup/status", "/api/setup/providers", "/api/setup/workspace",
    "/api/setup/telegram/status", "/api/setup/telegram/check", "/api/setup/telegram/save",
}
# Exact lowercase https://host[:port]; no path, query, userinfo, wildcard or escape.
REMOTE_ORIGIN = re.compile(r"https://([a-z0-9.-]{1,253}|\[[0-9a-f:.]{2,45}\])(?::([0-9]{1,5}))?")
# Private DNS suffixes accepted for an opt-in remote gateway origin. Public names
# are rejected; the backend itself always binds to loopback.
PRIVATE_SUFFIXES = (".ts.net", ".local", ".internal", ".lan", ".home.arpa", ".intranet", ".corp", ".private")
TAILNET_V4 = ipaddress.IPv4Network("100.64.0.0/10")
HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; "
       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class RequestError(Exception):
    def __init__(self, status: int, key: str, **values: Any) -> None:
        super().__init__(key)
        self.status = status
        self.values = values


def validate_remote_origin(value: object) -> tuple[str, str]:
    """Return (origin, host) for an exact private HTTPS gateway origin or raise ValueError."""
    match = REMOTE_ORIGIN.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError("Remote origin must be an exact lowercase https://host[:port] origin without "
                         "a path or wildcard")
    host, port = match[1], match[2]
    if port is not None and (port.startswith("0") or not 1 <= int(port) <= 65535):
        raise ValueError("Remote origin has an invalid port")
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        if host.startswith("["):
            raise ValueError("Remote origin has an invalid address") from None
        address = None
    if address is not None:
        tailnet = isinstance(address, ipaddress.IPv4Address) and address in TAILNET_V4
        if (address.is_loopback or address.is_unspecified or address.is_link_local or address.is_multicast
                or not (address.is_private or tailnet)):
            raise ValueError("Remote origin must use a private network address")
    else:
        labels = host.split(".")
        if (len(labels) < 2 or not all(HOST_LABEL.fullmatch(label) for label in labels)
                or not ("." + host).endswith(PRIVATE_SUFFIXES) or "." + host in PRIVATE_SUFFIXES):
            raise ValueError("Remote origin must name a private host (for example a tailnet *.ts.net name)")
    netloc = host if port in (None, "443") else f"{host}:{port}"
    return f"https://{netloc}", netloc


@dataclass(frozen=True)
class Submission:
    key: str
    project_id: str
    prompt: str
    provider: str | None = None
    scope: str = PermissionScope.READ_ONLY.value

    @property
    def writes(self) -> bool:
        return self.scope == PermissionScope.WORKSPACE_WRITE.value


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
        "scope": task.permission_scope.value,
        "updated_at": task.updated_at,
        "next_retry_at": task.next_retry_at,
    }


def _deliverable_payload(item: dict[str, Any]) -> dict[str, Any]:
    payload = {"task_id": _text(item["task_id"]), "verified": item["verified"]}
    if not item["verified"]:
        return payload
    manifest = item["manifest"]
    files = manifest["files"]
    counts = Counter(entry["status"] for entry in files)
    payload.update({
        "manifest_sha256": item["manifest_sha256"],
        "created_at": redact_data(manifest.get("created_at")),
        "base_ref": redact_data(manifest.get("base_ref")),
        "branch_name": redact_data(manifest.get("branch_name")),
        "file_count": len(files),
        "files": redact_data([
            {key: entry[key] for key in ("path", "status", "size_bytes", "sha256", "mode") if key in entry}
            for entry in files
        ]),
        "skipped_sensitive_files": redact_data(manifest.get("skipped_sensitive_files", [])),
        "ignored_files": redact_data(manifest.get("ignored_files", [])),
        "diff_summary": {"added": counts["A"], "modified": counts["M"], "deleted": counts["D"]},
    })
    return payload


_PREVIEW_CONTROLS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f‎‏‪-‮⁦-⁩﻿]")
_PREVIEW_META = ("+++", "---", "diff ", "index ", "new file", "deleted file", "similarity", "rename ", "old mode", "new mode")


def _preview_lines(head: bytes, size: int) -> dict[str, Any]:
    """Format digest-verified patch bytes as sanitized text lines, or report why no text is shown."""
    truncated = size > len(head)
    if b"\0" in head:
        return {"binary": True, "truncated": truncated, "lines": []}
    try:
        text = codecs.getincrementaldecoder("utf-8")("strict").decode(head, final=not truncated)
    except UnicodeDecodeError:
        return {"binary": True, "truncated": truncated, "lines": []}
    if truncated:
        text = text[: text.rfind("\n") + 1]
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if any(line == "GIT binary patch" or (line.startswith("Binary files ") and line.endswith(" differ"))
           for line in text.split("\n")):
        return {"binary": True, "truncated": truncated, "lines": []}
    clean = redact_secrets(text)
    raw_lines = clean.removesuffix("\n").split("\n") if clean else []
    truncated = truncated or len(raw_lines) > PREVIEW_LINES
    lines = []
    for raw in raw_lines[:PREVIEW_LINES]:
        if raw.startswith("@@"):
            kind = "hunk"
        elif raw.startswith(_PREVIEW_META):
            kind = "meta"
        elif raw.startswith("+"):
            kind = "add"
        elif raw.startswith("-"):
            kind = "del"
        else:
            kind = "ctx"
        shown = _PREVIEW_CONTROLS.sub("�", raw.replace("\t", "    "))
        entry: dict[str, Any] = {"kind": kind, "text": shown[:PREVIEW_LINE_CHARS]}
        if len(shown) > PREVIEW_LINE_CHARS:
            entry["clipped"] = True
        lines.append(entry)
    return {"binary": False, "truncated": truncated, "lines": lines}


def _delivery_applied(engine: OksokoEngine, project: ProjectRecord, item: dict[str, Any]) -> bool:
    """Whether an application receipt covers this manifest, matching the store's replay check."""
    events = engine.store.list_events(project_id=project.project_id, event_type="deliverable.applied",
                                      task_id=item["task_id"], limit=20)
    for event in events:
        payload = event["payload"]
        previous = payload.get("manifest_sha256") if isinstance(payload, dict) else None
        if previous is None or previous == item["manifest_sha256"]:
            return True
    return False


class PanelJobs:
    """Bounded FIFO lanes for submissions that have yet to enter the engine.

    Read-only jobs and write jobs wait in separate lanes, so a long write job never holds up a short read.
    """

    def __init__(self, engine: OksokoEngine) -> None:
        self.engine = engine
        self.waiting: deque[Submission] = deque()
        self.write_waiting: deque[Submission] = deque()
        self.active: Submission | None = None
        self.write_active: Submission | None = None
        self.failures: deque[tuple[str, dict[str, Any], str]] = deque(maxlen=RECENT_LIMIT)
        self.changed = threading.Condition()
        self.quota_refresh = threading.Lock()
        self.closing = False
        self.worker = threading.Thread(target=self._work, name="oksoko-web-jobs")
        self.write_worker = threading.Thread(target=self._work, args=(True,), name="oksoko-web-writes")
        self.worker.start()
        self.write_worker.start()

    def submit(self, project: ProjectRecord, prompt: str, provider: str | None = None,
               scope: str = PermissionScope.READ_ONLY.value) -> str:
        job = Submission(f"web-{uuid.uuid4().hex}", project.project_id, prompt, provider, scope)
        with self.changed:
            lane = self.write_waiting if job.writes else self.waiting
            if self.closing or len(lane) >= MAX_WAITING:
                raise RequestError(503, "error.queue_full")
            lane.append(job)
            self.changed.notify_all()
            return job.key

    def stop_accepting(self) -> None:
        with self.changed:
            self.closing = True
            self.waiting.clear()
            self.write_waiting.clear()
            self.changed.notify_all()

    def join(self) -> None:
        self.worker.join()
        self.write_worker.join()

    def _dispatch(self, job: Submission) -> str | None:
        try:
            project = self.engine.store.get_project(job.project_id)
            if project is None:
                return "error.project_removed"
            if job.writes:
                self.engine.run_managed_task(
                    project_path=Path(project.canonical_path), prompt=WRITE_COORDINATOR_PROMPT,
                    expected_project_id=job.project_id,
                    director_provider=job.provider,
                    permission_scope=PermissionScope.WORKSPACE_WRITE,
                    subtasks=[SubtaskSpec(
                        description=job.prompt + WRITE_WORKER_NOTE,
                        permission_scope=PermissionScope.WORKSPACE_WRITE, timeout_seconds=WRITE_TIMEOUT,
                    )],
                    timeout_seconds=WRITE_TIMEOUT, idempotency_key=job.key,
                    allow_paid_api_fallback=False,
                )
                return None
            self.engine.run_managed_task(
                project_path=Path(project.canonical_path), prompt=job.prompt,
                expected_project_id=job.project_id,
                director_provider=job.provider,
                mode=Mode.SOLO, permission_scope=PermissionScope.READ_ONLY,
                timeout_seconds=ATTEMPT_TIMEOUT, idempotency_key=job.key,
                allow_paid_api_fallback=False,
            )
        except LeaseConflictError:
            return "error.project_busy"
        except ProviderAdmissionDenied as exc:
            return PROVIDER_REFUSAL_KEYS.get(exc.reason, "error.project_policy")
        except QuotaAdmissionDenied:
            return "error.project_quota_denied"
        except BillingAdmissionDenied as exc:
            return "error.project_paid_session" if exc.reason == "paid_session" else "error.project_billing_unverified"
        except WorkerUnavailable:
            return "error.project_no_eligible_provider"
        except PolicyViolationError:
            return "error.project_policy"
        except Exception:
            return "error.project_failed"
        return None

    def _work(self, writes: bool = False) -> None:
        lane = self.write_waiting if writes else self.waiting
        attribute = "write_active" if writes else "active"
        while True:
            with self.changed:
                self.changed.wait_for(lambda: self.closing or lane)
                if self.closing:
                    return
                job = lane.popleft()
                setattr(self, attribute, job)
            error = self._dispatch(job)
            with self.changed:
                if error:
                    failure = self._submission_payload(job, "failed")
                    failure.update(requested_provider=_text(job.provider) or None, updated_at=utc_now_iso())
                    self.failures.appendleft((job.project_id, failure, error))
                setattr(self, attribute, None)
                self.changed.notify_all()

    @staticmethod
    def _submission_payload(job: Submission, status: str) -> dict[str, Any]:
        return {"id": job.key, "title": _text(job.prompt), "status": status, "error": "", "scope": job.scope}

    def state(self, project: ProjectRecord, *, expert: bool = False, lang: str = DEFAULT_LANGUAGE) -> dict[str, Any]:
        with self.changed:
            submissions = [self._submission_payload(job, "starting") for job in (self.active, self.write_active)
                           if job and job.project_id == project.project_id]
            submissions.extend(self._submission_payload(job, "queued") for job in (*self.waiting, *self.write_waiting)
                               if job.project_id == project.project_id)
            failures = [(job, error) for project_id, job, error in self.failures if project_id == project.project_id]

        store = self.engine.store
        open_tasks = store.list_tasks(project_id=project.project_id, statuses=OPEN_STATUSES, limit=RECENT_LIMIT)
        recent = store.list_tasks(project_id=project.project_id, limit=RECENT_LIMIT)
        tasks = {task.task_id: task for task in (*open_tasks, *recent)}
        admitted = {task.idempotency_key for task in tasks.values()}
        jobs = [job for job in submissions if job["id"] not in admitted]
        finished = []
        for task in tasks.values():
            job = _task_payload(task)
            if task.mode == Mode.TEAM and task.parent_task_id is None:
                job["who_did_the_work"] = team_work_summary(store, task)
            (jobs if task.status in OPEN_STATUSES else finished).append(job)
        finished.extend({**job, "error": translate(lang, error)} for job, error in failures
                        if job["id"] not in admitted)
        jobs.extend(sorted(finished, key=lambda job: job["updated_at"], reverse=True))

        if expert:
            for job in jobs:
                if job["id"] in tasks:
                    attempts = store.list_attempts(job["id"])
                    if attempts:
                        job["model"] = _text(attempts[-1]["model"])
                        job["effort"] = _text(attempts[-1]["effort"])
        return {"jobs": jobs, **self.quota_state(project, expert=expert)}

    def quota_state(
        self, project: ProjectRecord | None = None, *, refresh: bool = False, expert: bool = False,
    ) -> dict[str, Any]:
        providers = _project_providers(project) if project else work_providers(self.engine)
        if refresh:
            if not self.quota_refresh.acquire(blocking=False):
                raise RequestError(409, "error.quota_busy")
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
        result = {"quotas": quotas, "clock_skew_suspected": skew}
        if expert:
            result["expert"] = self._expert_state(project, providers, snapshots, now)
        return result

    def _expert_state(
        self, project: ProjectRecord | None, providers: list[str],
        snapshots: dict[str, QuotaSnapshot], now: datetime,
    ) -> dict[str, Any]:
        engine = self.engine
        policy = RoutingPolicy(project.routing_policy if project else engine.config.routing_policy)
        enabled = engine._enabled_adapter_names()
        pools = engine._quota_pools_map()
        decision = engine._route(
            initial_selection=True, snapshots=snapshots, allowed_providers=providers,
            available_adapters=enabled, enabled_adapters=enabled,
            capabilities_map=engine._capabilities_map(), quota_pools=pools, policy=policy,
            project_reserves=project.quota_reserves if project else engine.config.quota_reserves,
            required_capabilities=engine._required_capabilities_for(
                Role.DIRECTOR, PermissionScope.READ_ONLY if project else PermissionScope.CHAT_ONLY,
            ),
        )
        pool_summaries = engine.router.summarize_quota_pools(
            providers=providers, snapshots=snapshots, quota_pools=pools,
            agent_families=engine._agent_families_map(), now=now,
        )
        windows_by_pool: dict[str, list[dict[str, Any]]] = {name: [] for name in pool_summaries}
        for name, snapshot in snapshots.items():
            if not snapshot.is_fresh(now):
                continue
            groups = snapshot.model_pools or {pools.get(name) or snapshot.effective_quota_pool: snapshot.windows}
            for pool, windows in groups.items():
                entries = windows_by_pool.setdefault(pool, [])
                for window in windows:
                    entry = {"name": _text(window.name), "remaining_pct": window.remaining_pct,
                             "reset_at": window.reset_at}
                    if entry not in entries:
                        entries.append(entry)
        return {
            "eligible_agents": [_text(item["provider"]) for item in decision.candidates if item["eligible"]],
            "routing_policy": policy.value,
            "codex_quota_conflict": any(pool.get("observation_conflict") for pool in pool_summaries.values()),
            "quota_pools": [{"name": _text(name), "windows": windows} for name, windows in windows_by_pool.items()],
        }


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON fields")
    return result


def _ui_preferences(
    conversations: ConversationService, update: tuple[str, str] | None = None,
) -> tuple[str, str]:
    with conversations._database() as connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS panel_ui_preferences (
                id INTEGER PRIMARY KEY CHECK (id = 1), lang TEXT NOT NULL, mode TEXT NOT NULL
            )"""
        )
        if update is not None:
            connection.execute(
                """INSERT INTO panel_ui_preferences (id, lang, mode) VALUES (1, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET lang = excluded.lang, mode = excluded.mode""", update,
            )
            return update
        row = connection.execute("SELECT lang, mode FROM panel_ui_preferences WHERE id = 1").fetchone()
    return (normalize_language(row["lang"]), normalize_ui_mode(row["mode"])) if row else (
        DEFAULT_LANGUAGE, DEFAULT_UI_MODE,
    )

class PanelServer(http.server.ThreadingHTTPServer):
    """Serve only the exact IPv4 loopback origin and cap concurrent handlers."""

    allow_reuse_address = False
    daemon_threads = False
    request_queue_size = 16

    def __init__(self, engine: OksokoEngine, *, port: int = 0, remote_origin: str | None = None) -> None:
        engine.require_control_context()
        if not 0 <= port <= 65535:
            raise ValueError("Web port must be between 0 and 65535")
        remote = validate_remote_origin(remote_origin) if remote_origin is not None else None
        self.token = secrets.token_hex(32)
        self.slots = threading.BoundedSemaphore(8)
        self.update_refresh = threading.Lock()
        super().__init__((LOOPBACK, port), _PanelHandler)
        self.host = LOOPBACK if self.server_port == 80 else f"{LOOPBACK}:{self.server_port}"
        self.origin = f"http://{self.host}"
        # The remote gateway origin is an opt-in addition: the socket stays on
        # loopback, so the private HTTPS reverse proxy must run on this host.
        self.remote_origin = remote[0] if remote else None
        self.remote_host = remote[1] if remote else None
        try:
            self.conversations = ConversationService(engine)
            try:
                self.work = WorkService(self.conversations)
            except ConversationError:
                self.work = None
            self.jobs = PanelJobs(engine)
            self.onboarding = OnboardingService(engine, self.work.folders if self.work is not None else None)
            self.setup_wizard = SetupWizard(self.onboarding)
            self.telegram_wizard = TelegramSetupWizard(engine.paths)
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
                jobs.join()


class _PanelHandler(http.server.BaseHTTPRequestHandler):
    server: PanelServer

    def setup(self) -> None:
        self.request.settimeout(3)
        super().setup()

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self._json(code, {"error": translate(self._requested_language(), "error.rejected")})

    def _requested_language(self) -> str:
        language = self.headers.get("Accept-Language") if hasattr(self, "headers") else None
        return normalize_language(language)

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
        # Without --remote-origin only the exact loopback host and origin are accepted.
        remote_host = getattr(self.server, "remote_host", None)
        remote_origin = getattr(self.server, "remote_origin", None)
        hosts = self.headers.get_all("Host") or []
        if (self.client_address[0] != LOOPBACK or len(hosts) != 1
                or hosts[0] not in (self.server.host, remote_host or self.server.host)):
            self.send_error(403)
            return False
        target = self.raw_requestline.split()[1]
        if (len(self.raw_requestline) > 512 or not target.startswith(b"/") or target.startswith(b"//")
                or self.headers.get_all("Transfer-Encoding")):
            self.send_error(400)
            return False
        origins = self.headers.get_all("Origin") or []
        if self.command == "POST" and (
            len(origins) != 1 or origins[0] not in (self.server.origin, remote_origin or self.server.origin)
        ):
            self._json(403, {"error": translate(self._requested_language(), "error.origin")})
            return False
        return True

    def _authenticate(self) -> None:
        values = self.headers.get_all("Authorization", [])
        expected = f"Bearer {self.server.token}"
        if (len(values) != 1 or len(values[0]) != len(expected) or not values[0].isascii()
                or not hmac.compare_digest(values[0], expected)):
            raise RequestError(401, "error.access_required")

    def _project(self, project_id: str) -> ProjectRecord:
        if not PROJECT_ID.fullmatch(project_id):
            raise RequestError(400, "error.invalid_project")
        project = self.server.jobs.engine.store.get_project(project_id)
        if project is None or is_conversation_project(project.canonical_path, self.server.jobs.engine.paths):
            raise RequestError(404, "error.project_removed")
        return project

    def _deliverables_api(self, project: ProjectRecord, task_id: str | None) -> dict[str, Any]:
        engine = self.server.jobs.engine
        project_path = Path(project.canonical_path)
        try:
            if task_id is None:
                items = engine.list_deliverables(
                    project_path, expected_project_id=project.project_id, include_manifest=True,
                )
                deliverables = [_deliverable_payload(item) for item in items]
                for item in deliverables:
                    if item["verified"]:
                        item["applied"] = _delivery_applied(engine, project, item)
                return {"project_id": project.project_id, "deliverables": deliverables}
            item = engine.inspect_deliverable(project_path, task_id, expected_project_id=project.project_id)
        except (StoreError, PolicyViolationError) as exc:
            raise RequestError(404, "error.deliverable_missing") from exc
        except (GitError, OSError, ValueError) as exc:
            raise RequestError(409, "error.deliverable_unverified") from exc
        payload = _deliverable_payload(item)
        if payload["verified"]:
            payload["applied"] = _delivery_applied(engine, project, payload)
        return {"project_id": project.project_id, **payload}

    def _preview_delivery(self, project: ProjectRecord, task_id: str) -> dict[str, Any]:
        engine = self.server.jobs.engine
        try:
            item = engine.read_deliverable_patch(
                Path(project.canonical_path), task_id, limit=PREVIEW_BYTES, expected_project_id=project.project_id,
            )
        except (StoreError, PolicyViolationError) as exc:
            raise RequestError(404, "error.deliverable_missing") from exc
        except (GitError, OSError, ValueError) as exc:
            raise RequestError(409, "error.deliverable_unverified") from exc
        return {
            "project_id": item["project_id"], "task_id": _text(item["task_id"]),
            "manifest_sha256": item["manifest_sha256"], "patch_sha256": item["patch_sha256"],
            "size_bytes": item["size_bytes"], "limit_bytes": PREVIEW_BYTES, "limit_lines": PREVIEW_LINES,
            **_preview_lines(item["head"], item["size_bytes"]),
        }

    def _apply_delivery(self, project: ProjectRecord, task_id: str) -> dict[str, Any]:
        data = self._read_json()
        digest = data.get("manifest_sha256")
        if (data.keys() != {"confirm", "manifest_sha256"} or data.get("confirm") is not True
                or not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None):
            raise RequestError(400, "error.deliverable_confirmation")
        engine = self.server.jobs.engine
        task = engine.store.get_task(task_id)
        if task is not None and task.project_id != project.project_id:
            raise RequestError(404, "error.deliverable_missing")
        try:
            return engine.apply_deliverable(
                Path(project.canonical_path), task_id, confirm=True, expected_manifest_sha256=digest,
                expected_project_id=project.project_id,
            )
        except (LeaseConflictError, PolicyViolationError, GitError, OSError, ValueError) as exc:
            raise RequestError(409, "error.deliverable_unverified") from exc
        except StoreError as exc:
            raise RequestError(404, "error.deliverable_missing") from exc

    def _read_json(self, limit: int = MAX_BODY) -> dict[str, Any]:
        if self.headers.get_all("Content-Type") != ["application/json"]:
            raise RequestError(415, "error.content_type")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
            raise RequestError(400, "error.length")
        length = int(lengths[0])
        if length > limit:
            raise RequestError(413, "error.body_size")
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Incomplete body")
            data = json.loads(body.decode("utf-8"), object_pairs_hook=_json_object)
        except (ValueError, RecursionError, TimeoutError):
            raise RequestError(400, "error.json") from None
        if not isinstance(data, dict):
            raise RequestError(400, "error.object")
        return data

    def _read_submission(self) -> tuple[ProjectRecord, str, str | None, str]:
        data = self._read_json()
        if (not {"project_id", "prompt"} <= data.keys() <= {"project_id", "prompt", "provider", "scope"}
                or not all(isinstance(value, str) for value in data.values())
                or data.get("scope", SUBMISSION_SCOPES[0]) not in SUBMISSION_SCOPES):
            raise RequestError(400, "error.submission")
        prompt = data["prompt"]
        if (len(prompt) > MAX_PROMPT or not parse_mode_prefix(prompt, explicit_mode=Mode.SOLO)[1]
                or any((ord(char) < 32 and char not in "\t\r\n") or ord(char) == 127
                       or 0xD800 <= ord(char) <= 0xDFFF for char in prompt)):
            raise RequestError(400, "error.prompt_length", limit=MAX_PROMPT)
        if self.server.token in prompt:
            raise RequestError(400, "error.key_in_prompt")
        project = self._project(data["project_id"])
        provider = data.get("provider")
        if provider is not None and provider not in project.allowed_providers:
            raise RequestError(400, "error.provider_not_allowed")
        return project, prompt.strip(), provider, data.get("scope", SUBMISSION_SCOPES[0])

    def _chat_api(self) -> tuple[int, dict[str, Any]]:
        service = self.server.conversations
        if self.path == "/api/chat/status" and self.command == "GET":
            return 200, service.status()
        path, separator, query = self.path.partition("?")
        match = CHAT_PATH.fullmatch(path)
        workspace_id = None
        if separator:
            if self.command != "GET" or (path != "/api/chats" and (match is None or match[2])):
                raise RequestError(400, "error.workspace_read")
            try:
                search = parse_qs(query, keep_blank_values=True, strict_parsing=True, errors="strict")
            except ValueError:
                raise RequestError(400, "error.workspace_selection") from None
            if search.keys() != {"workspace_id"} or len(search["workspace_id"]) != 1:
                raise RequestError(400, "error.workspace_one")
            workspace_id = search["workspace_id"][0]
        if path == "/api/chats":
            if self.command == "GET":
                return 200, {"chats": service.list_chats(workspace_id=workspace_id)}
            data = self._read_json()
            if data and (data.keys() != {"workspace_id"} or not isinstance(data["workspace_id"], str)):
                raise RequestError(400, "error.workspace_optional")
            return 201, {"chat": service.create_chat(workspace_id=data.get("workspace_id"))}

        if match is None:
            raise RequestError(404, "error.chat_missing")
        chat_id, action = match.groups()
        if self.command == "GET" and not action:
            return 200, {"chat": service.get_chat(chat_id, workspace_id=workspace_id)}
        if self.command == "POST" and action == "/messages":
            data = self._read_json()
            if data.keys() != {"text", "request_id"} or not all(isinstance(value, str) for value in data.values()):
                raise RequestError(400, "error.message_request")
            if self.server.token in data["text"]:
                raise RequestError(400, "error.key_in_message")
            return 200, {"chat": service.send(chat_id, data["text"], data["request_id"])}
        if self.command == "POST" and action == "/work":
            return self._submit_work(chat_id)
        raise RequestError(405, "error.method")

    def _submit_work(self, chat_id: str | None) -> tuple[int, dict[str, Any]]:
        if self.server.work is None:
            raise RequestError(503, "error.work_history")
        data = self._read_json(MAX_WORK_BODY_BYTES)
        if self.server.token in json.dumps(data):
            raise RequestError(400, "error.key_in_work")
        return 202, {"job": self.server.work.submit(chat_id, data)}

    def _work_api(self) -> tuple[int, dict[str, Any]]:
        service = self.server.work
        if service is None:
            raise RequestError(503, "error.work_history")
        target = urlsplit(self.path)
        if target.path == "/api/work/folders" and self.command == "GET":
            search = parse_qs(target.query, keep_blank_values=True)
            parents = search.get("parent", [""])
            if search.keys() - {"parent"} or len(parents) != 1:
                raise RequestError(400, "error.folder_address")
            try:
                return 200, service.folders.list(parents[0])
            except FolderError as exc:
                raise ConversationError(400, str(exc)) from None
        if self.path == "/api/work":
            if self.command == "GET":
                return 200, {"jobs": service.list()}
            return self._submit_work(None)
        include = target.query.removeprefix("include=")
        attribution = (self.command == "GET" and include in {"attribution", "who_did_the_work"}
                       and target.query == "include=" + include)
        match = WORK_PATH.fullmatch(target.path if attribution else self.path)
        if match is None or (attribution and match[2] is not None):
            raise RequestError(404, "error.job_missing")
        key, action = match.groups()
        if self.command == "GET" and action is None:
            if attribution:
                job = service.get(key, include_attribution=include == "attribution")
                return 200, {include: job[include]}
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
            raise RequestError(400, "error.job_action")
        raise RequestError(405, "error.method")

    def _ui_api(self, path: str) -> dict[str, Any]:
        _, separator, query = self.path.partition("?")
        if path == "/api/ui/preferences" and not separator:
            update = None
            if self.command == "POST":
                data = self._read_json()
                if data.keys() != {"lang", "mode"}:
                    raise RequestError(400, "error.invalid_preferences")
                if data["lang"] not in LANGUAGES:
                    raise RequestError(400, "error.invalid_language")
                if data["mode"] not in UI_MODES:
                    raise RequestError(400, "error.invalid_mode")
                update = (data["lang"], data["mode"])
            lang, mode = _ui_preferences(self.server.conversations, update)
            return {"lang": lang, "mode": mode, "catalog": get_catalog(lang)}
        if path == "/api/ui/catalog" and self.command == "GET":
            if separator:
                search = parse_qs(query, keep_blank_values=True)
                if search.keys() != {"lang"} or len(search["lang"]) != 1 or search["lang"][0] not in LANGUAGES:
                    raise RequestError(400, "error.invalid_language")
                lang = search["lang"][0]
            else:
                lang, _ = _ui_preferences(self.server.conversations)
            return {"lang": lang, "catalog": get_catalog(lang)}
        raise RequestError(405, "error.method")

    def _onboarding_api(self, path: str) -> tuple[int, dict[str, Any]]:
        if self.path != path:
            raise RequestError(400, "error.onboarding_request")
        service = self.server.onboarding
        if path == "/api/onboarding/status" and self.command == "GET":
            return 200, service.status()
        if path == "/api/onboarding/verify" and self.command == "POST":
            data = self._read_json()
            if self.server.token in json.dumps(data):
                raise RequestError(400, "error.onboarding_request")
            return 200, service.verify(data)
        if path == "/api/onboarding/plan" and self.command == "POST":
            return 200, {"plan": service.plan(self._read_json())}
        if path == "/api/onboarding/complete" and self.command == "POST":
            data = self._read_json()
            if self.server.token in json.dumps(data):
                raise RequestError(400, "error.onboarding_request")
            return 200, {"result": service.complete(data)}
        raise RequestError(405, "error.method")

    def _ollama_models_api(self) -> dict[str, Any]:
        if self.command != "GET":
            raise RequestError(405, "error.method")
        _, separator, query = self.path.partition("?")
        provider = None
        if separator:
            try:
                search = parse_qs(query, keep_blank_values=True, strict_parsing=True)
            except ValueError:
                raise RequestError(400, "error.setup_request") from None
            if search.keys() != {"provider"} or len(search["provider"]) != 1:
                raise RequestError(400, "error.setup_request")
            provider = search["provider"][0]
        engine = self.server.jobs.engine
        configs = engine.config.local_adapter_configs()
        if provider is not None and (provider not in configs or not engine.registry.is_local_openai(provider)):
            raise RequestError(400, "error.provider_not_allowed")
        settings = configs.get(provider, {})
        base_url = settings.get("base_url", DEFAULT_OLLAMA_URL)
        try:
            origin = ollama_origin(base_url)
            models = discover_ollama_models(base_url, max_model_memory_gb=settings.get("max_model_memory_gb"))
        except OllamaDiscoveryError:
            raise RequestError(503, "setup.ollama_unavailable") from None
        models_by_name = {model.name: model for model in models}
        providers_by_model: dict[str, list[str]] = {}
        for name, config in configs.items():
            model_name = config["model"]
            model = models_by_name.get(model_name)
            if model is None and ":" not in model_name.rsplit("/", 1)[-1]:
                model = models_by_name.get(model_name + ":latest")
            if model is None or not engine.registry.is_local_openai(name) or _text(name) != name:
                continue
            budget = config.get("max_model_memory_gb")
            if (budget is not None and model.estimated_memory_gb is not None
                    and model.estimated_memory_gb > budget):
                continue
            try:
                if ollama_origin(config["base_url"]) != origin:
                    continue
            except OllamaDiscoveryError:
                continue
            providers_by_model.setdefault(model.name, []).append(name)
        return {"models": [
            {**asdict(model), "providers": providers_by_model.get(model.name, [])}
            for model in models if _text(model.name, 256) == model.name
        ]}

    def _setup_api(self, path: str, lang: str) -> tuple[int, dict[str, Any]]:
        if path == OLLAMA_MODELS_PATH:
            return 200, self._ollama_models_api()
        if self.path != path:
            raise RequestError(400, "error.setup_request")
        setup, telegram = self.server.setup_wizard, self.server.telegram_wizard
        if self.command == "GET":
            if path == "/api/setup/status":
                return 200, setup.status()
            if path == "/api/setup/telegram/status":
                return 200, {**telegram.status(), "notice": translate(lang, "setup.telegram_notice")}
        elif self.command == "POST" and not path.endswith("/status"):
            engine = self.server.jobs.engine
            if engine.store._read_only and path in {"/api/setup/workspace", "/api/setup/telegram/save"}:
                raise RequestError(403, "error.setup_read_only")
            data = self._read_json()
            if self.server.token in json.dumps(data):
                raise RequestError(400, "error.setup_request")
            if path == "/api/setup/providers":
                return 200, setup.verify_providers(data)
            if path == "/api/setup/workspace":
                workspace = setup.create_workspace(data)
                return (201 if workspace["created"] else 200), {"workspace": workspace}
            if path == "/api/setup/telegram/save":
                engine.require_control_context()
                payload = telegram.save(data)
            else:
                payload = telegram.check(data)
            return 200, {**payload, "notice": translate(lang, "setup.telegram_notice")}
        raise RequestError(405, "error.method")

    def _update_api(self) -> dict[str, Any]:
        if self.command != "GET":
            raise RequestError(405, "error.method")
        if self.path not in {"/api/update", "/api/update?refresh=1"}:
            raise RequestError(400, "error.update_request")

        from oksoko.updates import get_update_status

        paths = self.server.jobs.engine.paths
        # Each browser session initiates one refresh. Concurrent sessions share
        # the updater's cache and at most one Panel handler waits on a refresh.
        if self.path.endswith("?refresh=1") and self.server.update_refresh.acquire(blocking=False):
            try:
                return get_update_status(paths, refresh=True)
            finally:
                self.server.update_refresh.release()
        return get_update_status(paths)

    def _present_jobs(self, payload: dict[str, Any], lang: str) -> None:
        jobs = payload.get("jobs", [])
        if "job" in payload:
            jobs = [payload["job"]]
        for job in jobs:
            error = job.get("error")
            if error:
                job["error"] = translate_service_text(lang, error)
            for field in ("steps", "verification"):
                for item in job.get(field, []):
                    item["label"] = translate_service_text(lang, item["label"])

    def _api(self) -> None:
        lang = self._requested_language()
        try:
            self._authenticate()
            path = self.path.partition("?")[0]
            if path == "/api/update":
                self._json(200, self._update_api())
                return
            if apply := DELIVERABLE_APPLY_PATH.fullmatch(path):
                if self.command != "POST":
                    raise RequestError(405, "error.method")
                project = self._project(unquote(apply[1]))
                self._json(200, self._apply_delivery(project, unquote(apply[2])))
                return
            if preview := DELIVERABLE_PREVIEW_PATH.fullmatch(path):
                if self.command != "GET":
                    raise RequestError(405, "error.method")
                project = self._project(unquote(preview[1]))
                self._json(200, self._preview_delivery(project, unquote(preview[2])))
                return
            if delivery := DELIVERABLES_PATH.fullmatch(path):
                if self.command != "GET":
                    raise RequestError(405, "error.method")
                project = self._project(unquote(delivery[1]))
                task_id = unquote(delivery[2]) if delivery[2] is not None else None
                self._json(200, self._deliverables_api(project, task_id))
                return
            if self.command == "GET" and (trace := TRACE_PATH.fullmatch(path)):
                project = self._project(unquote(trace[1]))
                timeline = self.server.jobs.engine.get_task_timeline(project.project_id, unquote(trace[2]))
                self._json(200, timeline)
                return
            mode = self.headers.get("X-Oksoko-UI-Mode")
            if path not in {"/api/ui/preferences", "/api/ui/catalog"} and (
                self.headers.get("Accept-Language") not in LANGUAGES or mode not in UI_MODES
            ):
                # Preferences are presentation only. An unavailable history
                # database must not prevent an unrelated project operation.
                try:
                    saved_lang, saved_mode = _ui_preferences(self.server.conversations)
                except ConversationError:
                    saved_lang, saved_mode = DEFAULT_LANGUAGE, DEFAULT_UI_MODE
                if self.headers.get("Accept-Language") not in LANGUAGES:
                    lang = saved_lang
                if mode not in UI_MODES:
                    mode = saved_mode
            expert = normalize_ui_mode(mode) == "expert"
            if path in {"/api/ui/preferences", "/api/ui/catalog"}:
                status, payload = 200, self._ui_api(path)
            elif path in ONBOARDING_PATHS:
                status, payload = self._onboarding_api(path)
            elif path in SETUP_PATHS:
                status, payload = self._setup_api(path, lang)
            elif self.path == "/api/chat/status" or path == "/api/chats" or path.startswith("/api/chats/"):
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
                            raise RequestError(400, "error.quota_project")
                        project = self._project(data["project_id"])
                status, payload = 200, self.server.jobs.quota_state(project, refresh=refresh, expert=expert)
            elif self.command == "POST" and self.path == "/api/jobs":
                project, prompt, provider, scope = self._read_submission()
                key = self.server.jobs.submit(project, prompt, provider, scope)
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
                status, payload = 200, self.server.jobs.state(project, expert=expert, lang=lang)
            else:
                raise RequestError(404, "error.page_missing")
            self._present_jobs(payload, lang)
        except (OnboardingError, SetupError) as exc:
            status, payload = exc.status, {"error": translate(lang, str(exc))}
        except OnboardingFolderError as exc:
            status, payload = 400, {"error": translate_service_text(lang, str(exc))}
        except ConversationError as exc:
            status, payload = exc.status, {"error": translate_service_text(lang, str(exc)), "retryable": exc.retryable}
        except RequestError as exc:
            status, payload = exc.status, {"error": translate(lang, str(exc), **exc.values)}
        except TaskTimelineNotFoundError:
            status, payload = 404, {"error": translate(lang, "error.job_missing")}
        except Exception:
            status, payload = 500, {"error": translate(lang, "error.local_state")}
        self._json(status, payload)

    def do_GET(self) -> None:
        if self.path == "/oksoko-symbol.png":
            self._send(200, LOGO_PATH.read_bytes(), "image/png")
            return
        asset = BROWSER_I18N if self.path == "/panel-i18n.js" else CHAT_ASSETS.get(self.path)
        if asset is None and self.path != "/":
            asset = PANEL_ASSETS.get("/" if self.path == "/projects" else self.path)
        if asset is None:
            self._api()
        else:
            self._send(200, *asset)

    def do_POST(self) -> None:
        self._api()


def serve_panel(
    engine: OksokoEngine, port: int, *, open_browser: bool = False, remote_origin: str | None = None,
) -> int:
    with tempfile.TemporaryDirectory(prefix="oksoko-web-") as directory:
        with PanelServer(engine, port=port, remote_origin=remote_origin) as server:
            key_path = Path(directory) / "access-key"
            with open(key_path, "x", encoding="ascii", opener=_private_file) as key_file:
                key_file.write(server.token + "\n")
            print(f"Oksoko panel: {server.origin}", flush=True)
            if server.remote_origin:
                print(f"Private gateway origin allowed: {server.remote_origin} "
                      f"(proxy it to {server.origin}; the access key is still required)", flush=True)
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
