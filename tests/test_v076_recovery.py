"""Offline coverage for fenced heartbeat recovery through the resume queue."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from threading import Barrier, Event, Lock
from unittest import TestCase, skipUnless
from unittest.mock import patch

import test_rc5_stabilization as fixtures
from oksoko.adapters.codex import CodexAdapter, CodexTurnEvidence
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.attempt_spool import prepare_attempt_spool
from oksoko.heartbeat_recovery import HeartbeatInterruption, HeartbeatLoss, clean_checkout_signature
from oksoko.models import Mode, PermissionScope, Role, TaskStatus
from oksoko.platform import get_platform
from oksoko.runner import ProcessProgress, capture_process_evidence
from oksoko.store import SCHEMA_VERSION, FencingTokenError, LeaseConflictError, StateStore, TaskAdmissionError


@skipUnless(os.name == "posix", "POSIX gate exit receipts")
class HeartbeatRecoveryTests(TestCase):
    def setUp(self):
        fixtures.RC5StabilizationTests.setUp(self)
        # Match the registered project root even when macOS TMPDIR uses /var -> /private/var.
        self.repo = self.repo.resolve(strict=True)

    git = fixtures.RC5StabilizationTests.git
    engine = fixtures.RC5StabilizationTests.engine
    run_task = fixtures.RC5StabilizationTests.run_task

    def _exhaust_heartbeat_after_ack(self, engine, key, *, ready=None):
        store = engine.store
        project = engine.require_project(self.repo)
        renew = store.renew_execution_lease

        def locked(session_id):
            task = store.find_task_by_idempotency_key(project.project_id, key)
            attempts = store.list_attempts(task.task_id) if task else []
            if attempts and attempts[-1]["launch_acknowledged"] and (ready is None or ready.is_set()):
                raise sqlite3.OperationalError("database is locked")
            renew(session_id)

        return patch.object(store, "renew_execution_lease", side_effect=locked)

    def _interrupt(self, engine, key, *, ready=None, **task_options):
        with (
            patch("oksoko.core.LEASE_HEARTBEAT_SECONDS", 0.02),
            patch("oksoko.core.random.uniform", return_value=0.05),
            self._exhaust_heartbeat_after_ack(engine, key, ready=ready),
            self.assertRaisesRegex(FencingTokenError, "Lost execution heartbeat"),
        ):
            self.run_task(engine, idempotency_key=key, timeout_seconds=2, **task_options)
        return engine.store.find_task_by_idempotency_key(engine.require_project(self.repo).project_id, key)

    def test_stopped_read_only_attempt_resumes_once_after_restart(self):
        engine = self.engine(FakeAdapter("d", script=[FakeScriptStep(sleep_seconds=30)]))
        task = self._interrupt(engine, "read")
        self.assertEqual(task.status, TaskStatus.PENDING)
        interrupted, = engine.store.list_attempts(task.task_id)
        self.assertEqual(interrupted["status"], "interrupted")
        self.assertTrue(interrupted["exit_receipt_sha256"])
        original = engine.store.get_session(task.session_id)

        adapter = FakeAdapter("d", script=[FakeScriptStep(stdout="Recovered result")])
        restarted = self.engine(adapter, register=False)
        outcome, = restarted.resume_project(self.repo, task_id=task.task_id)
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(outcome.final_output, "Recovered result")
        self.assertGreater(outcome.session.fencing_token, original.fencing_token)
        self.assertEqual(restarted.resume_project(self.repo, task_id=task.task_id), [])
        self.assertEqual(len(adapter.calls), 1)
        with self.assertRaises(FencingTokenError):
            restarted.store.record_attempt_finish(interrupted["attempt_id"], status="succeeded")

    def _stopped_attempt(self, engine, *, scope=PermissionScope.READ_ONLY, idempotent=False, effects=False,
                         acknowledged=True, exit_code=143, dirty=False, live=False, reason=None,
                         committed_completion=False, result_output=None):
        store = engine.store
        project = engine.require_project(self.repo)
        session = store.create_director_session(project.project_id, "d", Mode.SOLO, permission_scope=scope)
        task, _ = store.create_task(
            project_id=project.project_id, session_id=session.session_id, director_provider="d", assigned_provider="d",
            role=Role.DIRECTOR, mode=Mode.SOLO, description="Inspect fixture", working_dir=str(self.repo),
            permission_scope=scope, idempotent=idempotent, has_external_side_effects=effects, timeout_seconds=2,
            execution_spec={
                "version": 1, "working_dir": str(self.repo), "working_subdir": None, "subtasks": [], "model": None,
                "effort": None, "allow_paid_api_fallback": False, "idempotent": idempotent,
                "has_external_side_effects": effects,
            },
        )
        store.transition_task(task.task_id, TaskStatus.RUNNING, expected_session_id=session.session_id,
                              expected_fencing_token=session.fencing_token)
        pgid = 2_000_000_001
        attempt_id = store.record_attempt_start(task.task_id, session.session_id, "d", 1, pgid)
        signature = clean_checkout_signature(self.repo)
        self.assertIsNotNone(signature)
        with store.transaction() as tx:
            tx.execute("""UPDATE attempts SET launch_authorized = 1, launch_acknowledged = ?, process_start_id = ?
                          WHERE attempt_id = ?""", (acknowledged, "fixture:100", attempt_id))
        if exit_code is not None:
            spool = prepare_attempt_spool(store.db_path.parent, attempt_id, task.task_id, session.fencing_token)
            for name, data in (("stdout.log", b"fixture output"), ("stderr.log", b"")):
                path = spool.spool_dir / name
                path.write_bytes(data)
                path.chmod(0o600)
            receipt = spool.spool_dir / "exit.json"
            receipt.write_text(json.dumps({
                "attempt_id": attempt_id, "task_id": task.task_id, "fencing_token": session.fencing_token,
                "process_start_id": "fixture:100", "pgid": pgid, "returncode": exit_code,
                "stdout_sha256": hashlib.sha256(b"fixture output").hexdigest(),
                "stderr_sha256": hashlib.sha256(b"").hexdigest(),
            }), encoding="utf-8")
            receipt.chmod(0o600)
        if committed_completion:
            store.record_attempt_finish(attempt_id, status="succeeded", completion_verified=True,
                                        output_summary="Verified answer")
        if dirty:
            (self.repo / "ignored.bin").write_bytes(b"left behind")
            self.addCleanup((self.repo / "ignored.bin").unlink, missing_ok=True)
        loss = HeartbeatInterruption(attempt_id, reason or HeartbeatLoss.CONTENTION_EXHAUSTED, signature, True,
                                     result_output)
        if live:
            with (
                patch.object(get_platform(), "is_process_group_alive", side_effect=lambda group: group == pgid),
                self.assertRaises(LeaseConflictError),
            ):
                store.release_session(session.session_id, "failed", heartbeat=loss)
        else:
            store.release_session(session.session_id, "failed", heartbeat=loss)
        return store.get_task(task.task_id), session, attempt_id

    def test_only_explicitly_idempotent_clean_write_can_retry(self):
        engine = self.engine(FakeAdapter("d", script=[FakeScriptStep(write_file=("generated.txt", "retry output"))]))
        task, _, _ = self._stopped_attempt(engine, scope=PermissionScope.WORKSPACE_WRITE, idempotent=True)
        self.assertEqual(task.status, TaskStatus.PENDING)
        outcome, = engine.resume_project(self.repo, task_id=task.task_id)
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual((self.repo / "generated.txt").read_text(), "retry output")

    def test_unproven_or_unsafe_attempts_stay_closed(self):
        for options in (
            {"scope": PermissionScope.WORKSPACE_WRITE}, {"effects": True}, {"acknowledged": False},
            {"exit_code": None}, {"exit_code": 0}, {"dirty": True}, {"reason": HeartbeatLoss.FENCE_LOST},
        ):
            with self.subTest(options=options):
                adapter = FakeAdapter("d")
                engine = self.engine(adapter)
                task, _, attempt_id = self._stopped_attempt(engine, **options)
                self.assertEqual(task.status, TaskStatus.NEEDS_REVIEW)
                self.assertFalse(engine.store.has_heartbeat_retry(task.task_id))
                self.assertEqual(engine.resume_project(self.repo, task_id=task.task_id), [])
                self.assertEqual(adapter.calls, [])
                if options.get("exit_code") == 0:
                    self.assertEqual(task.result_summary, "fixture output")
                    self.assertEqual(engine.store.list_attempts(task.task_id)[0]["attempt_id"], attempt_id)

    def test_live_group_prevents_recovery(self):
        adapter = FakeAdapter("d")
        engine = self.engine(adapter)
        task, _, _ = self._stopped_attempt(engine, live=True)
        self.assertEqual(task.status, TaskStatus.RUNNING)
        self.assertEqual(engine.resume_project(self.repo, task_id=task.task_id), [])
        self.assertEqual(adapter.calls, [])

    def test_verified_completion_wins_over_retry(self):
        adapter = FakeAdapter("d")
        engine = self.engine(adapter)
        task, _, _ = self._stopped_attempt(engine, exit_code=0, committed_completion=True)
        self.assertEqual(task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(task.result_summary, "Verified answer")
        self.assertFalse(engine.store.has_heartbeat_retry(task.task_id))
        self.assertEqual(engine.resume_project(self.repo, task_id=task.task_id), [])
        self.assertEqual(adapter.calls, [])

    def test_completed_codex_turn_survives_heartbeat_stop_during_cli_shutdown(self):
        answer = "The provider finished the task."
        transcript = "\n".join(json.dumps(event) for event in (
            {"type": "thread.started", "thread_id": "fixture-thread"},
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
            {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}},
        ))

        adapter = FakeAdapter("d")
        engine = self.engine(adapter)

        def build_command(request):
            adapter.calls.append(request)
            return [sys.executable, "-c", f"import time; print({transcript!r}, flush=True); time.sleep(30)"]

        completed = Event()
        feed = CodexTurnEvidence.feed

        def observe(evidence, line):
            progress = feed(evidence, line)
            if progress == ProcessProgress.TURN_COMPLETED:
                completed.set()
            return progress

        with (
            patch.object(adapter, "build_command", build_command),
            patch.object(adapter, "stdout_observer", CodexTurnEvidence),
            patch.object(adapter, "parse_output", lambda proc: CodexAdapter.parse_output(adapter, proc)),
            patch.object(CodexTurnEvidence, "feed", observe),
            capture_process_evidence() as processes,
        ):
            task = self._interrupt(engine, "disconnected-after-completion", ready=completed)
        self.assertTrue(completed.is_set())
        process, = processes
        self.assertTrue(process.canceled)
        self.assertEqual(process.returncode, 143)
        self.assertEqual(process.stdout_validation, (True, None))
        self.assertEqual(task.status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(task.result_summary, answer)
        self.assertFalse(engine.store.has_heartbeat_retry(task.task_id))
        attempt, = engine.store.list_attempts(task.task_id)
        self.assertEqual(attempt["status"], "recovered")
        self.assertEqual(attempt["output_summary"], answer)
        self.assertTrue(attempt["exit_receipt_sha256"])
        self.assertIn("exit=143", attempt["error_message"])
        restarted = self.engine(adapter, register=False)
        self.assertEqual(restarted.resume_project(self.repo, task_id=task.task_id), [])
        self.assertEqual(len(adapter.calls), 1)

    def test_live_result_is_saved_even_without_verified_spool(self):
        engine = self.engine(FakeAdapter("d"))
        task, _, _ = self._stopped_attempt(engine, exit_code=None, result_output="Retain this result")
        self.assertEqual((task.status, task.result_summary), (TaskStatus.NEEDS_REVIEW, "Retain this result"))
        attempt, = engine.store.list_attempts(task.task_id)
        self.assertEqual(attempt["recovered_output"], "Retain this result")
        self.assertIsNone(attempt["exit_receipt_sha256"])

    def test_terminal_result_without_an_answer_still_blocks_retry(self):
        engine = self.engine(FakeAdapter("d"))
        task, _, _ = self._stopped_attempt(engine, result_output="")
        self.assertEqual(task.status, TaskStatus.NEEDS_REVIEW)
        self.assertFalse(engine.store.has_heartbeat_retry(task.task_id))

    def test_schema_7_upgrade_preserves_rows_and_blocks_already_open_legacy_executor(self):
        engine = self.engine(FakeAdapter("d"))
        task, _, interrupted_id = self._stopped_attempt(engine, scope=PermissionScope.WORKSPACE_WRITE,
                                                        idempotent=True)
        store = engine.store
        session = store.create_director_session(task.project_id, "d", Mode.SOLO, permission_scope=task.permission_scope)
        insert_attempt = """INSERT INTO attempts (attempt_id, task_id, session_id, provider, attempt_number,
                                                  status, started_at) VALUES (?, ?, ?, 'd', 2, 'running', ?)"""
        with closing(sqlite3.connect(store.db_path, isolation_level=None)) as legacy:
            legacy.execute("DROP TRIGGER heartbeat_retry_rebind_requires_claim")
            legacy.execute("DROP TRIGGER heartbeat_retry_attempt_requires_claim")
            legacy.execute("DROP TRIGGER heartbeat_retry_launch_requires_claim")
            legacy.execute("PRAGMA user_version = 7")
            legacy.execute(insert_attempt, ("legacy-prepared", task.task_id, session.session_id, task.created_at))
            retry_row = legacy.execute("SELECT * FROM heartbeat_retries WHERE task_id = ?", (task.task_id,)).fetchone()
            original = legacy.execute("SELECT * FROM attempts WHERE attempt_id = ?", (interrupted_id,)).fetchone()

            self.assertEqual(StateStore.live_read(store.db_path).get_task(task.task_id), task)
            self.assertEqual(legacy.execute("PRAGMA user_version").fetchone(), (7,))
            upgraded = StateStore(store.db_path)
            self.assertEqual(legacy.execute("PRAGMA user_version").fetchone(), (SCHEMA_VERSION,))
            self.assertEqual(upgraded.get_task(task.task_id), task)
            self.assertEqual(legacy.execute("SELECT * FROM heartbeat_retries").fetchone(), retry_row)
            self.assertEqual(legacy.execute("SELECT * FROM attempts WHERE attempt_id = ?", (interrupted_id,)).fetchone(),
                             original)
            self.assertEqual(legacy.execute("PRAGMA foreign_key_check").fetchall(), [])

            # Emulate the old rebind and grant SQL on a connection already open at migration time.
            with self.assertRaisesRegex(sqlite3.IntegrityError, "Heartbeat retry rebind requires a session claim"):
                legacy.execute("UPDATE tasks SET session_id = ?, status = 'running' WHERE task_id = ?",
                               (session.session_id, task.task_id))
            with self.assertRaisesRegex(sqlite3.IntegrityError, "Heartbeat retry requires an unused session claim"):
                legacy.execute(insert_attempt, ("legacy-second", task.task_id, session.session_id, task.created_at))
            with self.assertRaisesRegex(sqlite3.IntegrityError, "Heartbeat retry launch requires an unused session claim"):
                legacy.execute("UPDATE attempts SET launch_authorized = 1 WHERE attempt_id = 'legacy-prepared'")
            authorization = legacy.execute("SELECT launch_authorized FROM attempts WHERE attempt_id = ?",
                                           ("legacy-prepared",)).fetchone()
            self.assertEqual(authorization, (0,))
            self.assertEqual(upgraded.get_task(task.task_id), task)

    def _claim_write_retry(self, engine):
        task, _, _ = self._stopped_attempt(engine, scope=PermissionScope.WORKSPACE_WRITE, idempotent=True)
        store = engine.store
        session = store.create_director_session(task.project_id, "d", Mode.SOLO, permission_scope=task.permission_scope)
        store.transition_task(task.task_id, TaskStatus.PENDING, session_id=session.session_id,
                              expected_session_id=session.session_id, expected_fencing_token=session.fencing_token,
                              heartbeat_checkout_signature=clean_checkout_signature(self.repo))
        attempt = store.record_attempt_start(task.task_id, session.session_id, "d", 2, None)
        return task.task_id, attempt

    def test_bound_registration_lock_covers_committed_gate_release(self):
        engine = self.engine(FakeAdapter("d"))
        store = engine.store
        _, attempt = self._claim_write_retry(engine)
        gate = Lock()
        observed = []

        def launch():
            with closing(sqlite3.connect(store.db_path)) as reader:
                granted, acknowledged = reader.execute(
                    "SELECT launch_authorized, launch_acknowledged FROM attempts WHERE attempt_id = ?",
                    (attempt,),
                ).fetchone()
            observed.append((gate.locked(), granted, acknowledged))

        store.authorize_attempt_launch(attempt, launch, lambda *_: None, in_process=True,
                                       admission_lock=gate, hold_policy_through_launch=True)
        self.assertEqual(observed, [(True, 1, 0)])
        self.assertFalse(gate.locked())

    def test_write_retry_rechecks_checkout_after_waiting_for_admission_and_sqlite(self):
        for wait_for in ("admission", "writer"):
            with self.subTest(wait_for=wait_for):
                engine = self.engine(FakeAdapter("d"))
                store = engine.store
                task_id, attempt = self._claim_write_retry(engine)
                waiting = Event()
                launched = Event()
                gate = Lock()
                acquire = store._acquire_write_transaction

                @contextmanager
                def admission():
                    waiting.set()
                    with gate:
                        yield

                def writer_acquisition(timeout):
                    waiting.set()
                    return acquire(timeout)

                def authorize():
                    store.authorize_attempt_launch(
                        attempt, launched.set, lambda *_: None, in_process=True,
                        admission_lock=admission() if wait_for == "admission" else None,
                    )

                changed_file = self.repo / "ignored.bin"
                with ThreadPoolExecutor(max_workers=1) as pool, closing(sqlite3.connect(store.db_path)) as writer:
                    if wait_for == "writer":
                        writer.execute("BEGIN IMMEDIATE")
                    try:
                        with patch.object(store, "_acquire_write_transaction",
                                          side_effect=writer_acquisition if wait_for == "writer" else acquire):
                            with gate:
                                future = pool.submit(authorize)
                                self.assertTrue(waiting.wait(timeout=5))
                                changed_file.write_bytes(b"changed while waiting")
                            writer.rollback()
                            with self.assertRaisesRegex(TaskAdmissionError, "Checkout changed"):
                                future.result(timeout=10)
                    finally:
                        writer.rollback()
                        changed_file.unlink(missing_ok=True)
                self.assertFalse(launched.is_set())
                self.assertEqual(store.list_attempts(task_id)[-1]["launch_authorized"], 0)
                store.release_session(store.get_task(task_id).session_id)

    def test_write_retry_rechecks_checkout_after_pre_commit_validation(self):
        engine = self.engine(FakeAdapter("d"))
        task_id, attempt = self._claim_write_retry(engine)

        def mutate_checkout():
            (self.repo / "ignored.bin").write_bytes(b"changed during pre-commit validation")

        with self.assertRaisesRegex(TaskAdmissionError, "Checkout changed"):
            engine.store.authorize_attempt_launch(
                attempt, lambda: self.fail("Retry launched from a changed checkout"), lambda *_: None,
                in_process=True, pre_commit_check=mutate_checkout,
            )
        self.assertEqual(engine.store.list_attempts(task_id)[-1]["launch_authorized"], 0)

    def test_dirty_checkout_after_queue_and_cancel_are_never_dispatched(self):
        adapter = FakeAdapter("d")
        engine = self.engine(adapter)
        canceled, _, _ = self._stopped_attempt(engine)
        dirty, _, _ = self._stopped_attempt(engine)
        engine.cancel_task(canceled.task_id, project_path=self.repo)
        (self.repo / "new.txt").write_text("changed after interruption", encoding="utf-8")
        outcome, = engine.resume_project(self.repo)
        self.assertEqual(outcome.task.task_id, dirty.task_id)
        self.assertEqual(outcome.task.status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(engine.store.get_task(canceled.task_id).status, TaskStatus.CANCELED)
        self.assertEqual(adapter.calls, [])

    def test_concurrent_resumers_launch_only_once(self):
        first, second = FakeAdapter("d"), FakeAdapter("d")
        engine = self.engine(first)
        task, _, _ = self._stopped_attempt(engine)
        peer = self.engine(second, register=False)
        ready = Barrier(2)
        run, peer_run = engine.run_managed_task, peer.run_managed_task

        def synchronized(run_task, **kwargs):
            ready.wait(timeout=10)
            return run_task(**kwargs)

        with (
            patch.object(engine, "run_managed_task", side_effect=lambda **kw: synchronized(run, **kw)),
            patch.object(peer, "run_managed_task", side_effect=lambda **kw: synchronized(peer_run, **kw)),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            left = pool.submit(engine.resume_project, self.repo, task_id=task.task_id)
            right = pool.submit(peer.resume_project, self.repo, task_id=task.task_id)
            left.result(timeout=20)
            right.result(timeout=20)
        self.assertEqual(len(first.calls) + len(second.calls), 1)
        self.assertEqual(engine.store.get_task(task.task_id).status, TaskStatus.SUCCEEDED)

    def test_checkout_changed_during_adapter_preflight_cannot_pass_gate(self):
        def change_checkout(request, _):
            (request.working_dir / "ignored.bin").write_bytes(b"changed during preflight")
            return FakeScriptStep(write_file=("agent-output", "must never run"))

        engine = self.engine(FakeAdapter("d", dynamic_handler=change_checkout))
        task, _, _ = self._stopped_attempt(engine)
        outcome, = engine.resume_project(self.repo, task_id=task.task_id)
        self.assertEqual(outcome.task.status, TaskStatus.NEEDS_REVIEW)
        self.assertFalse((self.repo / "agent-output").exists())
        self.assertEqual(engine.store.list_attempts(task.task_id)[-1]["launch_authorized"], 0)

    def test_second_heartbeat_loss_spends_retry_across_restarts(self):
        engine = self.engine(FakeAdapter("d"))
        task, _, _ = self._stopped_attempt(engine)
        adapter = FakeAdapter("d", script=[FakeScriptStep(sleep_seconds=30)])
        restarted = self.engine(adapter, register=False)
        key = task.idempotency_key
        with (
            patch("oksoko.core.LEASE_HEARTBEAT_SECONDS", 0.02),
            patch("oksoko.core.random.uniform", return_value=0.05),
            self._exhaust_heartbeat_after_ack(restarted, key),
        ):
            outcome, = restarted.resume_project(self.repo, task_id=task.task_id)
        self.assertEqual(outcome.task.status, TaskStatus.NEEDS_REVIEW)
        replacement = FakeAdapter("d")
        final = self.engine(replacement, register=False)
        self.assertEqual(final.resume_project(self.repo, task_id=task.task_id), [])
        self.assertEqual(replacement.calls, [])
        self.assertEqual(len(final.store.list_attempts(task.task_id)), 2)

    def test_crash_after_claim_spends_retry_during_reconciliation(self):
        adapter = FakeAdapter("d")
        engine = self.engine(adapter)
        task, _, _ = self._stopped_attempt(engine)
        store = engine.store
        retry = store.create_director_session(task.project_id, "d", Mode.SOLO)
        claimed = store.transition_task(
            task.task_id, TaskStatus.PENDING, session_id=retry.session_id,
            expected_session_id=retry.session_id, expected_fencing_token=retry.fencing_token,
            heartbeat_checkout_signature=clean_checkout_signature(self.repo),
        )
        self.assertEqual(claimed.status, TaskStatus.RUNNING)
        restarted = self.engine(adapter, register=False)
        restarted.store.reconcile_stale_leases(pid_alive_fn=lambda _: False, project_id=task.project_id)
        self.assertEqual(restarted.store.get_task(task.task_id).status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(restarted.resume_project(self.repo, task_id=task.task_id), [])
        self.assertEqual(adapter.calls, [])
