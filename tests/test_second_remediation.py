"""Second independent audit regressions. All subprocesses are local fixtures."""

import errno
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.codex import parse_codex_rate_limits_response
from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import DEFAULT_SENSITIVE_EXCLUDES, load_global_config, resolve_paths
from oksoko.core import OksokoEngine, PolicyViolationError, SubtaskSpec
from oksoko.git_utils import capture_worktree_deliverable, create_isolated_worktree, restore_deliverable
from oksoko.models import Availability, PermissionScope


class SecondRemediationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git(self.repo, "init", "-q")
        (self.repo / ".gitignore").write_text("ignored.bin\n")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-qm", "fixture")

    def git(self, cwd, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", *args],
            cwd=cwd, check=True, capture_output=True,
        ).stdout

    def worktree(self):
        return create_isolated_worktree(self.repo, self.root / "trees", "task")

    def capture(self, handle):
        return capture_worktree_deliverable(
            handle, self.root / "bundles", "task", sensitive_excludes=DEFAULT_SENSITIVE_EXCLUDES,
        )

    def test_narrow_exclusions_and_committed_secret(self):
        handle = self.worktree()
        wt = handle.worktree_path
        for name in ("secret_manager.py", "test_credentials_flow.py", "en.key"):
            (wt / name).write_text(name)
        (wt / ".env").write_text("RAW_MARKER_FROM_COMMIT")
        self.git(wt, "add", ".env")
        self.git(wt, "commit", "-qm", "fixture")
        (wt / "credentials.json").write_text("RAW_MARKER_UNTRACKED")
        bundle = self.capture(handle)
        self.assertEqual({f["path"] for f in bundle.files},
                         {"secret_manager.py", "test_credentials_flow.py", "en.key"})
        self.assertEqual(set(bundle.skipped_sensitive_files), {".env", "credentials.json"})
        for output in (bundle.patch_path.read_text(), bundle.diff_summary, bundle.manifest_path.read_text()):
            self.assertNotIn("RAW_MARKER", output)

    def test_ignored_output_reported_and_symlink_preserved(self):
        handle = self.worktree()
        wt = handle.worktree_path
        (wt / "ignored.bin").write_bytes(b"ignored artifact")
        (wt / "link").symlink_to(".gitignore")
        bundle = self.capture(handle)
        self.assertIn("ignored.bin", json.loads(bundle.manifest_path.read_text())["ignored_files"])
        restore_deliverable(bundle.deliverable_dir, self.repo)
        self.assertTrue((self.repo / "link").is_symlink())
        self.assertEqual((self.repo / "link").readlink(), Path(".gitignore"))

    def test_fsync_failure_cannot_publish_bundle(self):
        handle = self.worktree()
        (handle.worktree_path / "fixture").write_text("preserve me")
        with patch("oksoko.git_utils.os.fsync", side_effect=OSError(errno.ENOSPC, "fixture")):
            with self.assertRaises(OSError):
                self.capture(handle)
        self.assertFalse((self.root / "bundles" / "task").exists())
        self.assertEqual((handle.worktree_path / "fixture").read_text(), "preserve me")

    def test_read_only_parent_rejects_write_before_adapter_runs(self):
        director, worker = FakeAdapter("d"), FakeAdapter("w")
        engine = OksokoEngine(paths=resolve_paths(self.root / "state"),
                              registry=AdapterRegistry([director, worker]))
        engine.init_project(self.repo, allowed_providers=["d", "w"])
        with self.assertRaises(PolicyViolationError):
            engine.run_managed_task(
                project_path=self.repo, director_provider="d", prompt="review",
                permission_scope=PermissionScope.READ_ONLY,
                subtasks=[SubtaskSpec("edit", "w", PermissionScope.WORKSPACE_WRITE)],
            )
        self.assertFalse(worker.calls)
        self.assertFalse(director.calls)

    def test_malformed_configuration_fails_closed(self):
        paths = resolve_paths(self.root / "state")
        paths.ensure_all()
        paths.config_file.write_text("{")
        with self.assertRaises(ValueError):
            load_global_config(paths)

    def test_codex_ordinary_and_individual_limits_and_fractional_headroom(self):
        limits = {"primary": {"usedPercent": 99.996, "windowDurationMins": 300}}
        snap = parse_codex_rate_limits_response({"rateLimits": limits})
        self.assertEqual(snap.availability, Availability.AVAILABLE)
        self.assertGreater(snap.bottleneck_remaining_pct(), 0)
        snap = parse_codex_rate_limits_response({"rateLimits": {**limits, "ordinaryUsageAllowed": False}})
        self.assertEqual(snap.availability, Availability.EXHAUSTED)
        snap = parse_codex_rate_limits_response({"rateLimits": {**limits, "individualLimit": {"remainingPercent": 0}}})
        self.assertEqual(snap.availability, Availability.EXHAUSTED)
        self.assertEqual(snap.bottleneck_remaining_pct(), 0)

    def engine(self, *adapters):
        engine = OksokoEngine(paths=resolve_paths(self.root / "state"),
                              registry=AdapterRegistry(list(adapters), opt_in_approved=True))
        engine.init_project(self.repo, allowed_providers=[a.name for a in adapters])
        return engine

    def test_cancel_between_workers_never_dispatches_second(self):
        from oksoko.models import TaskStatus
        engine = self.engine(FakeAdapter("d"), FakeAdapter("w"))
        delegate = engine.delegate_subtask

        def cancel_after_first(**kwargs):
            result = delegate(**kwargs)
            engine.cancel_task(kwargs["parent_task_id"], project_path=self.repo)
            return result

        with patch.object(engine, "delegate_subtask", side_effect=cancel_after_first) as call:
            outcome = engine.run_managed_task(
                project_path=self.repo, director_provider="d", prompt="review",
                subtasks=[SubtaskSpec("first", "w"), SubtaskSpec("second", "w")],
            )
        self.assertEqual(call.call_count, 1)
        self.assertEqual(outcome.task.status, TaskStatus.CANCELED)

    def test_fenced_task_transition_cannot_omit_credentials(self):
        from oksoko.models import Mode, Role, TaskStatus
        from oksoko.store import FencingTokenError
        engine = self.engine(FakeAdapter("d"))
        project = engine.require_project(self.repo)
        session = engine.store.create_director_session(project.project_id, "d", Mode.SOLO)
        task, _ = engine.store.create_task(
            project_id=project.project_id, session_id=session.session_id, director_provider="d",
            assigned_provider="d", role=Role.DIRECTOR, mode=Mode.SOLO, description="fixture",
            working_dir=str(self.repo),
        )
        with self.assertRaises(FencingTokenError):
            engine.store.transition_task(task.task_id, TaskStatus.FAILED)

    def test_live_owner_is_not_reclaimed_on_ttl_expiry(self):
        from oksoko.models import Mode
        engine = self.engine(FakeAdapter("d"))
        project = engine.require_project(self.repo)
        session = engine.store.create_director_session(project.project_id, "d", Mode.SOLO,
                                                       lease_ttl_seconds=-1)
        engine.store.reconcile_stale_leases()
        self.assertEqual(engine.store.get_lease(project.project_id).session_id, session.session_id)
        self.assertTrue(engine.store.get_lease(project.project_id).active)

    def test_workspace_capture_interrupt_retains_worktree(self):
        from oksoko.adapters.fake import FakeScriptStep
        engine = self.engine(FakeAdapter("d"), FakeAdapter("w", script=[
            FakeScriptStep(write_file=("result", "unique bytes")),
        ]))
        with patch("oksoko.core.capture_worktree_deliverable", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                engine.run_managed_task(
                    project_path=self.repo, director_provider="d", prompt="review",
                    permission_scope=PermissionScope.WORKSPACE_WRITE,
                    subtasks=[SubtaskSpec("edit", "w", PermissionScope.WORKSPACE_WRITE)],
                )
        self.assertEqual([path.read_text() for path in engine.paths.worktrees_dir.glob("*/*/result")],
                         ["unique bytes"])

    def test_cli_delegate_preserves_parent_flags(self):
        from oksoko.cli import main
        from oksoko.adapters.fake import FakeScriptStep

        worker = FakeAdapter("w", script=[FakeScriptStep(write_file=("result.txt", "fixture output"))])
        engine = self.engine(FakeAdapter("d"), worker)
        with patch.object(engine, "run_managed_task", wraps=engine.run_managed_task) as run:
            rc = main(["--project", str(self.repo), "run", "--agent", "d",
                       "--scope", "workspace_write", "--idempotent", "--has-external-side-effects",
                       "--timeout", "1800", "--delegate", "w:edit", "review"], engine=engine)
        self.assertEqual(rc, 0)
        subtask = run.call_args.kwargs["subtasks"][0]
        self.assertEqual(subtask.permission_scope, PermissionScope.WORKSPACE_WRITE)
        self.assertTrue(subtask.idempotent)
        self.assertTrue(subtask.has_external_side_effects)
        self.assertEqual(subtask.timeout_seconds, 1800)

    def test_start_callback_precedes_any_agent_code(self):
        import sys
        import time
        from oksoko.runner import ProcessRunner
        marker = self.root / "ran"
        runner = ProcessRunner(self.root / "logs")

        def reject(pid):
            time.sleep(0.15)
            raise RuntimeError("admission denied")

        with self.assertRaisesRegex(RuntimeError, "admission denied"):
            runner.run([sys.executable, "-B", "-c", f"open({str(marker)!r}, 'w').close()"],
                       cwd=self.repo, on_start=reject)
        self.assertFalse(marker.exists())

    def test_supervisor_sigkill_reaps_registered_orphan(self):
        import inspect
        import os
        import sys
        import time
        from oksoko.platform import get_platform
        from oksoko.store import StateStore
        engine = self.engine(FakeAdapter("d"))
        project = engine.require_project(self.repo)
        signal_path = self.root / "child"
        code = f"""
import subprocess, sys, time
from pathlib import Path
from oksoko.models import Mode, Role, TaskStatus
from oksoko.store import StateStore
store = StateStore(Path({str(engine.paths.db_file)!r}))
s = store.create_director_session({project.project_id!r}, 'd', Mode.SOLO)
t, _ = store.create_task(project_id=s.project_id, session_id=s.session_id, director_provider='d',
    assigned_provider='d', role=Role.DIRECTOR, mode=Mode.SOLO, description='fixture',
    working_dir={str(self.repo)!r})
store.transition_task(t.task_id, TaskStatus.RUNNING,
    expected_session_id=s.session_id, expected_fencing_token=s.fencing_token)
attempt = store.record_attempt_start(t.task_id, s.session_id, 'd', 1, None)
p = subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(60)'], start_new_session=True)
store.update_attempt_pid(attempt, p.pid, p.pid)
Path({str(signal_path)!r}).write_text(str(p.pid))
time.sleep(60)
"""
        env = {**os.environ, "PYTHONPATH": str(Path(inspect.getfile(StateStore)).resolve().parents[1])}
        with subprocess.Popen([sys.executable, "-B", "-c", code], env=env) as supervisor:
            deadline = time.monotonic() + 5
            while (not signal_path.exists() or not signal_path.stat().st_size) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(signal_path.exists())
            pid = int(signal_path.read_text())
            platform = get_platform()
            self.addCleanup(platform.terminate_process_group, pid, 0.1)
            supervisor.kill()
            supervisor.wait(timeout=5)
            self.assertTrue(platform.is_pid_alive(pid))
            self.assertEqual(len(engine.store.reconcile_stale_leases()), 1)
            self.assertFalse(platform.is_process_group_alive(pid))

    def test_missing_delivery_after_database_failure_preserves_worktree(self):
        import sqlite3
        from oksoko.adapters.fake import FakeScriptStep
        from oksoko.models import TaskStatus
        engine = self.engine(FakeAdapter("d"), FakeAdapter("w", script=[
            FakeScriptStep(write_file=("result", "unique bytes")),
        ]))
        transition = engine.store.transition_task

        def fail_success(task_id, status, **kwargs):
            if status == TaskStatus.SUCCEEDED:
                raise sqlite3.OperationalError("injected DB write failure")
            return transition(task_id, status, **kwargs)

        with patch.object(engine.store, "transition_task", side_effect=fail_success):
            with self.assertRaises(sqlite3.OperationalError):
                engine.run_managed_task(
                    project_path=self.repo, director_provider="d", prompt="review",
                    permission_scope=PermissionScope.WORKSPACE_WRITE,
                    subtasks=[SubtaskSpec("edit", "w", PermissionScope.WORKSPACE_WRITE)],
                )
        self.assertEqual([path.read_text() for path in engine.paths.worktrees_dir.glob("*/*/result")],
                         ["unique bytes"])

    def test_excluded_worker_output_does_not_leak_through_attempts_or_logs(self):
        from oksoko.adapters.fake import FakeScriptStep
        from oksoko.models import TaskStatus
        marker = "raw-check-secret-no-token-pattern"
        engine = self.engine(FakeAdapter("d"), FakeAdapter("w", script=[
            FakeScriptStep(stdout=marker, stderr=marker, write_file=(".env", marker)),
        ]))
        outcome = engine.run_managed_task(
            project_path=self.repo, director_provider="d", prompt="review",
            permission_scope=PermissionScope.WORKSPACE_WRITE,
            subtasks=[SubtaskSpec("edit", "w", PermissionScope.WORKSPACE_WRITE)],
        )
        self.assertEqual(outcome.task.status, TaskStatus.NEEDS_REVIEW)
        worker = outcome.worker_results[0]
        saved = engine.store.get_task(worker["task_id"])
        self.assertEqual(saved.status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(engine.store.get_session(saved.session_id).status, "needs_review")
        self.assertEqual(worker["deliverable_manifest"]["skipped_sensitive_files"], [".env"])
        self.assertEqual((Path(worker["worktree_preserved"]) / ".env").read_text(), marker)
        self.assertNotIn(marker, repr(worker))
        self.assertNotIn(marker, repr(engine.store.list_attempts(worker["task_id"])))
        for path in engine.paths.logs_dir.glob("*.log"):
            self.assertNotIn(marker, path.read_text())

    def test_mcp_requires_project_and_initialization_and_propagates_side_effects(self):
        from oksoko.adapters.fake import FakeScriptStep
        from oksoko.mcp_server import OksokoMCPServer
        from oksoko.security import SecurityError
        from oksoko.models import TaskStatus
        worker = FakeAdapter("w", script=[FakeScriptStep(returncode=1, stderr="429 rate limit")])
        peer = FakeAdapter("peer")
        engine = self.engine(FakeAdapter("d"), worker, peer)
        with self.assertRaises(SecurityError):
            OksokoMCPServer(engine)
        server = OksokoMCPServer(engine, bound_project_path=self.repo, read_only=False)

        def call(name, **arguments):
            return server.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": {"project_path": str(self.repo), **arguments}},
            })

        self.assertEqual(call("oksoko_register_session", provider="d")["error"]["code"], -32002)
        server.handle_message({"jsonrpc": "2.0", "id": 0, "method": "initialize"})
        registered = call("oksoko_register_session", provider="d")
        session = json.loads(registered["result"]["content"][0]["text"])
        credentials = {"session_id": session["session_id"], "fencing_token": session["fencing_token"]}
        denied = call("oksoko_delegate_worker", **credentials, description="write",
                      provider="w", permission_scope="workspace_write")
        self.assertTrue(denied["result"]["isError"])
        result = call("oksoko_delegate_worker", **credentials, description="send",
                      provider="w", has_external_side_effects=True, idempotent=True, idempotency_key="send")
        child = json.loads(result["result"]["content"][0]["text"])
        self.assertEqual(child["status"], TaskStatus.NEEDS_REVIEW.value)
        retry = call("oksoko_delegate_worker", **credentials, description="send",
                     provider="w", has_external_side_effects=True, idempotent=True, idempotency_key="send")
        self.assertTrue(json.loads(retry["result"]["content"][0]["text"])["reused_cached"])
        self.assertEqual(len(worker.calls), 1)
        self.assertFalse(peer.calls)

    def test_shared_exhaustion_blocks_explicit_agent_even_if_critical(self):
        from oksoko.models import AgentProfile, QuotaSnapshot, TaskPriority
        engine = self.engine(FakeAdapter("d"))
        engine.registry.register(FakeAdapter("alias"),
                                 profile=AgentProfile(profile_id="alias", agent="alias",
                                                      provider="fixture", quota_pool="shared"))
        engine.registry.register(FakeAdapter("shadow"),
                                 profile=AgentProfile(profile_id="shadow", agent="shadow",
                                                      provider="fixture", quota_pool="shared"))
        engine.store.save_quota_snapshot(QuotaSnapshot("shadow", Availability.EXHAUSTED))
        project = engine.require_project(self.repo)
        with self.assertRaisesRegex(PolicyViolationError, "shared quota pool"):
            engine._enforce_explicit_reserve_admission("alias", project, {}, TaskPriority.CRITICAL)

    def test_corrupt_and_future_quota_are_not_authoritative(self):
        from datetime import datetime, timedelta, timezone
        from oksoko.models import QuotaSnapshot
        engine = self.engine(FakeAdapter("d"))
        now = datetime.now(timezone.utc)
        self.assertFalse(QuotaSnapshot("d", Availability.AVAILABLE,
                                      observed_at=(now + timedelta(hours=5)).isoformat()).is_fresh(now))
        with engine.store.transaction() as tx:
            tx.execute("INSERT INTO quota_snapshots VALUES ('d', '{', '')")
        self.assertEqual(engine.store.list_quota_snapshots()["d"].availability, Availability.UNKNOWN)

    def test_cancel_during_process_registration_stops_agent_before_exec(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from oksoko.adapters.fake import FakeScriptStep
        from oksoko.models import TaskStatus
        worker = FakeAdapter("w", script=[FakeScriptStep(write_file=("started", "unexpected"))])
        engine = self.engine(FakeAdapter("d"), worker)
        registered = Event()
        release = Event()
        register = engine.store.update_attempt_pid

        def pause_registration(*args, **kwargs):
            register(*args, **kwargs)
            registered.set()
            self.assertTrue(release.wait(5))

        with patch.object(engine.store, "update_attempt_pid", side_effect=pause_registration):
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(engine.run_managed_task,
                                     project_path=self.repo, director_provider="d", prompt="review",
                                     subtasks=[SubtaskSpec("first", "w"), SubtaskSpec("second", "w")])
                try:
                    self.assertTrue(registered.wait(5))
                    parent = next(task for task in engine.store.list_tasks() if task.parent_task_id is None)
                    canceled = engine.cancel_task(parent.task_id, project_path=self.repo, grace_seconds=0.1)
                    self.assertEqual(canceled.status, TaskStatus.CANCELED)
                finally:
                    release.set()
                self.assertEqual(future.result(timeout=5).task.status, TaskStatus.CANCELED)
        self.assertFalse((self.repo / "started").exists())
        self.assertEqual(len(worker.calls), 1)

    def test_index_flags_cannot_hide_a_modified_file(self):
        (self.repo / "tracked").write_text("old")
        self.git(self.repo, "add", "tracked")
        self.git(self.repo, "commit", "-qm", "tracked")
        handle = self.worktree()
        self.git(handle.worktree_path, "update-index", "--assume-unchanged", "tracked")
        (handle.worktree_path / "tracked").write_text("new")
        bundle = self.capture(handle)
        self.assertEqual((bundle.deliverable_dir / "files" / "tracked").read_text(), "new")

    def test_secret_renamed_to_ordinary_path_is_excluded(self):
        (self.repo / ".env").write_text("raw-marker-from-renamed-secret")
        self.git(self.repo, "add", ".env")
        self.git(self.repo, "commit", "-qm", "tracked")
        handle = self.worktree()
        (handle.worktree_path / ".env").rename(handle.worktree_path / "notes")
        bundle = self.capture(handle)
        self.assertIn("notes", bundle.skipped_sensitive_files)
        self.assertNotIn("raw-marker-from-renamed-secret", bundle.patch_path.read_text())

    def test_concurrent_capture_never_overwrites_published_package(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from oksoko.git_utils import GitError, verify_deliverable
        handle = self.worktree()
        (handle.worktree_path / "fixture").write_text("unique payload")
        barrier = Barrier(2)

        def capture():
            barrier.wait(timeout=5)
            try:
                return self.capture(handle)
            except (FileExistsError, GitError):
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            captures = list(pool.map(lambda _: capture(), range(2)))
        published = [bundle for bundle in captures if bundle]
        self.assertEqual(len(published), 1)
        self.assertTrue(verify_deliverable(published[0].deliverable_dir)["files"])

    def test_incomplete_published_bundle_cannot_mark_worker_successful(self):
        from oksoko.adapters.fake import FakeScriptStep
        from oksoko.models import TaskStatus
        engine = self.engine(FakeAdapter("d"), FakeAdapter("w", script=[
            FakeScriptStep(write_file=("result", "unique bytes")),
        ]))

        def lose_patch(*args, **kwargs):
            bundle = capture_worktree_deliverable(*args, **kwargs)
            bundle.patch_path.unlink()
            return bundle

        with patch("oksoko.core.capture_worktree_deliverable", side_effect=lose_patch):
            outcome = engine.run_managed_task(
                project_path=self.repo, director_provider="d", prompt="review",
                permission_scope=PermissionScope.WORKSPACE_WRITE,
                subtasks=[SubtaskSpec("edit", "w", PermissionScope.WORKSPACE_WRITE)],
            )
        self.assertEqual(outcome.task.status, TaskStatus.FAILED)
        worker = outcome.worker_results[0]
        self.assertEqual((Path(worker["worktree_preserved"]) / "result").read_text(), "unique bytes")

    def test_active_adapter_refreshes_heartbeat(self):
        from oksoko.adapters.fake import FakeScriptStep
        engine = self.engine(FakeAdapter("d", script=[FakeScriptStep(sleep_seconds=0.35)]))
        with patch("oksoko.core.LEASE_HEARTBEAT_SECONDS", 0.05), patch.object(
            engine.store, "renew_execution_lease", wraps=engine.store.renew_execution_lease,
        ) as renew:
            engine.run_managed_task(project_path=self.repo, director_provider="d", prompt="review")
        self.assertGreaterEqual(renew.call_count, 2)

    def test_cli_cancel_from_an_unregistered_directory_is_rejected(self):
        from oksoko.cli import main
        from oksoko.models import Mode, Role, TaskStatus
        engine = self.engine(FakeAdapter("d"))
        project = engine.require_project(self.repo)
        session = engine.store.create_director_session(project.project_id, "d", Mode.SOLO)
        task, _ = engine.store.create_task(
            project_id=project.project_id, session_id=session.session_id, director_provider="d",
            assigned_provider="d", role=Role.DIRECTOR, mode=Mode.SOLO, description="fixture",
            working_dir=str(self.repo),
        )
        self.assertEqual(main(["--project", str(self.root), "cancel", task.task_id], engine=engine), 1)
        self.assertEqual(engine.store.get_task(task.task_id).status, TaskStatus.PENDING)

    def test_directory_replacement_cannot_make_patch_delete_a_secret(self):
        from oksoko.git_utils import GitError
        (self.repo / "settings").mkdir()
        (self.repo / "settings" / ".env").write_text("tracked-raw-secret")
        self.git(self.repo, "add", "settings/.env")
        self.git(self.repo, "commit", "-qm", "tracked")
        handle = self.worktree()
        directory = handle.worktree_path / "settings"
        (directory / ".env").unlink()
        directory.rmdir()
        directory.write_text("new public file")
        with self.assertRaises(GitError):
            self.capture(handle)
        self.assertFalse((self.root / "bundles" / "task").exists())
        self.assertEqual(directory.read_text(), "new public file")

    def test_idempotency_key_cannot_replace_a_queued_team_plan(self):
        from oksoko.models import QuotaSnapshot, TaskStatus
        director = FakeAdapter("d", quota_snapshot=QuotaSnapshot("d", Availability.EXHAUSTED))
        worker = FakeAdapter("w", quota_snapshot=QuotaSnapshot("w", Availability.EXHAUSTED))
        engine = self.engine(director, worker)
        fields = {"project_path": self.repo, "prompt": "review", "idempotency_key": "same-plan"}
        queued = engine.run_managed_task(**fields, subtasks=[SubtaskSpec("original", "w")])
        self.assertEqual(queued.task.status, TaskStatus.PAUSED_QUOTA)
        director.set_quota_snapshot(QuotaSnapshot("d", Availability.AVAILABLE))
        worker.set_quota_snapshot(QuotaSnapshot("w", Availability.AVAILABLE))
        with self.assertRaises(PolicyViolationError):
            engine.run_managed_task(**fields, subtasks=[SubtaskSpec("replacement", "w")])
        self.assertFalse(director.calls)
        self.assertFalse(worker.calls)

    def test_explicitly_idempotent_local_write_can_fail_over_in_the_same_worktree(self):
        from oksoko.adapters.fake import FakeScriptStep
        from oksoko.models import TaskStatus
        first = FakeAdapter("w", script=[
            FakeScriptStep(returncode=1, stderr="429 rate limit", write_file=("result", "partial")),
        ])
        next_worker = FakeAdapter("peer", script=[FakeScriptStep(write_file=("result", "complete"))])
        engine = self.engine(FakeAdapter("d"), first, next_worker)
        outcome = engine.run_managed_task(
            project_path=self.repo, director_provider="d", prompt="review",
            permission_scope=PermissionScope.WORKSPACE_WRITE,
            subtasks=[SubtaskSpec("write", "w", PermissionScope.WORKSPACE_WRITE, idempotent=True)],
        )
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(first.calls[0].working_dir, next_worker.calls[0].working_dir)
        package = Path(outcome.worker_results[0]["deliverable_path"])
        self.assertEqual((package / "files" / "result").read_text(), "complete")

    def test_mcp_boolean_schema_and_jsonrpc_envelope_strictly_validated(self):
        from oksoko.mcp_server import OksokoMCPServer
        engine = self.engine(FakeAdapter("d"), FakeAdapter("w"))
        server = OksokoMCPServer(engine, bound_project_path=self.repo, read_only=False)
        # Missing jsonrpc="2.0" must return -32600 Invalid Request
        bad_env = server.handle_message({"id": 1, "method": "initialize"})
        self.assertEqual(bad_env["error"]["code"], -32600)
        # Notification without `id` returns None even if method name has no notifications/ prefix
        self.assertIsNone(server.handle_message({"jsonrpc": "2.0", "method": "initialized"}))
        server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        reg = server.handle_message({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "oksoko_register_session",
                       "arguments": {"project_path": str(self.repo), "provider": "d"}},
        })
        sess = json.loads(reg["result"]["content"][0]["text"])
        # Passing string "false" for boolean `idempotent` or `has_external_side_effects` MUST fail with -32602!
        for field_name in ("idempotent", "has_external_side_effects"):
            bad_bool = server.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {
                    "name": "oksoko_delegate_worker",
                    "arguments": {
                        "project_path": str(self.repo),
                        "session_id": sess["session_id"],
                        "fencing_token": sess["fencing_token"],
                        "description": "check",
                        "provider": "w",
                        field_name: "false",
                    },
                },
            })
            self.assertEqual(bad_bool["error"]["code"], -32602)

    def test_config_strict_field_types_fail_closed(self):
        from oksoko.config import GlobalConfig
        for bad_payload in (
            {"quota_reserves": ["claude=20"]},
            {"quota_reserves": {"claude": True}},
            {"allowed_providers": "claude"},
            {"disabled_adapters": "codex"},
            {"sensitive_excludes": ".env"},
            {"default_timeout_seconds": True},
            {"proactive_warn_pct": False},
            {"adapter_configs": "invalid"},
        ):
            with self.assertRaises(ValueError):
                GlobalConfig.from_dict(bad_payload)

    def test_cli_reinit_preserves_existing_project_flags_and_supports_chat_workspace(self):
        from oksoko.cli import main
        from oksoko.models import WorkspaceType
        chat_dir = self.root / "chat_ws"
        chat_dir.mkdir()
        engine = OksokoEngine(paths=resolve_paths(self.root / "state_cli"),
                              registry=AdapterRegistry([FakeAdapter("d")]))
        self.assertEqual(
            main(["--project", str(chat_dir), "init", "--allow", "d",
                  "--auto-failover", "off", "--auto-resume", "on",
                  "--workspace-type", "general_chat", "--reserve", "d=15"], engine=engine),
            0,
        )
        # Re-running plain `oksoko init` without flags MUST preserve existing settings!
        self.assertEqual(main(["--project", str(chat_dir), "init"], engine=engine), 0)
        proj = engine.require_project(chat_dir)
        self.assertFalse(proj.auto_failover)
        self.assertTrue(proj.auto_resume)
        self.assertEqual(proj.workspace_type, WorkspaceType.GENERAL_CHAT)
        self.assertEqual(proj.quota_reserves, {"d": 15.0})
        self.assertEqual(
            main(["--project", str(chat_dir), "run", "--mode", "chat", "Hello chat"], engine=engine),
            0,
        )

    def test_resume_skips_paused_team_task_while_mandatory_worker_remains_exhausted(self):
        from oksoko.adapters.fake import FakeScriptStep
        from oksoko.models import QuotaSnapshot, QuotaWindow, TaskStatus, utc_now_iso
        director = FakeAdapter(
            "d",
            script=[FakeScriptStep(stdout="Director done")],
            quota_snapshot=QuotaSnapshot(
                "d", Availability.AVAILABLE, observed_at=utc_now_iso(),
                windows=(QuotaWindow("5h", remaining_pct=85.0),),
            ),
        )
        worker = FakeAdapter(
            "w",
            script=[
                FakeScriptStep(returncode=1, stderr="429 quota exceeded"),
                FakeScriptStep(returncode=0, stdout="Worker recovered"),
            ],
            quota_snapshot=QuotaSnapshot(
                "w", Availability.AVAILABLE, observed_at=utc_now_iso(), account_scope="fixture-worker", confidence="high",
                windows=(QuotaWindow("5h", remaining_pct=50.0),),
            ),
        )
        engine = OksokoEngine(paths=resolve_paths(self.root / "state_res"),
                              registry=AdapterRegistry([director, worker]))
        engine.init_project(self.repo, allowed_providers=["d", "w"], auto_failover=False, auto_resume=True)
        paused = engine.run_managed_task(
            project_path=self.repo, director_provider="d", prompt="TEAM: Wait for worker",
            subtasks=[SubtaskSpec("Mandatory check", "w", mandatory=True)],
        )
        self.assertEqual(paused.task.status, TaskStatus.PAUSED_QUOTA)

        # Worker is now exhausted while director has 85% fresh known quota:
        # `resume_project(triggered_by_auto=True)` MUST NOT crash or wake early!
        worker.set_quota_snapshot(QuotaSnapshot("w", Availability.EXHAUSTED, observed_at=utc_now_iso()))
        self.assertEqual(engine.resume_project(self.repo, triggered_by_auto=True), [])
        self.assertEqual(engine.store.get_task(paused.task.task_id).status, TaskStatus.PAUSED_QUOTA)

        # Once worker quota refreshes, auto-resume completes cleanly!
        worker.set_quota_snapshot(QuotaSnapshot(
            "w", Availability.AVAILABLE, observed_at=utc_now_iso(), account_scope="fixture-worker", confidence="high",
            windows=(QuotaWindow("5h", remaining_pct=75.0),),
        ))
        resumed = engine.resume_project(self.repo, triggered_by_auto=True)
        self.assertEqual(len(resumed), 1)
        self.assertEqual(resumed[0].task.status, TaskStatus.SUCCEEDED)

    def test_release_session_closes_open_tasks_and_restore_replaces_nested_dir_with_file(self):
        from oksoko.models import Mode, Role, TaskStatus
        engine = self.engine(FakeAdapter("d"))
        proj = engine.require_project(self.repo)
        sess = engine.store.create_director_session(proj.project_id, "d", Mode.SOLO)
        task, _ = engine.store.create_task(
            project_id=proj.project_id, session_id=sess.session_id, director_provider="d",
            assigned_provider="d", role=Role.DIRECTOR, mode=Mode.SOLO, description="unwound",
            working_dir=str(self.repo),
        )
        engine.store.transition_task(
            task.task_id, TaskStatus.RUNNING,
            expected_session_id=sess.session_id, expected_fencing_token=sess.fencing_token,
        )
        engine.store.release_session(sess.session_id, status="failed")
        self.assertEqual(engine.store.get_task(task.task_id).status, TaskStatus.FAILED)

        # Nested directory replaced by a regular file restores cleanly
        nested = self.repo / "pkg" / "deep"
        nested.mkdir(parents=True)
        (nested / "old.txt").write_text("old")
        self.git(self.repo, "add", "pkg/deep/old.txt")
        self.git(self.repo, "commit", "-qm", "nested")
        handle = self.worktree()
        (handle.worktree_path / "pkg" / "deep" / "old.txt").unlink()
        (handle.worktree_path / "pkg" / "deep").rmdir()
        (handle.worktree_path / "pkg").rmdir()
        (handle.worktree_path / "pkg").write_text("replaced by file")
        bundle = self.capture(handle)
        target = self.root / "restored_nested"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(target)], check=True)
        restore_deliverable(bundle.deliverable_dir, target)
        self.assertTrue((target / "pkg").is_file())
        self.assertEqual((target / "pkg").read_text(), "replaced by file")

