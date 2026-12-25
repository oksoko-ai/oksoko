"""Offline tests for the read-only Telegram Mini App ("İşlerim") server."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import io
import json
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from oksoko import telegram_bot as tb
from oksoko import telegram_miniapp as ma
from oksoko.config import resolve_paths
from oksoko.models import Availability, QuotaSnapshot, QuotaWindow
from oksoko.store import StateStore

OWNER = 1111
STRANGER = 2222
TOKEN = "123456789:" + "A" * 35
MINIAPP_URL = "https://oksoko-host.tail12345.ts.net"


def build_init_data(
    *,
    token: str = TOKEN,
    user_id: int = OWNER,
    auth_date: int = 1_700_000_000,
    extra: dict[str, str] | None = None,
    override_hash: str | None = None,
) -> str:
    fields: dict[str, str] = {
        "auth_date": str(auth_date),
        "query_id": "AAEAAAE",
        "user": json.dumps({"id": user_id, "first_name": "Owner"}, separators=(",", ":")),
    }
    if extra:
        fields.update(extra)
    data_check_string = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret_key = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
    digest = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    fields["hash"] = digest if override_hash is None else override_hash
    return urlencode(fields)


class InitDataVerificationTests(unittest.TestCase):
    def test_valid_init_data_passes(self) -> None:
        now = 1_700_000_100.0
        raw = build_init_data(auth_date=1_700_000_000)
        verified = ma.verify_init_data(raw, TOKEN, OWNER, now=now)
        self.assertEqual(verified["user_id"], OWNER)
        self.assertEqual(verified["auth_date"], 1_700_000_000)

    def test_bad_hash_is_rejected(self) -> None:
        now = 1_700_000_100.0
        raw = build_init_data(auth_date=1_700_000_000, override_hash="0" * 64)
        with self.assertRaises(ma.AuthError) as ctx:
            ma.verify_init_data(raw, TOKEN, OWNER, now=now)
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertNotIn(TOKEN, str(ctx.exception))

    def test_wrong_token_signature_is_rejected(self) -> None:
        now = 1_700_000_100.0
        raw = build_init_data(token="999999999:" + "B" * 35, auth_date=1_700_000_000)
        with self.assertRaises(ma.AuthError) as ctx:
            ma.verify_init_data(raw, TOKEN, OWNER, now=now)
        self.assertEqual(ctx.exception.status_code, 401)

    def test_old_auth_date_is_rejected(self) -> None:
        auth_date = 1_700_000_000
        raw = build_init_data(auth_date=auth_date)
        with self.assertRaises(ma.AuthError) as ctx:
            ma.verify_init_data(raw, TOKEN, OWNER, now=auth_date + ma.INIT_DATA_MAX_AGE_SECONDS + 1)
        self.assertEqual(ctx.exception.status_code, 401)

    def test_wrong_user_is_rejected(self) -> None:
        now = 1_700_000_100.0
        raw = build_init_data(user_id=STRANGER, auth_date=1_700_000_000)
        with self.assertRaises(ma.AuthError) as ctx:
            ma.verify_init_data(raw, TOKEN, OWNER, now=now)
        self.assertEqual(ctx.exception.status_code, 403)

    def test_missing_or_empty_init_data_is_rejected(self) -> None:
        for missing in (None, "", "   "):
            with self.assertRaises(ma.AuthError) as ctx:
                ma.verify_init_data(missing, TOKEN, OWNER, now=1_700_000_100.0)
            self.assertEqual(ctx.exception.status_code, 401)


class MiniAppServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 1_700_000_100.0
        self.logs: list[str] = []
        self.fake_jobs: list[dict[str, object]] = [
            {
                "id": 1,
                "chat_id": OWNER,
                "project_name": "oksoko",
                "text": "README incele ghp_" + "x" * 36,
                "scope": "read_only",
                "agent": "claude",
                "status": "succeeded",
                "created_at": 1_699_999_000.0,
                "started_at": 1_699_999_010.0,
                "finished_at": 1_699_999_500.0,
                "task_id": "tsk-old",
            },
            {
                "id": 2,
                "chat_id": OWNER,
                "project_name": "kalem",
                "text": "Kayıt formunu düzelt",
                "scope": "workspace_write",
                "agent": "codex-2",
                "status": "running",
                "created_at": 1_700_000_000.0,
                "started_at": 1_700_000_005.0,
                "finished_at": None,
                "task_id": "tsk-run",
            },
            {
                "id": 3,
                "chat_id": OWNER,
                "project_name": "kalem",
                "text": "Testleri kontrol et",
                "scope": "read_only",
                "agent": None,
                "status": "queued",
                "created_at": 1_700_000_020.0,
                "started_at": None,
                "finished_at": None,
                "task_id": None,
            },
            {
                "id": 4,
                "chat_id": STRANGER,
                "project_name": "secret-project",
                "text": "foreign job must never appear",
                "scope": "read_only",
                "agent": None,
                "status": "running",
                "created_at": 1_700_000_030.0,
                "started_at": 1_700_000_030.0,
                "finished_at": None,
                "task_id": "tsk-foreign",
            },
        ]
        self.fake_quotas = [
            {
                "name": "codex-2",
                "provider": "codex",
                "profile": "codex-2",
                "quota_pool": "codex:codex-2",
                "availability": "available",
                "remaining_pct": 82.0,
                "reset_at": "2026-12-01T18:00:00+00:00",
                "fresh": True,
            },
            {
                "name": "claude",
                "provider": "claude",
                "profile": "default",
                "quota_pool": "claude:default",
                "availability": "exhausted",
                "remaining_pct": 0.0,
                "reset_at": "2026-12-01T19:00:00+00:00",
                "fresh": True,
            },
        ]
        self.server, self.thread = ma.start_miniapp_server(
            0,
            bot_token=TOKEN,
            allowed_user_id=OWNER,
            miniapp_url=MINIAPP_URL,
            state_provider=lambda: ma.build_state_payload(
                self.fake_jobs,
                self.fake_quotas,
                allowed_user_id=OWNER,
                token=TOKEN,
                now=self.now,
            ),
            clock=lambda: self.now,
            log=self.logs.append,
        )
        self.host, self.port = self.server.server_address

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)

    def _request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        host_header: str | None = None,
    ) -> tuple[int, http.client.HTTPMessage, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5.0)
        try:
            req_headers = dict(headers or {})
            if host_header is not None:
                req_headers["Host"] = host_header
            conn.request(method, path, headers=req_headers)
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, resp.headers, body
        finally:
            conn.close()

    def test_server_binds_loopback_only_in_daemon_thread(self) -> None:
        self.assertEqual(self.host, "127.0.0.1")
        self.assertTrue(self.thread.daemon)
        self.assertTrue(self.thread.is_alive())

    def test_root_serves_self_contained_turkish_html_with_security_headers(self) -> None:
        status, headers, body = self._request("GET", "/", host_header="oksoko-host.tail12345.ts.net")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(headers.get("Referrer-Policy"), "no-referrer")
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertIsNone(headers.get("Set-Cookie"))
        csp = headers.get("Content-Security-Policy", "")
        self.assertIn("default-src 'self'", csp)
        self.assertIn("https://telegram.org", csp)
        self.assertIn("frame-ancestors https://web.telegram.org", csp)

        html = body.decode("utf-8")
        self.assertIn("İşlerim", html)
        self.assertIn("https://telegram.org/js/telegram-web-app.js", html)
        self.assertIn("textContent", html)
        self.assertNotIn("innerHTML", html)
        self.assertNotIn(TOKEN, html)

    def test_api_state_returns_jobs_queues_and_quotas_for_valid_init_data(self) -> None:
        init_data = build_init_data(auth_date=int(self.now) - 30)
        status, headers, body = self._request(
            "GET",
            "/api/state",
            headers={"X-Telegram-Init-Data": init_data},
            host_header=f"127.0.0.1:{self.port}",
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(headers.get("Referrer-Policy"), "no-referrer")
        self.assertIsNone(headers.get("Set-Cookie"))

        payload = json.loads(body.decode("utf-8"))
        # Running first, then queued, then finished; foreign user filtered out
        self.assertEqual([j["id"] for j in payload["jobs"]], [2, 3, 1])
        self.assertEqual(payload["jobs"][0]["status"], "running")
        self.assertEqual(payload["jobs"][0]["agent"], "codex-2")
        self.assertEqual(payload["jobs"][0]["scope"], "workspace_write")
        # Internal task IDs stay on the server
        self.assertNotIn("task_id", payload["jobs"][0])
        # Secret in job text is redacted
        self.assertNotIn("ghp_", payload["jobs"][2]["text"])
        # Per-project queue
        self.assertEqual(len(payload["queues"]), 1)
        self.assertEqual(payload["queues"][0]["project"], "kalem")
        self.assertEqual(payload["queues"][0]["running_count"], 1)
        self.assertEqual(payload["queues"][0]["queued_count"], 1)
        # Quotas
        self.assertEqual(len(payload["quotas"]), 2)
        self.assertEqual(payload["quotas"][0]["name"], "codex-2")
        self.assertEqual(payload["quotas"][0]["remaining_pct"], 82.0)

    def test_api_state_auth_rejections_and_never_logs_secrets(self) -> None:
        stderr_buf = io.StringIO()
        valid_stranger = build_init_data(user_id=STRANGER, auth_date=int(self.now))
        bad_sig = build_init_data(auth_date=int(self.now), override_hash="f" * 64)
        expired = build_init_data(auth_date=int(self.now) - ma.INIT_DATA_MAX_AGE_SECONDS - 10)
        with redirect_stderr(stderr_buf):
            for header_val, expected_status in (
                (None, 401),
                (bad_sig, 401),
                (expired, 401),
                (valid_stranger, 403),
            ):
                hdrs = {"X-Telegram-Init-Data": header_val} if header_val is not None else {}
                status, _, _ = self._request("GET", "/api/state", headers=hdrs)
                self.assertEqual(status, expected_status)
        combined = "\n".join(self.logs) + "\n" + stderr_buf.getvalue()
        self.assertNotIn(TOKEN, combined)
        self.assertNotIn(valid_stranger, combined)
        self.assertNotIn(bad_sig, combined)
        self.assertNotIn(expired, combined)

    def test_host_header_rejection(self) -> None:
        for bad_host in ("evil.example.com", "localhost", f"localhost:{self.port}", "0.0.0.0", "127.0.0.1:9999"):
            status, _, _ = self._request("GET", "/", host_header=bad_host)
            self.assertEqual(status, 403, f"expected 403 for Host={bad_host}")
        for ok_host in ("127.0.0.1", f"127.0.0.1:{self.port}", "oksoko-host.tail12345.ts.net",
                        "oksoko-host.tail12345.ts.net:443"):
            status, _, _ = self._request("GET", "/", host_header=ok_host)
            self.assertEqual(status, 200, f"expected 200 for Host={ok_host}")

    def test_mutating_methods_return_405(self) -> None:
        init_data = build_init_data(auth_date=int(self.now))
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            for path in ("/", "/api/state"):
                status, headers, _ = self._request(
                    method,
                    path,
                    headers={"X-Telegram-Init-Data": init_data},
                )
                self.assertEqual(status, 405, f"expected 405 for {method} {path}")
                self.assertEqual(headers.get("Allow"), "GET")

    def test_oversized_headers_return_431(self) -> None:
        with socket.create_connection(("127.0.0.1", self.port), timeout=5.0) as sock:
            big_value = "x" * (ma.MAX_HEADER_BYTES + 1024)
            raw = (
                f"GET / HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"X-Oversized: {big_value}\r\n\r\n"
            ).encode("ascii")
            sock.sendall(raw)
            response = sock.recv(4096).decode("iso-8859-1")
        self.assertTrue(response.startswith("HTTP/1.1 431 "))


class RealReadOnlyStoreProviderTests(unittest.TestCase):
    def test_a_job_that_finishes_between_queries_appears_once(self):
        db = Path(self.enterContext(tempfile.TemporaryDirectory())) / "bot.db"
        writer = tb.BotStore(db)
        self.addCleanup(writer.close)
        writer.conn.execute("PRAGMA journal_mode=WAL")
        job = writer.add_job(OWNER, "/p", "project", "Review", 10.0)
        writer.update_job(job, status="running")

        class Reader(sqlite3.Connection):
            def execute(self, sql, *args):
                if "status NOT IN" in sql:
                    writer.update_job(job, status="completed", finished_at=20.0)
                return super().execute(sql, *args)

        connect = sqlite3.connect
        with patch.object(ma.sqlite3, "connect", lambda *args, **kw: connect(*args, factory=Reader, **kw)):
            jobs = ma.read_bot_jobs(db, OWNER)
        self.assertEqual([(row["id"], row["status"]) for row in jobs], [(job, "running")])
        self.assertEqual(ma.read_bot_jobs(db, OWNER)[0]["status"], "completed")

    def test_make_state_provider_reads_bot_db_and_quota_store_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = resolve_paths(Path(tmp))
            bot_db = paths.state_dir / "telegram" / "bot.db"
            bot_store = tb.BotStore(bot_db)
            try:
                job_id = bot_store.add_job(OWNER, "/p/oksoko", "oksoko", "Kontrol et", 1_700_000_000.0)
                bot_store.update_job(job_id, status="running", started_at=1_700_000_005.0, task_id="tsk-1")
            finally:
                bot_store.conn.close()

            now_dt = datetime(2026, 12, 1, 13, 0, 0, tzinfo=timezone.utc)
            state_store = StateStore(paths.db_file, create=True)
            state_store.save_quota_snapshot(
                QuotaSnapshot(
                    provider="codex",
                    availability=Availability.AVAILABLE,
                    observed_at=now_dt.isoformat(),
                    ttl_seconds=300,
                    auth_profile="default",
                    windows=(
                        QuotaWindow(
                            name="5h",
                            remaining_pct=74.0,
                            reset_at=(now_dt + timedelta(hours=3)).isoformat(),
                        ),
                    ),
                )
            )
            provider = ma.make_state_provider(
                paths,
                bot_db,
                allowed_user_id=OWNER,
                token=TOKEN,
                clock=lambda: now_dt.timestamp(),
            )
            state = provider()
            self.assertEqual(len(state["jobs"]), 1)
            self.assertEqual(state["jobs"][0]["id"], job_id)
            self.assertEqual(state["jobs"][0]["status"], "running")
            self.assertEqual(len(state["quotas"]), 1)
            self.assertEqual(state["quotas"][0]["provider"], "codex")
            self.assertEqual(state["quotas"][0]["remaining_pct"], 74.0)
            self.assertEqual(state["quotas"][0]["availability"], "available")
            self.assertIsNotNone(state["quotas"][0]["reset_at"])

    def test_a_busy_bot_database_is_an_error_and_not_an_empty_list(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        paths, db = resolve_paths(root / "state"), root / "bot.db"
        self.assertEqual(ma.read_bot_jobs(db, OWNER), [])  # A missing database means no jobs.
        writer = tb.BotStore(db)
        self.addCleanup(writer.close)
        writer.add_job(OWNER, "/p", "project", "Review", 10.0)
        holder = sqlite3.connect(db, isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute("BEGIN EXCLUSIVE")
        connect = sqlite3.connect
        # The reader fails at once instead of waiting for the lock.
        self.enterContext(patch.object(ma.sqlite3, "connect",
                                       lambda *args, **kw: connect(*args, **{**kw, "timeout": 0})))
        with self.assertRaises(sqlite3.OperationalError):
            ma.read_bot_jobs(db, OWNER)
        provide = ma.make_state_provider(paths, db, allowed_user_id=OWNER, token=TOKEN, clock=lambda: 20.0)
        server, thread = ma.start_miniapp_server(0, bot_token=TOKEN, allowed_user_id=OWNER, state_provider=provide,
                                                 clock=lambda: 20.0)
        self.addCleanup(thread.join, 2.0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5.0)
        self.addCleanup(conn.close)
        conn.request("GET", "/api/state", headers={"X-Telegram-Init-Data": build_init_data(auth_date=10)})
        response = conn.getresponse()
        self.assertEqual((response.status, json.loads(response.read())["code"]), (500, "unexpected_error"))
        holder.execute("ROLLBACK")
        self.assertEqual([job["text"] for job in provide()["jobs"]], ["Review"])

    def test_a_bot_database_that_cannot_be_reached_is_an_error_and_not_an_empty_list(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        paths, db = resolve_paths(root / "state"), root / "bot.db"
        writer = tb.BotStore(db)
        self.addCleanup(writer.close)
        writer.add_job(OWNER, "/p", "project", "Review", 10.0)
        stat, exists = Path.stat, Path.exists

        def denied(path, *args, **kwargs):  # As in a directory that this account cannot search.
            if path == db:
                raise PermissionError(13, "Permission denied", str(path))
            return stat(path, *args, **kwargs)

        def hidden(path, *args, **kwargs):  # Since Python 3.14, Path.exists() answers False there.
            return path != db and exists(path, *args, **kwargs)

        provide = ma.make_state_provider(paths, db, allowed_user_id=OWNER, token=TOKEN, clock=lambda: 20.0)
        server, thread = ma.start_miniapp_server(0, bot_token=TOKEN, allowed_user_id=OWNER, state_provider=provide,
                                                 clock=lambda: 20.0)
        self.addCleanup(thread.join, 2.0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5.0)
        self.addCleanup(conn.close)
        with patch.object(Path, "stat", denied), patch.object(Path, "exists", hidden):
            with self.assertRaises(PermissionError):
                ma.read_bot_jobs(db, OWNER)
            conn.request("GET", "/api/state", headers={"X-Telegram-Init-Data": build_init_data(auth_date=10)})
            response = conn.getresponse()
            self.assertEqual((response.status, json.loads(response.read())["code"]), (500, "unexpected_error"))
        self.assertEqual([job["text"] for job in provide()["jobs"]], ["Review"])

    def test_miniapp_module_never_uses_shell(self) -> None:
        source = Path(ma.__file__).read_text(encoding="utf-8")
        self.assertNotIn("shell=True", source)
        self.assertNotIn("os.system", source)


if __name__ == "__main__":
    unittest.main()


class MiniAppQuotaFreshnessTests(unittest.TestCase):
    def test_stale_snapshot_keeps_last_value_and_time(self):
        now = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc)
        snap = QuotaSnapshot(
            "codex", Availability.AVAILABLE, source="test", confidence="high",
            windows=(QuotaWindow("5h", remaining_pct=43.0),),
            observed_at=(now - timedelta(hours=1)).isoformat(),
        )
        items, _ = ma.summarize_quota_snapshots({"codex": snap}, now=now)
        self.assertEqual(items[0]["availability"], "stale")
        self.assertEqual(items[0]["remaining_pct"], 43.0)
        self.assertFalse(items[0]["fresh"])
        self.assertEqual(items[0]["observed_at"], snap.observed_at)

    def test_stale_claude_statusline_keeps_unexpired_windows(self):
        now = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc)
        snap = QuotaSnapshot(
            "claude", Availability.AVAILABLE, source="claude_statusline", confidence="medium",
            windows=(
                QuotaWindow("5h", remaining_pct=97, reset_at=(now - timedelta(minutes=5)).isoformat()),
                QuotaWindow("7d", remaining_pct=30, reset_at=(now + timedelta(days=3)).isoformat()),
            ),
            observed_at=(now - timedelta(hours=2)).isoformat(), ttl_seconds=300,
        )
        items, _ = ma.summarize_quota_snapshots({"claude": snap}, now=now)
        self.assertEqual(items[0]["availability"], "stale")
        self.assertEqual(items[0]["remaining_pct"], 30)

    def test_stored_windows_use_one_active_reading_through_reset(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        later = now + timedelta(hours=1)
        snap = QuotaSnapshot(
            "codex", Availability.AVAILABLE, observed_at=now.isoformat(), ttl_seconds=60,
            windows=(QuotaWindow("5h", 5, reset_at=now.isoformat()),
                     QuotaWindow("weekly", 40, reset_at=later.isoformat()),
                     QuotaWindow("unknown", None, reset_at=(later + timedelta(days=1)).isoformat())),
        )
        for ref, expected in (
            (now, ("weekly", 40, later.isoformat(), "available")),
            (now + timedelta(minutes=2), ("weekly", 40, later.isoformat(), "stale")),
            (later, (None, None, None, "unknown")),
        ):
            with self.subTest(ref=ref):
                rows, _ = ma.summarize_quota_snapshots({"test": snap}, now=ref)
                row = rows[0]
                self.assertEqual((row["window"], row["remaining_pct"], row["reset_at"], row["availability"]), expected)
                self.assertEqual(row["observed_at"], snap.observed_at)

    def test_model_pool_display_drops_each_window_when_it_resets(self):
        reset = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc)
        weekly = reset + timedelta(minutes=1)
        snap = QuotaSnapshot(
            "agy", Availability.EXHAUSTED, source="agy /usage",
            observed_at=(reset - timedelta(seconds=5)).isoformat(), ttl_seconds=180,
            model_pools={"agy:default:Gemini Models": (
                QuotaWindow("5h", remaining_pct=0, reset_at=reset.isoformat()),
                QuotaWindow("weekly", remaining_pct=30, reset_at=weekly.isoformat()),
            )},
        )
        for now, availability, remaining, next_reset in (
            (reset - timedelta(seconds=1), "exhausted", 0, reset.isoformat()),
            (reset, "available", 30, weekly.isoformat()),
            (weekly, "unknown", None, None),
        ):
            with self.subTest(now=now):
                items, _ = ma.summarize_quota_snapshots({"agy": snap}, now=now)
                self.assertEqual(items[0]["availability"], availability)
                self.assertEqual(items[0]["remaining_pct"], remaining)
                self.assertEqual(items[0]["reset_at"], next_reset)
                self.assertEqual(items[0]["fresh"], remaining is not None)

    def test_panel_requests_refresh_quota_at_most_once_per_interval(self):
        import threading
        calls = []
        done = threading.Event()

        def refresh():
            calls.append(1)
            done.set()

        clock = [1000.0]
        with tempfile.TemporaryDirectory() as tmp:
            provide = ma.make_state_provider(
                resolve_paths(Path(tmp) / "state"), Path(tmp) / "bot.db", allowed_user_id=1, token="t",
                clock=lambda: clock[0], refresh_quotas=refresh, refresh_interval=180,
            )
            provide()
            self.assertTrue(done.wait(5))
            clock[0] += 60
            provide()
            clock[0] += 200
            done.clear()
            provide()
            self.assertTrue(done.wait(5))
        self.assertEqual(len(calls), 2)


class MiniAppQueueTests(unittest.TestCase):
    def test_projects_with_one_name_in_two_directories_keep_their_own_queues(self):
        def job(number, directory, status):
            return {"id": number, "chat_id": OWNER, "project_path": f"/home/owner/{directory}/demo",
                    "project_name": "demo", "text": f"Job {number}", "status": status, "created_at": float(number)}

        rows = [job(1, "b", "running"), job(2, "b", "queued"), job(3, "a", "running"), job(4, "a", "queued"),
                job(5, "a", "queued"), job(6, "a", "paused_quota")]
        payload = ma.build_state_payload(rows, [], allowed_user_id=OWNER, now=10.0)
        self.assertEqual([(queue["project"], queue["running_count"], [item["id"] for item in queue["queued"]])
                          for queue in payload["queues"]], [("demo (1)", 1, [4, 5]), ("demo (2)", 1, [2])])
        self.assertEqual({item["project"] for item in payload["jobs"]}, {"demo"})
        self.assertNotIn("/home/owner", json.dumps(payload))
        # A single directory keeps its plain name.
        payload = ma.build_state_payload(rows[:2], [], allowed_user_id=OWNER, now=10.0)
        self.assertEqual([queue["project"] for queue in payload["queues"]], ["demo"])


MINIAPP_PAGE = r"""
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";

class Node {
  constructor(tag) { Object.assign(this, {tag, children: [], style: {}, dataset: {}, text: "", listeners: {}}); }
  get firstChild() { return this.children[0]; }
  get textContent() { return this.text + this.children.map(child => child.textContent).join("\n"); }
  set textContent(value) { this.children = []; this.text = String(value); }
  appendChild(child) { this.children.push(child); return child; }
  removeChild(child) { this.children = this.children.filter(item => item !== child); }
  addEventListener(type, listener) { this.listeners[type] = listener; }
  setAttribute() {}
  querySelectorAll() { return []; }
  get classList() { return {add() {}, remove() {}, toggle() {}}; }
}
const nodes = new Map();
globalThis.document = Object.assign(new Node("document"), {
  createElement: tag => new Node(tag),
  getElementById: id => nodes.get(id) ?? nodes.set(id, new Node("div")).get(id),
  documentElement: new Node("html"), body: new Node("body"), visibilityState: "visible",
});
const responses = [new Response(process.argv[2], {status: 200}),
                   new Response(JSON.stringify({error: "Failed", code: "unexpected_error"}), {status: 500})];
globalThis.window = {Telegram: {WebApp: {initData: "fixture", ready() {}, expand() {}, onEvent() {}, themeParams: {}}},
  setInterval() {}, addEventListener() {}};
globalThis.fetch = async () => responses.shift();
const settle = async () => {
  for (let count = 0; count < 10; count++) await new Promise(resolve => setImmediate(resolve));
};
const shown = () => ["activeList", "finishedList", "quotaList"].map(id => nodes.get(id).textContent);
new Function(readFileSync(process.argv[3], "utf8"))();
await settle();
const before = shown();
document.listeners.visibilitychange();
await settle();
assert.equal(responses.length, 0);
console.log(JSON.stringify({before, after: shown(), banner: nodes.get("banner").textContent}));
"""


@unittest.skipUnless(shutil.which("node"), "Node.js is required to run the Mini App script")
class MiniAppPageTests(unittest.TestCase):
    def test_the_page_keeps_its_last_state_after_an_error(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        html = ma._render_html("fixture-nonce").decode("utf-8")
        (root / "page.js").write_text(html.split('<script nonce="fixture-nonce">', 1)[1].split("</script>", 1)[0],
                                      encoding="utf-8")
        (root / "run.mjs").write_text(MINIAPP_PAGE, encoding="utf-8")
        state = {"jobs": [{"id": 7, "project": "demo", "status": "running", "text": "Review"},
                          {"id": 6, "project": "demo", "status": "succeeded", "text": "Done"}],
                 "quotas": [{"name": "codex", "availability": "available", "remaining_pct": 50}]}
        result = subprocess.run(["node", str(root / "run.mjs"), json.dumps(state), str(root / "page.js")],
                                capture_output=True, text=True, timeout=20, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        shown = json.loads(result.stdout)
        self.assertIn("#7", shown["before"][0])
        self.assertIn("#6", shown["before"][1])
        self.assertIn("codex", shown["before"][2])
        self.assertEqual(shown["after"], shown["before"])
        self.assertIn("Durum alınamadı", shown["banner"])
