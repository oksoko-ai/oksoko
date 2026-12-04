"""Loopback API tests for conversation history, admission and brand assets."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import stat
import tempfile
import threading
import unittest
import uuid
from contextlib import contextmanager, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from oksoko import claude_statusline
from oksoko.adapters.base import RunRequest
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import SHARED_DEFAULT_STATUSLINE_STATE_ENV, GlobalConfig, resolve_paths, save_global_config
from oksoko.core import OksokoEngine, PolicyViolationError
from oksoko.models import Availability, PermissionScope, QuotaSnapshot, QuotaWindow
from oksoko.telegram_bot import registered_projects
from oksoko.web import PanelServer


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
    def request(server, method, path, body=None, *, auth=True, origin=None):
        headers = {}
        if auth:
            headers["Authorization"] = f"Bearer {server.token}"
        if method == "POST":
            headers.update({"Content-Type": "application/json", "Origin": origin or server.origin})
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
            with self.assertRaisesRegex(PolicyViolationError, "only allow CHAT mode"):
                self.engine.run_managed_task(
                    project_path=Path(workspace.canonical_path), prompt="Old project entry point",
                    permission_scope=PermissionScope.WORKSPACE_WRITE,
                )

        restarted = OksokoEngine(paths=self.paths, registry=AdapterRegistry([self.adapter]))
        with self.serve(restarted) as server:
            self.assertEqual(self.request(server, "GET", "/api/chats")[1]["chats"][0]["id"], chat["id"])
            self.assertEqual(self.request(server, "GET", f"/api/chats/{chat['id']}")[1]["chat"]["messages"], messages)

    def test_quota_is_visible_and_refreshable_without_a_user_project(self) -> None:
        self.adapter.set_quota_snapshot(QuotaSnapshot(
            self.adapter.name, Availability.AVAILABLE, confidence="high",
            windows=(QuotaWindow("5h", remaining_pct=72),),
        ))
        self.engine.store.save_quota_snapshot(QuotaSnapshot("outside-allowlist", Availability.AVAILABLE))
        with self.serve(self.engine) as server:
            status, page, _ = self.request(server, "GET", "/projects", auth=False)
            self.assertEqual(status, 200)
            self.assertIn('lang="tr"', page.decode("utf-8"))
            self.assertIn("Ajan kotaları", page.decode("utf-8"))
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
            }])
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
