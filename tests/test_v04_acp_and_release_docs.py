"""Offline ACP lifecycle and v0.4.0 release preparation checks."""

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock, patch

from oksoko import __version__
from oksoko.acp_bridge import OksokoACPBridge
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine, PolicyViolationError
from oksoko.external_jobs import ExternalLaunch, supervise_external_job
from oksoko.models import PermissionScope
from oksoko.platform import get_platform

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipIf(os.name == "nt", "ACP managed launch uses the POSIX supervisor")
class ACPBridgeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": ""}))
        self.project = self.root / "project"
        self.other = self.root / "other"
        self.sleep_seconds = 0
        self.worker = FakeAdapter("fixture", dynamic_handler=lambda request, count: FakeScriptStep(
            stdout="Read-only fixture result", sleep_seconds=self.sleep_seconds,
        ))
        self.engine = OksokoEngine(
            paths=resolve_paths(self.root / "state"), registry=AdapterRegistry([self.worker]),
        )
        for path in (self.project, self.other):
            path.mkdir()
            self.engine.init_project(path, allowed_providers=["fixture"])
        self.supervisors = []
        self.addCleanup(self.stop_supervisors)

    def stop_supervisors(self):
        for task in self.engine.store.list_tasks():
            if task.status.value == "running":
                self.engine.cancel_task(task.task_id, project_path=Path(task.working_dir))
        for thread in self.supervisors:
            thread.join(5)
            self.assertFalse(thread.is_alive())

    def launch(self, request):
        acknowledgments = Queue()
        claims = []
        thread = threading.Thread(
            target=supervise_external_job, args=(self.engine, request, acknowledgments.put),
            kwargs={"report_claim": claims.append}, daemon=True,
        )
        thread.start()
        self.supervisors.append(thread)
        return ExternalLaunch(acknowledgments.get(timeout=5), claims[0])

    def connect(self, *, path=None, owner=None):
        bridge = OksokoACPBridge(
            self.engine, bound_project_path=path or self.project, owner_fingerprint=owner,
            external_launcher=self.launch,
        )
        input_fd, client_fd = os.pipe()
        client = os.fdopen(client_fd, "wb")
        incoming = os.fdopen(input_fd, "rb")
        replies = Queue()

        class ReplyStream(io.BytesIO):
            def write(self, line):
                replies.put(json.loads(line))
                return len(line)

        def serve():
            with incoming, ReplyStream() as outgoing:
                bridge.serve_stdio(incoming, outgoing)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()

        def close():
            client.close()
            thread.join(6)
            self.assertFalse(thread.is_alive())

        self.addCleanup(close)

        def send(method, rpc_id=None, **params):
            request = {"jsonrpc": "2.0", "method": method, "params": params}
            if rpc_id is not None:
                request["id"] = rpc_id
            client.write(json.dumps(request).encode() + b"\n")
            client.flush()

        send("initialize", 0, protocolVersion=1, clientCapabilities={})
        init = replies.get(timeout=5)
        self.assertEqual(init["id"], 0)
        self.assertEqual(init["result"]["protocolVersion"], 1)
        return send, replies

    def new_session(self, send, replies, path):
        send("session/new", 1, cwd=str(path), mcpServers=[])
        return replies.get(timeout=5)["result"]["sessionId"]

    def test_initialize_includes_cached_update_metadata_without_interaction(self):
        cached = {"status": "update_available", "current_version": "0.4.8", "latest_version": "0.4.9",
                  "release_url": "https://github.com/oksoko-ai/oksoko/releases/tag/v0.4.9",
                  "apply_supported": True}
        status = Mock(return_value={**cached, "cache_path": str(self.root)})
        self.enterContext(patch.dict(sys.modules, {"oksoko.updates": SimpleNamespace(get_update_status=status)}))
        launcher = Mock()
        bridge = OksokoACPBridge(self.engine, bound_project_path=self.project, external_launcher=launcher)
        initialization = {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": 1}}

        def initialize():
            output = io.BytesIO()
            bridge.serve_stdio(io.BytesIO(json.dumps(initialization).encode() + b"\n"), output)
            replies = [json.loads(line) for line in output.getvalue().splitlines()]
            self.assertEqual(len(replies), 1)
            return replies[0]

        self.assertEqual(initialize()["result"]["_meta"]["oksokoUpdate"], cached)
        status.assert_called_once_with(self.engine.paths, refresh=False)
        status.reset_mock()
        with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "worker"}):
            self.assertIn("Managed workers", initialize()["error"]["message"])
        status.assert_not_called()

        status.side_effect = OSError("unavailable cache")
        result = initialize()["result"]
        self.assertEqual(result["protocolVersion"], 1)
        self.assertEqual(result["_meta"]["oksokoUpdate"]["status"], "unknown")
        launcher.assert_not_called()
        self.assertEqual(self.worker.calls, [])

    def test_prompt_returns_receipt_and_text_and_replays_without_new_launch(self):
        key = "a" * 64
        send, replies = self.connect(owner=key)
        sid = self.new_session(send, replies, self.project)
        prompt = [{"type": "text", "text": "Inspect the fixture."}]
        send("session/prompt", 2, sessionId=sid, prompt=prompt, _meta={"idempotencyKey": "fixture"})
        update = replies.get(timeout=5)
        self.assertEqual(update["method"], "session/update")
        self.assertEqual(update["params"]["sessionId"], sid)
        self.assertEqual(update["params"]["update"]["content"]["text"], "Read-only fixture result")
        result = replies.get(timeout=5)["result"]
        self.assertEqual(result["stopReason"], "end_turn")
        receipt = result["_meta"]["receipt"]
        self.assertEqual(receipt["result"], "Read-only fixture result")
        self.assertEqual(receipt["status"], "succeeded")
        self.assertEqual(receipt["authorized_launches"], 1)
        self.assertEqual(self.worker.calls[0].permission_scope, PermissionScope.READ_ONLY)

        reconnect, second = self.connect(owner=key)
        sid = self.new_session(reconnect, second, self.project)
        reconnect("session/status", 2, sessionId=sid, jobId=receipt["job_id"])
        self.assertEqual(second.get(timeout=5)["result"]["receipt"], receipt)
        reconnect("session/prompt", 3, sessionId=sid, prompt=prompt, _meta={"idempotencyKey": "fixture"})
        self.assertEqual(second.get(timeout=5)["method"], "session/update")
        self.assertEqual(second.get(timeout=5)["result"]["_meta"]["receipt"], receipt)
        reconnect("session/prompt", 4, sessionId=sid, prompt=[{"type": "text", "text": "Changed"}],
                  _meta={"idempotencyKey": "fixture"})
        self.assertIn("different job", second.get(timeout=5)["error"]["message"])
        self.assertEqual(len(self.worker.calls), 1)

        foreign, foreign_replies = self.connect()
        sid = self.new_session(foreign, foreign_replies, self.project)
        foreign("session/status", 2, sessionId=sid, jobId=receipt["job_id"])
        denied = foreign_replies.get(timeout=5)["error"]
        self.assertEqual(denied["code"], -32602)
        other, other_replies = self.connect(path=self.other, owner=key)
        sid = self.new_session(other, other_replies, self.other)
        other("session/status", 2, sessionId=sid, jobId=receipt["job_id"])
        self.assertEqual(other_replies.get(timeout=5)["error"], denied)

    def test_in_flight_cancel_waits_for_managed_worker_exit(self):
        self.sleep_seconds = 30
        send, replies = self.connect()
        sid = self.new_session(send, replies, self.project)
        send("session/prompt", 2, sessionId=sid, prompt=[{"type": "text", "text": "Wait"}])
        deadline = time.monotonic() + 5
        while True:
            send("session/status", 3, sessionId=sid)
            receipt = replies.get(timeout=5)["result"]["receipt"]
            if receipt["status"] == "running" and receipt.get("authorized_launches") == 1:
                break
            self.assertLess(time.monotonic(), deadline, receipt)
            time.sleep(0.02)
        attempt, = self.engine.store.list_attempts(receipt["task_id"])
        self.assertTrue(get_platform().is_process_group_alive(attempt["pgid"]))
        foreign_sid = self.new_session(send, replies, self.project)
        send("session/cancel", sessionId=foreign_sid, jobId=receipt["job_id"])
        send("session/status", 3, sessionId=sid)
        self.assertEqual(replies.get(timeout=5)["result"]["receipt"]["status"], "running")
        send("session/cancel", sessionId=sid)
        response = replies.get(timeout=8)
        self.assertEqual(response["id"], 2)
        self.assertEqual(response["result"]["stopReason"], "cancelled")
        self.assertFalse(get_platform().is_process_group_alive(attempt["pgid"]))
        send("session/status", 4, sessionId=sid)
        self.assertEqual(replies.get(timeout=5)["result"]["receipt"]["status"], "canceled")
        self.assertEqual(len(self.worker.calls), 1)

    def test_rejects_cross_project_sessions_and_managed_workers(self):
        send, replies = self.connect()
        send("session/new", 1, cwd=str(self.other), mcpServers=[])
        self.assertEqual(replies.get(timeout=5)["error"]["code"], -32602)
        sid = self.new_session(send, replies, self.project)
        send("session/prompt", 2, sessionId=sid, prompt=[{"type": "text", "text": "Inspect"}],
             permissionScope="workspace_write")
        self.assertEqual(replies.get(timeout=5)["error"]["code"], -32602)
        with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "worker"}):
            with self.assertRaisesRegex(PolicyViolationError, "Managed workers"):
                OksokoACPBridge(self.engine, bound_project_path=self.project)
            send("session/status", 3, sessionId=sid)
            self.assertIn("Managed workers", replies.get(timeout=5)["error"]["message"])
        self.assertEqual(self.worker.calls, [])


class ACPCLIAndReleaseDocsTests(unittest.TestCase):
    def test_cli_initializes_against_existing_project_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            project = root / "project"
            project.mkdir()
            state = root / "state"
            with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": ""}):
                engine = OksokoEngine(paths=resolve_paths(state), registry=AdapterRegistry([]))
                engine.init_project(project, allowed_providers=["codex"])
            initialize = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}}
            proc = subprocess.run(
                [sys.executable, "-B", "-m", "oksoko", "--project", str(project), "acp-serve"],
                env={**os.environ, "PYTHONPATH": str(ROOT / "src"), "OKSOKO_HOME": str(state),
                     "OKSOKO_MANAGED_ROLE": ""},
                input=json.dumps(initialize) + "\n", text=True, capture_output=True, timeout=10,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stderr, "")
            self.assertEqual(json.loads(proc.stdout)["result"]["protocolVersion"], 1)

    def test_cli_refuses_missing_state_without_creating_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "absent"
            for managed_role in ("", "worker"):
                with self.subTest(managed_role=managed_role):
                    proc = subprocess.run(
                        [sys.executable, "-B", "-m", "oksoko", "acp-serve", "--project", str(root), "--read-only"],
                        env={**os.environ, "PYTHONPATH": str(ROOT / "src"), "OKSOKO_HOME": str(state),
                             "OKSOKO_MANAGED_ROLE": managed_role},
                        stdin=subprocess.DEVNULL, text=True, capture_output=True, timeout=10,
                    )
                    self.assertEqual(proc.returncode, 1, proc)
                    expected = "Managed workers" if managed_role else "ACP requires existing state"
                    self.assertIn(expected, proc.stderr)
                    self.assertEqual(proc.stdout, "")
                    self.assertEqual(list(root.iterdir()), [])

    def test_release_metadata_docs_and_schema(self):
        def read(name):
            return (ROOT / name).read_text(encoding="utf-8")

        self.assertEqual(__version__, "0.7.11")
        self.assertEqual(tomllib.loads(read("pyproject.toml"))["project"]["version"], __version__)
        release_headings = [line for line in read("CHANGELOG.md").splitlines() if line.startswith("## [")]
        self.assertEqual(release_headings[0], f"## [{__version__}]")
        for name in ("README.md", "AI_INSTALL.md", "docs/INSTALLATION.md", "KNOWN_LIMITATIONS.md"):
            with self.subTest(document=name):
                self.assertIn(__version__, read(name))
        usage = read("docs/USAGE.md")
        for command in (
            "setup check", "trace", "rerun", "logs export", "logs prune", "guardian check", "route explain",
            "memory", "artifacts", "connectors", "adapters register", "adapters unregister", "tui",
            "handover --plan", "acp-serve",
        ):
            with self.subTest(command=command):
                self.assertIn(f"oksoko {command}", usage)
        for schema in ("schema 7", "schema 8", "schema 9"):
            self.assertIn(schema, read("docs/INSTALLATION.md"))
        self.assertIn(f"## [{__version__}]", read("docs/tr/CHANGELOG.md"))
        limitations = read("KNOWN_LIMITATIONS.md").lower()
        self.assertIn("physical windows walkthrough deferred", limitations)
        self.assertIn("consolidated independent validation pending", limitations)
