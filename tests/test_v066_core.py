"""Offline regressions for core admission, safe reasons, and ACP receipts."""

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import unittest
from dataclasses import dataclass, replace
from pathlib import Path
from unittest.mock import Mock, patch

import test_second_remediation as fixtures
from oksoko.acp_bridge import OksokoACPBridge
from oksoko.adapters.base import RunResult
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.billing import BillingEvidence
from oksoko.config import GlobalConfig, load_global_config, resolve_paths, save_global_config
from oksoko.core import OksokoEngine, PolicyViolationError, SubtaskSpec
from oksoko.git_utils import GitTimeoutError
from oksoko.models import ErrorKind, Mode, PermissionScope, TaskStatus
from oksoko.panel_i18n import translate
from oksoko.runner import ProcessRunner
from oksoko.web import _PanelHandler


class AdmissionTests(unittest.TestCase):
    git = fixtures.SecondRemediationTests.git

    def setUp(self):
        fixtures.SecondRemediationTests.setUp(self)
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root), "PATH": os.defpath}, clear=True))
        self.paths = resolve_paths(self.root / "state")
        self.worker = FakeAdapter("fixture")
        self.director = FakeAdapter("director")
        self.engine = OksokoEngine(paths=self.paths, registry=AdapterRegistry([self.director, self.worker]))
        self.engine.init_project(self.repo, allowed_providers=["director", "fixture"], auto_failover=False)

    def run_task(self, **options):
        return self.engine.run_managed_task(project_path=self.repo, prompt="Inspect fixture", **options)

    def test_non_native_worker_and_director_keep_only_classified_prelaunch_reasons(self):
        marker = "private provider transcript"
        for worker in (False, True):
            for curated in (True, False):
                with self.subTest(worker=worker, curated=curated):
                    metadata = {"admission_denied": True, "prelaunch_phase": "billing",
                                "prelaunch_reason": "billing_denied" if curated else marker,
                                "safe_reason": marker}
                    failed = RunResult("fixture", False, "", ErrorKind.AUTH_REQUIRED, marker,
                                       returncode=-1, raw_metadata=metadata)
                    with patch.object(self.worker, "execute", return_value=failed):
                        outcome = self.run_task(
                            director_provider="director" if worker else "fixture",
                            subtasks=[SubtaskSpec("Inspect", "fixture")] if worker else [],
                        )
                    task = self.engine.store.get_task(outcome.worker_results[0]["task_id"]) if worker else outcome.task
                    attempt, = self.engine.store.list_attempts(task.task_id)
                    expected = "auth_required (phase=billing, reason=billing_denied)" if curated else "auth_required"
                    self.assertEqual((attempt["error_message"], task.error_message), (expected, expected))
                    self.assertEqual(attempt["launch_authorized"], 0)
                    self.assertNotIn(marker, outcome.task.error_message)

    def test_provider_failure_after_launch_uses_only_error_kind(self):
        from oksoko.adapters.fake import FakeScriptStep

        self.worker.enqueue(FakeScriptStep(returncode=1, stderr="provider transcript, not for storage"))
        outcome = self.run_task(director_provider="fixture")
        attempt, = self.engine.store.list_attempts(outcome.task.task_id)
        self.assertEqual(attempt["launch_authorized"], 1)
        self.assertEqual((attempt["error_message"], outcome.task.error_message), ("process_error", "process_error"))

    def test_core_prelaunch_reason_is_redacted_single_line_and_bounded(self):
        from oksoko.platform import PlatformUnsupportedError

        save_global_config(self.paths, GlobalConfig(os_readonly_sandbox=True))
        denial = "Sandbox unavailable.\napi_key=secret-fixture\n" + "x" * 400
        with patch.object(ProcessRunner, "verify_readonly_sandbox", side_effect=PlatformUnsupportedError(denial)):
            outcome = self.run_task(director_provider="fixture")
        attempt, = self.engine.store.list_attempts(outcome.task.task_id)
        reason = outcome.task.error_message
        self.assertEqual(attempt["error_message"], reason)
        self.assertTrue(reason.startswith("Sandbox unavailable."))
        self.assertLessEqual(len(reason), 300)
        self.assertNotIn("secret-fixture", reason)
        self.assertEqual(reason.splitlines(), [reason])
        self.assertEqual(attempt["launch_authorized"], 0)

    def test_refresh_reloads_once_and_admission_uses_updated_policy(self):
        original = self.engine.config
        with patch("oksoko.core.load_global_config", wraps=load_global_config) as read:
            self.assertIs(self.engine.refresh_config(), original)
            read.assert_not_called()
            save_global_config(self.paths, GlobalConfig(hard_quota_threshold_pct=10, max_output_bytes=2048))
            current = self.engine.refresh_config()
            self.assertIs(current, self.engine.refresh_config())
            read.assert_called_once_with(self.paths)
        self.assertIs(self.engine.router.config, current)
        self.assertEqual(self.engine.runner.max_output_bytes, 2048)
        with self.assertRaisesRegex(PolicyViolationError, "fresh quota telemetry"):
            self.run_task(director_provider="fixture")
        save_global_config(self.paths, GlobalConfig(default_timeout_seconds=12))
        outcome = self.run_task(director_provider="fixture")
        self.assertEqual((outcome.task.status, outcome.task.timeout_seconds), (TaskStatus.SUCCEEDED, 12))

    def test_sandbox_policy_change_during_admission_cannot_launch_an_unwrapped_process(self):
        execute = self.worker.execute

        def change_policy(*args, **kwargs):
            save_global_config(self.paths, GlobalConfig(os_readonly_sandbox=True))
            return execute(*args, **kwargs)

        with patch.object(self.worker, "execute", side_effect=change_policy):
            outcome = self.run_task(director_provider="fixture")
        attempt, = self.engine.store.list_attempts(outcome.task.task_id)
        self.assertEqual((attempt["launch_authorized"], outcome.task.status), (0, TaskStatus.BLOCKED))

    def test_newer_or_invalid_config_fails_closed_until_replaced(self):
        save_global_config(self.paths, GlobalConfig())
        self.paths.config_file.write_text('{"new_private_field": "private-value"}')
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "newer Oksoko.*Restart") as error:
                self.run_task(director_provider="fixture")
            self.assertIn("new_private_field", str(error.exception))
            self.assertNotIn("private-value", str(error.exception))
        self.assertEqual(self.engine.store.list_tasks(), [])
        self.paths.config_file.unlink()
        self.assertEqual(self.run_task(director_provider="fixture").task.status, TaskStatus.SUCCEEDED)

    def test_transient_billing_denies_launch_and_matching_recovery_reuses_ack(self):
        # Model the new field in this slice as well as in an integrated build.
        @dataclass(frozen=True)
        class ProbeEvidence(BillingEvidence):
            transient: bool = False

        normal = ProbeEvidence(account="fixture-account", account_evidence="fixture-session")
        self.worker._billing = normal
        self.engine.acknowledge_billing("fixture", confirm=True, revoke=False)
        ack = load_global_config(self.paths).billing_acks
        self.worker._billing = replace(normal, transient=True)
        with self.assertRaises(PolicyViolationError):
            self.run_task(director_provider="fixture")
        self.assertFalse(self.worker.calls)
        self.assertEqual(load_global_config(self.paths).billing_acks, ack)
        with self.assertRaises(PolicyViolationError):
            self.engine.acknowledge_billing("fixture", confirm=True, revoke=False)
        self.worker._billing = normal
        self.assertEqual(self.run_task(director_provider="fixture").task.status, TaskStatus.SUCCEEDED)
        for changed in (replace(normal, account="different"), replace(normal, mode="paid_api")):
            self.worker._billing = normal
            self.engine.acknowledge_billing("fixture", confirm=True, revoke=False)
            self.worker._billing = changed
            with self.assertRaises(PolicyViolationError):
                self.run_task(director_provider="fixture")
            self.assertFalse(load_global_config(self.paths).billing_acks)

    def test_solo_workspace_write_returns_final_message_and_keeps_summary(self):
        execute = self.worker.execute

        def with_final(*args, **kwargs):
            result = execute(*args, **kwargs)
            return replace(result, output_text="progress and final", raw_metadata={"final_message": "Final answer"})

        with patch.object(self.worker, "execute", side_effect=with_final):
            options = dict(director_provider="fixture", mode=Mode.SOLO, permission_scope=PermissionScope.WORKSPACE_WRITE,
                           idempotency_key="write-fixture", allow_no_changes=True)
            outcome = self.run_task(**options)
            cached = self.run_task(**options)
        self.assertEqual(outcome.final_output, "Final answer")
        self.assertEqual(cached.final_output, "Final answer")
        self.assertIn("[workspace_write]", outcome.task.result_summary)

    def test_completed_delivery_cleanup_retries_without_discarding_later_edits(self):
        self.worker.explicit_dispatch_only = True
        options = dict(director_provider="fixture", mode=Mode.SOLO, permission_scope=PermissionScope.WORKSPACE_WRITE,
                       idempotency_key="cleanup-fixture", allow_no_changes=True)
        with patch("oksoko.core.remove_isolated_worktree", return_value=False):
            outcome = self.run_task(**options)
        task = outcome.task
        path = Path(task.worktree_path)
        self.assertEqual(task.status, TaskStatus.SUCCEEDED)
        self.assertTrue(self.engine.store.inspect_project_queue(task.project_id)[0]["cleanup_pending"])
        self.run_task(**options)
        self.assertFalse(path.exists())
        self.assertFalse(self.engine.store.inspect_project_queue(task.project_id)[0]["cleanup_pending"])

        options["idempotency_key"] = "retained-fixture"
        with patch("oksoko.core.remove_isolated_worktree", return_value=False):
            later = self.run_task(**options)
        addition = Path(later.task.worktree_path) / "later.txt"
        addition.write_text("keep this")
        self.run_task(**options)
        self.assertEqual(addition.read_text(), "keep this")

    def test_apply_preview_includes_only_unrelated_checkout_changes(self):
        self.worker.explicit_dispatch_only = True
        execute = self.worker.execute

        def edit(request, *args, **kwargs):
            (request.working_dir / "delivered.txt").write_text("delivery")
            return execute(request, *args, **kwargs)

        with patch.object(self.worker, "execute", side_effect=edit):
            outcome = self.run_task(director_provider="fixture", mode=Mode.SOLO,
                                    permission_scope=PermissionScope.WORKSPACE_WRITE)
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        (self.repo / "unrelated.txt").write_text("outside the delivery")
        (self.repo / "delivered.txt").write_text("conflicts with the delivery")
        handler = Mock()
        handler.server.jobs.engine = self.engine
        project = self.engine.store.get_project(outcome.task.project_id)
        preview = _PanelHandler._preview_delivery(handler, project, outcome.task.task_id)
        self.assertEqual(preview["unrelated_changed_files"], ["unrelated.txt"])
        self.assertTrue(preview["lines"])

    def test_guardian_gets_classified_reason_without_provider_output(self):
        from oksoko.adapters.fake import FakeScriptStep

        self.engine.update_project_config(self.repo, guardian_enabled=True)
        self.worker.enqueue(FakeScriptStep(returncode=1, stderr="429 Too Many Requests private transcript"))
        outcome = self.run_task(director_provider="fixture")
        self.assertEqual(outcome.task.status, TaskStatus.PAUSED_QUOTA)
        reason = translate("en", "error.member_failover_disabled")
        self.assertEqual(outcome.task.error_message, reason)
        attempt, = self.engine.store.list_attempts(outcome.task.task_id)
        self.assertEqual(attempt["error_message"], translate("en", "status.paused_quota"))
        self.assertEqual(attempt["error_kind"], ErrorKind.QUOTA_EXHAUSTED.value)
        findings = self.engine.guardian_check(self.repo)["findings"]
        finding = next(item for item in findings if item["kind"] == "paused_quota")
        self.assertEqual(finding["error_detail"], reason)
        self.assertNotIn("private transcript", json.dumps((attempt, finding)))

    def test_git_timeout_retains_checkout_without_claiming_a_change(self):
        self.worker.explicit_dispatch_only = True
        with patch("oksoko.core.worktree_contents", side_effect=[{}, GitTimeoutError("private Git detail")]):
            outcome = self.run_task(director_provider="fixture", mode=Mode.SOLO)
        self.assertEqual(outcome.task.status, TaskStatus.NEEDS_REVIEW)
        self.assertTrue(Path(outcome.task.worktree_path).is_dir())
        self.assertIn("Git timed out", outcome.task.error_message)
        self.assertEqual(outcome.needs_human_action, outcome.task.error_message)
        self.assertEqual(self.engine.store.get_session(outcome.session.session_id).status, "needs_review")
        attempt, = self.engine.store.list_attempts(outcome.task.task_id)
        self.assertEqual(attempt["error_message"], outcome.task.error_message)
        self.assertNotIn("changed", outcome.task.error_message)

    def test_quota_after_result_takes_precedence_when_director_checkout_is_retained(self):
        from oksoko.adapters.fake import FakeScriptStep

        self.worker.explicit_dispatch_only = True
        self.worker.enqueue(FakeScriptStep(
            returncode=1, stdout="Partial result", stderr="429 quota exceeded",
            write_file=("unexpected.txt", "unexpected write"),
        ))
        outcome = self.run_task(director_provider="fixture", mode=Mode.SOLO)
        reason = translate("en", "error.quota_after_result")
        self.assertEqual(outcome.task.status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(outcome.task.error_kind, ErrorKind.QUOTA_EXHAUSTED)
        self.assertEqual(outcome.task.error_message, reason)
        self.assertEqual(outcome.needs_human_action, reason)
        self.assertEqual(outcome.final_output, "")
        self.assertEqual(self.engine.store.get_session(outcome.session.session_id).status, "needs_review")
        self.assertEqual((Path(outcome.task.worktree_path) / "unexpected.txt").read_text(), "unexpected write")


class RunnerTests(unittest.TestCase):
    def test_codex_keeps_late_terminal_quota_when_stdout_is_truncated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            adapter = CodexAdapter()
            runner = ProcessRunner(root, max_output_bytes=8192)
            code = """
import json
import sys
for i in range(162):
    print(json.dumps({'type': 'error', 'message': 'generic stream failure ' + 'x' * 4850}))
print(json.dumps({'type': 'turn.failed', 'error': {'message': 'You hit your usage limit. Retry-after: 45'}}))
sys.exit(1)
"""
            proc = runner.run([sys.executable, "-Ic", code], cwd=root, stdout_observer=adapter.stdout_observer())
            self.assertTrue(proc.stdout_truncated)
            self.assertGreater(proc.stdout_bytes, 790_000)
            self.assertNotIn("usage limit", proc.stdout)
            result = adapter.parse_output(proc)
            self.assertEqual((result.error_kind, result.retry_after_seconds), (ErrorKind.QUOTA_EXHAUSTED, 45))

    def test_discarded_stderr_only_returns_a_bounded_classification(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner = ProcessRunner(root)
            for diagnostic, kind, retry in (
                ("429 retry-after: 45", ErrorKind.QUOTA_EXHAUSTED, 45),
                ("401 authentication required, 429", ErrorKind.AUTH_REQUIRED, None),
                ("429 retry-after: 200 hours", ErrorKind.QUOTA_EXHAUSTED, 86400),
                ("429" + "x" * 9000, None, None),
            ):
                with self.subTest(kind=kind, retry=retry):
                    callback = Mock()
                    proc = runner.run(
                        [sys.executable, "-Ic", "import sys; sys.stderr.write(sys.argv[1]); sys.exit(1)",
                         "private fixture: " + diagnostic], cwd=root, retain_raw_output=False,
                        log_name="check", on_output_chunk=callback,
                    )
                    self.assertEqual((proc.stderr_error_kind, proc.stderr_retry_after_seconds), (kind, retry))
                    self.assertEqual(proc.stderr, "")
                    self.assertNotIn("private fixture", str(callback.call_args_list))
                    self.assertNotIn("private fixture", Path(proc.log_path).read_text())


class ACPReceiptTests(unittest.TestCase):
    def test_only_success_sends_an_answer_and_ends_the_turn(self):
        engine = Mock()
        root = Path("/fixture")
        engine.require_project.return_value = Mock(canonical_path=str(root), project_id="project",
                                                    allowed_providers=["fixture"])
        engine.registry.get_profile.return_value = Mock(enabled=True, profile_id="fixture")
        bridge = OksokoACPBridge(engine, bound_project_path=root, worker_profile="fixture")
        sid = "f" * 32
        job = "ext-" + "a" * 32
        for status in ("succeeded", "canceled", "failed", "paused_quota", "needs_review", "blocked"):
            with self.subTest(status=status):
                receipt = {"job_id": job, "status": status, "result": "answer", "message": "private diagnostic"}
                engine.store.reserve_external_job.return_value = engine.store.get_external_job_receipt.return_value = receipt
                params = [
                    ("initialize", {"protocolVersion": 1, "_meta": {"language": "tr"}}),
                    ("session/new", {"cwd": str(root)}),
                    ("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "fixture"}]}),
                ]
                requests = [dict(jsonrpc="2.0", method=method, params=data, id=i) for i, (method, data) in enumerate(params)]
                source = io.BytesIO(b"".join(json.dumps(request).encode() + b"\n" for request in requests))
                output = io.BytesIO()
                with patch("oksoko.acp_bridge.secrets.token_hex", return_value=sid), \
                        patch("oksoko.acp_bridge.client_update_status", return_value={}):
                    bridge.serve_stdio(source, output)
                frames = [json.loads(line) for line in output.getvalue().splitlines()]
                updates = [frame["params"]["update"]["content"]["text"] for frame in frames if "method" in frame]
                self.assertEqual(updates, ["answer"] if status == "succeeded" else [])
                response = frames[-1]
                self.assertEqual(response["id"], 2)
                if status in ("succeeded", "canceled"):
                    self.assertEqual(response["result"]["stopReason"], "end_turn" if status == "succeeded" else "cancelled")
                else:
                    self.assertEqual(response["error"]["data"], {"job_id": job, "status": status})
                    self.assertEqual(response["error"]["code"], -32001)
                    self.assertNotIn("private diagnostic", str(response))
                    if status == "paused_quota":
                        self.assertIn("Kota", response["error"]["message"])
