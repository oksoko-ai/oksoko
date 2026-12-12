"""Defensive integration regressions with local Git, SQLite and fixture adapters."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest
from unittest.mock import patch

from oksoko.adapters.base import RunRequest
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.cli import main
from oksoko.core import PolicyViolationError, SubtaskSpec
from oksoko.git_utils import capture_worktree_deliverable, create_isolated_worktree
from oksoko.models import (
    AgentProfile,
    Availability,
    Mode,
    PermissionScope,
    QuotaSnapshot,
    Role,
    TaskStatus,
)
from oksoko.runner import build_sanitized_env
from oksoko.store import FencingTokenError, LeaseConflictError, StoreError, TaskCanceledError
import test_second_remediation as fixtures


class GeminiIntegrationTests(unittest.TestCase):
    setUp = fixtures.SecondRemediationTests.setUp
    git = fixtures.SecondRemediationTests.git
    engine = fixtures.SecondRemediationTests.engine

    def test_restore_owns_project_lease_through_restore_and_failure(self):
        engine = self.engine(FakeAdapter("d"), FakeAdapter("w", script=[FakeScriptStep(write_file=("result", "edit"))]))
        result = engine.run_managed_task(
            project_path=self.repo,
            prompt="fixture",
            director_provider="d",
            permission_scope=PermissionScope.WORKSPACE_WRITE,
            subtasks=[SubtaskSpec("write", "w", PermissionScope.WORKSPACE_WRITE)],
        )
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        task = result.worker_results[0]["task_id"]
        project = engine.require_project(self.repo)
        digest = engine.inspect_deliverable(self.repo, task)["manifest_sha256"]

        def blocked(_bundle, checkout_root, *, project_rel_path, sensitive_excludes, expected_manifest_sha256,
                    application):
            self.assertEqual(checkout_root, self.repo.resolve())
            self.assertEqual(project_rel_path, Path("."))
            self.assertEqual(sensitive_excludes, engine.config.sensitive_excludes)
            self.assertEqual(expected_manifest_sha256, digest)
            self.assertEqual(application.project_id, project.project_id)
            with self.assertRaises(LeaseConflictError):
                engine.store.create_director_session(project.project_id, "d", Mode.SOLO)
            with self.assertRaises(LeaseConflictError):
                engine.handover(self.repo, "d")
            raise OSError("injected restore failure")

        with patch("oksoko.core.restore_deliverable", side_effect=blocked):
            with self.assertRaises(OSError):
                engine.apply_deliverable(self.repo, task, confirm=True, expected_manifest_sha256=digest)
        lease = engine.store.get_lease(project.project_id)
        self.assertFalse(lease.active)
        self.assertEqual(engine.store.get_session(lease.session_id).status, "failed")

    def quota_pool(self):
        engine = self.engine(FakeAdapter("a"), FakeAdapter("b"))
        for name in ("a", "b"):
            engine.registry.register(
                FakeAdapter(name),
                profile=AgentProfile(name, name, "fixture", quota_pool="shared"),
            )
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        for name in ("a", "b"):
            engine.store.save_quota_snapshot(
                QuotaSnapshot(
                    name,
                    Availability.EXHAUSTED,
                    observed_at=past,
                    quota_pool="shared",
                    source="runtime_error_signal",
                )
            )
        return engine

    def test_recovery_preserves_a_newer_observation_during_probe(self):
        engine = self.quota_pool()
        original_probe = engine.registry.safe_probe_quota

        def refresh(name):
            if name == "b":
                engine.store.save_quota_snapshot(
                    QuotaSnapshot(
                        "b",
                        Availability.EXHAUSTED,
                        quota_pool="shared",
                        source="runtime_error_signal",
                    )
                )
            return original_probe(name)

        with patch.object(engine.registry, "safe_probe_quota", side_effect=refresh):
            with self.assertRaisesRegex(StoreError, "changed during"):
                engine.recover_quota("a", confirmed=True)
        for name in ("a", "b"):
            self.assertEqual(
                engine.store.get_quota_snapshot(name).availability,
                Availability.EXHAUSTED,
            )

    def test_immediate_confirmed_recovery_after_fresh_429_and_authoritative_hold_guard(self):
        flaky = FakeAdapter(
            "a",
            quota_snapshot=None,
            script=[
                FakeScriptStep(returncode=1, stderr="429 Too Many Requests"),
                FakeScriptStep(returncode=0, stdout="recovered"),
            ],
        )
        engine = self.engine(flaky)
        paused = engine.run_managed_task(
            project_path=self.repo, prompt="hit 429", director_provider="a"
        )
        self.assertEqual(paused.task.status, TaskStatus.PAUSED_QUOTA)
        # Operator confirms recovery immediately even though synthetic reset_at is 15m in the future.
        rec = engine.recover_quota("a", confirmed=True, reason="operator verified reset")
        self.assertEqual(rec["recovered_members"], ["a"])
        self.assertEqual(engine.store.get_quota_snapshot("a").availability, Availability.UNKNOWN)
        resumed = engine.resume_project(self.repo, force=True)
        self.assertEqual(resumed[0].task.status, TaskStatus.SUCCEEDED)

        # Stored authoritative telemetry hold cannot be wiped if live probe transiently returns UNKNOWN.
        engine.store.save_quota_snapshot(
            QuotaSnapshot(
                "a",
                Availability.EXHAUSTED,
                source="codex_app_server:account/rateLimits/read",
                ordinary_usage_allowed=False,
            )
        )
        with self.assertRaisesRegex(StoreError, "authoritative exhaustion hold"):
            engine.recover_quota("a", confirmed=True)

    def test_pool_writes_and_event_are_atomic(self):
        engine = self.quota_pool()
        with patch.object(engine.store, "append_event", side_effect=OSError("fixture")):
            with self.assertRaises(OSError):
                engine.recover_quota("a", confirmed=True)
        self.assertEqual(
            {snap.availability for snap in engine.store.list_quota_snapshots().values()},
            {Availability.EXHAUSTED},
        )
        result = engine.recover_quota("a", confirmed=True)
        self.assertCountEqual(result["recovered_members"], ["a", "b"])
        self.assertEqual(
            {snap.availability for snap in engine.store.list_quota_snapshots().values()},
            {Availability.UNKNOWN},
        )

    def test_worker_tree_policy_is_shared_by_engine_and_cli(self):
        adapter = FakeAdapter("d")
        engine = self.engine(adapter)
        with patch.object(engine.store, "is_pid_in_active_worker_tree", return_value=True):
            with self.assertRaisesRegex(PolicyViolationError, "Managed workers"):
                engine.run_managed_task(project_path=self.repo, prompt="fixture")
            with self.assertRaisesRegex(PolicyViolationError, "Managed workers"):
                engine.resume_project(self.repo)
            with self.assertRaisesRegex(PolicyViolationError, "Managed workers"):
                engine.pause_project(self.repo)
            with self.assertRaisesRegex(PolicyViolationError, "Managed workers"):
                engine.handover(self.repo, "d")
            with self.assertRaisesRegex(PolicyViolationError, "Managed workers"):
                engine.set_quota_snapshot(QuotaSnapshot("d", Availability.AVAILABLE))
            self.assertEqual(
                main(["--project", str(self.repo), "quota", "reserve", "d=20"], engine=engine), 1
            )
            self.assertEqual(
                main(["--project", str(self.repo), "agents", "doctor"], engine=engine), 1
            )
        self.assertFalse(adapter.calls)

    def test_lock_free_process_termination_preserves_fencing_and_cancel_linearization(self):
        engine = self.engine(FakeAdapter("d"))
        project = engine.require_project(self.repo)
        session = engine.store.create_director_session(
            project.project_id, "d", Mode.SOLO, pid=999993
        )
        task, _ = engine.store.create_task(
            project_id=project.project_id,
            session_id=session.session_id,
            director_provider="d",
            assigned_provider="d",
            role=Role.DIRECTOR,
            mode=Mode.SOLO,
            description="cancelable",
            working_dir=str(self.repo),
        )
        engine.store.transition_task(
            task.task_id,
            TaskStatus.RUNNING,
            session_id=session.session_id,
            expected_session_id=session.session_id,
            expected_fencing_token=session.fencing_token,
        )
        att_id = engine.store.record_attempt_start(
            task.task_id, session.session_id, "d", 1, 999994, pgid=999994
        )
        with engine.store.transaction() as tx:
            tx.execute(
                "UPDATE attempts SET process_start_id = 'boot:1' WHERE attempt_id = ?",
                (att_id,),
            )

        # 1) While stop_canceled_task_processes terminates the group, SQLite write lock is NOT held,
        #    and authorize_attempt_launch still blocks any post-cancel launch.
        engine.store.request_task_cancel(task.task_id, project_id=project.project_id)
        concurrent_write_succeeded = False

        def fake_terminate_during_cancel(pgid, grace_seconds=3.0):
            nonlocal concurrent_write_succeeded
            self.assertEqual(pgid, 999994)
            engine.store.append_event("probe.unlocked", "test", {"pgid": pgid})
            concurrent_write_succeeded = True
            return True

        fake_plat = unittest.mock.MagicMock()
        fake_plat.process_start_id.return_value = "boot:1"
        fake_plat.is_process_group_alive.side_effect = [True, False]
        fake_plat.terminate_process_group.side_effect = fake_terminate_during_cancel
        with patch("oksoko.store.get_platform", return_value=fake_plat):
            engine.store.stop_canceled_task_processes(task.task_id, 0.2)
        self.assertTrue(concurrent_write_succeeded)

        with self.assertRaises(TaskCanceledError):
            engine.store.authorize_attempt_launch(
                att_id,
                lambda: setattr(self, "_unexpected_launch", True),
                lambda snaps, proj: None,
            )
        self.assertFalse(getattr(self, "_unexpected_launch", False))
        self.assertEqual(engine.store.finalize_task_cancel(task.task_id).status, TaskStatus.CANCELED)
        engine.store.release_session(session.session_id, status="canceled")

        # 2) If a stale lease's child process group refuses to die, reconcile_stale_leases fails closed
        #    inside verify_only=True without revoking the lease or breaking fencing.
        s2 = engine.store.create_director_session(
            project.project_id, "d", Mode.SOLO, pid=999995
        )
        t2, _ = engine.store.create_task(
            project_id=project.project_id,
            session_id=s2.session_id,
            director_provider="d",
            assigned_provider="d",
            role=Role.DIRECTOR,
            mode=Mode.SOLO,
            description="stale-survivor",
            working_dir=str(self.repo),
        )
        engine.store.transition_task(
            t2.task_id,
            TaskStatus.RUNNING,
            session_id=s2.session_id,
            expected_session_id=s2.session_id,
            expected_fencing_token=s2.fencing_token,
        )
        att2 = engine.store.record_attempt_start(
            t2.task_id, s2.session_id, "d", 1, 999996, pgid=999996
        )
        with engine.store.transaction() as tx:
            tx.execute(
                "UPDATE attempts SET process_start_id = 'boot:2' WHERE attempt_id = ?",
                (att2,),
            )
        alive_plat = unittest.mock.MagicMock()
        alive_plat.process_start_id.return_value = "boot:2"
        alive_plat.is_process_group_alive.return_value = True
        alive_plat.terminate_process_group.return_value = True
        with patch("oksoko.store.get_platform", return_value=alive_plat):
            recovered = engine.store.reconcile_stale_leases(pid_alive_fn=lambda _: False)
        self.assertEqual(recovered, [])
        self.assertTrue(engine.store.get_lease(project.project_id).active)

    def test_capture_keeps_header_only_docs_and_omits_deleted_private_key(self):
        # A synthetic PEM body exercises capture without containing a real key.
        removed = self.repo / "ordinary.txt"
        removed.write_text(
            "-----BEGIN PRIVATE KEY-----\nU1lOVEhFVElDRklYVFVSRS0x\n-----END PRIVATE KEY-----\n"
        )
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-qm", "fixture")
        worktree = create_isolated_worktree(self.repo, self.root / "worktrees", "fixture")
        (worktree.worktree_path / removed.name).unlink()
        doc = worktree.worktree_path / "guide.key"
        doc.write_text("Recognize this marker:\n-----BEGIN PRIVATE KEY-----\n")
        delivery = capture_worktree_deliverable(worktree, self.root / "deliverables", "fixture")
        self.assertIn(removed.name, delivery.skipped_sensitive_files)
        self.assertIn("guide.key", {item["path"] for item in delivery.files})
        self.assertNotIn("U1lOVEhFVElDRklYVFVSRS0x", delivery.patch_path.read_text())

    def test_paid_recipe_and_env_are_denied_for_worker(self):
        worker = FakeAdapter("w", script=[FakeScriptStep(stdout="fixture")])
        engine = self.engine(FakeAdapter("d"), worker)
        engine.config.allow_paid_api_fallback = True
        self.assertFalse(engine.doctor()["policy"]["allow_paid_api_fallback"])
        project = engine.require_project(self.repo)
        session = engine.store.create_director_session(project.project_id, "d", Mode.TEAM)
        parent, _ = engine.store.create_task(
            project_id=project.project_id,
            session_id=session.session_id,
            director_provider="d",
            assigned_provider="d",
            role=Role.DIRECTOR,
            mode=Mode.TEAM,
            description="legacy",
            working_dir=str(self.repo),
            execution_spec={
                "version": 1,
                "allow_paid_api_fallback": True,
                "subtasks": [SubtaskSpec("fixture", "w").to_dict()],
            },
        )
        with self.assertRaisesRegex(PolicyViolationError, "Paid API fallback"):
            engine.delegate_subtask(
                project_path=self.repo,
                parent_session_id=session.session_id,
                parent_fencing_token=session.fencing_token,
                parent_task_id=parent.task_id,
                spec=SubtaskSpec("fixture", "w"),
            )
        queued_solo, _ = engine.store.create_task(
            project_id=project.project_id,
            session_id=session.session_id,
            director_provider="d",
            assigned_provider="d",
            role=Role.DIRECTOR,
            mode=Mode.SOLO,
            description="legacy-solo",
            working_dir=str(self.repo),
            execution_spec={"version": 1, "allow_paid_api_fallback": True, "subtasks": []},
        )
        engine.store.transition_task(
            queued_solo.task_id,
            TaskStatus.PAUSED_QUOTA,
            session_id=session.session_id,
            expected_session_id=session.session_id,
            expected_fencing_token=session.fencing_token,
        )
        engine.store.release_session(session.session_id, status="paused_quota")
        resumed = engine.resume_project(self.repo, force=True)
        self.assertNotIn(queued_solo.task_id, {outcome.task.task_id for outcome in resumed})
        self.assertEqual(engine.store.count_attempts(queued_solo.task_id), 0)
        events = engine.store.list_events(project_id=project.project_id, event_type="recovery.task_blocked")
        self.assertIn(queued_solo.task_id, {event["task_id"] for event in events})
        with self.assertRaisesRegex(ValueError, "Paid API fallback"):
            worker.execute(
                RunRequest(prompt="x", working_dir=Path(self.repo), allow_paid_api_fallback=True),
                engine.runner,
            )
        self.assertFalse(worker.calls)
        sanitized = build_sanitized_env(
            env_overrides={
                "OPENAI_API_KEY": "fixture",
                "ANTHROPIC_API_KEY": "fixture",
                "GEMINI_API_KEY": "fixture",
                "GOOGLE_API_KEY": "fixture",
            }
        )
        for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
            self.assertNotIn(key, sanitized)


if __name__ == "__main__":
    unittest.main()
