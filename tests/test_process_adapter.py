"""Offline process host contract and managed dispatch tests."""

import json
import os
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.base import AdapterManifest, RunRequest
from oksoko.adapters.process_host import OfflineProcessAdapter
from oksoko.adapters.process_wire import MAX_FRAME_BYTES, PILOT_OUTPUT, decode_frame, encode_frame
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths, save_global_config
from oksoko.core import OksokoEngine, PolicyViolationError
from oksoko.models import ErrorKind, PermissionScope, TaskStatus, WorkspaceType
from oksoko.platform import get_platform
from oksoko.runner import ProcessRunner
from oksoko.security import SecurityError


class ProcessAdapterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "workspace"
        self.project.mkdir()
        self.paths = resolve_paths(self.root / "state")
        self.adapter = OfflineProcessAdapter()
        self.runner = ProcessRunner(self.root / "logs")

    def engine(self):
        save_global_config(self.paths, GlobalConfig(enable_offline_process_adapter=True, max_retries=0))
        engine = OksokoEngine(paths=self.paths)
        engine.init_project(
            self.project, allowed_providers=[self.adapter.name], auto_failover=False,
            workspace_type=WorkspaceType.GENERAL_CHAT,
        )
        return engine

    def run_managed(self, engine, timeout=5, **kwargs):
        return engine.run_managed_task(
            project_path=self.project, prompt="Run the offline pilot", director_provider=self.adapter.name,
            timeout_seconds=timeout, **kwargs,
        )

    def fixture(self, code):
        script = self.root / "peer.py"
        script.write_text(code, encoding="utf-8")
        return patch("oksoko.adapters.process_host._PILOT_COMMAND",
                     (sys.executable, "-I", "-S", "-B", str(script)))

    def test_opt_in_and_normal_managed_result(self):
        disabled = OksokoEngine(paths=self.paths)
        self.assertIsNone(disabled.registry.get(self.adapter.name))
        with self.assertRaises(ValueError):
            GlobalConfig.from_dict({"enable_offline_process_adapter": "true"})
        engine = self.engine()
        manifest = engine.registry.get_manifest(self.adapter.name)
        self.assertTrue(manifest.requires_process_isolation)
        self.assertFalse(manifest.trusted)
        automatic = engine.run_managed_task(project_path=self.project, prompt="An ordinary task")
        self.assertNotEqual(automatic.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(engine.store.count_attempts(automatic.task.task_id), 0)
        with self.assertRaises(PolicyViolationError):
            self.run_managed(engine, permission_scope=PermissionScope.WORKSPACE_WRITE)
        outcome = self.run_managed(engine)
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(outcome.final_output, PILOT_OUTPUT)
        self.assertTrue(engine.store.completion_verified(outcome.task.task_id))
        attempt, = engine.store.list_attempts(outcome.task.task_id)
        self.assertGreater(attempt["pid"], 0)

    def test_external_process_declaration_cannot_be_overridden(self):
        class ExternalAdapter(OfflineProcessAdapter):
            def discover(self):
                raise AssertionError("Rejected adapter must never be discovered")

        registry = AdapterRegistry()
        with self.assertRaises(SecurityError):
            registry.register(self.adapter)
        for supplied in (None, AdapterManifest(self.adapter.name, source="builtin", trusted=True)):
            with self.subTest(supplied=supplied), self.assertRaisesRegex(SecurityError, "process isolation"):
                registry.register(ExternalAdapter(), manifest=supplied, opt_in_approved=True)
        self.assertEqual(registry.names(), [])

    def test_stdin_is_data_and_process_environment_is_empty_of_caller_state(self):
        prompt = 'é 🌱\n$(touch should-not-exist) ; --model "anything"'
        code = f"""
import json, os, sys
assert len(sys.argv) == 1
assert os.getcwd() == "/"
assert not set(os.environ) & {{
    "PATH", "HOME", "PYTHONPATH", "OPENAI_API_KEY", "OKSOKO_HOME", "HTTPS_PROXY", "FIXTURE_SECRET"
}}
assert json.loads(sys.stdin.buffer.read()) == {{"version": 1, "prompt": {prompt!r}}}
print('{{"version":1,"output":"verified"}}')
"""
        with self.fixture(code), patch.dict(os.environ, {
            "OPENAI_API_KEY": "fixture", "FIXTURE_SECRET": "fixture", "HTTPS_PROXY": "fixture",
        }):
            result = self.adapter.execute(
                RunRequest(prompt, self.project, model="ignored", binary_path="/no/such/peer",
                           env_overrides={"FIXTURE_SECRET": "override", "HOME": "override"}),
                self.runner,
            )
        self.assertTrue(result.ok, result.error_message)
        self.assertEqual(result.output_text, "verified")

    def test_request_frame_limit_and_strict_schema(self):
        overhead = len(encode_frame("prompt", "").encode())
        prompt = "x" * (MAX_FRAME_BYTES - overhead)
        frame = encode_frame("prompt", prompt).encode()
        self.assertEqual(len(frame), MAX_FRAME_BYTES)
        self.assertEqual(decode_frame(frame, "prompt"), prompt)
        for bad_frame in (b"", b"{}", b'{"version":1,"prompt":"x","extra":null}', frame + b" "):
            with self.subTest(length=len(bad_frame)), self.assertRaises(ValueError):
                decode_frame(bad_frame, "prompt")
        for bad_prompt in (prompt + "x", "é" * (MAX_FRAME_BYTES // 2), "\ud800"):
            with patch.object(self.runner, "run") as run:
                result = self.adapter.execute(RunRequest(bad_prompt, self.project), self.runner)
                self.assertFalse(result.ok)
                self.assertTrue(result.raw_metadata["admission_denied"])
                run.assert_not_called()

    def test_invalid_replies_fail_closed(self):
        valid = b'{"version":1,"output":"known"}'
        for wire, stderr, exit_code in (
            (b"", b"", 0), (b"{}", b"", 0), (valid + b" {}", b"", 0),
            (b'{"version":2,"output":"known"}', b"", 0),
            (b'{"version":true,"output":"known"}', b"", 0),
            (b'{"version":1.0,"output":"known"}', b"", 0),
            (b'{"version":1,"version":1,"output":"known"}', b"", 0),
            (b'{"version":1,"output":NaN}', b"", 0),
            (b'{"version":1,"output":"known","trusted":true}', b"", 0),
            (b'{"version":1,"output":"\xff"}', b"", 0),
            (br'{"version":1,"output":"\ud800"}', b"", 0),
            (br'{"version":1,"output":"\u001b"}', b"", 0),
            (valid + b" " * MAX_FRAME_BYTES, b"", 0),
            (valid, b"noise", 0), (valid, b"", 2),
        ):
            with self.subTest(reply=wire[:85], stderr=stderr, exit_code=exit_code):
                reply = repr(wire) if len(wire) <= MAX_FRAME_BYTES else f"{valid!r} + b' ' * {MAX_FRAME_BYTES}"
                with self.fixture(
                    f"import sys\nsys.stdin.buffer.read()\nsys.stdout.buffer.write({reply})\n"
                    f"sys.stderr.buffer.write({stderr!r})\nsys.exit({exit_code})\n"
                ):
                    result = self.adapter.execute(RunRequest("test", self.project), self.runner)
                self.assertEqual(result.error_kind, ErrorKind.PROCESS_ERROR)
                self.assertFalse(result.ok)
                self.assertEqual(result.output_text, "")

    def sleeping_group(self):
        marker = self.root / "ready.json"
        fixture = self.fixture(f"""
import json, os, subprocess, sys, time
from pathlib import Path
sys.stdin.buffer.read()
child = subprocess.Popen([sys.executable, "-I", "-S", "-c", "import time; time.sleep(30)"])
marker = Path({str(marker)!r})
marker.with_suffix(".tmp").write_text(json.dumps([os.getpid(), child.pid]))
marker.with_suffix(".tmp").rename(marker)
time.sleep(30)
""")
        return marker, fixture

    def assert_group_stopped(self, marker):
        pgid, child_pid = json.loads(marker.read_text())
        self.assertNotEqual(pgid, child_pid)
        self.assertFalse(get_platform().is_process_group_alive(pgid))

    def test_timeout_stops_peer_and_descendant(self):
        marker, fixture = self.sleeping_group()
        with fixture:
            started = time.monotonic()
            result = self.adapter.execute(RunRequest("test", self.project, timeout_seconds=1), self.runner)
        self.assertEqual(result.error_kind, ErrorKind.TIMEOUT)
        self.assertLess(time.monotonic() - started, 8)
        self.assert_group_stopped(marker)

    def test_managed_cancel_stops_peer_and_descendant(self):
        engine = self.engine()
        controller = OksokoEngine(paths=self.paths)
        marker, fixture = self.sleeping_group()
        with fixture, ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(self.run_managed, engine, timeout=12)
            deadline = time.monotonic() + 5
            while not marker.exists() and not future.done() and time.monotonic() < deadline:
                time.sleep(0.025)
            self.assertTrue(marker.exists(), "Process fixture never started")
            task, = controller.store.list_tasks(statuses=[TaskStatus.RUNNING])
            canceled = controller.cancel_task(task.task_id, project_path=self.project)
            result = future.result(timeout=8)
        self.assertEqual(canceled.status, TaskStatus.CANCELED)
        self.assertEqual(result.task.status, TaskStatus.CANCELED)
        self.assert_group_stopped(marker)
