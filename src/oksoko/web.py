"""Authenticated loopback browser panel for the local Oksoko operator."""

from __future__ import annotations

import codecs
import hashlib
import hmac
import html
import http.client
import http.server
import ipaddress
import json
import math
import os
import re
import secrets
import sqlite3
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from collections import Counter, deque
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from oksoko.client_evidence import client_action_detail
from oksoko.adapters.base import curated_prelaunch_diagnostic
from oksoko.adapters.local_openai import (
    DEFAULT_OLLAMA_URL, OllamaDiscoveryError, discover_ollama_models, ollama_origin,
)
from oksoko.adapters.openai_compat import OpenAICompatLocalAdapter
from oksoko.adapters.opencode import OpenCodeAdapter
from oksoko.adapters.registry import API_ADAPTERS, api_adapter_settings
from oksoko.auth_flow import AuthFlowError, AuthFlowService, FLOW_ID, acknowledge_profile_billing, create_clean_profile
from oksoko.auth_profiles import PROFILE_NAME_RE
from oksoko.chat_ui import CHAT_ASSETS
from oksoko.claude_statusline import SOURCE as CLAUDE_STATUSLINE_SOURCE, read_last_reading
from oksoko.billing import BillingEvidence
from oksoko.config import GlobalConfig, load_global_config, resolve_paths, set_billing_ack, update_global_config
from oksoko.connector_github import GitHubConnector
from oksoko.connector_scoped_api import CustomAPIConnector
from oksoko.connectors import ConnectorError, ConnectorRegistry, real_connectors
from oksoko.conversation import PROJECT_ID, ConversationError, ConversationService, is_conversation_project
from oksoko.core import (
    BillingAdmissionDenied, OksokoEngine, PolicyViolationError, ProviderAdmissionDenied, QuotaAdmissionDenied, SubtaskSpec,
    WorkerUnavailable, parse_mode_prefix,
)
from oksoko.demo import DEMO_STREAM, DemoError, demo_error, run_demo
from oksoko.git_utils import GitError, inspect_git
from oksoko.media_pipeline import MediaExtractor, MediaLimits, MediaPipelineError, discover_media_tools
from oksoko.memory import MemoryConflictError
from oksoko.memory_layers import MEMORY_LAYERS, redact_memory_entries, redact_memory_value
from oksoko.models import (
    Mode, PermissionScope, ProjectRecord, QuotaSnapshot, Role, RoutingPolicy, TaskPriority, TaskRecord, TaskStatus,
    utc_now_iso,
)
from oksoko.observability import TaskTimelineNotFoundError, redacted_journal_event
from oksoko.opencode_models import OpenCodeModelHistory, validate_model_pin
from oksoko.onboarding import OnboardingError, OnboardingFolderError, OnboardingService
from oksoko.panel_campaign_routes import campaign_action, list_campaigns, show_campaign
from oksoko.panel_council_routes import decide_finding, list_councils, show_council
from oksoko.panel_receipt_routes import MAX_RECEIPT_BODY, summarize_receipt
from oksoko.panel_route_support import PROJECT_ROUTE_PATH, PanelRouteError, project_roots, scrub, segments
from oksoko.panel_i18n import (
    BROWSER_I18N, DEFAULT_LANGUAGE, DEFAULT_UI_MODE, LANGUAGES, UI_MODES, get_catalog,
    normalize_language, normalize_ui_mode, translate, translate_service_text, translate_telegram_service,
)
from oksoko.platform import UnsafePathError, find_executable_on_path, get_platform
from oksoko.quota import quota_pool_aliases
from oksoko.security import SecurityError, redact_data, redact_secrets, sanitize_persisted_text, validate_option_operand
from oksoko.provider_install import INSTALL_PAGES, ProviderInstaller
from oksoko.setup_wizard import BOT_TOKEN, SetupError, SetupWizard, TelegramSetupWizard
from oksoko.store import (
    ANY_DIRECTORY, LeaseConflictError, ProjectDirectoryChangedError, StoreError, safe_error_detail,
)
from oksoko.telegram_miniapp import summarize_quota_snapshots
from oksoko.telegram_pairing import TelegramPairingManager, TelegramServiceController
from oksoko.ui.assets import load_asset, render_index_html
from oksoko.web_ui import PANEL_ASSETS
from oksoko.work import MAX_WORK_BODY_BYTES, WorkService, effort_evidence, team_work_summary
from oksoko.work_execution import work_providers
from oksoko.work_folders import FolderError

LOOPBACK = "127.0.0.1"
MACOS_PANEL_LABEL = "io.oksoko.panel"
MACOS_PANEL_PORT = 8765
LINUX_PANEL_UNIT = "oksoko-panel.service"
LINUX_PANEL_PORT = 8765
MAX_BODY = 16_384
MAX_PROMPT = 2_000
MAX_WAITING = 8
WORK_START_RETRY_SECONDS = 3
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
TASK_CONTROL_PATH = re.compile(r"/api/projects/([^/]+)/tasks/([^/]+)/(cancel|resume)")
PROJECT_OP_PATH = re.compile(r"/api/projects/([^/]+)/(settings|pause|route-explain|guardian|handover|deliverables/compare)")
TASK_OP_PATH = re.compile(r"/api/projects/([^/]+)/tasks/([^/]+)/(reports|rerun)")
ARTIFACT_PATH = re.compile(r"/api/projects/([^/]+)/artifacts(?:/([^/]+))?")
MEDIA_EXTRACT_PATH = re.compile(r"/api/projects/([^/]+)/media/extract")
MEDIA_ACTIONS = {
    "office_text": ("extract_office_text", "text"),
    "pdf_text": ("extract_pdf_text", "text"),
    "image_info": ("inspect_image", "metadata"),
    "media_info": ("probe_media", "metadata"),
}
CONNECTOR_REQUEST = {"project_id": str, "connector": str, "action": str}
FLEET_PATH = re.compile(r"/api/fleets(?:/([^/]+)(/preview)?)?")
UPDATE_APPLY_PATH = "/api/update/apply"
SIGNIN_PATH = "/api/agents/signin"
SIGNIN_FLOW_PATH = re.compile(r"/api/agents/signin/([^/]+)(/code)?")
AGENT_TOGGLE_PATH = re.compile(r"/api/agents/([^/]+)/toggle")
AGENT_INSTALL_PATH = re.compile(r"/api/agents/(" + "|".join(map(re.escape, INSTALL_PAGES)) + r")/install")
AGENT_PROFILE_PATH = re.compile(r"/api/agents/profiles/([^/]+)")
ADAPTER_CONFIG_PATH = "/api/agents/adapter-config"
DOCTOR_PATH = "/api/system/doctor"
OLLAMA_ADAPTER = "local-ollama"
RUNTIME_SETTINGS_PATH = "/api/settings/runtime"
DEMO_PATH = "/api/demo/try"
ADAPTER_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
RUNTIME_SETTINGS_BOOL_KEYS = frozenset({
    "auto_failover",
    "auto_resume_default",
    "cross_account_failover",
    "route_named_accounts",
})
RUNTIME_SETTINGS_KEYS = frozenset({
    *RUNTIME_SETTINGS_BOOL_KEYS,
    "hard_quota_threshold_pct",
    "disabled_adapters",
    "quota_reserves",
    "default_timeout_seconds",
    "max_parallel_workers",
    "max_parallel_workers_per_pool",
    "max_retries",
    "agy_model",
    "proactive_warn_pct",
    "proactive_handover_pct",
    "routing_policy",
})
VALID_ROUTING_POLICIES = frozenset(policy.value for policy in RoutingPolicy)
ACCESS_PATHS = {"/api/access/pair-code", "/api/access/pair", "/api/auth/session", "/api/auth/logout"}
SESSION_COOKIE = "oksoko_session"
SESSION_TTL = 7 * 24 * 60 * 60
PAIR_TTL = 300
PAIR_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
PAIR_CODE = re.compile(rf"[{PAIR_ALPHABET}]{{4}}-?[{PAIR_ALPHABET}]{{4}}")
DELIVERABLES_PATH = re.compile(r"/api/projects/([^/]+)/deliverables(?:/([^/]+))?")
DELIVERABLE_PREVIEW_PATH = re.compile(r"/api/projects/([^/]+)/deliverables/([^/]+)/preview")
DELIVERABLE_INCLUDE_PREVIEW_PATH = re.compile(r"/api/projects/([^/]+)/deliverables/([^/]+)/include-preview")
DELIVERABLE_APPLY_PATH = re.compile(r"/api/projects/([^/]+)/deliverables/([^/]+)/apply")
DELIVERABLE_DISCARD_PATH = re.compile(r"/api/projects/([^/]+)/deliverables/([^/]+)/discard")
LOGO_PATH = Path(__file__).with_name("assets") / "oksoko-symbol-transparent.png"
FAVICON_PATH = Path(__file__).with_name("assets") / "favicon.ico"
APPLE_TOUCH_ICON_PATH = Path(__file__).with_name("assets") / "apple-touch-icon.png"
ONBOARDING_PATHS = {"/api/onboarding/status", "/api/onboarding/verify", "/api/onboarding/plan", "/api/onboarding/complete"}
OLLAMA_MODELS_PATH = "/api/setup/ollama/models"
SETUP_PATHS = {
    OLLAMA_MODELS_PATH,
    "/api/setup/status", "/api/setup/providers", "/api/setup/workspace",
    "/api/setup/telegram/status", "/api/setup/telegram/check", "/api/setup/telegram/save",
}
TELEGRAM_API = "/api/telegram/"
TELEGRAM_PAIRING_PATH = re.compile(TELEGRAM_API + r"pairings/([A-Za-z0-9_-]{24})(/confirm)?")
TELEGRAM_MEMBER_PATH = re.compile(TELEGRAM_API + r"members/([0-9a-f]{64})")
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


class AccessPairingManager:
    """One live code and a server-wide rolling attempt budget."""

    def __init__(self, *, clock=time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._code: str | None = None
        self._deadline = 0.0
        self._attempts: deque[float] = deque()

    def mint(self) -> dict[str, str]:
        with self._lock:
            raw = "".join(secrets.choice(PAIR_ALPHABET) for _ in range(8))
            self._code = f"{raw[:4]}-{raw[4:]}"
            self._deadline = self._clock() + PAIR_TTL
            expires = datetime.fromtimestamp(time.time() + PAIR_TTL, timezone.utc).isoformat()
            return {"code": self._code, "expires_at": expires}

    def exchange(self, code: str) -> bool:
        with self._lock:
            now = self._clock()
            while self._attempts and now - self._attempts[0] >= PAIR_TTL:
                self._attempts.popleft()
            if self._code is None or now >= self._deadline:
                self._code = None
                return False
            if len(self._attempts) >= 5:
                raise RequestError(429, "error.pair_limited")
            self._attempts.append(now)
            candidate = code.upper() if len(code) in (8, 9) and code.isascii() else "---------"
            if len(candidate) == 8:
                candidate = f"{candidate[:4]}-{candidate[4:]}"
            if not hmac.compare_digest(self._code, candidate):
                return False
            self._code = None
            return True


class _PanelSessions:
    def __init__(self, state_path: Path | None = None) -> None:
        self._lock = threading.Lock()
        self._path = state_path
        self._sessions: dict[str, tuple[str, str, float]] = {}
        if self._path is not None:
            self._load()

    @staticmethod
    def _digest(key: str) -> str:
        return hashlib.sha256(key.encode("ascii")).hexdigest()

    def _load(self) -> None:
        assert self._path is not None
        platform = get_platform()
        try:
            fd = platform.open_nofollow(self._path, os.O_RDONLY)
        except (FileNotFoundError, OSError, UnsafePathError):
            return
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return
            if not platform.verify_private_path(self._path, info, 0, mode_mask=0o077):
                return
            handle = os.fdopen(fd, "r", encoding="utf-8")
            fd = -1
            with handle:
                raw = json.loads(handle.read(65536))
        except (OSError, ValueError, UnsafePathError):
            return
        finally:
            if fd >= 0:
                os.close(fd)
        if not isinstance(raw, dict):
            return
        now = time.time()
        loaded: dict[str, tuple[str, str, float]] = {}
        for digest, entry in raw.items():
            if not isinstance(digest, str) or len(digest) != 64 or not isinstance(entry, dict):
                continue
            origin, csrf, exp = entry.get("origin"), entry.get("csrf"), entry.get("expires_at")
            if isinstance(origin, str) and isinstance(csrf, str) and isinstance(exp, (int, float)) and exp > now:
                loaded[digest] = (origin, csrf, float(exp))
                if len(loaded) >= 64:
                    break
        self._sessions = loaded

    def _sync_parent(self) -> None:
        assert self._path is not None
        if os.name == "posix":
            fd = os.open(self._path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def _save(self) -> bool:
        if self._path is None:
            return True
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                digest: {"origin": origin, "csrf": csrf, "expires_at": exp}
                for digest, (origin, csrf, exp) in self._sessions.items()
            }
            fd, tmp_name = tempfile.mkstemp(prefix=".panel-sessions-", dir=str(self._path.parent))
            try:
                os.fchmod(fd, 0o600)
            except (AttributeError, OSError):
                pass
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_name, self._path)
                self._sync_parent()
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            return True
        except OSError:
            return False

    def issue(self, origin: str) -> tuple[str, str]:
        key, csrf = secrets.token_hex(32), secrets.token_hex(32)
        digest = self._digest(key)
        with self._lock:
            now = time.time()
            self._sessions = {k: v for k, v in self._sessions.items() if v[2] > now}
            if len(self._sessions) >= 64:
                del self._sessions[next(iter(self._sessions))]
            self._sessions[digest] = (origin, csrf, now + SESSION_TTL)
            self._save()
        return key, csrf

    def csrf(self, key: str, origin: str) -> str | None:
        if not key:
            return None
        digest = self._digest(key)
        with self._lock:
            session = self._sessions.get(digest)
            if session is not None and session[0] == origin and time.time() < session[2]:
                return session[1]
        return None

    def revoke(self, key: str, origin: str) -> None:
        if not key:
            return
        digest = self._digest(key)
        with self._lock:
            session = self._sessions.get(digest)
            if session is not None and session[0] == origin:
                del self._sessions[digest]
                if not self._save():
                    # Removing the whole persisted file is a fail-closed fallback: an
                    # older session snapshot must not become valid after restart.
                    if self._path is not None:
                        try:
                            self._path.unlink(missing_ok=True)
                            self._sync_parent()
                        except OSError:
                            self._sessions[digest] = session
                            raise RequestError(503, "error.logout_save") from None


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
    model: str | None = None
    effort: str | None = None
    priority: TaskPriority = TaskPriority.NORMAL
    activity_id: str | None = None
    first_task: bool = False
    first_registration: str | None = None
    first_account_binding: str | None = None

    def permits_project(self, project: ProjectRecord) -> bool:
        return not self.first_task or (
            self.scope == PermissionScope.READ_ONLY.value and bool(self.provider)
            and self.provider in project.allowed_providers
            and (not project.auto_failover or len(project.allowed_providers) == 1)
        )

    @property
    def writes(self) -> bool:
        return self.scope == PermissionScope.WORKSPACE_WRITE.value


def _text(value: str | None, limit: int = 240) -> str:
    return sanitize_persisted_text(value, limit) or ""


def _validate_project_prompt(prompt: str) -> None:
    if (len(prompt) > MAX_PROMPT or not parse_mode_prefix(prompt, explicit_mode=Mode.SOLO)[1]
            or any((ord(char) < 32 and char not in "\t\r\n") or ord(char) == 127
                   or 0xD800 <= ord(char) <= 0xDFFF for char in prompt)):
        raise RequestError(400, "error.prompt_length", limit=MAX_PROMPT)


def _project_providers(project: ProjectRecord) -> list[str]:
    return [provider for provider in project.allowed_providers if _text(provider) == provider]


def _next_action(reason: Any, installed: Any, authenticated: Any) -> str:
    if installed is False:
        return "install"
    if authenticated is False or reason in {"sign_in_required", "paid_session"}:
        return "signin"
    if reason in {"billing_unverified", "billing_ack_required"}:
        return "confirm_billing"
    if reason in {"routing_policy", "not_allowed", "project_excluded", "account_excluded"}:
        return "allow_routing"
    if reason in {"quota_unknown", "quota_stale", "quota_exhausted", "quota_below_threshold", "quota_reserved",
                  "provider_offline"}:
        return "refresh_quota"
    if reason in {"verification_stale", "verification_failed", "verification_timeout", "unchecked"}:
        return "verify"
    return "none"


_AGENT_REASON_KEYS = {
    "install": "install", "signin": "signin", "verify": "verify",
    "confirm_billing": "billing", "allow_routing": "routing",
    "refresh_quota": "quota", "none": "ready",
}


def _agent_reason_text(lang: str, kind: str, reason: str | None, action: str,
                       usable: float | None = None, threshold: float | None = None,
                       settings: Sequence[str] = ()) -> str:
    if kind == "agy" and reason == "unsupported_capability":
        return translate(lang, "error.agy_readonly")
    if reason == "paid_session":
        return translate(lang, "signin.paid_session")
    if reason == "settings_override":
        if settings:
            return translate(lang, "agent.reason.settings_named", settings=", ".join(settings))
        return translate(lang, "agent.reason.settings_override")
    if reason == "api_key_required":
        return translate(lang, "agent.reason.api_key_required")
    if action == "install":
        return translate(lang, "agent.reason.install")
    if action == "verify" and reason in {"billing_unverified", "billing_ack_required"}:
        return translate(lang, "agent.reason.billing_verify")
    if (kind == "aider" and reason == "discovery_only"
            or action == "signin" and kind in {"opencode", "qwen", "gemini", "aider"}):
        return translate(lang, "agent.help." + kind)
    if reason in {"verification_failed", "verification_timeout", "sign_in_required"}:
        return translate(lang, "signin." + reason)
    if reason in {"quota_unknown", "quota_stale", "quota_exhausted", "quota_reserved",
                  "quota_below_threshold", "explicit_only", "unsupported_capability", "disabled",
                  "provider_offline", "discovery_only", "unknown_profile", "provider_unavailable",
                  "account_excluded", "routing_policy"}:
        return translate(lang, "agent.reason." + reason, usable=f"{usable:g}" if usable is not None else "",
                         threshold=f"{threshold:g}" if threshold is not None else "")
    return translate(lang, "agent.reason." + _AGENT_REASON_KEYS[action if action != "none" or not reason else "verify"])


def _task_payload(task: TaskRecord, lang: str = "en") -> dict[str, Any]:
    detail = safe_error_detail(task.error_kind.value, task.error_message)
    if (task.assigned_provider == "grok" and task.permission_scope == PermissionScope.CHAT_ONLY
            and detail == "process_error (phase=isolation, reason=isolation_required)"):
        detail = translate(lang, "agent.grok_chat_only")
    elif detail == translate("en", "error.agy_readonly"):
        detail = translate(lang, "error.agy_readonly")
    elif detail == translate("en", "error.quota_after_result"):
        detail = translate(lang, "error.quota_after_result")
    return {
        "id": task.task_id,
        **({"submission_id": task.idempotency_key}
           if re.fullmatch(r"web-[0-9a-f]{32}", task.idempotency_key or "") else {}),
        "status": task.status.value,
        "title": _text(task.description),
        "result": _text(task.result_summary, 8_000),
        "error": _text(task.error_message, 1_000),
        "error_detail": detail,
        "provider": _text(task.assigned_provider),
        "scope": task.permission_scope.value,
        "role": task.role.value,
        "updated_at": task.updated_at,
        "next_retry_at": task.next_retry_at,
    }


def _present_error_detail(lang: str, detail: str) -> str:
    for key in ("status.paused_quota", "setup.status.sign_in"):
        if detail == translate("en", key):
            return translate(lang, key)
    if match := re.fullmatch(r"\w+ \(phase=(\w+), reason=(\w+)\)", detail):
        if diagnostic := curated_prelaunch_diagnostic(*match.groups()):
            return translate(lang, "error.admission_" + diagnostic[1])
    for key in ("error.admission_no_agent", "error.admission_worker"):
        prefix = translate("en", key)
        if detail.startswith(prefix + (" " if key == "error.admission_no_agent" else ": ")):
            return translate(lang, key) + detail[len(prefix):]
    return translate_service_text(lang, detail)


def _present_telegram_service(lang: str, payload: dict[str, Any]) -> dict[str, Any]:
    detail = payload.get("detail")
    return {**payload, "detail": translate_telegram_service(lang, detail)}


def _safe_error_detail(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    reason = redact_secrets(value).replace("\r", " ").replace("\n", " ").strip()
    if not reason or len(reason) > 300 or any(ord(char) < 32 for char in reason):
        return None
    # These fields contain classified reason codes. Arbitrary provider output is not a detail.
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", reason):
        return None
    return reason


def _project_settings(project: ProjectRecord) -> dict[str, Any]:
    return {
        "auto_failover": project.auto_failover,
        "auto_resume": project.auto_resume,
        "guardian_enabled": project.guardian_enabled,
        "max_parallel_workers": project.max_parallel_workers,
        "quota_reserves": project.quota_reserves,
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
        "unfinished": item.get("unfinished") is True,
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
        "excluded_count": len(set(manifest.get("skipped_sensitive_files", ())) | set(manifest.get("ignored_files", ()))),
        "diff_summary": {"added": counts["A"], "modified": counts["M"], "deleted": counts["D"]},
    })
    return payload


# Control characters plus invisible bidirectional/zero-width marks (U+200E-U+200F, U+202A-U+202E,
# U+2066-U+2069, U+FEFF), spelled as escapes so the source stays reviewable.
_PREVIEW_CONTROLS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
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


def deliverable_preview_payload(item: dict[str, Any]) -> dict[str, Any]:
    """Shared bounded patch preview for Panel and CLI review."""
    unrelated = item["unrelated_changed_files"]
    return {
        "project_id": item["project_id"], "task_id": _text(item["task_id"]),
        "manifest_sha256": item["manifest_sha256"], "patch_sha256": item["patch_sha256"],
        "size_bytes": item["size_bytes"], "limit_bytes": PREVIEW_BYTES, "limit_lines": PREVIEW_LINES,
        "proof": item["proof"],
        "unrelated_changed_files": [_text(path, 4096) for path in unrelated] if unrelated is not None else None,
        **{key: item[key] for key in ("approval_sha256", "file_count", "included_files") if key in item},
        **_preview_lines(item["head"], item["size_bytes"]),
    }


def _delivery_applied(engine: OksokoEngine, project: ProjectRecord, item: dict[str, Any]) -> bool:
    """Whether an application receipt covers this manifest, matching the store's replay check."""
    events = engine.store.list_events(project_id=project.project_id, event_type="deliverable.applied",
                                      task_id=item["task_id"], limit=20)
    for event in events:
        payload = event["payload"]
        previous = payload.get("manifest_sha256") if isinstance(payload, dict) else None
        if (previous is None or previous == item["manifest_sha256"]
                or payload.get("source_manifest_sha256") == item["manifest_sha256"]):
            return True
    return False


class PanelJobs:
    """Bounded FIFO lanes for submissions that have yet to enter the engine.

    Read-only jobs and write jobs wait in separate lanes, so a long write job never holds up a short read.
    """

    CLEANUP_SHUTDOWN_SECONDS = 0.5

    def __init__(self, engine: OksokoEngine) -> None:
        self.engine = engine
        self.waiting: deque[Submission] = deque()
        self.write_waiting: deque[Submission] = deque()
        self.active: Submission | None = None
        self.write_active: Submission | None = None
        self.failures: deque[tuple[str, dict[str, Any], str | tuple[str, dict[str, str]]]] = deque(maxlen=RECENT_LIMIT)
        self.changed = threading.Condition()
        self.quota_refresh = threading.Lock()
        self.closing = False
        self.cleanup_pending: deque[str] = deque()
        self.cleanup_drained = False
        self.cleanup_worker = threading.Thread(target=self._clean_activities, name="oksoko-web-cleanup", daemon=True)
        self.worker = threading.Thread(target=self._work, name="oksoko-web-jobs")
        self.write_worker = threading.Thread(target=self._work, args=(True,), name="oksoko-web-writes")
        self.worker.start()
        self.write_worker.start()
        self.cleanup_worker.start()

    def submit(self, project: ProjectRecord, prompt: str, provider: str | None = None,
               scope: str = PermissionScope.READ_ONLY.value, *, model: str | None = None,
               effort: str | None = None, priority: TaskPriority = TaskPriority.NORMAL,
               directory_identity: str | None | object = ANY_DIRECTORY, first_task: bool = False,
               first_registration: str | None = None, first_account_binding: str | None = None) -> str:
        job = Submission(f"web-{uuid.uuid4().hex}", project.project_id, prompt, provider, scope, model, effort, priority,
                         first_task=first_task)
        if not job.permits_project(project):
            raise RequestError(409, "error.project_policy")
        if first_task:
            registration = self.engine.registration_binding(provider)
            if (not isinstance(first_registration, str) or not re.fullmatch(r"[0-9a-f]{64}", first_registration)
                    or not isinstance(registration, str) or not re.fullmatch(r"[0-9a-f]{64}", registration)
                    or first_registration != registration):
                raise RequestError(409, "error.project_policy")
            if not isinstance(first_account_binding, str) or not re.fullmatch(r"[0-9a-f]{64}", first_account_binding):
                raise RequestError(409, "error.project_policy")
            job = replace(job, first_registration=first_registration, first_account_binding=first_account_binding)
        with self.changed:
            lane = self.write_waiting if job.writes else self.waiting
            if self.closing or len(lane) >= MAX_WAITING:
                raise RequestError(503, "error.queue_full")
            try:
                activity_id = self.engine.store.start_project_activity(
                    project.project_id, "panel_job", directory_identity=directory_identity)
            except ProjectDirectoryChangedError as exc:
                raise RequestError(409, "error.chat_directory_changed") from exc
            except (StoreError, OSError, sqlite3.Error) as exc:
                raise RequestError(409, "error.project_busy") from exc
            lane.append(replace(job, activity_id=activity_id))
            self.changed.notify_all()
            return job.key

    def stop_accepting(self) -> None:
        with self.changed:
            self.closing = True
            self.cleanup_pending.extend(job.activity_id for lane in (self.waiting, self.write_waiting)
                                        for job in lane if job.activity_id is not None)
            self.waiting.clear()
            self.write_waiting.clear()
            self.changed.notify_all()

    def join(self) -> None:
        self.worker.join()
        self.write_worker.join()
        with self.changed:
            self.cleanup_drained = True
            self.changed.notify_all()
        # A daemon can retry the remaining deletions if the hosting process stays up.
        self.cleanup_worker.join(self.CLEANUP_SHUTDOWN_SECONDS)

    def _clean_activities(self) -> None:
        while True:
            with self.changed:
                self.changed.wait_for(lambda: self.cleanup_pending or self.cleanup_drained)
                if not self.cleanup_pending:
                    return
                activities = tuple(self.cleanup_pending)
                self.cleanup_pending.clear()
            failed = []
            for activity_id in activities:
                try:
                    self.engine.store.finish_project_activity(activity_id)
                except (StoreError, OSError, sqlite3.Error):
                    failed.append(activity_id)
            if failed:
                with self.changed:
                    self.cleanup_pending.extend(failed)
                    self.changed.wait(timeout=0.1)

    def _dispatch(self, job: Submission) -> str | tuple[str, dict[str, str]] | None:
        """Return a failure's translation key, with its values when the text needs them."""
        try:
            project = self.engine.store.get_project(job.project_id)
            if project is None:
                return "error.project_removed"
            if not job.permits_project(project):
                return "error.project_policy"
            if job.writes:
                self.engine.run_managed_task(
                    project_path=Path(project.canonical_path), prompt=WRITE_COORDINATOR_PROMPT,
                    expected_project_id=job.project_id,
                    director_provider=job.provider,
                    model=job.model, effort=job.effort, priority=job.priority,
                    permission_scope=PermissionScope.WORKSPACE_WRITE,
                    subtasks=[SubtaskSpec(
                        description=job.prompt + WRITE_WORKER_NOTE,
                        permission_scope=PermissionScope.WORKSPACE_WRITE, timeout_seconds=WRITE_TIMEOUT,
                        effort=job.effort,
                    )],
                    timeout_seconds=WRITE_TIMEOUT, idempotency_key=job.key,
                    allow_paid_api_fallback=False,
                )
                return None
            if job.first_task and (
                not isinstance(job.first_registration, str)
                or not re.fullmatch(r"[0-9a-f]{64}", job.first_registration)
                or not isinstance(job.first_account_binding, str)
                or not re.fullmatch(r"[0-9a-f]{64}", job.first_account_binding)
            ):
                return "error.project_policy"
            self.engine.run_managed_task(
                project_path=Path(project.canonical_path), prompt=job.prompt,
                expected_project_id=job.project_id,
                director_provider=job.provider,
                model=job.model, effort=job.effort, priority=job.priority,
                mode=Mode.SOLO, permission_scope=PermissionScope.READ_ONLY,
                timeout_seconds=ATTEMPT_TIMEOUT, idempotency_key=job.key,
                **({"first_registration": job.first_registration,
                    "first_account_binding": job.first_account_binding} if job.first_task else {}),
                allow_paid_api_fallback=False,
            )
        except LeaseConflictError:
            return "error.project_busy"
        except ProviderAdmissionDenied as exc:
            if exc.settings:
                return ("error.project_provider_settings_named", {"settings": ", ".join(exc.settings)})
            return PROVIDER_REFUSAL_KEYS.get(exc.reason, "error.project_policy")
        except QuotaAdmissionDenied:
            return "error.project_quota_denied"
        except BillingAdmissionDenied as exc:
            return "error.project_paid_session" if exc.reason == "paid_session" else "error.project_billing_unverified"
        except WorkerUnavailable as exc:
            if str(exc) == translate("en", "error.agy_readonly"):
                return "error.agy_readonly"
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
            error = None
            try:
                error = self._dispatch(job)
            finally:
                with self.changed:
                    if error:
                        failure = self._submission_payload(job, "failed")
                        failure.update(requested_provider=_text(job.provider) or None, updated_at=utc_now_iso())
                        self.failures.appendleft((job.project_id, failure, error))
                    if job.activity_id is not None:
                        self.cleanup_pending.append(job.activity_id)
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
            job = _task_payload(task, lang)
            if task.mode == Mode.TEAM and task.parent_task_id is None:
                job["who_did_the_work"] = team_work_summary(store, task)
            (jobs if task.status in OPEN_STATUSES else finished).append(job)
        finished.extend(
            {**job, "error": translate(lang, error) if isinstance(error, str) else translate(lang, error[0], **error[1])}
            for job, error in failures if job["id"] not in admitted
        )
        jobs.extend(sorted(finished, key=lambda job: job["updated_at"], reverse=True))

        if expert:
            for job in jobs:
                if job["id"] in tasks:
                    attempts = store.list_attempts(job["id"])
                    if attempts:
                        job["model"] = _text(attempts[-1]["model"])
                        job["effort"] = _text(attempts[-1]["effort"])
                    job["effort_evidence"] = effort_evidence(tasks[job["id"]], store.list_attributed_attempts(job["id"]))
        return {"jobs": jobs, "settings": _project_settings(project), "writable": not store._read_only,
                **self.quota_state(project, expert=expert)}

    def quota_state(
        self, project: ProjectRecord | None = None, *, refresh: bool = False, expert: bool = False,
        provider_names: list[str] | None = None, billing_evidence: dict[str, BillingEvidence] | None = None,
    ) -> dict[str, Any]:
        providers = provider_names if provider_names is not None else (
            _project_providers(project) if project else work_providers(self.engine)
        )
        if refresh:
            if not self.quota_refresh.acquire(blocking=False):
                raise RequestError(409, "error.quota_busy")
            try:
                self.engine.refresh_quotas(providers, refresh_shared_seats=True)
            finally:
                self.quota_refresh.release()
        observations = self.engine.store.list_quota_snapshots()
        snapshots = {name: observations[name] for name in providers if name in observations}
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
                    if saved is not None and saved.account_scope.startswith("claude:"):
                        seat = saved.seat_scope if saved.observed_at == reading.observed_at else None
                        reading = replace(reading, account_scope=saved.account_scope, seat_scope=seat)
                    snapshots[name] = reading
        summary, skew = summarize_quota_snapshots(snapshots, now=now)
        quotas = [{
            "name": _text(item["name"]), "status": item["availability"],
            "remaining_pct": item["remaining_pct"], "reset_at": item["reset_at"],
            "observed_at": item["observed_at"], "window": _text(item["window"]) or None,
            "quota_pool": _text(item["quota_pool"]) or None, "shared_pool": item["shared_pool"],
        } for item in summary]
        quotas.extend({"name": _text(name), "status": "unknown", "remaining_pct": None, "reset_at": None}
                      for name in sorted(set(providers) - snapshots.keys()))
        result = {"quotas": quotas, "clock_skew_suspected": skew}
        if expert:
            result["expert"] = self._expert_state(project, providers, {**observations, **snapshots}, now,
                                                  billing_evidence=billing_evidence)
        return result

    def _expert_state(
        self, project: ProjectRecord | None, providers: list[str],
        snapshots: dict[str, QuotaSnapshot], now: datetime,
        *, billing_evidence: dict[str, BillingEvidence] | None = None,
    ) -> dict[str, Any]:
        engine = self.engine
        config = engine.refresh_config()
        policy = RoutingPolicy(project.routing_policy if project else config.routing_policy)
        enabled = engine._enabled_adapter_names()
        pools = engine._quota_pools_map()
        families = engine._agent_families_map()
        route_options = {
            "snapshots": snapshots, "available_adapters": enabled, "enabled_adapters": enabled,
            "refresh_shared_seats": False, "now": now,
            "capabilities_map": engine._capabilities_map(), "quota_pools": pools, "policy": policy,
            "project_reserves": project.quota_reserves if project else config.quota_reserves,
            "required_capabilities": engine._required_capabilities_for(
                Role.DIRECTOR, PermissionScope.READ_ONLY if project else PermissionScope.CHAT_ONLY,
            ),
        }
        if billing_evidence is not None:
            route_options["billing_evidence"] = {**billing_evidence, **engine._billing_observations}
        decision = engine._route(
            initial_selection=True, include_excluded_candidates=billing_evidence is not None, **route_options,
            allowed_providers=project.allowed_providers if project else config.allowed_providers,
        )
        card_details = {}
        if billing_evidence is not None:
            candidates = {item["provider"]: item for item in decision.candidates}
            explicit_telemetry = [name for name, item in candidates.items()
                                  if item["status"] == "explicit_only" and engine._no_percentage_telemetry(name)]
            if explicit_telemetry:
                explicit = engine._route(explicit_provider=True, allowed_providers=explicit_telemetry, **route_options)
                candidates.update({item["provider"]: {**item, "explicit_only": True} for item in explicit.candidates})
            card_details = {
                "quota_candidates": {name: {key: candidate.get(key) for key in
                                            ("eligible", "status", "usable_pct", "explicit_only")}
                                     for name, candidate in candidates.items()},
                "hard_quota_threshold_pct": config.hard_quota_threshold_pct,
            }
        visible_profiles = set(providers)
        pool_summaries = engine.router.summarize_quota_pools(
            providers=list(dict.fromkeys([*providers, *snapshots])), snapshots=snapshots, quota_pools=pools,
            agent_families=families, visible_profiles=visible_profiles, now=now,
        )
        pool_summaries = {
            name: pool for name, pool in pool_summaries.items()
            if visible_profiles.intersection(pool["members"])
        }
        aliases = quota_pool_aliases(snapshots, pools, now, families)
        windows_by_pool: dict[str, list[dict[str, Any]]] = {name: [] for name in pool_summaries}
        for name, snapshot in snapshots.items():
            if name not in providers or not snapshot.is_fresh(now):
                continue
            groups = snapshot.model_pools or {pools.get(name) or snapshot.effective_quota_pool: snapshot.windows}
            for pool, windows in groups.items():
                entries = windows_by_pool.setdefault(aliases.get(pool, pool), [])
                for window in windows:
                    entry = {"name": _text(window.name), "remaining_pct": window.remaining_pct,
                             "reset_at": window.reset_at}
                    if entry not in entries:
                        entries.append(entry)
        return {
            "eligible_agents": [_text(item["provider"]) for item in decision.candidates if item["eligible"]],
            "routing_policy": policy.value,
            **card_details,
            "codex_quota_conflict": any(pool.get("observation_conflict") for pool in pool_summaries.values()),
            "codex_quota_seat_scope_unverified": any(
                window.get("seat_scope_unverified")
                for pool in pool_summaries.values()
                for window in pool.get("observation_conflict", {}).get("windows", [])
            ),
            "quota_pools": [{"name": _text(name), "windows": windows} for name, windows in windows_by_pool.items()],
        }


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON fields")
    return result


def _runtime_settings_payload(config: GlobalConfig) -> dict[str, Any]:
    return {
        "auto_failover": bool(config.auto_failover),
        "auto_resume_default": bool(config.auto_resume_default),
        "cross_account_failover": bool(config.cross_account_failover),
        "route_named_accounts": bool(config.route_named_accounts),
        "hard_quota_threshold_pct": config.hard_quota_threshold_pct,
        "disabled_adapters": list(config.disabled_adapters),
        "quota_reserves": {str(k): float(v) for k, v in config.quota_reserves.items()},
        "default_timeout_seconds": int(config.default_timeout_seconds),
        "max_parallel_workers": int(config.max_parallel_workers),
        "max_parallel_workers_per_pool": int(config.max_parallel_workers_per_pool),
        "max_retries": int(config.max_retries),
        "agy_model": str(config.agy_model),
        "proactive_warn_pct": float(config.proactive_warn_pct),
        "proactive_handover_pct": float(config.proactive_handover_pct),
        "routing_policy": str(config.routing_policy),
    }


def _validate_runtime_settings_patch(data: dict[str, Any]) -> dict[str, Any]:
    if not data or (data.keys() - RUNTIME_SETTINGS_KEYS):
        raise RequestError(400, "error.json")
    updates: dict[str, Any] = {}
    for key, value in data.items():
        if key in RUNTIME_SETTINGS_BOOL_KEYS:
            if type(value) is not bool:
                raise RequestError(400, "error.json")
            updates[key] = value
        elif key == "hard_quota_threshold_pct":
            if value is None:
                updates[key] = None
            elif type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 100:
                updates[key] = float(value)
            else:
                raise RequestError(400, "error.json")
        elif key == "default_timeout_seconds":
            if type(value) is not int or not (60 <= value <= 3600):
                raise RequestError(400, "error.json")
            updates[key] = value
        elif key == "max_parallel_workers":
            if type(value) is not int or not (1 <= value <= 8):
                raise RequestError(400, "error.json")
            updates[key] = value
        elif key == "max_parallel_workers_per_pool":
            if type(value) is not int or not (1 <= value <= 8):
                raise RequestError(400, "error.json")
            updates[key] = value
        elif key == "max_retries":
            if type(value) is not int or not (0 <= value <= 5):
                raise RequestError(400, "error.json")
            updates[key] = value
        elif key == "agy_model":
            if type(value) is not str or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
                raise RequestError(400, "error.json")
            stripped = value.strip()
            if not (1 <= len(stripped) <= 128):
                raise RequestError(400, "error.json")
            try:
                validate_option_operand(stripped, "Antigravity model")
            except SecurityError:
                raise RequestError(400, "error.json") from None
            updates[key] = stripped
        elif key in ("proactive_warn_pct", "proactive_handover_pct"):
            if type(value) not in (int, float) or not math.isfinite(value) or not (0 <= value <= 100):
                raise RequestError(400, "error.json")
            updates[key] = float(value)
        elif key == "quota_reserves":
            if type(value) is not dict:
                raise RequestError(400, "error.json")
            reserves: dict[str, float | None] = {}
            for name, pct in value.items():
                if type(name) is not str or not ADAPTER_NAME_RE.fullmatch(name):
                    raise RequestError(400, "error.json")
                if pct is None:
                    reserves[name] = None
                    continue
                if type(pct) not in (int, float) or not (0 <= pct <= 100):
                    raise RequestError(400, "error.json")
                reserves[name] = float(pct)
            updates[key] = reserves
        elif key == "disabled_adapters":
            if type(value) is not list:
                raise RequestError(400, "error.json")
            for name in value:
                if type(name) is not str or not ADAPTER_NAME_RE.fullmatch(name):
                    raise RequestError(400, "error.json")
            updates[key] = sorted(set(value))
        elif key == "routing_policy":
            if type(value) is not str or value not in VALID_ROUTING_POLICIES:
                raise RequestError(400, "error.json")
            updates[key] = value
    return updates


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

    allow_reuse_address = True
    daemon_threads = False
    request_queue_size = 16

    def __init__(self, engine: OksokoEngine, *, port: int = 0, remote_origin: str | None = None) -> None:
        engine.require_control_context()
        if not 0 <= port <= 65535:
            raise ValueError("Web port must be between 0 and 65535")
        remote = validate_remote_origin(remote_origin) if remote_origin is not None else None
        self.token = secrets.token_hex(32)
        self.pairing = AccessPairingManager()
        session_path = None if engine.store._read_only else (engine.paths.state_dir / "panel_sessions.json")
        self.sessions = _PanelSessions(state_path=session_path)
        self.slots = threading.BoundedSemaphore(8)
        self.update_refresh = threading.Lock()
        self._connector_lock = threading.Lock()
        self._connector_registry: ConnectorRegistry | None = None
        self._custom_api_hosts: tuple[str, ...] = ()
        self._work_lock = threading.Lock()
        self._work_stop = threading.Event()
        self._work_starter: threading.Thread | None = None
        super().__init__((LOOPBACK, port), _PanelHandler)
        self.host = LOOPBACK if self.server_port == 80 else f"{LOOPBACK}:{self.server_port}"
        self.origin = f"http://{self.host}"
        # The remote gateway origin is an opt-in addition: the socket stays on
        # loopback, so the private HTTPS reverse proxy must run on this host.
        self.remote_origin = remote[0] if remote else None
        self.remote_host = remote[1] if remote else None
        try:
            self.conversations = ConversationService(engine)
            self.conversations.recover_snapshots()
            try:
                self.work = WorkService(self.conversations)
            except ConversationError:
                self.work = None
            self.jobs = PanelJobs(engine)
            self.onboarding = OnboardingService(engine, self.work.folders if self.work is not None else None)
            self.auth_flows = AuthFlowService(engine, verifier=self.onboarding.verify_signin)
            self.setup_wizard = SetupWizard(self.onboarding)
            self.provider_installer = ProviderInstaller()
            self.telegram_wizard = TelegramSetupWizard(engine.paths)
            self.telegram_pairing = TelegramPairingManager(engine.paths)
            self.telegram_service = TelegramServiceController()
            self._telegram_token_lock = threading.Lock()
            self._telegram_token: tuple[str, str, float] | None = None
            self._config_lock = threading.Lock()
            if self.work is None:
                self._work_starter = threading.Thread(target=self._start_work, name="oksoko-work-start", daemon=True)
                self._work_starter.start()
        except BaseException:
            if (work := getattr(self, "work", None)) is not None:
                work.close()
            super().server_close()
            raise

    def _start_work(self) -> None:
        # The history can be busy or unreadable for a moment while the panel starts.
        while not self._work_stop.wait(WORK_START_RETRY_SECONDS):
            try:
                work = WorkService(self.conversations, start=False)
            except ConversationError:
                continue
            with self._work_lock:
                if not self._work_stop.is_set():
                    work._thread.start()
                    self.onboarding.folders = work.folders
                    self.work = work
                    return
            work.close()  # The server closed while the service was created.
            return

    def connector_registry(self) -> ConnectorRegistry:
        with self._connector_lock:
            if self._connector_registry is None:
                disabled_api = CustomAPIConnector((), allow_empty=True)
                self._connector_registry = ConnectorRegistry([*real_connectors(), disabled_api])
            return self._connector_registry

    def connector_status(self, workspace_id: str, project_id: str) -> dict[str, Any]:
        registry = self.connector_registry()
        with self._connector_lock:
            connectors = registry.list_connectors(workspace_id, project_id)
            hosts = list(self._custom_api_hosts)
        for item in connectors:
            if item["connector_id"] == "github":
                item.update(GitHubConnector().status())
            elif item["connector_id"] == "gitlab":
                item.update(host="gitlab.com", pinned=True)
        return {"connectors": connectors, "project_id": project_id or None, "custom_api_hosts": hosts,
                "grant_lifetime": "panel_process", "custom_api_hosts_lifetime": "panel_process",
                "writable": not self.jobs.engine.store._read_only}

    def configure_custom_api_hosts(self, hosts: list[str]) -> list[str]:
        connector = CustomAPIConnector(hosts, allow_empty=True)
        connector.validate_public_hosts()
        registry = self.connector_registry()
        normalized = tuple(sorted(connector.allowed_hosts))
        with self._connector_lock:
            if normalized != self._custom_api_hosts:
                registry.register(connector, replace=True)
                self._custom_api_hosts = normalized
        return list(normalized)

    def verify_telegram_token(self, token: str) -> dict:
        with self._telegram_token_lock:
            self._telegram_token = None
            identity = self.telegram_pairing.verify_token(token)
            if identity["ok"]:
                self._telegram_token = (token, identity["bot_username"], time.monotonic() + PAIR_TTL)
            return identity

    def start_telegram_pairing(self) -> dict:
        with self._telegram_token_lock:
            staged, self._telegram_token = self._telegram_token, None
            if staged is not None:
                token, username, deadline = staged
                if time.monotonic() < deadline:
                    return self.telegram_pairing.start_pairing(token, bot_username=username)
                return {"ok": False, "message": "Verify the Telegram bot token again to start pairing."}
            return self.telegram_pairing.start_pairing()

    def process_request(self, request, client_address) -> None:
        # Wait in the accept loop so waiting requests do not create more handlers.
        if not self.slots.acquire(timeout=2):
            language = "en"
            try:
                request.settimeout(0.1)
                peek = request.recv(2048, socket.MSG_PEEK)
                if b"accept-language: tr" in peek.lower():
                    language = "tr"
            except OSError:
                pass
            message = translate(language, "error.panel_busy")
            body = json.dumps({"error": message, "code": "busy"}).encode("utf-8")
            response = (b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json; charset=utf-8\r\n"
                        b"Retry-After: 2\r\nConnection: close\r\nCache-Control: no-store\r\nContent-Length: "
                        + str(len(body)).encode("ascii") + b"\r\n\r\n" + body)
            try:
                request.sendall(response)
            except OSError:
                pass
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
            self._telegram_token = None
            if (pairing := getattr(self, "telegram_pairing", None)) is not None:
                pairing.shutdown()
            if (service := getattr(self, "telegram_service", None)) is not None:
                service.shutdown()
            if (flows := getattr(self, "auth_flows", None)) is not None:
                flows.shutdown()
            with self._work_lock:
                self._work_stop.set()  # A service that the retry creates from now on closes itself.
                work = getattr(self, "work", None)
            if work is not None:
                work.close()
            if jobs is not None:
                jobs.join()


def _user_project(project: Any, paths: Any) -> bool:
    return (not is_conversation_project(project.canonical_path, paths)
            and getattr(project, "internal_workspace", False) is not True)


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

    def _send_headers(self, status: int, media: str, length: int | None = None) -> None:
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", media)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if allow := getattr(self, "_allow_header", None):
            self.send_header("Allow", allow)
        if retry := getattr(self, "_retry_after", None):
            self.send_header("Retry-After", str(retry))
        if filename := getattr(self, "_download_name", None):
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        if cookie := getattr(self, "_set_cookie", None):
            self.send_header("Set-Cookie", cookie)
        self.end_headers()

    def _send(self, status: int, content: bytes, media: str) -> None:
        self._send_headers(status, media, len(content))
        if self.command != "HEAD":
            self.wfile.write(content)

    def _json(self, status: int, data: dict[str, Any], *, pairing_exchange: bool = False) -> None:
        body = json.dumps(data, allow_nan=False)
        if not pairing_exchange:
            body = body.replace(self.server.token, "[REDACTED]")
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
        request_limit = 8192 if self.path.partition("?")[0].startswith("/api/memory") else 512
        if (len(self.raw_requestline) > request_limit or not target.startswith(b"/") or target.startswith(b"//")
                or self.headers.get_all("Transfer-Encoding")):
            self.send_error(400)
            return False
        origins = self.headers.get_all("Origin") or []
        path = self.path.partition("?")[0]
        self._origin = remote_origin if remote_host and hosts[0] == remote_host else self.server.origin
        new_control = (path in ACCESS_PATHS
                       or self._maintenance_path(path)
                       or path.startswith(("/api/agents/", "/api/integrations/", "/api/connectors/"))
                       or path.startswith(TELEGRAM_API) or path in {RUNTIME_SETTINGS_PATH, DEMO_PATH, DOCTOR_PATH}
                       or path in {UPDATE_APPLY_PATH, "/api/jobs", "/api/onboarding/complete", "/api/setup/workspace"}
                       or any(pattern.fullmatch(path) for pattern in (
                           TASK_CONTROL_PATH, PROJECT_OP_PATH, TASK_OP_PATH, ARTIFACT_PATH, FLEET_PATH,
                           DELIVERABLE_APPLY_PATH, DELIVERABLE_DISCARD_PATH, DELIVERABLE_INCLUDE_PREVIEW_PATH,
                           MEDIA_EXTRACT_PATH, PROJECT_ROUTE_PATH,
                       )))
        if new_control and (origins or self.command in {"POST", "DELETE"}) and origins != [self._origin]:
            self._json(403, {"error": translate(self._requested_language(), "error.origin")})
            return False
        if self.command == "POST" and (
            len(origins) != 1 or origins[0] not in (self.server.origin, remote_origin or self.server.origin)
        ):
            self._json(403, {"error": translate(self._requested_language(), "error.origin")})
            return False
        return True

    def _authenticate(self) -> None:
        values = self.headers.get_all("Authorization", [])
        expected = f"Bearer {self.server.token}"
        if values:
            if len(values) == 1 and values[0].isascii() and hmac.compare_digest(values[0], expected):
                return
            raise RequestError(401, "error.access_required")
        key = self._cookie_key()
        sessions = getattr(self.server, "sessions", None)
        csrf = sessions.csrf(key, self._origin) if sessions is not None and key else None
        if csrf is None:
            raise RequestError(401, "error.access_required")
        if self.command not in {"GET", "HEAD"}:
            supplied = self.headers.get_all("X-Oksoko-CSRF") or []
            if (self.headers.get_all("Origin") != [self._origin] or len(supplied) != 1
                    or not supplied[0].isascii() or not hmac.compare_digest(csrf, supplied[0])):
                raise RequestError(403, "error.rejected")

    def _cookie_key(self) -> str:
        headers = self.headers.get_all("Cookie") or []
        if len(headers) != 1:
            return ""
        cookie = SimpleCookie()
        try:
            cookie.load(headers[0])
        except CookieError:
            return ""
        value = cookie[SESSION_COOKIE].value if SESSION_COOKIE in cookie else ""
        return value if re.fullmatch(r"[0-9a-f]{64}", value) else ""

    def _session_cookie(self, key: str, age: int) -> None:
        self._set_cookie = f"{SESSION_COOKIE}={key}; Path=/; Max-Age={age}; HttpOnly; SameSite=Strict"
        if self._origin.startswith("https://"):
            self._set_cookie += "; Secure"

    def _issue_session(self) -> str:
        self.server.sessions.revoke(self._cookie_key(), self._origin)
        key, csrf = self.server.sessions.issue(self._origin)
        self._session_cookie(key, SESSION_TTL)
        return csrf

    def _project(self, project_id: str) -> ProjectRecord:
        if not PROJECT_ID.fullmatch(project_id):
            raise RequestError(400, "error.invalid_project")
        project = self.server.jobs.engine.store.get_project(project_id)
        if project is None or not _user_project(project, self.server.jobs.engine.paths):
            raise RequestError(404, "error.project_removed")
        return project

    def _project_routing_configurable(self, project: ProjectRecord) -> bool:
        engine = self.server.jobs.engine
        folders = self.server.onboarding.folders
        if engine.store._read_only or folders is None:
            return False
        try:
            folder = Path(project.canonical_path).relative_to(folders.root.resolve())
            binding = folders.bind(folder.as_posix())
            path = (folders.root / binding["path"]).resolve()
            existing = engine.store.get_project_by_path(path)
            return bool(existing and existing.project_id == project.project_id
                        and not engine.project_overlaps_installed_source(path))
        except (FolderError, GitError, OSError, PolicyViolationError, StoreError, ValueError):
            return False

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
                    task = engine.store.get_task(item["task_id"], project_id=project.project_id)
                    if task is not None:
                        item["title"] = _text(task.description)
                        if issue := client_action_detail(task.error_message):
                            item["error_message"] = _text(issue)
                    if item["verified"]:
                        item["applied"] = _delivery_applied(engine, project, item)
                return {"project_id": project.project_id, "deliverables": deliverables}
            item = engine.inspect_deliverable(project_path, task_id, expected_project_id=project.project_id)
        except (StoreError, PolicyViolationError) as exc:
            raise RequestError(404, "error.deliverable_missing") from exc
        except (GitError, OSError, ValueError) as exc:
            raise RequestError(409, "error.deliverable_unverified") from exc
        payload = _deliverable_payload(item)
        task = engine.store.get_task(payload["task_id"], project_id=project.project_id)
        if task is not None:
            payload["title"] = _text(task.description)
        if payload["verified"]:
            payload["applied"] = _delivery_applied(engine, project, payload)
        if item.get("error_message"):
            payload["error_message"] = _text(item["error_message"])
        if item.get("excluded_files"):
            payload["excluded_files"] = redact_data(item["excluded_files"])
        return {"project_id": project.project_id, **payload, "proof": item["proof"]}

    def _preview_delivery(self, project: ProjectRecord, task_id: str) -> dict[str, Any]:
        selection = {}
        if self.command == "POST":
            data = self._read_json()
            if (set(data) != {"manifest_sha256", "include_excluded"}
                    or not self._valid_delivery_digest(data.get("manifest_sha256"))
                    or not self._valid_delivery_selection(data.get("include_excluded"))):
                raise RequestError(400, "error.deliverable_confirmation")
            selection = {"include_excluded": data["include_excluded"],
                         "expected_manifest_sha256": data["manifest_sha256"]}
        engine = self.server.jobs.engine
        try:
            item = engine.read_deliverable_patch(
                Path(project.canonical_path), task_id, limit=PREVIEW_BYTES, expected_project_id=project.project_id,
                include_checkout_changes=True, **selection,
            )
        except (StoreError, PolicyViolationError) as exc:
            raise RequestError(404, "error.deliverable_missing") from exc
        except (GitError, OSError, ValueError) as exc:
            raise RequestError(409, "error.deliverable_unverified") from exc
        return deliverable_preview_payload(item)

    @staticmethod
    def _valid_delivery_digest(value: object) -> bool:
        return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None

    @staticmethod
    def _valid_delivery_selection(value: object) -> bool:
        return (isinstance(value, list) and 0 < len(value) <= 200
                and all(isinstance(path, str) and path for path in value) and len(value) == len(set(value)))

    def _apply_delivery(self, project: ProjectRecord, task_id: str) -> dict[str, Any]:
        data = self._read_json()
        digest = data.get("manifest_sha256")
        basic = {"confirm", "manifest_sha256"}
        include = data.keys() == basic | {"include_excluded", "approval_sha256"}
        if ((data.keys() != basic and not include) or data.get("confirm") is not True
                or not self._valid_delivery_digest(digest)
                or (include and (not self._valid_delivery_selection(data.get("include_excluded"))
                                 or not self._valid_delivery_digest(data.get("approval_sha256"))))):
            raise RequestError(400, "error.deliverable_confirmation")
        selection = ({"include_excluded": data["include_excluded"],
                      "expected_include_sha256": data["approval_sha256"]} if include else {})
        engine = self.server.jobs.engine
        task = engine.store.get_task(task_id)
        if task is not None and task.project_id != project.project_id:
            raise RequestError(404, "error.deliverable_missing")
        try:
            return engine.apply_deliverable(
                Path(project.canonical_path), task_id, confirm=True, expected_manifest_sha256=digest,
                expected_project_id=project.project_id, **selection,
            )
        except (LeaseConflictError, PolicyViolationError, GitError, OSError, ValueError) as exc:
            raise RequestError(409, "error.deliverable_unverified") from exc
        except StoreError as exc:
            raise RequestError(404, "error.deliverable_missing") from exc

    def _discard_delivery(self, project: ProjectRecord, task_id: str) -> dict[str, Any]:
        data = self._read_json()
        digest = data.get("manifest_sha256")
        if (data.keys() != {"confirm", "manifest_sha256"} or data.get("confirm") is not True
                or not self._valid_delivery_digest(digest)):
            raise RequestError(400, "error.deliverable_confirmation")
        engine = self.server.jobs.engine
        try:
            captured = engine.paths.delivery_location(project.project_id, task_id).is_dir()
        except (OSError, ValueError):
            captured = False
        if not captured:
            raise RequestError(404, "error.deliverable_missing")
        try:
            return engine.discard_deliverable(
                Path(project.canonical_path), task_id, confirm=True, expected_manifest_sha256=digest,
                expected_project_id=project.project_id,
            )
        except (StoreError, PolicyViolationError) as exc:
            raise RequestError(409, "error.deliverable_not_discarded") from exc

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

    def _control_body(self, required: dict[str, type], optional: dict[str, type] | None = None) -> dict[str, Any]:
        optional = optional or {}
        if (not required and not self.headers.get_all("Content-Type")
                and self.headers.get_all("Content-Length") in (None, ["0"])):
            return {}
        data = self._read_json()
        fields = {**required, **optional}
        if (not required.keys() <= data.keys() <= fields.keys()
                or any(type(value) is not fields[key] for key, value in data.items())
                or self.server.token in json.dumps(data)):
            raise RequestError(400, "error.json")
        return data

    def _method(self, method: str) -> None:
        if self.command != method:
            raise RequestError(405, "error.method")

    def _require_writable_control(self) -> None:
        engine = self.server.jobs.engine
        if engine.store._read_only:
            raise RequestError(403, "error.setup_read_only")
        engine.require_control_context()

    @staticmethod
    def _maintenance_path(path: str) -> bool:
        return (path in {"/api/memory", "/api/logs", "/api/system/paths"}
                or path.startswith(("/api/memory/", "/api/logs/"))
                or re.fullmatch(r"/api/chats/[0-9a-f]{32}/clear-memory", path) is not None)

    def _query(self, *allowed: str) -> dict[str, str]:
        values = parse_qs(self.path.partition("?")[2], strict_parsing=True, keep_blank_values=True,
                          max_num_fields=len(allowed), errors="strict")
        if values.keys() - set(allowed) or any(len(items) != 1 for items in values.values()):
            raise RequestError(400, "error.json")
        return {key: items[0] for key, items in values.items()}

    def _maintenance_api(self, path: str, engine: OksokoEngine) -> dict | None:
        if path == "/api/system/paths":
            self._method("GET")
            self._query()
            return {"paths": engine.paths.describe(), "guidance": {
                "backup": "Stop services and back up config, data and state together, including SQLite sidecars.",
                "restore": "Preserve current data, restore into the original roots and use the matching version.",
                "uninstall": "Normal uninstall retains state. Preview any purge of verified unused directories.",
                "documentation": "docs/INSTALLATION.md",
            }}
        if path.startswith("/api/logs"):
            return self._journal_api(path, engine)
        if path.startswith("/api/chats/"):
            self._method("POST")
            self._query()
            data = self._control_body({"confirmed": bool}, {"project_id": str})
            if not data["confirmed"]:
                raise RequestError(400, "error.rejected")
            chat = path.split("/")[3]
            scope = (self._project(data["project_id"]).project_id if "project_id" in data
                     else self.server.conversations.memory_scope(chat))
            self.server.conversations.clear_memory(scope, chat)
            return {"cleared": True}
        return self._memory_api(path, engine)

    def _memory_api(self, path: str, engine: OksokoEngine) -> dict:
        if self.command == "DELETE" and (match := re.fullmatch(r"/api/memory/([^/]+)", path)):
            data = self._query("project_id", "layer", "confirmed")
            body = self._control_body({}, {"confirmed": bool, "project_id": str, "layer": str})
            confirmed = data.pop("confirmed", None)
            if data.keys() & body.keys() or (confirmed is not None and "confirmed" in body):
                raise RequestError(400, "error.json")
            data.update(body)
            layer = data.get("layer", "")
            engine.delete_memory(layer, unquote(match[1]), **self._memory_scope(data, layer),
                                 confirm=confirmed == "1" or data.get("confirmed") is True)
            return {"deleted": True}
        if path == "/api/memory" and self.command == "POST":
            self._query()
            data = self._control_body({"layer": str, "key": str, "value": str},
                                      {"expected_version": str, "project_id": str})
            layer = data["layer"]
            if redact_secrets(data["key"]) != data["key"]:
                raise RequestError(400, "error.rejected")
            value = redact_memory_value(data["key"], data["value"])
            entry = engine.set_memory(layer, data["key"], value, **self._memory_scope(data, layer),
                                      expected_version=data.get("expected_version"))
            return {"entry": redact_memory_entries([entry])[0]}
        if match := re.fullmatch(r"/api/memory/conflicts/([^/]+)/resolve", path):
            self._method("POST")
            self._query()
            data = self._control_body({"project_id": str, "action": str})
            return {"conflict": engine.resolve_memory_conflict(match[1], data["action"],
                                                               **self._memory_scope(data, "workspace"))}
        self._method("GET")
        if path == "/api/memory/conflicts":
            data = self._query("project_id", "status")
            return {"conflicts": engine.list_memory_conflicts(**self._memory_scope(data, "workspace"),
                                                              status=data.get("status", "pending"))}
        if path not in {"/api/memory", "/api/memory/export"}:
            raise RequestError(404, "error.page_missing")
        export = path.endswith("/export")
        data = self._query("project_id") if export else self._query("project_id", "layer", "query")
        layer = data.get("layer")
        if layer is not None and layer not in MEMORY_LAYERS:
            raise RequestError(400, "error.json")
        if "query" in data:
            hits = engine.search_memory(data["query"], **self._memory_scope(data, "workspace"))
            return {"results": [hit for hit in hits if layer is None or hit["layer"] == layer]}
        entries = []
        layers = MEMORY_LAYERS if "project_id" in data else ("personal", "conversation")
        for name in ([layer] if layer else layers):
            entries.extend({**row, "layer": name} for row in engine.export_memory(name, **self._memory_scope(data, name)))
        if export:
            self._download_name = "memory.json"
        return {"entries": entries}

    def _memory_scope(self, data: dict, layer: str) -> dict:
        project = self._project(data["project_id"]) if "project_id" in data else None
        if layer == "personal" or (layer == "conversation" and project is None):
            return {}
        if project is None:
            raise RequestError(400, "error.invalid_project")
        return {"project_path": Path(project.canonical_path), "workspace_id": project.project_id}

    def _journal_api(self, path: str, engine: OksokoEngine) -> dict | None:
        if path == "/api/logs/prune":
            self._method("POST")
            self._query()
            data = self._control_body({"before": str, "confirm": bool}, {"project_id": str})
            project = self._project(data["project_id"]) if "project_id" in data else None
            return engine.prune_logs(project_path=Path(project.canonical_path) if project else None,
                                     before=data["before"], confirm=data["confirm"])
        self._method("GET")
        if path not in {"/api/logs", "/api/logs/export"}:
            raise RequestError(404, "error.page_missing")
        export = path.endswith("/export")
        fields = ("since",) if export else ("type", "after_id", "limit")
        data = self._query("project_id", "task_id", "all_projects", *fields)
        if "all_projects" in data:
            if data["all_projects"] != "1" or "project_id" in data:
                raise RequestError(400, "error.invalid_project")
            project_path = None
        else:
            project_path = Path(self._project(data.get("project_id", "")).canonical_path)
        if export:
            with tempfile.TemporaryDirectory() as directory:
                out = Path(directory) / "journal.jsonl"
                engine.export_logs(project_path=project_path, task_id=data.get("task_id"), since=data.get("since"), out=out)
                with out.open("rb") as stream:
                    self._download_name = "journal.jsonl"
                    self._send_headers(200, "application/x-ndjson")
                    try:
                        for line in stream:
                            self.wfile.write(line.replace(self.server.token.encode(), b"[REDACTED]"))
                    except OSError:
                        return None
            return None
        limit = int(data.get("limit", 50))
        if not 1 <= limit <= 500:
            raise RequestError(400, "error.json")
        events = engine.list_events(project_path=project_path, event_type=data.get("type"), task_id=data.get("task_id"),
                                    after_id=int(data.get("after_id", 0)), limit=limit)
        return {"events": [redacted_journal_event(event) for event in events],
                "next_after_id": events[-1]["event_id"] if len(events) == limit else None}

    def _connectors_api(self, path: str) -> dict[str, Any]:
        if path == "/api/connectors/status":
            self._method("GET")
            query = self.path.partition("?")[2]
            scope = ("", "")
            if query:
                values = parse_qs(query, strict_parsing=True, keep_blank_values=True, max_num_fields=1)
                if values.keys() != {"project_id"}:
                    raise RequestError(400, "error.json")
                project = self._project(values["project_id"][0])
                scope = (project.canonical_path, project.project_id)
            return self.server.connector_status(*scope)

        self._method("POST")
        if path != self.path:
            raise RequestError(400, "error.rejected")
        self._require_writable_control()
        if path == "/api/connectors/custom-api/hosts":
            hosts = self._control_body({"hosts": list})["hosts"]
            if len(hosts) > 16 or any(type(host) is not str or not 1 <= len(host) <= 253 for host in hosts):
                raise RequestError(400, "error.connector_hosts")
            try:
                hosts = self.server.configure_custom_api_hosts(hosts)
            except (ValueError, ConnectorError):
                raise RequestError(400, "error.connector_hosts") from None
            return {"hosts": hosts, "lifetime": "panel_process"}

        registry = self.server.connector_registry()
        if path == "/api/connectors/grant":
            data = self._control_body({**CONNECTOR_REQUEST, "granted": bool})
        elif path in {"/api/connectors/preview", "/api/connectors/execute"}:
            optional = {"approval_token": str} if path == "/api/connectors/execute" else {}
            data = self._control_body({**CONNECTOR_REQUEST, "params": dict}, optional)
        else:
            raise RequestError(404, "error.page_missing")
        project = self._project(data["project_id"])
        scope = (project.canonical_path, project.project_id, data["connector"], data["action"])
        try:
            if path == "/api/connectors/grant":
                change = registry.allow if data["granted"] else registry.revoke
                change(*scope)
                return {"granted": data["granted"]}
            if path == "/api/connectors/preview":
                preview, approval = registry.preview(*scope, data["params"])
                result = {"preview": redact_data(preview), "requires_approval": approval is not None}
                if approval is not None:
                    result.update(approval_token=f"{approval.token}.{approval.digest}",
                                  expires_in_seconds=approval.expires_in_seconds)
                return result
            confirmation = {}
            if "approval_token" in data:
                token = data["approval_token"]
                if not re.fullmatch(r"[0-9a-f]{64}\.[0-9a-f]{64}", token):
                    raise ConnectorError("Malformed connector approval")
                key, digest = token.split(".")
                confirmation = {"approval_token": key, "approval_digest": digest}
            return {"result": redact_data(registry.execute(*scope, data["params"], **confirmation))}
        except ConnectorError:
            raise RequestError(400, "error.connector_request") from None

    def _media_extract(self, project_id: str) -> dict[str, Any]:
        self._method("POST")
        self._require_writable_control()
        project = self._project(unquote(project_id))
        data = self._control_body({"relative_path": str, "action": str})
        action = data["action"]
        if action not in MEDIA_ACTIONS:
            raise RequestError(400, "error.json")
        method, result_key = MEDIA_ACTIONS[action]
        try:
            extractor = MediaExtractor(project.canonical_path)
            result = getattr(extractor, method)(data["relative_path"])
        except MediaPipelineError as exc:
            error = {"missing_tool": "error.media_tool", "timeout": "error.media_timeout"}
            raise RequestError(400, error.get(exc.code, "error.media_extract")) from None
        return {"action": action, result_key: redact_data(result)}

    def _access_api(self, path: str) -> None:
        if self.path != path:
            raise RequestError(400, "error.rejected")
        if path == "/api/access/pair":
            self._method("POST")
            data = self._control_body({"code": str}, {"session": bool})
            if not self.server.pairing.exchange(data["code"]):
                raise RequestError(401, "error.pair_invalid")
            payload = {"access_key": self.server.token}
            if data.get("session"):
                payload["csrf_token"] = self._issue_session()
            self._json(200, payload, pairing_exchange=True)
            return
        if path == "/api/auth/session" and self.command == "GET":
            csrf = self.server.sessions.csrf(self._cookie_key(), self._origin)
            if csrf is None:
                raise RequestError(401, "error.access_required")
            self._json(200, {"csrf_token": csrf})
            return
        self._method("POST")
        self._control_body({})
        if path == "/api/access/pair-code":
            self._json(200, self.server.pairing.mint())
        elif path == "/api/auth/session":
            self._json(200, {"csrf_token": self._issue_session()})
        else:
            self.server.sessions.revoke(self._cookie_key(), self._origin)
            self._session_cookie("", 0)
            self._json(200, {"logged_out": True})

    def _signin_api(self, path: str, *, include_outcome: bool = True) -> tuple[int, dict[str, Any]]:
        flows = self.server.auth_flows
        def present(payload: dict[str, Any]) -> dict[str, Any]:
            if not include_outcome:
                return payload
            result = self._signin_result(flows.result(payload), self._requested_language())
            return {**payload, "result": result}
        if path == SIGNIN_PATH:
            self._method("POST")
            data = self._control_body({"provider": str}, {"profile": str})
            payload = flows.start(data["provider"], data.get("profile"))
            return 202, present(payload)
        match = SIGNIN_FLOW_PATH.fullmatch(path)
        if match is None or not FLOW_ID.fullmatch(match[1]):
            raise RequestError(404, "error.page_missing")
        if match[2]:
            self._method("POST")
            payload = flows.submit_code(match[1], self._control_body({"code": str})["code"])
            return 200, present(payload)
        if self.command == "DELETE":
            self._control_body({})
            payload = flows.cancel(match[1])
            return 200, present(payload)
        self._method("GET")
        self._control_body({})
        payload = flows.status(match[1])
        return 200, present(payload)

    @staticmethod
    def _signin_result(payload: dict[str, Any], lang: str) -> dict[str, Any]:
        if payload.get("state") == "pending":
            signed_in = admitted = False
            code = "pending"
        else:
            signed_in = payload.get("signed_in") is True
            admitted = payload.get("admitted") is True
            code = payload.get("code") or (
                "flow_expired" if payload.get("state") == "expired" else
                "signin_failed" if not signed_in else "billing_unverified"
            )
        key = "signin." + (code if code in {"pending", "verified", "sign_in_required", "billing_unverified",
                                            "paid_session", "routing_policy", "verification_failed",
                                            "verification_timeout", "signin_failed", "unknown_profile", "not_allowed",
                                            "flow_expired"}
                            else "signin_failed")
        return {"signed_in": signed_in, "admitted": admitted, "code": code, "message": translate(lang, key)}

    @staticmethod
    def _localized_verify(payload: dict[str, Any], lang: str) -> dict[str, Any]:
        results = []
        for item in payload.get("providers", []):
            reason = item.get("reason")
            action = _next_action(reason, item.get("installed"), item.get("authenticated"))
            code = reason
            if code is None and item.get("admitted") is True:
                code = "not_allowed" if item.get("routing_allowed") is False else "verified"
                action = _next_action(code, True, None)
            key = "signin." + (code if code in {
                "verified", "sign_in_required", "billing_unverified", "paid_session", "routing_policy",
                "verification_failed", "verification_timeout", "unknown_profile", "not_allowed",
            } else "verification_failed")
            kind = item.get("agent")
            message = (_agent_reason_text(lang, kind, reason, action, settings=item.get("conflicting_settings", ()))
                       if action in {"install", "signin"} or reason == "settings_override" else translate(lang, key))
            results.append({**item, "next_action": action, "message": message})
        return {**payload, "providers": results}

    def _refresh_verified_quotas(self, results: list[dict[str, Any]]) -> None:
        jobs = self.server.jobs
        names = [item["name"] for item in results if item.get("admitted") and item.get("routing_allowed")]
        if not names or jobs.engine.store._read_only:
            return
        with jobs.quota_refresh:
            jobs.engine.refresh_quotas(names, refresh_shared_seats=True)

    def _doctor_api(self, engine: OksokoEngine, lang: str = DEFAULT_LANGUAGE) -> dict[str, Any]:
        query = self._query("project_id")
        project = self._project(query["project_id"]) if "project_id" in query else None
        with self.server._config_lock:
            engine.refresh_config()
            engine.registry.discover_optional_clis()
        status = self.server.onboarding.status(include_discovery=True, project=project)
        setup = status["setup_check"]
        tools = dict(setup["tools"])
        for name, item in status["optional_provider_discovery"]["providers"].items():
            tools[name] = {"status": item["client_status"], "path": item["cli_path"]}
        for name in INSTALL_PAGES.keys() - tools.keys():
            executable = find_executable_on_path(name)
            tools[name] = {"status": "found" if executable else "missing", "path": executable}
        providers = [{key: item.get(key) for key in ("name", "installed", "authenticated", "reason")}
                     for item in status["providers"]]
        cards = self._agent_status(engine, project, lang, onboarding=status)["agents"]
        provider_guidance = [
            {"name": card["id"], "reason": card["reason"], "next_action": card["next_action"],
             "message": card["blockers"][0]["text"] if card["blockers"] else translate(lang, "agent.reason.ready")}
            for card in cards
        ]
        return redact_data({
            "ok": True,
            "host": {**get_platform().info(), **setup["platform"]},
            "tools": tools,
            "store": {"read_only": engine.store._read_only, "workspaces": len(status["workspaces"])},
            "providers": providers,
            "provider_guidance": provider_guidance,
        })

    def _adapter_config_api(self, engine: OksokoEngine) -> dict[str, Any]:
        if self.command == "GET":
            self._control_body({})
            config = load_global_config(engine.paths)
            local = config.adapter_configs.get(OLLAMA_ADAPTER, {})
            base_url = local.get("base_url", DEFAULT_OLLAMA_URL)
            try:
                ollama_origin(base_url)
            except OllamaDiscoveryError:
                base_url = DEFAULT_OLLAMA_URL
            return {"adapters": {
                "ollama": {
                    "base_url": base_url,
                    "model": _text(local.get("model"), 256) if isinstance(local.get("model"), str) else "",
                    "max_concurrency": local.get("max_concurrent_requests", local.get("max_concurrency", 1)) or 1,
                    "max_model_memory_gb": local.get("max_model_memory_gb"),
                },
                **{name: api_adapter_settings(name, config.adapter_configs.get(name, {})) for name in API_ADAPTERS},
            }}
        self._method("POST")
        data = self._read_json()
        provider = data.pop("provider", None)
        if (not isinstance(provider, str) or provider not in {"ollama", *API_ADAPTERS}
                or self.server.token in json.dumps(data) or type(data.get("model")) is not str
                or not data["model"] or redact_secrets(data["model"]) != data["model"]):
            raise RequestError(400, "error.setup_request")
        is_local = provider == "ollama"
        name = OLLAMA_ADAPTER if is_local else provider
        if is_local:
            if (not {"base_url", "model"} <= data.keys() <= {
                    "base_url", "model", "max_concurrency", "max_model_memory_gb"}
                    or ("max_concurrency" in data and type(data["max_concurrency"]) is not int)
                    or ("max_model_memory_gb" in data and type(data["max_model_memory_gb"]) not in (int, float))):
                raise RequestError(400, "error.setup_request")
            settings = {**data, "base_url": ollama_origin(data["base_url"]) + "/v1"}
        else:
            if data.keys() != {"model", "api_key_env"}:
                raise RequestError(400, "error.setup_request")
            settings = api_adapter_settings(name, data)
        with self.server._config_lock:
            previous = engine.registry.get(name)
            kind = OpenAICompatLocalAdapter if is_local else API_ADAPTERS[name]
            if previous is not None and type(previous) is not kind:
                raise RequestError(409, "error.rejected")

            def save(config: GlobalConfig) -> GlobalConfig:
                nonlocal local_adapter
                if name in config.registered_plugins:
                    raise RequestError(409, "error.rejected")
                if is_local:
                    old = config.adapter_configs.get(name, {})
                    local_settings = {key: old[key] for key in (
                        "max_request_bytes", "max_response_bytes", "model_memory_gb",
                    ) if key in old}
                    local_settings.update(settings)
                    try:
                        local_adapter = (previous.with_settings(**local_settings) if previous is not None
                                         else OpenAICompatLocalAdapter(name, **local_settings))
                    except SecurityError:
                        raise RequestError(400, "error.setup_request") from None
                    config.adapter_configs[name] = {"enabled": True, **local_settings}
                else:
                    config.adapter_configs[name] = settings
                return config

            local_adapter = None
            updated = update_global_config(engine.paths, save)
            if local_adapter is not None:
                engine.registry.register(local_adapter)
            else:
                engine.registry.configure_builtin_api(name, settings)
            engine.config = engine.router.config = updated
            self.server.onboarding.forget_verification(name)
        return {"provider": provider, **settings}

    @staticmethod
    def _opencode_model_status(engine: OksokoEngine, pin: str, *, fresh: bool = False) -> dict[str, Any]:
        adapter = engine.registry.get("opencode")
        if adapter is None:
            config = load_global_config(engine.paths)
            if "opencode" not in config.disabled_adapters:
                adapter = OpenCodeAdapter()
                adapter.binary_override = config.opencode_binary
        elif not engine.registry.is_enabled("opencode"):
            adapter = None
        if isinstance(adapter, OpenCodeAdapter) and adapter.uses_free_model_catalog:
            deadline = time.monotonic() + (12.0 if fresh else 2.0)
            # The cache is keyed to the executable identity (resolved path and file stamp), so an
            # upgraded or replaced CLI is never reported with a catalog verified for another one.
            identity = adapter.executable_identity()
            cached = getattr(adapter, "_panel_free_models_cache", None)
            now = time.monotonic()
            if now >= deadline:
                models = ()
            elif (not fresh and identity is not None and isinstance(cached, tuple) and len(cached) == 3
                    and cached[0] > now and cached[1] == identity):
                models = cached[2]
            else:
                # The card status endpoint must stay responsive even when a fresh
                # OpenCode install has to fetch its catalog slowly. The dedicated
                # model endpoint (fresh=True) can wait longer for a live probe.
                # Models are listed only after the same `run` isolation preflight as execution.
                verified, models = adapter.verified_free_models(timeout=deadline - now)
                finished = time.monotonic()
                if finished >= deadline:
                    models = ()
                else:
                    adapter._panel_free_models_cache = (finished + 30.0, verified or identity, models)
        else:
            models = ()
        return {
            "pin": pin,
            "pin_available": pin in models,
            "macos": get_platform().os_family == "macos",
            "free_available": bool(models),
            "free_models": list(models),
        }

    def _opencode_models_api(self, engine: OksokoEngine) -> dict[str, Any]:
        engine.refresh_config()
        if self.command == "GET":
            self._control_body({})
            config = load_global_config(engine.paths)
            status = self._opencode_model_status(engine, config.opencode_model, fresh=True)
        else:
            self._method("POST")
            self._require_writable_control()
            model = self._control_body({"model": str})["model"]
            try:
                validate_model_pin(model)
            except ValueError as exc:
                raise RequestError(400, "error.opencode_model") from exc
            status = self._opencode_model_status(engine, model, fresh=True)
            if model != "default" and not status["pin_available"]:
                raise RequestError(400, "error.opencode_model")
            update_global_config(engine.paths, lambda config: replace(config, opencode_model=model))
        return {**status, "history": OpenCodeModelHistory(engine.paths.state_dir).read()}

    def _agent_status(
        self, engine: OksokoEngine, project: ProjectRecord | None, lang: str,
        *, onboarding: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self.server._config_lock:
            engine.refresh_config()
            if onboarding is None:
                engine.registry.discover_optional_clis()
            config = load_global_config(engine.paths)
        onboarding = onboarding or self.server.onboarding.status(include_discovery=True, project=project)
        checks = {item["name"]: item for item in onboarding["providers"]}
        setup = self.server.setup_wizard.status(onboarding_status=onboarding)
        cards = setup["providers"]
        optional = {item["id"]: item["installed"] for item in setup["optional_providers"]}
        native_names = {card["id"] for card in cards}
        for name in dict.fromkeys((*INSTALL_PAGES, *API_ADAPTERS, *config.auth_profiles)):
            if name in native_names or name == "ollama":
                continue
            check = checks.get(name, {})
            kind = config.auth_profiles.get(name, {}).get("provider", name)
            adapter = engine.registry.get(name)
            detected = optional.get(kind, False) or check.get("installed") is True
            if name in API_ADAPTERS and type(adapter) is API_ADAPTERS[name]:
                detected = detected or adapter.is_installed()
            elif name in INSTALL_PAGES and not detected and check.get("installed") is not False:
                is_installed = getattr(adapter, "is_installed", None)
                detected = is_installed() if is_installed is not None else bool(find_executable_on_path(kind))
            auth = check.get("authenticated")
            ready = check.get("admitted", False) and check.get("allowed", False)
            state = ("missing" if not detected else "sign_in" if auth is False else
                     "ready" if ready else "blocked" if check.get("admitted") else "unchecked")
            cards.append({"id": name, "kind": kind, "detected": detected, "authenticated": auth,
                          "ready": ready, "state": state,
                          "checkable": adapter is not None and check.get("reason") not in {
                              "unknown_profile", "disabled", "discovery_only",
                          }})
        names = [card["id"] for card in cards]
        billing_evidence = self.server.onboarding.routing_evidence(names, config.billing_acks)
        quotas = self.server.jobs.quota_state(project, expert=True, provider_names=names,
                                             billing_evidence=billing_evidence)
        quota_rows = quotas["quotas"]
        expert = quotas["expert"]
        candidates = expert["quota_candidates"]
        threshold = expert["hard_quota_threshold_pct"]
        quota_by_name = {item["name"]: item for item in quota_rows}

        def _quota_for(agent_name: str) -> dict[str, Any] | None:
            direct = quota_by_name.get(agent_name)
            if direct is not None:
                return direct
            prefix = f"{agent_name} · "
            matches = [item for item in quota_rows if str(item.get("name", "")).startswith(prefix)]
            if not matches:
                return None
            numeric = [
                item for item in matches
                if isinstance(item.get("remaining_pct"), (int, float)) and not isinstance(item.get("remaining_pct"), bool)
            ]
            if numeric:
                return min(numeric, key=lambda item: float(item["remaining_pct"]))
            return matches[0]

        agents = []
        for card in cards:
            name = card["id"]
            check = checks.get(name, {})
            binding = self.server.onboarding.verified_billing_binding(name)
            account_binding = self.server.onboarding.verified_account_binding(name)
            if not isinstance(binding, str) or not re.fullmatch(r"[0-9a-f]{64}", binding):
                binding = None
            if not isinstance(account_binding, str) or not re.fullmatch(r"[0-9a-f]{64}", account_binding):
                account_binding = None
            allowed = check.get("allowed", False)
            if project is not None:
                allowed = name in project.allowed_providers
            quota = _quota_for(name)
            reason = check.get("reason")
            candidate = candidates.get(name, {})
            usable = candidate.get("usable_pct")
            route_status = candidate.get("status")
            quota_status = quota["status"] if quota else "unknown"
            quota_reason = {
                "hard_quota_threshold": "quota_below_threshold",
                "shared_pool_exhausted": "quota_exhausted",
                "reserved_for_critical": "quota_reserved",
                "auth_required": "sign_in_required",
                "offline": "provider_offline",
                "policy_excluded": "routing_policy",
                "hard_quota_unknown": "quota_stale" if quota_status == "stale" else "quota_unknown",
            }.get(route_status)
            telemetry_exception = (route_status == "hard_quota_unknown"
                                   and candidate.get("explicit_only") and engine._no_percentage_telemetry(name))
            if not allowed and reason is None:
                reason = "project_excluded" if project is not None else "not_allowed"
            route_eligible = bool(candidate.get("eligible") or telemetry_exception)
            model_status = self._opencode_model_status(engine, config.opencode_model) if name == "opencode" else None
            if model_status is not None and not model_status["free_available"]:
                route_eligible = False
                reason = reason or "provider_unavailable"
            if reason is None and not route_eligible:
                reason = quota_reason or route_status or "provider_unavailable"
            if not card.get("detected"):
                reason = "api_key_required" if name in API_ADAPTERS else "provider_unavailable"
            elif reason == "billing_unverified" and check.get("installed") is None:
                reason = "unchecked"
            action = "none" if reason == "api_key_required" else _next_action(
                reason, card.get("detected"), check.get("authenticated"))
            if action == "confirm_billing" and binding is None:
                action = "verify"
            routable = bool(card.get("detected") and check.get("admitted") and allowed and route_eligible)
            blockers = [] if routable else [{
                "code": reason or action,
                "text": _agent_reason_text(lang, card["kind"], reason, action, usable, threshold,
                                           check.get("conflicting_settings", ())),
            }]
            agents.append({
                **card, "id": _text(name), "kind": _text(card["kind"]),
                "allowed": allowed, "reason": reason,
                "admitted": check.get("admitted", False),
                "quota": {**quota, "usable_pct": usable, "hard_threshold_pct": threshold,
                          "telemetry_exception": telemetry_exception} if quota else None,
                "blockers": blockers, "next_action": action, "routable": routable,
                **({"registration": binding_value} if project and routable
                   and isinstance((binding_value := engine.registration_binding(name)), str)
                   and re.fullmatch(r"[0-9a-f]{64}", binding_value) else {}),
                "explicit_only": bool(candidate.get("explicit_only")),
                **({"chat_only_note": translate(lang, "agent.grok_chat_only")} if card["kind"] == "grok" else {}),
                "can_acknowledge_billing": binding is not None, "billing_binding": binding,
                "account_binding": account_binding,
                "billing_acknowledged": name in config.billing_acks,
                "removable": name in config.auth_profiles,
                "label": _text(config.auth_profiles.get(name, {}).get("label")),
                "configurable": name in API_ADAPTERS,
                **({"opencode_models": model_status} if model_status is not None else {}),
                "enabled": name not in config.disabled_adapters,
                "install": (self.server.provider_installer.status(card["kind"])
                            if card["state"] == "missing" and card["kind"] in INSTALL_PAGES else None),
            })
        return {"agents": agents, "clock_skew_suspected": quotas["clock_skew_suspected"],
                "codex_quota_conflict": bool(expert.get("codex_quota_conflict")),
                "codex_quota_seat_scope_unverified": bool(expert.get("codex_quota_seat_scope_unverified")),
                "ollama_install": self.server.provider_installer.status("ollama"),
                "ollama_installed": bool(find_executable_on_path("ollama"))}

    def _agents_api(self, path: str, engine: OksokoEngine) -> tuple[int, dict[str, Any]]:
        if path == SIGNIN_PATH:
            with self.server._config_lock:
                return self._signin_api(path)
        if path.startswith(SIGNIN_PATH + "/"):
            return self._signin_api(path)
        if path == ADAPTER_CONFIG_PATH:
            return 200, self._adapter_config_api(engine)
        if path == "/api/agents/opencode/models":
            return 200, self._opencode_models_api(engine)
        if path == "/api/agents/status":
            self._method("GET")
            self._control_body({})
            query = self._query("project_id")
            project = self._project(query["project_id"]) if "project_id" in query else None
            return 200, self._agent_status(engine, project, self._requested_language())
        if install := AGENT_INSTALL_PATH.fullmatch(path):
            installer = self.server.provider_installer
            if self.command == "GET":
                self._control_body({})
                return 200, installer.status(install[1])
            self._method("POST")
            data = self._control_body({}, {"confirmed": bool, "recheck": bool})
            if data == {"recheck": True}:
                return 200, installer.recheck(install[1])
            if data.keys() != {"confirmed"}:
                raise RequestError(400, "error.json")
            return 202, installer.start(install[1], confirmed=data["confirmed"])
        if toggle := AGENT_TOGGLE_PATH.fullmatch(path):
            self._method("POST")
            profile = unquote(toggle[1])
            if not ADAPTER_NAME_RE.fullmatch(profile):
                raise RequestError(400, "error.rejected")
            data = self._control_body({"enabled": bool})
            enabled = data["enabled"]

            def toggle_agent(current: GlobalConfig) -> GlobalConfig:
                known = (
                    set(INSTALL_PAGES) | set(API_ADAPTERS)
                    | set(engine.registry.names())
                    | set(current.auth_profiles)
                    | set(current.adapter_configs)
                    | set(current.registered_plugins)
                    | set(current.allowed_providers)
                    | set(current.disabled_adapters)
                )
                if profile not in known:
                    raise RequestError(404, "error.page_missing")
                disabled = set(current.disabled_adapters)
                if enabled:
                    disabled.discard(profile)
                else:
                    disabled.add(profile)
                return replace(current, disabled_adapters=sorted(disabled))

            with self.server._config_lock:
                update_global_config(engine.paths, toggle_agent)
                engine.refresh_config()
            return 200, {"profile": profile, "enabled": enabled}
        if path == "/api/agents/billing-ack":
            self._method("POST")
            data = self._control_body({"profile": str, "binding": str, "confirmed": bool})
            with self.server._config_lock:
                return 200, acknowledge_profile_billing(engine, **data)
        if path == "/api/agents/billing-revoke":
            self._method("POST")
            profile = self._control_body({"profile": str})["profile"]
            if not ADAPTER_NAME_RE.fullmatch(profile):
                raise RequestError(400, "error.rejected")
            with self.server._config_lock:
                set_billing_ack(engine.paths, profile, None)
            return 200, {"profile": profile, "billing_ack": False}
        if path == "/api/agents/profiles/create-clean":
            self._method("POST")
            data = self._control_body({"provider": str}, {"name": str, "label": str})
            with self.server._config_lock:
                profile = create_clean_profile(engine, **data)
            return 201, {key: _text(profile[key]) for key in ("name", "provider", "label")}
        if profile_path := AGENT_PROFILE_PATH.fullmatch(path):
            self._method("DELETE")
            name = unquote(profile_path[1])
            if not PROFILE_NAME_RE.fullmatch(name) or not self._control_body({"confirmed": bool})["confirmed"]:
                raise RequestError(400, "error.rejected")
            with self.server._config_lock:
                try:
                    result = engine.remove_auth_profile(name, confirm=True)
                except KeyError:
                    raise RequestError(404, "error.page_missing") from None
                self.server.onboarding.forget_verification(name)
            return 200, result
        raise RequestError(404, "error.page_missing")

    def _task_control_api(self, engine: OksokoEngine, match: re.Match[str]) -> dict[str, Any]:
        self._method("POST")
        self._control_body({})
        project = self._project(unquote(match[1]))
        task_id = unquote(match[2])
        task = engine.store.get_task(task_id, project_id=project.project_id)
        if task is None:
            raise RequestError(404, "error.job_missing")
        project_path = Path(project.canonical_path)
        if match[3] == "cancel":
            task = engine.cancel_task(task_id, project_path=project_path)
        elif task.role is Role.DIRECTOR and task.status in {
            TaskStatus.PENDING, TaskStatus.PAUSED_QUOTA, TaskStatus.BLOCKED, TaskStatus.LEASED, TaskStatus.RUNNING,
        }:
            engine.resume_project(project_path, task_id=task_id)
            task = engine.store.get_task(task_id, project_id=project.project_id)
            if task is None:
                raise RequestError(404, "error.job_missing")
        return {"task_id": task_id, "status": task.status.value}

    def _read_submission(self) -> tuple[ProjectRecord, str, dict[str, Any]]:
        data = self._read_json()
        first_task = data.pop("first_task", False)
        registration = data.pop("first_registration", None) if first_task is True else None
        account_binding = data.pop("first_account_binding", None) if first_task is True else None
        if (type(first_task) is not bool or (registration is not None and not isinstance(registration, str))
                or (account_binding is not None and not isinstance(account_binding, str))):
            raise RequestError(400, "error.submission")
        if (not {"project_id", "prompt"} <= data.keys() <= {
                "project_id", "prompt", "provider", "scope", "model", "effort", "priority",
            }
                or not all(isinstance(value, str) for value in data.values())
                or data.get("scope", SUBMISSION_SCOPES[0]) not in SUBMISSION_SCOPES):
            raise RequestError(400, "error.submission")
        prompt = data["prompt"]
        _validate_project_prompt(prompt)
        if any(self.server.token in value for value in data.values()):
            raise RequestError(400, "error.key_in_prompt")
        found = self.server.jobs.engine.store.get_project_and_directory(self._project(data["project_id"]).project_id)
        if found is None:
            raise RequestError(404, "error.project_removed")
        project, directory_identity = found
        provider = data.get("provider")
        if provider is not None and provider not in project.allowed_providers:
            raise RequestError(400, "error.provider_not_allowed")
        options = {key: data[key] for key in ("provider", "scope", "model", "effort") if key in data}
        options["priority"] = TaskPriority(data.get("priority", TaskPriority.NORMAL.value))
        options["directory_identity"] = directory_identity
        if first_task:
            if not provider:
                raise RequestError(409, "error.project_policy")
            verified_account = self.server.onboarding.verified_account_binding(provider)
            if (not isinstance(verified_account, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", verified_account)
                    or account_binding != verified_account):
                raise RequestError(409, "error.project_policy")
            options["first_task"] = True
            if registration is not None:
                options["first_registration"] = registration
            if account_binding is not None:
                options["first_account_binding"] = account_binding
        for key in ("model", "effort"):
            validate_option_operand(options.get(key), key)
        return project, prompt.strip(), options

    def _chat_api(self, lang: str) -> tuple[int, dict[str, Any]]:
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
            if not data.keys() <= {"workspace_id", "chat_id"} or not all(isinstance(value, str) for value in data.values()):
                raise RequestError(400, "error.workspace_optional")
            return 201, {"chat": service.create_chat(**data)}

        if match is None:
            raise RequestError(404, "error.chat_missing")
        chat_id, action = match.groups()
        if self.command == "GET" and not action:
            return 200, {"chat": service.get_chat(chat_id, workspace_id=workspace_id)}
        if self.command == "POST" and action == "/messages":
            data = self._read_json()
            # A project chat names its project; send() refuses a chat filed elsewhere.
            if (not {"text", "request_id"} <= data.keys() <= {"text", "request_id", "workspace_id", "clean_context"}
                    or not all(isinstance(value, str) for key, value in data.items() if key != "clean_context")
                    or type(data.get("clean_context", False)) is not bool):
                raise RequestError(400, "error.message_request")
            if self.server.token in data["text"]:
                raise RequestError(400, "error.key_in_message")
            return 200, {"chat": service.send(chat_id, data["text"], data["request_id"],
                                              workspace_id=data.get("workspace_id"), lang=lang,
                                              clean_context=data.get("clean_context", False))}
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

    def _project_work_folder(self, project: ProjectRecord) -> str | None:
        work = self.server.work
        if work is None:
            return None
        try:
            path = Path(project.canonical_path).relative_to(work.folders.root.resolve()).as_posix()
            return work.folders.bind(path)["path"]
        except (FolderError, OSError, RuntimeError, ValueError):
            return None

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
            if action == "/cancel" and (not data or data.keys() == {"delete_copy"} and data["delete_copy"] is True):
                return 200, {"job": service.cancel(key, delete_copy=bool(data))}
            if action == "/resume" and (
                not data or (data.keys() <= {"confirm", "digest"} and type(data.get("confirm", False)) is bool)
            ):
                result = service.resume(key, confirm=bool(data.get("confirm", False)), digest=data.get("digest"))
                return 200, ({"preview": result} if result.get("preview") else {"job": result})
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
            if not isinstance(data, dict) or self.server.token in json.dumps(data):
                raise RequestError(400, "error.onboarding_request")
            refresh_quota = data.pop("refresh_quota", False)
            if not isinstance(refresh_quota, bool):
                raise RequestError(400, "error.onboarding_request")
            project = None
            if "project_id" in data:
                project_id = data.pop("project_id")
                if not isinstance(project_id, str):
                    raise RequestError(400, "error.invalid_project")
                project = self._project(project_id)
            result = service.verify(data, project=project)
            if refresh_quota:
                self._refresh_verified_quotas(result["providers"])
            return 200, self._localized_verify(result, self._requested_language())
        if path == "/api/onboarding/plan" and self.command == "POST":
            return 200, {"plan": service.plan(self._read_json())}
        if path == "/api/onboarding/complete" and self.command == "POST":
            self._require_writable_control()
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
        settings = configs.get(provider or OLLAMA_ADAPTER, {})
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
                return 200, self._present_setup(setup.status())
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
                payload = setup.verify_providers(data)
                verification = self._localized_verify({"providers": payload.pop("verification", [])}, lang)["providers"]
                self._refresh_verified_quotas(verification)
                checks = {item["name"]: item for item in verification}
                payload["providers"] = [{**item, **checks.get(item["id"], {})} for item in payload["providers"]]
                payload["verification"] = verification
                return 200, self._present_setup(payload)
            if path == "/api/setup/workspace":
                self._require_writable_control()
                workspace = setup.create_workspace(data)
                return (201 if workspace["created"] else 200), {"workspace": workspace}
            if path == "/api/setup/telegram/save":
                engine.require_control_context()
                payload = telegram.save(data)
            else:
                payload = telegram.check(data)
            return 200, {**payload, "notice": translate(lang, "setup.telegram_notice")}
        raise RequestError(405, "error.method")

    def _present_setup(self, payload: dict[str, Any]) -> dict[str, Any]:
        config = load_global_config(self.server.jobs.engine.paths)
        for provider in payload["providers"]:
            name, kind = provider["id"], provider["kind"]
            provider["label"] = _text(config.auth_profiles.get(name, {}).get("label"))
            if not provider["detected"] and kind in INSTALL_PAGES:
                provider["install"] = self.server.provider_installer.status(kind)
        return payload

    def _telegram_api(self, path: str, lang: str) -> tuple[int, dict[str, Any]]:
        if self.path != path:
            raise RequestError(400, "error.rejected")
        engine = self.server.jobs.engine
        manager, service = self.server.telegram_pairing, self.server.telegram_service
        if self.command != "GET":
            engine.require_control_context()
            if engine.store._read_only:
                raise RequestError(403, "error.setup_read_only")

        status = 200
        if path == TELEGRAM_API + "status":
            self._method("GET")
            self._control_body({})
            members = manager.list_members()
            payload = {
                "configured": bool(members), "members": members,
                "end_to_end_encrypted": False, "notice": translate(lang, "setup.telegram_notice"),
                "service": _present_telegram_service(lang, service.status(engine.paths)),
            }
        elif path == TELEGRAM_API + "token":
            self._method("POST")
            token = self._control_body({"token": str})["token"]
            if BOT_TOKEN.fullmatch(token) is None:
                raise RequestError(400, "error.setup_telegram_token")
            payload = self.server.verify_telegram_token(token)
            status = 200 if payload["ok"] else 502
        elif path == TELEGRAM_API + "pairings":
            self._method("POST")
            self._control_body({})
            payload = self.server.start_telegram_pairing()
            status = 201 if "id" in payload else 409
        elif pairing := TELEGRAM_PAIRING_PATH.fullmatch(path):
            pairing_id, confirm = pairing.groups()
            if confirm:
                self._method("POST")
                data = self._control_body({"approve": bool}, {"acknowledged": bool})
                payload = manager.confirm_pairing(pairing_id, **data)
            elif self.command == "DELETE":
                self._control_body({})
                payload = manager.cancel_pairing(pairing_id)
            else:
                self._method("GET")
                self._control_body({})
                payload = manager.get_pairing(pairing_id)
            if payload["state"] == "not_found":
                status = 404
            elif payload.get("ok") is False:
                status = 409
        elif member := TELEGRAM_MEMBER_PATH.fullmatch(path):
            self._method("DELETE")
            self._control_body({})
            payload = manager.remove_member(member[1])
            status = 200 if payload["ok"] else 409
        elif path == TELEGRAM_API + "test":
            self._method("POST")
            self._control_body({})
            payload = manager.send_test_message()
            status = 200 if payload["ok"] else 409
        elif path == TELEGRAM_API + "service":
            if self.command == "GET":
                self._control_body({})
                payload = service.status(engine.paths)
            else:
                self._method("POST")
                data = self._control_body({}, {"action": str, "enabled": bool})
                if data.keys() == {"enabled"}:
                    action = "start" if data["enabled"] else "stop"
                elif data.keys() == {"action"} and data["action"] in {"start", "stop", "restart"}:
                    action = data["action"]
                else:
                    raise RequestError(400, "error.json")
                payload = {"start": service.start, "stop": service.stop, "restart": service.restart}[action](engine.paths)
                if action in {"start", "restart"} and not payload.get("active"):
                    status = 503
                    payload = {**payload, "error": translate(lang, "error.telegram_start")}
            payload = _present_telegram_service(lang, payload)
            if status == 503 and payload["detail"] != payload["error"]:
                payload["error"] += " " + payload["detail"]
        else:
            raise RequestError(404, "error.page_missing")
        if status >= 400 and "message" in payload:
            message = payload.get("error") or translate(lang, "error.telegram_action")
            payload = {**payload, "error": message, "message": message}
        elif status == 404:
            payload = {**payload, "error": translate(lang, "error.page_missing")}
        return status, redact_data(payload)

    def _update_api(self) -> dict[str, Any]:
        if self.command != "GET":
            raise RequestError(405, "error.method")
        if self.path not in {"/api/update", "/api/update?refresh=1"}:
            raise RequestError(400, "error.update_request")

        from oksoko import client_integrations
        from oksoko.updates import get_update_status

        engine = self.server.jobs.engine
        paths = engine.paths
        # Each browser session initiates one refresh. Concurrent sessions share
        # the updater's cache and at most one Panel handler waits on a refresh.
        if self.path.endswith("?refresh=1") and self.server.update_refresh.acquire(blocking=False):
            try:
                result = get_update_status(paths, refresh=True)
            finally:
                self.server.update_refresh.release()
        else:
            result = get_update_status(paths)
        return {**result, "apply_supported": result["apply_supported"] and not engine.store._read_only,
                "client_integrations": client_integrations.summarize_upgrade_integrations(paths)}

    def _update_apply(self) -> dict[str, Any]:
        from oksoko import updates

        self._method("POST")
        self._require_writable_control()
        data = self._control_body({"version": str, "confirm": bool})
        if not data["confirm"]:
            raise RequestError(400, "error.update_request")
        updates.parse_version(data["version"])
        paths = self.server.jobs.engine.paths
        if not updates.get_update_status(paths)["apply_supported"]:
            raise RequestError(409, "error.update_request")
        try:
            return updates.apply_update(paths, data["version"], confirm=True)
        except updates.UpdateError as exc:
            raise RequestError(409, "error.update_apply") from exc

    def _project_operations(self, match: re.Match[str]) -> dict[str, Any]:
        engine = self.server.jobs.engine
        project = self._project(unquote(match[1]))
        root = Path(project.canonical_path)
        operation = match[2]
        self._method("GET" if operation == "guardian" else "POST")
        if operation == "guardian":
            report = engine.guardian_check(root)
            lang = self._requested_language()
            for finding in report["findings"]:
                if finding["kind"] == "blocked":
                    finding["message"] = translate(lang, "guardian.finding.blocked")
                if detail := finding.get("error_detail"):
                    finding["error_detail"] = _present_error_detail(lang, detail)
            return report
        if operation == "route-explain":
            data = self._control_body({}, {
                "mode": str, "scope": str, "routing_policy": str, "model": str, "effort": str, "prompt": str,
            })
            data["mode"] = Mode(data.get("mode", Mode.SOLO.value))
            data["scope"] = PermissionScope(data.get("scope", PermissionScope.READ_ONLY.value))
            for key in ("model", "effort"):
                validate_option_operand(data.get(key), key)
            return engine.explain_route(root, **data)
        if operation == "handover":
            data = self._control_body({}, {"target_provider": str, "confirm": bool})
            target = data.get("target_provider")
            if not data.get("confirm"):
                return engine.plan_handover(root, target)
            self._require_writable_control()
            if not target:
                raise RequestError(400, "error.provider_not_allowed")
            try:
                return engine.handover(root, target)
            except LeaseConflictError as exc:
                raise RequestError(409, "error.project_busy") from exc

        self._require_writable_control()
        if operation == "pause":
            self._control_body({})
            return {"settings": _project_settings(engine.pause_project(root))}
        if operation == "settings":
            fields = {"auto_failover": bool, "auto_resume": bool, "guardian_enabled": bool, "quota_reserves": dict}
            data = self._read_json()
            if (not data or data.keys() - (fields.keys() | {"max_parallel_workers"})
                    or any(type(data[key]) is not fields[key] for key in data.keys() & fields.keys())
                    or self.server.token in json.dumps(data)):
                raise RequestError(400, "error.json")
            if "max_parallel_workers" in data:
                value = data["max_parallel_workers"]
                if value is None:
                    data["max_parallel_workers"] = "default"
                elif value != "default" and type(value) is not int:
                    raise RequestError(400, "error.json")
            if "quota_reserves" in data:
                reserves = _validate_runtime_settings_patch({"quota_reserves": data["quota_reserves"]})
                data.update(reserves)
            return {"settings": _project_settings(engine.update_project_config(root, **data))}

        data = self._control_body({"prompt": str}, {"fleet": str, "candidates": list, "timeout_seconds": int})
        _validate_project_prompt(data["prompt"])
        try:
            return engine.compare_worktree_patches(root, **data)
        except (GitError, LeaseConflictError) as exc:
            raise RequestError(409, "error.compare_checkout") from exc

    def _task_operations(self, match: re.Match[str]) -> dict[str, Any]:
        engine = self.server.jobs.engine
        project = self._project(unquote(match[1]))
        task_id = unquote(match[2])
        reports = match[3] == "reports"
        self._method("GET" if reports else "POST")
        if engine.store.get_task(task_id, project_id=project.project_id) is None:
            raise RequestError(404, "error.job_missing")
        if reports:
            return {"reports": engine.store.list_worker_reports(project.project_id, task_id)}
        data = self._control_body({}, {"confirm": bool, "from_checkpoint": str, "ack_replay_risk": list})
        if any(type(risk) is not str for risk in data.get("ack_replay_risk", [])):
            raise RequestError(400, "error.json")
        if data.get("confirm"):
            self._require_writable_control()
        try:
            result = engine.rerun_task(task_id, project_path=Path(project.canonical_path), **data)
        except LeaseConflictError as exc:
            raise RequestError(409, "error.project_busy") from exc
        except StoreError as exc:
            raise RequestError(404, "error.job_missing") from exc
        return result if isinstance(result, dict) else {"task": _task_payload(result.task)}

    def _artifacts_api(self, match: re.Match[str]) -> dict[str, Any]:
        engine = self.server.jobs.engine
        project = self._project(unquote(match[1]))
        root = Path(project.canonical_path)
        if not match[2] and self.command == "GET":
            return {"artifacts": engine.list_artifacts(root), "writable": not engine.store._read_only}
        self._method("DELETE" if match[2] else "POST")
        self._require_writable_control()
        if match[2]:
            self._control_body({})
            if not engine.remove_artifact(root, unquote(match[2])):
                raise RequestError(404, "error.artifact_missing")
            return {"removed": True}
        data = self._control_body({"path": str})
        return {"artifact": engine.register_artifact(root, Path(data["path"]))}

    def _fleets_api(self, match: re.Match[str]) -> dict[str, Any]:
        engine = self.server.jobs.engine
        if not match[1] and self.command == "GET":
            return {"fleets": engine.list_fleets(), "writable": not engine.store._read_only}
        if match[2]:
            self._method("POST")
            data = self._control_body({"project_id": str})
            project = self._project(data["project_id"])
            return engine.preview_fleet_eligibility(Path(project.canonical_path), unquote(match[1]))
        self._method("DELETE" if match[1] else "POST")
        self._require_writable_control()
        if match[1]:
            self._control_body({})
            engine.remove_fleet(unquote(match[1]))
            return {"removed": True}
        data = self._control_body({"name": str, "members": list})
        engine.save_fleet(data["name"], data["members"])
        return {"fleet": data["name"], "members": data["members"]}

    def _bound_project(self, project_id: str) -> ProjectRecord:
        """Resolve the route project and re-verify its registered directory binding on every request."""
        project = self._project(project_id)
        engine = self.server.jobs.engine
        engine.require_control_context()
        try:
            bound = engine.require_project(Path(project.canonical_path), expected_project_id=project.project_id)
        except (StoreError, OSError, PolicyViolationError) as exc:
            raise PanelRouteError(409, "error.invalid_project", "project_binding_changed") from exc
        if bound.project_id != project.project_id:
            raise PanelRouteError(409, "error.invalid_project", "project_binding_changed")
        return bound

    def _route_query(self, path: str, *allowed: str) -> dict[str, str]:
        if self.path == path:
            return {}
        if not allowed:
            raise RequestError(400, "error.rejected")
        try:
            return self._query(*allowed)
        except ValueError:
            raise RequestError(400, "error.json") from None

    def _route_body(self, limit: int = MAX_BODY) -> dict[str, Any]:
        data = self._read_json(limit)
        if self.server.token in json.dumps(data):
            raise RequestError(400, "error.json")
        return data

    def _project_routes(self, match: re.Match[str], path: str) -> dict[str, Any]:
        """Project-bound quota history, council, campaign and receipt routes (v0.7.6)."""
        engine = self.server.jobs.engine
        project = self._bound_project(unquote(match[1]))
        area, parts = match[2], segments(match[3])
        if area == "quota-history":
            self._method("GET")
            if parts:
                raise RequestError(404, "error.page_missing")
            run_id = self._route_query(path, "run_id").get("run_id")
            if run_id is not None and not re.fullmatch(r"tsk-[0-9a-f]{12}|[0-9a-f]{32}", run_id):
                raise PanelRouteError(400, "error.rejected", "invalid_run_id")
            from oksoko.quota_reporting import project_history

            try:
                history = project_history(engine, Path(project.canonical_path), run_id)
            except (ValueError, StoreError, SecurityError) as exc:
                raise PanelRouteError(404, "error.page_missing", "run_missing") from exc
            return scrub({"project_id": project.project_id, **history},
                         roots=project_roots(project, engine.paths.state_dir))
        if area == "councils":
            if not parts:
                self._method("GET")
                self._route_query(path)
                return list_councils(engine, project)
            if len(parts) == 1:
                self._method("GET")
                self._route_query(path)
                return show_council(engine, project, parts[0])
            if len(parts) == 4 and parts[1] == "findings":
                self._method("POST")
                self._route_query(path)
                self._require_writable_control()
                return decide_finding(engine, project, parts[0], parts[2], parts[3], self._route_body())
            raise RequestError(404, "error.page_missing")
        if area == "campaigns":
            if not parts:
                self._method("GET")
                self._route_query(path)
                return list_campaigns(engine, project)
            if len(parts) == 1:
                self._method("GET")
                return show_campaign(engine, project, parts[0], self._route_query(path, "after", "limit"))
            if len(parts) == 2:
                self._method("POST")
                self._route_query(path)
                if parts[1] != "check-takeover":
                    self._require_writable_control()
                return campaign_action(engine, project, parts[0], parts[1], self._route_body())
            raise RequestError(404, "error.page_missing")
        if parts != ["verify-readonly"]:
            raise RequestError(404, "error.page_missing")
        self._method("POST")
        self._route_query(path)

        def current_head() -> str | None:
            try:
                snapshot = inspect_git(Path(project.canonical_path), local_only=True)
            except (GitError, OSError):
                return None
            return snapshot.head_sha if snapshot.is_git_repo else None

        return summarize_receipt(project, self._route_body(MAX_RECEIPT_BODY), current_head=current_head)

    def _present_jobs(self, payload: dict[str, Any], lang: str) -> None:
        jobs = payload.get("jobs", [])
        if "job" in payload:
            jobs = [payload["job"]]
        for job in jobs:
            error = job.get("error")
            detail = job.setdefault("error_detail", _safe_error_detail(error))
            if detail:
                job["error_detail"] = _present_error_detail(lang, detail)
            if error:
                job["error"] = translate_service_text(lang, error)
            for field in ("steps", "verification"):
                for item in job.get(field, []):
                    item["label"] = translate_service_text(lang, item["label"])

    def _runtime_settings_api(self, engine: OksokoEngine) -> tuple[int, dict[str, Any]]:
        if self.path != RUNTIME_SETTINGS_PATH:
            raise RequestError(400, "error.rejected")
        if self.command == "GET":
            self._control_body({})
            return 200, _runtime_settings_payload(engine.refresh_config())
        if self.command != "POST":
            raise RequestError(405, "error.method")
        engine.require_control_context()
        if engine.store._read_only:
            raise RequestError(403, "error.setup_read_only")
        data = self._read_json()
        if self.server.token in json.dumps(data):
            raise RequestError(400, "error.json")
        updates = _validate_runtime_settings_patch(data)

        def patch_settings(current: GlobalConfig) -> GlobalConfig:
            effective_workers = updates.get("max_parallel_workers", current.max_parallel_workers)
            effective_per_pool = updates.get("max_parallel_workers_per_pool", current.max_parallel_workers_per_pool)
            if effective_per_pool > effective_workers:
                raise RequestError(400, "error.json")
            return replace(current, **updates)

        with self.server._config_lock:
            update_global_config(engine.paths, patch_settings)
            updated = engine.refresh_config()
        return 200, _runtime_settings_payload(updated)

    def _client_connections(self, operation: str, path: str) -> dict:
        from oksoko import client_integrations as clients, integrations

        engine = self.server.jobs.engine
        if self.path != path:
            raise RequestError(400, "error.rejected")
        if operation == "clients":
            self._method("GET")
            self._control_body({})
            profiles = clients.audit_client_integrations(engine.paths)["profiles"]
            work = getattr(self.server, "work", None)
            is_alive = getattr(getattr(work, "_thread", None), "is_alive", None)
            is_stopping = getattr(getattr(work, "_stop", None), "is_set", None)
            running = (callable(is_alive) and callable(is_stopping)
                       and is_alive() is True and is_stopping() is False)
            return {"profiles": profiles, "writable": not engine.store._read_only,
                    "queue_running": running}

        self._method("POST")
        if operation == "client-check":
            from oksoko.panel_client_checks import check_connection

            data = self._control_body({"profile": str, "mode": str})
            return check_connection(engine.paths, data["profile"], data["mode"])
        rollback = operation.startswith("rollback")
        commit = operation in {"client-apply", "rollback"}
        fields = {"backup_id": str} if rollback else {"profile": str, "mode": str}
        if commit:
            self._require_writable_control()
            fields.update(confirmed=bool, revision=str)
        data = self._control_body(fields)
        if commit and data["confirmed"] is not True:
            raise RequestError(400, "error.rejected")

        connection = None

        def review(plan, changes):
            # Bind confirmation to private input and output, including unrelated
            # client edits. Only the digest and public plan leave the server.
            snapshot = [[str(c.path), c.before, c.after, c.action] for c in changes]
            if connection is not None:
                if clients.panel_connection_state(engine.paths, data["profile"], data["mode"]) != connection:
                    raise RequestError(409, "error.local_state")
                snapshot.append(connection[1])
            if rollback:
                for change in changes:
                    if change.kind != "mcp":
                        continue
                    owners = []
                    for content in (change.before, change.after):
                        _, entry = clients._parse(content, change.path.suffix == ".toml")
                        args = (entry or {}).get("args", [])
                        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
                            raise RequestError(409, "error.local_state")
                        if any(arg.startswith("--external-") for arg in args):
                            key, identity = clients.panel_workflow_owner(
                                engine.paths, entry, allow_legacy=True,
                            )
                            owners.append((str(key), identity))
                    if len(set(owners)) > 1:
                        raise RequestError(409, "error.local_state")
                    snapshot.extend(owners)
            digest = hashlib.sha256(json.dumps([plan, snapshot], sort_keys=True).encode()).hexdigest()
            if commit and (plan.get("blocked") or data["revision"] != digest):
                raise RequestError(409, "error.local_state")
            plan["revision"] = digest
            if rollback:
                return
            for change in changes:
                if not change.before:
                    continue
                if change.kind == "skill":
                    lines = change.before.splitlines()
                    if (lines[0] != "---" or "---" not in lines[1:]
                            or "name: oksoko" not in lines[1:lines.index("---", 1)]):
                        raise RequestError(409, "error.local_state")
                if change.kind == "mcp":
                    _, entry = clients._parse(change.before, change.path.suffix == ".toml")
                    if entry is not None and not integrations.can_replace_connection(
                            entry, workflows=data["mode"] == clients.WORKFLOWS):
                        raise RequestError(409, "error.local_state")

        try:
            with integrations._LOCK:
                if rollback:
                    return clients.rollback_integration_updates(engine.paths, data["backup_id"],
                                                                confirm=commit, review=review)
                if data["mode"] != clients.SKILL_ONLY:
                    connection = clients.panel_connection_state(engine.paths, data["profile"], data["mode"])
                return clients.apply_integration_updates(engine.paths, profiles=[data["profile"]],
                                                         owner_key_file=connection[0] if connection else None,
                                                         mode=data["mode"], confirm=commit, review=review)
        except (ValueError, OSError):
            raise RequestError(409, "error.local_state") from None

    def _integrations_api(self, path: str) -> dict:
        from oksoko import integrations

        engine = self.server.jobs.engine
        engine.require_control_context()
        operation = path.removeprefix("/api/integrations/")
        if operation in {"clients", "client-check", "client-preview", "client-apply", "rollback-preview", "rollback"}:
            return self._client_connections(operation, path)
        if operation == "status":
            self._method("GET")
            self._control_body({})
            params = parse_qs(urlsplit(self.path).query, keep_blank_values=True, strict_parsing=True)
            if params and (params.keys() != {"project_id"} or len(params["project_id"]) != 1):
                raise RequestError(400, "error.invalid_project")
            project = self._project(params["project_id"][0]) if params else None
            return {**integrations.status(project.canonical_path if project else None),
                    "writable": not engine.store._read_only}
        if operation not in {"preview", "apply", "remove"}:
            raise RequestError(404, "error.page_missing")
        self._method("POST")
        if self.path != path:
            raise RequestError(400, "error.rejected")
        fields = {"client": str, "kind": str, "action": str}
        if operation != "preview":
            if engine.store._read_only:
                raise RequestError(403, "error.setup_read_only")
            fields["confirmed"] = bool
        optional = {"project_id": str}
        if operation != "preview":
            optional["revision"] = str
        data = self._control_body(fields, optional)
        project = self._project(data["project_id"]) if "project_id" in data else None
        if project and data["kind"] == "mcp" and data["action"] == "install":
            try:
                engine.require_project(Path(project.canonical_path), expected_project_id=project.project_id)
            except (StoreError, OSError):
                raise RequestError(409, "error.invalid_project") from None
        args = {"client": data["client"], "kind": data["kind"],
                "project_path": project.canonical_path if project else None}
        try:
            if operation == "preview":
                return integrations.preview(**args, action=data["action"])
            if operation == "remove" and data["action"] == "remove":
                return integrations.remove(**args, confirmed=data["confirmed"], revision=data.get("revision"))
            if operation == "apply" and data["action"] == "install":
                return integrations.apply(**args, confirmed=data["confirmed"], revision=data.get("revision"))
        except OSError:
            raise RequestError(409, "error.local_state") from None
        raise RequestError(400, "error.rejected")

    def _demo_api(self) -> None:
        self._method("POST")
        if self.path != DEMO_PATH:
            raise RequestError(400, "error.rejected")
        apply = self._control_body({}, {"apply": bool}).get("apply", False)
        if apply:
            self._require_writable_control()
        if self.headers.get("Accept") != DEMO_STREAM:
            try:
                payload = run_demo(apply=apply)
            except DemoError:
                self._json(500, demo_error())
            else:
                self._json(200, payload)
            return

        self._send_headers(200, DEMO_STREAM)
        disconnected = False

        def send(payload: dict[str, Any]) -> None:
            nonlocal disconnected
            if disconnected:
                return
            try:
                line = json.dumps(payload, allow_nan=False).replace(self.server.token, "[REDACTED]")
                self.wfile.write((line + "\n").encode("ascii"))
                self.wfile.flush()
            except OSError:
                disconnected = True

        try:
            result = run_demo(apply=apply, on_progress=send)
        except DemoError:
            result = demo_error()
        send(result)

    def _api(self) -> None:
        lang = self._requested_language()
        try:
            path = self.path.partition("?")[0]
            if path != "/api/access/pair":
                self._authenticate()
            if self._maintenance_path(path):
                engine = self.server.jobs.engine
                if self.command == "GET":
                    engine.require_control_context()
                else:
                    self._require_writable_control()
                try:
                    payload = self._maintenance_api(path, engine)
                except MemoryConflictError as exc:
                    raise RequestError(409, "error.memory_conflict") from exc
                except KeyError as exc:
                    raise RequestError(404, "error.page_missing") from exc
                if payload is not None:
                    self._json(200, payload)
                return
            if path.startswith("/api/connectors/"):
                self._json(200, self._connectors_api(path))
                return
            if self.path == "/api/media/tools":
                self._method("GET")
                tools = {name: {"available": tool.available} for name, tool in discover_media_tools().items()}
                tools["office_xml"] = {"available": True}
                self._json(200, {"tools": tools, "limits": asdict(MediaLimits())})
                return
            if media_extract := MEDIA_EXTRACT_PATH.fullmatch(path):
                if self.path != path:
                    raise RequestError(400, "error.rejected")
                self._json(200, self._media_extract(media_extract[1]))
                return
            if path.startswith("/api/integrations/"):
                self._json(200, self._integrations_api(path))
                return
            if path == DEMO_PATH:
                self._demo_api()
                return
            if path in ACCESS_PATHS:
                self._access_api(path)
                return
            if path.startswith(TELEGRAM_API):
                status, payload = self._telegram_api(path, lang)
                self._json(status, payload)
                return
            if path == RUNTIME_SETTINGS_PATH:
                status, payload = self._runtime_settings_api(self.server.jobs.engine)
                self._json(status, payload)
                return
            task_control = TASK_CONTROL_PATH.fullmatch(path)
            if task_control or path.startswith("/api/agents/") or path == DOCTOR_PATH:
                if self.path != path and path not in {"/api/agents/status", DOCTOR_PATH}:
                    raise RequestError(400, "error.rejected")
                engine = self.server.jobs.engine
                engine.require_control_context()
                if path == DOCTOR_PATH:
                    self._method("GET")
                    self._control_body({})
                    self._json(200, self._doctor_api(engine, lang))
                    return
                if engine.store._read_only and not (
                    path in {ADAPTER_CONFIG_PATH, "/api/agents/opencode/models"} and self.command == "GET"
                ):
                    raise RequestError(403, "error.setup_read_only")
                if task_control:
                    status, payload = 200, self._task_control_api(engine, task_control)
                else:
                    status, payload = self._agents_api(path, engine)
                self._json(status, payload)
                return
            if path == "/api/update":
                self._json(200, self._update_api())
                return
            operation = None
            if path == UPDATE_APPLY_PATH:
                operation, args = self._update_apply, ()
            else:
                for pattern, handler in (
                    (PROJECT_OP_PATH, self._project_operations), (TASK_OP_PATH, self._task_operations),
                    (ARTIFACT_PATH, self._artifacts_api), (FLEET_PATH, self._fleets_api),
                ):
                    if match := pattern.fullmatch(path):
                        operation, args = handler, (match,)
                        break
            if operation is not None:
                if self.path != path:
                    raise RequestError(400, "error.rejected")
                self._json(200, redact_data(operation(*args)))
                return
            for pattern, decide in (
                (DELIVERABLE_APPLY_PATH, self._apply_delivery), (DELIVERABLE_DISCARD_PATH, self._discard_delivery),
            ):
                if decision := pattern.fullmatch(path):
                    if self.command != "POST":
                        raise RequestError(405, "error.method")
                    self._require_writable_control()
                    self._json(200, decide(self._project(unquote(decision[1])), unquote(decision[2])))
                    return
            include_preview = DELIVERABLE_INCLUDE_PREVIEW_PATH.fullmatch(path)
            if preview := include_preview or DELIVERABLE_PREVIEW_PATH.fullmatch(path):
                self._method("POST" if include_preview else "GET")
                if self.path != path:
                    raise RequestError(400, "error.rejected")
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
            if project_route := PROJECT_ROUTE_PATH.fullmatch(path):
                self._json(200, self._project_routes(project_route, path))
                return
            if self.command == "POST" and self.path == "/api/jobs":
                self._require_writable_control()
                project, prompt, options = self._read_submission()
                if (options.get("scope") == PermissionScope.WORKSPACE_WRITE.value
                        and self.server.jobs.engine.team_workers_excluded_by_account_policy(project)):
                    raise RequestError(409, "error.project_worker_accounts_excluded")
                key = self.server.jobs.submit(project, prompt, **options)
                self._json(202, {"id": key, "status": "queued"})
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
                status, payload = self._chat_api(lang)
            elif self.path == "/api/work" or self.path.startswith("/api/work/"):
                status, payload = self._work_api()
            elif self.path == "/api/quota":
                if self.command not in {"GET", "POST"}:
                    self._allow_header = "GET, POST"
                    raise RequestError(405, "error.quota_method")
                project = None
                refresh = self.command == "POST"
                if refresh:
                    data = self._read_json()
                    if data:
                        if data.keys() != {"project_id"} or not isinstance(data["project_id"], str):
                            raise RequestError(400, "error.quota_project")
                        project = self._project(data["project_id"])
                status, payload = 200, self.server.jobs.quota_state(project, refresh=refresh, expert=expert)
            elif self.command == "GET" and self.path == "/api/projects":
                paths = self.server.jobs.engine.paths
                projects = [project for project in self.server.jobs.engine.store.list_projects()
                            if _user_project(project, paths)]
                status, payload = 200, {"projects": [
                    {"id": project.project_id, "name": _text(project.name), "path": _text(project.canonical_path),
                     "providers": _project_providers(project), "workspace_type": project.workspace_type.value,
                     "auto_failover": getattr(project, "auto_failover", False) is True,
                     "work_folder": self._project_work_folder(project),
                     "writable": not self.server.jobs.engine.store._read_only,
                     "routing_configurable": self._project_routing_configurable(project)}
                    for project in projects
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
            code = exc.code
            if status == 503 and code in {None, "chat_attempt_failed"}:
                code = next((key for key in ("chat_no_service", "chat_login", "chat_capacity")
                             if str(exc) == translate("en", "error." + key)), code)
            if code:
                payload["code"] = code
        except RequestError as exc:
            if exc.status == 429 and str(exc) == "error.pair_limited":
                self._retry_after = PAIR_TTL
            status, payload = exc.status, {"error": translate(lang, str(exc), **exc.values)}
            if str(exc) == "error.queue_full":
                payload["code"] = "error.queue_full"
        except PanelRouteError as exc:
            status, payload = exc.status, {"error": translate(lang, exc.key), "code": exc.code}
            if exc.detail:
                payload["detail"] = exc.detail
        except AuthFlowError as exc:
            messages = {
                "This profile already has an active sign-in": "signin.busy",
                "The sign-in concurrency limit has been reached": "signin.busy",
                "Invalid sign-in code": "signin.code_rejected",
                "This flow cannot accept another code": "signin.code_rejected",
                "Could not submit the sign-in code": "signin.code_rejected",
            }
            key = messages.get(str(exc), "signin.cli_missing" if exc.status == 503 else "signin.signin_failed")
            code = key.removeprefix("signin.")
            message = translate(lang, "signin.invalid_format" if str(exc) == "Invalid sign-in code" else key)
            status, payload = exc.status, {"error": message, "code": code, "message": message,
                                           "signed_in": False, "admitted": False}
        except PolicyViolationError:
            status, payload = 403, {"error": translate(lang, "error.rejected")}
        except (ValueError, SecurityError) as exc:
            if isinstance(exc, ValueError) and str(exc).startswith(
                ("Unknown global configuration fields:", "Unknown global configuration fields.")
            ):
                status, payload = 409, {"error": translate(lang, "error.config_newer"), "code": "config_newer"}
            else:
                status, payload = 400, {"error": translate(lang, "error.rejected")}
        except TaskTimelineNotFoundError:
            status, payload = 404, {"error": translate(lang, "error.job_missing")}
        except Exception:
            status, payload = 500, {"error": translate(lang, "error.local_state")}
        self._json(status, payload)

    def do_GET(self) -> None:
        if self.path in {"/", "/projects"}:
            self._send(200, render_index_html(accept_language=self.headers.get("Accept-Language")),
                       "text/html; charset=utf-8")
            return
        if self.path == "/app" or self.path.startswith("/app/") or self.path.startswith("/app?"):
            asset = load_asset(self.path)
            if asset is None:
                self.send_error(404)
            else:
                self._send(200, *asset)
            return
        if self.path == "/oksoko-symbol.png":
            self._send(200, LOGO_PATH.read_bytes(), "image/png")
            return
        if self.path == "/favicon.ico":
            self._send(200, FAVICON_PATH.read_bytes(), "image/x-icon")
            return
        if self.path == "/apple-touch-icon.png":
            self._send(200, APPLE_TOUCH_ICON_PATH.read_bytes(), "image/png")
            return
        asset = BROWSER_I18N if self.path == "/panel-i18n.js" else CHAT_ASSETS.get(self.path)
        if asset is None:
            asset = PANEL_ASSETS.get(self.path)
        if asset is not None:
            self._send(200, *asset)
        elif self.path.startswith("/api/"):
            self._api()
        else:
            self.send_error(404)

    def do_POST(self) -> None:
        self._api()

    def do_DELETE(self) -> None:
        self._api()


def _macos_panel_runtime_parent() -> Path:
    return Path.home() / "Library" / "Caches" / MACOS_PANEL_LABEL


def _panel_runtime_parent(state_dir: Path | None = None) -> Path | None:
    if sys.platform == "win32":
        # Temp can inherit access for other principals. The verified state directory cannot.
        return (state_dir or resolve_paths().state_dir) / "panel"
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime and Path(runtime).is_absolute():
        return Path(runtime) / "oksoko-panel"
    # launchd and the Terminal can have different temporary directories.
    return _macos_panel_runtime_parent() if sys.platform == "darwin" else None


def _read_panel_access_key(roots: list[Path]) -> str:
    platform = get_platform()
    candidates = []
    skipped = []
    for root in roots:
        for directory in root.glob("oksoko-web-*"):
            path = directory / "access-key"
            try:
                if not stat.S_ISDIR(platform.lstat(directory).st_mode):
                    continue
                info = platform.lstat(path)
            except FileNotFoundError:
                continue
            except (OSError, UnsafePathError) as exc:
                skipped.append(f"{path} ({_skip_reason(exc)})")
                continue
            if stat.S_ISREG(info.st_mode):
                candidates.append((info.st_mtime_ns, path, info))
            else:
                skipped.append(f"{path} (not a regular file)")

    for _, path, discovered in sorted(candidates, reverse=True):
        try:
            fd = platform.open_nofollow(path, os.O_RDONLY, nonblocking=True)
            with os.fdopen(fd, "rb") as key_file:
                info = os.fstat(key_file.fileno())
                if (not stat.S_ISREG(info.st_mode) or not os.path.samestat(discovered, info)
                        or not platform.verify_private_path(path, info, 0o600)):
                    skipped.append(f"{path} (the file is not private to this user)")
                    continue
                key = key_file.read(67).removesuffix(b"\n").removesuffix(b"\r")
        except (OSError, UnsafePathError) as exc:
            skipped.append(f"{path} ({_skip_reason(exc)})")
            continue
        if re.fullmatch(rb"[0-9a-fA-F]{64}", key):
            return key.decode("ascii")
        skipped.append(f"{path} (the contents are not an access key)")
    message = "No private access-key file was found for the running Oksoko panel"
    if skipped:
        message += (f". Skipped {len(skipped)} unusable file(s): " + "; ".join(skipped[:3])
                    + ". Restart the panel with this Oksoko version to create a private key file")
    raise ValueError(message)


def _skip_reason(exc: Exception) -> str:
    """Explain a skipped key file. Path errors never include file contents."""
    return (exc.strerror or type(exc).__name__) if isinstance(exc, OSError) else str(exc)


def mint_running_panel_pair_code(port: int = 8765, *, runtime_dir: Path | None = None,
                                 state_dir: Path | None = None) -> dict[str, str]:
    """Mint a single-use code using the newest private panel access-key file."""
    if not 1 <= port <= 65535:
        raise ValueError("Running panel port must be between 1 and 65535")
    if runtime_dir is not None:
        roots = [Path(tempfile.gettempdir()), runtime_dir, runtime_dir / "oksoko-panel"]
    else:
        roots = _panel_key_roots(state_dir)
    key = _read_panel_access_key(roots)
    host = LOOPBACK if port == 80 else f"{LOOPBACK}:{port}"
    # HTTPConnection talks directly to loopback and never follows redirects.
    connection = http.client.HTTPConnection(LOOPBACK, port, timeout=5)
    try:
        connection.request("POST", "/api/access/pair-code", headers={
            "Authorization": f"Bearer {key}", "Origin": f"http://{host}",
        })
        with connection.getresponse() as response:
            if response.status != 200:
                raise ValueError(f"Running panel rejected the pairing request on port {port} (HTTP {response.status})")
            body = response.read(MAX_BODY + 1)
    except (OSError, http.client.HTTPException):
        raise ValueError(f"Could not contact the running Oksoko panel on port {port}") from None
    finally:
        connection.close()

    try:
        result = json.loads(body) if len(body) <= MAX_BODY else None
        code = result["code"]
        expires_at = result["expires_at"]
        if (not PAIR_CODE.fullmatch(code) or len(expires_at) > 40
                or datetime.fromisoformat(expires_at).utcoffset() is None):
            raise ValueError
    except (KeyError, TypeError, ValueError, RecursionError):
        raise ValueError("Running panel returned an invalid pairing response") from None
    return {"code": code.replace("-", ""), "expires_at": expires_at}


def _panel_answers(port: int) -> bool:
    """Return whether an Oksoko panel serves its page on the loopback port, without credentials."""
    connection = http.client.HTTPConnection(LOOPBACK, port, timeout=3)
    try:
        connection.request("GET", "/", headers={"Host": f"{LOOPBACK}:{port}"})
        with connection.getresponse() as response:
            return response.status == 200 and b"Oksoko" in response.read(MAX_BODY)
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def _panel_key_roots(state_dir: Path | None = None) -> list[Path]:
    roots = [Path(tempfile.gettempdir())]
    if (runtime_parent := _panel_runtime_parent(state_dir)) is not None:
        roots.append(runtime_parent)
    if sys.platform == "darwin" and (macos_parent := _macos_panel_runtime_parent()) not in roots:
        roots.append(macos_parent)
    return roots


_PANEL_STATE_KEYS = ("OKSOKO_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")


def _checked_panel_state(values: object) -> dict[str, str]:
    if not isinstance(values, dict) or any(
        key not in _PANEL_STATE_KEYS or not isinstance(value, str) or not Path(value).is_absolute()
        or any(c in value for c in "\n\r\0") for key, value in values.items()
    ):
        raise ValueError("Invalid pinned panel state")
    return values


def _owned_panel_file(path: Path) -> bytes:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError(f"Unsafe panel entry at {path}")
        return stream.read()


def _launch_agent_state(path: Path) -> dict[str, str]:
    import plistlib

    try:
        settings = plistlib.loads(_owned_panel_file(path))
    except Exception as exc:
        raise ValueError(f"Unsafe or invalid LaunchAgent plist at {path}") from exc
    if not isinstance(settings, dict) or settings.get("Label") != MACOS_PANEL_LABEL:
        raise ValueError(f"Unexpected LaunchAgent label at {path}")
    env = settings.get("EnvironmentVariables", {})
    if not isinstance(env, dict):
        raise ValueError(f"Invalid LaunchAgent EnvironmentVariables at {path}")
    return _checked_panel_state({key: env[key] for key in _PANEL_STATE_KEYS if key in env})


def _desktop_panel_state(content: str) -> dict[str, str]:
    prefix = "# OKSOKO-STATE-ENV="
    entries = [line[len(prefix):] for line in content.split("\n") if line.startswith(prefix)]
    if len(entries) > 1:
        raise ValueError("Duplicate desktop panel state")
    return _checked_panel_state(json.loads(entries[0])) if entries else {}


def _panel_desktop_path(home: Path) -> Path:
    # A foreground install has no service manager to locate a custom data directory.
    try:
        lines = _owned_panel_file(home / ".local/bin/oksoko").decode().split("\n", 3)
    except FileNotFoundError:
        lines = []
    prefix = "# OKSOKO-DESKTOP-DATA="
    if (len(lines) >= 3 and lines[1] == "# OKSOKO-MANAGED-WRAPPER" and lines[2].startswith(prefix)):
        data = json.loads(lines[2][len(prefix):])
        _checked_panel_state({"XDG_DATA_HOME": data})
        return Path(data) / "applications/oksoko.desktop"
    return home / ".local/share/applications/oksoko.desktop"


def _unit_panel_state(content: str) -> dict[str, str]:
    values = {}
    unescape = {"\\": "\\", '"': '"', "n": "\n", "r": "\r", "%": "%"}
    for line in content.split("\n"):
        if not line.startswith(tuple(f'Environment="{key}=' for key in _PANEL_STATE_KEYS)):
            continue
        match = re.fullmatch(r'Environment="(\w+)=((?:[^\\%"\r]|\\[\\"nr]|%%)*)"', line)
        if not match or match[1] in values:
            raise ValueError("Invalid pinned unit state")
        values[match[1]] = re.sub(r"\\(.)|(%)%", lambda m: unescape[m[1] or m[2]], match[2])
    return _checked_panel_state(values)


def pinned_panel_state_env(port: int) -> dict[str, str]:
    """Read the installed panel's state binding only for its fixed port."""
    def managed_text(path: Path) -> str:
        content = _owned_panel_file(path).decode()
        if not content.startswith("# OKSOKO-MANAGED-PANEL\n"):
            raise ValueError("Unmanaged panel entry")
        return content

    try:
        if sys.platform == "darwin" and port == MACOS_PANEL_PORT:
            return _launch_agent_state(Path.home() / "Library/LaunchAgents" / f"{MACOS_PANEL_LABEL}.plist")
        if not sys.platform.startswith("linux") or port != LINUX_PANEL_PORT:
            return {}
        home = Path.home()
        relative = Path("systemd/user") / LINUX_PANEL_UNIT
        try:
            return _unit_panel_state(managed_text(home / ".config" / relative))
        except FileNotFoundError:
            pass
        if systemctl := find_executable_on_path("systemctl"):
            try:
                result = subprocess.run(
                    [systemctl, "--user", "show", "--property=FragmentPath", "--value", LINUX_PANEL_UNIT],
                    capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL, shell=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                result = None
            if result and result.returncode == 0 and (fragment := result.stdout.rstrip("\n")):
                unit = Path(fragment)
                if not unit.is_absolute() or unit.parts[-3:] != relative.parts:
                    return {}
                return _unit_panel_state(managed_text(unit))
        return _desktop_panel_state(managed_text(_panel_desktop_path(home)))
    except (OSError, ValueError, RecursionError):
        return {}


def macos_panel_starter(port: int):
    """Return a starter for the user LaunchAgent's fixed loopback port, if installed."""
    if sys.platform != "darwin" or port != MACOS_PANEL_PORT:
        return None
    plist = Path.home() / "Library" / "LaunchAgents" / f"{MACOS_PANEL_LABEL}.plist"
    if not plist.is_file():
        return None
    domain = f"gui/{os.getuid()}"

    def start() -> bool:
        for args in (("kickstart", f"{domain}/{MACOS_PANEL_LABEL}"),
                     ("bootstrap", domain, str(plist)), ("load", str(plist))):
            try:
                result = subprocess.run(["/bin/launchctl", *args], shell=False, timeout=5,
                                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL)
            except (OSError, subprocess.TimeoutExpired):
                return False
            if result.returncode == 0:
                return True
        return False

    return start


def linux_panel_starter(port: int):
    """Return a starter for the fixed-port systemd user service on Linux."""
    if not sys.platform.startswith("linux") or port != LINUX_PANEL_PORT:
        return None

    def start() -> bool:
        # The manager checks for the installed unit and reports a missing session or unit.
        systemctl = find_executable_on_path("systemctl")
        if systemctl is None:
            return False
        try:
            result = subprocess.run([systemctl, "--user", "start", LINUX_PANEL_UNIT],
                                    shell=False, timeout=5, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0

    return start


def open_running_panel(port: int = 8765, *, start_panel=None, wait_seconds: float = 30.0,
                       opener=webbrowser.open, launcher_seconds: float = 10.0,
                       fallback_on_timeout: bool = False, state_dir: Path | None = None) -> bool:
    """Open the running local panel already signed in, starting it first through ``start_panel``.

    Returns False when the caller should serve a foreground panel.
    The access key reaches the browser through a private launcher file, never a command line.
    Without a usable private key the plain address opens, relying on the browser's panel session.
    """
    if not _panel_answers(port):
        if start_panel is None or start_panel() is False:
            return False
        deadline = time.monotonic() + wait_seconds
        while not _panel_answers(port):
            if time.monotonic() >= deadline:
                if fallback_on_timeout:
                    return False
                raise ValueError(f"The Oksoko panel did not start on port {port}")
            time.sleep(0.5)
    try:
        mint_running_panel_pair_code(port, state_dir=state_dir)  # Proves the newest private key opens this panel.
        key = _read_panel_access_key(_panel_key_roots(state_dir))
    except ValueError as exc:
        print(f"Opening the panel without automatic sign-in. {exc}", file=sys.stderr)
        key = None
    if key is None:
        if not opener(f"http://{LOOPBACK}:{port}/"):
            raise ValueError(f"Open http://{LOOPBACK}:{port} in your browser")
        return True
    with _panel_temp_directory(state_dir) as directory:
        launcher = Path(directory) / "open-oksoko.html"
        url = html.escape(f"http://{LOOPBACK}:{port}/#access={key}", quote=True)
        with open(launcher, "x", encoding="utf-8", opener=_private_file) as file:
            file.write(f'<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="0;url={url}">')
        if not opener(launcher.as_uri()):
            raise ValueError(f"Open http://{LOOPBACK}:{port} in your browser")
        time.sleep(launcher_seconds)  # Let the browser read the launcher before it is removed.
    return True


def _panel_temp_directory(state_dir: Path | None = None) -> tempfile.TemporaryDirectory:
    runtime_parent = _panel_runtime_parent(state_dir)
    if sys.platform == "win32":
        # Never fall back to Temp here. Mode bits do not restrict access on Windows, and
        # the pairing reader refuses a key below a directory that others can change.
        get_platform().ensure_private_directory(runtime_parent, parents=True)
        return tempfile.TemporaryDirectory(prefix="oksoko-web-", dir=runtime_parent)
    if runtime_parent is not None:
        platform = get_platform()
        try:
            runtime_parent.mkdir(mode=0o700, exist_ok=True,
                                 parents=sys.platform == "darwin" and runtime_parent == _macos_panel_runtime_parent())
            info = platform.lstat(runtime_parent)
            if stat.S_ISDIR(info.st_mode) and platform.verify_private_path(runtime_parent, info, 0o700):
                return tempfile.TemporaryDirectory(prefix="oksoko-web-", dir=runtime_parent)
        except (OSError, UnsafePathError):
            pass
    return tempfile.TemporaryDirectory(prefix="oksoko-web-")


def serve_panel(
    engine: OksokoEngine, port: int, *, open_browser: bool = False, remote_origin: str | None = None,
    pair: bool = False,
) -> int:
    with _panel_temp_directory(engine.paths.state_dir) as directory:
        with PanelServer(engine, port=port, remote_origin=remote_origin) as server:
            key_path = Path(directory) / "access-key"
            with open(key_path, "x", encoding="ascii", opener=_private_file) as key_file:
                key_file.write(server.token + "\n")
            if pair:
                print(server.pairing.mint()["code"], flush=True)
                if open_browser:
                    webbrowser.open(server.origin)
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
                return 0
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
    if sys.platform == "win32":
        return get_platform().open_nofollow(Path(path), flags)  # Verifies the owner and DACL.
    return os.open(path, flags, 0o600)
