"""Offline regression tests for state recovery, delivery and chat replay."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from oksoko import git_utils
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationError, ConversationService
from oksoko.core import OksokoEngine
from oksoko.git_utils import GitError, GitTimeoutError, RestoreApplication
from oksoko.models import ErrorKind, Mode, PermissionScope, Role, TaskStatus
from oksoko.store import StateStore
from oksoko.verification import check_delivery_acceptance
from oksoko.work import MAX_PENDING, WorkService
from oksoko.work_execution import WorkExecution, WorkFailed, stage_key, work_workspace


class StateRegressionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        home = self.root / "home"
        home.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
            "CODEX_HOME": str(home / ".codex"), "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        }))
        self.adapter = FakeAdapter("fixture")
        self.engine = OksokoEngine(
            paths=resolve_paths(self.root / "state"), registry=AdapterRegistry([self.adapter]),
            config=GlobalConfig(allowed_providers=[self.adapter.name], max_retries=0),
        )
        self.store = self.engine.store
        self.conversations = ConversationService(self.engine)
        self.work = WorkService(self.conversations, start=False)
        self.addCleanup(self.work.close)

    def git(self, root, *args):
        result = git_utils._run_git(list(args), root, isolated_config=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def repo(self):
        repo = self.root / "repo"
        repo.mkdir()
        self.git(repo, "init", "--template=", "-b", "main")
        (repo / "app.py").write_text("original\n")
        (repo / "notes.txt").write_text("original notes\n")
        (repo / ".gitignore").write_text(".pytest_cache/\nignored.txt\n")
        self.git(repo, "add", ".")
        self.git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-m", "Initial fixture")
        return repo

    def bundle(self, repo, name, content):
        handle = git_utils.create_isolated_worktree(repo, self.root / "workers", name)
        (handle.worktree_path / "app.py").write_text(content)
        return handle

    def capture(self, handle, name):
        return git_utils.capture_worktree_deliverable(handle, self.root / "deliveries", name)

    def task(self, project, *, scope=PermissionScope.READ_ONLY, key=None, **kwargs):
        session = self.store.create_director_session(
            project.project_id, self.adapter.name, Mode.SOLO, permission_scope=scope, pid=999992,
        )
        task, _ = self.store.create_task(
            project_id=project.project_id, session_id=session.session_id,
            director_provider=self.adapter.name, assigned_provider=self.adapter.name, role=Role.DIRECTOR,
            mode=Mode.SOLO, description="Fixture", working_dir=project.canonical_path,
            permission_scope=scope, idempotency_key=key, **kwargs,
        )
        return task, session

    def transition(self, task, session, status, **kwargs):
        return self.store.transition_task(
            task.task_id, status, expected_session_id=session.session_id,
            expected_fencing_token=session.fencing_token, **kwargs,
        )

    def submit(self, key, **kwargs):
        return self.work.submit(None, {"text": "Summarize this", "mode": "analysis", "request_id": key, **kwargs})

    def test_restore_refuses_affected_paths_and_unreadable_status_and_exposes_unrelated_changes(self):
        repo = self.repo()
        bundle = self.capture(self.bundle(repo, "delivery", "updated\n"), "delivery")
        (repo / "notes.txt").write_text("local edit\n")
        (repo / "local.txt").write_text("local file\n")
        self.assertEqual(git_utils.restore_checkout_changes(repo, ["app.py"]), ["local.txt", "notes.txt"])
        receipts = []

        def receipt(task_id, digest, paths):
            if paths is not None:
                receipts.append((task_id, digest, paths))
            return False

        def restore():
            return git_utils.restore_deliverable(
                bundle.deliverable_dir, repo, expected_manifest_sha256=bundle.manifest_sha256,
                application=RestoreApplication("project", receipt),
            )

        self.git(repo, "add", "notes.txt")
        self.assertEqual(git_utils.restore_checkout_changes(repo, ["app.py"]), ["local.txt", "notes.txt"])
        (repo / "app.py").write_text("operator edit\n")
        self.git(repo, "add", "app.py")
        (repo / "app.py").write_text("original\n")
        with self.assertRaisesRegex(GitError, "Restore conflict at 'app.py'"):
            restore()
        self.git(repo, "reset", "-q", "HEAD", "--", "app.py")
        index_before = (repo / ".git" / "index").read_bytes()
        run_git = git_utils._run_git

        def fail_status(args, *positional, **kwargs):
            if "status" in args:
                return subprocess.CompletedProcess(args, 128, b"", b"fixture error")
            return run_git(args, *positional, **kwargs)

        with patch.object(git_utils, "_run_git", side_effect=fail_status), self.assertRaises(GitError):
            restore()
        self.assertEqual((repo / "app.py").read_text(), "original\n")
        self.assertEqual(receipts, [])
        self.assertEqual(restore(), ["app.py"])
        self.assertEqual((repo / ".git" / "index").read_bytes(), index_before)
        self.assertEqual(len(receipts), 1)
        self.assertEqual((repo / "notes.txt").read_text(), "local edit\n")

    def test_missing_bound_stage_does_not_stop_runner(self):
        lost = self.submit("lost")
        self.assertEqual(self.work._claim()["id"], lost["id"])
        phase = "team"
        self.work.progress(lost["id"], phase, "running")
        stage = work_workspace(self.engine, lost["id"], phase)
        stage.mkdir(parents=True)
        project = self.store.register_project(stage, allowed_providers=[self.adapter.name])
        key = stage_key(lost["id"], phase)
        self.work.bind_stage(lost["id"], phase, project.project_id, key)
        stage.rmdir()
        healthy = self.submit("healthy")

        def run(execution):
            self.assertEqual(execution.job_id, healthy["id"])
            self.work._stop.set()
            return "completed", []

        with (patch.object(WorkExecution, "run", autospec=True, side_effect=run),
              patch.object(self.work._wake, "wait", side_effect=lambda _: self.work._stop.set())):
            self.work._serve()
        self.assertEqual(self.work.get(healthy["id"])["status"], "succeeded")
        self.assertEqual(self.work.get(lost["id"])["status"], "needs_review")
        with self.conversations._database() as connection:
            row = connection.execute("SELECT project_id, idempotency_key FROM panel_work_dispatches").fetchone()
            self.assertEqual(tuple(row), (project.project_id, key))

    def test_expired_approvals_free_slots_and_approved_overdue_job_is_claimed(self):
        later = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        approved = self.submit("approved", mode="autopilot", run_at=later)
        self.work.approve(approved["id"], approved["approval"]["digest"])
        self.assertEqual(self.work._claim(), None)
        with self.conversations._database() as connection:
            connection.execute("UPDATE panel_work SET run_at = '2000-01-01T00:00:00Z'")
        self.assertEqual(self.work._claim()["id"], approved["id"])
        with self.conversations._database() as connection:
            connection.execute("UPDATE panel_work SET status = 'succeeded' WHERE id = ?", (approved["id"],))
        expired = [self.submit(str(n), mode="autopilot", run_at=later) for n in range(MAX_PENDING)]
        with self.conversations._database() as connection:
            connection.execute("UPDATE panel_work SET run_at = '2000-01-01T00:00:00Z'")
        queued = self.submit("new")
        self.assertEqual(self.work._claim()["id"], queued["id"])
        self.assertEqual(self.work.get(expired[0]["id"])["status"], "canceled")
        with self.assertRaises(ConversationError) as caught:
            self.work.approve(expired[0]["id"], expired[0]["approval"]["digest"])
        self.assertEqual(caught.exception.status, 409)

    def test_cache_noise_stays_out_of_delivery_without_blocking_source_changes(self):
        repo = self.repo()
        handle = self.bundle(repo, "cache", "updated\n")
        cache = handle.worktree_path / ".pytest_cache"
        cache.mkdir()
        (cache / "README.md").write_text("tool output")
        bundle = self.capture(handle, "cache")
        manifest = git_utils.verify_deliverable(bundle.deliverable_dir)
        self.assertEqual(manifest["tool_cache_files"], [".pytest_cache/README.md"])
        self.assertEqual([item["path"] for item in manifest["files"]], ["app.py"])
        self.assertTrue(check_delivery_acceptance(
            manifest, bundle.manifest_sha256, expected_manifest_sha256=bundle.manifest_sha256,
        ).passed)
        self.assertEqual(git_utils.restore_deliverable(bundle.deliverable_dir, repo), ["app.py"])
        (cache / ".env").write_text("fixture")
        (handle.worktree_path / "ignored.txt").write_text("user output")
        bundle = self.capture(handle, "protected")
        self.assertEqual(bundle.skipped_sensitive_files, (".pytest_cache/.env",))
        self.assertEqual(bundle.ignored_files, ("ignored.txt",))

    def test_current_solo_write_recovery_distinguishes_untouched_and_authorized_tasks(self):
        for launched in (False, True):
            for closed in (False, True):
                with self.subTest(launched=launched, closed=closed):
                    directory = self.root / f"project-{launched}-{closed}"
                    directory.mkdir()
                    project = self.store.register_project(directory, allowed_providers=[self.adapter.name])
                    task, session = self.task(
                        project, scope=PermissionScope.WORKSPACE_WRITE,
                        execution_spec={"version": 1, "working_dir": str(directory),
                                        "has_external_side_effects": False, "subtasks": []},
                    )
                    self.transition(task, session, TaskStatus.RUNNING)
                    if launched:
                        attempt = self.store.record_attempt_start(task.task_id, session.session_id, self.adapter.name, 1, None)
                        with self.assertRaises(InterruptedError):
                            self.store.authorize_attempt_launch(
                                attempt, self.interrupt, lambda *_: None, in_process=True,
                            )
                    if closed:
                        with self.store.transaction() as tx:
                            tx.execute("UPDATE sessions SET status = 'failed' WHERE session_id = ?", (session.session_id,))
                            tx.execute("UPDATE leases SET active = 0 WHERE session_id = ?", (session.session_id,))
                    self.store.reconcile_stale_leases(lambda _: False, project_id=project.project_id)
                    self.assertEqual(self.store.get_task(task.task_id).status,
                                     TaskStatus.NEEDS_REVIEW if launched else TaskStatus.PENDING)

    @staticmethod
    def interrupt():
        raise InterruptedError("fixture interruption after grant")

    def test_blocked_work_and_guardian_queue_keep_safe_reason(self):
        job = self.submit("blocked")
        self.work._claim()
        phase = "team"
        self.work.progress(job["id"], phase, "running")
        stage = work_workspace(self.engine, job["id"], phase)
        stage.mkdir(parents=True)
        project = self.store.register_project(stage, allowed_providers=[self.adapter.name])
        key = stage_key(job["id"], phase)
        self.work.bind_stage(job["id"], phase, project.project_id, key)
        task, session = self.task(project, key=key)
        self.transition(task, session, TaskStatus.BLOCKED, error_kind=ErrorKind.AUTH_REQUIRED,
                        error_message="Sign in to the fixture provider.\nThen resume. " + "x" * 300)
        self.store.release_session(session.session_id, status="failed")
        queue_item, = self.store.inspect_project_queue(project.project_id)
        self.assertEqual(queue_item["status"], "blocked")
        self.assertEqual(len(queue_item["error_message"]), 300)
        self.assertNotIn("\n", queue_item["error_message"])
        self.work._recover()
        public = self.work.get(job["id"])
        self.assertEqual(public["status"], "blocked")
        self.assertEqual(public["error_detail"], queue_item["error_message"])

    def test_linked_worktree_backups_stay_out_of_status_and_cleanup_preserves_active_journal(self):
        repo = self.repo()
        first = self.capture(self.bundle(repo, "first", "first\n"), "first")
        linked = self.root / "linked"
        self.git(repo, "worktree", "add", "-b", "linked", str(linked))
        git_utils.restore_deliverable(first.deliverable_dir, linked)
        self.assertEqual(self.git(linked, "status", "--porcelain"), " M app.py\n")
        self.git(linked, "add", "app.py")
        self.git(linked, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-m", "First delivery")
        second = self.capture(self.bundle(linked, "second", "second\n"), "second")
        git_utils.restore_deliverable(second.deliverable_dir, linked)
        self.assertEqual(self.git(linked, "status", "--porcelain"), " M app.py\n")
        backups = git_utils.restore_backups(linked)
        self.assertEqual(len(backups), 2)
        self.assertTrue(all(size > 0 for size in backups.values()))
        active = git_utils._restore_state_path(linked) / "active"
        active.mkdir()
        (active / "plan.json").write_text("pending")
        self.assertEqual(git_utils.restore_backups(linked, remove=backups), {})
        self.assertEqual((active / "plan.json").read_text(), "pending")

    def test_chat_failed_attempt_allows_new_request_but_uncertain_id_never_redispatches(self):
        chat = self.conversations.create_chat()["id"]
        self.adapter.enqueue(FakeScriptStep(returncode=1, stderr="fixture diagnostic"))
        with self.assertRaises(ConversationError) as caught:
            self.conversations.send(chat, "Question", "failed")
        self.assertEqual(caught.exception.code, "chat_attempt_failed")
        self.assertTrue(caught.exception.retryable)
        with self.assertRaises(ConversationError) as caught:
            self.conversations.send(chat, "Question", "failed")
        self.assertEqual(caught.exception.code, "chat_attempt_failed")
        self.adapter.enqueue(FakeScriptStep(stdout="Answer"))
        reply = self.conversations.send(chat, "Question", "new-attempt")
        self.assertEqual(reply["messages"][-1]["text"], "Answer")
        with patch.object(self.conversations, "_run", side_effect=InterruptedError) as run:
            with self.assertRaises(InterruptedError):
                self.conversations.send(chat, "Question", "uncertain")
            with self.assertRaises(ConversationError) as caught:
                self.conversations.send(chat, "Question", "uncertain")
            self.assertEqual(caught.exception.code, "chat_dispatch_uncertain")
            self.assertFalse(caught.exception.retryable)
            run.assert_called_once()
        self.conversations.clear_memory(None, chat)
        with self.assertRaises(ConversationError) as caught:
            self.conversations.send(chat, "Question", "new-attempt")
        self.assertEqual(caught.exception.code, "chat_history_erased")

    def test_refused_worktree_cleanup_preserves_branch_and_retry_clears_pending(self):
        repo = self.repo()
        handle = self.bundle(repo, "cleanup", "delivered\n")
        bundle = self.capture(handle, "cleanup")
        project = self.store.register_project(repo, allowed_providers=[self.adapter.name])
        self.git(repo, "worktree", "lock", str(handle.worktree_path))
        task, session = self.task(project, worktree_path=str(handle.worktree_path))
        self.transition(task, session, TaskStatus.FAILED)
        self.store.release_session(session.session_id, status="failed")
        self.store.record_worktree_cleanup(task.task_id, succeeded=git_utils.remove_isolated_worktree(handle))
        self.assertIn(handle.branch_name, self.git(repo, "branch", "--list"))
        self.assertTrue(self.store.inspect_project_queue(project.project_id)[0]["cleanup_pending"])
        self.git(repo, "worktree", "unlock", str(handle.worktree_path))
        self.assertTrue(git_utils.remove_isolated_worktree(handle))
        self.store.record_worktree_cleanup(task.task_id, succeeded=True)
        self.assertFalse(self.store.inspect_project_queue(project.project_id)[0]["cleanup_pending"])
        self.assertTrue(bundle.deliverable_dir.is_dir())
        self.assertTrue(git_utils.remove_isolated_worktree(handle))

    def test_live_reader_sees_committed_wal_without_mutating_database(self):
        with closing(self.store._connect()) as writer:
            writer.execute("PRAGMA wal_autocheckpoint = 0")
            repo = self.root / "project"
            repo.mkdir()
            project = self.store.register_project(repo, allowed_providers=[self.adapter.name])
            db = self.store.db_path
            wal = db.with_name(db.name + "-wal")
            self.assertTrue(wal.is_file())
            before = (db.read_bytes(), wal.read_bytes())
            reader = StateStore.live_read(db)
            self.assertEqual(reader.get_project(project.project_id), project)
            with closing(reader._connect()) as connection:
                self.assertEqual(connection.execute("PRAGMA query_only").fetchone()[0], 1)
            self.assertEqual((db.read_bytes(), wal.read_bytes()), before)

    def test_git_timeout_is_reported_as_workspace_failure(self):
        job = self.submit("git-timeout")
        execution = WorkExecution(self.work, self.work._claim())
        with patch.object(self.engine.registry, "is_native_agy", return_value=True):
            with patch("oksoko.work_execution._run_git", side_effect=GitTimeoutError("fixture timeout")):
                with self.assertRaisesRegex(WorkFailed, "geçici çalışma alanı"):
                    execution._workspace("team", [self.adapter.name])
        self.assertEqual(self.work.get(job["id"])["status"], "running")
