"""Exercise delivery proof through the real journal using only offline fixtures."""

from copy import deepcopy
from dataclasses import replace
import json
import sys
import unittest
from unittest.mock import patch

import test_v058_handoff_cards_and_proof as comparison
import test_v068_no_change_write as managed
from oksoko.acceptance import CriterionResult
from oksoko.adapters.fake import FakeScriptStep
from oksoko.models import PermissionScope, TaskStatus
from oksoko.outcomes import _fixed_tests, outcome_category, project_attempts


class JournalEvidenceTests(unittest.TestCase):
    setUp = comparison.TimelineAndDeliveryTests.setUp
    git = comparison.TimelineAndDeliveryTests.git
    reopen = comparison.TimelineAndDeliveryTests.reopen
    make_candidates = comparison.TimelineAndDeliveryTests.make_candidates

    def learning(self, engine):
        with engine.store.read_transaction() as tx:
            rows = project_attempts(tx, self.project.project_id, outcome_category("Update the solution"),
                                    "worker", PermissionScope.WORKSPACE_WRITE)
        return {row["task_id"]: row["verification"] for row in rows}

    def test_reopen_prior_failure_stale_attempt_and_legacy_evidence(self):
        (self.root / "test_check.py").write_text(
            "import unittest\nclass Check(unittest.TestCase):\n    def test_ok(self): pass\n",
            encoding="utf-8",
        )
        self.git("add", "test_check.py")
        self.git("commit", "--no-gpg-sign", "-m", "Add offline test")
        parse = self.alpha.parse_output
        with patch.object(self.alpha, "parse_output", side_effect=lambda process: replace(
            parse(process), raw_metadata={"check_commands": [{"kind": "test", "exit_code": 1}]},
        )):
            item, other = self.make_candidates(checks=[
                {"argv": [sys.executable, "-B", "-m", "unittest", "test_check"]},
            ])
        engine = self.reopen(read_only=True)
        task_id = item["task_id"]
        attempt, = engine.store.list_attempts(task_id)
        event = engine.store.recorded_delivery_event(self.project.project_id, task_id)
        recorded = event["payload"]["proof"]
        self.assertNotIn("test_check", json.dumps(recorded))
        self.assertEqual(recorded["acceptance"]["digest"], item["acceptance"]["digest"])
        self.assertEqual(item["acceptance"]["task_id"], task_id)
        self.assertEqual(item["acceptance"]["attempt_id"], attempt["attempt_id"])
        proof = engine.inspect_deliverable(self.root, task_id)["proof"]
        self.assertEqual(proof["fixed_test_outcome"], "passed")
        self.assertEqual(proof["check_outcomes"]["test"], "passed")
        self.assertEqual(proof["claims"][0]["status"], "unverified")
        observed, fixed = proof["claims"][0]["evidence"]
        self.assertEqual((observed["source"], observed["exit_code"]), ("attempt", 1))
        self.assertNotIn("manifest_sha256", observed)
        self.assertEqual((fixed["source"], fixed["exit_code"]), ("acceptance", 0))
        self.assertEqual(fixed["manifest_sha256"], item["manifest_sha256"])
        self.assertIs(self.learning(engine)[task_id], True)

        def replay():
            return engine._delivery_proof(self.project.project_id, task_id, item["manifest_sha256"])

        later = engine.store.list_attempts(other["task_id"])[-1]
        with patch.object(engine.store, "list_attempts", return_value=[attempt, dict(
            attempt, attempt_id=later["attempt_id"],
        )]):
            self.assertEqual(replay()["check_outcomes"]["test"], "unknown")
        for change in ("legacy", "unqualified", "trust_mismatch", "digest", "exit", "missing", "partial"):
            with self.subTest(change=change):
                altered = deepcopy(event)
                data = altered["payload"]["proof"]
                if change == "legacy":
                    data["evidence"] = [{"kind": "test", "exit_code": 0}]
                    del data["acceptance"]
                elif change == "unqualified":
                    # Older records cannot distinguish native runners from checkout scripts.
                    del data["evidence"][1]["trusted"]
                    del data["acceptance"]["checks"][0]["trusted"]
                elif change == "trust_mismatch":
                    data["acceptance"]["checks"][0]["trusted"] = False
                elif change == "digest":
                    data["acceptance"]["digest"] = "f" * 64
                elif change == "exit":
                    data["acceptance"]["checks"][0]["exit_code"] = 1
                elif change == "partial":
                    data["evidence"].pop(0)
                else:
                    del data["acceptance"]
                with patch.object(engine.store, "recorded_delivery_event", return_value=altered):
                    self.assertEqual(replay()["check_outcomes"]["test"], "unknown")
                self.assertIsNone(_fixed_tests(altered["payload"], attempt))

    def test_reopen_mixed_native_suite_preserves_both_checks_but_only_consistent_failure_trains(self):
        (self.root / "test_check.py").write_text(
            "import unittest\nfrom pathlib import Path\nclass Check(unittest.TestCase):\n"
            "    def test_alpha(self): self.assertEqual(Path('solution.txt').read_text().strip(), 'alpha')\n"
            "    def test_fail(self): self.fail('fixture failure')\n", encoding="utf-8",
        )
        self.git("add", "test_check.py")
        self.git("commit", "--no-gpg-sign", "-m", "Add offline suite")
        mixed, failed = self.make_candidates(checks=[
            {"argv": [sys.executable, "-B", "-m", "unittest", "test_check.Check." + name]}
            for name in ("test_alpha", "test_fail")
        ])
        engine = self.reopen(read_only=True)
        for item, outcome, codes, status in ((mixed, "mixed", [0, 1], "unverified"),
                                             (failed, "failed", [1, 1], "contradicted")):
            with self.subTest(outcome=outcome):
                proof = engine.inspect_deliverable(self.root, item["task_id"])["proof"]
                self.assertEqual(proof["check_outcomes"]["test"], outcome)
                self.assertEqual(proof["fixed_test_outcome"], outcome)
                claim = proof["claims"][0]
                self.assertEqual(claim["status"], status)
                self.assertEqual([ref["exit_code"] for ref in claim["evidence"]], codes)
                self.assertEqual([ref["check_index"] for ref in claim["evidence"]], [1, 2])
                self.assertTrue(all(ref["report_sha256"] == item["acceptance"]["digest"]
                                    for ref in claim["evidence"]))
        self.assertEqual(self.learning(engine), {failed["task_id"]: False})

    def test_reopen_php_output_alone_cannot_verify_or_train(self):
        def scripted(criterion, cwd, *_args, **_kwargs):
            if (cwd / "solution.txt").read_text(encoding="utf-8").strip() == "alpha":
                return CriterionResult(criterion.criterion_id, "passed", criterion.argv, 0,
                                       "Tests: 2 passed", "", False, False, 1, external_runner=True)
            return CriterionResult(criterion.criterion_id, "failed", criterion.argv, 1,
                                   "Tests: 2 failed", "", False, False, 1, external_runner=True)

        with patch("oksoko.acceptance._run_one", side_effect=scripted):
            passed, failed = self.make_candidates(checks=[{"argv": ["php", "artisan", "test"]}])
        engine = self.reopen(read_only=True)
        for item, outcome in ((passed, "unknown"), (failed, "failed")):
            event = engine.store.recorded_delivery_event(self.project.project_id, item["task_id"])
            recorded = event["payload"]["proof"]
            self.assertIs(recorded["acceptance"]["passed"], item is passed)
            self.assertNotIn("artisan", json.dumps(recorded))
            self.assertNotIn("Tests: 2", json.dumps(recorded))
            proof = engine.inspect_deliverable(self.root, item["task_id"])["proof"]
            self.assertEqual(proof["fixed_test_outcome"], outcome)
            self.assertEqual(proof["check_outcomes"]["test"], outcome)
            self.assertEqual(proof["claims"][0]["status"], "unverified")
            if item is failed:
                ref, = proof["claims"][0]["evidence"]
                self.assertIs(ref["trusted"], False)
                self.assertEqual(ref["report_sha256"], item["acceptance"]["digest"])
        self.assertEqual(self.learning(engine), {})


class ManagedAnswerTests(unittest.TestCase):
    setUp = managed.NoChangeWriteTests.setUp
    git = managed.NoChangeWriteTests.git
    run_task = managed.NoChangeWriteTests.run_task

    def test_clean_exit_with_structured_denial_or_cut_is_not_completion(self):
        parse = self.director.parse_output
        for flag, scope in (("tool_denied", PermissionScope.READ_ONLY),
                            ("output_truncated", PermissionScope.CHAT_ONLY),
                            ("tool_denied", PermissionScope.WORKSPACE_WRITE)):
            with self.subTest(flag=flag, scope=scope), patch.object(
                self.director, "parse_output", side_effect=lambda process: replace(
                    parse(process), raw_metadata={flag: True, "final_message": "Tests passed."},
                ),
            ):
                self.director.enqueue(FakeScriptStep(stdout="Done."))
                task = self.run_task(permission_scope=scope, allow_no_changes=scope == PermissionScope.WORKSPACE_WRITE).task
                self.assertNotEqual(task.status, TaskStatus.SUCCEEDED)
                self.assertFalse(self.engine.store.completion_verified(task.task_id))
