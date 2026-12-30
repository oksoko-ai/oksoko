"""Deterministic inventory, answer and K01 checks against local fixtures."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from oksoko.council import Council, _failure_code, council_outcome
from oksoko.council_sources import MAX_SOURCE_FILES, SOURCE_EVIDENCE_VERSION, source_paths
from oksoko.runner import OUTPUT_TRUNCATION_MARKER
from oksoko.verification import check_delivery_acceptance, is_truncated_answer, validate_work_result
from test_v068_council_command import CouncilCommandCase


class ResultEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "lib").mkdir()
        for path in ("main.py", "lib/main.py", ".hidden"):
            (self.root / path).touch()

    def test_text_presence_is_not_verification_or_a_delivery(self):
        empty = validate_work_result("Review this project", "```json\n{}\n```")
        self.assertFalse(empty.answered)
        generic = validate_work_result("Review this project", "No changes needed.")
        self.assertTrue(generic.answered)
        self.assertTrue(generic.passed)
        self.assertFalse(generic.verified)
        report = check_delivery_acceptance(
            {"files": [], "patch_sha256": "a" * 64}, "b" * 64, expected_manifest_sha256="b" * 64,
            expected_touched_paths=("main.py",),
        )
        self.assertFalse(report.passed)
        self.assertFalse(report.checks["non_empty_diff"])
        self.assertFalse(report.checks["expected_touched_paths"])

    def test_unavailable_subtrees_and_denied_tools_are_not_success(self):
        for text in ("I could not read `lib/main.py`.", "The Read tool was denied.",
                     "The subdirectory was inaccessible.", "Tool call rejected.",
                     "Alt klasöre erişemedim.", "Dosyayı okuyamadım.", "Araç çağrısı reddedildi."):
            with self.subTest(text=text):
                report = validate_work_result("Review", text)
                self.assertTrue(report.answered)
                self.assertFalse(report.passed)
                self.assertEqual(report.category, "denial")
        self.assertFalse(validate_work_result("Review", "Done", tool_denied=True).passed)
        self.assertFalse(validate_work_result("Review", "Done", output_truncated=True).passed)
        self.assertFalse(validate_work_result("Review this folder", "Done", has_folder=True).passed)

    def test_count_is_not_an_inventory_and_must_match_the_snapshot(self):
        for request in ("How many files are in this folder?", "Count all files", "Kaç dosya var?",
                        "Bu projenin dosya sayısını ver."):
            for answer in ("2", "There are 2 files.", "Toplam 2 dosya var.", '{"count":2}'):
                with self.subTest(request=request, answer=answer):
                    report = validate_work_result(request, answer, project_dir=self.root)
                    self.assertTrue(report.verified, report)
            for answer in ("1", "3 files", "2 files\nTotal: 3", '{"count":true}', "Done"):
                self.assertFalse(validate_work_result(request, answer, project_dir=self.root).passed)
        prompt = "List all files"
        listing = "main.py\nlib/main.py"
        for answer in ("2 files", listing + "\nTotal: 3", listing + "\nmain.py",
                       '{"files":["main.py","lib/main.py"],"count":1}',
                       '{"files":[],"files":["main.py","lib/main.py"]}'):
            self.assertFalse(validate_work_result(prompt, answer, project_dir=self.root).passed)
        self.assertTrue(validate_work_result(prompt, listing + "\nTotal: 2", project_dir=self.root).verified)
        self.assertFalse(validate_work_result("Review the project", "I reviewed all files.\nmain.py",
                                              project_dir=self.root).passed)
        empty = self.root / "empty"
        empty.mkdir()
        self.assertFalse(validate_work_result(prompt, "invented.txt", project_dir=empty).passed)

    def test_report_citations_are_distinct_from_a_second_real_cut(self):
        for quote in ("The parser emits `[truncated]` when it hits the limit.",
                      "The report quotes `...[output truncated by Oksoko]` as an example.",
                      'The literal "[truncated]" means that text is missing.',
                      "Bu günlükte `[truncated]` ifadesi yer alır."):
            text = "Review findings\n" + quote + "\nAll other entries are intact."
            with self.subTest(text=text):
                self.assertFalse(is_truncated_answer(text))
                self.assertIsNone(_failure_code({"status": "succeeded"}, None, None, {}, None, text))
                for suffix in ("\n[truncated]", OUTPUT_TRUNCATION_MARKER, " …[truncated by Oksoko: 24 chars]"):
                    self.assertTrue(is_truncated_answer(text + suffix))
                    self.assertEqual(_failure_code({"status": "succeeded"}, None, None, {}, None, text + suffix),
                                     "truncated_output")
                self.assertTrue(is_truncated_answer(text, joined=text + OUTPUT_TRUNCATION_MARKER))


class K01BoundaryTests(CouncilCommandCase):
    def test_limit_missing_sources_and_options_are_reported_without_a_probe(self):
        self.alpha.supports_source_read_receipt = True
        self.beta.supports_source_read_receipt = True
        self.beta.source_receipt_max_bytes = 4
        council = Council(self.engine, self.repo)
        with (patch.object(self.engine.registry, "cli_version", side_effect=AssertionError("No version probe")),
              patch.object(self.engine.registry, "safe_discover", side_effect=AssertionError("No CLI discovery")),
              patch.object(self.engine, "delegate_subtask", side_effect=AssertionError("No provider dispatch"))):
            run = council.run("Review.\nSource files: missing.py, solution.txt, lib/missing.py",
                              members=["alpha", "beta"])
        self.assertEqual(run["status"], "stopped")
        self.assertEqual(run["source_review_contract"], "files")
        check = run["source_preflight"]
        self.assertEqual(check["max_files"], 24)
        self.assertEqual(check["effective_limit_bytes"], 4)
        self.assertEqual(check["missing_paths"], ["missing.py", "lib/missing.py"])
        self.assertEqual(check["size_issues"], [{"path": "solution.txt", "bytes": 9, "limit_bytes": 4}])
        self.assertIn("ordinary review", " ".join(check["options"]))
        self.assertEqual(council_outcome(run)["source_coverage"], "unverified")
        self.assertEqual(council.read(run["id"])["source_preflight"], check)

    def test_file_count_limit_and_ordinary_review_are_explicit(self):
        paths = [f"file-{index}.py" for index in range(MAX_SOURCE_FILES)]
        self.assertEqual(source_paths("Source files: " + ", ".join(paths)), tuple(paths))
        with self.assertRaisesRegex(ValueError, "24 files, 25 requested.*separate councils"):
            source_paths("Source files: " + ", ".join(paths + ["extra.py"]))
        self.assertEqual(council_outcome({"status": "completed"})["source_coverage"], "not_requested")

    def test_missing_or_inconsistent_receipts_do_not_establish_source_coverage(self):
        receipt = {"status": "verified", "attempt_id": "att", "project_id": "project", "base_commit": "base",
                   "scope": "read_only", "task_id": "task", "observed_read": True,
                   "evidence_version": SOURCE_EVIDENCE_VERSION, "sources": {"a.py": "verified"}}
        report = {"task_id": "task", "report_id": "r1-1", "provider": "alpha", "source_review": receipt}
        summary = {
            "status": "completed", "source_review_contract": "files", "required_sources": {"a.py": "a" * 64},
            "project_id": "project", "base_commit": "base", "source_paths": ["a.py"],
            "round_reports": {"1": [report]},
            "round_members": {"1": [dict(report, status="reported", process_completion="verified")]},
        }
        self.assertEqual(council_outcome(summary)["source_coverage"], "verified")
        for key, invalid in (("task_id", "other"), ("sources", {}), ("observed_read", False)):
            changed = json.loads(json.dumps(summary))
            for field in ("round_members", "round_reports"):
                changed[field]["1"][0]["source_review"][key] = invalid
            self.assertEqual(council_outcome(changed)["source_coverage"], "unverified")
