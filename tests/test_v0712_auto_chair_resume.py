"""Automatic chair continuation through real managed fake-worker tasks."""

import json
import re
from copy import deepcopy
from unittest.mock import patch

from oksoko.adapters.fake import FakeScriptStep
from oksoko.council import Council, council_outcome
from oksoko.models import PermissionScope
from test_v068_council_command import CouncilCommandCase, quota, round_two_evaluation


class Interrupted(BaseException):
    pass


_FINDING = "F-01 | solution.txt | low | Review item | fixture"


class AutoChairResumeTests(CouncilCommandCase):
    def setUp(self):
        super().setUp()
        self.runner = Council(self.engine, self.repo)
        self.synthesis = []

        def reply(request, _, provider):
            if "Synthesize the indexed" in request.prompt:
                self.synthesis.append((provider, request.permission_scope))
                ids = dict.fromkeys(re.findall(r"(?:alpha|beta|r[12]-[12]):(?:F-01|SEG-1)", request.prompt))
                return FakeScriptStep(stdout="\n".join(
                    json.dumps({"id": key, "disposition": "accepted"}) for key in ids
                ))
            if "Reconsider your independent review" in request.prompt:
                return FakeScriptStep(stdout=round_two_evaluation(_FINDING, _FINDING))
            return FakeScriptStep(stdout=_FINDING)

        for adapter in (self.alpha, self.beta):
            self.enterContext(patch.object(adapter, "_dynamic_handler",
                                           lambda request, count, name=adapter.name: reply(request, count, name)))

    def interrupted_before_plan(self, **options):
        ids = []
        with (patch.object(self.runner, "_chair_plan", side_effect=Interrupted),
              self.assertRaises(Interrupted)):
            self.runner.run("Review", members=["beta", "alpha"], on_start=ids.append, **options)
        return self.runner.read(ids[0])

    def save(self, run):
        self.runner._save_summary(self.runner.state / run["id"], run)

    def assert_held(self, run, reason):
        self.save(run)
        with patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as delegate:
            result = self.runner.retry(run["id"], resume_chair=True)
        delegate.assert_not_called()
        self.assertEqual(result["chair_continuation"], reason)

    def test_requires_authorization_and_recovers_receipt_without_redispatch(self):
        run = self.interrupted_before_plan()
        self.assertEqual([entry["provider"] for entry in run["round_reports"]["1"]], ["beta", "alpha"])
        self.assertIsNone(run["roles"]["chair"])
        self.runner.retry(run["id"])
        self.assertEqual(self.synthesis, [])
        receipt = self.runner._store_chair_receipt

        def interrupt_after_receipt(*args):
            receipt(*args)
            raise Interrupted()

        with (patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as delegate,
              patch.object(self.runner, "_store_chair_receipt", side_effect=interrupt_after_receipt),
              self.assertRaises(Interrupted)):
            self.runner.retry(run["id"], resume_chair=True)
        delegate.assert_called_once()
        self.assertEqual(delegate.call_args.kwargs["_council_attempt_limit"], 1)
        self.assertEqual(self.synthesis, [("beta", PermissionScope.READ_ONLY)])
        dispatched = self.runner.read(run["id"])
        self.assert_held(dict(dispatched, roles={**dispatched["roles"], "chair": None}), "receipt_unverified")
        self.save(dispatched)
        resumed = self.runner.retry(run["id"], resume_chair=True)
        self.assertEqual(resumed["chair_continuation"], "completed")
        self.assertEqual(resumed["synthesis_plan"]["providers"], ["beta", "alpha"])
        self.assertEqual(len(resumed["synthesis_calls"]), 1)
        self.assertTrue(council_outcome(self.runner.read(run["id"]))["complete"])
        self.assertEqual(len(self.synthesis), 1)

    def test_review_retry_finishes_before_any_chair_plan(self):
        stage = self.runner._stage

        def interrupt_second_review(summary, session, member, *args, **kwargs):
            if summary["phase"] == "review" and member["provider"] == "beta":
                raise Interrupted()
            return stage(summary, session, member, *args, **kwargs)

        ids = []
        with (patch.object(self.runner, "_stage", side_effect=interrupt_second_review),
              self.assertRaises(Interrupted)):
            self.runner.run("Review", members=["alpha", "beta"], on_start=ids.append)
        self.assert_held(self.runner.read(ids[0]), "member_evidence_incomplete")
        reviewed = self.runner.retry(ids[0])
        self.assertEqual(reviewed["retried_rounds"]["1"], 1)
        self.assertNotIn("synthesis_plan", reviewed)
        self.assertEqual(self.synthesis, [])
        result = self.runner.retry(ids[0], resume_chair=True)
        self.assertEqual(result["chair_continuation"], "completed")
        self.assertEqual(self.synthesis, [("alpha", PermissionScope.READ_ONLY)])

    def test_two_round_frozen_reviews_can_resume(self):
        run = self.interrupted_before_plan(rounds=2)
        self.assertTrue(run["round_2_complete"])
        result = self.runner.retry(run["id"], resume_chair=True)
        self.assertEqual(result["chair_continuation"], "completed")
        self.assertEqual(result["frozen_binding"], run["frozen_binding"])
        self.assertEqual(self.synthesis, [("beta", PermissionScope.READ_ONLY)])

    def test_missing_intent_and_contradictory_synthesis_evidence_hold(self):
        run = self.interrupted_before_plan()
        legacy = deepcopy(run)
        legacy.pop("auto_chair_pending")
        self.assert_held(legacy, "chair_selection_required")
        for evidence in ({"active_synthesis_call": 0}, {"findings_sha256": "unknown"},
                         {"quota_task_keys": [*run["quota_task_keys"], "unexplained"]}):
            with self.subTest(evidence=evidence):
                self.assert_held(dict(run, **evidence), "receipt_unverified")

    def test_swapped_reviewer_task_identity_holds(self):
        run = self.interrupted_before_plan()
        first, second = run["members"]
        first["task_id"], second["task_id"] = second["task_id"], first["task_id"]
        first["task_key"], second["task_key"] = second["task_key"], first["task_key"]
        first_report, second_report = run["round_reports"]["1"]
        first_report["task_id"], second_report["task_id"] = second_report["task_id"], first_report["task_id"]
        self.assert_held(run, "member_evidence_incomplete")

    def test_existing_explicit_plan_with_lost_or_changed_role_holds(self):
        stage = self.runner._stage

        def interrupt_chair(summary, *args, **kwargs):
            if summary["phase"] == "synthesis":
                raise Interrupted()
            return stage(summary, *args, **kwargs)

        ids = []
        with (patch.object(self.runner, "_stage", side_effect=interrupt_chair),
              self.assertRaises(Interrupted)):
            self.runner.run("Review", members=["alpha", "beta"], chair="beta", on_start=ids.append)
        run = self.runner.read(ids[0])
        for replacement in (None, self.runner._copy_plan(run["members"][0])):
            with self.subTest(replacement=replacement):
                self.assert_held(dict(run, roles={**run["roles"], "chair": replacement}), "receipt_unverified")
        self.save(run)
        self.assertEqual(self.runner.retry(ids[0], resume_chair=True)["chair_continuation"], "completed")
        self.assertEqual(self.synthesis, [("beta", PermissionScope.READ_ONLY)])

    def test_quota_denial_preserves_pending_intent(self):
        run = self.interrupted_before_plan()
        for adapter in (self.alpha, self.beta):
            adapter.set_quota_snapshot(quota(adapter.name, 0))
        result = self.runner.retry(run["id"], resume_chair=True)
        self.assertEqual(result["chair_continuation"], "quota_wait")
        self.assertNotIn("synthesis_plan", result)
        self.assertEqual(self.synthesis, [])
