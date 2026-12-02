"""Tests for SQLite state store, project isolation, single-writer leases, and crash recovery."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from oksoko.models import Mode, PermissionScope, Role, TaskPriority, TaskStatus
from oksoko.store import FencingTokenError, LeaseConflictError, StateStore


class TestStoreAndLeases(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = StateStore(self.root / "state.db")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_two_projects_same_basename_are_isolated(self) -> None:
        p1 = self.root / "org_a" / "app"
        p2 = self.root / "org_b" / "app"
        p1.mkdir(parents=True)
        p2.mkdir(parents=True)

        rec1 = self.store.register_project(p1, allowed_providers=["claude", "codex"])
        rec2 = self.store.register_project(p2, allowed_providers=["codex", "agy"])

        self.assertNotEqual(rec1.project_id, rec2.project_id)
        self.assertEqual(rec1.name, rec2.name)

        s1 = self.store.create_director_session(rec1.project_id, "claude", Mode.SOLO)
        s2 = self.store.create_director_session(rec2.project_id, "agy", Mode.TEAM)

        t1, _ = self.store.create_task(
            project_id=rec1.project_id,
            session_id=s1.session_id,
            director_provider="claude",
            assigned_provider="claude",
            role=Role.DIRECTOR,
            mode=Mode.SOLO,
            description="Task only in org_a/app",
            working_dir=str(p1),
        )
        self.assertEqual(len(self.store.list_tasks(project_id=rec1.project_id)), 1)
        self.assertEqual(len(self.store.list_tasks(project_id=rec2.project_id)), 0)
        self.assertEqual(self.store.list_tasks(project_id=rec1.project_id)[0].task_id, t1.task_id)
        self.store.release_session(s1.session_id)
        self.store.release_session(s2.session_id)

    def test_dual_director_write_lease_blocked(self) -> None:
        proj_dir = self.root / "proj"
        proj_dir.mkdir()
        proj = self.store.register_project(proj_dir, allowed_providers=["claude", "codex"])

        s1 = self.store.create_director_session(proj.project_id, "claude", Mode.TEAM, pid=os.getpid())
        with self.assertRaises(LeaseConflictError):
            self.store.create_director_session(proj.project_id, "codex", Mode.TEAM, pid=os.getpid())

        # Releasing s1 lets a new director acquire with incremented fencing token
        self.store.release_session(s1.session_id)
        s2 = self.store.create_director_session(proj.project_id, "codex", Mode.TEAM, pid=os.getpid())
        self.assertGreater(s2.fencing_token, s1.fencing_token)

        # Old director fencing token is strictly rejected
        with self.assertRaises(FencingTokenError):
            self.store.verify_director_lease(proj.project_id, s1.session_id, s1.fencing_token)

    def test_transfer_refuses_while_old_process_still_alive(self) -> None:
        proj_dir = self.root / "proj_live"
        proj_dir.mkdir()
        proj = self.store.register_project(proj_dir, allowed_providers=["claude", "codex"])

        fake_live_pid = 999991
        s1 = self.store.create_director_session(
            proj.project_id,
            "claude",
            Mode.SOLO,
            pid=fake_live_pid,
            pid_alive_fn=lambda pid: pid == fake_live_pid,
        )
        with self.assertRaises(LeaseConflictError):
            self.store.transfer_director_lease(
                proj.project_id,
                s1.session_id,
                "codex",
                reason="failover",
                require_old_stopped=True,
                pid_alive_fn=lambda pid: pid == fake_live_pid,
            )

        # Once old process stops, transfer succeeds and increments fencing token
        s2 = self.store.transfer_director_lease(
            proj.project_id,
            s1.session_id,
            "codex",
            reason="failover_after_stop",
            require_old_stopped=True,
            pid_alive_fn=lambda _pid: False,
        )
        self.assertEqual(s2.provider, "codex")
        self.assertEqual(s2.fencing_token, s1.fencing_token + 1)

    def test_crash_reboot_reconciles_stale_leases_and_orphaned_tasks(self) -> None:
        proj_dir = self.root / "proj_crash"
        proj_dir.mkdir()
        proj = self.store.register_project(proj_dir, allowed_providers=["claude", "codex"])

        dead_pid = 999992
        s1 = self.store.create_director_session(
            proj.project_id, "claude", Mode.SOLO, pid=dead_pid, pid_alive_fn=lambda _: True
        )
        t_safe, _ = self.store.create_task(
            project_id=proj.project_id,
            session_id=s1.session_id,
            director_provider="claude",
            assigned_provider="claude",
            role=Role.DIRECTOR,
            mode=Mode.SOLO,
            description="Read-only analysis",
            working_dir=str(proj_dir),
            has_external_side_effects=False,
        )
        t_ext, _ = self.store.create_task(
            project_id=proj.project_id,
            session_id=s1.session_id,
            director_provider="claude",
            assigned_provider="claude",
            role=Role.DIRECTOR,
            mode=Mode.SOLO,
            description="Deploy webhook",
            working_dir=str(proj_dir),
            has_external_side_effects=True,
        )
        self.store.transition_task(t_safe.task_id, TaskStatus.RUNNING,
                                   expected_session_id=s1.session_id,
                                   expected_fencing_token=s1.fencing_token)
        self.store.transition_task(t_ext.task_id, TaskStatus.RUNNING,
                                   expected_session_id=s1.session_id,
                                   expected_fencing_token=s1.fencing_token)

        recovered = self.store.reconcile_stale_leases(pid_alive_fn=lambda _: False)
        self.assertEqual(len(recovered), 1)
        self.assertFalse(self.store.get_lease(proj.project_id).active)
        self.assertEqual(self.store.get_task(t_safe.task_id).status, TaskStatus.PENDING)
        self.assertEqual(self.store.get_task(t_ext.task_id).status, TaskStatus.NEEDS_REVIEW)


if __name__ == "__main__":
    unittest.main()
