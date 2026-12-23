"""Offline owner termination observations and recovery invariants."""

import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from oksoko.attempt_spool import prepare_attempt_spool
from oksoko.models import Mode, PermissionScope, Role, TaskStatus, parse_iso
from oksoko.observability import EVENT_CATALOG
from oksoko.owner_diagnostics import validate_owner_termination_diagnostic
from oksoko.platform import get_platform
from oksoko.store import FencingTokenError, StateStore


EVENT = "recovery.owner_termination_diagnostic"
STAMP = "2026-12-17T08:00:00Z"


class OwnerDiagnosticsTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = StateStore(self.root / "state.db")
        self.path = self.root / "project"
        self.path.mkdir(mode=0o700)
        self.project = self.store.register_project(self.path, allowed_providers=["primary", "other"]).project_id
        self.start_id = self.enterContext(patch.object(get_platform(), "process_start_id", return_value="boot:123"))

    def acquire(self, **kwargs):
        return self.store.create_director_session(
            self.project, "primary", kwargs.pop("mode", Mode.SOLO), pid=12345, **kwargs,
        )

    def running(self, session, *, parent=None):
        task, _ = self.store.create_task(
            project_id=self.project, session_id=session.session_id, director_provider="primary",
            assigned_provider=session.provider, role=session.role, mode=session.mode,
            permission_scope=session.permission_scope, description="Offline fixture", working_dir=str(self.path),
            parent_task_id=parent,
        )
        self.store.transition_task(
            task.task_id, TaskStatus.RUNNING, expected_fencing_token=session.fencing_token,
            expected_session_id=session.parent_session_id if session.role == Role.WORKER else session.session_id,
        )
        return task.task_id

    def reclaim(self, alive=False):
        result, = self.store.reconcile_stale_leases(pid_alive_fn=lambda _: alive, project_id=self.project)
        return result

    def diagnostic(self, task_id):
        record, = self.store.get_task_owner_diagnostics(task_id)
        self.assertTrue(validate_owner_termination_diagnostic(record))
        self.assertEqual(record["task_id"], task_id)
        self.assertEqual(record["project_id"], self.project)
        self.assertIsNotNone(parse_iso(record["detected_at"]))
        return record

    def test_explicit_normal_release_covers_finished_task_and_is_idempotent(self):
        self.assertIn(EVENT, EVENT_CATALOG)
        with self.store.transaction() as tx:
            self.assertEqual(tx.execute("PRAGMA user_version").fetchone()[0], 9)
        session = self.acquire()
        task_id = self.running(session)
        attempt = self.store.record_attempt_start(task_id, session.session_id, "primary", 1, None)
        with self.store.transaction() as tx:
            tx.execute("UPDATE attempts SET launch_authorized = 1, launch_acknowledged = 1 WHERE attempt_id = ?",
                       (attempt,))
        self.store.record_attempt_finish(attempt, status="succeeded", completion_verified=True)
        self.store.transition_task(task_id, TaskStatus.SUCCEEDED, expected_session_id=session.session_id,
                                   expected_fencing_token=session.fencing_token)
        for _ in range(2):
            self.store.release_session(session.session_id, exit_evidence={"type": "normal_release"})
        record = self.diagnostic(task_id)
        self.assertEqual(record["liveness_reason"], "normal_release")
        self.assertEqual(record["owner_exit_evidence_type"], "normal_release")
        self.assertEqual(record["owner_exit_cause"], "unknown")
        self.assertIsNone(record["adapter_receipt"])
        self.assertEqual(self.store.get_task(task_id).status, TaskStatus.SUCCEEDED)

    def test_ordinary_release_adds_only_session_closed(self):
        session = self.acquire()
        before = self.store.list_events(limit=1)[0]["event_id"]
        self.store.release_session(session.session_id)
        self.assertEqual([e["event_type"] for e in self.store.list_events(after_id=before)], ["session.closed"])

    def test_explicit_observations_distinguish_exit_codes_and_signals(self):
        for field, value, cause in (("exit_code", 0, "exit_code:0"), ("exit_code", 137, "exit_code:137"),
                                    ("signal", 15, "signal:15"), ("returncode", -9, "signal:9")):
            with self.subTest(field=field, value=value):
                session = self.acquire()
                task_id = self.running(session)
                evidence = {"type": "observed_supervisor_exit", field: value}
                self.store.release_session(session.session_id, exit_evidence=evidence)
                record = self.diagnostic(task_id)
                self.assertEqual(record["owner_exit_cause"], cause)
                self.assertEqual(record["owner_exit_evidence_type"], "observed_supervisor_exit")

    def test_dead_owner_history_survives_rebinding_and_lease_reuse(self):
        session = self.acquire()
        task_id = self.running(session)
        with self.store.transaction() as tx:
            tx.execute("UPDATE leases SET heartbeat_at = ?", (STAMP,))
        self.assertEqual(self.reclaim()["orphaned_tasks"], [task_id])
        before = self.diagnostic(task_id)
        self.assertEqual(before["session_id"], session.session_id)
        self.assertEqual(before["launch_context"], {"mode": "solo", "role": "director", "provider": "primary"})
        self.assertEqual(before["owner_pid"], 12345)
        self.assertEqual(before["owner_start_id"], "boot:123")
        self.assertEqual(before["last_confirmed_heartbeat_at"], STAMP)
        self.assertEqual(before["liveness_reason"], "owner_process_dead")
        self.assertEqual(before["owner_exit_cause"], "unknown")
        self.assertEqual(before["owner_exit_evidence_type"], "none")
        self.assertIsNone(before["adapter_receipt"])
        replacement = self.store.create_director_session(self.project, "other", Mode.SOLO, pid=54321)
        with self.assertRaises(FencingTokenError):
            self.store.verify_director_lease(self.project, session.session_id, session.fencing_token)
        self.store.transition_task(task_id, TaskStatus.RUNNING, session_id=replacement.session_id,
                                   expected_session_id=replacement.session_id,
                                   expected_fencing_token=replacement.fencing_token, assigned_provider="other")
        self.reclaim()
        reader = StateStore.live_read(self.store.db_path)
        newest, oldest = reader.get_task_owner_diagnostics(task_id)
        self.assertEqual(oldest, before)
        self.assertEqual(newest["owner_pid"], 54321)
        self.assertEqual(reader.get_task_owner_diagnostics(task_id, limit=1), [newest])
        self.assertEqual(reader.get_task_owner_diagnostics("unrelated"), [])
        with self.assertRaises(ValueError):
            reader.get_task_owner_diagnostics(None)

    def test_reused_pid_preserves_original_identity_without_inferring_exit(self):
        task_id = self.running(self.acquire())
        self.start_id.return_value = "boot:999"
        self.reclaim(alive=True)
        record = self.diagnostic(task_id)
        self.assertEqual(record["liveness_reason"], "owner_pid_reused_or_rebooted")
        self.assertEqual(record["owner_start_id"], "boot:123")
        self.assertEqual(record["owner_exit_cause"], "unknown")
        self.assertEqual(record["owner_exit_evidence_type"], "pid_reused")

    def test_missing_pid_without_tasks_records_session_only(self):
        session = self.acquire()
        with self.store.transaction() as tx:
            for table in ("leases", "sessions"):
                tx.execute(f"UPDATE {table} SET owner_pid = NULL, pid = NULL, owner_start_id = NULL")
        self.reclaim()
        event, = self.store.list_events(event_type=EVENT)
        self.assertEqual(event["session_id"], session.session_id)
        self.assertIsNone(event["task_id"])
        self.assertIsNone(event["payload"]["owner_pid"])
        self.assertEqual(event["payload"]["liveness_reason"], "missing_owner_pid")
        self.assertEqual(event["payload"]["owner_exit_cause"], "unknown")

    def test_inline_reclaim_links_director_and_worker_tasks(self):
        session = self.acquire(mode=Mode.TEAM)
        parent = self.running(session)
        worker = self.store.create_worker_session(self.project, session.session_id, session.fencing_token,
                                                  "other", parent_task_id=parent)
        child = self.running(worker, parent=parent)
        self.acquire(pid_alive_fn=lambda _: False)
        for task_id in (parent, child):
            record = self.diagnostic(task_id)
            self.assertEqual(record["session_id"], session.session_id)
            self.assertEqual(record["launch_context"]["provider"], "primary")

    def test_shared_reader_uses_its_own_heartbeat_and_leaves_sibling_live(self):
        member = self.store.acquire_shared_read_session(self.project, "primary", Mode.SOLO, pid=12345)
        task_id = self.running(member)
        other = self.store.acquire_shared_read_session(self.project, "other", Mode.SOLO, pid=54321,
                                                       pid_alive_fn=lambda _: True)
        with self.store.transaction() as tx:
            tx.execute("UPDATE sessions SET updated_at = ? WHERE session_id = ?", (STAMP, member.session_id))
        self.store.reconcile_stale_leases(pid_alive_fn=lambda pid: pid == 54321)
        record = self.diagnostic(task_id)
        self.assertEqual(record["last_confirmed_heartbeat_at"], STAMP)
        self.assertEqual(record["session_id"], member.session_id)
        self.store.verify_director_lease(self.project, other.session_id, other.fencing_token)

    def test_ambiguous_write_still_requires_review(self):
        session = self.acquire(permission_scope=PermissionScope.WORKSPACE_WRITE)
        task_id = self.running(session)
        attempt = self.store.record_attempt_start(task_id, session.session_id, "primary", 1, None)
        with self.store.transaction() as tx:
            tx.execute("UPDATE attempts SET launch_authorized = 1 WHERE attempt_id = ?", (attempt,))
        self.reclaim()
        self.assertEqual(self.store.get_task(task_id).status, TaskStatus.NEEDS_REVIEW)
        self.assertTrue(self.store.has_uncertain_launch(task_id))
        self.assertIsNone(self.diagnostic(task_id)["adapter_receipt"])

    def test_worker_release_uses_its_director_heartbeat(self):
        for shared in (False, True):
            with self.subTest(shared=shared):
                acquire = self.store.acquire_shared_read_session if shared else self.store.create_director_session
                director = acquire(self.project, "primary", Mode.TEAM)
                worker = self.store.create_worker_session(self.project, director.session_id, director.fencing_token,
                                                          "other")
                task_id = self.running(worker)
                with self.store.transaction() as tx:
                    if shared:
                        tx.execute("UPDATE sessions SET updated_at = ? WHERE session_id = ?",
                                   (STAMP, director.session_id))
                    else:
                        tx.execute("UPDATE leases SET heartbeat_at = ?", (STAMP,))
                self.store.release_session(worker.session_id, exit_evidence={"type": "normal_release"})
                record = self.diagnostic(task_id)
                self.assertEqual(record["last_confirmed_heartbeat_at"], STAMP)
                self.assertEqual(record["launch_context"]["role"], "worker")
                self.store.release_session(director.session_id)

    def test_diagnostic_and_reclaim_roll_back_together(self):
        session = self.acquire()
        task_id = self.running(session)
        append = self.store.append_event

        def fail_after_diagnostic(event_type, *args, **kwargs):
            if event_type == "recovery.stale_lease_reconciled":
                raise RuntimeError("journal unavailable")
            return append(event_type, *args, **kwargs)

        with patch.object(self.store, "append_event", side_effect=fail_after_diagnostic):
            with self.assertRaisesRegex(RuntimeError, "journal unavailable"):
                self.reclaim()
        self.assertEqual(self.store.get_task_owner_diagnostics(task_id), [])
        self.assertEqual(self.store.get_task(task_id).status, TaskStatus.RUNNING)
        self.store.verify_director_lease(self.project, session.session_id, session.fencing_token)

    @skipUnless(os.name == "posix", "Private POSIX spool fixture")
    def test_successful_adapter_receipt_never_explains_supervisor_exit(self):
        session = self.acquire(permission_scope=PermissionScope.WORKSPACE_WRITE)
        task_id = self.running(session)
        other = self.running(session)
        attempt = self.store.record_attempt_start(task_id, session.session_id, "primary", 1, None)
        with self.store.transaction() as tx:
            tx.execute("UPDATE attempts SET launch_authorized = 1, process_start_id = 'child:10'")
        spool = prepare_attempt_spool(self.root, attempt, task_id, session.fencing_token)
        output = b"Recovered result api_key=fixture-private-value"
        raw = json.dumps({
            "attempt_id": attempt, "task_id": task_id, "fencing_token": session.fencing_token,
            "process_start_id": "child:10", "returncode": 0, "finished_at": STAMP,
            "stdout_sha256": hashlib.sha256(output).hexdigest(), "stderr_sha256": hashlib.sha256(b"").hexdigest(),
        }).encode()
        for name, data in (("stdout.log", output), ("stderr.log", b""), ("exit.json", raw)):
            path = spool.spool_dir / name
            path.write_bytes(data)
            path.chmod(0o600)
        self.reclaim()
        record = self.diagnostic(task_id)
        self.assertEqual(record["adapter_receipt"], {
            "attempt_id": attempt, "returncode": 0, "receipt_sha256": hashlib.sha256(raw).hexdigest(),
            "finished_at": STAMP,
        })
        self.assertEqual(record["owner_exit_cause"], "unknown")
        self.assertEqual(record["owner_exit_evidence_type"], "none")
        self.assertIsNone(self.diagnostic(other)["adapter_receipt"])
        self.assertNotIn("Recovered result", json.dumps(record))
        task = self.store.get_task(task_id)
        self.assertEqual(task.status, TaskStatus.NEEDS_REVIEW)
        self.assertIn("Recovered result", task.result_summary)
        self.assertNotIn("fixture-private-value", task.result_summary)

    def test_persisted_event_is_bounded_and_invalid_evidence_cannot_inject_a_cause(self):
        session = self.acquire()
        task_id = self.running(session)
        secret = "api_key=fixture-private-value"
        with self.store.transaction() as tx:
            tx.execute("UPDATE sessions SET provider = ?", (secret,))
            tx.execute("UPDATE leases SET owner_start_id = ?, heartbeat_at = ?", ("x" * 20000, secret))
        self.store.release_session(session.session_id, exit_evidence={
            "type": "observed_supervisor_exit", "signal": True, "cause": secret, "environment": "y" * 20000,
        })
        record = self.diagnostic(task_id)
        self.assertEqual(record["owner_exit_cause"], "unknown")
        self.assertEqual(record["launch_context"]["provider"], "[REDACTED]")
        self.assertLessEqual(len(record["owner_start_id"]), 128)
        self.assertIsNone(record["last_confirmed_heartbeat_at"])
        with self.store.transaction() as tx:
            raw, = tx.execute("SELECT payload_json FROM events WHERE event_type = ?", (EVENT,)).fetchone()
        self.assertLess(len(raw), 2048)
        self.assertNotIn("fixture-private-value", raw)
        self.assertNotIn("environment", raw)

    def test_reader_rejects_contradictory_or_mislinked_records(self):
        task_id = self.running(self.acquire())
        self.reclaim()
        record = self.diagnostic(task_id)
        for change in ({"owner_exit_cause": "signal:9"}, {"owner_pid": True}, {"extra": "raw output"},
                       {"launch_context": {**record["launch_context"], "argv": "private"}},
                       {"adapter_receipt": {"returncode": 0}}):
            self.assertFalse(validate_owner_termination_diagnostic({**record, **change}))
        with self.store.transaction() as tx:
            tx.execute("UPDATE events SET session_id = 'another-session' WHERE event_type = ?", (EVENT,))
        self.assertEqual(self.store.get_task_owner_diagnostics(task_id), [])

    def test_engine_get_task_status_surfaces_owner_diagnostics(self):
        from oksoko.adapters.fake import FakeAdapter
        from oksoko.adapters.registry import AdapterRegistry
        from oksoko.config import GlobalConfig, resolve_paths
        from oksoko.core import OksokoEngine

        project_dir = self.root / "engine-project"
        project_dir.mkdir(mode=0o700)
        engine = OksokoEngine(
            paths=resolve_paths(self.root / "engine-state"),
            config=GlobalConfig(allowed_providers=["fixture"]),
            registry=AdapterRegistry([FakeAdapter("fixture")]),
        )
        project = engine.init_project(project_dir, allowed_providers=["fixture"])
        session = engine.store.create_director_session(project.project_id, "fixture", Mode.SOLO, pid=999999)
        task, _ = engine.store.create_task(
            project_id=project.project_id, session_id=session.session_id,
            director_provider="fixture", assigned_provider="fixture", role=Role.DIRECTOR,
            mode=Mode.SOLO, permission_scope=PermissionScope.READ_ONLY,
            description="Engine lookup", working_dir=str(project_dir),
            idempotency_key="engine-owner-diag",
        )
        engine.store.transition_task(
            task.task_id, TaskStatus.RUNNING, expected_fencing_token=session.fencing_token,
            expected_session_id=session.session_id,
        )
        engine.store.reconcile_stale_leases(
            project_id=project.project_id, pid_alive_fn=lambda pid: False,
        )
        status = engine.get_task_status(project_dir, None, task_id=task.task_id)
        diagnostics = status["task"]["owner_diagnostics"]
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(diagnostics[0]["liveness_reason"], "owner_process_dead")
        self.assertEqual(diagnostics[0]["owner_exit_cause"], "unknown")
        self.assertEqual(diagnostics[0]["owner_exit_evidence_type"], "none")
