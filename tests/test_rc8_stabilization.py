"""Offline RC8 regression tests for checkpoint, identity and policy boundaries."""

import errno
import hashlib
import json
import shutil
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

import test_rc5_stabilization as rc5
from installer_fixture import installer_path
from oksoko.adapters.base import extract_retry_after_seconds
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import CodexAdapter, CodexTurnEvidence
from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths, save_global_config
from oksoko.core import CachedDeliveryError, OksokoEngine, PolicyViolationError, SubtaskSpec
from oksoko.git_utils import GitError, restore_deliverable, verify_deliverable
from oksoko.models import MAX_SQLITE_INTEGER, ErrorKind, Mode, PermissionScope, Role, TaskPriority, TaskStatus
from oksoko.platform import ProcessIdentity, compare_process_identity, get_platform
from oksoko.quota import QuotaRouter
from oksoko.runner import ProcessResult, build_sanitized_env
from oksoko.security import redact_data, redact_secrets
from oksoko.store import CheckpointEvidenceError, LeaseConflictError, ProjectIdentityError, StateStore, TaskAdmissionError


WRITE = PermissionScope.WORKSPACE_WRITE


class CompletionTests(unittest.TestCase):
    setUp = rc5.RC5StabilizationTests.setUp
    git = rc5.RC5StabilizationTests.git
    engine = rc5.RC5StabilizationTests.engine
    run_task = rc5.RC5StabilizationTests.run_task

    @staticmethod
    def options(key):
        return dict(director_provider="d", permission_scope=WRITE, idempotency_key=key,
                    subtasks=[SubtaskSpec("Produce result", "w", permission_scope=WRITE)])

    def staged(self, engine, key="staged"):
        with patch.object(engine.store, "save_checkpoint", side_effect=OSError(errno.ENOSPC, "fixture")):
            with self.assertRaises(OSError):
                self.run_task(engine, **self.options(key))
        project = engine.require_project(self.repo)
        director = engine.store.find_task_by_idempotency_key(project.project_id, key)
        child, = engine.store.list_child_tasks(director.task_id)
        return project, director, child

    def test_checkpoint_quarantine_keeps_terminal_history_and_queue_progress(self):
        d = FakeAdapter("d", quota_snapshot=rc5.quota("d", 90))
        w = FakeAdapter("w", script=[FakeScriptStep(write_file=("result", "delivered"))])
        engine = self.engine(d, w)
        project, parent, child = self.staged(engine)
        stored = Path(child.deliverable_path) / "files/result"
        stored.unlink()
        with self.assertRaises(CachedDeliveryError):
            self.run_task(engine, **self.options("staged"))
        self.assertIsNone(engine.store.get_latest_checkpoint(project.project_id))
        d.set_quota_snapshot(rc5.quota("d", 0))
        w.set_quota_snapshot(rc5.quota("w", 0))
        queued = self.run_task(engine, idempotency_key="queued")
        self.assertEqual(queued.task.status, TaskStatus.PAUSED_QUOTA)
        with engine.store.transaction() as db:
            db.execute("INSERT INTO checkpoints SELECT 'cp-bad', project_id, session_id, NULL, director_provider, "
                       "workers_json, summary, completed_json, pending_json, decisions_json, test_evidence_json, "
                       "failed_attempts_json, open_issues_json, next_step, git_snapshot_json, created_at, 1, NULL "
                       "FROM checkpoints WHERE task_id = ?", (parent.task_id,))
        d.set_quota_snapshot(rc5.quota("d", 90))
        resumed, = engine.resume_project(self.repo, force=True)
        self.assertEqual((resumed.task.task_id, resumed.task.status), (queued.task.task_id, TaskStatus.SUCCEEDED))
        self.assertEqual(engine.store.get_task(parent.task_id), parent)
        self.assertEqual(engine.store.get_task(child.task_id), child)
        self.assertEqual(len(w.calls), 1)
        self.assertEqual(len(engine.store.list_events(event_type="checkpoint.review_required")), 2)
        self.assertEqual(engine.store.get_latest_checkpoint(project.project_id).task_id, queued.task.task_id)

    def test_checkpoint_rejects_malformed_persisted_metadata(self):
        engine = self.engine(FakeAdapter("d"), FakeAdapter("w", script=[FakeScriptStep(write_file=("result", "done"))]))
        project, director, child = self.staged(engine)
        with engine.store.transaction() as db:
            db.execute("UPDATE checkpoints SET workers_json = ? WHERE task_id = ?", ("[null]", director.task_id))
        self.assertEqual(engine.resume_project(self.repo, force=True), [])
        self.assertIsNone(engine.store.get_latest_checkpoint(project.project_id))
        self.assertEqual(engine.store.get_task(director.task_id), director)
        self.assertEqual(engine.store.get_task(child.task_id), child)
        self.assertEqual(len(engine.store.list_events(event_type="checkpoint.review_required")), 1)

    def test_concurrent_checkpoint_recovery_validates_once_per_publisher_and_commits_once(self):
        d = FakeAdapter("d")
        w = FakeAdapter("w", script=[FakeScriptStep(write_file=("result", "original"))])
        engine = self.engine(d, w)
        project, parent, _ = self.staged(engine)
        barrier = Barrier(2, timeout=8)
        verify = engine.store._verify_delivery

        def simultaneous(task):
            guard = verify(task)
            barrier.wait()
            return guard

        with patch.object(engine.store, "_verify_delivery", side_effect=simultaneous):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(engine.store.repair_completion_checkpoint, project.project_id,
                                       parent.task_id) for _ in range(2)]
                ids = [future.result(timeout=10) for future in futures]
        self.assertEqual(ids[0], ids[1])
        self.assertTrue(ids[0])
        self.assertEqual(len(engine.store.list_events(event_type="checkpoint.recovered")), 1)
        self.assertEqual((len(d.calls), len(w.calls)), (1, 1))

    def test_checkpoint_rechecks_disk_after_expensive_validation(self):
        d = FakeAdapter("d")
        w = FakeAdapter("w", script=[FakeScriptStep(write_file=("result", "original"))])
        engine = self.engine(d, w)
        project, parent, child = self.staged(engine)
        verify = engine.store._verify_delivery

        def changed(task):
            guard = verify(task)
            (Path(child.deliverable_path) / "files/result").write_text("changed")
            return guard

        with patch.object(engine.store, "_verify_delivery", side_effect=changed):
            with self.assertRaises(CheckpointEvidenceError):
                engine.store.repair_completion_checkpoint(project.project_id, parent.task_id)
        self.assertIsNone(engine.store.get_latest_checkpoint(project.project_id))
        self.assertEqual(engine.store.get_task(parent.task_id), parent)

    def test_state_aliases_keep_replay_and_reject_links_below_state(self):
        physical = self.root.resolve() / "physical"
        physical.mkdir()
        alias = self.root / "logical link"
        alias.symlink_to(physical, target_is_directory=True)
        environments = ({"HOME": str(alias)}, {"HOME": str(physical), "XDG_STATE_HOME": str(alias / "xdg")},
                        {"HOME": str(physical), "OKSOKO_HOME": str(alias / "override")})
        for index, env in enumerate(environments):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                paths = resolve_paths()
                self.assertTrue(paths.state_dir.is_relative_to(physical))
                d = FakeAdapter("d")
                w = FakeAdapter("w", script=[FakeScriptStep(write_file=("result", "fixture"))])
                engine = OksokoEngine(paths=paths, registry=AdapterRegistry([d, w]))
                project = engine.init_project(self.repo, allowed_providers=["d", "w"])
                args = self.options(f"alias-{index}")
                first = self.run_task(engine, **args)
                child, = engine.store.list_child_tasks(first.task.task_id)
                bundle = Path(child.deliverable_path)
                recorded = alias / bundle.relative_to(physical)
                with engine.store.transaction() as db:
                    db.execute("UPDATE tasks SET deliverable_path = ? WHERE task_id = ?", (str(recorded), child.task_id))
                self.assertEqual(self.run_task(engine, **args).checkpoint_id, first.checkpoint_id)
                moved = bundle.parent.with_name("moved-deliveries")
                bundle.parent.rename(moved)
                bundle.parent.symlink_to(moved, target_is_directory=True)
                with self.assertRaises(CachedDeliveryError):
                    self.run_task(engine, **args)
                self.assertEqual((len(d.calls), len(w.calls)), (1, 1))
                self.assertEqual(project.project_id, child.project_id)


class IdentityTests(unittest.TestCase):
    setUp = rc5.RC5StabilizationTests.setUp
    git = rc5.RC5StabilizationTests.git

    def test_project_errors_are_local_and_do_not_hide_active_aliases(self):
        store = StateStore(self.root / "identity.db")
        other = self.root.resolve() / "other"
        other.mkdir()
        offline = store.register_project(other, allowed_providers=["local"])
        ready = store.register_project(self.repo, allowed_providers=["local"])
        offline_session = store.create_director_session(offline.project_id, "local", Mode.SOLO)
        actual = Path.stat

        def fail_at(path, *args, **kwargs):
            if path == other:
                raise OSError(fault, "fixture")
            return actual(path, *args, **kwargs)

        for fault in (errno.EACCES, errno.ELOOP, errno.ESTALE, errno.EIO):
            with self.subTest(fault=fault), patch.object(Path, "stat", fail_at):
                found = store.get_project_by_path(self.repo)
                self.assertEqual((found.project_id, found.canonical_path, found.created_at),
                                 (ready.project_id, ready.canonical_path, ready.created_at))
                self.assertEqual(store.register_project(self.repo, allowed_providers=["local"]).project_id, ready.project_id)
                session = store.create_director_session(ready.project_id, "local", Mode.SOLO)
                store.release_session(session.session_id)
                with self.assertRaises(ProjectIdentityError):
                    store.get_project_by_path(other)
                with self.assertRaises(ProjectIdentityError):
                    store.create_director_session(offline.project_id, "local", Mode.SOLO)
        inode = store._directory_identity(self.repo)
        fault = errno.EACCES
        with store.transaction() as db:
            db.execute("UPDATE projects SET directory_identity = ? WHERE project_id = ?", (inode, offline.project_id))
        with patch.object(Path, "stat", fail_at), self.assertRaises(LeaseConflictError):
            store.create_director_session(ready.project_id, "local", Mode.SOLO)
        self.assertEqual(store.get_lease(offline.project_id).session_id, offline_session.session_id)

    def test_darwin_identity_migration_requires_proof_or_real_exit(self):
        store = StateStore(self.root / "lease.db")
        project = store.register_project(self.repo, allowed_providers=["local"])
        current = "darwin:fixture-boot:1795860000:123456"
        legacy = "Sat Nov 28 10:00:00 2026"
        self.assertIs(compare_process_identity(legacy, current), ProcessIdentity.UNKNOWN)
        self.assertIs(compare_process_identity(current, current), ProcessIdentity.MATCH)
        self.assertIs(compare_process_identity(current, current[:-1] + "7"), ProcessIdentity.REUSED)
        with subprocess.Popen([sys.executable, "-B", "-c", "import time; time.sleep(30)"]) as owner:
            try:
                session = store.create_director_session(project.project_id, "local", Mode.SOLO, pid=owner.pid)
                with store.transaction() as db:
                    db.execute("UPDATE leases SET owner_start_id = ?, owner_pid = NULL, pid = NULL WHERE project_id = ?",
                               (legacy, project.project_id))
                with patch.object(get_platform(), "process_start_id", return_value=current):
                    with self.assertRaises(LeaseConflictError):
                        store.transfer_director_lease(project.project_id, session.session_id, "other", reason="fixture")
                    with self.assertRaises(LeaseConflictError):
                        store.create_director_session(project.project_id, "other", Mode.SOLO)
                    store.reconcile_stale_leases(project_id=project.project_id)
                    self.assertEqual(store.get_lease(project.project_id).session_id, session.session_id)
                    self.assertIsNone(owner.poll())
            finally:
                owner.terminate()
                owner.wait(timeout=5)
        transferred = store.transfer_director_lease(project.project_id, session.session_id, "other", reason="fixture")
        self.assertEqual(transferred.fencing_token, session.fencing_token + 1)


class ProtectedDeliveryTests(unittest.TestCase):
    setUp = rc5.RC5StabilizationTests.setUp
    git = rc5.RC5StabilizationTests.git
    worktree = rc5.RC5StabilizationTests.worktree
    capture = rc5.RC5StabilizationTests.capture

    def test_protected_directory_and_missing_children_are_denied(self):
        handle = self.worktree()
        root = handle.worktree_path
        link = root / "proposal"
        for target in (".ssh", ".SSH/future", "nested/.ssh", ".git", ".env"):
            with self.subTest(target=target):
                link.symlink_to(target)
                with self.assertRaises(GitError):
                    self.capture(handle)
                self.assertTrue(link.is_symlink())
                link.unlink()
        (root / "ssh_notes").write_text("ordinary text")
        link.symlink_to("ssh_notes")
        bundle = self.capture(handle)
        self.assertEqual({x["path"] for x in verify_deliverable(bundle.deliverable_dir)["files"]},
                         {"proposal", "ssh_notes"})

    def test_package_link_is_rechecked_against_live_checkout_and_rollback_is_clean(self):
        handle = self.worktree()
        (handle.worktree_path / "proposal").symlink_to("existing_alias")
        bundle = self.capture(handle)
        (self.repo / "existing_alias").symlink_to("another_alias")
        (self.repo / "another_alias").symlink_to(".ssh")
        user_file = self.repo / "operator"
        user_file.write_text("preserved")
        self.assertTrue(verify_deliverable(bundle.deliverable_dir))
        with self.assertRaises(GitError):
            verify_deliverable(bundle.deliverable_dir, checkout_root=self.repo)
        with self.assertRaises(GitError):
            restore_deliverable(bundle.deliverable_dir, self.repo)
        self.assertFalse((self.repo / "proposal").is_symlink())
        self.assertEqual(user_file.read_text(), "preserved")

    def test_verify_and_restore_use_same_protected_path_and_content_checks(self):
        handle = self.worktree()
        (handle.worktree_path / "ordinary").write_text("safe")
        bundle = self.capture(handle).deliverable_dir
        original = verify_deliverable(bundle)
        for name, payload in ((".env", b"local fixture"), (".ssh", b"local fixture"),
                              ("ordinary", b"-----BEGIN PRIVATE KEY-----\nZmFrZQ==\n-----END PRIVATE KEY-----\n")):
            with self.subTest(path=name):
                manifest = {**original, "files": [{**original["files"][0], "path": name,
                                                   "size_bytes": len(payload),
                                                   "sha256": hashlib.sha256(payload).hexdigest()}]}
                raw = json.dumps(manifest).encode()
                (bundle / "manifest.json").write_bytes(raw)
                (bundle / "manifest.sha256").write_text(hashlib.sha256(raw).hexdigest())
                (bundle / "files" / name).write_bytes(payload)
                with self.assertRaises(GitError):
                    verify_deliverable(bundle)
                with self.assertRaises(GitError):
                    restore_deliverable(bundle, self.repo)
                self.assertFalse((self.repo / name).exists())


class PolicyTests(unittest.TestCase):
    setUp = rc5.RC5StabilizationTests.setUp
    git = rc5.RC5StabilizationTests.git
    engine = rc5.RC5StabilizationTests.engine
    run_task = rc5.RC5StabilizationTests.run_task

    def test_redaction_covers_opaque_fields_and_rendered_objects_with_typed_counters(self):
        payload = {
            "secret_key": "fixture opaque", "secretKey": ["fixture opaque"],
            "auth_token_value": {"data": "fixture opaque"}, "path": Path("/example/token=fixture_value"),
            "error": RuntimeError("Authorization: Signature fixture-signature"),
            "fencing_token": 15, "token_count": 27, "auth_profile": "local",
        }
        safe = redact_data(payload)
        stored = json.dumps(safe)
        for marker in ("fixture opaque", "fixture_value", "fixture-signature"):
            self.assertNotIn(marker, stored)
        self.assertEqual((safe["fencing_token"], safe["token_count"], safe["auth_profile"]), (15, 27, "local"))
        headers = ("Token opaque", "ApiKey opaque", "Basic tiny", "Digest realm=local, response=opaque",
                   "Custom opaque", 'Custom opaque "quoted"')
        for value in headers:
            with self.subTest(value=value):
                encoded = json.dumps({"Authorization": value, "status": 403})
                self.assertEqual(json.loads(redact_secrets(encoded)), {"Authorization": "[REDACTED]", "status": 403})
                self.assertEqual(redact_secrets(f"Proxy-Authorization: {value}\nStatus: 403"),
                                 "Proxy-Authorization: [REDACTED]\nStatus: 403")
        self.assertEqual(redact_secrets('Authorization: "signed" fixture-opaque\n  folded fixture'),
                         "Authorization: [REDACTED]")

    def test_director_prompt_redacts_sensitive_branch_and_retains_safe_prefix(self):
        branch = "work/" + "sk-ant-" + "a" * 16
        self.git(self.repo, "switch", "-c", branch)
        prompts = []
        adapter = FakeAdapter("d", dynamic_handler=lambda req, _: (
            prompts.append(req.prompt) or FakeScriptStep(stdout="fixture")
        ))
        engine = self.engine(adapter)
        self.assertEqual(self.run_task(engine).task.status, TaskStatus.SUCCEEDED)
        self.assertNotIn(branch, prompts[0])
        self.assertIn("work/[REDACTED_ANTHROPIC_KEY]", prompts[0])

    def test_proactive_and_routing_use_same_scoped_pool_and_reserve(self):
        router = QuotaRouter(GlobalConfig())
        pool = "local:shared"
        pool_map = {"peer": pool, "d": pool}
        no_telemetry = router.evaluate_proactive_handover("d", None)
        self.assertEqual((no_telemetry.action, no_telemetry.usable_pct), ("unknown", None))
        low = replace(rc5.quota("peer", 12), quota_pool=pool)
        views = {"peer": low, "d": replace(rc5.quota("d", 90), quota_pool=pool)}
        reserves = {"d": 8}
        settings = dict(project_reserves=reserves, snapshots=views, quota_pools=pool_map)
        active = router.evaluate_proactive_handover("d", **settings)
        dispatch = router.select_provider(allowed_providers=["d"], available_adapters={"d"}, **settings)
        self.assertEqual((active.action, active.usable_pct, dispatch.candidates[0]["usable_pct"]),
                         ("prepare_handover", 4, 4))
        critical = router.evaluate_proactive_handover("d", priority=TaskPriority.CRITICAL, **settings)
        self.assertEqual(critical.usable_pct, 12)
        views["peer"] = replace(rc5.quota("peer", 12), quota_pool="old:scope")
        self.assertEqual(router.evaluate_proactive_handover("d", **settings).usable_pct, 82)
        views["peer"] = replace(rc5.quota("peer", 0), quota_pool="old:scope")
        self.assertEqual(router.evaluate_proactive_handover("d", **settings).action, "unavailable")

    def test_terminal_error_evidence_falls_back_only_when_blank(self):
        def result(stdout, stderr="", code=1):
            return ProcessResult(returncode=code, stdout=stdout, stderr=stderr, timed_out=False,
                                 canceled=False, duration_seconds=0.1, pid=7)

        for adapter in (ClaudeAdapter(), AgyAdapter()):
            blank = json.dumps({"type": "result", "status": "error", "subtype": "error_during_execution",
                                "is_error": True, "result": ""})
            denied = adapter.parse_output(result(blank, "429 rate limit. Retry-After: 2 min", code=0))
            self.assertEqual((denied.ok, denied.error_kind, denied.retry_after_seconds),
                             (False, ErrorKind.QUOTA_EXHAUSTED, 120))
            explicit = adapter.parse_output(result(blank.replace('""', '"invalid api key"'), "429 rate limit"))
            self.assertEqual(explicit.error_kind, ErrorKind.AUTH_REQUIRED)
        lines = ['{"type":"thread.started","thread_id":"t"}',
                 '{"type":"error","message":"429 Retry-After: 3h"}',
                 '{"type":"turn.failed","error":{"message":"Turn failed"}}']
        codex = CodexAdapter().parse_output(result("\n".join(lines)))
        self.assertEqual((codex.error_kind, codex.retry_after_seconds), (ErrorKind.QUOTA_EXHAUSTED, 10800))
        for kind in ("error_unknown", "error.network"):
            observer = CodexTurnEvidence()
            observer.feed(json.dumps({"type": kind, "message": "failed"}))
            observer.feed('{"type":"turn.completed","usage":{}}')
            self.assertFalse(observer.result()[0])
        for hint, expected in (("Retry-After: 0", 1), ("Retry-After: 5 min", 300),
                               ("try again in 2 hours", 7200), ("Retry-After: " + "9" * 5000, 86400),
                               ("Retry-After: 3.4", None), ("Retry-After: 3xyz", None)):
            with self.subTest(hint=hint[:40]):
                self.assertEqual(extract_retry_after_seconds(hint), expected)

    def test_timeout_replay_uses_persisted_policy_and_rejects_explicit_change(self):
        director = FakeAdapter("d", quota_snapshot=rc5.quota("d", 0))
        engine = self.engine(director)
        task = self.run_task(engine, timeout_seconds=45, idempotency_key="paused").task
        self.assertEqual(task.status, TaskStatus.PAUSED_QUOTA)
        director.set_quota_snapshot(rc5.quota("d", 90))
        with self.assertRaises(PolicyViolationError):
            self.run_task(engine, timeout_seconds=46, idempotency_key="paused")
        replay = self.run_task(engine, idempotency_key="paused").task
        self.assertEqual((replay.task_id, replay.timeout_seconds, replay.status), (task.task_id, 45, TaskStatus.SUCCEEDED))
        self.assertEqual(len(director.calls), 1)

    def test_team_key_collision_rejects_all_workers_and_claims_survive_queue(self):
        director = FakeAdapter("d", quota_snapshot=rc5.quota("d", 90))
        worker = FakeAdapter("w", quota_snapshot=rc5.quota("w", 90))
        engine = self.engine(director, worker)
        self.run_task(engine, director_provider="d", idempotency_key="claimed")
        with self.assertRaises(TaskAdmissionError):
            self.run_task(engine, director_provider="d", idempotency_key="team",
                          subtasks=[SubtaskSpec("First", "w"), SubtaskSpec("Later", "w", idempotency_key="claimed")])
        self.assertFalse(worker.calls)
        self.assertEqual(len(director.calls), 1)
        director.set_quota_snapshot(rc5.quota("d", 0))
        worker.set_quota_snapshot(rc5.quota("w", 0))
        first = self.run_task(engine, idempotency_key="team",
                              subtasks=[SubtaskSpec("First", "w", idempotency_key="later")])
        self.assertEqual(first.task.status, TaskStatus.PAUSED_QUOTA)
        with self.assertRaises(TaskAdmissionError):
            self.run_task(engine, idempotency_key="later")
        director.set_quota_snapshot(rc5.quota("d", 90))
        worker.set_quota_snapshot(rc5.quota("w", 90))
        replay, = engine.resume_project(self.repo, force=True)
        self.assertEqual(replay.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(len(worker.calls), 1)

    def test_legacy_null_spec_cannot_be_rebound_to_new_recipe(self):
        engine = self.engine(FakeAdapter("d"))
        project = engine.require_project(self.repo)
        session = engine.store.create_director_session(project.project_id, "d", Mode.SOLO)
        args = dict(project_id=project.project_id, session_id=session.session_id, director_provider="d",
                    assigned_provider="d", role=Role.DIRECTOR, mode=Mode.SOLO, description="legacy",
                    working_dir=str(self.repo), idempotency_key="legacy")
        original, _ = engine.store.create_task(**args)
        same, created = engine.store.create_task(**args)
        self.assertEqual(same, original)
        self.assertFalse(created)
        with self.assertRaises(TaskAdmissionError):
            engine.store.create_task(**args, execution_spec={"version": 1})
        self.assertIsNone(engine.store.get_task(original.task_id).execution_spec)

    def test_config_and_capabilities_fail_closed_at_boundaries(self):
        for field in ("default_timeout_seconds", "max_retries", "max_delegation_depth",
                      "max_concurrent_tasks", "max_output_bytes"):
            with self.subTest(field=field):
                self.assertEqual(getattr(GlobalConfig.from_dict({field: MAX_SQLITE_INTEGER}), field),
                                 MAX_SQLITE_INTEGER)
                for value in (-1, True, 1.0, MAX_SQLITE_INTEGER + 1):
                    with self.assertRaises(ValueError):
                        GlobalConfig.from_dict({field: value})
        paths = resolve_paths(self.root / "checked-config")
        with self.assertRaises(ValueError):
            save_global_config(paths, GlobalConfig(max_retries=MAX_SQLITE_INTEGER + 1))
        self.assertFalse(paths.config_file.exists())
        router = QuotaRouter(GlobalConfig())
        args = dict(allowed_providers=["d"], available_adapters={"d"}, required_capabilities={"director_capable"},
                    snapshots={})
        self.assertIsNone(router.select_provider(**args).selected_provider)
        self.assertIsNone(router.select_provider(**args, capabilities_map={}).selected_provider)
        self.assertEqual(router.select_provider(**args, capabilities_map={"d": FakeAdapter("d").capabilities()})
                         .selected_provider, "d")

    def test_dirty_worktree_keeps_unavailable_class_and_user_files(self):
        engine = self.engine(FakeAdapter("d"), FakeAdapter("w"))
        admit = engine._admit_launch

        def disable(provider, *args, **kwargs):
            if provider == "w":
                for marker in engine.paths.worktrees_dir.rglob(".git"):
                    (marker.parent / "local.txt").write_text("operator fixture")
                engine.disable_adapter(provider, persist=False)
            return admit(provider, *args, **kwargs)

        with patch.object(engine, "_admit_launch", side_effect=disable):
            result = self.run_task(engine, director_provider="d", permission_scope=WRITE,
                                   subtasks=[SubtaskSpec("File work", "w", permission_scope=WRITE)])
        child, = engine.store.list_child_tasks(result.task.task_id)
        self.assertEqual((result.task.status, result.task.error_kind), (TaskStatus.NEEDS_REVIEW, ErrorKind.PROCESS_ERROR))
        self.assertEqual(child.error_kind, ErrorKind.PROCESS_ERROR)
        self.assertEqual((Path(child.worktree_path) / "local.txt").read_text(), "operator fixture")
        self.assertEqual(engine.store.count_attempts(child.task_id), 0)

    def test_removed_paid_environment_values_cannot_be_reintroduced(self):
        banned = ("CODEX_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX")
        env = build_sanitized_env(env_overrides={name: "fixture" for name in banned} | {"LC_ALL": "C"})
        self.assertFalse(set(banned) & env.keys())
        self.assertEqual(env["LC_ALL"], "C")

    def test_purge_writes_no_bytecode_and_does_not_follow_owned_root_symlink(self):
        source = self.root / "source fixture"
        checkout = Path(__file__).resolve().parents[1]
        source.mkdir()
        for name in ("src", "scripts"):
            shutil.copytree(checkout / name, source / name,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        physical = self.root / "physical home"
        physical.mkdir()
        home = self.root / "home alias"
        home.symlink_to(physical, target_is_directory=True)
        env = {"HOME": str(home), "XDG_STATE_HOME": str(home / "state"),
               "PATH": installer_path(self.root), "LC_ALL": "C"}
        install = subprocess.run(["bash", str(source / "scripts/install.sh")], env=env,
                                 capture_output=True, text=True)
        self.assertEqual(install.returncode, 0, install.stderr)
        wrapper = physical / ".local/bin/oksoko"
        self.assertTrue(wrapper.exists())
        protected = self.root / "operator files"
        protected.mkdir()
        (protected / "keep").write_text("mine")
        state = physical / "state/oksoko"
        state.rename(state.with_name("generated-state"))
        state.symlink_to(protected, target_is_directory=True)
        args = ["bash", str(source / "scripts/uninstall.sh"), "--purge-state"]
        refused = subprocess.run(args, env=env, capture_output=True, text=True)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("Oksoko state purge refused: Refusing to use unverified state directories", refused.stderr)
        self.assertTrue(wrapper.exists())
        self.assertEqual((protected / "keep").read_text(), "mine")
        state.unlink()
        uninstall = subprocess.run(args, env=env, capture_output=True, text=True)
        self.assertEqual(uninstall.returncode, 0, uninstall.stderr)
        self.assertFalse(wrapper.exists())
        self.assertFalse(list(source.rglob("*.pyc")))
