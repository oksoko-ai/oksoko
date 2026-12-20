"""Offline tests for durable council launch and reviewer identity evidence."""

import json
from dataclasses import replace
from unittest.mock import patch

from oksoko.adapters.fake import FakeScriptStep
from oksoko.core import QuotaAdmissionDenied, TaskCanceledError
from oksoko.council import Council, council_outcome
from oksoko.models import ErrorKind, TaskStatus, utc_now_iso
from test_v068_council_command import CouncilCommandCase, quota
from test_v0712_council_chair import decisions
from test_v0712_council_sources import turn


_FINDING = "F-01 | solution.txt | low | Review item | fixture"


class ReplayBindingTests(CouncilCommandCase):
    def setUp(self):
        super().setUp()
        self.runner = Council(self.engine, self.repo)
        for adapter in (self.alpha, self.beta):
            adapter._dynamic_handler = lambda request, _: FakeScriptStep(
                stdout=decisions(request.prompt) if "Synthesize the indexed" in request.prompt else _FINDING
            )

    def failed_chair(self, *, quota=False):
        handle = self.alpha._dynamic_handler

        def fail(request, count):
            if "Synthesize the indexed" in request.prompt:
                return FakeScriptStep(returncode=1, stderr="rate limit exceeded" if quota else "connection closed")
            return handle(request, count)

        with patch.object(self.alpha, "_dynamic_handler", side_effect=fail):
            run = self.runner.run("Review", members=["alpha", "beta"], chair="alpha")
        chair = run["roles"]["chair"]
        self.assertTrue(chair["started"])
        self.assertEqual(chair["attempts"], 1)
        self.assertIn(chair["task_key"], run["quota_task_keys"])
        return run

    def assert_chair_held(self, run, reason):
        self.runner._save_summary(self.runner.state / run["id"], run)
        with patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as delegate:
            result = self.runner.retry(run["id"], resume_chair=True)
        delegate.assert_not_called()
        self.assertEqual(result["chair_continuation"], reason)
        self.assertFalse(council_outcome(self.runner.read(run["id"]))["complete"])

    def test_unsuccessful_chair_with_lost_attempts_cannot_be_resent(self):
        for paused in (False, True):
            with self.subTest(paused=paused):
                run = self.failed_chair(quota=paused)
                task_id = run["roles"]["chair"]["task_id"]
                store = self.engine.store
                self.assertTrue(store.list_attempts(task_id))
                with store.transaction() as tx:
                    if paused:
                        tx.execute("UPDATE tasks SET status='paused_quota', error_kind=? WHERE task_id=?",
                                   (ErrorKind.QUOTA_EXHAUSTED.value, task_id))
                    tx.execute("DELETE FROM attempts WHERE task_id=?", (task_id,))
                if paused:
                    self.alpha.set_quota_snapshot(replace(quota("alpha"), confidence="high", source="fixture",
                                                         observed_at=utc_now_iso()))
                    self.engine.recover_quota("alpha", confirmed=True, reason="synthetic_reset")
                self.assertEqual(store.get_task(task_id).status,
                                 TaskStatus.PAUSED_QUOTA if paused else TaskStatus.FAILED)
                self.assertEqual(store.list_attempts(task_id), [])
                self.assert_chair_held(run, "receipt_unverified")

    def test_combined_journal_loss_cannot_hide_uncertain_chair_launch(self):
        run = self.failed_chair()
        chair = run["roles"]["chair"]
        task_id = chair["task_id"]
        with self.engine.store.transaction() as tx:
            tx.execute("UPDATE attempts SET status='launch_uncertain', launch_acknowledged=0 WHERE task_id=?",
                       (task_id,))
        del run["synthesis_calls"]
        del chair["task_key"]
        # Even without a task ID in the role, its stage count and start flag survive.
        del chair["task_id"]
        self.assert_chair_held(run, "receipt_unverified")

    def source_synthesis(self):
        reference = json.dumps({"type": "SOURCE_REVIEW", "path": "solution.txt", "observation": "Original fixture."})
        proof = turn("cat -- solution.txt", stdout="original\n").output_summary(4096).metadata["source_reads"]
        for adapter in (self.alpha, self.beta):
            adapter.supports_source_read_receipt = True

            def handle(request, _):
                output = (decisions(request.prompt) if "Synthesize the indexed" in request.prompt
                          else _FINDING + "\n" + reference)
                return FakeScriptStep(stdout=output)

            def parse(*args, original=adapter.parse_output, **kwargs):
                result = original(*args, **kwargs)
                return replace(result, raw_metadata={**result.raw_metadata, "source_reads": proof})

            self.enterContext(patch.object(adapter, "_dynamic_handler", side_effect=handle))
            self.enterContext(patch.object(adapter, "parse_output", side_effect=parse))
        save_summary = self.runner._save_summary

        def interrupt(directory, summary):
            save_summary(directory, summary)
            if summary["synthesis_status"] == "valid" and summary["status"] == "running":
                raise TaskCanceledError("Fixture interrupted after synthesis.")

        with patch.object(self.runner, "_save_summary", side_effect=interrupt):
            run = self.runner.run("Review\nSource files: solution.txt", members=["alpha", "beta"], chair="alpha")
        self.assertEqual((run["status"], run["synthesis_status"]), ("stopped", "valid"))
        self.assertTrue(council_outcome(run)["participation_complete"])
        return run

    def test_verified_reviewer_task_cannot_count_for_another_reviewer(self):
        run = self.source_synthesis()
        alpha, beta = run["members"]
        store = self.engine.store
        with store.transaction() as tx:
            tx.execute("UPDATE attempts SET completion_verified=0 WHERE task_id=?", (beta["task_id"],))
        self.assertFalse(store.completion_verified(beta["task_id"]))
        self.assertTrue(store.completion_verified(alpha["task_id"]))
        beta["task_id"] = run["round_reports"]["1"][1]["task_id"] = alpha["task_id"]
        self.assert_chair_held(run, "member_evidence_incomplete")
        beta["source_review"] = run["round_reports"]["1"][1]["source_review"] = alpha["source_review"]
        beta["task_key"] = alpha["task_key"]
        self.assert_chair_held(run, "member_evidence_incomplete")

    def test_independent_source_tasks_require_their_own_verified_attempts(self):
        run = self.source_synthesis()
        alpha, beta = run["members"]
        self.assertNotEqual(alpha["task_id"], beta["task_id"])
        receipt = beta["source_review"]
        original = receipt["attempt_id"]
        self.assertNotEqual(original, alpha["source_review"]["attempt_id"])
        receipt["attempt_id"] = alpha["source_review"]["attempt_id"]
        run["round_reports"]["1"][1]["source_review"] = receipt
        self.assert_chair_held(run, "member_evidence_incomplete")
        receipt["attempt_id"] = original
        self.runner._save_summary(self.runner.state / run["id"], run)
        with patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as delegate:
            result = self.runner.retry(run["id"], resume_chair=True)
        delegate.assert_not_called()
        self.assertEqual(result["chair_continuation"], "completed")
        self.assertTrue(council_outcome(self.runner.read(run["id"]))["complete"])

    def preadmission_quota_denial(self):
        original = self.engine.delegate_subtask

        def deny_chair(**kwargs):
            if "Synthesize the indexed" in kwargs["spec"].description:
                with patch.object(self.engine, "_enforce_explicit_reserve_admission",
                                  side_effect=QuotaAdmissionDenied("Fixture quota changed before admission.")):
                    return original(**kwargs)
            return original(**kwargs)

        with patch.object(self.engine, "delegate_subtask", side_effect=deny_chair):
            run = self.runner.run("Review", members=["alpha", "beta"], chair="alpha")
        self.assertEqual(run["stop_code"], "quota_wait")
        run = self.runner.read(run["id"])
        call, = run["synthesis_calls"]
        self.assertIsNone(call["task_id"])
        self.assertIsNone(self.engine.store.find_task_by_idempotency_key(
            self.project.project_id, call["dispatch"]["task_key"],
        ))
        return run

    def test_preadmission_quota_denial_can_resume_once_authorized(self):
        run = self.preadmission_quota_denial()
        before = len(self.alpha.calls)
        pending = self.runner.retry(run["id"])
        self.assertEqual(pending["chair_continuation"], "authorization_required")
        self.assertEqual(len(self.alpha.calls), before)
        result = self.runner.retry(run["id"], resume_chair=True)
        self.assertEqual(len(self.alpha.calls), before + 1)
        self.assertEqual(result["chair_continuation"], "completed")
        self.assertTrue(council_outcome(self.runner.read(run["id"]))["complete"])

    def test_quota_wait_with_no_task_or_preadmission_proof_fails_closed(self):
        run = self.preadmission_quota_denial()
        call, = run["synthesis_calls"]
        self.assertEqual(call.pop("preadmission_quota_denial"), call["dispatch"]["task_key"])
        self.assert_chair_held(run, "receipt_unverified")
        call["preadmission_quota_denial"] = "council:" + "0" * 64
        self.assert_chair_held(run, "receipt_unverified")
