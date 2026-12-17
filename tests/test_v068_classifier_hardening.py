"""Offline regressions for terminal classification, replay, and OpenCode launch."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

from oksoko.adapters import CodexAdapter, OpenCodeAdapter, RunRequest
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.opencode import OpenCodeRunCapabilities
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine, SubtaskSpec
from oksoko.models import Availability, ErrorKind, Mode, QuotaSnapshot, QuotaWindow, TaskStatus, utc_now_iso
from oksoko.panel_i18n import translate
from oksoko.runner import ProcessResult, ProcessRunner
from oksoko.web import _task_payload


FREE_MODEL = "opencode/fixture-free"
PROBE = "oksoko.adapters.opencode.run_probe_cmd"
RESULT_EVENTS = (
    {"type": "text", "text": "Completed fixture output", "sessionID": "fixture_session"},
    {"type": "step_finish", "part": {"type": "step-finish", "reason": "stop"}},
)
QUOTA_EVENT = {"type": "error", "message": "429 quota exceeded"}


def jsonl(*events):
    return "\n".join(map(json.dumps, events))


def failed_process(stdout, stderr="", **kwargs):
    return ProcessResult(1, stdout, stderr, False, False, 0, 1, **kwargs)


class ClassifierHardeningTests(unittest.TestCase):
    def test_codex_keeps_nonempty_structured_failure_over_stderr(self):
        adapter = CodexAdapter()
        stdout = jsonl({"type": "error"}, {"type": "turn.failed", "error": {"message": "Backend worker stopped"}})
        for stderr in ("429 quota exceeded, retry-after: 20", "401 login required", "connection reset"):
            with self.subTest(stderr=stderr):
                result = adapter.parse_output(failed_process(stdout, stderr))
                self.assertEqual(result.error_kind, ErrorKind.PROCESS_ERROR)
                self.assertEqual(result.error_message, "Backend worker stopped")
                self.assertIsNone(result.retry_after_seconds)
        result = adapter.parse_output(failed_process(stdout, stderr_error_kind=ErrorKind.QUOTA_EXHAUSTED))
        self.assertEqual(result.error_kind, ErrorKind.PROCESS_ERROR)

    def test_codex_stderr_policy_veto_and_empty_terminal_fallback(self):
        adapter = CodexAdapter()
        stdout = jsonl({"type": "turn.failed", "error": {"message": "429 quota exceeded"}})
        for proc in (
            failed_process(stdout, "content_policy_violation"),
            failed_process(stdout, stderr_error_kind=ErrorKind.POLICY_REFUSAL),
        ):
            self.assertEqual(adapter.parse_output(proc).error_kind, ErrorKind.POLICY_REFUSAL)
        empty = jsonl({"type": "turn.failed", "error": {"message": " "}})
        proc = failed_process(empty, stderr_error_kind=ErrorKind.QUOTA_EXHAUSTED, stderr_retry_after_seconds=27)
        result = adapter.parse_output(proc)
        self.assertEqual((result.error_kind, result.retry_after_seconds), (ErrorKind.QUOTA_EXHAUSTED, 27))
        for stderr, kind in (
            ("429 quota exceeded", ErrorKind.QUOTA_EXHAUSTED),
            ("401 login required", ErrorKind.AUTH_REQUIRED),
            ("connection reset", ErrorKind.NETWORK_ERROR),
        ):
            with self.subTest(stderr=stderr):
                self.assertEqual(adapter.parse_output(failed_process(empty, stderr)).error_kind, kind)

    def test_opencode_quota_keeps_only_boolean_result_evidence(self):
        adapter = OpenCodeAdapter()
        for tail, expected in ((RESULT_EVENTS, True), (RESULT_EVENTS[:1], False)):
            with self.subTest(expected=expected):
                result = adapter.parse_output(failed_process(jsonl(*tail, QUOTA_EVENT)))
                self.assertEqual(result.error_kind, ErrorKind.QUOTA_EXHAUSTED)
                self.assertEqual(result.output_text, "")
                self.assertIsNone(result.provider_session_id)
                self.assertEqual(result.raw_metadata, {"result_produced": True} if expected else {})

    def test_quota_after_opencode_result_prevents_failover_and_resume(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"HOME": str(root), "PATH": os.defpath}, clear=True))
        project = root / "project"
        project.mkdir()
        adapter = OpenCodeAdapter()
        quota_after_result = FakeScriptStep(returncode=1, stdout=jsonl(*RESULT_EVENTS, QUOTA_EVENT))
        worker = FakeAdapter("worker", script=[quota_after_result])
        worker.stdout_observer = adapter.stdout_observer
        worker.parse_output = adapter.parse_output
        director = FakeAdapter("director")
        spare = FakeAdapter("spare", quota_snapshot=QuotaSnapshot(
            "spare", Availability.AVAILABLE, observed_at=utc_now_iso(),
            source="fixture", confidence="high", windows=(QuotaWindow("5h", 90),),
        ))
        paths = resolve_paths(root / "state")
        registry = AdapterRegistry([worker, director, spare])
        config = GlobalConfig(allowed_providers=registry.names(), auto_failover=True)
        engine = OksokoEngine(paths=paths, registry=registry, config=config)
        engine.init_project(project)
        outcome = engine.run_managed_task(
            project_path=project, prompt="Summarize the fixture", mode=Mode.TEAM, director_provider="director",
            subtasks=[SubtaskSpec("Gather fixture results", provider="worker")],
        )
        self.assertEqual(outcome.task.status, TaskStatus.NEEDS_REVIEW)
        report, = outcome.worker_results
        self.assertEqual((report["status"], report["error_kind"]), ("needs_review", "quota_exhausted"))
        self.assertEqual(report["output"], "")
        self.assertEqual(report["failovers"], [])
        self.assertEqual(director.calls + spare.calls, [])
        for lang in ("en", "tr"):
            self.assertEqual(_task_payload(outcome.task, lang)["error_detail"],
                             translate(lang, "error.quota_after_result"))

        restarted = OksokoEngine(paths=paths, registry=registry, config=config)
        self.assertEqual(restarted.store.get_task(report["task_id"]).status, TaskStatus.NEEDS_REVIEW)
        self.assertIn("worker", restarted.recover_quota("worker", confirmed=True)["recovered_members"])
        self.assertEqual(restarted.resume_project(project, task_id=outcome.task.task_id, force=True), [])
        self.assertEqual(len(worker.calls), 1)
        self.assertEqual(director.calls + spare.calls, [])

        worker.enqueue(quota_after_result)
        solo = restarted.run_managed_task(
            project_path=project, prompt="Review the fixture", mode=Mode.SOLO, director_provider="worker",
        )
        self.assertEqual(solo.task.status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(solo.task.error_kind, ErrorKind.QUOTA_EXHAUSTED)
        self.assertEqual(solo.final_output, "")
        self.assertEqual(solo.failovers, [])
        self.assertEqual(restarted.resume_project(project, task_id=solo.task.task_id, force=True), [])
        self.assertEqual(len(worker.calls), 2)
        self.assertEqual(director.calls + spare.calls, [])

        restarted.recover_quota("worker", confirmed=True)
        worker.enqueue(quota_after_result)
        finish = restarted.store.record_attempt_finish

        def interrupt_after_finish(attempt_id, **kwargs):
            finish(attempt_id, **kwargs)
            raise RuntimeError("Interrupted after attempt close")

        interrupted_key = "interrupted-quota-result"
        with patch.object(restarted.store, "record_attempt_finish", side_effect=interrupt_after_finish), \
                patch.object(restarted, "_release_after_failure"):
            with self.assertRaisesRegex(RuntimeError, "Interrupted after attempt close"):
                restarted.run_managed_task(
                    project_path=project, prompt="Summarize the fixture again", mode=Mode.SOLO,
                    director_provider="worker", idempotency_key=interrupted_key,
                )
        project_id = restarted.require_project(project).project_id
        interrupted = restarted.store.find_task_by_idempotency_key(project_id, interrupted_key)
        attempt, = restarted.store.list_attempts(interrupted.task_id)
        self.assertEqual(attempt["error_message"], "quota_after_result")
        self.assertEqual(interrupted.status, TaskStatus.RUNNING)
        restarted.store.reconcile_stale_leases(lambda pid: False, project_id=project_id)
        restarted.recover_quota("worker", confirmed=True)
        self.assertEqual(restarted.resume_project(project, task_id=interrupted.task_id, force=True), [])
        self.assertEqual(restarted.store.get_task(interrupted.task_id).status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(len(worker.calls), 3)
        self.assertEqual(director.calls + spare.calls, [])


@unittest.skipIf(os.name == "nt", "POSIX executable fixture")
class OpenCodeManagedLaunchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.root), "PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1",
        }, clear=True))
        self.project = self.root / "project"
        self.project.mkdir()
        self.binary = self.root / ".opencode" / "bin" / "opencode"
        self.binary.parent.mkdir(parents=True)
        self.binary.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            f"assert sys.argv[sys.argv.index('--model') + 1] == {FREE_MODEL!r}\n"
            """print('{"result":"Fixture completed"}')\n""",
            encoding="utf-8",
        )
        self.binary.chmod(0o700)
        # The fixture models a 1.x CLI whose `run --help` lists --pure (v0.7.6 isolation preflight).
        self.enterContext(patch("oksoko.adapters.opencode.probe_run_capabilities",
                                return_value=OpenCodeRunCapabilities("compatible", "1.19.6")))

    def test_slow_catalog_uses_one_probe_through_managed_model_admission(self):
        for args in (("init", "-q"), ("commit", "--allow-empty", "-qm", "fixture")):
            subprocess.run(
                ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", *args],
                cwd=self.project, capture_output=True, check=True,
            )
        adapter = OpenCodeAdapter()
        engine = OksokoEngine(paths=resolve_paths(self.root / "state"), registry=AdapterRegistry([adapter]))
        engine.init_project(self.project, allowed_providers=["opencode"])
        attempt_probes = []
        elapsed = 0
        probe = Mock(return_value=(0, FREE_MODEL, ""))
        clock = Mock(wraps=time)
        clock.monotonic.side_effect = lambda: time.monotonic() + elapsed

        def slow_probe(argv, *, timeout, cwd):
            nonlocal elapsed
            attempt_probes.append(timeout)
            elapsed += 12
            return 0, FREE_MODEL, ""

        execute = adapter.execute

        def execute_with_slow_probe(*args, **kwargs):
            with patch.object(probe, "side_effect", slow_probe):
                return execute(*args, **kwargs)

        with patch(PROBE, probe), patch.object(adapter, "execute", side_effect=execute_with_slow_probe), \
                patch("oksoko.adapters.opencode._monotonic", clock.monotonic), patch("oksoko.runner.time", clock), \
                patch.object(engine.runner, "run", wraps=engine.runner.run) as run:
            outcome = engine.run_managed_task(
                project_path=self.project, prompt="Read the fixture", mode=Mode.SOLO, director_provider="opencode",
                timeout_seconds=30, model=FREE_MODEL,
            )
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED, outcome.task.error_message)
        self.assertEqual(outcome.final_output, "Fixture completed")
        self.assertEqual(len(attempt_probes), 1)
        self.assertGreater(attempt_probes[0], 12)
        self.assertLessEqual(run.call_args.kwargs["timeout_seconds"], 18)
        attempt, = engine.store.list_attempts(outcome.task.task_id)
        self.assertTrue(attempt["launch_acknowledged"])

    def test_changed_config_at_commit_refuses_launch_without_reprobing(self):
        adapter = OpenCodeAdapter()
        config = self.project / "opencode.jsonc"
        request = RunRequest(prompt="Read the fixture", working_dir=self.project)

        def on_start(pid):
            def authorize(launch, pre_commit_check):
                config.write_text("{}", encoding="utf-8")
                pre_commit_check()
                self.fail("Changed launch evidence was admitted")
            return authorize

        with patch(PROBE, return_value=(0, FREE_MODEL, "")) as probe:
            result = adapter.execute(request, ProcessRunner(self.root / "logs"), on_start=on_start)
        self.assertEqual(result.error_kind, ErrorKind.AUTH_REQUIRED)
        self.assertTrue(result.raw_metadata["admission_denied"])
        self.assertIn("configuration", result.error_message)
        probe.assert_called_once()

    def test_catalog_cannot_use_more_than_the_remaining_attempt_time(self):
        adapter = OpenCodeAdapter()
        request = RunRequest(prompt="Read the fixture", working_dir=self.project, timeout_seconds=5)
        runner = Mock()
        now = [0.0]

        def identity(binary):
            # Rechecking identity after the catalog must not rewind the clock.
            now[0] = max(now[0], 1.0)
            return (binary,)

        def catalog(*args, **kwargs):
            now[0] = 5.0
            return 0, FREE_MODEL, ""

        with patch(PROBE, side_effect=catalog) as probe, \
                patch("oksoko.adapters.opencode._monotonic", side_effect=lambda: now[0]), \
                patch.object(adapter, "_binary_identity", side_effect=identity):
            result = adapter.execute(request, runner)
        self.assertEqual(probe.call_args.kwargs["timeout"], 4)
        self.assertEqual(result.error_kind, ErrorKind.TIMEOUT)
        self.assertTrue(result.raw_metadata["admission_denied"])
        runner.run.assert_not_called()
