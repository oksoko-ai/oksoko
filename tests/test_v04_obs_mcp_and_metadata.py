"""Offline integration checks for Flight Recorder access and release metadata."""

import http.client
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from oksoko import __version__
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine
from oksoko.models import Mode, Role
from oksoko.store import EXTERNAL_DIRECTOR_PROVIDER
from oksoko.telegram_miniapp import build_state_payload
from oksoko.web import LOOPBACK, _PanelHandler


ROOT = Path(__file__).resolve().parents[1]


class MemorySocket:
    """Provide the byte streams used by the HTTP handler and response parser."""

    def __init__(self, data):
        self.data = data
        self.output = io.BytesIO()

    def settimeout(self, timeout):
        pass

    def makefile(self, mode, buffering=None):
        return io.BytesIO(self.data)

    def sendall(self, data):
        self.output.write(data)


class TraceAccessTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "OKSOKO_HOME": str(root / "state"), "OKSOKO_MANAGED_ROLE": "",
        }))
        self.engine = OksokoEngine(paths=resolve_paths(), registry=AdapterRegistry([]))
        self.project, self.task = self.create_task(root / "main")
        self.other_project, self.other_task = self.create_task(root / "other")
        self.fake_key = "fixture-legacy-api-key"
        self.fake_token = "fixture-opaque-event-token"

        # Older state can contain credentials that were never redacted on insert.
        with self.engine.store.transaction() as conn:
            conn.execute("UPDATE tasks SET description = ? WHERE task_id = ?",
                         (f"Inspect fixture API_KEY={self.fake_key}", self.task.task_id))
            conn.execute("UPDATE events SET payload_json = ? WHERE task_id = ? AND event_type = 'task.created'",
                         (json.dumps({"details": {"token": self.fake_token}}), self.task.task_id))

    def create_task(self, path):
        path.mkdir(exist_ok=True)
        project = self.engine.init_project(path, allowed_providers=["fixture"])
        store = self.engine.store
        session = store.create_director_session(project.project_id, "fixture", Mode.SOLO)
        try:
            task, _ = store.create_task(
                project_id=project.project_id, session_id=session.session_id, director_provider="fixture",
                assigned_provider="fixture", role=Role.DIRECTOR, mode=Mode.SOLO,
                description="Inspect fixture", working_dir=str(path),
            )
        finally:
            store.release_session(session.session_id)
        return project, task

    def assert_redacted_timeline(self, timeline):
        self.assertEqual(timeline["project_id"], self.project.project_id)
        self.assertEqual(timeline["task"]["task_id"], self.task.task_id)
        self.assertIn("[REDACTED]", timeline["task"]["description"])
        created, = [entry["data"] for entry in timeline["entries"]
                    if entry["data"].get("event_type") == "task.created"]
        self.assertEqual(created["payload"]["details"]["token"], "[REDACTED]")
        serialized = json.dumps(timeline)
        for secret in (self.fake_key, self.fake_token, self.other_task.task_id):
            self.assertNotIn(secret, serialized)

    def test_mcp_trace_on_read_only_stdio(self):
        _, external_task = self.create_task(Path(self.project.canonical_path))
        with self.engine.store.transaction() as conn:
            conn.execute("UPDATE tasks SET director_provider = ? WHERE task_id = ?",
                         (EXTERNAL_DIRECTOR_PROVIDER, external_task.task_id))

        def message(request_id, method, **params):
            return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}

        requests = [message(1, "initialize"), message(2, "tools/list")]
        for request_id, arguments in enumerate((
            {"task_id": self.task.task_id},
            {"task_id": self.other_task.task_id},
            {"task_id": "missing"},
            {"task_id": self.other_task.task_id, "project_id": self.other_project.project_id},
            {"task_id": external_task.task_id},
        ), start=3):
            requests.append(message(request_id, "tools/call", name="oksoko_trace", arguments=arguments))
        reply = subprocess.run(
            [sys.executable, "-B", "-W", "default", "-m", "oksoko", "--project", self.project.canonical_path,
             "mcp-serve", "--read-only"],
            env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
            input="".join(json.dumps(request) + "\n" for request in requests),
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(reply.returncode, 0, reply.stderr)
        self.assertEqual(reply.stderr, "")
        responses = {response["id"]: response for response in map(json.loads, reply.stdout.splitlines())}
        tools = {tool["name"] for tool in responses[2]["result"]["tools"]}
        self.assertIn("oksoko_trace", tools)
        self.assertNotIn("oksoko_checkpoint", tools)
        result = responses[3]["result"]
        self.assertFalse(result["isError"], result)
        self.assert_redacted_timeline(json.loads(result["content"][0]["text"]))
        self.assertEqual(responses[4]["error"]["code"], -32602)
        self.assertIn("Task not found", responses[4]["error"]["message"])
        self.assertEqual(responses[4]["error"], responses[5]["error"])
        self.assertEqual(responses[6]["error"]["code"], -32602)
        self.assertEqual(responses[7]["error"], responses[5]["error"])

    def test_panel_trace_auth_scope_and_read_only(self):
        host = f"{LOOPBACK}:9876"
        server = SimpleNamespace(
            host=host, origin=f"http://{host}", token="panel-fixture-token",
            jobs=SimpleNamespace(engine=self.engine),
        )

        def request(task_id, *, method="GET", client_ip=LOOPBACK, **headers):
            path = f"/api/projects/{self.project.project_id}/tasks/{task_id}/trace"
            headers = {"Host": host, "Accept-Language": "en", "X-Oksoko-UI-Mode": "expert", **headers}
            lines = [f"{method} {path} HTTP/1.1", *(f"{key}: {value}" for key, value in headers.items()), "", ""]
            request_socket = MemorySocket("\r\n".join(lines).encode("ascii"))
            _PanelHandler(request_socket, (client_ip, 1234), server)
            with http.client.HTTPResponse(MemorySocket(request_socket.output.getvalue())) as response:
                response.begin()
                return response.status, json.load(response), response.headers

        task_id = self.task.task_id
        auth = {"Authorization": f"Bearer {server.token}"}
        self.assertEqual(request(task_id)[0], 401)
        self.assertEqual(request(task_id, Authorization="Bearer invalid")[0], 401)
        self.assertEqual(request(task_id, Host="example.invalid", **auth)[0], 403)
        self.assertEqual(request(task_id, client_ip="192.0.2.1", **auth)[0], 403)
        with patch.object(self.engine.store, "transaction", side_effect=AssertionError("trace must not write")), \
                patch("oksoko.web._ui_preferences", side_effect=AssertionError("trace must skip UI preferences")):
            status, timeline, headers = request(task_id, **{"X-Oksoko-UI-Mode": "", **auth})
            self.assertEqual(status, 200, timeline)
            self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assert_redacted_timeline(timeline)
            status, denied, _ = request(self.other_task.task_id, **auth)
            self.assertEqual(status, 404)
            self.assertEqual(request("missing", **auth)[:2], (404, denied))

        self.assertEqual(request(task_id, method="POST", Origin="http://example.invalid", **auth)[0], 403)
        self.assertEqual(request(task_id, method="POST", Origin=server.origin, **auth)[0], 404)


class MiniAppTraceSummaryTests(unittest.TestCase):
    def test_summary_counts_only_tasks_linked_to_returned_jobs(self):
        state = build_state_payload([
            {"id": 1, "chat_id": 42, "status": "running", "task_id": "tsk-running"},
            {"id": 2, "chat_id": 42, "status": "queued"},
            {"id": 3, "chat_id": 43, "status": "running", "task_id": "tsk-foreign"},
            {"id": 4, "chat_id": 42, "status": "succeeded", "task_id": "tsk-finished"},
        ], [], allowed_user_id=42, now=0)
        self.assertEqual(state["jobs_with_task_ids"], 2)


class MetadataTests(unittest.TestCase):
    def test_package_version_and_python_classifiers_match_ci(self):
        metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        self.assertEqual(metadata["version"], __version__)

        versions = {match[1] for classifier in metadata["classifiers"]
                    if (match := re.fullmatch(r"Programming Language :: Python :: (3\.\d+)", classifier))}
        self.assertTrue({"3.11", "3.12", "3.13"} <= versions)
        workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        matrices = re.findall(r"^\s*python-version:\s*\[([^\]\n]+)\]", workflow, re.MULTILINE)
        self.assertTrue(matrices, "Expected at least one CI Python version matrix")
        for matrix in matrices:
            self.assertEqual(versions, set(re.findall(r"3\.\d+", matrix)))
        pinned_versions = set(re.findall(r'^\s*python-version:\s*"(3\.\d+)"\s*$', workflow, re.MULTILINE))
        self.assertLessEqual(pinned_versions, versions)
