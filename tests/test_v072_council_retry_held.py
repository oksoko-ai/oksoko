"""Explicit, read-only recovery of held Round 2 evaluations."""

import io
from contextlib import redirect_stdout
from unittest.mock import patch

import test_v071_council_round2 as round_two
from oksoko.adapters.fake import FakeScriptStep
from oksoko.cli import main
from oksoko.models import PermissionScope
from test_v068_council_command import CouncilCommandCase


class HeldRetryTests(CouncilCommandCase):
    def held_run(self, *, first=False):
        council = round_two.RoundTwoTests.scripted_council(self)
        handle = self.alpha._dynamic_handler

        def incomplete(request, count):
            if round_two._PART.search(request.prompt) and (first or "SON-2" in request.prompt):
                return FakeScriptStep(stdout="Missing evaluation receipt")
            return handle(request, count)

        with patch.object(self.alpha, "_dynamic_handler", incomplete):
            result = council.run("Review", members=["alpha", "beta"], rounds=2, fix=True)
        alpha, beta = result["round_members"]["2"]
        self.assertEqual((alpha["status"], beta["status"]), ("held", "reported"))
        missing, = [key for key, row in alpha["round_2_parts"].items() if row["evaluation"] == "missing"]
        return council, result, missing

    def test_default_protects_held_and_text_explains_why(self):
        council, result, _ = self.held_run()
        with patch.object(self.engine, "delegate_subtask", side_effect=AssertionError("unexpected retry")):
            saved = council.retry(result["id"])
            self.assertEqual(saved["retry_status"], "partial")
            self.assertEqual(saved["round_members"], result["round_members"])
            for action, expected in (("status", 0), ("retry", 1)):
                with redirect_stdout(io.StringIO()) as out:
                    code = main(["council", action, result["id"], "--project", str(self.repo)], engine=self.engine)
                self.assertEqual(code, expected)
                self.assertIn("Round 2 alpha held [round_2_evaluation_missing]", out.getvalue())

    def test_only_missing_evaluation_retried(self):
        council, result, missing = self.held_run()
        alpha, beta = result["round_members"]["2"]
        before = len(self.alpha.calls), len(self.beta.calls)
        result["findings_task_id"] = "previous-synthesis"
        council._save_summary(council.state / result["id"], result)
        saved = council.retry(result["id"], retry_held="alpha")
        self.assertEqual((len(self.alpha.calls), len(self.beta.calls)), (before[0] + 1, before[1]))
        self.assertEqual(self.alpha.calls[-1].permission_scope, PermissionScope.READ_ONLY)
        self.assertIn(missing, self.alpha.calls[-1].prompt)
        self.assertEqual(saved["round_members"]["2"][1], beta)
        parts = saved["round_members"]["2"][0]["round_2_parts"]
        self.assertGreater(len(parts), 1)
        for key, row in alpha["round_2_parts"].items():
            if key != missing:
                self.assertEqual(parts[key], row)
        self.assertTrue(saved["round_2_complete"])
        self.assertEqual(saved["retry_status"], "completed")
        self.assertEqual(saved["synthesis_status"], "stale")
        self.assertFalse(saved["deliverable_task_ids"])
        self.assertEqual(council.retry(result["id"])["retry_status"], "noop")

    def test_cli_part_limit_leaves_later_pending_work_untouched(self):
        _, result, missing = self.held_run(first=True)
        before = len(self.alpha.calls)
        saved = self.council("retry", result["id"], "--retry-held", "r2-1", "--part", missing, expected=1)
        self.assertEqual(len(self.alpha.calls), before + 1)
        self.assertEqual(saved["retry_status"], "partial")
        for key, row in saved["round_members"]["2"][0]["round_2_parts"].items():
            self.assertEqual(row["evaluation"], "evaluated" if key == missing else "pending")

    def test_refuses_unsafe_or_unknown_targets_before_dispatch(self):
        council, result, missing = self.held_run()
        cid = result["id"]
        alpha = result["round_members"]["2"][0]
        completed = next(key for key, row in alpha["round_2_parts"].items() if row["evaluation"] == "evaluated")
        with patch.object(self.engine, "delegate_subtask", side_effect=AssertionError("unsafe retry")):
            for selector, part in (("unknown", None), ("beta", None), ("alpha", completed),
                                   ("alpha", "unknown"), (None, missing)):
                with self.subTest(selector=selector, part=part), self.assertRaises(ValueError):
                    council.retry(cid, retry_held=selector, retry_part=part)
            result["round_members"]["1"][0].update(status="held", code="round_2_evaluation_missing")
            council._save_summary(council.state / cid, result)
            with self.assertRaisesRegex(ValueError, "Round 1"):
                council.retry(cid, retry_held="r1-1")
            for field, code in (("code", "policy_refusal"), ("code", "interrupted_result"),
                                ("code", "quota_after_result"), ("replay_blocked_reason", "quota_after_result")):
                with self.subTest(field=field, code=code), patch.dict(alpha, {field: code}):
                    council._save_summary(council.state / cid, result)
                    with self.assertRaisesRegex(ValueError, code):
                        council.retry(cid, retry_held="alpha")
            result["skipped"].append(dict(provider="alpha", round=2, task_id=alpha["task_id"],
                                          error_kind="policy_refusal"))
            council._save_summary(council.state / cid, result)
            with self.assertRaisesRegex(ValueError, "policy_refusal"):
                council.retry(cid, retry_held="alpha")
