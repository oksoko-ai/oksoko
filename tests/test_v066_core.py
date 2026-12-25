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
from oksoko import git_utils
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
            self.worker.explicit_dispatch_only = worker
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
                    if worker:
                        self.assertIsNone(task.worktree_path)
                        self.assertTrue(Path(outcome.worker_results[0]["kept_checkout"]).is_dir())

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

    def test_write_checkouts_survive_capture_and_cached_results(self):
        write = PermissionScope.WORKSPACE_WRITE

        def capture(handle, *args, **kwargs):
            path = handle.worktree_path
            (path / ".pytest_cache").mkdir()
            (path / ".pytest_cache/note").write_text("keep")
            (path / "edit.txt").write_text("delivered")
            bundle = git_utils.capture_worktree_deliverable(handle, *args, **kwargs)
            (path / "later.txt").write_text("added")
            (path / "edit.txt").write_text("changed")
            return bundle

        for worker in (False, True):
            self.worker.explicit_dispatch_only = not worker
            options = dict(director_provider="director" if worker else "fixture",
                           mode=Mode.TEAM if worker else Mode.SOLO,
                           subtasks=[SubtaskSpec("Write", "fixture", write)] if worker else [],
                           permission_scope=write, idempotency_key=f"write-{worker}")
            with self.subTest(worker=worker), patch("oksoko.core.capture_worktree_deliverable", capture):
                outcome = self.run_task(**options)
                self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
                if worker:
                    result, = outcome.worker_results
                    task = self.engine.store.get_task(result["task_id"])
                    self.assertFalse(result.get("worktree_preserved"))
                    self.assertEqual(result.get("kept_checkout"), task.worktree_path)
                else:
                    task = outcome.task
                    self.assertEqual(outcome.kept_checkout, task.worktree_path)
                self.assertTrue(task.deliverable_path)
                cached = self.run_task(**options)
                self.assertEqual(cached.task.task_id, outcome.task.task_id)
                if worker:
                    self.assertEqual([(item["task_id"], item["kept_checkout"]) for item in cached.worker_results],
                                     [(task.task_id, task.worktree_path)])
                path = Path(task.worktree_path)
                self.assertEqual((path / ".pytest_cache/note").read_text(), "keep")
                self.assertEqual((path / "later.txt").read_text(), "added")
                self.assertEqual((path / "edit.txt").read_text(), "changed")
                item = next(t for t in self.engine.get_status(self.repo)["tasks"] if t["task_id"] == task.task_id)
                self.assertNotIn("cleanup_pending", item)
                self.assertNotIn("cleanup_path", item)

    def test_run_and_forget_show_kept_paths(self):
        from oksoko.cli import main

        self.worker.explicit_dispatch_only = True
        args = ["--project", str(self.repo), "run", "--agent", "fixture", "--scope", "workspace_write",
                "--allow-no-changes", "--idempotency-key", "kept", "Write"]
        with patch("sys.stdout", new_callable=io.StringIO) as shown:
            self.assertEqual(main(["--json", *args], engine=self.engine), 0)
            data = json.loads(shown.getvalue())
        checkout = Path(data["kept_checkout"])
        self.assertTrue(checkout.is_dir())
        with patch("sys.stdout", new_callable=io.StringIO) as shown:
            self.assertEqual(main(args, engine=self.engine), 0)
        self.assertIn(f"Kept checkout: {checkout}", shown.getvalue().splitlines())
        with patch("sys.stdout", new_callable=io.StringIO) as shown:
            self.assertEqual(main(["forget", str(self.repo), "--confirm", "--discard-deliverables"],
                                  engine=self.engine), 0)
        self.assertIn(str(checkout.parent), shown.getvalue())
        self.assertTrue(checkout.is_dir())

    def test_read_only_checkout_keeps_a_file_added_after_the_last_run_check(self):
        self.worker.explicit_dispatch_only = True
        clean = self.run_task(director_provider="fixture")
        self.assertEqual(clean.task.status, TaskStatus.SUCCEEDED)
        self.assertTrue(Path(clean.kept_checkout).is_dir())
        transition = self.engine.store.transition_task

        def add_file(task_id, status, **kwargs):
            task = transition(task_id, status, **kwargs)
            if status == TaskStatus.SUCCEEDED:
                (Path(task.worktree_path) / "late.txt").write_text("keep")
            return task

        with patch.object(self.engine.store, "transition_task", add_file):
            outcome = self.run_task(director_provider="fixture")
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        self.assertTrue((Path(outcome.task.worktree_path) / "late.txt").exists())
        self.assertEqual(outcome.kept_checkout, outcome.task.worktree_path)

    def test_a_failed_read_keeps_the_successful_delivery_and_checkout(self):
        self.worker.explicit_dispatch_only = True
        with patch.object(git_utils, "worktree_contents", side_effect=PermissionError):
            task = self.run_task(director_provider="fixture", permission_scope=PermissionScope.WORKSPACE_WRITE,
                                 allow_no_changes=True).task
        self.assertEqual(task.status, TaskStatus.SUCCEEDED)
        self.assertTrue(Path(task.deliverable_path).is_dir())
        self.assertTrue(Path(task.worktree_path).is_dir())
        self.assertNotIn("cleanup_pending", self.engine.get_status(self.repo)["tasks"][0])
        self.assertFalse(self.engine.store.list_events(task_id=task.task_id, event_type="worktree.cleanup_fingerprint"))

    def test_status_and_guardian_name_the_retained_checkout(self):
        from oksoko.cli import _print_status

        self.worker.explicit_dispatch_only = True
        self.engine.update_project_config(self.repo, guardian_enabled=True)
        outcome = self.run_task(director_provider="fixture")
        path = Path(outcome.kept_checkout)
        self.assertNotIn("kept_checkouts", self.engine.get_status(self.repo))
        status = self.engine.get_status(self.repo, include_kept_checkouts=True)
        self.assertNotIn("cleanup_pending", status["tasks"][0])
        kept = status["kept_checkouts"]
        size = sum(p.lstat().st_size for p in path.iterdir())
        self.assertEqual((kept["directory"], kept["total_bytes"]), (str(path.parent), size))
        item, = kept["checkouts"]
        self.assertEqual(item, {
            "path": str(path), "task_id": outcome.task.task_id, "size_bytes": size, "in_use": False,
        })
        with patch("sys.stdout", new_callable=io.StringIO) as shown:
            _print_status(status)
        self.assertIn(str(path.parent), shown.getvalue())
        self.assertIn("0 may be in use. Oksoko does not delete them.", shown.getvalue())
        findings = self.engine.guardian_check(self.repo)["findings"]
        self.assertEqual([item["path"] for item in findings if item["kind"] == "retained_worktree"], [str(path)])

    def test_cached_team_result_after_checkout_deletion(self):
        self.director.explicit_dispatch_only = self.worker.explicit_dispatch_only = True
        options = dict(director_provider="director", subtasks=[SubtaskSpec("Inspect", "fixture")],
                       idempotency_key="cached-team")
        outcome = self.run_task(**options)
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        worker, = outcome.worker_results
        for task in (outcome.task, self.engine.store.get_task(worker["task_id"])):
            path = Path(task.worktree_path)
            if path.is_dir():
                self.git(self.repo, "worktree", "remove", str(path))
        cached = self.run_task(**options)
        self.assertEqual((cached.task.task_id, cached.final_output), (outcome.task.task_id, outcome.final_output))
        self.assertIsNone(cached.kept_checkout)

    def test_text_result_names_failed_worker_checkout_once(self):
        from oksoko.adapters.fake import FakeScriptStep
        from oksoko.cli import main

        self.worker.explicit_dispatch_only = True
        self.worker.enqueue(FakeScriptStep(returncode=1, stderr="fixture failure"))
        args = ["--project", str(self.repo), "run", "--agent", "director", "--delegate",
                "fixture:Inspect", "Inspect fixture"]
        with patch("sys.stdout", new_callable=io.StringIO) as shown:
            self.assertEqual(main(args, engine=self.engine), 2)
        child = next(t for t in self.engine.store.list_tasks() if t.worktree_path)
        self.assertTrue(Path(child.worktree_path).is_dir())
        self.assertEqual(shown.getvalue().splitlines().count(f"Kept checkout: {child.worktree_path}"), 1)

    def test_status_keeps_unknown_sizes_and_marks_active_checkouts(self):
        project = self.engine.require_project(self.repo)
        root = self.paths.worktrees_dir / project.project_id
        for name in ("good", "unreadable", "damaged"):
            (root / name).mkdir(parents=True)
            (root / name / f"{name}.txt").write_bytes(b"keep")
        if os.name != "nt":
            (root / "link").symlink_to(self.repo, target_is_directory=True)
            (root / "good/link").symlink_to(self.repo, target_is_directory=True)
        size = sum(p.lstat().st_size for p in (root / "good").iterdir())
        lstat = os.lstat

        def damaged(path, **kwargs):
            if Path(path).name == "damaged.txt":
                raise FileNotFoundError()
            if Path(path).name == "unreadable.txt":
                raise PermissionError()
            return lstat(path, **kwargs)

        self.worker.explicit_dispatch_only = True
        older = self.run_task(director_provider="fixture")
        execute = self.worker.execute
        seen = []

        def inspect(request, *args, **kwargs):
            seen.append(self.engine.get_status(self.repo, include_kept_checkouts=True)["kept_checkouts"])
            return execute(request, *args, **kwargs)

        with patch.object(self.worker, "execute", inspect):
            outcome = self.run_task(director_provider="fixture")
        kept, = seen
        self.assertEqual(len(kept["checkouts"]), 5)
        self.assertEqual([item["path"] for item in kept["checkouts"] if not item["in_use"]], [older.kept_checkout])
        self.assertTrue(next(item for item in kept["checkouts"] if item["path"] == outcome.kept_checkout)["in_use"])
        self.assertEqual(kept["total_bytes"], sum(item["size_bytes"] for item in kept["checkouts"]))
        with patch.object(os, "lstat", damaged):
            kept = self.engine.get_status(self.repo, include_kept_checkouts=True)["kept_checkouts"]
        self.assertIsNone(kept["total_bytes"])
        listed = {Path(item["path"]).name: item["size_bytes"] for item in kept["checkouts"]}
        for result in (older, outcome):
            path = Path(result.kept_checkout)
            self.assertEqual(listed.pop(path.name), sum(item.lstat().st_size for item in path.iterdir()))
        self.assertEqual(listed, {"good": size, "unreadable": None, "damaged": None})
        self.assertFalse(any(item["in_use"] for item in kept["checkouts"]))
        with patch("oksoko.core._CHECKOUT_SIZE_LIMIT", 1):
            kept = self.engine.get_status(self.repo, include_kept_checkouts=True)["kept_checkouts"]
        self.assertEqual([entry["size_bytes"] for entry in kept["checkouts"]], [4, None, None, None, None])
        self.assertIsNone(kept["total_bytes"])
        if os.name != "nt":
            self.assertEqual(self.paths.worktrees_dir.stat().st_mode & 0o777, 0o700)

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
        self.assertTrue(Path(outcome.task.worktree_path).exists())
        self.assertNotIn("cleanup_pending", self.engine.get_status(self.repo)["tasks"][0])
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
