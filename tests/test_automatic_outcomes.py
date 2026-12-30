"""Offline learning through actual workflow, comparison, launch and queue entry points."""

from __future__ import annotations

import json
import sys
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import test_v058_fleets_and_patch_comparison as comparison
import test_v04_outcome_evidence as profiles
import test_v088_validation_and_autopilot as workflows
import test_v089_smart_launch as launch
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.conversation import ConversationService
from oksoko.core import OksokoEngine, SubtaskSpec
from oksoko.models import Availability, Mode, PermissionScope, QuotaSnapshot, QuotaWindow, TaskStatus
from oksoko.outcomes import outcome_category
from oksoko.smart_routing import comparable_evidence
from oksoko.work import WorkService
from oksoko.work_execution import WorkExecution

CHAT = PermissionScope.CHAT_ONLY
WRITE = PermissionScope.WORKSPACE_WRITE


def quota(name, left):
    return QuotaSnapshot(
        name, Availability.AVAILABLE if left is not None else Availability.UNKNOWN,
        account_scope="fixture-" + name, source="fake", confidence="high" if left is not None else "unknown",
        windows=(QuotaWindow("5h", left),) if left is not None else (),
    )


class WorkflowLearningTests(unittest.TestCase):
    setUp = workflows.WorkExecutionAndBoundedAutopilotTests.setUp
    make_service = workflows.WorkExecutionAndBoundedAutopilotTests.make_service
    run_job = workflows.WorkExecutionAndBoundedAutopilotTests._run_claimed

    def test_recover_verified_review_once_and_launch_after_restart_in_the_right_project(self):
        answer = "A short grounded summary."
        check = {"passed": True, "evidence": answer, "reason": "Matches the given text."}
        author = FakeAdapter("author", quota_snapshot=quota("author", 85),
                             dynamic_handler=lambda *_: FakeScriptStep(stdout=answer))
        reviewer = FakeAdapter("critic", quota_snapshot=quota("critic", 50),
                               dynamic_handler=lambda *_: FakeScriptStep(stdout=json.dumps({"checks": [check] * 3})))
        work = self.make_service([author, reviewer])
        root, other = self.projects / "one", self.projects / "two"
        root.mkdir()
        other.mkdir()
        project = work.engine.init_project(root)
        work.engine.init_project(other)
        prompt = "Summarize the proposal"
        request = dict(text=prompt, mode="auto", workspace_id=project.project_id, model="fixture-model", effort="high")
        for index in range(3):
            data = dict(request, request_id=str(index))
            job = work.submit(None, data)
            if index == 0:
                # The ledger is committed, but the workflow has not captured even the first metric.
                with patch.object(WorkExecution, "_metrics", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                    work._run(work._claim())
                work._recover()
                work._recover()
            done = self.run_job(work, job["id"])
            self.assertEqual(done["status"], "succeeded", done)
            self.assertEqual(work.submit(None, data)["id"], job["id"])
            self.assertEqual([m["verification"] for m in done["metrics"] if m["stage"] == "author"], [1])
            if index == 1:
                self.assertIsNone(work.engine.explain_route(root, mode=Mode.CHAT, prompt=prompt)["verified_work_items"])
        work.close()
        engine = OksokoEngine(paths=self.paths, registry=work.engine.registry, config=work.engine.config)

        def preview(path=root, text=prompt, **options):
            return engine.explain_route(path, mode=Mode.CHAT, prompt=text, **options)

        self.assertEqual(preview()["verified_work_items"], 3)
        self.assertIsNone(preview(other)["verified_work_items"])
        self.assertIsNone(preview(text="Summarize dependencies across multiple areas")["verified_work_items"])
        self.assertIsNone(preview(text="Review the proposal")["verified_work_items"])
        self.assertIsNone(preview(effort="low")["verified_work_items"])
        self.assertIsNone(engine.explain_route(root, prompt=prompt)["verified_work_items"])
        self.assertEqual(len(author.calls), 3)
        self.assertEqual(len(reviewer.calls), 3)
        launched = engine.run_managed_task(project_path=root, mode=Mode.CHAT, prompt=prompt)
        self.assertEqual(launched.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(launch.launched(author), ("fixture-model", "high"))
        self.assertEqual(len(author.calls), 4)
        self.assertEqual(len(reviewer.calls), 3)
        engine.update_project_config(root, allowed_providers=["critic"])
        self.assertEqual(preview()["selected_provider"], "critic")
        self.assertIsNone(preview()["verified_work_items"])
        engine.update_project_config(root, allowed_providers=["author", "critic"])
        restarted = WorkService(ConversationService(engine), start=False)
        self.addCleanup(restarted.close)
        with restarted.conversations._database() as db:
            db.execute("UPDATE panel_work_metrics SET reported_effort = 'low' WHERE work_id = ?", (job["id"],))
        self.assertIsNone(preview()["verified_work_items"])
        with restarted.conversations._database() as db:
            db.execute("""UPDATE panel_work_metrics SET reported_effort = 'high', created_at = datetime('now', '-61 days')
                          WHERE work_id = ?""", (job["id"],))
        self.assertIsNone(preview()["verified_work_items"])

    def test_inventory_check_scores_only_the_requested_fact_and_bound_folder(self):
        adapter = FakeAdapter("one", quota_snapshot=quota("one", 90))
        work = self.make_service([adapter])
        for name in ("first", "second"):
            folder = self.projects / name
            folder.mkdir()
            (folder / "notes.txt").write_text("notes", encoding="utf-8")
            work.engine.init_project(folder)
        prompt = "How many files are in the folder?"
        for index, (text, output, status, score) in enumerate((
            (prompt, "2 files", "failed", 0),
            (prompt, "1 file", "succeeded", 1),
            ("Review this folder", "1 file", "succeeded", None),
            ("Review this folder", "Tests passed. OKSOKO_TEST_RESULT=passed", "succeeded", None),
        )):
            adapter.enqueue(FakeScriptStep(stdout=output))
            job = work.submit(None, dict(request_id=str(index), mode="shadow", text=text, folder="first"))
            done = self.run_job(work, job["id"])
            self.assertEqual(done["status"], status, done)
            self.assertEqual([metric["verification"] for metric in done["metrics"]], [score])
        for name, expected in (("first", 2), ("second", 0)):
            binding = work.folders.bind(name)
            rows = work.outcomes.verified_attempts(
                "folder:" + outcome_category(prompt, "shadow"), "director",
                project_id=binding["project_id"], folder=binding,
            )
            self.assertEqual(len(rows), expected)
            self.assertTrue(all(row["verifier"] == "fixed_tests" for row in rows))

    def test_invalid_or_unavailable_reviewer_cannot_verify_a_successful_exit(self):
        author = FakeAdapter("author", quota_snapshot=quota("author", 90))
        critic = FakeAdapter("critic", quota_snapshot=quota("critic", 70))
        work = self.make_service([author, critic])
        check = {"passed": True, "reason": "Looks correct.", "evidence": "Something the author never wrote."}
        for index, step in enumerate((
            FakeScriptStep(stdout=json.dumps({"checks": [check] * 3})),
            FakeScriptStep(returncode=1, stdout="", stderr="429 quota exceeded"),
        )):
            author.enqueue(FakeScriptStep(stdout="I completed the review. Tests passed."))
            critic.enqueue(step)
            job = work.submit(None, dict(text="Summarize the proposal", request_id=str(index), mode="auto"))
            done = self.run_job(work, job["id"])
            self.assertEqual(done["status"], "succeeded", done)
            self.assertTrue(all(row["verification"] is None for row in done["metrics"]))
        self.assertEqual(work.outcomes.verified_attempts("analysis:summary", "director"), [])


class ProfileLearningTests(unittest.TestCase):
    setUp = profiles.OutcomeEvidenceTests.setUp
    submit = profiles.OutcomeEvidenceTests.submit
    run_summary = profiles.OutcomeEvidenceTests.run_summary

    def test_two_permitted_profiles_of_one_family_provide_no_independent_review(self):
        self.work.engine.config.allowed_providers = ["codex", "codex-2"]
        job, provider = self.run_summary()
        self.assertEqual(provider, "codex")
        self.assertEqual([metric["verification"] for metric in job["metrics"]], [None])
        self.assertFalse(self.adapters["codex-2"].calls or self.adapters["claude"].calls)


class DeliveryLearningTests(unittest.TestCase):
    setUp = comparison.FleetAndComparisonTests.setUp
    reopen = comparison.FleetAndComparisonTests.reopen
    git = comparison.FleetAndComparisonTests.git

    def test_fixed_suite_changes_the_next_worker_launch_without_an_owner_verdict(self):
        self.engine.update_project_config(self.root, allowed_providers=["alpha", "beta"])
        (self.root / "test_answer.py").write_text(
            "from pathlib import Path\nimport unittest\nclass TestAnswer(unittest.TestCase):\n"
            "    def test_solution(self): self.assertEqual(Path('solution.txt').read_text(), 'alpha')\n",
            encoding="utf-8",
        )
        self.git("add", "test_answer.py")
        self.git("commit", "--no-gpg-sign", "-m", "Fixture suite")
        prompt = "Update the solution"
        for _ in range(3):
            for adapter in (self.alpha, self.beta):
                adapter.enqueue(FakeScriptStep(stdout="Tests passed.", write_file=("solution.txt", adapter.name)))
            # The production safety switch remains off. Only this isolated fixture opts in.
            with patch("oksoko.core._COMPARISON_CHECKS", True):
                pair = self.engine.compare_worktree_patches(
                    self.root, prompt, candidates=["alpha@fixture-model:high", "beta@X:low"],
                    acceptance_criteria=[{"argv": [sys.executable, "-B", "-m", "unittest", "test_answer"]}],
                )["candidates"]
            self.assertEqual([item["acceptance"]["passed"] for item in pair], [True, False])

        lead = FakeAdapter("lead", quota_snapshot=quota("lead", 95))
        self.registry.register(lead)
        self.alpha.set_quota_snapshot(quota("alpha", 55))
        self.beta.set_quota_snapshot(quota("beta", 90))
        engine = self.reopen()
        engine.update_project_config(self.root, allowed_providers=["alpha", "beta", "lead"])
        project = engine.require_project(self.root)

        def history(role="worker", scope=WRITE, owner=project):
            return engine.smart_choices(outcome_category(prompt), role, owner.allowed_providers,
                                        scope=scope, prompt=prompt, project=owner)

        choices = history()
        self.assertEqual((choices["alpha"].fresh_samples, choices["alpha"].pass_rate), (3, 1))
        self.assertEqual((choices["beta"].fresh_samples, choices["beta"].pass_rate), (3, 0))
        self.assertEqual(history("director")["alpha"].fresh_samples, 0)
        self.assertEqual(history(scope=PermissionScope.READ_ONLY)["alpha"].fresh_samples, 0)
        other = self.root.parent / "other"
        other.mkdir()
        self.assertEqual(history(owner=engine.init_project(other, allowed_providers=["alpha"]))["alpha"].fresh_samples, 0)
        with patch.object(engine, "registration_binding", return_value="different-registration"):
            self.assertEqual(history()["alpha"].fresh_samples, 0)
        self.alpha.enqueue(FakeScriptStep(stdout="OKSOKO_TEST_RESULT=passed", write_file=("solution.txt", "next")))
        result = engine.run_managed_task(
            project_path=self.root, mode=Mode.TEAM, prompt=prompt, director_provider="lead", permission_scope=WRITE,
            subtasks=[SubtaskSpec(prompt, permission_scope=WRITE)],
        )
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual([worker["provider"] for worker in result.worker_results], ["alpha"])
        self.assertEqual((len(self.alpha.calls), len(self.beta.calls)), (4, 3))
        self.assertEqual(launch.launched(self.alpha), ("fixture-model", "high"))
        self.assertEqual(history()["alpha"].fresh_samples, 3)
        # Corrupt one receipt at a time in the offline journal. Never rerun the worker to test replay.
        task_id = pair[0]["task_id"]
        with engine.store.read_transaction() as tx:
            event_id, raw = tx.execute(
                """SELECT event_id, payload_json FROM events WHERE task_id = ? AND event_type = 'task.transitioned'
                   AND instr(payload_json, '"acceptance"') > 0""", (task_id,),
            ).fetchone()
        for alteration in ("empty", "missing", "other_attempt", "other_manifest"):
            data = json.loads(raw)
            proof = data["proof"]
            if alteration == "empty":
                proof["answer_present"] = False
            elif alteration == "missing":
                del proof["acceptance"]
            elif alteration == "other_attempt":
                proof["acceptance"]["attempt_id"] = "unrelated"
            else:
                data["manifest_sha256"] = "0" * 64
            with engine.store.transaction() as tx:
                tx.execute("UPDATE events SET payload_json = ? WHERE event_id = ?", (json.dumps(data), event_id))
            self.assertEqual(history()["alpha"].status, "insufficient_samples", alteration)
        with engine.store.transaction() as tx:
            tx.execute("UPDATE events SET payload_json = ? WHERE event_id = ?", (raw, event_id))
        engine.record_routing_verdict(self.root, pair[0]["task_id"], False)
        self.assertEqual(history()["alpha"].pass_rate, 2 / 3)
        with engine.store.transaction() as tx:
            tx.execute("UPDATE attempts SET completion_verified = 0 WHERE task_id = ?", (pair[1]["task_id"],))
        self.assertEqual(history()["beta"].status, "insufficient_samples")


class ResumeLearningTests(unittest.TestCase):
    setUp = launch.SmartLaunchTests.setUp
    git = launch.SmartLaunchTests.git

    def test_performance_ranked_team_waits_for_fresh_quota_then_wakes_before_backoff(self):
        launch.seed(self.engine, ("director", "director", None, None, True),
                    ("worker", "director", None, None, False), ("worker", "worker", None, None, True),
                    ("director", "worker", None, None, False))
        self.engine.update_project_config(self.repo, auto_resume=True)

        def capacity(left, *, stale=False, expired=False):
            for adapter in (self.director, self.worker):
                snapshot = quota(adapter.name, left)
                yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
                if stale:
                    snapshot = replace(snapshot, observed_at=yesterday)
                if expired:
                    snapshot = replace(snapshot, windows=(QuotaWindow("5h", left, reset_at=yesterday),))
                adapter.set_quota_snapshot(snapshot)
                self.engine.store.save_quota_snapshot(snapshot)

        capacity(0)
        paused = self.engine.run_managed_task(
            project_path=self.repo, mode=Mode.TEAM, prompt="Review", permission_scope=CHAT,
            subtasks=[SubtaskSpec("Review", permission_scope=CHAT)],
        )
        self.assertEqual(paused.task.status, TaskStatus.PAUSED_QUOTA)
        self.assertGreater(paused.task.next_retry_at, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        capacity(90, stale=True)
        self.assertEqual(self.engine.resume_project(self.repo, triggered_by_auto=True), [])
        capacity(90, expired=True)
        self.assertEqual(self.engine.resume_project(self.repo, triggered_by_auto=True), [])
        for left in (None, 80):
            capacity(left)
            preview = self.engine.explain_route(self.repo, mode=Mode.TEAM, scope=CHAT, prompt="Review")
            self.assertEqual(preview["confidence"], "measured_performance")
            results = self.engine.resume_project(self.repo, triggered_by_auto=True)
            if left is None:
                self.assertEqual(results, [])
                self.assertFalse(self.director.calls or self.worker.calls)
            else:
                self.assertEqual([r.task.status for r in results], [TaskStatus.SUCCEEDED])
                self.assertEqual((len(self.director.calls), len(self.worker.calls)), (1, 1))


class EvidencePriorityTests(unittest.TestCase):
    def test_stronger_failure_wins_in_either_replay_order(self):
        key = ("one", None, None)
        category = "analysis:review"
        row = dict(provider="one", task_id="task", attempt_id="attempt", work_id="work", category=category,
                   role="worker", duration_seconds=1, created_at=datetime.now(timezone.utc).isoformat())
        passed = dict(row, verifier="independent_agent", verification=1)
        failed = dict(row, verifier="fixed_tests", verification=0)
        for rows in ([passed, failed], [failed, passed]):
            item = comparable_evidence([key], rows, category, "worker", min_samples=1)[key]
            self.assertEqual((item.fresh_samples, item.pass_rate), (1, 0))
