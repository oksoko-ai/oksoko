"""Registered text peers and cancellation over live MCP stdio framing."""

import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.process_wire import MAX_FRAME_BYTES
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths, save_global_config
from oksoko.core import OksokoEngine, PolicyViolationError
from oksoko.external_jobs import ExternalLaunch, supervise_external_job
from oksoko.mcp_server import EXTERNAL_JOB_START, OksokoMCPServer
from oksoko.models import ErrorKind, PermissionScope, TaskStatus, WorkspaceType
from oksoko.platform import get_platform


HAS_PLUGIN_SNAPSHOTS = hasattr(os, "memfd_create") and Path("/proc/self/fd").is_dir()


class _Replies(io.BytesIO):
    def __init__(self):
        super().__init__()
        self.frames = Queue()

    def write(self, data):
        self.frames.put(json.loads(data.split(b"\r\n\r\n", 1)[-1]))
        return super().write(data)


class SubprocessPluginAndMCPCancelTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve(strict=True)
        self.paths = resolve_paths(self.root / "state")
        save_global_config(self.paths, GlobalConfig(max_retries=0, max_output_bytes=128))
        self.project = self.root / "project"
        self.project.mkdir()
        self.peer = self.root / "plugin"
        self.marker = self.root / "started.json"

    def executable(self, code):
        self.peer.write_text(f"#!{sys.executable} -I\n{code}", encoding="utf-8")
        self.peer.chmod(0o700)

    def engine(self, code, *, director=False):
        self.executable(code)
        registry = AdapterRegistry([FakeAdapter("fixture-director")]) if director else None
        engine = OksokoEngine(paths=self.paths, registry=registry)
        engine.register_external_plugin("peer", executable=self.peer, declared_permissions=["subprocess"], confirm=True)
        providers = ["fixture-director", "peer"] if director else ["peer"]
        engine.init_project(self.project, allowed_providers=providers, auto_failover=False,
                            workspace_type=WorkspaceType.GENERAL_CHAT)
        return engine

    def run_peer(self, engine, **kwargs):
        return engine.run_managed_task(project_path=self.project, prompt="Text fixture", director_provider="peer",
                                       timeout_seconds=kwargs.pop("timeout_seconds", 5), **kwargs)

    def cancellation_engine(self, *, director=False):
        if HAS_PLUGIN_SNAPSHOTS:
            return self.engine(self.sleeping_peer(), director=director)
        peer = FakeAdapter("peer")
        self.enterContext(patch.object(peer, "build_command", return_value=[
            sys.executable, "-I", "-c", self.sleeping_peer(),
        ]))
        adapters = [FakeAdapter("fixture-director"), peer] if director else [peer]
        engine = OksokoEngine(paths=self.paths, registry=AdapterRegistry(adapters))
        engine.init_project(self.project, allowed_providers=[adapter.name for adapter in adapters],
                            auto_failover=False, workspace_type=WorkspaceType.GENERAL_CHAT)
        return engine

    def sleeping_peer(self):
        return f"""
import json, os, subprocess, sys, time
from pathlib import Path
sys.stdin.buffer.read()
child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(30)"])
marker = Path({str(self.marker)!r})
marker.with_suffix(".tmp").write_text(json.dumps([os.getpid(), child.pid, os.getpgrp()]))
marker.with_suffix(".tmp").replace(marker)
time.sleep(30)
"""

    def wait_for(self, condition):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = condition()
            if result:
                return result
            time.sleep(0.02)
        self.fail("Timed out waiting for fixture")

    def assert_group_stopped(self):
        parent, child, pgid = json.loads(self.marker.read_text())
        self.assertNotEqual(parent, child)
        self.assertFalse(get_platform().is_process_group_alive(pgid))

    def test_registered_peer_requires_selection_allowlist_and_approved_digest(self):
        self.engine(f"""
import json, os, sys
assert len(sys.argv) == 1
assert os.getcwd() == "/"
assert set(os.environ) <= {{"LC_CTYPE"}}
request = json.load(sys.stdin)
assert request.keys() == {{"version", "prompt"}} and request["version"] == 1
assert "Text fixture" in request["prompt"]
open({str(self.marker)!r}, "w").close()
print(json.dumps({{"version": 1, "output": "é" * 128}}))
""")
        engine = OksokoEngine(paths=self.paths)
        self.assertTrue(engine.list_external_plugins()[0]["digest_verified"])
        automatic = engine.run_managed_task(project_path=self.project, prompt="Automatic")
        self.assertNotEqual(automatic.task.status, TaskStatus.SUCCEEDED)
        self.assertFalse(self.marker.exists())
        other = self.root / "other"
        other.mkdir()
        engine.init_project(other, allowed_providers=["codex"], workspace_type=WorkspaceType.GENERAL_CHAT)
        with self.assertRaisesRegex(PolicyViolationError, "allowlist"):
            engine.run_managed_task(project_path=other, prompt="Text fixture", director_provider="peer")
        with self.assertRaisesRegex(PolicyViolationError, "workspace_write"):
            self.run_peer(engine, permission_scope=PermissionScope.WORKSPACE_WRITE)
        with patch.dict(os.environ, {"FIXTURE_SECRET": "unset-in-child"}):
            outcome = self.run_peer(engine, permission_scope=PermissionScope.CHAT_ONLY)
        if HAS_PLUGIN_SNAPSHOTS:
            self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED, outcome)
            self.assertEqual(outcome.final_output, "é" * 64)
            self.assertTrue(self.marker.exists())
            self.marker.unlink()
        else:
            self.assertEqual(outcome.task.status, TaskStatus.BLOCKED, outcome)
            self.assertIn("Linux executable snapshots", outcome.task.error_message)
            self.assertFalse(self.marker.exists())

        approved = self.peer.rename(self.root / "approved")
        for problem in ("modified", "missing", "symlinked"):
            with self.subTest(problem=problem):
                if problem == "modified":
                    self.executable(f"open({str(self.marker)!r}, 'w').close()")
                elif problem == "symlinked":
                    self.peer.symlink_to(approved)
                self.assertFalse(engine.list_external_plugins()[0]["digest_verified"])
                with self.assertRaisesRegex(PolicyViolationError, "unavailable or unhealthy"):
                    self.run_peer(engine)
                self.assertFalse(self.marker.exists())
                self.peer.unlink(missing_ok=True)

    @unittest.skipUnless(HAS_PLUGIN_SNAPSHOTS, "platforms without snapshots are covered above")
    def test_missing_snapshot_support_is_named_in_the_refusal(self):
        engine = self.engine("raise SystemExit(1)")
        with patch.object(os, "memfd_create"):
            del os.memfd_create
            outcome = self.run_peer(engine, permission_scope=PermissionScope.CHAT_ONLY)
        self.assertEqual(outcome.task.status, TaskStatus.BLOCKED, outcome)
        self.assertIn("Linux executable snapshots", outcome.task.error_message)

    @unittest.skipUnless(HAS_PLUGIN_SNAPSHOTS, "requires Linux executable snapshots")
    def test_digest_rechecked_before_startup(self):
        engine = self.engine(f"open({str(self.marker)!r}, 'w').close()")
        run = engine.runner.run

        def replace_after_snapshot(*args, **kwargs):
            self.executable(f"open({str(self.marker)!r}, 'w').close()  # changed after approval")
            return run(*args, **kwargs)

        with patch.object(engine.runner, "run", side_effect=replace_after_snapshot):
            outcome = self.run_peer(engine)
        self.assertEqual(outcome.task.error_kind, ErrorKind.PROCESS_ERROR, outcome)
        self.assertFalse(self.marker.exists())

    @unittest.skipUnless(HAS_PLUGIN_SNAPSHOTS, "requires Linux executable snapshots")
    def test_malformed_and_oversized_replies_never_surface_peer_bytes(self):
        for reply in (
            "sys.stdout.write('fixture-private-output')",
            f"sys.stdout.write(json.dumps({{'version': 1, 'output': 'fixture-private-output' + 'x' * {MAX_FRAME_BYTES}}}))",
        ):
            with self.subTest(reply=reply):
                engine = self.engine(f"import json, sys\nsys.stdin.buffer.read()\n{reply}\n")
                outcome = self.run_peer(engine)
                self.assertEqual(outcome.task.error_kind, ErrorKind.PROCESS_ERROR)
                self.assertNotIn("fixture-private-output", repr(outcome))
                attempt, = engine.store.list_attempts(outcome.task.task_id)
                self.assertNotIn("fixture-private-output", Path(attempt["log_path"]).read_text())
                engine.unregister_external_plugin("peer", confirm=True)

    @unittest.skipUnless(HAS_PLUGIN_SNAPSHOTS, "requires Linux executable snapshots")
    def test_timeout_stops_plugin_and_descendant(self):
        engine = self.engine(self.sleeping_peer())
        outcome = self.run_peer(engine, timeout_seconds=1)
        self.assertEqual(outcome.task.error_kind, ErrorKind.TIMEOUT, outcome)
        self.assert_group_stopped()

    def stdio(self, server, *, content_length=False):
        reader_fd, input_fd = os.pipe()
        reader = os.fdopen(reader_fd, "rb")
        sender = os.fdopen(input_fd, "wb")
        replies = _Replies()
        executor = ThreadPoolExecutor(max_workers=1)
        future = executor.submit(server.serve_stdio, reader, replies)

        def close():
            sender.close()
            try:
                future.result(timeout=10)
            finally:
                reader.close()
                executor.shutdown(wait=False)

        self.addCleanup(close)

        def send(method, req_id=None, **params):
            message = {"jsonrpc": "2.0", "method": method, "params": params}
            if req_id is not None:
                message["id"] = req_id
            body = json.dumps(message).encode()
            sender.write(f"Content-Length: {len(body)}\r\n\r\n".encode() + body if content_length else body + b"\n")
            sender.flush()

        send("initialize", 0)
        self.assertEqual(replies.frames.get(timeout=5)["id"], 0)
        return send, replies.frames

    def test_cancel_live_delegation_and_keep_content_length_session_open(self):
        engine = self.cancellation_engine(director=True)
        server = OksokoMCPServer(engine, bound_project_path=self.project, read_only=False)
        send, replies = self.stdio(server, content_length=True)
        send("tools/call", 1, name="oksoko_register_session", arguments={
            "project_path": str(self.project), "provider": "fixture-director",
        })
        registration = json.loads(replies.get(timeout=5)["result"]["content"][0]["text"])
        args = {key: registration[key] for key in ("session_id", "fencing_token")}
        args.update(project_path=str(self.project), provider="peer", description="Read-only text", timeout_seconds=10)
        send("tools/call", "worker", name="oksoko_delegate_worker", arguments=args)
        self.wait_for(self.marker.exists)
        send("tools/call", "worker", name="oksoko_delegate_worker", arguments=args)
        self.assertIsNone(replies.get(timeout=5)["id"])
        send("notifications/cancelled", requestId="worker")
        send("ping", 2)
        self.assertEqual(replies.get(timeout=5), {"jsonrpc": "2.0", "id": 2, "result": {}})
        task, = engine.store.list_tasks()
        self.assertEqual(task.status, TaskStatus.CANCELED)
        self.assertEqual(engine.store.count_attempts(task.task_id), 1)
        self.assert_group_stopped()

    def test_external_rpc_and_job_cancellation_require_ownership(self):
        engine = self.cancellation_engine()
        project = engine.require_project(self.project)
        other = self.root / "other"
        other.mkdir()
        foreign_project = engine.init_project(other, allowed_providers=["peer"])
        owner, foreign_owner = "a" * 64, "b" * 64
        release = threading.Event()
        entered = threading.Event()
        threads = []

        def launch(request):
            claimed = []
            receipt_queue = Queue()
            thread = threading.Thread(target=supervise_external_job,
                                      args=(engine, request, receipt_queue.put), kwargs={"report_claim": claimed.append})
            threads.append(thread)
            thread.start()
            receipt = receipt_queue.get(timeout=5)
            entered.set()
            release.wait(8)
            did_claim, = claimed
            return ExternalLaunch(receipt, did_claim)

        def cleanup():
            release.set()
            for thread in threads:
                thread.join(timeout=5)

        self.addCleanup(cleanup)

        def reserve(project_id, key, request_id):
            scope = dict(project_id=project_id, owner_fingerprint=key, worker_profile="peer")
            receipt = engine.store.reserve_external_job(
                **scope, request_id=request_id, request_sha256=hashlib.sha256(b"Test job").hexdigest(),
            )
            return {**scope, "job_id": receipt["job_id"]}

        own = reserve(project.project_id, owner, "own")
        other_project = reserve(foreign_project.project_id, owner, "other-project")
        other_owner = reserve(project.project_id, foreign_owner, "other-owner")
        server = OksokoMCPServer(engine, bound_project_path=self.project, external_worker="peer",
                                 external_owner_fingerprint=owner, external_dispatch=True, external_launcher=launch)
        send, replies = self.stdio(server)
        send("tools/call", 1, name=EXTERNAL_JOB_START,
             arguments={"job_id": own["job_id"], "description": "Test job"})
        self.assertTrue(entered.wait(5))
        self.wait_for(self.marker.exists)
        send("notifications/cancelled", requestId=other_project["job_id"])
        send("notifications/cancelled", requestId=other_owner["job_id"])
        send("notifications/cancelled", requestId=1)
        # A duplicate request is rejected by the reader after it records cancellation.
        send("ping", 1)
        self.assertIsNone(replies.get(timeout=5)["id"])
        release.set()
        send("ping", 2)
        self.assertEqual(replies.get(timeout=5)["id"], 2)
        self.assertEqual(engine.store.get_external_job_receipt(**own)["status"], "canceled")
        self.assert_group_stopped()
        self.assertEqual(engine.store.get_external_job_receipt(**other_project)["status"], "reserved")
        self.assertEqual(engine.store.get_external_job_receipt(**other_owner)["status"], "reserved")
        bound = reserve(project.project_id, owner, "bound")
        receipt, did_claim = engine.store.claim_external_job(
            **bound, request_sha256=hashlib.sha256(b"Test job").hexdigest(),
        )
        self.assertTrue(did_claim)
        release.clear()
        entered.clear()
        send("tools/call", 3, name=EXTERNAL_JOB_START,
             arguments={"job_id": bound["job_id"], "description": "Test job"})
        self.assertTrue(entered.wait(5))
        send("notifications/cancelled", requestId=3)
        send("ping", 3)
        self.assertIsNone(replies.get(timeout=5)["id"])
        release.set()
        send("ping", 4)
        self.assertEqual(replies.get(timeout=5)["id"], 4)
        self.assertEqual(engine.store.get_external_job_receipt(**bound), receipt)

        send("notifications/cancelled", requestId=bound["job_id"])
        send("ping", 5)
        self.assertEqual(replies.get(timeout=5)["id"], 5)
        self.assertEqual(engine.store.get_external_job_receipt(**bound)["status"], "canceled")
