"""Offline chair continuation checks using managed tasks and fake adapters."""

import json
from dataclasses import replace
from unittest.mock import patch

from oksoko.adapters.fake import FakeScriptStep
from oksoko.core import QuotaAdmissionDenied, TaskCanceledError
from oksoko.council import Council, council_outcome
from test_v068_council_command import CouncilCommandCase
from test_v0712_council_chair import Interrupted, decisions
from test_v0712_council_sources import turn


_FINDING = "F-01 | solution.txt | low | Review item | fixture"


class ChairJournalTests(CouncilCommandCase):
    def setUp(self):
        super().setUp()
        self.runner = Council(self.engine, self.repo)
        for adapter in (self.alpha, self.beta):
            adapter._dynamic_handler = lambda request, _: FakeScriptStep(
                stdout=decisions(request.prompt) if "Synthesize the indexed" in request.prompt else _FINDING
            )

    def run_with_denials(self, chair, denied_providers):
        delegate = self.engine.delegate_subtask
        receipt = self.runner._store_chair_receipt
        providers, run_ids = [], []

        def dispatch(**kwargs):
            spec = kwargs["spec"]
            if "Synthesize the indexed" in spec.description:
                providers.append(spec.provider)
                if len(providers) <= len(denied_providers):
                    with patch.object(self.engine, "_enforce_explicit_reserve_admission",
                                      side_effect=QuotaAdmissionDenied("Fixture denied before admission.")):
                        return delegate(**kwargs)
            return delegate(**kwargs)

        def after_receipt(*args, **kwargs):
            receipt(*args, **kwargs)
            raise Interrupted()

        with (patch.object(self.engine, "delegate_subtask", side_effect=dispatch),
              patch.object(self.runner, "_store_chair_receipt", side_effect=after_receipt)):
            if chair:
                self.runner.run("Review", members=["alpha", "beta"], chair=chair, on_start=run_ids.append)
                self.assertEqual(providers, denied_providers)
            else:
                with self.assertRaises(Interrupted):
                    self.runner.run("Review", members=["alpha", "beta"], on_start=run_ids.append)
                self.assertEqual(providers, [*denied_providers, "alpha"])
        run = self.runner.read(run_ids[0])
        for call in run["synthesis_calls"][:len(denied_providers)]:
            self.assertIsNone(call["task_id"])
            self.assertEqual(call["preadmission_quota_denial"], call["dispatch"]["task_key"])
        return run

    def lost_explicit_journal(self):
        run = self.run_with_denials("alpha", ["alpha"])
        delegate = self.engine.delegate_subtask

        def after_launch(**kwargs):
            result = delegate(**kwargs)
            self.assertTrue(self.engine.store.completion_verified(result["task_id"]))
            raise Interrupted()

        with (patch.object(self.engine, "delegate_subtask", side_effect=after_launch),
              self.assertRaises(Interrupted)):
            self.runner.retry(run["id"], resume_chair=True)
        run = self.runner.read(run["id"])
        first, second = run.pop("synthesis_calls")
        first_key = first["dispatch"]["task_key"]
        second_key = second["dispatch"]["task_key"]
        self.assertNotEqual(first_key, second_key)
        self.assertEqual(run["quota_task_keys"][-2:], [first_key, second_key])
        store = self.engine.store
        self.assertIsNone(store.find_task_by_idempotency_key(self.project.project_id, first_key))
        self.assertIsNotNone(store.find_task_by_idempotency_key(self.project.project_id, second_key))
        self.assertNotIn("receipt_sha256", second)
        chair = run["roles"]["chair"]
        del chair["task_key"]
        del chair["attempts"]
        self.runner._save_summary(self.runner.state / run["id"], run)
        return run

    def assert_continuation_with_zero_calls(self, run, reason):
        with patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as delegate:
            result = self.runner.retry(run["id"], resume_chair=True)
        delegate.assert_not_called()
        self.assertEqual(result["chair_continuation"], reason)
        self.assertEqual(council_outcome(self.runner.read(run["id"]))["complete"], reason == "completed")

    def test_explicit_denial_followed_by_lost_launch_journal_holds(self):
        run = self.lost_explicit_journal()
        self.assert_continuation_with_zero_calls(run, "receipt_unverified")

    def test_automatic_rotation_recovers_receipt_after_reusing_denied_key(self):
        run = self.run_with_denials(None, ["alpha", "beta"])
        first, second, receipt = run["synthesis_calls"]
        self.assertEqual(first["preadmission_quota_denial"], receipt["dispatch"]["task_key"])
        self.assertEqual(run["quota_task_keys"][-3:], [
            first["preadmission_quota_denial"], second["preadmission_quota_denial"],
            receipt["dispatch"]["task_key"],
        ])
        self.assertTrue(self.engine.store.completion_verified(receipt["task_id"]))
        self.assert_continuation_with_zero_calls(run, "completed")

    def test_quota_ledger_must_preserve_dispatch_order_and_multiplicity(self):
        run = self.run_with_denials(None, ["alpha", "beta"])
        keys = run["quota_task_keys"]
        prefix, (alpha, beta, _) = keys[:-3], keys[-3:]
        for suffix in ([beta, alpha, alpha], [alpha, beta], [alpha, beta, alpha, alpha]):
            with self.subTest(suffix=suffix):
                run["quota_task_keys"] = prefix + suffix
                self.runner._save_summary(self.runner.state / run["id"], run)
                self.assert_continuation_with_zero_calls(run, "receipt_unverified")

    def test_clarification_quota_entry_preserves_chair_replay(self):
        def handle(request, _):
            if "Synthesize the indexed" in request.prompt:
                return FakeScriptStep(stdout="\n".join([
                    json.dumps({"id": "alpha:F-01", "disposition": "unresolved"}),
                    json.dumps({"id": "beta:F-01", "disposition": "accepted"}),
                ]))
            return FakeScriptStep(stdout=_FINDING)

        self.alpha._dynamic_handler = handle
        run = self.runner.run("Review", members=["alpha", "beta"], chair="alpha")
        run = self.runner.clarify(run["id"], "alpha:F-01")
        record = run["clarifications"]["alpha:F-01"]
        self.assertEqual(record["status"], "answered")
        self.assertEqual(run["quota_task_keys"][-1], record["member"]["task_key"])
        self.assert_continuation_with_zero_calls(run, "decisions_incomplete")

    def test_only_the_decision_of_the_owner_is_open_after_the_chair_has_answered(self):
        def handle(request, _):
            if "Synthesize the indexed" in request.prompt:
                return FakeScriptStep(stdout="\n".join([
                    json.dumps({"id": "alpha:F-01", "disposition": "merged", "target": "SYN-04"}),
                    json.dumps({"id": "beta:F-01", "disposition": "accepted"}),
                ]))
            return FakeScriptStep(stdout=_FINDING)

        self.alpha._dynamic_handler = handle
        run = self.run_with_denials("alpha", ["alpha"])
        self.assertEqual(run["status"], "stopped")
        run["reason"] = "The request to the chair needs its own approval."
        self.runner._save_summary(self.runner.state / run["id"], run)

        run = self.runner.retry(run["id"], resume_chair=True)
        self.assertEqual((run["status"], run["chair_continuation"]), ("completed", "decisions_incomplete"))
        self.assertNotIn("reason", run)
        outcome = council_outcome(self.runner.read(run["id"]))
        self.assertEqual((outcome["execution_complete"], outcome["complete"]), (True, False))

        for status in ("completed", "stopped"):  # v0.8.6 left the council stopped here.
            with self.subTest(status=status):
                self.runner._save_summary(self.runner.state / run["id"], dict(run, status=status))
                resolved = self.runner.resolve(run["id"], "alpha:F-01", "accept")
                self.assertEqual((resolved["status"], resolved["chair_continuation"]), ("completed", "completed"))
                self.assertTrue(council_outcome(self.runner.read(run["id"]))["complete"])
                self.assert_continuation_with_zero_calls(run, "completed")

    def test_swapping_distinct_verified_reviewer_bundles_holds(self):
        source = json.dumps({"type": "SOURCE_REVIEW", "path": "solution.txt", "observation": "Original fixture."})
        proof = turn("cat -- solution.txt", stdout="original\n").output_summary(4096).metadata["source_reads"]
        for adapter in (self.alpha, self.beta):
            adapter.supports_source_read_receipt = True
            handle = adapter._dynamic_handler

            def with_source(request, count, original=handle):
                step = original(request, count)
                if "Synthesize the indexed" in request.prompt:
                    return step
                return replace(step, stdout=step.stdout + "\n" + source)

            def with_proof(*args, original=adapter.parse_output, **kwargs):
                result = original(*args, **kwargs)
                return replace(result, raw_metadata={**result.raw_metadata, "source_reads": proof})

            adapter._dynamic_handler = with_source
            self.enterContext(patch.object(adapter, "parse_output", side_effect=with_proof))

        receipt = self.runner._store_chair_receipt

        def after_receipt(*args, **kwargs):
            receipt(*args, **kwargs)
            raise TaskCanceledError("Fixture interrupted after receipt.")

        with patch.object(self.runner, "_store_chair_receipt", side_effect=after_receipt):
            run = self.runner.run("Review\nSource files: solution.txt", members=["alpha", "beta"], chair="alpha")
        self.assertEqual(self.runner._reported_reviewers(run, "1"), ["alpha", "beta"])
        alpha, beta = run["members"]
        alpha_report, beta_report = run["round_reports"]["1"]
        self.assertNotEqual(alpha["task_id"], beta["task_id"])
        self.assertNotEqual(alpha["source_review"]["attempt_id"], beta["source_review"]["attempt_id"])
        for field in ("task_id", "task_key", "source_review"):
            alpha[field], beta[field] = beta[field], alpha[field]
            if field in alpha_report:
                alpha_report[field], beta_report[field] = beta_report[field], alpha_report[field]
        self.runner._save_summary(self.runner.state / run["id"], run)
        self.assert_continuation_with_zero_calls(run, "member_evidence_incomplete")
