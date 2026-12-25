"""Loopback API tests for conversation history, admission and brand assets."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import sqlite3
import stat
import tempfile
import threading
import unittest
import uuid
from contextlib import closing, contextmanager, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit

from oksoko import claude_statusline
from oksoko.adapters.base import RunRequest
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import SHARED_DEFAULT_STATUSLINE_STATE_ENV, GlobalConfig, resolve_paths, save_global_config
from oksoko.conversation import ConversationService
from oksoko.core import OksokoEngine, PolicyViolationError
from oksoko.models import Availability, PermissionScope, QuotaSnapshot, QuotaWindow
from oksoko.telegram_bot import registered_projects
from oksoko.web import LOOPBACK, PanelServer, _PanelHandler
from oksoko.work import WorkService


class WebConversationsTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = resolve_paths(directory / "state")
        save_global_config(self.paths, GlobalConfig(allowed_providers=["chat-fixture"], max_retries=0))
        self.adapter = FakeAdapter("chat-fixture", script=[
            FakeScriptStep(stdout="Mavi kaplumbağa iyi bir örnek."),
            FakeScriptStep(stdout="Kısa yanıt."),
        ])
        self.engine = OksokoEngine(paths=self.paths, registry=AdapterRegistry([self.adapter]))

    @contextmanager
    def serve(self, engine: OksokoEngine):
        with PanelServer(engine) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
            thread.start()
            try:
                yield server
            finally:
                server.shutdown()
                thread.join()

    @staticmethod
    def request(server, method, path, body=None, *, auth=True, origin=None, lang=None):
        headers = {}
        if auth:
            headers["Authorization"] = f"Bearer {server.token}"
        if method == "POST":
            headers.update({"Content-Type": "application/json", "Origin": origin or server.origin})
        if lang is not None:
            headers["Accept-Language"] = lang
        with_client = http.client.HTTPConnection(*server.server_address, timeout=15)
        try:
            with_client.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
            response = with_client.getresponse()
            payload = response.read()
            if response.headers["Content-Type"].startswith("application/json"):
                payload = json.loads(payload)
            return response.status, payload, response.headers
        finally:
            with_client.close()

    def history_panel(self):
        conversations = ConversationService(self.engine)
        work = WorkService(conversations, start=False)
        self.addCleanup(work.close)
        host = f"{LOOPBACK}:3100"
        return SimpleNamespace(host=host, origin=f"http://{host}", token=uuid.uuid4().hex,
                               conversations=conversations, work=work)

    @staticmethod
    def history_request(server, method, path, body=None, *, auth=True):
        # Drive the real HTTP parser and handler without requiring a bound socket.
        headers = [f"{method} {path} HTTP/1.0", f"Host: {server.host}"]
        if auth:
            headers.append(f"Authorization: Bearer {server.token}")
        data = b""
        if body is not None:
            data = json.dumps(body).encode("ascii")
            headers.extend(["Content-Type: application/json", f"Content-Length: {len(data)}",
                            f"Origin: {server.origin}"])
        handler = _PanelHandler.__new__(_PanelHandler)
        handler.server = server
        handler.client_address = (LOOPBACK, 12345)
        handler.rfile = io.BytesIO("\r\n".join(headers).encode("ascii") + b"\r\n\r\n" + data)
        handler.wfile = io.BytesIO()
        handler.handle_one_request()
        response = http.client.HTTPResponse(SimpleNamespace(makefile=lambda *args: handler.wfile))
        handler.wfile.seek(0)
        response.begin()
        return response.status, json.loads(response.read())

    def test_default_screen_and_exact_transparent_logo(self) -> None:
        with self.serve(self.engine) as server:
            status, html, headers = self.request(server, "GET", "/", auth=False)
            self.assertEqual(status, 200)
            self.assertIn(b"/oksoko-symbol.png", html)
            self.assertIn("img-src 'self'", headers["Content-Security-Policy"])
            self.assertNotIn(server.token.encode(), html)
            status, png, headers = self.request(server, "GET", "/oksoko-symbol.png", auth=False)
            self.assertEqual(status, 200)
            self.assertEqual(headers["Content-Type"], "image/png")
            self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
            self.assertEqual(png[25], 6)
            asset = Path(__file__).parents[1] / "src/oksoko/assets/oksoko-symbol-transparent.png"
            self.assertEqual(hashlib.sha256(png).digest(), hashlib.sha256(asset.read_bytes()).digest())
            status, ico, headers = self.request(server, "GET", "/favicon.ico", auth=False)
            self.assertEqual(status, 200)
            self.assertEqual(headers["Content-Type"], "image/x-icon")
            self.assertEqual(ico[:4], b"\x00\x00\x01\x00")
            status, touch, headers = self.request(server, "GET", "/apple-touch-icon.png", auth=False)
            self.assertEqual(status, 200)
            self.assertEqual(headers["Content-Type"], "image/png")
            self.assertEqual(touch[:8], b"\x89PNG\r\n\x1a\n")
            self.assertEqual(self.request(server, "GET", "/projects", auth=False)[0], 200)

    def test_chat_context_history_and_retry_without_a_user_project(self) -> None:
        self.assertEqual(self.engine.store.list_projects(), [])
        with self.serve(self.engine) as server:
            self.assertEqual(self.request(server, "GET", "/api/chats", auth=False)[0], 401)
            self.assertEqual(self.request(server, "POST", "/api/chats", {}, origin="https://example.invalid")[0], 403)
            status, payload, _ = self.request(server, "GET", "/api/chat/status")
            self.assertEqual(status, 200)
            self.assertEqual(payload["status"], "ready")
            status, payload, _ = self.request(server, "POST", "/api/chats", {})
            self.assertEqual(status, 201)
            chat = payload["chat"]
            self.assertEqual(chat["messages"], [])
            self.assertEqual(self.request(server, "POST", "/api/chats", {"chat_id": chat["id"]})[1]["chat"], chat)
            for invalid in ({"chat_id": 1}, {"chat_id": "x"}, {"chat_id": chat["id"], "title": "x"}):
                self.assertEqual(self.request(server, "POST", "/api/chats", invalid)[0], 400)
            path = f"/api/chats/{chat['id']}/messages"
            status, payload, _ = self.request(server, "POST", path, {
                "text": "Bir örnek ver.", "request_id": uuid.uuid4().hex,
            })
            self.assertEqual(status, 200, payload)
            retryable = {"text": "Daha kısa anlat.", "request_id": uuid.uuid4().hex}
            status, payload, _ = self.request(server, "POST", path, retryable)
            self.assertEqual(status, 200, payload)
            messages = payload["chat"]["messages"]
            self.assertEqual([message["role"] for message in messages], ["user", "assistant", "user", "assistant"])
            self.assertEqual(messages[-1]["text"], "Kısa yanıt.")
            self.assertEqual(self.adapter.calls[-1].permission_scope, PermissionScope.CHAT_ONLY)
            self.assertIn("Mavi kaplumbağa", self.adapter.calls[-1].prompt)
            self.assertEqual(self.request(server, "POST", path, retryable)[1]["chat"]["messages"], messages)
            self.assertEqual(len(self.adapter.calls), 2)
            self.assertEqual(self.request(server, "GET", "/api/projects")[1], {"projects": []})
            self.assertEqual(registered_projects(self.paths), [])
            workspace, = self.engine.store.list_projects()
            self.assertEqual(self.request(server, "GET", f"/api/projects/{workspace.project_id}")[0], 404)
            self.assertEqual(self.request(server, "POST", "/api/chats", {
                "workspace_id": workspace.project_id,
            })[0], 404)
            with self.assertRaisesRegex(PolicyViolationError, "only allow CHAT mode"):
                self.engine.run_managed_task(
                    project_path=Path(workspace.canonical_path), prompt="Old project entry point",
                    permission_scope=PermissionScope.WORKSPACE_WRITE,
                )

        restarted = OksokoEngine(paths=self.paths, registry=AdapterRegistry([self.adapter]))
        with self.serve(restarted) as server:
            self.assertEqual(self.request(server, "GET", "/api/chats")[1]["chats"][0]["id"], chat["id"])
            self.assertEqual(self.request(server, "GET", f"/api/chats/{chat['id']}")[1]["chat"]["messages"], messages)

    def test_registered_workspace_history_isolated_by_id(self) -> None:
        projects = []
        for prefix in ("one", "two"):
            directory = self.paths.state_dir.parent / prefix / "same-name"
            directory.mkdir(parents=True)
            projects.append(self.engine.init_project(directory))
            directory.rmdir()
        first, second = projects
        self.assertEqual(first.name, second.name)
        self.assertNotEqual(first.project_id, second.project_id)
        first_query, second_query = ("?" + urlencode({"workspace_id": project.project_id}) for project in projects)

        server = self.history_panel()

        def request(method, path, body=None, **kwargs):
            return self.history_request(server, method, path, body, **kwargs)

        self.assertEqual(request("GET", "/api/chats" + first_query, auth=False)[0], 401)
        self.assertEqual(request("POST", "/api/chats", {"workspace_id": first.project_id}, auth=False)[0], 401)
        self.assertEqual(request("POST", "/api/chats", {"workspace_id": "unregistered"})[0], 404)
        for body in ({"workspace_id": None}, {"workspace_id": ""}, {"workspace_id": "../one"}):
            self.assertEqual(request("POST", "/api/chats", body)[0], 400)
        for query in ("?workspace_id=", first_query + "&" + second_query[1:], "?folder=same-name"):
            self.assertEqual(request("GET", "/api/chats" + query)[0], 400)

        def create(body):
            status, payload = request("POST", "/api/chats", body)
            self.assertEqual(status, 201, payload)
            return payload["chat"]

        legacy = create({})
        chat_a = create({"workspace_id": first.project_id})
        chat_b = create({"workspace_id": second.project_id})
        for query, chat in (("", legacy), (first_query, chat_a), (second_query, chat_b)):
            self.assertEqual(request("GET", "/api/chats" + query),
                             (200, {"chats": [{key: chat[key] for key in chat if key != "messages"}]}))
            self.assertEqual(request("GET", "/api/chats/" + chat["id"] + query), (200, {"chat": chat}))
        self.assertEqual(chat_a["workspace_id"], first.project_id)
        self.assertEqual(chat_b["workspace_id"], second.project_id)
        self.assertNotIn("workspace_id", legacy)

        path_b = "/api/chats/" + chat_b["id"]
        missing = request("GET", "/api/chats/" + uuid.uuid4().hex + first_query)
        self.assertEqual(missing[0], 404)
        self.assertEqual(request("GET", path_b + first_query), missing)
        self.assertEqual(request("GET", path_b), missing)
        self.assertEqual(request("GET", "/api/chats/" + legacy["id"] + first_query), missing)
        self.assertEqual(request("GET", path_b + second_query, auth=False)[0], 401)

        message = {"text": "Do not dispatch", "request_id": "scoped"}
        self.assertEqual(request("POST", path_b + "/messages", message)[0], 404)
        self.assertEqual(request("POST", path_b + "/messages" + second_query, message)[0], 400)
        # A project chat accepts messages only when they name its own project.
        self.assertEqual(request("POST", path_b + "/messages", {**message, "workspace_id": first.project_id})[0], 404)
        self.assertEqual(request("POST", "/api/chats/" + legacy["id"] + "/messages",
                                 {**message, "workspace_id": second.project_id})[0], 404)
        for bad in (None, "", "../one"):
            self.assertEqual(request("POST", path_b + "/messages", {**message, "workspace_id": bad})[0], 400)
        self.assertEqual(request("POST", path_b + "/messages", {**message, "folder": "x"})[0], 400)
        work = {"mode": "autopilot", "text": "Review this later", "request_id": "same-key",
                "run_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()}
        status, payload = request("POST", "/api/work", work)
        self.assertEqual(status, 202, payload)
        with patch.object(server.work.folders, "bind") as bind:
            self.assertEqual(request("POST", path_b + "/work", {**work, "folder": "same-name"})[0], 404)
            bind.assert_not_called()
        self.assertEqual(request("POST", path_b + "/work", {**work, "workspace_id": first.project_id})[0], 404)
        self.assertEqual(request("POST", path_b + "/work" + second_query, work)[0], 400)
        status, scoped_work = request("POST", "/api/work", {**work, "workspace_id": second.project_id})
        self.assertEqual(status, 202, scoped_work)
        self.assertNotEqual(scoped_work["job"]["chat_id"], payload["job"]["chat_id"])
        self.assertEqual(request("POST", "/api/work", work), (202, payload))
        status, listed = request("GET", "/api/work")
        self.assertEqual(status, 200)
        self.assertCountEqual(listed["jobs"], [payload["job"], scoped_work["job"]])
        self.assertEqual(request("GET", path_b + second_query), (200, {"chat": chat_b}))
        self.assertEqual(self.adapter.calls, [])

    def test_project_chat_sends_with_its_own_project(self) -> None:
        directory = self.paths.state_dir.parent / "project"
        directory.mkdir()
        project = self.engine.init_project(directory)
        server = self.history_panel()

        def request(method, path, body=None):
            return self.history_request(server, method, path, body)

        status, payload = request("POST", "/api/chats", {"workspace_id": project.project_id})
        self.assertEqual(status, 201, payload)
        path = "/api/chats/" + payload["chat"]["id"]
        message = {"text": "Bir örnek ver.", "request_id": uuid.uuid4().hex, "workspace_id": project.project_id}
        status, payload = request("POST", path + "/messages", message)
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["chat"]["workspace_id"], project.project_id)
        self.assertEqual([item["role"] for item in payload["chat"]["messages"]], ["user", "assistant"])
        self.assertEqual(len(self.adapter.calls), 1)
        # The chat runs in its private conversation folder, never inside the project.
        self.assertNotEqual(Path(self.adapter.calls[0].working_dir).resolve(), directory.resolve())
        self.assertEqual(self.adapter.calls[0].permission_scope, PermissionScope.CHAT_ONLY)
        listed = request("GET", "/api/chats?" + urlencode({"workspace_id": project.project_id}))[1]["chats"]
        self.assertEqual([item["id"] for item in listed], [path.rsplit("/", 1)[1]])
        self.assertEqual(request("GET", "/api/chats")[1]["chats"], [])

    def test_private_history_migration_preserves_legacy_turns(self) -> None:
        directory = self.paths.data_dir / "conversations"
        directory.mkdir(mode=0o700)
        database = directory / "history.db"
        database.touch(mode=0o600)
        chat_id = uuid.uuid4().hex
        stamp = "2026-11-30T00:00:00Z"
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.executescript("""
                CREATE TABLE chats (id TEXT PRIMARY KEY, title TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE turns (
                    sequence INTEGER PRIMARY KEY, chat_id TEXT NOT NULL REFERENCES chats(id),
                    request_key TEXT NOT NULL, user_text TEXT, assistant_text TEXT, UNIQUE (chat_id, request_key),
                    CHECK ((user_text IS NULL) = (assistant_text IS NULL))
                );
            """)
            connection.execute("INSERT INTO chats VALUES (?, ?, ?)", (chat_id, "Older chat", stamp))
            connection.execute(
                "INSERT INTO turns (chat_id, request_key, user_text, assistant_text) VALUES (?, ?, ?, ?)",
                (chat_id, hashlib.sha256(b"original").hexdigest(), "Earlier question", "Earlier answer"),
            )
        project_dir = self.paths.state_dir.parent / "registered-project"
        project_dir.mkdir()
        project = self.engine.init_project(project_dir)
        query = "?" + urlencode({"workspace_id": project.project_id})
        path = f"/api/chats/{chat_id}"
        expected = {"id": chat_id, "title": "Older chat", "updated_at": stamp,
                    "messages": [{"role": "user", "text": "Earlier question"},
                                 {"role": "assistant", "text": "Earlier answer"}]}
        for _ in range(2):
            server = self.history_panel()
            self.assertEqual(self.history_request(server, "GET", path), (200, {"chat": expected}))
            self.assertEqual(self.history_request(server, "GET", "/api/chats" + query), (200, {"chats": []}))
            self.assertEqual(self.history_request(server, "GET", path + query)[0], 404)
            self.assertEqual(self.history_request(server, "POST", path + "/messages", {
                "text": "Earlier question", "request_id": "original",
            }), (200, {"chat": expected}))
        self.assertEqual(stat.S_IMODE(database.stat().st_mode), 0o600)
        self.assertEqual(self.adapter.calls, [])

    def test_quota_is_visible_and_refreshable_without_a_user_project(self) -> None:
        snapshot = QuotaSnapshot(
            self.adapter.name, Availability.AVAILABLE, confidence="high",
            windows=(QuotaWindow("5h", remaining_pct=72),),
        )
        self.adapter.set_quota_snapshot(snapshot)
        self.engine.store.save_quota_snapshot(QuotaSnapshot("outside-allowlist", Availability.AVAILABLE))
        with self.serve(self.engine) as server:
            status, page, _ = self.request(server, "GET", "/projects", auth=False, lang="tr")
            self.assertEqual(status, 200)
            self.assertIn('lang="tr"', page.decode("utf-8"))
            status, agents, _ = self.request(server, "GET", "/app/js/views/agents.js", auth=False)
            self.assertEqual(status, 200)
            self.assertIn(b"quotaRing(remaining,", agents)
            self.assertEqual(self.request(server, "GET", "/api/projects")[1], {"projects": []})
            self.assertEqual(self.request(server, "GET", "/api/quota", auth=False)[0], 401)
            self.assertEqual(self.request(server, "POST", "/api/quota", {}, auth=False)[0], 401)
            self.assertEqual(self.request(server, "POST", "/api/quota", {}, origin="null")[0], 403)
            self.assertEqual(self.request(server, "POST", "/api/quota", {"provider": "outside-allowlist"})[0], 400)

            status, body, _ = self.request(server, "GET", "/api/quota")
            self.assertEqual(status, 200)
            self.assertEqual(body["quotas"], [{
                "name": self.adapter.name, "status": "unknown", "remaining_pct": None, "reset_at": None,
            }])
            self.assertIsNone(self.engine.store.get_quota_snapshot(self.adapter.name))

            status, body, _ = self.request(server, "POST", "/api/quota", {})
            self.assertEqual(status, 200, body)
            self.assertEqual(body["quotas"], [{
                "name": self.adapter.name, "status": "available", "remaining_pct": 72, "reset_at": None,
                "observed_at": snapshot.observed_at, "quota_pool": f"{self.adapter.name}:default",
                "shared_pool": False, "window": "5h",
            }])
            self.assertIs(type(body["quotas"][0]["remaining_pct"]), int)
            self.assertIs(body["quotas"][0]["shared_pool"], False)
            self.assertEqual(self.request(server, "GET", "/api/quota")[1], body)
            self.assertEqual(self.adapter.calls, [])
            self.assertEqual(self.engine.store.list_projects(), [])

    def test_panel_reads_shared_stale_claude_quota_on_get(self) -> None:
        shared = self.paths.state_dir.parent / "shared"
        now = datetime.now(timezone.utc)
        settings = {
            "OKSOKO_HOME": str(shared), "CLAUDE_CONFIG_DIR": "",
            "OKSOKO_CLAUDE_STATUSLINE_TTL_SECONDS": "300",
            SHARED_DEFAULT_STATUSLINE_STATE_ENV: str(shared / "state"),
        }
        raw = {"rate_limits": {"seven_day": {
            "used_percentage": 80, "resets_at": int((now + timedelta(hours=3)).timestamp()),
        }}}
        with patch.dict(os.environ, settings), patch.object(
            claude_statusline, "utc_now_iso", return_value=(now - timedelta(minutes=20)).isoformat(),
        ):
            claude_statusline.write_statusline("default", False, io.BytesIO(json.dumps(raw).encode()), io.BytesIO())
            self.engine.registry.register(ClaudeAdapter())
            self.engine.config.allowed_providers.append("claude")
            with self.serve(self.engine) as server:
                status, body, _ = self.request(server, "GET", "/api/quota")
                self.assertEqual(status, 200)
                quota = next(item for item in body["quotas"] if item["name"] == "claude")
                self.assertEqual((quota["status"], quota["remaining_pct"]), ("stale", 20))
                self.assertIsNone(self.engine.store.get_quota_snapshot("claude"))

    def test_codex_ignores_only_empty_git_markers_for_internal_chat(self) -> None:
        workspace = self.paths.conversation_workspace_dir / "test"
        workspace.mkdir(parents=True)
        marker = self.paths.state_dir / ".git"
        marker.mkdir()
        state_roots = (self.paths.config_dir, self.paths.data_dir, self.paths.state_dir)
        request = RunRequest("Hello", workspace, PermissionScope.CHAT_ONLY,
                             binary_path="codex", expected_state_roots=state_roots)
        adapter = CodexAdapter()
        self.assertIn("--skip-git-repo-check", adapter.build_command(request))
        self.assertNotIn("--skip-git-repo-check",
                         adapter.build_command(replace(request, permission_scope=PermissionScope.READ_ONLY)))
        (marker / "HEAD").write_text("ref: refs/heads/main\n")
        self.assertNotIn("--skip-git-repo-check", adapter.build_command(request))

    def test_optional_browser_launcher_keeps_access_key_out_of_cli_output(self) -> None:
        stdout = StringIO()
        opened = []

        def inspect_launcher(uri):
            path = Path(urlsplit(uri).path)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(path.name, "open-oksoko.html")
            key = path.with_name("access-key").read_text(encoding="ascii").strip()
            self.assertIn("/#access=" + key, path.read_text(encoding="utf-8"))
            self.assertNotIn(key, stdout.getvalue())
            opened.append(path)
            return True

        with redirect_stdout(stdout), patch("oksoko.web.webbrowser.open", side_effect=inspect_launcher), \
                patch.object(PanelServer, "serve_forever"):
            self.assertEqual(main(["web", "--port", "0", "--open"], engine=self.engine), 0)
        self.assertEqual(len(opened), 1)
        self.assertFalse(opened[0].exists())
