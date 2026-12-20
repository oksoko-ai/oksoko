"""Offline regressions for council retry and chair replay admission."""

import json
from dataclasses import replace
from unittest.mock import patch

import test_v0712_council_chair as chair_fixtures
from oksoko.adapters.fake import FakeScriptStep
from oksoko.core import TaskCanceledError
from oksoko.council import Council, council_outcome
from oksoko.models import ErrorKind
from test_v068_council_command import CouncilCommandCase, quota
from test_v0712_council_chair import Interrupted, decisions
from test_v0712_council_sources import turn

_FINDING = "F-01 | solution.txt | low | Review item | fixture"


class ReplayGuardTests(CouncilCommandCase):
    def setUp(self):
        super().setUp()
        self.runner = Council(self.engine, self.repo)
        for adapter in (self.alpha, self.beta, self.gamma):
            adapter._dynamic_handler = lambda request, _: FakeScriptStep(stdout=(
                decisions(request.prompt) if "Synthesize the indexed" in request.prompt else _FINDING
            ))

    def test_single_reviewer_cannot_retry_through_quorum(self):
        stopped = self.runner.run("Review", members=["alpha"], chair="alpha")
        self.assertEqual(stopped["status"], "stopped")
        self.runner.retry(stopped["id"])
        result = self.runner.retry(stopped["id"], resume_chair=True)
        self.assertFalse(council_outcome(result)["complete"])
        self.assertEqual(self.alpha.calls, [])

    def test_source_retry_does_not_dispatch_if_mandatory_reviewer_is_unavailable(self):
        for adapter in (self.alpha, self.beta, self.gamma):
            adapter.supports_source_read_receipt = True
        for fault in ("unsupported", "changed", "ineligible"):
            with self.subTest(fault=fault):
                ids = []
                with (patch.object(self.runner, "_report", side_effect=Interrupted),
                      self.assertRaises(Interrupted)):
                    self.runner.run("Review\nSource files: solution.txt", members=["alpha", "beta", "gamma"],
                                    chair="alpha", on_start=ids.append)
                with patch.object(self.beta, "supports_source_read_receipt", fault != "unsupported"):
                    registration = self.runner._registration
                    with patch.object(self.runner, "_registration", side_effect=lambda name: (
                        "changed" if fault == "changed" and name == "beta" else registration(name)
                    )):
                        self.beta.set_quota_snapshot(quota("beta", 0 if fault == "ineligible" else 80))
                        before = sum(len(worker.calls) for worker in (self.alpha, self.beta, self.gamma))
                        self.runner.retry(ids[0])
                        self.assertEqual(sum(len(worker.calls) for worker in (self.alpha, self.beta, self.gamma)), before)

    def test_chair_continuation_requires_saved_source_evidence(self):
        reference = json.dumps({"type": "SOURCE_REVIEW", "path": "solution.txt", "observation": "Original fixture."})
        proof = turn("cat -- solution.txt", stdout="original\n").output_summary(4096).metadata["source_reads"]
        for adapter in (self.alpha, self.beta):
            adapter.supports_source_read_receipt = True
            adapter._dynamic_handler = lambda *_: FakeScriptStep(stdout=_FINDING + "\n" + reference)

            def parse(*args, original=adapter.parse_output, **kwargs):
                result = original(*args, **kwargs)
                return replace(result, raw_metadata={**result.raw_metadata, "source_reads": proof})

            self.enterContext(patch.object(adapter, "parse_output", side_effect=parse))

        stage = self.runner._stage

        def interrupt(summary, *args, **kwargs):
            if summary["phase"] == "synthesis":
                raise TaskCanceledError("Fixture paused before chair admission.")
            return stage(summary, *args, **kwargs)

        with patch.object(self.runner, "_stage", side_effect=interrupt):
            run = self.runner.run("Review\nSource files: solution.txt", members=["alpha", "beta"], chair="alpha")
        self.assertTrue(council_outcome(run)["participation_complete"])
        self.assertEqual(run["phase"], "synthesis")
        run["round_reports"]["1"][1].pop("source_review")
        self.runner._save_summary(self.runner.state / run["id"], run)
        before = len(self.alpha.calls)
        resumed = self.runner.retry(run["id"], resume_chair=True)
        self.assertEqual(resumed["chair_continuation"], "member_evidence_incomplete")
        self.assertFalse(council_outcome(resumed)["complete"])
        self.assertEqual(len(self.alpha.calls), before)

    def test_partial_retry_can_use_an_already_reported_reviewer_for_quorum(self):
        with patch.object(self.beta, "_dynamic_handler", return_value=FakeScriptStep(
            returncode=1, stderr="connection closed"
        )):
            stopped = self.runner.run("Review", members=["alpha", "beta"], chair="alpha")
        self.assertEqual([m["status"] for m in stopped["members"]], ["reported", "failed"])
        counts = len(self.alpha.calls), len(self.beta.calls)
        result = self.runner.retry(stopped["id"])
        self.assertEqual([m["status"] for m in result["members"]], ["reported", "reported"])
        self.assertEqual((len(self.alpha.calls), len(self.beta.calls)), (counts[0], counts[1] + 1))

    def test_policy_refusal_is_terminal_on_member_and_in_existing_skip_history(self):
        for historical in (False, True):
            with self.subTest(historical=historical):
                with patch.object(self.beta, "_dynamic_handler", return_value=FakeScriptStep(
                    returncode=1, stderr="content_policy_violation"
                )):
                    run = self.runner.run("Review", members=["alpha", "beta"], chair="alpha")
                beta = run["members"][1]
                self.assertEqual(run["skipped"][0]["error_kind"], ErrorKind.POLICY_REFUSAL.value)
                if historical:
                    beta.pop("error_kind", None)
                    self.runner._save_summary(self.runner.state / run["id"], run)
                count = len(self.beta.calls)
                result = self.runner.retry(run["id"])
                self.assertEqual(len(self.beta.calls), count)
                self.assertEqual(result["members"][1]["status"], "failed")
                if not historical:
                    self.assertEqual(beta.get("error_kind"), ErrorKind.POLICY_REFUSAL.value)

    def saved_before_receipt(self):
        persisted = []

        def interrupt(directory, summary, call, response, save):
            persisted.append(self.runner.read(summary["id"]))
            raise Interrupted

        with (patch.object(self.runner, "_store_chair_receipt", side_effect=interrupt),
              self.assertRaises(Interrupted)):
            self.runner.run("Review", members=["alpha", "beta"], chair="alpha")
        return persisted[0]

    def test_changed_or_missing_saved_dispatch_key_cannot_hide_a_launch(self):
        summary = self.saved_before_receipt()
        run = summary["id"]
        call = summary["synthesis_calls"][0]
        dispatch = call["dispatch"].copy()
        for field in ("task_key", "dispatch", "call"):
            with self.subTest(field=field):
                if field == "task_key":
                    call["dispatch"]["task_key"] = "council:" + "0" * 64
                elif field == "dispatch":
                    del call["dispatch"]
                else:
                    summary["synthesis_calls"] = []
                self.runner._save_summary(self.runner.state / run, summary)
                call["dispatch"] = dispatch.copy()
                before = len(self.alpha.calls)
                result = self.runner.retry(run, resume_chair=True)
                self.assertEqual(result["chair_continuation"], "receipt_unverified")
                self.assertEqual(len(self.alpha.calls), before)
        summary["synthesis_calls"] = [call]
        self.runner._save_summary(self.runner.state / run, summary)
        before = len(self.alpha.calls)
        with (patch.object(self.engine.store, "list_attempts", return_value=[]),
              patch.object(self.engine.store, "completion_verified", return_value=False)):
            result = self.runner.retry(run, resume_chair=True)
        self.assertEqual(result["chair_continuation"], "receipt_unverified")
        self.assertEqual(len(self.alpha.calls), before)

    def test_uncertain_launch_cannot_be_replayed_as_quota_wait(self):
        summary = self.saved_before_receipt()
        run = summary["id"]
        call = summary["synthesis_calls"][0]
        task = self.engine.store.find_task_by_idempotency_key(self.project.project_id, call["dispatch"]["task_key"])
        attempt, = self.engine.store.list_attempts(task.task_id)
        with self.engine.store.transaction() as tx:
            tx.execute("UPDATE attempts SET status='launch_uncertain', launch_acknowledged=0, completion_verified=0 "
                       "WHERE attempt_id=?", (attempt["attempt_id"],))
            tx.execute("UPDATE tasks SET status='paused_quota', error_kind=? WHERE task_id=?",
                       (ErrorKind.QUOTA_EXHAUSTED.value, task.task_id))
        call["outcome"] = "quota_wait"
        self.runner._save_summary(self.runner.state / run, summary)
        before = len(self.alpha.calls)
        result = self.runner.retry(run, resume_chair=True)
        self.assertEqual(result["chair_continuation"], "delivery_uncertain")
        self.assertEqual(len(self.alpha.calls), before)

    def test_authorized_later_dispatch_supersedes_pre_dispatch_entry(self):
        council, run, _ = chair_fixtures.ChairContinuationTests.prepare(self, "before_dispatch", multiple=True)
        before = len(self.alpha.calls)
        result = council.retry(run, resume_chair=True)
        self.assertEqual(result["chair_continuation"], "authorization_required")
        for _ in range(result["synthesis_packets"] - 1):
            result = council.retry(run, resume_chair=True)
        self.assertTrue(council_outcome(council.read(run))["complete"])
        self.assertEqual(len(self.alpha.calls) - before, result["synthesis_packets"])

    def test_saved_valid_synthesis_finishes_only_read_only_run(self):
        for fix in (False, True):
            with self.subTest(fix=fix):
                save_summary = self.runner._save_summary

                def interrupt(directory, summary):
                    save_summary(directory, summary)
                    if summary["synthesis_status"] == "valid" and summary["status"] == "running":
                        raise TaskCanceledError("Fixture interrupted after synthesis.")

                with patch.object(self.runner, "_save_summary", side_effect=interrupt):
                    initial = self.runner.run("Review", members=["alpha", "beta"], chair="alpha", fix=fix)
                self.assertEqual((initial["status"], initial["synthesis_status"]), ("stopped", "valid"))
                self.assertFalse(initial["unresolved_loss"])
                before = len(self.alpha.calls), len(self.beta.calls)
                result = self.runner.retry(initial["id"], resume_chair=True)
                self.assertEqual((len(self.alpha.calls), len(self.beta.calls)), before)
                self.assertEqual(result["status"], "stopped" if fix else "completed")
                self.assertEqual(council_outcome(self.runner.read(initial["id"]))["complete"], not fix)
                if fix:
                    self.assertNotEqual(result["chair_continuation"], "completed")
                    self.assertFalse(result["deliverable_task_ids"])
