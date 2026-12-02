"""Deterministic TEAM worker admission, ordering, cancellation and recovery tests."""

from __future__ import annotations

import subprocess
import sys
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import GlobalConfig, load_global_config, resolve_paths
from oksoko.core import OksokoEngine, SubtaskSpec
from oksoko.models import Mode, PermissionScope, Role, TaskStatus
from oksoko.platform import get_platform
from oksoko.store import WorkerCapacityFull


class TeamWorkerPoolTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.paths = resolve_paths(self.root / "state")
        self.project = self.root / "project"
        self.project.mkdir()
        self.director = FakeAdapter("director", dynamic_handler=lambda req, _: FakeScriptStep(stdout=req.prompt))
        self.events = {name: threading.Event() for name in ("first", "second")}
        self.exited = {name: threading.Event() for name in self.events}
        self.trace = []
        self.executor = ThreadPoolExecutor(max_workers=2)
        self.addCleanup(self.executor.shutdown)
        for name in self.events:
            self.addCleanup(self.release, name)

    def release(self, name):
        (self.root / f"release-{name}").touch()

    def engine(self, *, shared_pool=False, config=None, first_step=None, second_step=None, project=None):
        registry = AdapterRegistry([self.director])
        for name, step in (("first", first_step), ("second", second_step)):
            adapter = FakeAdapter(name, script=[step or FakeScriptStep(stdout=name)])
            build = adapter.build_command
            path = self.root / f"release-{name}"

            def controlled_command(request, build=build, path=path):
                argv = build(request)
                argv[-1] = (
                    "import pathlib, time\n"
                    f"while not pathlib.Path({str(path)!r}).exists(): time.sleep(0.01)\n"
                ) + argv[-1]
                return argv

            adapter.build_command = controlled_command
            profile = adapter.default_profile()
            registry.register(adapter, profile=replace(profile, quota_pool="shared") if shared_pool else profile)
        eng = OksokoEngine(paths=self.paths, registry=registry, config=config)
        eng.init_project(project or self.project, allowed_providers=registry.names(), auto_failover=False)
        real_run = eng.runner.run

        def record_process(argv, **kwargs):
            name = next((name for name in self.events if kwargs["log_name"].endswith("-" + name)), None)
            if name is None:
                return real_run(argv, **kwargs)
            on_start = kwargs["on_start"]

            def register(pid):
                authorize = on_start(pid)

                def launch(*args):
                    authorize(*args)
                    self.trace.append(("start", name))
                    self.events[name].set()

                return launch

            try:
                return real_run(argv, **{**kwargs, "on_start": register})
            finally:
                self.trace.append(("exit", name))
                self.exited[name].set()

        eng.runner.run = record_process
        return eng

    def start(self, eng, *, project=None, providers=("first", "second"), scope=PermissionScope.READ_ONLY):
        return self.executor.submit(
            eng.run_managed_task,
            project_path=project or self.project, prompt="Summarize workers", director_provider="director",
            permission_scope=scope, idempotent=True,
            subtasks=[SubtaskSpec(f"Review {name}", provider=name, permission_scope=scope) for name in providers],
        )

    def wait_for_start(self, name):
        self.assertTrue(self.events[name].wait(10), f"{name} did not launch. Trace {self.trace}")

    def test_different_pools_overlap_and_results_follow_recipe_order(self):
        eng = self.engine()
        future = self.start(eng)
        self.wait_for_start("first")
        self.wait_for_start("second")
        parent = eng.store.list_tasks(role=Role.DIRECTOR)[0]
        self.assertEqual(len(eng.store.get_active_attempt_pgids(parent.task_id)), 2)
        self.release("second")
        self.assertTrue(self.exited["second"].wait(10))
        self.release("first")
        result = future.result(15)
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual([worker["provider"] for worker in result.worker_results], ["first", "second"])
        self.assertLess(result.final_output.index("stdout:\nfirst"), result.final_output.index("stdout:\nsecond"))

    def assert_serial(self, eng):
        future = self.start(eng)
        self.wait_for_start("first")
        self.release("first")
        self.wait_for_start("second")
        self.release("second")
        self.assertEqual(future.result(15).task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(self.trace, [("start", "first"), ("exit", "first"), ("start", "second"), ("exit", "second")])

    def test_shared_pool_serializes_different_provider_names(self):
        self.assert_serial(self.engine(shared_pool=True))

    def test_global_cap_one_uses_sequential_path(self):
        self.assert_serial(self.engine(config=GlobalConfig(max_parallel_workers=1)))

    def test_global_cap_one_preserves_legacy_early_stop(self):
        eng = self.engine(config=GlobalConfig(max_parallel_workers=1),
                          first_step=FakeScriptStep(returncode=1, stderr="worker failed"))
        future = self.start(eng)
        self.wait_for_start("first")
        self.release("first")
        result = future.result(15)
        self.assertEqual(result.task.status, TaskStatus.FAILED)
        self.assertEqual([worker["provider"] for worker in result.worker_results], ["first"])
        self.assertEqual(eng.registry.get("second").calls, [])

    def test_project_can_reduce_global_cap(self):
        eng = self.engine()
        eng.update_project_config(self.project, max_parallel_workers=1)
        self.assert_serial(eng)

    def test_pool_cap_can_allow_two_workers(self):
        eng = self.engine(shared_pool=True, config=GlobalConfig(max_parallel_workers_per_pool=2))
        future = self.start(eng)
        self.wait_for_start("first")
        self.wait_for_start("second")
        self.release("first")
        self.release("second")
        self.assertEqual(future.result(15).task.status, TaskStatus.SUCCEEDED)

    def test_shared_pool_exhaustion_reaches_waiting_sibling(self):
        eng = self.engine(shared_pool=True, first_step=FakeScriptStep(returncode=1, stderr="429 quota exceeded"))
        future = self.start(eng)
        self.wait_for_start("first")
        self.release("first")
        result = future.result(15)
        self.assertEqual(result.task.status, TaskStatus.PAUSED_QUOTA)
        self.assertEqual([worker["status"] for worker in result.worker_results], [TaskStatus.PAUSED_QUOTA.value] * 2)
        self.assertEqual(eng.registry.get("second").calls, [])

    def assert_cross_project_limit(self, *, shared_pool, config, reservation):
        first_engine = self.engine(shared_pool=shared_pool, config=config)
        second_project = self.root / "other"
        second_project.mkdir()
        second_engine = self.engine(shared_pool=shared_pool, config=config, project=second_project)
        blocked = threading.Event()
        reserve = getattr(second_engine.store, reservation)

        def observe_capacity(*args, **kwargs):
            try:
                return reserve(*args, **kwargs)
            except WorkerCapacityFull:
                blocked.set()
                raise

        setattr(second_engine.store, reservation, observe_capacity)
        first = self.start(first_engine, providers=("first",))
        self.wait_for_start("first")
        second = self.start(second_engine, project=second_project, providers=("second",))
        self.assertTrue(blocked.wait(10))
        self.release("first")
        self.wait_for_start("second")
        self.release("second")
        self.assertEqual(first.result(15).task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(second.result(15).task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(self.trace, [("start", "first"), ("exit", "first"), ("start", "second"), ("exit", "second")])

    def test_pool_limit_is_shared_by_separate_engines(self):
        self.assert_cross_project_limit(shared_pool=True, config=GlobalConfig(), reservation="record_attempt_start")

    def test_global_limit_is_shared_by_separate_engines(self):
        self.assert_cross_project_limit(shared_pool=False, config=GlobalConfig(max_parallel_workers=1),
                                        reservation="create_worker_session")

    def test_failed_worker_leaves_sibling_delivery_intact(self):
        for args in (("init", "-q"), ("-c", "user.email=fixture@example.com", "-c", "user.name=Fixture",
                                      "commit", "-q", "--allow-empty", "-m", "base")):
            subprocess.run(["git", *args], cwd=self.project, check=True)
        eng = self.engine(first_step=FakeScriptStep(returncode=1, stderr="worker failed"),
                          second_step=FakeScriptStep(write_file=("worker.txt", "verified change\n")))
        future = self.start(eng, scope=PermissionScope.WORKSPACE_WRITE)
        self.wait_for_start("first")
        self.wait_for_start("second")
        self.release("first")
        self.assertTrue(self.exited["first"].wait(10))
        self.release("second")
        result = future.result(15)
        self.assertEqual(result.task.status, TaskStatus.NEEDS_REVIEW)
        failed, succeeded = result.worker_results
        self.assertEqual(failed["status"], TaskStatus.NEEDS_REVIEW.value)
        self.assertEqual(succeeded["status"], TaskStatus.SUCCEEDED.value)
        delivery = eng.inspect_deliverable(self.project, succeeded["task_id"])
        self.assertEqual(delivery["manifest"]["files"][0]["path"], "worker.txt")

    def test_cancel_parent_drains_both_process_groups_and_skips_pending(self):
        eng = self.engine()
        future = self.start(eng, providers=("first", "second", "first"))
        self.wait_for_start("first")
        self.wait_for_start("second")
        parent = eng.store.list_tasks(role=Role.DIRECTOR)[0]
        pgids = eng.store.get_active_attempt_pgids(parent.task_id)
        self.assertEqual(len(pgids), 2)
        # A separate engine can cancel using durable process records alone.
        other = OksokoEngine(paths=self.paths)
        self.assertEqual(other.cancel_task(parent.task_id, project_path=self.project).status, TaskStatus.CANCELED)
        result = future.result(15)
        self.assertEqual(result.task.status, TaskStatus.CANCELED)
        self.assertEqual(len(result.worker_results), 2)
        self.assertTrue(all(worker["status"] == TaskStatus.CANCELED.value for worker in result.worker_results))
        self.assertEqual(eng.store.get_active_attempt_pgids(parent.task_id), [])
        self.assertTrue(all(not get_platform().is_process_group_alive(pgid) for pgid in pgids))

    def test_reconciliation_reclaims_two_running_worker_attempts(self):
        eng = self.engine()
        store = eng.store
        project = eng.require_project(self.project)
        session = store.create_director_session(project.project_id, "director", Mode.TEAM)
        fence = dict(expected_session_id=session.session_id, expected_fencing_token=session.fencing_token)
        common = dict(project_id=project.project_id, director_provider="director", mode=Mode.TEAM,
                      working_dir=str(self.project))
        parent, _ = store.create_task(
            **common, session_id=session.session_id, assigned_provider="director", role=Role.DIRECTOR,
            description="Interrupted TEAM task",
        )
        store.transition_task(parent.task_id, TaskStatus.RUNNING, **fence)
        workers = {}
        processes = []
        for provider in self.events:
            worker = store.create_worker_session(
                project.project_id, session.session_id, session.fencing_token, provider,
                parent_task_id=parent.task_id, max_parallel_workers=2,
            )
            task, _ = store.create_task(
                **common, session_id=worker.session_id, parent_task_id=parent.task_id,
                assigned_provider=provider, role=Role.WORKER, description=provider,
            )
            store.transition_task(task.task_id, TaskStatus.RUNNING, **fence)
            attempt = store.record_attempt_start(task.task_id, worker.session_id, provider, 1, None,
                                                 worker_quota_pool=provider)
            process = subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdin.buffer.read(1)"],
                stdin=subprocess.PIPE, start_new_session=True,
            )
            self.addCleanup(process.communicate, timeout=5)
            self.addCleanup(process.kill)
            processes.append(process)
            store.update_attempt_pid(attempt, process.pid)
            workers[task.task_id] = worker.session_id

        with self.assertRaises(WorkerCapacityFull):
            store.create_worker_session(project.project_id, session.session_id, session.fencing_token, "first",
                                        parent_task_id=parent.task_id, max_parallel_workers=2)
        recovered = store.reconcile_stale_leases(pid_alive_fn=lambda _: False)
        self.assertEqual(set(recovered[0]["orphaned_tasks"]), {parent.task_id, *workers})
        self.assertFalse(store.get_lease(project.project_id).active)
        for task_id, session_id in workers.items():
            self.assertEqual(store.get_session(session_id).status, "failed")
            self.assertEqual(store.get_task(task_id).status, TaskStatus.PENDING)
            self.assertEqual(store.list_attempts(task_id)[0]["status"], "failed")
        for process in processes:
            process.wait(timeout=5)
            self.assertFalse(get_platform().is_process_group_alive(process.pid))

    def test_cli_worker_limit_validation_and_project_reset(self):
        eng = self.engine()
        self.assertEqual((eng.config.max_parallel_workers, eng.config.max_parallel_workers_per_pool), (2, 1))
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            def configure(*args):
                return main(["--project", str(self.project), "config", *args], engine=eng)

            self.assertEqual(configure("--max-parallel-workers", "8", "--max-parallel-workers-per-pool", "2"), 0)
            self.assertEqual(configure("--max-parallel-workers", "0"), 1)
            self.assertEqual(configure("--max-parallel-workers-per-pool", "9"), 1)
            self.assertEqual(configure("--project-max-parallel-workers", "0"), 1)
            self.assertEqual(configure("--project-max-parallel-workers", "3"), 0)
            self.assertEqual(eng.require_project(self.project).max_parallel_workers, 3)
            self.assertEqual(configure("--project-max-parallel-workers", "default"), 0)
        self.assertIsNone(eng.require_project(self.project).max_parallel_workers)
        config = load_global_config(self.paths)
        self.assertEqual((config.max_parallel_workers, config.max_parallel_workers_per_pool), (8, 2))
        for name in ("max_parallel_workers", "max_parallel_workers_per_pool"):
            for value in (True, 0, 9, 1.0, "2", None):
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    GlobalConfig.from_dict({name: value})
