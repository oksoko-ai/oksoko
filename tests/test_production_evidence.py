"""Exercise delivery proof through the real journal using only offline fixtures."""

from copy import deepcopy
from dataclasses import replace
import json
import sys
import unittest
from unittest.mock import patch

import test_v058_handoff_cards_and_proof as comparison
import test_v068_no_change_write as managed
from oksoko.adapters.fake import FakeScriptStep
from oksoko.models import PermissionScope, TaskStatus


class JournalEvidenceTests(unittest.TestCase):
    setUp = comparison.TimelineAndDeliveryTests.setUp
    git = comparison.TimelineAndDeliveryTests.git
    reopen = comparison.TimelineAndDeliveryTests.reopen
    make_candidates = comparison.TimelineAndDeliveryTests.make_candidates

    def test_reopen_mixed_checks_stale_attempt_and_legacy_evidence(self):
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
        self.assertEqual(proof["check_outcomes"]["test"], "mixed")
        self.assertEqual(proof["claims"][0]["status"], "unverified")

        def replay():
            return engine._delivery_proof(self.project.project_id, task_id, item["manifest_sha256"])

        later = engine.store.list_attempts(other["task_id"])[-1]
        with patch.object(engine.store, "list_attempts", return_value=[attempt, dict(
            attempt, attempt_id=later["attempt_id"],
        )]):
            self.assertEqual(replay()["check_outcomes"]["test"], "unknown")
        for change in ("legacy", "digest", "exit", "missing", "partial"):
            with self.subTest(change=change):
                altered = deepcopy(event)
                data = altered["payload"]["proof"]
                if change == "legacy":
                    data["evidence"] = [{"kind": "test", "exit_code": 0}]
                    del data["acceptance"]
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
