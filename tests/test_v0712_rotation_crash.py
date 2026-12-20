"""Durable interruption and evidence checks for taskless chair rotation."""

import json
from copy import deepcopy
from unittest.mock import patch

from oksoko.adapters.fake import FakeScriptStep
from oksoko.core import QuotaAdmissionDenied
from oksoko.council import Council
from oksoko.models import PermissionScope
from test_v068_council_command import CouncilCommandCase
from test_v0712_council_chair import decisions


class PowerLoss(BaseException):
    pass


class RotationCrashTests(CouncilCommandCase):
    def setUp(self):
        super().setUp()
        self.runner = Council(self.engine, self.repo)
        for adapter in self.alpha, self.beta:
            adapter._dynamic_handler = lambda request, _: FakeScriptStep(stdout=(
                decisions(request.prompt) if "Synthesize the indexed" in request.prompt
                else "F-01 | solution.txt | low | Review item | fixture"
            ))

    def interrupt_save(self, predicate):
        save = self.runner._save_summary
        interrupted = False

        def save_then_interrupt(directory, summary):
            nonlocal interrupted
            # A hard interruption cannot run the outer handler's cleanup write.
            if interrupted:
                raise PowerLoss()
            save(directory, summary)
            if predicate(summary):
                interrupted = True
                raise PowerLoss()

        return patch.object(self.runner, "_save_summary", side_effect=save_then_interrupt)

    def snapshot(self, run_id):
        path = self.runner.state / run_id / "summary.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def interrupted_rotation(self):
        delegate = self.engine.delegate_subtask
        providers, run_ids = [], []

        def deny_chair(**kwargs):
            spec = kwargs["spec"]
            if "Synthesize the indexed" in spec.description:
                providers.append(spec.provider)
                with patch.object(self.engine, "_enforce_explicit_reserve_admission",
                                  side_effect=QuotaAdmissionDenied("Denied before task admission.")):
                    return delegate(**kwargs)
            return delegate(**kwargs)

        with (patch.object(self.engine, "delegate_subtask", side_effect=deny_chair),
              self.interrupt_save(lambda summary: summary.get("active_synthesis_call") == 2),
              self.assertRaises(PowerLoss)):
            self.runner.run("Review", members=["alpha", "beta"], on_start=run_ids.append)
        run = self.snapshot(run_ids[0])
        self.assertEqual(providers, ["alpha", "beta"])
        first, second, pending = run["synthesis_calls"]
        self.assertEqual(pending["provider"], "alpha")
        self.assertNotIn("dispatch", pending)
        for denial in first, second:
            self.assertIsNone(self.engine.store.find_task_by_idempotency_key(
                self.project.project_id, denial["preadmission_quota_denial"],
            ))
        return run

    def assert_no_dispatch(self, run_id, reason, *, resume_chair=True):
        with patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as delegate:
            result = self.runner.retry(run_id, resume_chair=resume_chair)
        delegate.assert_not_called()
        self.assertEqual(result["chair_continuation"], reason)

    def test_retry_survives_both_durable_interruptions_and_replays_receipt(self):
        run = self.interrupted_rotation()
        self.assertEqual(run["roles"]["chair"]["provider"], "beta")
        self.assertEqual(run["status"], "running")
        run_id = run["id"]
        self.assert_no_dispatch(run_id, "authorization_required", resume_chair=False)

        with (patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as delegate,
              self.interrupt_save(lambda summary: summary.get("chair_continuation") == "dispatching"),
              self.assertRaises(PowerLoss)):
            self.runner.retry(run_id, resume_chair=True)
        delegate.assert_not_called()
        persisted = self.snapshot(run_id)
        self.assertEqual(persisted["active_synthesis_call"], 3)
        self.assertEqual(persisted["roles"]["chair"]["provider"], "alpha")
        self.assertEqual(persisted["synthesis_calls"][3]["authorization"], "[REDACTED]")
        self.assertNotIn("dispatch", persisted["synthesis_calls"][3])
        self.assertEqual(persisted["quota_task_keys"], run["quota_task_keys"])
        self.assert_no_dispatch(run_id, "authorization_required", resume_chair=False)
        self.assertEqual(self.snapshot(run_id)["synthesis_calls"], persisted["synthesis_calls"])

        changed = deepcopy(persisted)
        changed["synthesis_calls"][3]["outcome"] = "quota_wait"
        directory = self.runner.state / run_id
        self.runner._save_summary(directory, changed)
        self.assert_no_dispatch(run_id, "receipt_unverified")
        self.runner._save_summary(directory, persisted)

        receipt = self.runner._store_chair_receipt

        def after_receipt(*args, **kwargs):
            receipt(*args, **kwargs)
            raise PowerLoss()

        with (patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as delegate,
              patch.object(self.runner, "_store_chair_receipt", side_effect=after_receipt),
              self.assertRaises(PowerLoss)):
            self.runner.retry(run_id, resume_chair=True)
        delegate.assert_called_once()
        self.assertEqual(delegate.call_args.kwargs["_council_attempt_limit"], 1)
        spec = delegate.call_args.kwargs["spec"]
        self.assertEqual((spec.provider, spec.permission_scope), ("alpha", PermissionScope.READ_ONLY))
        self.assertEqual(spec.idempotency_key, run["synthesis_calls"][0]["preadmission_quota_denial"])
        self.assert_no_dispatch(run_id, "completed")
        self.assertEqual([len(adapter.calls) for adapter in (self.alpha, self.beta)], [2, 1])

    def test_contradictory_evidence_cannot_authorize_dispatch(self):
        run = self.interrupted_rotation()
        # Exercise the planned Alpha snapshot also produced by a caught interruption.
        run["roles"]["chair"] = self.runner._copy_plan(run["members"][0])
        directory = self.runner.state / run["id"]
        for fault in ("accepted", "missing", "targets", "skip_id", "skip_missing", "skip_order",
                      "skip_outcome", "pending_outcome", "pending_provider", "lost_denials"):
            with self.subTest(fault=fault):
                changed = deepcopy(run)
                skips = changed["skipped"]
                if fault == "accepted":
                    changed["finding_tracking"]["alpha:F-01"].update(delivered=True, disposition="accepted")
                elif fault == "missing":
                    changed["missing_findings"]["not_delivered"].remove("alpha:F-01")
                elif fault == "targets":
                    changed.update(synthesis_status="incomplete", synthesis_targets=["unexpected"])
                elif fault == "skip_id":
                    skips[-1]["task_id"] = changed["members"][1]["task_id"]
                elif fault == "skip_missing":
                    skips.pop()
                elif fault == "skip_order":
                    skips.reverse()
                elif fault == "skip_outcome":
                    skips[-1]["code"] = "parse_error"
                elif fault == "pending_outcome":
                    changed["synthesis_calls"][-1]["outcome"] = "quota_wait"
                elif fault == "pending_provider":
                    changed["synthesis_calls"][-1].update(provider="beta", retry=False)
                else:
                    del changed["synthesis_calls"][:2]
                    del changed["quota_task_keys"][-2:]
                self.runner._save_summary(directory, changed)
                if fault == "targets":
                    self.assert_no_dispatch(run["id"], "authorization_required", resume_chair=False)
                with patch.object(self.runner, "_report", return_value=None) as report:
                    self.assert_no_dispatch(run["id"], "receipt_unverified")
                report.assert_not_called()

    def test_orphan_receipt_holds_when_rotation_journal_and_quota_suffix_are_lost(self):
        run = self.interrupted_rotation()
        run["roles"]["chair"] = self.runner._copy_plan(run["members"][0])
        run["synthesis_calls"].clear()
        del run["quota_task_keys"][-2:]
        run["skipped"].clear()
        directory = self.runner.state / run["id"]
        self.runner._save_summary(directory, run)
        (directory / "chair-receipt-3.md").write_text("Unbound response.", encoding="utf-8")
        self.assert_no_dispatch(run["id"], "receipt_unverified")
