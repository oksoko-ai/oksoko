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
        self.assertIn("Erişim anahtarı", page.decode("utf-8"))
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
