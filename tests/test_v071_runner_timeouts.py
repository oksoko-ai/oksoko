"""Offline regression tests for managed process deadlines and read-only Python."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.base import RunRequest, default_task_timeouts
from oksoko.adapters.codex import CodexAdapter, CodexTurnEvidence
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.process_host import OfflineProcessAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths, save_global_config
from oksoko.core import OksokoEngine, SubtaskSpec
from oksoko.council import _failure_code
from oksoko.models import Availability, ErrorKind, Mode, PermissionScope, QuotaSnapshot, QuotaWindow, TaskStatus
from oksoko.platform import get_platform
from oksoko.runner import ProcessProgress, ProcessRunner, capture_process_evidence, capture_terminal_report
from oksoko.store import StateStore
from oksoko.warm_codex import WarmCodexPool
from test_v058_warm_codex_pilot import _FAKE_SERVER


class ProcessTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.runner = ProcessRunner(self.root / "logs")
        self.adapter = CodexAdapter()

    def run_process(self, script, *, timeout=3, idle=None, observer=None, **kwargs):
        return self.runner.run(
            [sys.executable, "-u", "-c", script], cwd=self.root, timeout_seconds=timeout,
            idle_timeout_seconds=idle, stdout_observer=observer or self.adapter.stdout_observer(),
            startup_stderr_banner=self.adapter.startup_stderr_banner, **kwargs,
        )

    def test_explicit_timeout_drops_startup_banner_and_reports_safe_evidence(self):
        with capture_process_evidence() as captured:
            process = self.run_process(
                "import sys, time\n"
                "print('Reading additional input from stdin...', file=sys.stderr)\n"
                "print('a private diagnostic fixture', file=sys.stderr)\n"
                "time.sleep(10)",
                timeout=1, on_start=lambda pid: None, log_name="deadline",
            )
        result = self.adapter.parse_output(process)
        diagnostic = result.raw_metadata["process_diagnostics"]
        self.assertEqual(captured, [process])
        self.assertEqual(result.error_kind, ErrorKind.TIMEOUT)
        self.assertEqual(process.stderr.strip(), "a private diagnostic fixture")
        self.assertEqual(diagnostic["stop_reason"], "hard_timeout")
        self.assertEqual(diagnostic["timeout_seconds"], 1)
        self.assertIsNone(diagnostic["idle_timeout_seconds"])
        self.assertIsNone(diagnostic["last_progress"])
        self.assertIsNotNone(diagnostic["last_output_seconds"])
        self.assertEqual(diagnostic["returncode"], process.returncode)
        log = Path(process.log_path).read_text()
        self.assertIn("hard_timeout", log)
        for private in ("Reading additional input", "a private diagnostic fixture"):
            self.assertNotIn(private, result.error_message)
            self.assertNotIn(private, json.dumps(diagnostic))
            self.assertNotIn(private, log)

    def test_silent_process_stops_at_idle_limit(self):
        process = self.run_process("import time; time.sleep(10)", idle=0.3)
        self.assertEqual(process.diagnostics.stop_reason, "idle_timeout")
        self.assertIsNone(process.diagnostics.last_output_seconds)
        self.assertIsNone(process.diagnostics.last_progress)
        self.assertFalse(get_platform().is_process_group_alive(process.pgid))

    def test_partial_stderr_and_json_heartbeat_do_not_extend_idle_window(self):
        process = self.run_process(
            "import sys, time\n"
            "while True:\n"
            "    print('{\"type\":\"item.updated\"}')\n"
            "    sys.stderr.write('.')\n"
            "    time.sleep(0.03)",
            idle=0.5,
        )
        self.assertEqual(process.diagnostics.stop_reason, "idle_timeout")
        self.assertGreater(process.diagnostics.last_output_seconds, 0.2)
        self.assertGreater(process.stderr_bytes, 0)
        self.assertIsNone(process.diagnostics.last_progress)

    def test_completed_work_extends_idle_window_up_to_hard_limit(self):
        script = (
            "import json, time\n"
            "for i in range(30):\n"
            "    print(json.dumps(dict(type='item.completed', item=dict(id=f'item_{i}', "
            "type='command_execution', status='completed', command='fixture command', exit_code=0))))\n"
            "    time.sleep(0.16)"
        )
        with capture_terminal_report(True):
            process = self.run_process(script, timeout=1, idle=0.5, capture_limit_bytes=32)
        self.assertTrue(process.stdout_truncated)
        self.assertEqual(process.diagnostics.stop_reason, "hard_timeout")
        self.assertEqual(process.diagnostics.last_progress, ProcessProgress.COMMAND_EXECUTION)
        self.assertGreater(process.diagnostics.last_progress_seconds, 0.5)
        self.assertNotIn("fixture command", json.dumps(process.diagnostics.to_dict()))

    def test_only_new_verified_completions_are_progress(self):
        observer = self.adapter.stdout_observer()
        reported = dict(type="item.completed", item=dict(id="work", type="agent_message", text="A finding"))
        self.assertIsNone(observer.feed(json.dumps({**reported, "type": "item.updated"})))
        self.assertIsNone(observer.feed(json.dumps({"type": "thread.started", "thread_id": "work"})))
        self.assertIsNone(observer.feed(json.dumps({"type": "item.completed", "item": {"type": "agent_message"}})))
        self.assertEqual(observer.feed(json.dumps(reported)), ProcessProgress.AGENT_MESSAGE)
        self.assertIsNone(observer.feed(json.dumps(reported)))
        self.assertIsNone(observer.feed('{"type":"item.completed","type":"turn.started"}'))

    def test_cancel_drains_the_process_group(self):
        canceled = threading.Event()

        class Observer(CodexTurnEvidence):
            def feed(self, line):
                progress = super().feed(line)
                if progress is not None:
                    canceled.set()
                return progress

        process = self.run_process(
            "import subprocess, sys, time\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'])\n"
            "print('{\"type\":\"item.completed\",\"item\":"
            "{\"id\":\"started\",\"type\":\"agent_message\",\"text\":\"Ready\"}}')\n"
            "time.sleep(10)",
            observer=Observer(), cancel_event=canceled, idle=2,
        )
        self.assertEqual(self.adapter.parse_output(process).error_kind, ErrorKind.CANCELED)
        self.assertEqual(process.diagnostics.stop_reason, "canceled")
        self.assertFalse(process.timed_out)
        self.assertFalse(process.output_incomplete)
        self.assertFalse(get_platform().is_process_group_alive(process.pgid))

    def test_quota_failure_retains_retry_hint_without_using_startup_stderr(self):
        process = self.run_process(
            "import sys\n"
            "print('Reading additional input from stdin...', file=sys.stderr)\n"
            "print('{\"type\":\"turn.failed\",\"error\":"
            "{\"message\":\"429 quota exceeded. Retry-After: 90\"}}')\n"
            "raise SystemExit(1)",
            idle=1,
        )
        raw = self.adapter.parse_output(process)
        self.assertEqual(process.stderr, "")
        self.assertEqual(raw.retry_after_seconds, 90)
        self.assertEqual(raw.error_kind, ErrorKind.QUOTA_EXHAUSTED)
        self.assertEqual(process.diagnostics.stop_reason, "nonzero_exit")
        self.assertEqual(
            _failure_code({"status": "paused_quota"}, raw, process, {}, None, ""),
            "quota_wait",
        )

    def test_offline_process_adapter_preserves_empty_environment_at_root(self):
        peer = self.root / "peer.py"
        peer.write_text(
            "import json, os, sys\n"
            "sys.stdin.read()\n"
            "assert os.getcwd() == os.path.abspath(os.sep)\n"
            "assert 'PYTHONDONTWRITEBYTECODE' not in os.environ\n"
            "assert 'FIXTURE_SECRET' not in os.environ\n"
            "allowed = {'SYSTEMROOT'} if os.name == 'nt' else (\n"
            "    {'LC_CTYPE', '__CF_USER_TEXT_ENCODING', '__PYVENV_LAUNCHER__'} if sys.platform == 'darwin' else {'LC_CTYPE'}\n"
            ")\n"
            "assert set(os.environ) <= allowed, sorted(os.environ)\n"
            "print(json.dumps({'version': 1, 'output': 'isolated'}))\n"
        )
        request = RunRequest("Inspect fixture", self.root, PermissionScope.READ_ONLY, timeout_seconds=3)
        command = (sys.executable, "-I", "-S", str(peer))
        with patch.dict(os.environ, {"FIXTURE_SECRET": "must-not-leak"}), \
                patch("oksoko.adapters.process_host._PILOT_COMMAND", command), \
                patch.object(self.runner, "run", wraps=self.runner.run) as run:
            result = OfflineProcessAdapter().execute(request, self.runner)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.output_text, "isolated")
        self.assertEqual(run.call_args.kwargs["cwd"], Path("/"))
        self.assertEqual(run.call_args.kwargs["prepared_env"], {})

    @unittest.skipUnless(os.name == "posix", "The fake app-server uses a POSIX executable script")
    def test_warm_read_only_codex_allows_python_import_without_bytecode(self):
        profile = self.root / "profile"
        profile.mkdir()
        workspace = self.root / "workspace"
        workspace.mkdir()
        (workspace / "fixture_module.py").write_text("VALUE = 1\n")
        binary = workspace / "codex"
        binary.write_text(
            f"#!{sys.executable}\n"
            "import os, fixture_module\n"
            "assert os.environ.get('PYTHONDONTWRITEBYTECODE') == '1'\n"
            "assert fixture_module.VALUE == 1\n"
            + _FAKE_SERVER
        )
        binary.chmod(0o700)
        adapter = CodexAdapter(config_root=profile)
        store = StateStore(self.root / "state.db")
        with patch.dict(os.environ, {"PYTHONDONTWRITEBYTECODE": ""}), \
                patch.object(adapter, "_find_binary", return_value=str(binary)), WarmCodexPool(store) as pool:
            turn = adapter.run_warm_turn(
                pool, "Inspect fixture", auth_profile="fixture", project_id="fixture", workspace_path=workspace,
                permission_scope=PermissionScope.READ_ONLY, idempotency_key="read-only-import", timeout_seconds=4,
            )
        self.assertIn("Final", turn.output_text)
        self.assertFalse((workspace / "__pycache__").exists())


class ManagedTimeoutTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = root / "repo"
        self.repo.mkdir()
        (self.repo / ".gitignore").write_text("__pycache__/\nignored.txt\n")
        (self.repo / "fixture_module.py").write_text("VALUE = 1\n")
        for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "Test fixture"]):
            self.git(*args)
        self.head = self.git("rev-parse", "HEAD").strip()
        self.fake = FakeAdapter("fixture", quota_snapshot=self.quota(80))
        self.engine = OksokoEngine(paths=resolve_paths(root / "state"), registry=AdapterRegistry([self.fake]))
        self.project = self.engine.init_project(self.repo, allowed_providers=["fixture"], auto_failover=False)

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org",
             "-c", f"core.hooksPath={os.devnull}", *args], cwd=self.repo, check=True, capture_output=True, text=True,
            env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
        ).stdout

    def quota(self, remaining):
        availability = Availability.AVAILABLE if remaining else Availability.EXHAUSTED
        return QuotaSnapshot(
            "fixture", availability, source="fixture", confidence="high", account_scope="fixture-account",
            windows=(QuotaWindow("daily", remaining_pct=remaining),),
        )

    def test_default_budget_varies_by_scope_and_effort_and_respects_ceiling(self):
        for scope, effort, ceiling, expected in (
            (PermissionScope.CHAT_ONLY, "low", 600, (150, 75)),
            (PermissionScope.READ_ONLY, "high", 600, (600, 210)),
            (PermissionScope.WORKSPACE_WRITE, "xhigh", 600, (600, 330)),
            (PermissionScope.READ_ONLY, "xhigh", 60, (60, None)),
        ):
            with self.subTest(scope=scope, effort=effort, ceiling=ceiling):
                self.assertEqual(
                    default_task_timeouts(scope, effort, ceiling, supports_progress_timeout=True), expected,
                )

    def assert_managed_timeouts(self, hard, idle):
        director = self.engine.run_managed_task(
            project_path=self.repo, prompt="Inspect fixture", permission_scope=PermissionScope.READ_ONLY,
        ).task
        session = self.engine.store.create_director_session(
            self.project.project_id, "fixture-director", Mode.TEAM, permission_scope=PermissionScope.READ_ONLY,
        )
        try:
            result = self.engine.delegate_subtask(
                project_path=self.repo, parent_session_id=session.session_id,
                parent_fencing_token=session.fencing_token, parent_task_id=None,
                spec=SubtaskSpec("Inspect fixture as worker", provider="fixture"),
            )
        finally:
            self.engine._release_session(session.session_id, status="completed")
        worker = self.engine.store.get_task(result["task_id"])
        for task, request in zip((director, worker), self.fake.calls[-2:], strict=True):
            self.assertEqual(task.status, TaskStatus.SUCCEEDED)
            self.assertEqual((task.timeout_seconds, request.timeout_seconds), (hard, hard))
            self.assertEqual(request.idle_timeout_seconds, idle)
            if idle is None:
                self.assertNotIn("idle_timeout_seconds", task.execution_spec)
            else:
                self.assertEqual(task.execution_spec["idle_timeout_seconds"], idle)

    def test_adapters_without_progress_keep_default_and_configured_hard_budgets(self):
        self.assertFalse(self.fake.supports_progress_timeout)
        self.assert_managed_timeouts(600, None)
        save_global_config(self.engine.paths, GlobalConfig(default_timeout_seconds=1800))
        self.assert_managed_timeouts(1800, None)

    def test_adapters_with_progress_use_reduced_hard_and_idle_budgets(self):
        self.fake.supports_progress_timeout = True
        save_global_config(self.engine.paths, GlobalConfig(default_timeout_seconds=1800))
        self.assert_managed_timeouts(300, 150)

    def test_director_failover_to_adapter_without_progress_restores_configured_hard_budget(self):
        self.fake.supports_progress_timeout = True
        self.fake.enqueue(FakeScriptStep(returncode=1, stderr="429 usage limit reached, retry-after: 600"))
        peer = FakeAdapter("peer", quota_snapshot=replace(self.quota(80), provider="peer", account_scope="peer-account"))
        self.engine.registry.register(peer)
        self.engine.update_project_config(self.repo, allowed_providers=["fixture", "peer"], auto_failover=True)
        save_global_config(self.engine.paths, GlobalConfig(default_timeout_seconds=1800))

        result = self.engine.run_managed_task(
            project_path=self.repo, prompt="Inspect fixture", mode=Mode.TEAM, director_provider="fixture",
            permission_scope=PermissionScope.READ_ONLY,
        )
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        first, = self.fake.calls
        second, = peer.calls
        self.assertEqual((first.timeout_seconds, first.idle_timeout_seconds), (300, 150))
        self.assertEqual((second.timeout_seconds, second.idle_timeout_seconds), (1800, None))

    def test_quota_wait_does_not_launch_or_spend_stored_default_budget(self):
        self.fake.supports_progress_timeout = True
        self.fake.set_quota_snapshot(self.quota(0))
        paused = self.engine.run_managed_task(
            project_path=self.repo, prompt="Inspect fixture", idempotency_key="quota-timeout",
        ).task
        self.assertEqual(paused.status, TaskStatus.PAUSED_QUOTA)
        self.assertEqual(paused.timeout_seconds, 600)
        self.assertNotIn("idle_timeout_seconds", paused.execution_spec)
        self.assertEqual(self.fake.calls, [])
        self.fake.set_quota_snapshot(self.quota(80))
        resumed, = self.engine.resume_project(self.repo, task_id=paused.task_id, force=True)
        self.assertEqual((resumed.task.task_id, resumed.task.status), (paused.task_id, TaskStatus.SUCCEEDED))
        request, = self.fake.calls
        self.assertEqual((request.timeout_seconds, request.idle_timeout_seconds), (300, 150))

    def test_explicit_480_seconds_keeps_entire_budget(self):
        self.fake.supports_progress_timeout = True
        result = self.engine.run_managed_task(
            project_path=self.repo, prompt="Inspect with explicit timeout", timeout_seconds=480,
        )
        request, = self.fake.calls
        self.assertEqual((result.task.timeout_seconds, request.timeout_seconds), (480, 480))
        self.assertIsNone(request.idle_timeout_seconds)

    def test_read_only_worktree_allows_python_import_but_detects_all_writes(self):
        session = self.engine.store.create_director_session(
            self.project.project_id, "fixture-director", Mode.TEAM, permission_scope=PermissionScope.READ_ONLY,
        )
        self.addCleanup(self.engine._release_session, session.session_id, status="completed")
        for path in (None, "fixture_module.py", "untracked.txt", "ignored.txt"):
            with self.subTest(path=path):
                script = (
                    "import os, pathlib, fixture_module\n"
                    "assert os.environ.get('PYTHONDONTWRITEBYTECODE') == '1'\n"
                    "assert not pathlib.Path('__pycache__').exists()\n"
                    "print(fixture_module.VALUE)\n"
                )
                if path is not None:
                    script += f"pathlib.Path({path!r}).write_text('changed')\n"
                with patch.object(self.fake, "build_command", return_value=[sys.executable, "-c", script]):
                    result = self.engine.delegate_subtask(
                        project_path=self.repo, parent_session_id=session.session_id,
                        parent_fencing_token=session.fencing_token, parent_task_id=None,
                        spec=SubtaskSpec("Run a local import", provider="fixture"),
                        _council_stage=True, _council_base_commit=self.head,
                    )
                if path is None:
                    self.assertEqual(result["status"], TaskStatus.SUCCEEDED.value, result)
                    self.assertEqual(result["output"], "1")
                else:
                    self.assertEqual(result["status"], TaskStatus.NEEDS_REVIEW.value, result)
                    self.assertIn("read-only worktree changed", result["error_message"], result)
                    self.assertTrue((Path(result["worktree_preserved"]) / path).is_file())
        self.assertEqual(self.git("status", "--porcelain", "--ignored"), "")


if __name__ == "__main__":
    unittest.main()
