"""Offline recovery checks at the end of the first chair denial pass."""

import json
from unittest.mock import patch

from oksoko.adapters.fake import FakeScriptStep
from oksoko.core import QuotaAdmissionDenied
from oksoko.council import Council
from oksoko.models import PermissionScope
from test_v068_council_command import CouncilCommandCase
from test_v0712_council_chair import decisions
from test_v0712_rotation_crash import PowerLoss


class DenialPrefixTests(CouncilCommandCase):
    def setUp(self):
        super().setUp()
        self.runner = Council(self.engine, self.repo)
        for adapter in self.alpha, self.beta:
            adapter._dynamic_handler = lambda request, _: FakeScriptStep(stdout=(
                decisions(request.prompt) if "Synthesize the indexed" in request.prompt
                else "F-01 | solution.txt | low | Review item | fixture"
            ))

    def snapshot(self, run_id):
        path = self.runner.state / run_id / "summary.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def interrupt_after_denials(self, boundary):
        delegate = self.engine.delegate_subtask
        save = self.runner._save_summary
        providers, run_ids = [], []
        interrupted = False
        denial_saves = 0

        def deny_chair(**kwargs):
            spec = kwargs["spec"]
            if "Synthesize the indexed" in spec.description:
                providers.append(spec.provider)
                with patch.object(self.engine, "_enforce_explicit_reserve_admission",
                                  side_effect=QuotaAdmissionDenied("Denied before task admission.")):
                    return delegate(**kwargs)
            return delegate(**kwargs)

        def save_then_interrupt(directory, summary):
            nonlocal interrupted, denial_saves
            if interrupted:
                raise PowerLoss()
            save(directory, summary)
            calls = summary.get("synthesis_calls", [])
            if boundary == "rotation":
                interrupted = summary.get("active_synthesis_call") == 2
            elif boundary == "skip":
                interrupted = sum(entry["phase"] == "synthesis" for entry in summary["skipped"]) == 2
            elif len(calls) == 2 and calls[-1].get("outcome") == "quota_wait":
                denial_saves += 1
                interrupted = denial_saves == (1 if boundary == "second_denial" else 2)
            if interrupted:
                raise PowerLoss()

        with (patch.object(self.engine, "delegate_subtask", side_effect=deny_chair),
              patch.object(self.runner, "_save_summary", side_effect=save_then_interrupt),
              self.assertRaises(PowerLoss)):
            self.runner.run("Review", members=["alpha", "beta"], on_start=run_ids.append)
        summary = self.snapshot(run_ids[0])
        self.assertEqual(providers, ["alpha", "beta"])
        self.assertEqual(summary["roles"]["chair"]["provider"], "beta")
        self.assertEqual(len(summary["synthesis_calls"]), 3 if boundary == "rotation" else 2)
        for call in summary["synthesis_calls"][:2]:
            self.assertIsNone(call.get("task_id"))
            self.assertIsNone(self.engine.store.find_task_by_idempotency_key(
                self.project.project_id, call["preadmission_quota_denial"],
            ))
        return summary

    def assert_no_dispatch(self, run_id, reason, *, authorized=True):
        with patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as delegate:
            result = self.runner.retry(run_id, resume_chair=authorized)
        delegate.assert_not_called()
        self.assertEqual(result["chair_continuation"], reason)

    def assert_beta_retry(self, summary):
        run_id = summary["id"]
        self.assert_no_dispatch(run_id, "authorization_required", authorized=False)
        receipt = self.runner._store_chair_receipt

        def save_then_interrupt(*args, **kwargs):
            receipt(*args, **kwargs)
            raise PowerLoss()

        with (patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as delegate,
              patch.object(self.runner, "_store_chair_receipt", side_effect=save_then_interrupt),
              self.assertRaises(PowerLoss)):
            self.runner.retry(run_id, resume_chair=True)
        delegate.assert_called_once()
        spec = delegate.call_args.kwargs["spec"]
        self.assertEqual((spec.provider, spec.permission_scope), ("beta", PermissionScope.READ_ONLY))
        self.assertEqual(delegate.call_args.kwargs["_council_attempt_limit"], 1)
        self.assertNotEqual(spec.idempotency_key, summary["synthesis_calls"][1]["preadmission_quota_denial"])
        self.assert_no_dispatch(run_id, "completed")
        self.assert_no_dispatch(run_id, "completed")
        self.assertEqual([len(adapter.calls) for adapter in (self.alpha, self.beta)], [1, 2])

    def test_interrupted_immediately_after_second_denial(self):
        self.assert_beta_retry(self.interrupt_after_denials("second_denial"))

    def test_interrupted_after_second_skip_before_denial_call_is_finalized(self):
        summary = self.interrupt_after_denials("skip")
        self.assertNotIn("outcome", summary["synthesis_calls"][-1])
        self.assert_beta_retry(summary)

    def test_interrupted_after_coverage_save_before_automatic_rotation(self):
        self.assert_beta_retry(self.interrupt_after_denials("coverage"))

    def test_historical_operator_pending_beta_can_replay(self):
        summary = self.interrupt_after_denials("second_denial")
        # This is the pre-stage operator journal written by 67dec17.
        pending = {key: summary["synthesis_calls"][1][key]
                   for key in ("packet", "index_only", "provider", "retry", "prompt_bytes", "received")}
        pending["authorization"] = "[REDACTED]"
        summary["synthesis_calls"].append(pending)
        summary.update(active_synthesis_call=2, chair_continuation="dispatching",
                       status="stopped", synthesis_status="incomplete", unresolved_loss=True)
        self.runner._save_summary(self.runner.state / summary["id"], summary)
        self.assert_beta_retry(summary)

    def test_contradictory_loss_stays_held_across_authorized_retries(self):
        summary = self.interrupt_after_denials("rotation")
        summary["unresolved_loss"] = False
        self.runner._save_summary(self.runner.state / summary["id"], summary)
        for _ in range(2):
            with patch.object(self.runner, "_report", return_value=None) as report:
                self.assert_no_dispatch(summary["id"], "receipt_unverified")
            report.assert_not_called()
        self.assertIs(self.snapshot(summary["id"])["unresolved_loss"], False)

    def test_contradictory_valid_status_stays_held_across_authorized_retries(self):
        summary = self.interrupt_after_denials("rotation")
        summary["synthesis_status"] = "valid"
        self.runner._save_summary(self.runner.state / summary["id"], summary)
        for _ in range(2):
            with patch.object(self.runner, "_report", return_value=None) as report:
                self.assert_no_dispatch(summary["id"], "receipt_unverified")
            report.assert_not_called()

    def test_contradictory_skip_in_denial_prefix_stays_held(self):
        summary = self.interrupt_after_denials("second_denial")
        summary["skipped"][-1]["code"] = "parse_error"
        self.runner._save_summary(self.runner.state / summary["id"], summary)
        for _ in range(2):
            with patch.object(self.runner, "_report", return_value=None) as report:
                self.assert_no_dispatch(summary["id"], "receipt_unverified")
            report.assert_not_called()
