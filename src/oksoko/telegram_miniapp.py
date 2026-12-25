"""Read-only Telegram Mini App ("İşlerim") HTTP server for Oksoko.

Binds strictly to 127.0.0.1 and is exposed over a private tailnet by the owner
via ``tailscale serve``. Every ``/api/state`` call is authenticated with
Telegram WebApp ``initData`` HMAC-SHA256 verification and allowlisted to the
configured Telegram user ID. No cookies, no mutating endpoints, and no secrets
or ``initData`` are ever logged.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import http.server
import json
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email.parser import BytesParser
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import parse_qsl, quote, urlsplit

from oksoko.config import OksokoPaths
from oksoko.models import Availability, QuotaSnapshot, QuotaWindow, parse_iso
from oksoko.panel_i18n import translate
from oksoko.quota import clock_skew_suspected
from oksoko.security import redact_secrets
from oksoko.telegram_bot import _shorten_paths

BIND_HOST = "127.0.0.1"
INIT_DATA_MAX_AGE_SECONDS = 24 * 3600
INIT_DATA_MAX_FUTURE_SKEW_SECONDS = 300
MAX_REQUEST_LINE = 2048
MAX_HEADER_BYTES = 16 * 1024
MAX_HEADER_COUNT = 40
SOCKET_TIMEOUT_SECONDS = 10.0
MAX_JOB_TEXT = 160
MAX_JOB_ANSWER = 262_144
MAX_FINISHED_JOBS = 30

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
QUOTA_REFRESH_SECONDS = 180
_ACTIVE_STATUSES = ("staging_attachment", "running", "queued", "paused_quota")
_STATUS_ORDER = {"staging_attachment": 0, "running": 1, "queued": 2, "paused_quota": 3}
_FRAME_ANCESTORS = "https://web.telegram.org https://webk.telegram.org https://webz.telegram.org"


class AuthError(Exception):
    """Raised when Telegram WebApp initData authentication fails."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def validate_miniapp_url(url: str) -> tuple[str, int]:
    """Validate an HTTPS Mini App URL and return ``(hostname, port)``."""
    if not isinstance(url, str) or not url or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError("miniapp_url must be a clean HTTPS URL")
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("miniapp_url must use https and include a hostname")
    if parsed.username is not None or parsed.password is not None or parsed.fragment:
        raise ValueError("miniapp_url must not contain credentials or fragments")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("miniapp_url has an invalid port") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("miniapp_url port out of range")
    return parsed.hostname.lower(), port or 443


def is_allowed_host(host_header: str | None, *, server_port: int, miniapp_url: str | None = None) -> bool:
    """Allow only 127.0.0.1 (with optional bound port) or the configured miniapp host."""
    if not isinstance(host_header, str):
        return False
    raw = host_header.strip()
    if not raw or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch in "@\\/" for ch in raw):
        return False
    if raw.startswith("["):
        return False
    host = raw.lower()
    port: int | None = None
    if ":" in host:
        parts = host.split(":")
        if len(parts) != 2 or not parts[1].isdigit():
            return False
        host = parts[0]
        port = int(parts[1])
        if not (1 <= port <= 65535):
            return False
    if host == BIND_HOST:
        return port is None or port == server_port
    if miniapp_url:
        try:
            allowed_host, allowed_port = validate_miniapp_url(miniapp_url)
        except ValueError:
            return False
        return host == allowed_host and (port is None or port == allowed_port)
    return False


def verify_init_data(
    init_data: str | None,
    bot_token: str,
    allowed_user_id: int,
    *,
    now: float | None = None,
    max_age: int = INIT_DATA_MAX_AGE_SECONDS,
) -> dict[str, Any]:
    """Verify Telegram WebApp ``initData`` per Telegram's documented HMAC-SHA256 check."""
    if not isinstance(init_data, str) or not init_data.strip():
        raise AuthError(401, "missing initData")
    if len(init_data) > MAX_HEADER_BYTES:
        raise AuthError(401, "initData too large")
    pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=False)
    if not pairs:
        raise AuthError(401, "invalid initData")
    fields: dict[str, str] = {}
    for key, value in pairs:
        if key in fields:
            raise AuthError(401, "duplicate initData parameter")
        fields[key] = value
    provided_hash = fields.pop("hash", None)
    if not isinstance(provided_hash, str) or not _HEX64_RE.fullmatch(provided_hash):
        raise AuthError(401, "missing or malformed hash")
    data_check_string = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_hash, provided_hash):
        raise AuthError(401, "invalid initData signature")
    raw_auth_date = fields.get("auth_date")
    if raw_auth_date is None or not raw_auth_date.isdigit():
        raise AuthError(401, "missing or invalid auth_date")
    auth_date = int(raw_auth_date)
    ref_now = time.time() if now is None else float(now)
    if auth_date <= 0 or ref_now - auth_date > max_age or auth_date > ref_now + INIT_DATA_MAX_FUTURE_SKEW_SECONDS:
        raise AuthError(401, "expired auth_date")
    raw_user = fields.get("user")
    if not raw_user:
        raise AuthError(401, "missing user")
    try:
        user = json.loads(raw_user)
    except (ValueError, TypeError):
        raise AuthError(401, "invalid user payload") from None
    if not isinstance(user, dict) or type(user.get("id")) is not int:
        raise AuthError(401, "invalid user id")
    if user["id"] != allowed_user_id:
        raise AuthError(403, "unauthorized user")
    return {"user_id": user["id"], "auth_date": auth_date}


def _display_text(text: str, limit: int, *, token: str, project_path: str | None = None,
                  multiline: bool = False) -> str:
    if token:
        text = text.replace(token, "<token>")
    cleaned = _shorten_paths(redact_secrets(text), project_path)
    if not multiline:
        cleaned = " ".join(cleaned.split())
    return cleaned if len(cleaned) <= limit else cleaned[:limit - 1] + "…"


def read_bot_jobs(
    db_path: Path,
    allowed_user_id: int,
    *,
    limit_finished: int = MAX_FINISHED_JOBS,
) -> list[dict[str, Any]]:
    """Read jobs for the allowed owner from the bot SQLite database in read-only mode.

    A database that cannot be read raises its error, because a busy one is not one without jobs.
    """
    try:
        # Path.exists() also answers False for a directory that cannot be searched, since Python 3.14.
        db_path.stat()
    except FileNotFoundError:
        return []
    uri = f"file:{quote(str(db_path), safe='/')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")  # Both lists must see the same job states.
        active = conn.execute(
            "SELECT * FROM jobs WHERE chat_id=? AND status IN ('staging_attachment', 'running', 'queued', 'paused_quota') "
            "ORDER BY id ASC",
            (allowed_user_id,),
        ).fetchall()
        finished = conn.execute(
            "SELECT * FROM jobs WHERE chat_id=? AND status NOT IN ('staging_attachment', 'running', 'queued', 'paused_quota') "
            "ORDER BY COALESCE(finished_at, created_at) DESC, id DESC LIMIT ?",
            (allowed_user_id, limit_finished),
        ).fetchall()
        return [dict(row) for row in (*active, *finished)]
    finally:
        conn.close()


def _limiting_window(windows: Iterable[QuotaWindow], now: datetime) -> QuotaWindow | None:
    """Keep percentage, window and next reset from the same observation."""
    active = (w for w in windows if w.remaining_pct is not None
              and ((reset := parse_iso(w.reset_at)) is None or reset > now))
    return min(active, key=lambda w: (w.remaining_pct, parse_iso(w.reset_at)
                                      or datetime.max.replace(tzinfo=timezone.utc)), default=None)


def _retry_reset_iso(snap: QuotaSnapshot, now: datetime) -> str | None:
    if snap.retry_after_seconds is not None and snap.retry_after_seconds > 0:
        observed = parse_iso(snap.observed_at)
        if observed is not None:
            candidate = observed + timedelta(seconds=snap.retry_after_seconds)
            if candidate > now:
                return candidate.isoformat(timespec="seconds")
    return None


def summarize_quota_snapshots(
    snapshots: dict[str, QuotaSnapshot],
    *,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Format persisted ``QuotaSnapshot`` objects for the Mini App state payload."""
    ref = now or datetime.now(timezone.utc)
    skew = clock_skew_suspected(list(snapshots.values()))
    items: list[dict[str, Any]] = []
    pool_members: dict[str, set[str]] = {}
    for name, snapshot in snapshots.items():
        for pool in snapshot.model_pools or (snapshot.effective_quota_pool,):
            pool_members.setdefault(pool, set()).add(name)
    for name in sorted(snapshots):
        raw = snapshots[name]
        snap = raw.statusline_at(ref)
        fresh = snap.is_fresh(ref)
        if not fresh and raw.source == "claude_statusline":
            # statusline_at drops expired passive windows; the panel still
            # shows the last reading, limited to windows that have not reset.
            snap = replace(raw, windows=tuple(
                w for w in raw.windows
                if (reset := parse_iso(w.reset_at)) is not None and reset > ref
            ))
        profile = snap.auth_profile or snap.account_scope
        if snap.model_pools:
            for pool_id in sorted(snap.model_pools):
                window = _limiting_window(snap.model_pools[pool_id], ref)
                remaining = window.remaining_pct if window else None
                reset = parse_iso(window.reset_at) if window else None
                reset_at = reset.isoformat(timespec="seconds") if reset else None
                availability = (
                    "stale" if not fresh and remaining is not None else
                    Availability.EXHAUSTED.value if fresh and remaining == 0 else
                    Availability.AVAILABLE.value if fresh and remaining is not None else
                    Availability.UNKNOWN.value
                )
                items.append({
                    "name": f"{name} · {pool_id.rsplit(':', 1)[-1]}",
                    "provider": snap.provider,
                    "profile": profile,
                    "quota_pool": pool_id,
                    "shared_pool": len(pool_members[pool_id]) > 1,
                    "window": window.name if window else None,
                    "availability": availability,
                    "remaining_pct": round(remaining, 1) if remaining is not None else None,
                    "reset_at": reset_at,
                    "fresh": fresh and remaining is not None,
                    "observed_at": snap.observed_at,
                })
            continue
        window = _limiting_window(snap.windows, ref)
        remaining = replace(snap, windows=(window,)).bottleneck_remaining_pct() if window else None
        reset = parse_iso(window.reset_at) if window else None
        reset_at = reset.isoformat(timespec="seconds") if reset else None
        if not snap.windows:
            reset_at = _retry_reset_iso(snap, ref)
        elif window is None:
            fresh = False
        availability = (snap.availability.value if fresh else
                        "stale" if remaining is not None else Availability.UNKNOWN.value)
        items.append({
            "name": name,
            "provider": snap.provider,
            "profile": profile,
            "quota_pool": snap.effective_quota_pool,
            "shared_pool": len(pool_members[snap.effective_quota_pool]) > 1,
            "window": window.name if window else None,
            "availability": availability,
            "remaining_pct": round(remaining, 1) if remaining is not None else None,
            "reset_at": reset_at,
            "fresh": fresh,
            "observed_at": snap.observed_at,
        })
    return items, skew


def read_quota_state(paths: OksokoPaths, *, now: datetime | None = None) -> tuple[list[dict[str, Any]], bool]:
    """Read persisted quota snapshots from Oksoko's main StateStore without writes."""
    if not paths.db_file.exists():
        return [], False
    from oksoko.store import StateStore

    try:
        store = StateStore(paths.db_file, create=False, read_only=True)
        snapshots = store.list_quota_snapshots()
    except Exception:
        return [], False
    ref = now or datetime.now(timezone.utc)
    for name, snap in list(snapshots.items()):
        # A quota refresh replaces an expired Claude status-line reading with an
        # empty "stale" record; the panel shows the last reading instead.
        if snap.source.startswith("claude_statusline") and not snap.windows and snap.auth_profile:
            try:
                from oksoko.claude_statusline import read_last_reading

                last = read_last_reading(paths.state_dir, name, snap.auth_profile,
                                         snap.effective_quota_pool, now=ref)
            except Exception:
                continue
            if last.windows:
                snapshots[name] = last
    return summarize_quota_snapshots(snapshots, now=ref)


def build_state_payload(
    jobs_rows: Iterable[dict[str, Any]],
    quota_items: list[dict[str, Any]],
    *,
    allowed_user_id: int,
    token: str = "",
    clock_skew: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Assemble the read-only JSON payload returned by ``GET /api/state``."""
    ref = time.time() if now is None else float(now)
    active_jobs: list[dict[str, Any]] = []
    finished_jobs: list[dict[str, Any]] = []
    directories: dict[int, tuple[str, str]] = {}
    task_id_count = 0
    for row in jobs_rows:
        if row.get("chat_id") != allowed_user_id:
            continue
        status = str(row.get("status") or "unknown")
        task_id_count += int(bool(row.get("task_id")))
        project_path = row.get("project_path")
        agent = row.get("assigned_agent") or row.get("agent")
        entry = {
            "id": int(row["id"]),
            "project": _display_text(str(row.get("project_name") or ""), 80, token=token, project_path=project_path),
            "text": _display_text(str(row.get("text") or ""), MAX_JOB_TEXT, token=token, project_path=project_path),
            "scope": _display_text(str(row.get("scope") or "read_only"), 80, token=token),
            "agent": _display_text(agent, 80, token=token) if isinstance(agent, str) else None,
            "assigned": bool(row.get("assigned_agent")),
            "status": _display_text(status, 80, token=token),
            "created_at": row.get("created_at"),
            "started_at": row.get("started_at"),
            "finished_at": row.get("finished_at"),
        }
        if status in ("failed", "needs_review"):
            entry["reason"] = _display_text(str(row.get("reason") or row.get("answer") or ""), 120,
                                            token=token, project_path=project_path)
        elif status == "succeeded" and isinstance(row.get("answer"), str):
            entry["answer"] = _display_text(row["answer"], MAX_JOB_ANSWER, token=token,
                                            project_path=project_path, multiline=True)
        if status in _ACTIVE_STATUSES:
            active_jobs.append(entry)
            directories[entry["id"]] = (str(project_path), "") if project_path else ("", entry["project"])
        else:
            finished_jobs.append(entry)

    active_jobs.sort(key=lambda item: (_STATUS_ORDER.get(item["status"], 9), item["id"]))
    finished_jobs.sort(
        key=lambda item: (float(item["finished_at"] or item["created_at"] or 0.0), item["id"]),
        reverse=True,
    )
    finished_jobs = finished_jobs[:MAX_FINISHED_JOBS]

    # The bot runs the jobs of each project directory on their own, also of two directories with one name.
    queue_map: dict[tuple[str, str], dict[str, Any]] = {}
    for job in active_jobs:
        if job["status"] not in ("running", "queued"):
            continue
        bucket = queue_map.setdefault(
            directories[job["id"]],
            {"project": job["project"], "running": [], "queued": []},
        )
        summary = {"id": job["id"], "text": job["text"], "scope": job["scope"], "agent": job["agent"]}
        if job["status"] == "running":
            bucket["running"].append(summary)
        else:
            bucket["queued"].append(summary)
    # The paths stay private, so equal names get a number in the order of their directories.
    named: dict[str, list[dict[str, Any]]] = {}
    for _, info in sorted(queue_map.items()):
        named.setdefault(info["project"], []).append(info)
    for same in named.values():
        if len(same) > 1:
            for number, info in enumerate(same, 1):
                info["project"] += f" ({number})"
    queues = [
        {
            "project": info["project"],
            "running": info["running"],
            "queued": info["queued"],
            "running_count": len(info["running"]),
            "queued_count": len(info["queued"]),
        }
        for _, info in sorted(queue_map.items(), key=lambda item: (item[1]["project"], item[0]))
    ]

    jobs = [*active_jobs, *finished_jobs]
    return {
        "generated_at": datetime.fromtimestamp(ref, tz=timezone.utc).isoformat(timespec="seconds"),
        "jobs": jobs,
        "jobs_with_task_ids": task_id_count,
        "queues": queues,
        "quotas": [{key: _display_text(value, MAX_JOB_TEXT, token=token) if isinstance(value, str) else value
                    for key, value in item.items()} for item in quota_items],
        "clock_skew_suspected": bool(clock_skew),
    }


def _render_html(nonce: str) -> bytes:
    """Render the self-contained Turkish phone-first Mini App HTML page."""
    html = f"""<!doctype html>
<html lang="tr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>İşlerim · Oksoko</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style nonce="{nonce}">
:root {{
  color-scheme: light dark;
  --bg: #F7F5F0;
  --text: #222722;
  --hint: #58635F;
  --card: #FFFFFF;
  --accent: #104B4D;
  --on-accent: #ffffff;
  --border: #e7dfd3;
  --ok: #186545;
  --ok-bg: #e5f4ec;
  --warn: #8b4e12;
  --warn-bg: #fdf1df;
  --bad: #942e22;
  --bad-bg: #fbe7e4;
  --info: #17546d;
  --info-bg: #e6f1f6;
  --muted: #50666e;
  --muted-bg: #f3ece2;
  --shadow: 0 2px 10px rgba(8, 42, 54, 0.06);
}}
@media (prefers-color-scheme: dark) {{
  :root {{
    --bg: #111110;
    --text: #F7F5F0;
    --hint: #B6BDB8;
    --card: #1D1E1C;
    --accent: #80D4C9;
    --on-accent: #111110;
    --border: #383B37;
    --ok: #6ee0ac;
    --ok-bg: #133025;
    --warn: #f4be75;
    --warn-bg: #362614;
    --bad: #f29b90;
    --bad-bg: #3a1c19;
    --info: #78c7eb;
    --info-bg: #142d3b;
    --muted: #9fb2be;
    --muted-bg: #1c2934;
    --shadow: 0 4px 14px rgba(0, 0, 0, 0.35);
  }}
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  padding: 14px 14px max(28px, env(safe-area-inset-bottom));
  font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  background: var(--bg);
  color: var(--text);
  line-height: 1.45;
  font-variant-numeric: tabular-nums;
  -webkit-font-smoothing: antialiased;
}}
header {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 14px;
}}
h1 {{ font-size: 1.3rem; font-weight: 700; letter-spacing: -0.02em; margin: 0; }}
.sub {{ font-size: 0.8rem; color: var(--hint); margin-top: 2px; }}
button.refresh {{
  border: 0;
  border-radius: 12px;
  padding: 8px 14px;
  font-size: 0.85rem;
  font-weight: 600;
  background: var(--accent);
  color: var(--on-accent);
  cursor: pointer;
}}
button.refresh:disabled {{ opacity: 0.6; }}
.tabs {{
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 4px;
  padding: 4px;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 12px;
  margin-bottom: 14px;
}}
.tab-btn {{
  border: 0;
  background: transparent;
  color: var(--hint);
  padding: 7px 8px;
  border-radius: 9px;
  font-size: 0.85rem;
  font-weight: 600;
  cursor: pointer;
}}
.tab-btn[aria-pressed="true"] {{
  background: var(--accent);
  color: var(--on-accent);
}}
section {{ margin-top: 16px; }}
h2 {{
  font-size: 0.82rem;
  font-weight: 650;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  color: var(--hint);
  margin: 0 0 8px;
}}
.list {{ display: flex; flex-direction: column; gap: 10px; }}
.card {{
  overflow-wrap: anywhere;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 16px;
  padding: 13px 14px;
  box-shadow: var(--shadow);
}}
.row {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}}
.reading {{ color: var(--accent); font-size: 1.12rem; font-weight: 650; margin: 6px 0; }}
summary {{ cursor: pointer; color: var(--hint); font-size: 0.85rem; }}
.title {{ font-weight: 650; font-size: 0.95rem; }}
.text {{
  margin: 6px 0 4px;
  font-size: 0.9rem;
  word-break: break-word;
}}
.meta {{ font-size: 0.78rem; color: var(--hint); }}
.badge {{
  display: inline-block;
  font-size: 0.74rem;
  font-weight: 650;
  padding: 3px 9px;
  border-radius: 999px;
  border: 1px solid transparent;
}}
.b-running {{ background: var(--info-bg); color: var(--info); }}
.b-available, .b-succeeded {{ background: var(--ok-bg); color: var(--ok); }}
.b-queued, .b-paused_quota, .b-limited, .b-needs_review {{ background: var(--warn-bg); color: var(--warn); }}
.b-failed, .b-exhausted {{ background: var(--bad-bg); color: var(--bad); }}
.b-canceled, .b-unknown, .b-stale {{ background: var(--muted-bg); color: var(--muted); }}
.bar {{
  height: 7px;
  border-radius: 999px;
  background: var(--muted-bg);
  overflow: hidden;
  margin-top: 8px;
}}
.bar-fill {{ height: 100%; border-radius: 999px; background: var(--ok); }}
.bar-fill.ok {{ background: var(--ok); }}
.bar-fill.warn {{ background: var(--warn); }}
.bar-fill.bad {{ background: var(--bad); }}
.empty {{ font-size: 0.88rem; color: var(--hint); padding: 6px 2px; }}
.banner {{
  background: var(--warn-bg);
  border: 1px solid transparent;
  color: var(--warn);
  border-radius: 12px;
  padding: 10px 12px;
  font-size: 0.88rem;
  font-weight: 500;
  margin-bottom: 12px;
}}
.hidden {{ display: none; }}
</style>
</head>
<body>
<header>
  <div>
    <h1>İşlerim</h1>
    <div id="subtitle" class="sub">Salt okunur · İşlemler sohbette</div>
  </div>
  <button id="refreshBtn" class="refresh" type="button">Yenile</button>
</header>

<div id="banner" class="banner hidden" role="status"></div>

<div id="tabBar" class="tabs" role="group" aria-label="Görünüm filtresi">
  <button type="button" class="tab-btn" data-tab="all" aria-pressed="true">Tümü</button>
  <button type="button" class="tab-btn" data-tab="quotas" aria-pressed="false">Kotalar</button>
  <button type="button" class="tab-btn" data-tab="jobs" aria-pressed="false">İşler</button>
</div>

<section id="secActive">
  <h2>Aktif işler ve kuyruk</h2>
  <div id="activeList" class="list"></div>
</section>

<section id="secQuotas">
  <h2>Profiller ve kalan kota</h2>
  <div id="quotaList" class="list"></div>
</section>

<section id="secFinished">
  <h2>Son bitenler</h2>
  <div id="finishedList" class="list"></div>
</section>

<script nonce="{nonce}">
(function () {{
  "use strict";
  const STATUS_LABELS = {{
    staging_attachment: "dosya hazırlanıyor",
    running: "çalışıyor",
    queued: "sırada",
    paused_quota: "kota bekliyor",
    succeeded: "bitti",
    failed: "başarısız",
    needs_review: "inceleme gerekiyor",
    canceled: "durduruldu"
  }};
  const AVAIL_LABELS = {{
    stale: "son okuma",
    available: "uygun",
    limited: "sınırlı",
    exhausted: "tükendi",
    unknown: "bilinmiyor"
  }};
  const SCOPE_LABELS = {{
    read_only: "sadece oku",
    workspace_write: "değişiklik"
  }};

  const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
  if (tg) {{
    try {{
      tg.ready();
      tg.expand();
    }} catch (_) {{}}
  }}

  const subtitle = document.getElementById("subtitle");
  const banner = document.getElementById("banner");
  const activeList = document.getElementById("activeList");
  const finishedList = document.getElementById("finishedList");
  const quotaList = document.getElementById("quotaList");
  const refreshBtn = document.getElementById("refreshBtn");

  function el(tag, className, text) {{
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }}

  function clear(node) {{
    while (node.firstChild) node.removeChild(node.firstChild);
  }}

  function showBanner(message) {{
    if (!message) {{
      banner.classList.add("hidden");
      banner.textContent = "";
      return;
    }}
    banner.textContent = message;
    banner.classList.remove("hidden");
  }}

  function fmtEpoch(ts) {{
    if (typeof ts !== "number" || !isFinite(ts)) return "";
    return new Date(ts * 1000).toLocaleString("tr-TR", {{ day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" }});
  }}

  function fmtIso(iso) {{
    if (!iso) return "";
    const d = new Date(iso);
    if (isNaN(d.getTime())) return "";
    return d.toLocaleString("tr-TR", {{ day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }});
  }}

  function renderJobCard(job) {{
    const card = el("div", "card");
    const top = el("div", "row");
    top.appendChild(el("span", "title", "#" + job.id + " · " + job.project));
    const st = job.status || "unknown";
    top.appendChild(el("span", "badge b-" + st, STATUS_LABELS[st] || st));
    card.appendChild(top);
    card.appendChild(el("div", "text", job.text || ""));
    const parts = [SCOPE_LABELS[job.scope] || job.scope || "sadece oku"];
    if (job.agent) parts.push(job.assigned ? job.agent : "tercih " + job.agent);
    if (job.finished_at) {{
      parts.push("bitti " + fmtEpoch(job.finished_at));
    }} else if (job.started_at) {{
      parts.push("başladı " + fmtEpoch(job.started_at));
    }} else if (job.created_at) {{
      parts.push("eklendi " + fmtEpoch(job.created_at));
    }}
    card.appendChild(el("div", "meta", parts.join(" · ")));
    if (job.reason) card.appendChild(el("div", "meta", job.reason));
    if (job.answer) {{
      const details = el("details");
      details.appendChild(el("summary", "", "Yanıt"));
      details.appendChild(el("div", "text", job.answer));
      card.appendChild(details);
    }}
    return card;
  }}

  function renderState(data) {{
    clear(activeList);
    clear(finishedList);
    clear(quotaList);

    const jobs = Array.isArray(data.jobs) ? data.jobs : [];
    const active = jobs.filter(function (j) {{
      return j.status === "staging_attachment" || j.status === "running" || j.status === "queued" || j.status === "paused_quota";
    }});
    const finished = jobs.filter(function (j) {{
      return j.status !== "staging_attachment" && j.status !== "running" && j.status !== "queued" && j.status !== "paused_quota";
    }});

    if (active.length === 0) {{
      activeList.appendChild(el("div", "empty", "Şu an çalışan veya bekleyen iş yok."));
    }} else {{
      active.forEach(function (j) {{ activeList.appendChild(renderJobCard(j)); }});
    }}

    const queues = Array.isArray(data.queues) ? data.queues.filter(function (q) {{ return q.queued_count > 0; }}) : [];
    if (queues.length > 0) {{
      const qCard = el("div", "card");
      qCard.appendChild(el("div", "title", "Proje kuyrukları"));
      queues.forEach(function (q) {{
        qCard.appendChild(el("div", "meta", q.project + ": " + q.running_count + " çalışıyor, " + q.queued_count + " sırada"));
      }});
      activeList.appendChild(qCard);
    }}

    if (finished.length === 0) {{
      finishedList.appendChild(el("div", "empty", "Yakın zamanda biten iş yok."));
    }} else {{
      finished.forEach(function (j) {{ finishedList.appendChild(renderJobCard(j)); }});
    }}

    const quotas = Array.isArray(data.quotas) ? data.quotas : [];
    if (quotas.length === 0) {{
      quotaList.appendChild(el("div", "empty", "Kayıtlı kota bilgisi yok."));
    }} else {{
      // A job names its profile but not the quota pool it uses. Show it once per profile.
      const listedProfiles = new Set();
      quotas.forEach(function (q) {{
        const card = el("div", "card");
        const top = el("div", "row");
        const name = q.name || q.provider || "?";
        const profile = q.profile && q.profile !== "default" && !name.split(" · ").includes(q.profile)
          ? q.profile + " · " + name : name;
        top.appendChild(el("span", "title", profile));
        const hasPct = typeof q.remaining_pct === "number" && isFinite(q.remaining_pct);
        const stale = q.availability === "stale" || (q.fresh === false && hasPct && q.availability !== "unknown");
        const av = stale ? "stale" : hasPct && q.remaining_pct === 0 && q.availability !== "unknown"
          ? "exhausted" : (q.availability || "unknown");
        top.appendChild(el("span", "badge b-" + av, AVAIL_LABELS[av] || av));
        card.appendChild(top);
        const agent = q.name?.split(" · ")[0];
        const assigned = listedProfiles.has(agent) ? []
          : active.filter(j => j.assigned && j.status === "running" && j.agent === agent);
        listedProfiles.add(agent);
        if (assigned.length) card.appendChild(el("div", "meta", "Bu profildeki aktif işler · " + assigned.map(j => "#" + j.id).join(", ")));
        const known = hasPct && av !== "unknown";
        const value = known ? "%" + q.remaining_pct.toLocaleString("tr-TR") : "bilinmiyor";
        card.appendChild(el("div", "reading", (stale ? "Son okuma · " : "Kalan · ") + value));
        if (q.shared_pool && q.quota_pool) card.appendChild(el("div", "meta", "Ortak havuz · " + q.quota_pool));
        const metaParts = [];
        if (q.window) metaParts.push("Dönem · " + q.window);
        if (fmtIso(q.observed_at)) metaParts.push("Ölçüm · " + fmtIso(q.observed_at));
        if (fmtIso(q.reset_at)) metaParts.push("Yenilenme · " + fmtIso(q.reset_at));
        if (metaParts.length) card.appendChild(el("div", "meta", metaParts.join(" · ")));
        if (known && !stale) {{
          const bar = el("div", "bar");
          const pct = Math.max(0, Math.min(100, q.remaining_pct));
          const fillClass = "bar-fill " + (pct <= 0 || av === "exhausted" ? "bad" : (pct <= 15 || av === "limited" ? "warn" : "ok"));
          const fill = el("div", fillClass);
          fill.style.width = pct + "%";
          bar.appendChild(fill);
          card.appendChild(bar);
        }}
        quotaList.appendChild(card);
      }});
    }}

    const updated = fmtIso(data.generated_at);
    subtitle.textContent = updated ? ("Salt okunur · Güncellendi " + updated) : "Salt okunur · İşlemler sohbette";
    showBanner(data.clock_skew_suspected ? "Uyarı: Kota zaman damgalarında saat kayması şüphesi var." : "");
  }}

  function denySession(message) {{
    clear(activeList);
    clear(finishedList);
    clear(quotaList);
    subtitle.textContent = "Salt okunur";
    showBanner(message);
  }}

  let inFlight = false;
  async function loadState() {{
    if (inFlight) return;
    const initData = tg && typeof tg.initData === "string" ? tg.initData : "";
    if (!initData) {{
      denySession("Bu panel yalnızca Telegram içinden açılabilir.");
      return;
    }}
    inFlight = true;
    refreshBtn.disabled = true;
    try {{
      const resp = await fetch("/api/state", {{
        method: "GET",
        headers: {{ "X-Telegram-Init-Data": initData }},
        cache: "no-store"
      }});
      if (!resp.ok) {{
        if (resp.status === 401 || resp.status === 403) {{
          denySession("Kimlik doğrulaması başarısız. Paneli Telegram sohbetinden tekrar açın.");
        }} else {{
          showBanner("Durum alınamadı. Birkaç saniye sonra Yenile'ye basın.");
        }}
        return;
      }}
      const data = await resp.json();
      renderState(data);
    }} catch (_) {{
      showBanner("Sunucuya bağlanılamadı.");
    }} finally {{
      inFlight = false;
      refreshBtn.disabled = false;
    }}
  }}

  const tabBar = document.getElementById("tabBar");
  const secActive = document.getElementById("secActive");
  const secFinished = document.getElementById("secFinished");
  const secQuotas = document.getElementById("secQuotas");
  if (tabBar) {{
    tabBar.addEventListener("click", function (ev) {{
      const btn = ev.target && ev.target.closest ? ev.target.closest(".tab-btn") : null;
      if (!btn) return;
      const tab = btn.getAttribute("data-tab") || "all";
      tabBar.querySelectorAll(".tab-btn").forEach(function (item) {{
        item.setAttribute("aria-pressed", String(item === btn));
      }});
      if (secActive) secActive.classList.toggle("hidden", tab === "quotas");
      if (secFinished) secFinished.classList.toggle("hidden", tab === "quotas");
      if (secQuotas) secQuotas.classList.toggle("hidden", tab === "jobs");
    }});
  }}
  refreshBtn.addEventListener("click", loadState);
  document.addEventListener("visibilitychange", function () {{
    if (document.visibilityState === "visible") loadState();
  }});
  loadState();
  window.setInterval(function () {{
    if (document.visibilityState === "visible") loadState();
  }}, 10000);
}})();
</script>
</body>
</html>
"""
    return html.encode("utf-8")


class MiniAppServer(http.server.ThreadingHTTPServer):
    """Hardened localhost-only HTTP server for the read-only Telegram Mini App."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        port: int,
        *,
        bot_token: str,
        allowed_user_id: int,
        miniapp_url: str | None = None,
        state_provider: Callable[[], dict[str, Any]],
        clock: Callable[[], float] = time.time,
        log: Callable[[str], None] = lambda line: None,
    ) -> None:
        self.bot_token = bot_token
        self.allowed_user_id = allowed_user_id
        self.miniapp_url = miniapp_url
        self.state_provider = state_provider
        self.clock = clock
        self.log = log
        super().__init__((BIND_HOST, int(port)), _MiniAppHandler)


class _MiniAppHandler(http.server.BaseHTTPRequestHandler):
    server: MiniAppServer
    protocol_version = "HTTP/1.1"
    server_version = "oksoko"
    sys_version = ""

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(SOCKET_TIMEOUT_SECONDS)

    def log_message(self, format: str, *args: Any) -> None:
        # Never log raw requests, headers, query strings, initData, or tokens.
        return

    def _send_security_headers(self, *, csp: str) -> None:
        self.send_header("Content-Security-Policy", csp)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Robots-Tag", "noindex, nofollow")

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        *,
        content_type: str,
        csp: str = "default-src 'none'; frame-ancestors 'none'",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self._send_security_headers(csp=csp)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def _send_json_error(self, status: int, message: str, *, code: str | None = None,
                         extra_headers: dict[str, str] | None = None) -> None:
        body = json.dumps({"error": message, **({"code": code} if code else {})}).encode("utf-8")
        self._send_bytes(status, body, content_type="application/json; charset=utf-8", extra_headers=extra_headers)

    def parse_request(self) -> bool:
        """Parse HTTP request line and headers with strict byte and count bounds."""
        self.command = None  # type: ignore[assignment]
        self.request_version = self.default_request_version
        self.close_connection = True
        if len(self.raw_requestline) > MAX_REQUEST_LINE:
            self._send_json_error(431, "request line too large")
            return False
        requestline = self.raw_requestline.decode("iso-8859-1").rstrip("\r\n")
        self.requestline = requestline
        words = requestline.split()
        if len(words) != 3:
            self._send_json_error(400, "bad request")
            return False
        command, path, version = words
        if not version.startswith("HTTP/"):
            self._send_json_error(400, "bad request")
            return False
        self.command, self.path, self.request_version = command, path, version

        header_lines: list[bytes] = []
        total_bytes = 0
        while True:
            remaining = MAX_HEADER_BYTES - total_bytes
            if remaining <= 0:
                self._send_json_error(431, "request headers too large")
                return False
            line = self.rfile.readline(remaining + 1)
            if not line:
                break
            total_bytes += len(line)
            if total_bytes > MAX_HEADER_BYTES:
                self._send_json_error(431, "request headers too large")
                return False
            if line in (b"\r\n", b"\n"):
                break
            header_lines.append(line)
            if len(header_lines) > MAX_HEADER_COUNT:
                self._send_json_error(431, "too many request headers")
                return False

        self.headers = BytesParser(_class=http.client.HTTPMessage).parsebytes(b"".join(header_lines))
        return True

    def _check_host(self) -> bool:
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1:
            self._send_json_error(400, "missing or duplicate Host header")
            return False
        server_port = int(self.server.server_address[1])
        if not is_allowed_host(hosts[0], server_port=server_port, miniapp_url=self.server.miniapp_url):
            self._send_json_error(403, "disallowed Host header")
            return False
        return True

    def _extract_init_data(self) -> str | None:
        header = self.headers.get("X-Telegram-Init-Data")
        if header is not None:
            return header.strip()
        auth = self.headers.get("Authorization")
        if isinstance(auth, str) and auth.lower().startswith("tma "):
            return auth[4:].strip()
        return None

    def _method_not_allowed(self) -> None:
        if not self._check_host():
            return
        self._send_json_error(405, "method not allowed", extra_headers={"Allow": "GET"})

    def do_POST(self) -> None:
        self._method_not_allowed()

    def do_PUT(self) -> None:
        self._method_not_allowed()

    def do_DELETE(self) -> None:
        self._method_not_allowed()

    def do_PATCH(self) -> None:
        self._method_not_allowed()

    def do_OPTIONS(self) -> None:
        self._method_not_allowed()

    def do_HEAD(self) -> None:
        self._method_not_allowed()

    def do_GET(self) -> None:
        if not self._check_host():
            return
        route = urlsplit(self.path).path
        if route == "/":
            nonce = secrets.token_urlsafe(16)
            csp = (
                f"default-src 'self'; "
                f"script-src 'self' 'nonce-{nonce}' https://telegram.org; "
                f"style-src 'self' 'nonce-{nonce}' 'unsafe-inline'; "
                f"connect-src 'self'; "
                f"base-uri 'none'; "
                f"form-action 'none'; "
                f"frame-ancestors {_FRAME_ANCESTORS}"
            )
            self._send_bytes(200, _render_html(nonce), content_type="text/html; charset=utf-8", csp=csp)
            return
        if route == "/api/state":
            try:
                verify_init_data(
                    self._extract_init_data(),
                    self.server.bot_token,
                    self.server.allowed_user_id,
                    now=self.server.clock(),
                )
            except AuthError as exc:
                self._send_json_error(exc.status_code, exc.message)
                return
            try:
                payload = self.server.state_provider()
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            except Exception:
                self.server.log("miniapp state provider failed")
                language = self.headers.get("Accept-Language", "tr")
                self._send_json_error(500, translate(language, "error.telegram_action"), code="unexpected_error")
                return
            self._send_bytes(200, body, content_type="application/json; charset=utf-8")
            return
        self._send_json_error(404, "not found")


def make_state_provider(
    paths: OksokoPaths,
    bot_db_path: Path,
    *,
    allowed_user_id: int,
    token: str,
    clock: Callable[[], float] = time.time,
    refresh_quotas: Callable[[], Any] | None = None,
    refresh_interval: float = QUOTA_REFRESH_SECONDS,
) -> Callable[[], dict[str, Any]]:
    """Build a read-only state provider backed by the bot SQLite DB and Oksoko StateStore.

    When ``refresh_quotas`` is given, a panel request starts it in a background thread at most
    once per ``refresh_interval`` seconds, so an open panel shows current quota on a later refresh.
    """
    refresh_lock = threading.Lock()
    last_refresh = [float("-inf")]

    def maybe_refresh(now: float) -> None:
        if refresh_quotas is None or now - last_refresh[0] < refresh_interval:
            return
        if not refresh_lock.acquire(blocking=False):
            return
        last_refresh[0] = now

        def run() -> None:
            try:
                refresh_quotas()
            except Exception:
                pass
            finally:
                refresh_lock.release()

        threading.Thread(target=run, name="oksoko-miniapp-quota", daemon=True).start()

    def provide() -> dict[str, Any]:
        now = clock()
        maybe_refresh(now)
        ref_dt = datetime.fromtimestamp(now, tz=timezone.utc)
        jobs = read_bot_jobs(bot_db_path, allowed_user_id)
        quotas, skew = read_quota_state(paths, now=ref_dt)
        return build_state_payload(
            jobs,
            quotas,
            allowed_user_id=allowed_user_id,
            token=token,
            clock_skew=skew,
            now=now,
        )

    return provide


def start_miniapp_server(
    port: int,
    *,
    bot_token: str,
    allowed_user_id: int,
    miniapp_url: str | None = None,
    state_provider: Callable[[], dict[str, Any]],
    clock: Callable[[], float] = time.time,
    log: Callable[[str], None] = lambda line: None,
) -> tuple[MiniAppServer, threading.Thread]:
    """Start the Mini App HTTP server on 127.0.0.1 in a daemon thread."""
    server = MiniAppServer(
        port,
        bot_token=bot_token,
        allowed_user_id=allowed_user_id,
        miniapp_url=miniapp_url,
        state_provider=state_provider,
        clock=clock,
        log=log,
    )
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.5},
        name="oksoko-miniapp",
        daemon=True,
    )
    thread.start()
    return server, thread
