"""Deterministic integration tests for v0.8.8 AUTO and scheduled Autopilot dependent plans."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationService
from oksoko.core import OksokoEngine
from oksoko.models import Availability, Mode, QuotaSnapshot, QuotaWindow, TaskStatus, utc_now_iso
from oksoko.work import WorkService
from oksoko.work_execution import MAX_PLAN_STEPS, PlannedStep, WorkFailed, parse_work_plan


def _review_response(evidence: str) -> FakeScriptStep:
    check = {"passed": True, "evidence": evidence, "reason": "Grounded fixture verification."}
    return FakeScriptStep(stdout=json.dumps({"checks": [check, check, check]}))


def _available_quota(name: str) -> QuotaSnapshot:
    return QuotaSnapshot(
        name,
        Availability.AVAILABLE,
        observed_at=utc_now_iso(),
        account_scope=f"fixture-{name}",
        confidence="high",
        windows=(QuotaWindow("5h", remaining_pct=85.0),),
    )


class DependentPlanParserTests(unittest.TestCase):
    def test_parse_work_plan_accepts_compatible_two_string_three_sequential_and_bounded_dag(self) -> None:
        two = parse_work_plan(json.dumps({"steps": ["First angle", "Second angle"]}))
        self.assertEqual(
            two,
            (
                PlannedStep(instruction="First angle", subtask_id=None, depends_on=()),
                PlannedStep(instruction="Second angle", subtask_id=None, depends_on=()),
            ),
        )

        three = parse_work_plan(json.dumps({"steps": ["Gather", "Analyze", "Conclude"]}))
        self.assertEqual(
            three,
            (
                PlannedStep(instruction="Gather", subtask_id="step-1", depends_on=()),
                PlannedStep(instruction="Analyze", subtask_id="step-2", depends_on=("step-1",)),
                PlannedStep(instruction="Conclude", subtask_id="step-3", depends_on=("step-2",)),
            ),
        )

        dag_json = "```json\n" + json.dumps({
            "steps": [
                {"id": "gather", "instruction": "Collect baseline facts"},
                {"subtask_id": "branch_a", "instruction": "Assess upside", "depends_on": ["gather"]},
                {"id": "branch_b", "instruction": "Assess risk", "depends_on": ["gather"]},
                {"id": "join", "instruction": "Reconcile branches", "depends_on": ["branch_a", "branch_b"]},
            ]
        }) + "\n```"
        dag = parse_work_plan(dag_json)
        self.assertEqual(
            dag,
            (
                PlannedStep(instruction="Collect baseline facts", subtask_id="gather", depends_on=()),
                PlannedStep(instruction="Assess upside", subtask_id="branch_a", depends_on=("gather",)),
                PlannedStep(instruction="Assess risk", subtask_id="branch_b", depends_on=("gather",)),
                PlannedStep(instruction="Reconcile branches", subtask_id="join", depends_on=("branch_a", "branch_b")),
            ),
        )

        max_dag = parse_work_plan(json.dumps({
            "steps": [
                {"id": f"n{i}", "instruction": f"Step {i}", **({"depends_on": [f"n{i - 1}"]} if i > 1 else {})}
                for i in range(1, MAX_PLAN_STEPS + 1)
            ]
        }))
        self.assertEqual(len(max_dag), MAX_PLAN_STEPS)

    def test_parse_work_plan_rejects_malformed_cyclic_missing_and_over_capacity_without_fallback(self) -> None:
        invalid_cases = [
            ("not json at all", "valid JSON object"),
            ("[]", "valid JSON object"),
            ("{}", "missing 'steps'"),
            (json.dumps({"steps": "not-a-list"}), "'steps' must be a list"),
            (json.dumps({"steps": []}), "at least 2 steps"),
            (json.dumps({"steps": ["only one"]}), "at least 2 steps"),
            (json.dumps({"steps": ["ok", "   "]}), "non-empty strings"),
            (json.dumps({"steps": ["s1", "s2", "s3", "s4"]}), "string-only plans support 2 or 3 steps"),
            (
                json.dumps({"steps": [{"id": f"s{i}", "instruction": f"Step {i}"} for i in range(MAX_PLAN_STEPS + 1)]}),
                "exceeds capacity limit",
            ),
            (
                json.dumps({"steps": ["plain", {"id": "b", "instruction": "obj"}]}),
                "not mixed or invalid",
            ),
            (
                json.dumps({"steps": [{"id": "a", "instruction": "ok", "extra": 1}, {"id": "b", "instruction": "ok"}]}),
                "unexpected field",
            ),
            (
                json.dumps({
                    "steps": [
                        {"id": "a", "subtask_id": "b", "instruction": "conflict"},
                        {"id": "c", "instruction": "ok"},
                    ]
                }),
                "conflicting 'id' and 'subtask_id'",
            ),
            (
                json.dumps({"steps": [{"instruction": "no id"}, {"id": "b", "instruction": "ok"}]}),
                "missing a non-empty 'id'",
            ),
            (
                json.dumps({"steps": [{"id": "bad id!", "instruction": "ok"}, {"id": "b", "instruction": "ok"}]}),
                "not a valid safe identifier",
            ),
            (
                json.dumps({"steps": [{"id": "a", "instruction": "   "}, {"id": "b", "instruction": "ok"}]}),
                "missing a non-empty 'instruction'",
            ),
            (
                json.dumps({
                    "steps": [
                        {"id": "a", "instruction": "ok"},
                        {"id": "b", "instruction": "ok", "depends_on": None},
                    ]
                }),
                "must be a sequence",
            ),
            (
                json.dumps({
                    "steps": [
                        {"id": "a", "instruction": "ok"},
                        {"id": "b", "instruction": "ok", "depends_on": "a"},
                    ]
                }),
                "must be a sequence",
            ),
            (
                json.dumps({
                    "steps": [
                        {"id": "a", "instruction": "ok"},
                        {"id": "b", "instruction": "ok", "depends_on": ["a", "a"]},
                    ]
                }),
                "duplicate dependency IDs",
            ),
            (
                json.dumps({
                    "steps": [
                        {"id": "a", "instruction": "first"},
                        {"id": "a", "instruction": "duplicate"},
                    ]
                }),
                "Duplicate TEAM subtask ID",
            ),
            (
                json.dumps({
                    "steps": [
                        {"id": "a", "instruction": "self", "depends_on": ["a"]},
                        {"id": "b", "instruction": "ok"},
                    ]
                }),
                "cannot depend on itself",
            ),
            (
                json.dumps({
                    "steps": [
                        {"id": "a", "instruction": "ok"},
                        {"id": "b", "instruction": "missing dep", "depends_on": ["ghost"]},
                    ]
                }),
                "Unknown dependency ID 'ghost'",
            ),
            (
                json.dumps({
                    "steps": [
                        {"id": "a", "instruction": "step a", "depends_on": ["b"]},
                        {"id": "b", "instruction": "step b", "depends_on": ["a"]},
                    ]
                }),
                "TEAM dependency cycle",
            ),
            (
                json.dumps({
                    "steps": [
                        {"id": "a", "instruction": "step a", "depends_on": ["c"]},
                        {"id": "b", "instruction": "step b", "depends_on": ["a"]},
                        {"id": "c", "instruction": "step c", "depends_on": ["b"]},
                    ]
                }),
                "TEAM dependency cycle",
            ),
            ('{"steps": ["a", "b"], "steps": ["c", "d"]}', "valid JSON object"),
        ]
        for payload, expected in invalid_cases:
            with self.subTest(expected=expected, payload=payload[:60]):
                with self.assertRaises(WorkFailed) as ctx:
                    parse_work_plan(payload)
                self.assertIn("Invalid plan:", str(ctx.exception))
                self.assertIn(expected, str(ctx.exception))


class DependentPlanWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.state_dir = self.root / "state"
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home),
            "OKSOKO_HOME": str(self.state_dir),
            "OKSOKO_MANAGED": "",
            "OKSOKO_MANAGED_ROLE": "",
        }))
        self.paths = resolve_paths(self.state_dir)

    def make_service(
        self,
        adapters: list[FakeAdapter],
        *,
        max_parallel_workers: int = 2,
        max_parallel_workers_per_pool: int = 1,
        start: bool = False,
    ) -> WorkService:
        names = [adapter.name for adapter in adapters]
        for adapter in adapters:
            adapter.set_quota_snapshot(_available_quota(adapter.name))
        engine = OksokoEngine(
            paths=self.paths,
            config=GlobalConfig(
                allowed_providers=names,
                max_retries=0,
                max_parallel_workers=max_parallel_workers,
                max_parallel_workers_per_pool=max_parallel_workers_per_pool,
            ),
            registry=AdapterRegistry(adapters),
        )
        for adapter in adapters:
            engine.set_quota_snapshot(_available_quota(adapter.name))
        work = WorkService(ConversationService(engine), start=start)
        self.addCleanup(work.close)
        return work

    @staticmethod
    def execute(work: WorkService, job: dict) -> dict:
        claimed = work._claim()
        assert claimed is not None and claimed["id"] == job["id"]
        work._run(claimed)
        return work.get(job["id"])

    def wait_for(self, check, description: str, timeout: float = 15.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if check():
                return
            time.sleep(0.05)
        self.fail(description)

    def test_auto_compatible_two_string_plan_keeps_legacy_behavior(self) -> None:
        def handler(request, _):
            stage = request.working_dir.name
            if stage == "plan":
                return FakeScriptStep(stdout=json.dumps({"steps": ["First angle", "Second angle"]}))
            if stage.startswith("verify"):
                evidence = "worker finding" if stage.startswith("verify-worker-") else "compatible answer"
                return _review_response(evidence)
            if (request.env_overrides or {}).get("OKSOKO_MANAGED_ROLE") == "worker":
                return FakeScriptStep(stdout="worker finding")
            return FakeScriptStep(stdout="compatible answer")

        adapters = [FakeAdapter(name, dynamic_handler=handler) for name in ("alpha", "beta", "gamma")]
        work = self.make_service(adapters)
        submitted = work.submit(None, {
            "text": "Compare two options in detail",
            "mode": "auto",
            "request_id": f"auto-two-{uuid4().hex}",
        })
        result = self.execute(work, submitted)
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual(result["result"], "compatible answer")

        team_tasks = [
            task
            for project in work.engine.store.list_projects()
            for task in work.engine.store.list_tasks(project_id=project.project_id)
            if task.mode == Mode.TEAM and task.parent_task_id is None
        ]
        self.assertEqual(len(team_tasks), 1)
        subtasks = team_tasks[0].execution_spec["subtasks"]
        self.assertEqual(len(subtasks), 2)
        self.assertTrue(all("subtask_id" not in item and "depends_on" not in item for item in subtasks))

    def test_cut_predecessor_stops_before_the_second_launch(self):
        from oksoko.runner import OUTPUT_TRUNCATION_MARKER
        for suffix in (OUTPUT_TRUNCATION_MARKER, "\n[truncated]"):
            with self.subTest(suffix=suffix):
                self._assert_cut_predecessor(suffix)

    def _assert_cut_predecessor(self, suffix):
        launches = []
        def handler(request, _):
            if request.working_dir.name == "plan":
                return FakeScriptStep(stdout=json.dumps({"steps": ["first", "second", "third"]}))
            launches.append(request.working_dir.name)
            return FakeScriptStep(stdout="Partial result" + suffix)
        work = self.make_service([FakeAdapter("alpha", dynamic_handler=handler)])
        job = work.submit(None, {"mode": "analysis", "text": "Review three steps", "request_id": uuid4().hex})
        done = self.execute(work, job)
        self.assertEqual(done["status"], "needs_review", done)
        self.assertEqual(len(launches), 1)

    def test_auto_three_sequential_strings_pass_verified_runtime_nonce_end_to_end(self) -> None:
        nonce = f"NONCE-{uuid4().hex[:12]}"
        trace: list[str] = []
        lock = threading.Lock()

        def handler(request, _):
            stage = request.working_dir.name
            is_worker = (request.env_overrides or {}).get("OKSOKO_MANAGED_ROLE") == "worker"
            if stage == "plan":
                return FakeScriptStep(stdout=json.dumps({
                    "steps": [
                        "STEP1_MARKER: collect the runtime value",
                        "STEP2_MARKER: derive intermediate check from step 1",
                        "STEP3_MARKER: finalize conclusion from step 2",
                    ]
                }))
            if stage.startswith("verify-worker-"):
                return _review_response(nonce)
            if stage == "verify":
                return _review_response(f"SYNTHESIS-{nonce}")
            if is_worker:
                if "STEP1_MARKER" in request.prompt:
                    with lock:
                        trace.append("step-1")
                    self.assertNotIn("Verified Predecessor Outputs", request.prompt)
                    return FakeScriptStep(stdout=f"STEP1-OUT-{nonce}")
                if "STEP2_MARKER" in request.prompt:
                    with lock:
                        trace.append("step-2")
                    self.assertIn("Verified Predecessor Outputs", request.prompt)
                    self.assertIn(f"STEP1-OUT-{nonce}", request.prompt)
                    return FakeScriptStep(stdout=f"STEP2-OUT-{nonce}")
                if "STEP3_MARKER" in request.prompt:
                    with lock:
                        trace.append("step-3")
                    self.assertIn("Verified Predecessor Outputs", request.prompt)
                    self.assertIn(f"STEP2-OUT-{nonce}", request.prompt)
                    self.assertNotIn(f"STEP1-OUT-{nonce}", request.prompt)
                    return FakeScriptStep(stdout=f"STEP3-OUT-{nonce}")
            with lock:
                trace.append("director")
            self.assertIn(f"STEP1-OUT-{nonce}", request.prompt)
            self.assertIn(f"STEP2-OUT-{nonce}", request.prompt)
            self.assertIn(f"STEP3-OUT-{nonce}", request.prompt)
            return FakeScriptStep(stdout=f"SYNTHESIS-{nonce}")

        adapters = [FakeAdapter(name, dynamic_handler=handler) for name in ("alpha", "beta", "gamma")]
        work = self.make_service(adapters, max_parallel_workers=2, max_parallel_workers_per_pool=2)
        submitted = work.submit(None, {
            "text": "Run a three-stage dependent analysis",
            "mode": "auto",
            "request_id": f"auto-seq-{uuid4().hex}",
        })
        result = self.execute(work, submitted)
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual(result["result"], f"SYNTHESIS-{nonce}")
        self.assertEqual(trace, ["step-1", "step-2", "step-3", "director"])

        team_tasks = [
            task
            for project in work.engine.store.list_projects()
            for task in work.engine.store.list_tasks(project_id=project.project_id)
            if task.mode == Mode.TEAM and task.parent_task_id is None
        ]
        self.assertEqual(len(team_tasks), 1)
        subtasks = team_tasks[0].execution_spec["subtasks"]
        self.assertEqual(
            [(item.get("subtask_id"), item.get("depends_on", [])) for item in subtasks],
            [("step-1", []), ("step-2", ["step-1"]), ("step-3", ["step-2"])],
        )

    def test_scheduled_autopilot_explicit_bounded_dag_with_parallel_branches_and_join(self) -> None:
        root_nonce = f"ROOT-{uuid4().hex[:10]}"
        branch_a_nonce = f"BR-A-{uuid4().hex[:10]}"
        branch_b_nonce = f"BR-B-{uuid4().hex[:10]}"
        both_branches_active = threading.Barrier(2, timeout=15)
        parallel_overlap_confirmed = threading.Event()
        trace: list[str] = []
        lock = threading.Lock()

        def handler(request, _):
            stage = request.working_dir.name
            is_worker = (request.env_overrides or {}).get("OKSOKO_MANAGED_ROLE") == "worker"
            if stage == "plan":
                return FakeScriptStep(stdout=json.dumps({
                    "steps": [
                        {"id": "gather", "instruction": "DAG_GATHER: collect baseline"},
                        {"id": "branch_a", "instruction": "DAG_BRANCH_A: analyze upside", "depends_on": ["gather"]},
                        {"id": "branch_b", "instruction": "DAG_BRANCH_B: analyze risk", "depends_on": ["gather"]},
                        {
                            "id": "join",
                            "instruction": "DAG_JOIN: combine both branches",
                            "depends_on": ["branch_a", "branch_b"],
                        },
                    ]
                }))
            if stage == "verify":
                return _review_response(f"AUTOPILOT-FINAL-{branch_a_nonce}-{branch_b_nonce}")
            if stage.startswith("verify-worker-"):
                return _review_response("DAG-")
            if is_worker:
                if "DAG_GATHER" in request.prompt:
                    with lock:
                        trace.append("gather")
                    return FakeScriptStep(stdout=f"DAG-GATHER-{root_nonce}")
                if "DAG_BRANCH_A" in request.prompt:
                    self.assertIn(f"DAG-GATHER-{root_nonce}", request.prompt)
                    both_branches_active.wait()
                    parallel_overlap_confirmed.set()
                    with lock:
                        trace.append("branch_a")
                    return FakeScriptStep(stdout=f"DAG-A-{branch_a_nonce}")
                if "DAG_BRANCH_B" in request.prompt:
                    self.assertIn(f"DAG-GATHER-{root_nonce}", request.prompt)
                    both_branches_active.wait()
                    parallel_overlap_confirmed.set()
                    with lock:
                        trace.append("branch_b")
                    return FakeScriptStep(stdout=f"DAG-B-{branch_b_nonce}")
                if "DAG_JOIN" in request.prompt:
                    with lock:
                        trace.append("join")
                    self.assertIn(f"DAG-A-{branch_a_nonce}", request.prompt)
                    self.assertIn(f"DAG-B-{branch_b_nonce}", request.prompt)
                    return FakeScriptStep(stdout=f"DAG-JOIN-{branch_a_nonce}-{branch_b_nonce}")
            with lock:
                trace.append("director")
            self.assertIn(f"DAG-JOIN-{branch_a_nonce}-{branch_b_nonce}", request.prompt)
            return FakeScriptStep(stdout=f"AUTOPILOT-FINAL-{branch_a_nonce}-{branch_b_nonce}")

        adapters = [FakeAdapter(name, dynamic_handler=handler) for name in ("alpha", "beta", "gamma")]
        work = self.make_service(adapters, max_parallel_workers=2, max_parallel_workers_per_pool=2)
        run_at = datetime.now(timezone.utc) + timedelta(minutes=5)
        submitted = work.submit(None, {
            "text": "Run scheduled parallel branch and join analysis",
            "mode": "autopilot",
            "run_at": run_at.isoformat(),
            "request_id": f"autopilot-dag-{uuid4().hex}",
        })
        self.assertEqual(submitted["status"], "awaiting_approval")
        approved = work.approve(submitted["id"], submitted["approval"]["digest"])
        self.assertEqual(approved["status"], "scheduled")

        with patch("oksoko.work._timestamp", return_value=(run_at + timedelta(seconds=10)).isoformat()):
            result = self.execute(work, approved)

        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual(result["result"], f"AUTOPILOT-FINAL-{branch_a_nonce}-{branch_b_nonce}")
        self.assertTrue(parallel_overlap_confirmed.is_set(), "Parallel DAG branches did not overlap")
        self.assertEqual(trace[0], "gather")
        self.assertEqual(set(trace[1:3]), {"branch_a", "branch_b"})
        self.assertEqual(trace[3:], ["join", "director"])

    def test_invalid_plan_fails_clearly_with_no_fallback_and_no_workers_launched(self) -> None:
        cases = [
            ("auto", "not valid json", "valid JSON object"),
            (
                "auto",
                json.dumps({
                    "steps": [
                        {"id": "a", "instruction": "first", "depends_on": ["b"]},
                        {"id": "b", "instruction": "second", "depends_on": ["a"]},
                    ]
                }),
                "TEAM dependency cycle",
            ),
            (
                "autopilot",
                json.dumps({
                    "steps": [
                        {"id": "a", "instruction": "first"},
                        {"id": "b", "instruction": "second", "depends_on": ["missing"]},
                    ]
                }),
                "Unknown dependency ID 'missing'",
            ),
            (
                "auto",
                json.dumps({
                    "steps": [{"id": f"s{i}", "instruction": f"Step {i}"} for i in range(MAX_PLAN_STEPS + 1)]
                }),
                "exceeds capacity limit",
            ),
        ]
        for index, (mode, plan_text, expected_error) in enumerate(cases):
            with self.subTest(index=index, mode=mode, expected_error=expected_error):
                worker_calls = 0

                def handler(request, _, plan_text=plan_text):
                    nonlocal worker_calls
                    if (request.env_overrides or {}).get("OKSOKO_MANAGED_ROLE") == "worker":
                        worker_calls += 1
                    if request.working_dir.name == "plan":
                        return FakeScriptStep(stdout=plan_text)
                    return FakeScriptStep(stdout="unexpected")

                adapters = [FakeAdapter(f"p{index}a", dynamic_handler=handler)]
                work = self.make_service(adapters)
                run_at = datetime.now(timezone.utc) + timedelta(minutes=5)
                payload = {
                    "text": f"Invalid plan test {index}",
                    "mode": mode,
                    "request_id": f"invalid-{index}-{uuid4().hex}",
                }
                if mode == "autopilot":
                    payload["run_at"] = run_at.isoformat()
                submitted = work.submit(None, payload)
                if mode == "autopilot":
                    submitted = work.approve(submitted["id"], submitted["approval"]["digest"])
                    with patch("oksoko.work._timestamp", return_value=(run_at + timedelta(seconds=10)).isoformat()):
                        result = self.execute(work, submitted)
                else:
                    result = self.execute(work, submitted)

                self.assertEqual(result["status"], "failed", result)
                self.assertIsNone(result["result"])
                self.assertIn("Invalid plan:", result["error"])
                self.assertIn(expected_error, result["error"])
                self.assertEqual(worker_calls, 0)
                self.assertEqual([(step["phase"], step["status"]) for step in result["steps"]], [("plan", "failed")])

    def test_interruption_and_resume_reuses_verified_predecessor_output_with_nonce(self) -> None:
        nonce = f"RESUME-{uuid4().hex[:12]}"
        counts = {"plan": 0, "step-1": 0, "step-2": 0, "step-3": 0, "director": 0}
        lock = threading.Lock()

        def handler(request, _):
            stage = request.working_dir.name
            is_worker = (request.env_overrides or {}).get("OKSOKO_MANAGED_ROLE") == "worker"
            if stage == "plan":
                with lock:
                    counts["plan"] += 1
                return FakeScriptStep(stdout=json.dumps({
                    "steps": [
                        "RESUME_S1: collect value",
                        "RESUME_S2: process value from step 1",
                        "RESUME_S3: conclude from step 2",
                    ]
                }))
            if stage.startswith("verify-worker-"):
                return _review_response(nonce)
            if stage == "verify":
                return _review_response(f"RESUMED-SYNTHESIS-{nonce}")
            if is_worker:
                if "RESUME_S1" in request.prompt:
                    with lock:
                        counts["step-1"] += 1
                    return FakeScriptStep(stdout=f"CACHED-S1-{nonce}")
                if "RESUME_S2" in request.prompt:
                    with lock:
                        counts["step-2"] += 1
                        attempt = counts["step-2"]
                    self.assertIn(f"CACHED-S1-{nonce}", request.prompt)
                    if attempt == 1:
                        return FakeScriptStep(returncode=1, stderr="429 quota exceeded")
                    return FakeScriptStep(stdout=f"RECOVERED-S2-{nonce}")
                if "RESUME_S3" in request.prompt:
                    with lock:
                        counts["step-3"] += 1
                    self.assertIn(f"RECOVERED-S2-{nonce}", request.prompt)
                    return FakeScriptStep(stdout=f"FINAL-S3-{nonce}")
            with lock:
                counts["director"] += 1
            self.assertIn(f"FINAL-S3-{nonce}", request.prompt)
            return FakeScriptStep(stdout=f"RESUMED-SYNTHESIS-{nonce}")

        adapters = [FakeAdapter("solo", dynamic_handler=handler)]
        work = self.make_service(adapters, max_parallel_workers=1)
        submitted = work.submit(None, {
            "text": "Run interruptible three-step analysis",
            "mode": "auto",
            "request_id": f"resume-{uuid4().hex}",
        })
        paused = self.execute(work, submitted)
        self.assertEqual(paused["status"], "paused_quota", paused)
        self.assertEqual(counts["plan"], 1)
        self.assertEqual(counts["step-1"], 1)
        self.assertEqual(counts["step-2"], 1)
        self.assertEqual(counts["step-3"], 0)

        # Requeue the paused job and restore quota to simulate recovery after interruption.
        adapters[0].set_quota_snapshot(_available_quota("solo"))
        work.engine.set_quota_snapshot(_available_quota("solo"))
        with work.conversations._database() as connection:
            connection.execute("UPDATE panel_work SET status = 'queued', error = NULL WHERE id = ?", (submitted["id"],))
        resumed = self.execute(work, submitted)

        self.assertEqual(resumed["status"], "succeeded", resumed)
        self.assertEqual(resumed["result"], f"RESUMED-SYNTHESIS-{nonce}")
        self.assertEqual(counts["plan"], 1, "Saved plan should be reused on resume")
        self.assertEqual(counts["step-1"], 1, "Verified predecessor should be reused without re-execution")
        self.assertEqual(counts["step-2"], 2)
        self.assertEqual(counts["step-3"], 1)
        self.assertEqual(counts["director"], 1)

    def test_cancellation_during_dependent_plan_stops_downstream_workers(self) -> None:
        step1_started = threading.Event()
        downstream_called = threading.Event()

        def handler(request, _):
            stage = request.working_dir.name
            is_worker = (request.env_overrides or {}).get("OKSOKO_MANAGED_ROLE") == "worker"
            if stage == "plan":
                return FakeScriptStep(stdout=json.dumps({
                    "steps": ["CANCEL_S1: wait", "CANCEL_S2: never run", "CANCEL_S3: never run"]
                }))
            if is_worker:
                if "CANCEL_S1" in request.prompt:
                    step1_started.set()
                    return FakeScriptStep(sleep_seconds=30, stdout="should be canceled")
                downstream_called.set()
                return FakeScriptStep(stdout="unexpected downstream")
            return FakeScriptStep(stdout="unexpected director")

        work = self.make_service([FakeAdapter("slow", dynamic_handler=handler)], max_parallel_workers=1, start=True)
        submitted = work.submit(None, {
            "text": "Run cancelable three-step plan",
            "mode": "auto",
            "request_id": f"cancel-{uuid4().hex}",
        })
        self.assertTrue(step1_started.wait(30), "step-1 did not start")
        canceled = work.cancel(submitted["id"])
        self.assertIn(canceled["status"], ("canceling", "canceled"))
        self.wait_for(
            lambda: work.get(submitted["id"])["status"] == "canceled",
            "job did not finish canceling",
            timeout=30.0,
        )
        self.assertIsNone(work.get(submitted["id"])["result"])
        self.assertFalse(downstream_called.is_set(), "Downstream dependent worker should never run after cancel")

    def test_council_mode_is_preserved_without_plan_or_dependencies(self) -> None:
        plan_called = False

        def handler(request, _):
            nonlocal plan_called
            stage = request.working_dir.name
            if stage == "plan":
                plan_called = True
                return FakeScriptStep(stdout="should not be called")
            if stage.startswith("verify-worker-"):
                return _review_response("council perspective")
            if stage == "verify":
                return _review_response("council synthesis")
            if (request.env_overrides or {}).get("OKSOKO_MANAGED_ROLE") == "worker":
                return FakeScriptStep(stdout="council perspective")
            return FakeScriptStep(stdout="council synthesis")

        adapters = [FakeAdapter(name, dynamic_handler=handler) for name in ("alpha", "beta", "gamma")]
        work = self.make_service(adapters, max_parallel_workers=2, max_parallel_workers_per_pool=2)
        submitted = work.submit(None, {
            "text": "Debate two architectural approaches",
            "mode": "council",
            "request_id": f"council-{uuid4().hex}",
        })
        result = self.execute(work, submitted)
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual(result["result"], "council synthesis")
        self.assertFalse(plan_called, "Council mode must not invoke _plan()")
        worker_providers = [item["provider"] for item in result["metrics"] if item["role"] == "worker"]
        self.assertEqual(len(set(worker_providers)), 2)

        team_tasks = [
            task
            for project in work.engine.store.list_projects()
            for task in work.engine.store.list_tasks(project_id=project.project_id)
            if task.mode == Mode.TEAM and task.parent_task_id is None
        ]
        self.assertEqual(len(team_tasks), 1)
        subtasks = team_tasks[0].execution_spec["subtasks"]
        self.assertEqual(len(subtasks), 2)
        self.assertTrue(all("subtask_id" not in item and "depends_on" not in item for item in subtasks))


if __name__ == "__main__":
    unittest.main()
