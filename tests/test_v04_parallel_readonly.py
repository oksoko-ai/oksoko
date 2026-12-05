"""Offline tests for concurrent project readers and exclusive director fencing."""

import hashlib
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine
from oksoko.mcp_server import OksokoMCPServer
from oksoko.models import Mode, PermissionScope, Role, TaskStatus
from oksoko.store import EXTERNAL_DIRECTOR_PROVIDER, SHARED_READ_DIRECTOR, FencingTokenError, LeaseConflictError


class ParallelReadOnlyTests(unittest.TestCase):
    providers = ("claude", "codex", "agy")

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": ""}))
        self.path = root / "project"
        self.path.mkdir()
        self.ready = None
        registry = AdapterRegistry([FakeAdapter(name, dynamic_handler=self.run_fake) for name in self.providers])
        self.engine = OksokoEngine(paths=resolve_paths(root / "state"), registry=registry)
        self.project_id = self.engine.init_project(self.path, allowed_providers=list(self.providers)).project_id
        self.store = self.engine.store

    def run_fake(self, _request, _call_number):
        if self.ready is not None:
            self.ready.wait(timeout=15)
        return FakeScriptStep(stdout="Review complete")

    def run_task(self, provider="claude", scope=PermissionScope.READ_ONLY, *, mode=Mode.SOLO, **kwargs):
        return self.engine.run_managed_task(
            project_path=self.path, prompt=f"Review with {provider}", director_provider=provider,
            mode=mode, permission_scope=scope, **kwargs,
        )

    def acquire(self, provider="claude", mode=Mode.SOLO, **kwargs):
        return self.store.acquire_shared_read_session(self.project_id, provider, mode, **kwargs)

    def lease(self):
        return self.store.get_lease(self.project_id)

    def test_three_solo_readers_overlap(self):
        def check_ownership():
            self.assertEqual(self.lease().provider, SHARED_READ_DIRECTOR)
            self.assertCountEqual(self.store.active_shared_read_providers(self.project_id), self.providers)
            for provider in self.providers:
                _, active = self.store.task_status_by_key(self.project_id, provider)
                self.assertTrue(active)

        self.ready = threading.Barrier(3, action=check_ownership)
        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = [executor.submit(self.run_task, name, idempotency_key=name) for name in self.providers]
            outcomes = [future.result(timeout=25) for future in futures]
        self.assertEqual([outcome.task.status for outcome in outcomes], [TaskStatus.SUCCEEDED] * 3)
        self.assertEqual({outcome.session.parent_session_id for outcome in outcomes}, {self.lease().session_id})
        self.assertFalse(self.lease().active)
        self.assertEqual(self.store.get_session(self.lease().session_id).status, "completed")

    def test_external_jobs_overlap_through_managed_worker_execution(self):
        description = "Review the project"
        digest = hashlib.sha256(description.encode()).hexdigest()
        jobs = []
        for provider in self.providers:
            binding = {"project_id": self.project_id, "owner_fingerprint": "a" * 64, "worker_profile": provider}
            receipt = self.store.reserve_external_job(**binding, request_id=provider, request_sha256=digest)
            binding["job_id"] = receipt["job_id"]
            _, claimed = self.store.claim_external_job(**binding, request_sha256=digest)
            self.assertTrue(claimed)
            jobs.append(binding)

        def check_ownership():
            self.assertEqual(self.store.active_shared_read_providers(self.project_id), [EXTERNAL_DIRECTOR_PROVIDER] * 3)
            for job in jobs:
                _, active = self.store.task_status_by_key(self.project_id, job["job_id"])
                self.assertTrue(active)

        self.ready = threading.Barrier(3, action=check_ownership)
        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = [
                executor.submit(self.engine.dispatch_external_job, project_path=self.path, job_id=job["job_id"],
                                worker=job["worker_profile"], description=description)
                for job in jobs
            ]
            for future in futures:
                future.result(timeout=25)
        for job in jobs:
            receipt = self.store.get_external_job_receipt(**job)
            self.assertEqual(receipt["status"], "succeeded", receipt)
            self.assertEqual(receipt["authorized_launches"], 1)
        self.assertFalse(self.lease().active)

    def test_exclusive_and_shared_sessions_block_each_other(self):
        reader = self.acquire()
        for mode, scope, side_effects in (
            (Mode.SOLO, PermissionScope.WORKSPACE_WRITE, False),
            (Mode.TEAM, PermissionScope.READ_ONLY, False),
            (Mode.SOLO, PermissionScope.READ_ONLY, True),
        ):
            with self.subTest(mode=mode, scope=scope, side_effects=side_effects):
                with self.assertRaises(LeaseConflictError):
                    self.run_task(scope=scope, mode=mode, has_external_side_effects=side_effects)
        for provider in ("codex", "deliverable-restore"):
            with self.assertRaises(LeaseConflictError):
                self.store.create_director_session(self.project_id, provider, Mode.SOLO,
                                                   permission_scope=PermissionScope.WORKSPACE_WRITE)
        with self.assertRaises(FencingTokenError):
            self.store.delivery_applied(reader, "unused-task", "unused-digest", None)
        self.store.release_session(reader.session_id)

        writer = self.store.create_director_session(
            self.project_id, "codex", Mode.SOLO, permission_scope=PermissionScope.WORKSPACE_WRITE,
        )
        with self.assertRaises(LeaseConflictError):
            self.run_task()
        with self.assertRaises(LeaseConflictError):
            self.acquire()
        self.assertTrue(self.lease().active)
        self.store.release_session(writer.session_id)

    def test_capacity_chat_scope_and_renewal(self):
        with self.assertRaises(ValueError):
            self.acquire(permission_scope=PermissionScope.WORKSPACE_WRITE)
        with self.assertRaises(ValueError):
            self.acquire(max_parallel_readers=0)
        self.engine.update_project_config(self.path, max_parallel_workers=2)
        chat = self.acquire(mode=Mode.CHAT)
        reader = self.acquire("codex")
        self.assertEqual(chat.permission_scope, PermissionScope.CHAT_ONLY)
        with self.assertRaisesRegex(LeaseConflictError, r"max concurrent read-only sessions \(2\)"):
            self.run_task("agy", PermissionScope.CHAT_ONLY, mode=Mode.CHAT)
        with self.assertRaisesRegex(LeaseConflictError, r"max concurrent read-only sessions \(2\)"):
            self.acquire("agy", max_parallel_readers=2)
        for session in (chat, reader):
            self.store.verify_director_lease(self.project_id, session.session_id, session.fencing_token)
        with self.assertRaises(FencingTokenError):
            self.store.verify_director_lease(self.project_id, self.lease().session_id, reader.fencing_token)
        before = self.lease()
        with self.store.transaction() as tx:
            tx.execute("UPDATE sessions SET updated_at = ? WHERE session_id = ?", ("2000-01-01T00:00:00Z", reader.session_id))
        self.store.renew_execution_lease(reader.session_id, ttl_seconds=7200)
        renewed = self.lease()
        self.assertGreater(renewed.expires_at, before.expires_at)
        self.assertEqual(self.store.get_session(reader.session_id).updated_at, renewed.heartbeat_at)

        self.store.release_session(chat.session_id)
        self.assertTrue(self.lease().active)
        outcome = self.run_task("agy", PermissionScope.CHAT_ONLY, mode=Mode.CHAT)
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(outcome.session.permission_scope, PermissionScope.CHAT_ONLY)
        self.assertEqual(outcome.session.parent_session_id, reader.parent_session_id)
        self.store.release_session(reader.session_id)
        self.assertFalse(self.lease().active)

    def test_partial_crash_recovery_only_reaps_dead_member_and_its_workers(self):
        live_pids = {900001, 900002}
        alive = live_pids.__contains__
        first = self.acquire(mode=Mode.TEAM, pid=900001, pid_alive_fn=alive)
        second = self.acquire("codex", Mode.TEAM, pid=900002, pid_alive_fn=alive)
        workers = [
            self.store.create_worker_session(self.project_id, session.session_id, session.fencing_token, "agy")
            for session in (first, second)
        ]
        tasks = []
        for owner, worker in zip((first, second), workers):
            task, _ = self.store.create_task(
                project_id=self.project_id, session_id=worker.session_id, director_provider=owner.provider,
                assigned_provider="agy", role=Role.WORKER, mode=Mode.TEAM,
                description="Read project files", working_dir=str(self.path),
            )
            self.store.transition_task(task.task_id, TaskStatus.RUNNING,
                                       expected_session_id=owner.session_id, expected_fencing_token=owner.fencing_token)
            self.store.record_attempt_start(task.task_id, worker.session_id, "agy", 1, pid=None)
            tasks.append(task)
        live_pids.remove(first.pid)
        with patch("oksoko.store.default_pid_alive", alive):
            self.assertEqual(self.store.inspect_stale_leases(self.project_id), [])
        with self.assertRaises(LeaseConflictError):
            self.store.create_director_session(self.project_id, "agy", Mode.SOLO, pid_alive_fn=alive)
        with patch.object(self.store, "_stop_session_groups", wraps=self.store._stop_session_groups) as stop:
            self.store.reconcile_stale_leases(pid_alive_fn=alive)
        self.assertEqual([call.args[1] for call in stop.call_args_list], [first.session_id])
        self.assertEqual(self.store.get_session(first.session_id).status, "failed")
        self.assertEqual(self.store.get_session(workers[0].session_id).status, "failed")
        self.assertEqual(self.store.get_session(workers[1].session_id).status, "active")
        self.assertEqual(self.store.list_attempts(tasks[0].task_id)[0]["status"], "failed")
        self.assertEqual(self.store.list_attempts(tasks[1].task_id)[0]["status"], "running")
        self.assertEqual(self.store.get_task(tasks[0].task_id).status, TaskStatus.PENDING)
        self.assertEqual(self.store.get_task(tasks[1].task_id).status, TaskStatus.RUNNING)
        self.store.verify_director_lease(self.project_id, second.session_id, second.fencing_token)
        self.assertTrue(self.lease().active)
        self.assertEqual(self.lease().owner_pid, second.pid)
        self.assertEqual(self.store.get_session(self.lease().session_id).pid, second.pid)

        live_pids.clear()
        with patch("oksoko.store.default_pid_alive", alive):
            self.assertEqual([finding["kind"] for finding in self.store.inspect_stale_leases(self.project_id)],
                             ["stale_lease"])
        self.store.reconcile_stale_leases(pid_alive_fn=alive)
        self.assertEqual(self.store.get_session(second.session_id).status, "failed")
        self.assertEqual(self.store.get_session(workers[1].session_id).status, "failed")
        self.assertEqual(self.store.get_session(self.lease().session_id).status, "failed")
        self.assertFalse(self.lease().active)

    def test_acquisition_reclaims_stale_pools_with_fresh_fencing(self):
        first = self.acquire(mode=Mode.TEAM, pid=900001, pid_alive_fn=lambda _: True)
        child = self.store.create_worker_session(self.project_id, first.session_id, first.fencing_token, "agy")
        second = self.acquire("codex", pid_alive_fn=lambda _: False)
        self.assertEqual(self.store.get_session(first.session_id).status, "failed")
        self.assertEqual(self.store.get_session(child.session_id).status, "failed")
        self.assertEqual(self.store.get_session(first.parent_session_id).status, "completed")
        self.assertGreater(second.fencing_token, first.fencing_token)

        with self.assertRaises(LeaseConflictError):
            self.store.create_director_session(self.project_id, "agy", Mode.SOLO,
                                               pid_alive_fn=lambda _: False, reclaim_stale=False)
        writer = self.store.create_director_session(self.project_id, "agy", Mode.SOLO, pid_alive_fn=lambda _: False)
        self.assertEqual(self.store.get_session(second.session_id).status, "failed")
        self.assertEqual(self.store.get_session(second.parent_session_id).status, "failed")
        self.assertGreater(writer.fencing_token, second.fencing_token)
        replacement = self.acquire(pid_alive_fn=lambda _: False)
        self.assertGreater(replacement.fencing_token, writer.fencing_token)
        self.assertEqual(self.store.get_session(writer.session_id).status, "failed")
        self.store.release_session(replacement.session_id)

    def test_shared_failover_rebinds_task_and_preserves_sibling_fence(self):
        first = self.acquire()
        sibling = self.acquire("codex", Mode.TEAM)
        worker = self.store.create_worker_session(self.project_id, sibling.session_id, sibling.fencing_token, "agy")
        task, _ = self.store.create_task(
            project_id=self.project_id, session_id=first.session_id, director_provider="claude",
            assigned_provider="claude", role=Role.DIRECTOR, mode=Mode.SOLO,
            description="Review project", working_dir=str(self.path),
        )
        lease = self.lease()
        replacement = self.store.transfer_director_lease(
            self.project_id, first.session_id, "agy", "Test failover", rebind_task_id=task.task_id,
        )
        self.assertEqual(self.lease(), lease)
        self.assertEqual(replacement.parent_session_id, sibling.parent_session_id)
        self.assertEqual(replacement.fencing_token, sibling.fencing_token)
        self.assertEqual(self.store.get_task(task.task_id).session_id, replacement.session_id)
        self.assertEqual(self.store.get_session(first.session_id).status, "handed_over")
        with self.assertRaises(FencingTokenError):
            self.store.verify_director_lease(self.project_id, first.session_id, first.fencing_token)
        self.store.release_session(replacement.session_id)
        self.store.verify_director_lease(self.project_id, sibling.session_id, sibling.fencing_token)
        self.assertEqual(self.store.get_session(worker.session_id).status, "active")
        self.store.release_session(sibling.session_id)
        self.assertEqual(self.store.get_session(worker.session_id).status, "failed")
        self.assertFalse(self.lease().active)

    def test_mcp_status_hides_external_only_shared_pool(self):
        external = self.acquire(EXTERNAL_DIRECTOR_PROVIDER, Mode.TEAM)
        server = OksokoMCPServer(self.engine, bound_project_path=self.path, read_only=True)
        server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})

        def status():
            reply = server.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "oksoko_status", "arguments": {"project_path": str(self.path)}},
            })
            self.assertFalse(reply["result"]["isError"], reply)
            return json.loads(reply["result"]["content"][0]["text"])

        self.assertIsNone(status()["lease"])
        local = self.acquire()
        self.assertEqual(status()["lease"], {"active": True, "provider": SHARED_READ_DIRECTOR})
        self.store.release_session(local.session_id)
        self.assertIsNone(status()["lease"])
        self.store.release_session(external.session_id)
        self.assertIsNone(status()["lease"])
