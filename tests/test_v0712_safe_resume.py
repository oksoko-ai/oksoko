"""Offline regressions for safe chair continuation and new Round 2 plans."""

from copy import deepcopy
from unittest.mock import patch

from oksoko.adapters.fake import FakeScriptStep
from oksoko.core import QuotaAdmissionDenied
from oksoko.council import Council, council_outcome
from oksoko.models import PermissionScope
from test_v068_council_command import CouncilCommandCase
from test_v0712_council_chair import Interrupted, decisions


class SafeResumeTests(CouncilCommandCase):
    def setUp(self):
        super().setUp()
        self.runner = Council(self.engine, self.repo)

    def interrupted_rotation(self):
        def worker(request, _):
            if "Synthesize the indexed" in request.prompt:
                return FakeScriptStep(stdout=decisions(request.prompt))
            return FakeScriptStep(stdout="F-01 | solution.txt | low | Review item | fixture")

        self.alpha._dynamic_handler = self.beta._dynamic_handler = worker
        delegate, stage = self.engine.delegate_subtask, self.runner._stage
        providers, ids = [], []

        def dispatch(**kwargs):
            spec = kwargs["spec"]
            if "Synthesize the indexed" in spec.description:
                providers.append(spec.provider)
                with patch.object(self.engine, "_enforce_explicit_reserve_admission",
                                  side_effect=QuotaAdmissionDenied("Fixture denied before admission.")):
                    return delegate(**kwargs)
            return delegate(**kwargs)

        def before_stage(summary, session, member, prompt, *args, **kwargs):
            if "Synthesize the indexed" in prompt and providers == ["alpha", "beta"]:
                self.assertEqual(member["provider"], "alpha")
                raise Interrupted()
            return stage(summary, session, member, prompt, *args, **kwargs)

        with (patch.object(self.engine, "delegate_subtask", side_effect=dispatch),
              patch.object(self.runner, "_stage", side_effect=before_stage),
              self.assertRaises(Interrupted)):
            self.runner.run("Review", members=["alpha", "beta"], on_start=ids.append)
        run = self.runner.read(ids[0])
        self.assertEqual(providers, ["alpha", "beta"])
        first, second, pending = run["synthesis_calls"]
        self.assertNotIn("dispatch", pending)
        for denial in first, second:
            self.assertIsNone(self.engine.store.find_task_by_idempotency_key(
                self.project.project_id, denial["preadmission_quota_denial"],
            ))
        return run

    def test_rotated_taskless_denials_allow_one_authorized_call_and_receipt_replay(self):
        run = self.interrupted_rotation()
        with patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as delegate:
            ordinary = self.runner.retry(run["id"])
        delegate.assert_not_called()
        self.assertEqual(ordinary["chair_continuation"], "authorization_required")

        receipt = self.runner._store_chair_receipt
        authorizations = []

        def after_receipt(directory, summary, call, response, save):
            authorizations.append(call["authorization"])
            receipt(directory, summary, call, response, save)
            raise Interrupted()

        with (patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as delegate,
              patch.object(self.runner, "_store_chair_receipt", side_effect=after_receipt),
              self.assertRaises(Interrupted)):
            self.runner.retry(run["id"], resume_chair=True)
        self.assertEqual(delegate.call_count, 1)
        kwargs = delegate.call_args.kwargs
        self.assertEqual(kwargs["_council_attempt_limit"], 1)
        self.assertEqual(kwargs["spec"].provider, "alpha")
        self.assertEqual(kwargs["spec"].permission_scope, PermissionScope.READ_ONLY)
        self.assertEqual(authorizations, [
            {"kind": "operator_chair_retry", "max_attempts": 1, "scope": PermissionScope.READ_ONLY.value},
        ])
        persisted = self.runner.read(run["id"])
        call = persisted["synthesis_calls"][-1]
        self.assertEqual(call["dispatch"]["task_key"], run["synthesis_calls"][0]["preadmission_quota_denial"])
        self.assertTrue(self.engine.store.completion_verified(call["task_id"]))
        self.assertEqual(len(self.engine.store.list_attempts(call["task_id"])), 1)
        self.assertEqual([len(adapter.calls) for adapter in (self.alpha, self.beta)], [2, 1])

        with patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as delegate:
            replay = self.runner.retry(run["id"], resume_chair=True)
        delegate.assert_not_called()
        self.assertEqual(replay["chair_continuation"], "completed")
        self.assertTrue(council_outcome(self.runner.read(run["id"]))["complete"])

    def test_missing_reordered_or_contradictory_rotation_evidence_holds(self):
        run = self.interrupted_rotation()
        directory = self.runner.state / run["id"]
        for case in ("missing_denial", "missing_pending", "reordered", "dispatch", "receipt"):
            with self.subTest(case=case):
                changed = deepcopy(run)
                first, second, pending = changed["synthesis_calls"]
                if case == "missing_denial":
                    del second["preadmission_quota_denial"]
                elif case == "missing_pending":
                    changed["synthesis_calls"].pop()
                elif case == "reordered":
                    changed["synthesis_calls"][:2] = [second, first]
                    changed["quota_task_keys"][-2:] = reversed(changed["quota_task_keys"][-2:])
                elif case == "dispatch":
                    pending["dispatch"] = first["dispatch"]
                    changed["quota_task_keys"].append(first["dispatch"]["task_key"])
                else:
                    (directory / "chair-receipt-3.md").write_text("Unexpected saved response.", encoding="utf-8")
                self.runner._save_summary(directory, changed)
                with patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as delegate:
                    held = self.runner.retry(run["id"], resume_chair=True)
                delegate.assert_not_called()
                self.assertEqual(held["chair_continuation"], "receipt_unverified")

    def test_interrupted_managed_call_without_receipt_holds(self):
        run = self.interrupted_rotation()
        delegate = self.engine.delegate_subtask

        def after_launch(**kwargs):
            result = delegate(**kwargs)
            self.assertTrue(self.engine.store.completion_verified(result["task_id"]))
            raise Interrupted()

        with (patch.object(self.engine, "delegate_subtask", side_effect=after_launch),
              self.assertRaises(Interrupted)):
            self.runner.retry(run["id"], resume_chair=True)
        with patch.object(self.engine, "delegate_subtask", wraps=delegate) as retry:
            held = self.runner.retry(run["id"], resume_chair=True)
        retry.assert_not_called()
        self.assertEqual(held["chair_continuation"], "receipt_unverified")

        # Even a journal that lost the dispatch cannot erase the managed task.
        self.runner._save_summary(self.runner.state / run["id"], run)
        with patch.object(self.engine, "delegate_subtask", wraps=delegate) as retry:
            held = self.runner.retry(run["id"], resume_chair=True)
        retry.assert_not_called()
        self.assertEqual(held["chair_continuation"], "receipt_unverified")

    def test_impossible_new_v7_evidence_stops_before_any_round_two_dispatch(self):
        body = "Start of fixture.\n" + " " * 18000 + "End of fixture."
        self.alpha.enqueue(FakeScriptStep(stdout=body))
        self.beta.enqueue(FakeScriptStep(stdout="Second review."))
        with (patch("oksoko.council._ROUND_CONTEXT_BYTES", 8192),
              patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as delegate):
            run = self.runner.run("Review", members=["alpha", "beta"], rounds=2)
        self.assertEqual(delegate.call_count, 2)
        self.assertEqual([len(adapter.calls) for adapter in (self.alpha, self.beta)], [1, 1])
        self.assertEqual(run["phase"], "round_2")
        self.assertEqual(run["status"], "stopped")
        self.assertEqual(run["stop_code"], "round_2_impossible_evidence")
        self.assertIn("320-character quote limit", run["reason"])
        self.assertFalse(run["round_2_complete"])
        self.assertTrue(run["unresolved_loss"])
        self.assertIsNone(run.get("round_2_transfer"))
        self.assertEqual(run["round_reports"]["2"], [])
        directory = self.runner.state / run["id"]
        persisted = self.runner.read(run["id"])
        self.assertEqual(persisted["round_1_snapshot"], ["r1-1", "r1-2"])
        self.assertEqual([self.runner._read_report(directory, entry) for entry in persisted["round_reports"]["1"]],
                         [body, "Second review."])
