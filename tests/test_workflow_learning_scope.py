"""Offline regressions for workflow routing and review evidence."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import test_v088_validation_and_autopilot as workflows
import test_v089_smart_launch as launch
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.models import PermissionScope
from oksoko.outcomes import outcome_category
from oksoko.work_execution import WorkExecution


class WorkflowHistoryTests(unittest.TestCase):
    setUp = workflows.WorkExecutionAndBoundedAutopilotTests.setUp
    make_service = workflows.WorkExecutionAndBoundedAutopilotTests.make_service
    run_job = workflows.WorkExecutionAndBoundedAutopilotTests._run_claimed

    def inventory(self, *, policy="SMART_ROUTING", **preferences):
        work = self.make_service([FakeAdapter("one", dynamic_handler=lambda *_: FakeScriptStep(stdout="1 file"))])
        root = self.projects / "repo"
        root.mkdir()
        (root / "notes.txt").write_text("fixture", encoding="utf-8")
        project = work.engine.init_project(root, routing_policy=policy)
        request = dict(mode="shadow", text="How many files are in the folder?", folder="repo")

        def submit(owner, **options):
            scope = {} if owner is None else dict(owner_scope=owner, owner_project_id=project.project_id)
            return work.submit(None, dict(request, request_id=uuid4().hex, **options), **scope)

        for _ in range(3):
            job = self.run_job(work, submit("owner-a", **preferences)["id"])
            self.assertEqual(job["status"], "succeeded", job)
            self.assertEqual([metric["verification"] for metric in job["metrics"]], [1])
        return work, submit

    def test_smart_history_requires_the_same_owner_even_in_the_same_folder(self):
        work, submit = self.inventory(model="fixture-model", effort="high")
        for owner in ("owner-a", "owner-b", None):
            with self.subTest(owner=owner):
                job = submit(owner)
                execution = WorkExecution(work, work._claim())
                self.assertEqual(execution.job_id, job["id"])
                choice = execution._smart_choices("director", ["one"])["one"]
                if owner == "owner-a":
                    self.assertEqual((choice.status, choice.fresh_samples), ("comparable", 3))
                    self.assertEqual(choice.candidate, ("one", "fixture-model", "high"))
                else:
                    self.assertEqual((choice.status, choice.fresh_samples), ("insufficient_samples", 0))
                    self.assertEqual(choice.candidate, ("one", None, None))
        binding = work.folders.bind("repo")
        for owner, project_id, folder, count in (
            ("owner-a", binding["project_id"], binding, 3),
            ("owner-b", binding["project_id"], binding, 0),
            (None, binding["project_id"], binding, 0),
            ("owner-a", binding["project_id"], dict(binding, identity="replaced"), 0),
            ("owner-a", binding["project_id"], None, 0),
            ("owner-a", "other", dict(binding, project_id="other"), 0),
        ):
            with self.subTest(owner=owner, project_id=project_id, folder=folder):
                rows = work.outcomes.verified_attempts(
                    execution.category, "director", project_id=project_id, folder=folder, owner_scope=owner,
                )
                self.assertEqual(len(rows), count)
        self.assertEqual(work.outcomes.lookup(execution.category, "director"), {})

    def test_quality_ranking_uses_the_same_owner_boundary(self):
        work, submit = self.inventory(policy="MAX_QUALITY")
        for owner in ("owner-b", "owner-a"):
            with self.subTest(owner=owner), patch.object(
                work.engine, "run_managed_task", wraps=work.engine.run_managed_task,
            ) as launch:
                job = self.run_job(work, submit(owner)["id"])
                self.assertEqual(job["status"], "succeeded", job)
                rank = launch.call_args.kwargs["director_performance"]
                if owner == "owner-a":
                    self.assertEqual(rank["one"][2], 3)
                else:
                    self.assertEqual(rank, {})

    def test_local_history_matches_only_the_bound_workspace_and_folder(self):
        work = self.make_service([FakeAdapter("one")])
        root = self.projects / "repo"
        root.mkdir()
        project = work.engine.init_project(root)
        binding = work.folders.bind("repo")
        request = dict(mode="auto", text="Summarize the proposal")
        for index, extra in enumerate(({}, {"workspace_id": project.project_id}, {"folder": "repo"})):
            job = work.submit(None, dict(request, request_id=str(index), **extra))
            with work.conversations._database() as db:
                db.execute(
                    """INSERT INTO panel_work_metrics
                       (work_id, stage, task_id, attempt_id, category, role, provider, duration_seconds,
                        verification, verifier, created_at)
                       VALUES (?, 'author', ?, ?, 'analysis:summary', 'director', 'one', 1, 1, 'owner',
                               CURRENT_TIMESTAMP)""", (job["id"], str(index), str(index)),
                )

        def tasks(project_id=None, folder=None):
            return [row["task_id"] for row in work.outcomes.verified_attempts(
                "analysis:summary", "director", project_id=project_id, folder=folder,
            )]

        self.assertEqual(tasks(), ["0"])
        self.assertEqual(tasks(project.project_id), ["1"])
        self.assertEqual(tasks(project.project_id, binding), ["2"])
        self.assertEqual(tasks(project.project_id, dict(binding, identity="replaced")), [])
        self.assertEqual(tasks("other", binding), [])
        self.assertEqual(work.outcomes.verified_attempts(
            "analysis:summary", "director", project_id=project.project_id, folder=binding, owner_scope="owner-a",
        ), [])
        with work.conversations._database() as db:
            db.execute("UPDATE panel_work_metrics SET verifier = NULL WHERE task_id = '0'")
        self.assertEqual(tasks(), ["0"])
        self.assertEqual(tasks(project.project_id), ["1"])

    def test_unidentified_reviewer_cannot_train_even_with_well_formed_checks(self):
        work = self.make_service([FakeAdapter("author"), FakeAdapter("critic")])
        work.submit(None, dict(mode="auto", text="Summarize the proposal", request_id="review"))
        execution = WorkExecution(work, work._claim())
        answer = "A grounded summary."
        check = dict(passed=True, reason="Grounded.", evidence=answer)
        review = SimpleNamespace(director_provider="critic"), json.dumps({"checks": [check] * 3})
        with patch.object(execution, "_stage", return_value=review), \
                patch.object(execution, "_choose", return_value="critic"), \
                patch.object(work, "record_evaluation") as record:
            checks = execution._review_task(answer, {"author"}, "author-task")
            self.assertIsNone(checks[-1]["passed"])
            record.assert_not_called()

    def test_legacy_local_samples_do_not_enter_project_workflows_or_lose_direct_launch_history(self):
        work = self.make_service([FakeAdapter("one")])
        root = self.projects / "repo"
        root.mkdir()
        project = work.engine.init_project(root)
        launch.seed(work.engine, ("one", "director", "fixture-model", "high", True))
        work.submit(None, dict(mode="auto", text="Review", request_id="bound", workspace_id=project.project_id))
        execution = WorkExecution(work, work._claim())
        self.assertEqual(execution._smart_choices("director", ["one"])["one"].fresh_samples, 0)
        with patch.object(work, "smart_choices", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            execution._smart_choices("director", ["one"])
        direct = work.engine.smart_choices(
            "analysis:review", "director", ["one"], scope=PermissionScope.CHAT_ONLY, prompt="Review", project=project,
        )["one"]
        self.assertEqual((direct.status, direct.fresh_samples), ("comparable", 3))

    def test_stage_fallback_does_not_reopen_unbound_local_history(self):
        work = self.make_service([FakeAdapter("one"), FakeAdapter("two")])
        root = self.projects / "repo"
        root.mkdir()
        (root / "notes.txt").write_text("fixture", encoding="utf-8")
        project = work.engine.init_project(root, routing_policy="MAX_QUALITY")
        launch.seed(work.engine, ("one", "director", None, None, True))
        work.submit(None, dict(mode="auto", text="Review", folder="repo", request_id="bound"),
                    owner_scope="owner-a", owner_project_id=project.project_id)
        execution = WorkExecution(work, work._claim())
        rows = []
        read_history = work.engine._routing_history

        def observed(*args, **kwargs):
            history = read_history(*args, **kwargs)
            rows.extend(history)
            return history

        with patch.object(work.engine, "_routing_history", side_effect=observed):
            execution._stage("plan", "Review")
        self.assertEqual(rows, [])


class ComparisonIntentTests(unittest.TestCase):
    def test_reporting_the_differences_is_part_of_the_comparison(self):
        for prompt in ("Compare the two implementations and report the differences",
                       "İki uygulamayı karşılaştır ve farkları raporla"):
            with self.subTest(prompt=prompt):
                self.assertEqual(outcome_category(prompt), "analysis:comparison")
        self.assertEqual(outcome_category("Report the differences"), "analysis:report")
