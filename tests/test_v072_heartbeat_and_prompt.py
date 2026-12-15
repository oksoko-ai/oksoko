"""V072-RUNTIME-004 (heartbeat deadline / fencing) and V072-RUNTIME-005 (worker prompt scope)."""
from __future__ import annotations

import sqlite3
from unittest import TestCase
from unittest.mock import patch

import test_rc5_stabilization as fixtures
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.core import SubtaskSpec
from oksoko.models import CheckpointRecord, Mode, PermissionScope, Role, TaskStatus
from oksoko.store import FencingTokenError, utc_now_iso


class HeartbeatDeadlineTests(TestCase):
    setUp = fixtures.RC5StabilizationTests.setUp
    git = fixtures.RC5StabilizationTests.git
    engine = fixtures.RC5StabilizationTests.engine
    run_task = fixtures.RC5StabilizationTests.run_task

    def _acknowledged(self, engine, project, key):
        task = engine.store.find_task_by_idempotency_key(project.project_id, key)
        return bool(task) and any(a["launch_acknowledged"] for a in engine.store.list_attempts(task.task_id))

    def test_background_contention_exhausting_deadline_sets_lease_lost(self):
        fake = FakeAdapter("d", script=[FakeScriptStep(sleep_seconds=30)])
        engine = self.engine(fake)
        project = engine.require_project(self.repo)
        original = engine.store.renew_execution_lease

        def locked_after_launch(session_id):
            if self._acknowledged(engine, project, "exhaust"):
                raise sqlite3.OperationalError("database is locked")
            original(session_id)

        with (
            patch("oksoko.core.LEASE_HEARTBEAT_SECONDS", 0.05),
            patch("oksoko.core.random.uniform", return_value=0.01),
            patch.object(engine.store, "renew_execution_lease", side_effect=locked_after_launch),
            self.assertRaisesRegex(FencingTokenError, "Lost execution heartbeat"),
        ):
            self.run_task(engine, idempotency_key="exhaust", timeout_seconds=2)
        events = engine.store.list_events(project_id=project.project_id, event_type="lease.heartbeat_exhausted")
        self.assertEqual(len(events), 1)
        self.assertGreaterEqual(events[0]["payload"]["retries"], 1)
        task = engine.store.find_task_by_idempotency_key(project.project_id, "exhaust")
        self.assertNotEqual(task.status, TaskStatus.SUCCEEDED)

    def test_real_ownership_loss_blocks_stale_worker_writes(self):
        fake = FakeAdapter("d", script=[FakeScriptStep(sleep_seconds=30)])
        engine = self.engine(fake)
        project = engine.require_project(self.repo)
        store = engine.store
        original = store.renew_execution_lease
        revoked = []

        def revoke_after_launch(session_id):
            if self._acknowledged(engine, project, "lost"):
                revoked.append(session_id)
                raise FencingTokenError("fixture fence revoked")
            original(session_id)

        with (
            patch("oksoko.core.LEASE_HEARTBEAT_SECONDS", 0.1),
            patch.object(store, "renew_execution_lease", side_effect=revoke_after_launch),
            self.assertRaisesRegex(FencingTokenError, "Lost execution heartbeat"),
        ):
            self.run_task(engine, idempotency_key="lost")
        self.assertTrue(revoked)
        task = store.find_task_by_idempotency_key(project.project_id, "lost")
        self.assertNotEqual(task.status, TaskStatus.SUCCEEDED)
        self.assertIn(task.status, (TaskStatus.NEEDS_REVIEW, TaskStatus.FAILED, TaskStatus.PENDING))

    def test_stale_director_cannot_complete_task_or_checkpoint(self):
        engine = self.engine(FakeAdapter("d"))
        project = engine.require_project(self.repo)
        store = engine.store
        old = store.create_director_session(project.project_id, "d", Mode.SOLO, pid=1,
                                            pid_alive_fn=lambda _: True)
        task, _ = store.create_task(
            project_id=project.project_id, session_id=old.session_id, director_provider="d",
            assigned_provider="d", role=Role.DIRECTOR, mode=Mode.SOLO, description="fixture",
            working_dir=str(self.repo),
        )
        store.transition_task(task.task_id, TaskStatus.RUNNING, expected_session_id=old.session_id,
                              expected_fencing_token=old.fencing_token)
        new = store.create_director_session(project.project_id, "d", Mode.SOLO, pid=2,
                                            pid_alive_fn=lambda p: p != 1)
        self.assertGreater(new.fencing_token, old.fencing_token)
        before = store.get_task(task.task_id).status
        with self.assertRaises(FencingTokenError):
            store.transition_task(task.task_id, TaskStatus.SUCCEEDED, expected_session_id=old.session_id,
                                  expected_fencing_token=old.fencing_token)
        checkpoint = CheckpointRecord(
            checkpoint_id="cp-stale", project_id=project.project_id, session_id=old.session_id,
            task_id=task.task_id, director_provider="d", workers=[], summary="stale", completed_items=[],
            pending_items=[], decisions=[], test_evidence=[], failed_attempts=[], open_issues=[],
            next_step="none", git_snapshot={}, created_at=utc_now_iso(),
        )
        with self.assertRaises(FencingTokenError):
            store.save_checkpoint(checkpoint, expected_session_id=old.session_id,
                                  expected_fencing_token=old.fencing_token)
        self.assertEqual(store.get_task(task.task_id).status, before)
        self.assertNotEqual(store.get_task(task.task_id).status, TaskStatus.SUCCEEDED)
        store.release_session(new.session_id)


class WorkerPromptReportTests(TestCase):
    setUp = fixtures.RC5StabilizationTests.setUp
    git = fixtures.RC5StabilizationTests.git
    engine = fixtures.RC5StabilizationTests.engine

    def _prompt(self, scope):
        engine = self.engine(FakeAdapter("d"))
        return engine._worker_prompt("d", SubtaskSpec(description="do it", permission_scope=scope))

    def test_read_only_and_chat_only_omit_report_guidance(self):
        for scope in (PermissionScope.READ_ONLY, PermissionScope.CHAT_ONLY):
            with self.subTest(scope=scope):
                prompt = self._prompt(scope)
                self.assertNotIn("oksoko report", prompt)
                self.assertIn("Subtask:\ndo it", prompt)

    def test_workspace_write_keeps_report_guidance(self):
        prompt = self._prompt(PermissionScope.WORKSPACE_WRITE)
        self.assertIn("oksoko report --kind checkpoint", prompt)
