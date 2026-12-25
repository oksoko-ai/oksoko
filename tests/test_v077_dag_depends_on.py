"""TEAM DAG tests using fake adapters and explicitly released worker processes."""

from __future__ import annotations

import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine, SubtaskSpec
from oksoko.git_utils import _run_git
from oksoko.models import Availability, PermissionScope, QuotaSnapshot, QuotaWindow, Role, TaskStatus, utc_now_iso


class TeamDagTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.adapters = {name: FakeAdapter(name) for name in ("director", "a", "b", "c", "d")}
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(self.executor.shutdown)
        self.trace = []

    @staticmethod
    def sub(name, *deps, **kwargs):
        return SubtaskSpec(f"Review {name}", provider=name.lower(), subtask_id=name, depends_on=deps, **kwargs)

    def engine(self, *, limit=2, held=()):
        engine = OksokoEngine(
            paths=resolve_paths(self.root / "state"),
            registry=AdapterRegistry(list(self.adapters.values())),
            config=GlobalConfig(max_parallel_workers=limit),
        )
        engine.init_project(self.project, allowed_providers=list(self.adapters), auto_failover=False)
        self.started = {name: threading.Event() for name in self.adapters}
        self.finished = {name: threading.Event() for name in self.adapters}
        for name in held:
            path = self.root / f"release-{name}"
            self.addCleanup(path.touch)
            adapter = self.adapters[name]
            build_command = adapter.build_command

            def controlled_command(request, build_command=build_command, path=path):
                argv = build_command(request)
                argv[-1] = (
                    "import pathlib, time\n"
                    f"while not pathlib.Path({str(path)!r}).exists(): time.sleep(0.01)\n"
                ) + argv[-1]
                return argv

            adapter.build_command = controlled_command

        run_process = engine.runner.run

        def observe_process(argv, **kwargs):
            name = kwargs["log_name"].rsplit("-", 1)[-1]
            on_start = kwargs["on_start"]

            def register(pid):
                authorize = on_start(pid)

                def launch(*args):
                    authorize(*args)
                    self.trace.append(("start", name))
                    self.started[name].set()

                return launch

            return run_process(argv, **{**kwargs, "on_start": register})

        engine.runner.run = observe_process
        delegate = engine.delegate_subtask

        def observe_completion(**kwargs):
            result = delegate(**kwargs)
            name = kwargs["spec"].provider
            self.trace.append(("finish", name))
            self.finished[name].set()
            return result

        engine.delegate_subtask = observe_completion
        return engine

    def run_team(self, engine, plan, **kwargs):
        return engine.run_managed_task(
            project_path=self.project, prompt="TEAM: Summarize worker findings",
            director_provider="director", subtasks=plan, **kwargs,
        )

    def wait_started(self, name):
        self.assertTrue(self.started[name].wait(10), f"{name} did not start. Trace {self.trace}")

    def release(self, name):
        (self.root / f"release-{name}").touch()

    def test_reverse_recipe_linear_chain_runs_in_dependency_order(self):
        engine = self.engine(limit=1)
        result = self.run_team(engine, [self.sub("C", "B"), self.sub("B", "A"), self.sub("A")])
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(self.trace, [
            ("start", "a"), ("finish", "a"), ("start", "b"), ("finish", "b"),
            ("start", "c"), ("finish", "c"), ("start", "director"),
        ])
        self.assertEqual([item["subtask_id"] for item in result.worker_results], ["C", "B", "A"])
        self.assertTrue(all(engine.store.completion_verified(item["task_id"]) for item in result.worker_results))

    def test_diamond_siblings_overlap_and_join_waits_for_both(self):
        engine = self.engine(held=("b", "c"))
        plan = [self.sub("D", "B", "C"), self.sub("B", "A"), self.sub("C", "A"), self.sub("A")]
        future = self.executor.submit(self.run_team, engine, plan)
        self.wait_started("b")
        self.wait_started("c")
        parent = engine.store.list_tasks(role=Role.DIRECTOR)[0]
        self.assertEqual(len(engine.store.get_active_attempt_pgids(parent.task_id)), 2)
        self.release("b")
        self.assertTrue(self.finished["b"].wait(10))
        self.assertEqual(self.adapters["d"].calls, [])
        self.release("c")
        self.assertEqual(future.result(15).task.status, TaskStatus.SUCCEEDED)
        for prereq in ("b", "c"):
            self.assertLess(self.trace.index(("finish", "a")), self.trace.index(("start", prereq)))
            self.assertLess(self.trace.index(("finish", prereq)), self.trace.index(("start", "d")))

    def test_invalid_graph_rejected_without_any_task_or_worker_launch(self):
        engine = self.engine()
        for plan, error in (
            (lambda: [self.sub("A", "A")], r"A.*depend on itself"),
            (lambda: [self.sub("A", "B"), self.sub("B", "A")], r"cycle: .*A.*B|cycle: .*B.*A"),
            (lambda: [self.sub("A", "B"), self.sub("B", "C"), self.sub("C", "A")],
             r"cycle: (?:A -> B -> C -> A|B -> C -> A -> B|C -> A -> B -> C)"),
            (lambda: [self.sub("A"), self.sub("B", "missing")], r"Unknown dependency ID 'missing'"),
            (lambda: [self.sub("A", " ")], r"non-blank strings"),
            (lambda: [self.sub("A", 7)], r"non-blank strings"),
            (lambda: [self.sub("A", "B", "B"), self.sub("B")], r"duplicate dependency IDs"),
            (lambda: [SubtaskSpec("Invalid", depends_on="A")], r"must be a sequence"),
            (lambda: [SubtaskSpec.from_dict({"description": "Invalid", "depends_on": None})], r"must be a sequence"),
            (lambda: [self.sub("A"), self.sub("A")], r"Duplicate TEAM subtask ID 'A'"),
            (lambda: [SubtaskSpec("Invalid", subtask_id=" ")], r"subtask_id must be a non-blank string"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                self.run_team(engine, plan())
        self.assertEqual(self.trace, [])
        self.assertTrue(all(not adapter.calls for adapter in self.adapters.values()))
        self.assertEqual(engine.store.list_tasks(), [])

    def assert_blocked(self, engine, result, expected, root_status):
        workers = {item["subtask_id"]: item for item in result.worker_results}
        self.assertEqual(workers["A"]["status"], root_status.value)
        for name, reason in expected.items():
            self.assertEqual(workers[name]["status"], TaskStatus.BLOCKED.value)
            self.assertEqual(workers[name]["error_message"], reason)
            self.assertIsNone(workers[name]["task_id"])
            self.assertEqual(self.adapters[name.lower()].calls, [])
        events = engine.store.list_events(task_id=result.task.task_id, event_type="team.worker_skipped")
        self.assertEqual({event["payload"]["subtask_id"]: event["payload"]["reason"] for event in events}, expected)

    def test_failed_branch_blocks_descendants_and_parallel_independent_branch_finishes(self):
        engine = self.engine()
        self.adapters["a"].enqueue(FakeScriptStep(returncode=1, stderr="Worker failed"))
        result = self.run_team(engine, [
            self.sub("C", "B"), self.sub("B", "A"), self.sub("A"), self.sub("D"),
        ])
        self.assertEqual(result.task.status, TaskStatus.FAILED)
        self.assert_blocked(engine, result, {"B": "Dependency 'A' is failed.", "C": "Dependency 'B' is blocked."},
                            TaskStatus.FAILED)
        self.assertIn(("finish", "d"), self.trace)
        self.assertEqual(self.adapters["director"].calls, [])

    def test_needs_review_blocks_descendants_and_preserves_serial_stop(self):
        engine = self.engine(limit=1)
        self.adapters["a"].enqueue(FakeScriptStep(returncode=1, stderr="Worker failed after side effects"))
        result = self.run_team(engine, [
            self.sub("A", has_external_side_effects=True), self.sub("B", "A"), self.sub("D"),
        ])
        self.assertEqual(result.task.status, TaskStatus.NEEDS_REVIEW)
        self.assert_blocked(engine, result, {"B": "Dependency 'A' is needs_review."}, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(self.adapters["d"].calls, [])

    def test_unverified_success_blocks_dependents(self):
        engine = self.engine()
        with patch.object(engine.store, "completion_verified", return_value=False):
            result = self.run_team(engine, [self.sub("A"), self.sub("B", "A")])
        self.assertEqual(result.task.status, TaskStatus.NEEDS_REVIEW)
        self.assert_blocked(engine, result, {"B": "Dependency 'A' is needs_review."}, TaskStatus.NEEDS_REVIEW)

    def test_parent_cancel_stops_active_worker_and_records_pending_nodes(self):
        engine = self.engine(limit=1, held=("a",))
        plan = [self.sub("A"), self.sub("B", "A"), self.sub("C")]
        future = self.executor.submit(self.run_team, engine, plan)
        self.wait_started("a")
        parent = engine.store.list_tasks(role=Role.DIRECTOR)[0]
        engine.cancel_task(parent.task_id, project_path=self.project)
        result = future.result(15)
        self.assertEqual(result.task.status, TaskStatus.CANCELED)
        self.assertEqual([(item["subtask_id"], item["status"]) for item in result.worker_results],
                         [("A", "canceled"), ("B", "blocked"), ("C", "canceled")])
        self.assertEqual(result.worker_results[1]["error_message"], "Dependency 'A' is canceled.")
        self.assertEqual(self.trace, [("start", "a"), ("finish", "a")])
        self.assertEqual(engine.store.get_active_attempt_pgids(parent.task_id), [])

    def test_optional_failure_blocks_required_dependent(self):
        engine = self.engine()
        self.adapters["a"].enqueue(FakeScriptStep(returncode=1, stderr="Optional worker failed"))
        result = self.run_team(engine, [self.sub("A", mandatory=False), self.sub("B", "A")])
        self.assertEqual(result.task.status, TaskStatus.FAILED)
        self.assert_blocked(engine, result, {"B": "Dependency 'A' is failed."}, TaskStatus.FAILED)
        self.assertEqual(self.adapters["director"].calls, [])

    def test_optional_failure_and_optional_dependents_allow_director(self):
        engine = self.engine()
        self.adapters["a"].enqueue(FakeScriptStep(returncode=1, stderr="Optional worker failed"))
        result = self.run_team(engine, [self.sub("A", mandatory=False), self.sub("B", "A", mandatory=False)])
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        self.assert_blocked(engine, result, {"B": "Dependency 'A' is failed."}, TaskStatus.FAILED)

    def test_resume_reuses_verified_prerequisite_and_retries_quota_paused_node(self):
        for name, adapter in self.adapters.items():
            adapter.set_quota_snapshot(self.available_quota(name))
        for args in (["init", "--template="], ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                              "commit", "--allow-empty", "-m", "Fixture"]):
            result = _run_git(args, self.project, isolated_config=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        engine = self.engine()
        self.adapters["a"].enqueue(FakeScriptStep(write_file=("first.txt", "keep")))
        self.adapters["b"].enqueue(FakeScriptStep(returncode=1, stderr="429 quota exceeded"))
        self.adapters["b"].enqueue(FakeScriptStep(stdout="Recovered"))
        plan = [
            self.sub("C", "B"), self.sub("B", "key-a", mandatory=False),
            SubtaskSpec("Write A", provider="a", idempotency_key="key-a",
                        permission_scope=PermissionScope.WORKSPACE_WRITE),
        ]
        paused = self.run_team(engine, plan, idempotency_key="dag-parent",
                               permission_scope=PermissionScope.WORKSPACE_WRITE)
        self.assertEqual(paused.task.status, TaskStatus.PAUSED_QUOTA)
        self.assertEqual(paused.task.execution_spec["subtasks"][1]["depends_on"], ["key-a"])
        self.assertEqual(paused.worker_results[0]["error_message"], "Dependency 'B' is paused_quota.")
        self.assertEqual(self.adapters["c"].calls, [])

        exhausted = QuotaSnapshot("b", Availability.EXHAUSTED, observed_at=utc_now_iso())
        self.adapters["b"].set_quota_snapshot(exhausted)
        engine.set_quota_snapshot(exhausted)
        self.assertEqual(engine.resume_project(self.project, force=True, preferred_provider="director"), [])
        self.assertEqual(len(self.adapters["b"].calls), 1)

        available = self.available_quota("b")
        self.adapters["b"].set_quota_snapshot(available)
        engine.set_quota_snapshot(available)
        resumed, = engine.resume_project(self.project, force=True, preferred_provider="director")
        self.assertEqual(resumed.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(resumed.task.task_id, paused.task.task_id)
        self.assertEqual(len(self.adapters["a"].calls), 1)
        self.assertEqual(len(self.adapters["b"].calls), 2)
        self.assertEqual(len(self.adapters["c"].calls), 1)
        self.assertEqual(paused.worker_results[2]["task_id"], resumed.worker_results[2]["task_id"])
        path = Path(paused.worker_results[2]["kept_checkout"])
        self.assertEqual(resumed.worker_results[2]["kept_checkout"], str(path))
        self.assertEqual((path / "first.txt").read_text(), "keep")

    def test_rerun_preserves_local_references_without_reusing_worker_keys(self):
        for name, adapter in self.adapters.items():
            adapter.set_quota_snapshot(self.available_quota(name))
        engine = self.engine()
        result = self.run_team(engine, [
            self.sub("B", "key-a", idempotent=True),
            SubtaskSpec("Review A", provider="a", idempotency_key="key-a", idempotent=True),
        ], idempotent=True)
        rerun = engine.rerun_task(result.task.task_id, project_path=self.project, confirm=True)
        self.assertEqual(rerun.task.status, TaskStatus.SUCCEEDED)
        self.assertNotEqual(rerun.task.task_id, result.task.task_id)
        root = rerun.task.execution_spec["subtasks"][1]
        self.assertEqual(root["subtask_id"], "key-a")
        self.assertIsNone(root["idempotency_key"])
        self.assertNotEqual(rerun.worker_results[1]["task_id"], result.worker_results[1]["task_id"])

    @staticmethod
    def available_quota(name):
        return QuotaSnapshot(
            name, Availability.AVAILABLE, observed_at=utc_now_iso(),
            account_scope=f"fixture-{name}", confidence="high",
            windows=(QuotaWindow("5h", remaining_pct=80.0),),
        )

    def test_legacy_empty_specs_keep_serial_stop_and_recipe_shape(self):
        engine = self.engine(limit=1)
        self.adapters["a"].enqueue(FakeScriptStep(returncode=1, stderr="Worker failed"))
        omitted = SubtaskSpec("Review A", provider="a")
        self.assertEqual(omitted.to_dict(), SubtaskSpec("Review A", provider="a", depends_on=[]).to_dict())
        self.assertNotIn("depends_on", omitted.to_dict())
        self.assertNotIn("subtask_id", omitted.to_dict())
        self.assertEqual(SubtaskSpec.from_dict(omitted.to_dict()), omitted)
        result = self.run_team(engine, [omitted, SubtaskSpec("Review B", provider="b")])
        self.assertEqual(result.task.status, TaskStatus.FAILED)
        self.assertEqual([item["provider"] for item in result.worker_results], ["a"])
        self.assertNotIn("subtask_id", result.worker_results[0])
        self.assertEqual(self.adapters["b"].calls, [])


if __name__ == "__main__":
    unittest.main()
