"""Offline regression tests for folder answers and unscored delivery inspections."""

from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_v04_execution_controls as controls
from oksoko.acceptance import AcceptanceError
from oksoko.git_utils import capture_worktree_deliverable, create_isolated_worktree
from oksoko.proof import delivery_evidence, extract_claims
from oksoko.verification import validate_work_result


class FolderAnswerTests(unittest.TestCase):
    def test_bare_acknowledgments_are_empty_with_or_without_a_snapshot(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for context in ({"has_folder": True}, {"project_dir": folder}):
            for answer in ("Done", " **OK!** ", "Review completed.", "Tamam.", "TAMAMLANDI!", "İnceledim."):
                with self.subTest(context=context, answer=answer):
                    report = validate_work_result("Review this folder", answer, **context)
                    self.assertFalse(report.passed)
                    self.assertFalse(report.answered)
                    self.assertFalse(report.verified)
                    self.assertEqual(report.category, "empty")

    def test_short_reviews_do_not_need_a_snapshot_or_verify_themselves(self):
        for answer in ("Saved", "Saved answer", "No changes needed.", "Sorun yok.", "Done. README.md is outdated."):
            with self.subTest(answer=answer):
                report = validate_work_result("Review this folder", answer, has_folder=True)
                self.assertTrue(report.passed)
                self.assertFalse(report.verified)
        self.assertTrue(validate_work_result("Reply with OK", "OK").passed)

    def test_explicit_failure_signals_and_exact_inventories_take_precedence(self):
        for flag, category in (("tool_denied", "denial"), ("output_truncated", "truncated")):
            report = validate_work_result("Review", "Done", has_folder=True, **{flag: True})
            self.assertEqual(report.category, category)
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (folder / "Done").touch()
        self.assertTrue(validate_work_result("List all files", "Done", project_dir=folder).verified)


class ComparisonBindingTests(unittest.TestCase):
    setUp = controls.DeliverableVerificationTests.setUp

    def test_only_attempt_bound_checks_can_supply_delivery_evidence(self):
        task = SimpleNamespace(task_id="candidate", timeout_seconds=30)
        handle = create_isolated_worktree(self.project, self.paths.worktrees_dir, task.task_id)
        (handle.worktree_path / "test_check.py").write_text(
            "import unittest\nclass Check(unittest.TestCase):\n    def test_ok(self): pass\n", encoding="utf-8",
        )
        bundle = capture_worktree_deliverable(
            handle, self.paths.delivery_location(self.record.project_id), task.task_id,
        )
        digest = bundle.manifest_sha256

        def check(**options):
            return self.engine._check_comparison_acceptance(
                self.record, task, bundle, digest,
                [{"argv": [sys.executable, "-B", "-m", "unittest", "test_check"]}], **options,
            )

        def evidence(report):
            return delivery_evidence(
                extract_claims("Tests passed."), None, "att-1", report, digest, task_id=task.task_id,
            )["evidence"]

        inspection = check()
        self.assertTrue(inspection.passed)
        self.assertEqual(inspection.bound_to, digest)
        self.assertIsNone(inspection.task_id)
        self.assertIsNone(inspection.attempt_id)
        self.assertEqual(evidence(inspection), [])
        managed = check(evidence={}, attempt_id="att-1")
        self.assertTrue(managed.passed)
        self.assertEqual((managed.task_id, managed.attempt_id), (task.task_id, "att-1"))
        self.assertEqual(evidence(managed)[0]["report_sha256"], managed.digest())
        with patch("oksoko.acceptance._run_one") as run:
            with self.assertRaises(AcceptanceError):
                check(evidence={})
            run.assert_not_called()
