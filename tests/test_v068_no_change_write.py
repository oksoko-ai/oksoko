"""Write completion checks using local repositories and fake adapters."""

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine, PolicyViolationError, SubtaskSpec
from oksoko.git_utils import GitError
from oksoko.models import ErrorKind, Mode, PermissionScope, TaskStatus
from oksoko.telegram_bot import Bot
from oksoko.web import _PanelHandler, _task_payload


REASON = "The agent finished without changing any file."
REASON_TR = "Ajan hiçbir dosyayı değiştirmeden bitirdi."
WRITE = PermissionScope.WORKSPACE_WRITE


class NoChangeWriteTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(root), "PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1",
        }, clear=True))
        self.repo = root / "project"
        self.repo.mkdir()
        self.git("init", "-q")
        (self.repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
        (self.repo / "tracked.txt").write_text("base\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        self.director = FakeAdapter("director")
        self.worker = FakeAdapter("worker")
        self.engine = OksokoEngine(
            paths=resolve_paths(self.repo / "custom-state"),
            registry=AdapterRegistry([self.director, self.worker]),
        )
        self.engine.init_project(self.repo, allowed_providers=["director", "worker"])

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", *args],
            cwd=self.repo, check=True, capture_output=True,
        ).stdout

    def run_task(self, **kwargs):
        return self.engine.run_managed_task(**{
            "project_path": self.repo, "prompt": "Make the requested fixture change.",
            "director_provider": "director", "mode": Mode.SOLO, "permission_scope": WRITE, **kwargs,
        })

    def assert_no_changes(self, task):
        self.assertEqual(task.status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(task.error_kind, ErrorKind.NO_CHANGES)
        self.assertEqual(task.error_message, REASON)
        self.assertIsNone(task.deliverable_path)

    def test_solo_with_existing_dirty_files_and_no_new_changes_needs_review(self):
        (self.repo / "tracked.txt").write_text("preexisting edit\n", encoding="utf-8")
        self.director.enqueue(FakeScriptStep(stdout="I finished the work."))
        outcome = self.run_task(idempotency_key="empty")
        self.assert_no_changes(outcome.task)
        self.assertEqual(outcome.needs_human_action, REASON)
        self.assertEqual(len(self.director.calls), 1)
        record = self.engine.get_task_status(self.repo, "empty")["task"]
        self.assertEqual((record["error_kind"], record["reason"]), ("no_changes", REASON))

    def test_solo_edit_to_already_dirty_path_succeeds(self):
        (self.repo / "tracked.txt").write_text("old!\n", encoding="utf-8")
        before = self.git("status", "--porcelain")
        self.director.enqueue(FakeScriptStep(write_file=("tracked.txt", "new!\n")))
        outcome = self.run_task()
        self.assertEqual(self.git("status", "--porcelain"), before)
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)

    def test_solo_ignores_oksoko_files_and_git_ignored_output(self):
        for path in ("devam.md", "ignored.txt", "custom-state/state/job-marker.txt"):
            with self.subTest(path=path):
                self.director.enqueue(FakeScriptStep(write_file=(path, "fixture")))
                self.assert_no_changes(self.run_task().task)

    def test_direct_write_in_non_git_project(self):
        folder = self.repo.parent / "plain"
        folder.mkdir()
        self.engine.init_project(folder, allowed_providers=["director"])
        self.assert_no_changes(self.run_task(project_path=folder).task)
        self.director.enqueue(FakeScriptStep(write_file=("result.txt", "edit")))
        self.assertEqual(self.run_task(project_path=folder).task.status, TaskStatus.SUCCEEDED)

    def test_snapshot_failure_requires_review_after_successful_exit(self):
        with patch("oksoko.core.project_file_snapshot", side_effect=GitError("fixture failure")):
            task = self.run_task().task
        self.assertEqual(task.status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(task.error_kind, ErrorKind.PROCESS_ERROR)
        self.assertEqual(task.error_message, "Oksoko could not verify project file changes.")

    def test_read_only_and_chat_succeed_without_changes(self):
        for mode, scope in ((Mode.SOLO, PermissionScope.READ_ONLY), (Mode.CHAT, PermissionScope.CHAT_ONLY)):
            with self.subTest(mode=mode):
                self.assertEqual(self.run_task(mode=mode, permission_scope=scope).task.status, TaskStatus.SUCCEEDED)

    def test_team_empty_deliverable_requires_review_for_worker_and_parent(self):
        outcome = self.run_task(mode=Mode.TEAM, subtasks=[SubtaskSpec("Implement", "worker", WRITE)])
        self.assert_no_changes(outcome.task)
        worker, = self.engine.store.list_child_tasks(outcome.task.task_id)
        self.assert_no_changes(worker)
        self.assertTrue(Path(worker.worktree_path).is_dir())
        self.assertFalse(self.director.calls)
        self.assertEqual(outcome.worker_results[0]["error_kind"], "no_changes")

    def test_allow_no_changes_keeps_excluded_delivery_in_review(self):
        self.worker.enqueue(FakeScriptStep(write_file=("ignored.txt", "fixture")))
        outcome = self.run_task(mode=Mode.TEAM, subtasks=[SubtaskSpec("Edit", "worker", WRITE)],
                                allow_no_changes=True)
        self.assertEqual(outcome.task.status, TaskStatus.NEEDS_REVIEW)
        self.assertIn("excluded files", outcome.task.error_message)
        self.assertFalse(self.director.calls)

    def test_allow_no_changes_cli_flag_and_durable_team_policy(self):
        output = io.StringIO()
        args = ["--project", str(self.repo), "--json", "run", "--agent", "director",
                "--scope", WRITE.value, "--idempotency-key", "allowed", "Check if an edit is needed"]
        with redirect_stdout(output):
            self.assertEqual(main([*args, "--allow-no-changes"], engine=self.engine), 0)
        self.assertEqual(json.loads(output.getvalue())["status"], "succeeded")
        task = self.engine.store.find_task_by_idempotency_key(
            self.engine.require_project(self.repo).project_id, "allowed",
        )
        self.assertIs(task.execution_spec["allow_no_changes"], True)
        with self.assertRaises(PolicyViolationError):
            self.run_task(idempotency_key="allowed", prompt="Check if an edit is needed")
        team = self.run_task(mode=Mode.TEAM, subtasks=[SubtaskSpec("Check", "worker", WRITE)],
                             allow_no_changes=True)
        self.assertEqual(team.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(team.worker_results[0]["status"], "succeeded")

    def test_cli_panel_and_telegram_display_the_review_reason(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["--project", str(self.repo), "run", "--agent", "director",
                                   "--scope", WRITE.value, "--idempotency-key", "display", "Edit"],
                                  engine=self.engine), 2)
        self.assertIn("[needs_review]", output.getvalue())
        self.assertIn(REASON, output.getvalue())
        task = self.engine.store.find_task_by_idempotency_key(
            self.engine.require_project(self.repo).project_id, "display",
        )
        for lang, reason in (("en", REASON), ("tr", REASON_TR)):
            job = _task_payload(task, lang)
            _PanelHandler._present_jobs(None, {"job": job}, lang)
            self.assertEqual(job["error_detail"], reason)
        bot = Mock()
        job = {"project_path": str(self.repo), "project_name": "Fixture", "id": 1, "chat_id": 1}
        Bot._send_result(bot, job, "needs_review", REASON)
        self.assertIn(REASON_TR, str(bot.send.call_args))
