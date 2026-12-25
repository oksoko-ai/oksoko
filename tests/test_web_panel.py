"""Offline tests for the real HTTP panel and managed job flow."""

from __future__ import annotations

import http.client
import json
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine
from oksoko.models import Availability, Mode, PermissionScope, QuotaSnapshot, QuotaWindow
from oksoko.web import ATTEMPT_TIMEOUT, MAX_BODY, MAX_PROMPT, MAX_WAITING, PanelServer


class TestWebPanel(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        project_path = root / "café <demo>"
        project_path.mkdir()
        self.launched = threading.Event()
        self.release = threading.Event()

        def complete(request, call_number):
            if call_number == 1:
                self.launched.set()
                if not self.release.wait(timeout=8):
                    return FakeScriptStep(returncode=1, stderr="Test never released the adapter")
            return FakeScriptStep(stdout='<img src=x onerror=alert(1)>\nAPI_KEY="fake-secret-value"')

        self.adapter = FakeAdapter(
            "offline-fixture", dynamic_handler=complete,
            quota_snapshot=QuotaSnapshot(
                "offline-fixture", Availability.AVAILABLE, confidence="high",
                windows=(QuotaWindow("fixture", remaining_pct=74),),
            ),
        )
        self.engine = OksokoEngine(paths=resolve_paths(root / "state"), registry=AdapterRegistry([self.adapter]))
        self.project = self.engine.init_project(project_path, allowed_providers=[self.adapter.name, "unobserved"])
        self.server = self.enterContext(PanelServer(self.engine))
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.release.set)
        self.state_path = f"/api/projects/{quote(self.project.project_id)}"

    def request(self, method, path, *, authenticated=True, headers=None, body=None):
        outgoing = {}
        if authenticated:
            outgoing["Authorization"] = f"Bearer {self.server.token}"
        if method == "POST":
            outgoing.update({"Origin": self.server.origin, "Content-Type": "application/json"})
        outgoing.update(headers or {})
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=4)
        try:
            conn.request(method, path, body=body, headers=outgoing)
            response = conn.getresponse()
            payload = response.read()
            if response.headers["Content-Type"].startswith("application/json"):
                payload = json.loads(payload)
            return response.status, payload, response.headers
        finally:
            conn.close()

    def submit(self, prompt, *, provider=None, **kwargs):
        job = {"project_id": self.project.project_id, "prompt": prompt}
        if provider is not None:
            job["provider"] = provider
        return self.request("POST", "/api/jobs", body=json.dumps(job), **kwargs)

    def state(self):
        status, data, _ = self.request("GET", self.state_path)
        self.assertEqual(status, 200, data)
        return data

    def test_real_job_queue_results_and_quota(self) -> None:
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        status, page, headers = self.request("GET", "/projects", authenticated=False)
        self.assertEqual(status, 200)
        self.assertIn(b'<script type="module" src="/app/js/app.js"></script>', page)
        self.assertNotIn(self.server.token.encode(), page)
        self.assertNotIn(b"caf", page)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["Cache-Control"], "no-store")
        status, projects, _ = self.request("GET", "/api/projects")
        self.assertEqual(status, 200)
        self.assertEqual(projects["projects"][0]["id"], self.project.project_id)
        self.assertEqual({quota["status"] for quota in self.state()["quotas"]}, {"unknown"})

        status, first, _ = self.submit("TEAM: Inspect the workspace", provider=self.adapter.name)
        self.assertEqual(status, 202)
        self.assertTrue(self.launched.wait(timeout=5))
        status, second, _ = self.submit("Read another file")
        self.assertEqual(status, 202)
        jobs = self.state()["jobs"]
        self.assertEqual({job["status"] for job in jobs}, {"running", "queued"})
        self.assertIn(second["id"], {job["id"] for job in jobs})
        self.assertEqual(len(self.adapter.calls), 1)
        self.release.set()

        until = time.monotonic() + 5
        while time.monotonic() < until:
            state = self.state()
            if [job["status"] for job in state["jobs"]] == ["succeeded", "succeeded"]:
                break
            time.sleep(0.02)
        else:
            self.fail(f"Both jobs did not finish: {state}")

        persisted = self.engine.store.find_task_by_idempotency_key(self.project.project_id, first["id"])
        self.assertIsNotNone(persisted)
        self.assertEqual(persisted.mode, Mode.SOLO)
        self.assertEqual(persisted.permission_scope, PermissionScope.READ_ONLY)
        self.assertEqual(persisted.timeout_seconds, ATTEMPT_TIMEOUT)
        self.assertFalse(persisted.execution_spec["allow_paid_api_fallback"])
        self.assertTrue(all(call.permission_scope == PermissionScope.READ_ONLY for call in self.adapter.calls))
        self.assertEqual(len(self.adapter.calls), 2)
        self.assertIn("<img src=x onerror=alert(1)>", state["jobs"][0]["result"])
        self.assertNotIn("fake-secret-value", state["jobs"][0]["result"])
        status, script, _ = self.request("GET", "/panel.js")
        self.assertEqual(status, 200)
        self.assertIn(b"item.textContent = text", script)
        self.assertNotIn(b"innerHTML", script)
        quotas = {item["name"]: item for item in state["quotas"]}
        self.assertEqual(quotas[self.adapter.name]["remaining_pct"], 74)
        self.assertEqual(quotas["unobserved"]["status"], "unknown")

    def test_rejects_unauthenticated_cross_origin_and_wrong_host(self) -> None:
        for path in ("/api/projects", self.state_path):
            self.assertEqual(self.request("GET", path, authenticated=False)[0], 401)
        self.assertEqual(self.submit("Read", authenticated=False)[0], 401)
        self.assertEqual(self.submit("Read", headers={"Origin": "https://elsewhere.invalid"})[0], 403)
        self.assertEqual(self.submit("Read", headers={"Origin": "null"})[0], 403)
        self.assertEqual(self.submit("Read", headers={"Origin": ""})[0], 403)
        self.assertEqual(self.request("GET", "/", headers={"Host": f"localhost:{self.server.server_port}"})[0], 403)
        self.assertEqual(self.request("GET", self.state_path, headers={"Host": "127.0.0.1"})[0], 403)
        self.assertEqual(self.request("OPTIONS", "/api/jobs")[0], 501)
        self.assertEqual(self.state()["jobs"], [])
        self.assertEqual(self.adapter.calls, [])

    def test_rejects_invalid_or_oversize_inputs(self) -> None:
        for prompt in ("", "SOLO: ", "x\x00y", "\ud800", "x" * (MAX_PROMPT + 1)):
            self.assertEqual(self.submit(prompt)[0], 400)
        self.assertEqual(self.submit(self.server.token)[0], 400)
        for body, status in [
            (b" " * (MAX_BODY + 1), 413),
            ('{"prompt":"Read","prompt":"Read again"}', 400),
            (json.dumps({"project_id": self.project.project_id, "prompt": "Read", "mode": "team"}), 400),
            *((json.dumps({"project_id": self.project.project_id, "prompt": "Read", "scope": scope}), 400)
              for scope in ("chat_only", "team", "", 1, None)),
            ('{"project_id":"../../tmp","prompt":"Read"}', 400),
            ('{"project_id":"unregistered","prompt":"Read"}', 404),
        ]:
            self.assertEqual(self.request("POST", "/api/jobs", body=body)[0], status)
        self.assertEqual(self.submit("Read", headers={"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.submit("Read", provider="not-allowed")[0], 400)
        self.assertEqual(self.state()["jobs"], [])

    def test_write_jobs_wait_in_their_own_lane(self) -> None:
        self.assertEqual(self.submit("First read")[0], 202)
        self.assertTrue(self.launched.wait(timeout=5))
        body = {"project_id": self.project.project_id, "prompt": "Change a file", "scope": "workspace_write"}
        with patch("oksoko.web.PanelJobs._dispatch", return_value=None) as dispatch:
            status, queued, _ = self.request("POST", "/api/jobs", body=json.dumps(body))
            self.assertEqual(status, 202, queued)
            until = time.monotonic() + 5
            while not dispatch.called and time.monotonic() < until:
                time.sleep(0.02)
        # The write lane dispatched while the read lane was still busy with its first job.
        (job,), _ = dispatch.call_args
        self.assertEqual((job.key, job.scope, job.prompt), (queued["id"], "workspace_write", "Change a file"))
        self.assertEqual(len(self.adapter.calls), 1)
        self.release.set()

    def test_pending_queue_is_bounded(self) -> None:
        self.assertEqual(self.submit("First job")[0], 202)
        self.assertTrue(self.launched.wait(timeout=5))
        for i in range(MAX_WAITING):
            self.assertEqual(self.submit(f"Read page {i}")[0], 202)
        self.assertEqual(self.submit("Overflow")[0], 503)

    def test_cli_dispatches_web(self) -> None:
        output = StringIO()
        key_path = None

        def check_startup(server):
            nonlocal key_path
            message = output.getvalue()
            self.assertIn(f"Oksoko panel: {server.origin}", message)
            key_path = Path(message.split("stored in ", 1)[1].strip())
            self.assertEqual(key_path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(key_path.read_text(encoding="ascii").strip(), server.token)
            self.assertNotIn(server.token, message)

        with redirect_stdout(output), patch.object(PanelServer, "serve_forever", check_startup):
            self.assertEqual(main(["web", "--port", "0"], engine=self.engine), 0)
        self.assertIsNotNone(key_path)
        self.assertFalse(key_path.exists())


class TestDeliveryPreview(unittest.TestCase):
    """Drive the handler in memory, so no listening socket is needed."""

    def setUp(self) -> None:
        import io
        import os
        import subprocess
        from types import SimpleNamespace

        from oksoko.config import GlobalConfig
        from oksoko.git_utils import capture_worktree_deliverable, create_isolated_worktree
        from oksoko.web import LOOPBACK

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"OKSOKO_HOME": str(self.root / "state"), "OKSOKO_MANAGED_ROLE": ""}))
        self.repo = self.root / "project"
        self.repo.mkdir()

        def git(*args):
            subprocess.run(["git", "--no-optional-locks", *args], cwd=self.repo, check=True, capture_output=True)

        git("init", "-b", "main")
        (self.repo / "report.txt").write_text("Original\n", encoding="utf-8")
        git("add", "report.txt")
        git("-c", "user.name=Fixture", "-c", "user.email=f@example.invalid", "commit", "-m", "Fixture")
        self.core = OksokoEngine(paths=resolve_paths(self.root / "state"), registry=AdapterRegistry([]),
                                 config=GlobalConfig())
        self.project = self.core.init_project(self.repo)
        other = self.root / "other"
        other.mkdir()
        self.other = self.core.init_project(other)
        self.task_id = "preview-fixture"
        worktree = create_isolated_worktree(self.repo, self.root / "worktrees", self.task_id)
        try:
            (worktree.worktree_path / "report.txt").write_text(
                'Delivered\nAPI_KEY="fake-secret-value"\n<img src=x onerror=alert(1)>\x1b[31m\n', encoding="utf-8")
            self.bundle = capture_worktree_deliverable(
                worktree, self.core.paths.deliverables_dir / self.project.project_id, self.task_id)
        finally:
            git("worktree", "remove", "--force", str(worktree.worktree_path))
            git("branch", "-D", worktree.branch_name)
        host = f"{LOOPBACK}:3100"
        self.server = SimpleNamespace(host=host, origin=f"http://{host}", token="fixture-token",
                                      jobs=SimpleNamespace(engine=self.core))
        self._io = io

    def call(self, method, project_id, suffix, *, auth=True, body=None):
        from types import SimpleNamespace

        from oksoko.web import LOOPBACK, _PanelHandler
        path = f"/api/projects/{project_id}/deliverables/{self.task_id}/{suffix}"
        lines = [f"{method} {path} HTTP/1.1", f"Host: {self.server.host}", "Accept-Language: en"]
        payload = b""
        if body is not None:
            payload = json.dumps(body).encode()
            lines += [f"Origin: {self.server.origin}", "Content-Type: application/json",
                      f"Content-Length: {len(payload)}"]
        if auth:
            lines.append(f"Authorization: Bearer {self.server.token}")
        handler = _PanelHandler.__new__(_PanelHandler)
        handler.server = self.server
        handler.client_address = (LOOPBACK, 12345)
        handler.rfile = self._io.BytesIO(("\r\n".join(lines) + "\r\n\r\n").encode() + payload)
        handler.wfile = self._io.BytesIO()
        handler.handle_one_request()
        handler.wfile.seek(0)
        with http.client.HTTPResponse(SimpleNamespace(makefile=lambda *_: handler.wfile)) as response:
            response.begin()
            return response.status, json.loads(response.read())

    def test_preview_is_authenticated_project_scoped_and_sanitized(self) -> None:
        pid = self.project.project_id
        self.assertEqual(self.call("GET", pid, "preview", auth=False)[0], 401)
        self.assertEqual(self.call("GET", self.other.project_id, "preview")[0], 404)
        self.assertEqual(self.call("POST", pid, "preview", body={})[0], 405)
        status, data = self.call("GET", pid, "preview")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["manifest_sha256"], self.bundle.manifest_sha256)
        self.assertFalse(data["binary"])
        self.assertFalse(data["truncated"])
        kinds = {line["kind"] for line in data["lines"]}
        self.assertLessEqual({"meta", "hunk", "add", "del"}, kinds)
        text = "\n".join(line["text"] for line in data["lines"])
        self.assertIn("+Delivered", text)
        self.assertNotIn("fake-secret-value", text)
        self.assertNotIn("\x1b", text)
        self.assertIn("<img src=x onerror=alert(1)>", text)  # inert text, rendered with textContent

    def test_corrupted_or_replaced_patch_is_refused_and_preview_does_not_change_apply(self) -> None:
        pid = self.project.project_id
        patch_path = self.bundle.patch_path
        original = patch_path.read_bytes()
        for damaged in (original + b"+extra\n", original[:-5], b""):
            patch_path.write_bytes(damaged)
            status, data = self.call("GET", pid, "preview")
            self.assertEqual(status, 409, data)
        patch_path.unlink()
        patch_path.symlink_to(self.repo / "report.txt")
        self.assertEqual(self.call("GET", pid, "preview")[0], 409)
        patch_path.unlink()
        patch_path.write_bytes(original)
        self.assertEqual(self.call("GET", pid, "preview")[0], 200)
        approved = {"confirm": True, "manifest_sha256": self.bundle.manifest_sha256}
        status, applied = self.call("POST", pid, "apply", body=approved)
        self.assertEqual(status, 200, applied)
        self.assertEqual(applied["applied_files"], ["report.txt"])
        self.assertIn("Delivered", (self.repo / "report.txt").read_text(encoding="utf-8"))

    def test_binary_and_oversize_limits_are_explicit(self) -> None:
        from oksoko.git_utils import read_verified_patch_preview
        from oksoko.web import PREVIEW_LINES, _preview_lines
        self.assertEqual(_preview_lines(b"a\0b\n", 4), {"binary": True, "truncated": False, "lines": []})
        self.assertTrue(_preview_lines(b"\xff\xfe\n", 2)["binary"])
        native_binary = b"diff --git a/a b/a\nGIT binary patch\nliteral 3\nabc\n"
        self.assertTrue(_preview_lines(native_binary, len(native_binary))["binary"])
        many_lines = b"+x\n" * (PREVIEW_LINES + 1)
        preview = _preview_lines(many_lines, len(many_lines))
        self.assertTrue(preview["truncated"])
        self.assertEqual(len(preview["lines"]), PREVIEW_LINES)
        cut = "+é\n+é".encode()[:-1]  # ends inside a multibyte character
        shown = _preview_lines(cut, len(cut) + 10)
        self.assertTrue(shown["truncated"])
        self.assertFalse(shown["binary"])
        self.assertEqual([line["text"] for line in shown["lines"]], ["+é"])
        digest = json.loads(self.bundle.manifest_path.read_text())["patch_sha256"]
        head, size = read_verified_patch_preview(self.bundle.patch_path.parent, digest, 10)
        self.assertEqual((len(head), size > 10), (10, True))
