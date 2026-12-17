"""Regression tests for P1-02, P1-03, P1-04, P1-05, and P3-01 (lifecycle, fencing, cancel, process-group)."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine
from oksoko.models import CheckpointRecord, Mode, Role, TaskStatus, utc_now_iso
from oksoko.runner import ProcessRunner
from oksoko.store import FencingTokenError, StateStore


class TestP1LifecycleFencingAndCancel(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.proj = self.root / "proj"
        self.proj.mkdir()
        self.paths = resolve_paths(self.root / "state")
        self.paths.ensure_all()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_p1_02_supervisor_crash_after_child_exit_and_expired_or_reused_pid_reclaims_cleanly(self) -> None:
        store = StateStore(self.paths.db_file)
        proj = store.register_project(self.proj, allowed_providers=["claude", "codex"])

        # Spawn a real short-lived supervisor subprocess that acquires lease, runs a child, clears child pid, then crashes!
        code = f"""
import os, pathlib, sys
from oksoko.models import Mode, Role, TaskStatus
from oksoko.store import StateStore

store = StateStore(pathlib.Path({str(self.paths.db_file)!r}))
s = store.create_director_session({proj.project_id!r}, "claude", Mode.SOLO)
t, _ = store.create_task(
    project_id={proj.project_id!r}, session_id=s.session_id,
    director_provider="claude", assigned_provider="claude",
    role=Role.DIRECTOR, mode=Mode.SOLO, description="crash mid-run",
    working_dir={str(self.proj)!r},
)
store.transition_task(t.task_id, TaskStatus.RUNNING, expected_session_id=s.session_id, expected_fencing_token=s.fencing_token)
att = store.record_attempt_start(t.task_id, s.session_id, "claude", 1, pid=999999, pgid=999999)
# Child exits and child_pid is cleared, THEN supervisor dies unexpectedly!
store.update_session_child_pid(s.session_id, None)
print(os.getpid(), flush=True)
os._exit(73)
"""
        env = os.environ.copy()
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        proc = subprocess.run([sys.executable, "-B", "-c", code], env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 73, proc.stderr)
        dead_supervisor_pid = int(proc.stdout.strip())

        # Lease MUST still record the dead supervisor's owner_pid (NOT None!), so reconcile recovers it!
        lease_before = store.get_lease(proj.project_id)
        self.assertIsNotNone(lease_before)
        self.assertTrue(lease_before.active)
        self.assertEqual(lease_before.owner_pid, dead_supervisor_pid)

        recovered = store.reconcile_stale_leases()
        self.assertEqual(len(recovered), 1)
        self.assertFalse(store.get_lease(proj.project_id).active)
        tasks = store.list_tasks(project_id=proj.project_id)
        self.assertEqual(tasks[0].status, TaskStatus.PENDING)
        attempts = store.list_attempts(tasks[0].task_id)
        self.assertEqual(attempts[0]["status"], "failed")

        # A past expiry also permits recovery of a lease with a dead owner.
        s_exp = store.create_director_session(
            proj.project_id, "codex", Mode.SOLO, pid=999997, lease_ttl_seconds=-5
        )
        recovered_exp = store.reconcile_stale_leases()
        self.assertEqual(len(recovered_exp), 1)
        self.assertEqual(recovered_exp[0]["session_id"], s_exp.session_id)

    def test_p1_03_fencing_enforced_on_task_and_checkpoint_writes_and_reclaim_cleans_orphans(self) -> None:
        store = StateStore(self.paths.db_file)
        proj = store.register_project(self.proj, allowed_providers=["claude", "codex"])

        dead_pid = 999993
        s1 = store.create_director_session(
            proj.project_id, "claude", Mode.SOLO, pid=dead_pid, pid_alive_fn=lambda _: True
        )
        t1, _ = store.create_task(
            project_id=proj.project_id,
            session_id=s1.session_id,
            director_provider="claude",
            assigned_provider="claude",
            role=Role.DIRECTOR,
            mode=Mode.SOLO,
            description="Orphan task",
            working_dir=str(self.proj),
        )
        store.transition_task(
            t1.task_id,
            TaskStatus.RUNNING,
            expected_session_id=s1.session_id,
            expected_fencing_token=s1.fencing_token,
        )

        # New director acquires lease reclaiming dead s1 -> MUST also recover s1's running task atomically!
        s2 = store.create_director_session(
            proj.project_id, "codex", Mode.SOLO, pid=os.getpid(), pid_alive_fn=lambda p: p != dead_pid
        )
        self.assertGreater(s2.fencing_token, s1.fencing_token)
        self.assertEqual(store.get_task(t1.task_id).status, TaskStatus.PENDING)

        # Stale director s1 MUST be rejected when trying to transition task OR save checkpoint!
        with self.assertRaises(FencingTokenError):
            store.transition_task(
                t1.task_id,
                TaskStatus.SUCCEEDED,
                expected_session_id=s1.session_id,
                expected_fencing_token=s1.fencing_token,
            )
        stale_cp = CheckpointRecord(
            checkpoint_id="cp-stale",
            project_id=proj.project_id,
            session_id=s1.session_id,
            task_id=t1.task_id,
            director_provider="claude",
            workers=[],
            summary="stale write",
            completed_items=[],
            pending_items=[],
            decisions=[],
            test_evidence=[],
            failed_attempts=[],
            open_issues=[],
            next_step="none",
            git_snapshot={},
            created_at=utc_now_iso(),
        )
        with self.assertRaises(FencingTokenError):
            store.save_checkpoint(
                stale_cp,
                expected_session_id=s1.session_id,
                expected_fencing_token=s1.fencing_token,
            )
        store.release_session(s2.session_id)

    def test_p1_04_cross_process_cancel_stops_real_running_child_process_group(self) -> None:
        sentinel = self.proj / "should_never_exist.txt"
        started_marker = self.proj / "child_started.txt"

        # The offline fixture marks its first side effect, then waits for cancellation.
        adapter = FakeAdapter("claude")

        def build_command(request):
            adapter.calls.append(request)
            code = (
                f"import pathlib, time\n"
                f"pathlib.Path({str(started_marker)!r}).write_text('started')\n"
                f"time.sleep(10.0)\n"
                f"pathlib.Path({str(sentinel)!r}).write_text('LEAKED')\n"
            )
            return [sys.executable, "-I", "-B", "-c", code]

        adapter.build_command = build_command
        eng1 = OksokoEngine(paths=self.paths, registry=AdapterRegistry([adapter]))
        eng1.init_project(self.proj, allowed_providers=["claude"])

        result_holder: list = []
        exc_holder: list = []

        def _run_bg() -> None:
            try:
                out = eng1.run_managed_task(
                    project_path=self.proj,
                    prompt="Long running cancellable job",
                    director_provider="claude",
                    timeout_seconds=30,
                )
                result_holder.append(out)
            except Exception as exc:
                exc_holder.append(exc)

        t = threading.Thread(target=_run_bg, daemon=True)
        t.start()

        # Wait until child actually starts
        deadline = time.monotonic() + 5.0
        while not started_marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(started_marker.exists(), "Child process did not start in time")

        # Open a COMPLETELY SEPARATE OksokoEngine (simulating separate CLI `oksoko cancel` process!)
        eng2 = OksokoEngine(paths=self.paths, registry=AdapterRegistry([FakeAdapter("claude")]))
        running_tasks = eng2.store.list_tasks(statuses=[TaskStatus.RUNNING])
        self.assertEqual(len(running_tasks), 1)
        task_id = running_tasks[0].task_id

        canceled_task = eng2.cancel_task(task_id, project_path=self.proj)
        self.assertEqual(canceled_task.status, TaskStatus.CANCELED)

        t.join(timeout=8.0)
        self.assertFalse(t.is_alive(), "Supervisor thread should finish promptly after cancel")
        self.assertEqual(exc_holder, [], f"Supervisor raised unexpected error: {exc_holder}")
        self.assertEqual(len(result_holder), 1)
        self.assertEqual(result_holder[0].task.status, TaskStatus.CANCELED)
        time.sleep(0.2)
        self.assertFalse(sentinel.exists(), "Canceled child process must never write after cancel!")

    def test_p1_05_runner_waits_for_or_cleans_lingering_grandchild_and_callback_error(self) -> None:
        runner = ProcessRunner(self.paths.logs_dir)
        marker = self.proj / "grandchild_done.txt"

        # Parent spawns a short-lived grandchild (0.4s) in the SAME process group and exits immediately!
        parent_code = (
            "import subprocess, sys\n"
            f"subprocess.Popen([sys.executable, '-B', '-c', 'import pathlib, time; time.sleep(0.4); pathlib.Path({str(marker)!r}).write_text(\"done\")'], "
            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        )
        res = runner.run([sys.executable, "-B", "-c", parent_code], cwd=self.proj, timeout_seconds=5)
        # Runner must NOT return while the grandchild in the same process group is still alive!
        # Either the grandchild finished before return OR was terminated so it cannot write later.
        existed_at_return = marker.exists()
        time.sleep(0.6)
        self.assertEqual(
            marker.exists(),
            existed_at_return,
            "Grandchild continued writing AFTER ProcessRunner.run() returned!",
        )

        # Callback exception in on_start MUST terminate child process group in finally!
        orphan_marker = self.proj / "orphan.txt"
        child_code = (
            f"import pathlib, time; time.sleep(0.3); pathlib.Path({str(orphan_marker)!r}).write_text('leaked')"
        )

        def _bad_cb(_pid: int) -> None:
            raise RuntimeError("on_start failed")

        with self.assertRaises(RuntimeError):
            runner.run(
                [sys.executable, "-B", "-c", child_code],
                cwd=self.proj,
                timeout_seconds=5,
                on_start=_bad_cb,
            )
        time.sleep(0.5)
        self.assertFalse(orphan_marker.exists(), "Child survived after on_start exception!")

    def test_p3_01_sqlite_lock_contention_raises_operational_error_not_rollback_error(self) -> None:
        store = StateStore(self.paths.db_file)
        blocker = sqlite3.connect(str(self.paths.db_file), isolation_level=None)
        orig_connect = store._connect
        try:
            blocker.execute("BEGIN EXCLUSIVE;")
            connections = []

            def connect(*, deadline=None, busy_timeout_ms=None):
                conn = sqlite3.connect(str(self.paths.db_file), isolation_level=None)
                connections.append(conn)
                return conn

            store._connect = connect  # type: ignore[method-assign]
            try:
                with patch("oksoko.store.SQLITE_ACQUIRE_BUDGET_MS", 120), \
                        patch("oksoko.store.SQLITE_RETRY_BACKOFF_BASE_S", 0.005), \
                        patch("oksoko.store.SQLITE_RETRY_BACKOFF_MAX_S", 0.01):
                    with self.assertRaises(sqlite3.OperationalError) as ctx:
                        store.append_event("test.lock", "tester", {})
                self.assertNotIn("no transaction is active", str(ctx.exception))
                self.assertGreaterEqual(len(connections), 1)
                for conn in connections:
                    with self.assertRaises(sqlite3.ProgrammingError):
                        conn.execute("SELECT 1")
            finally:
                store._connect = orig_connect  # type: ignore[method-assign]
        finally:
            blocker.execute("ROLLBACK;")
            blocker.close()


if __name__ == "__main__":
    unittest.main()
