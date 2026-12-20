"""Check saved review evidence and source metadata through Council entry points."""

import os
from pathlib import Path
from unittest.mock import patch

from test_v068_council_command import CouncilCommandCase
from test_v071_council_round2 import answer, evaluation_for_prompt, synthesis
import test_v076_council_claims as claims

from oksoko.adapters.fake import FakeScriptStep
from oksoko.council import Council, _save, council_outcome
from oksoko.panel_council_routes import council_brief


class StoredReportTests(CouncilCommandCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"OKSOKO_MANAGED": "", "OKSOKO_MANAGED_ROLE": ""}))
        super().setUp()

    def completed_council(self, *, rounds=1):
        def handler(report):
            def reply(request, _count):
                if "Reconsider your independent review" in request.prompt:
                    output = answer(evaluation_for_prompt(request.prompt))
                elif "Synthesize the indexed" in request.prompt:
                    output = synthesis(request.prompt) if rounds == 2 else (
                        '{"id":"alpha:SEG-1","disposition":"accepted"}\n'
                        '{"id":"beta:SEG-1","disposition":"accepted"}'
                    )
                else:
                    output = report
                return FakeScriptStep(stdout=output)
            return reply

        self.alpha._dynamic_handler = handler("The panel shows three buttons.")
        self.beta._dynamic_handler = handler("The setup has two phases.")
        council = Council(self.engine, self.repo)
        run = council.run("Review the fixture.", members=["alpha", "beta"], chair="alpha", rounds=rounds)
        self.assertTrue(council_outcome(council.read(run["id"]))["complete"], run.get("reason"))
        return council, run

    def test_status_checks_every_saved_report_without_replaying(self):
        with patch("oksoko.council._save", wraps=_save) as save:
            council, run = self.completed_council(rounds=2)
        directory = Path(run["directory"])
        summary = directory / "summary.json"
        original_summary = summary.read_bytes()
        calls = (len(self.alpha.calls), len(self.beta.calls))
        for entries in run["round_reports"].values():
            for index, entry in enumerate(entries):
                with self.subTest(report=entry["report_id"]):
                    path = directory / entry["file"]
                    self.assertEqual([call.kwargs for call in save.call_args_list if call.args[0] == path],
                                     [{"durable": True}])
                    original = path.read_bytes()
                    if index == 0:
                        path.unlink()
                        error = FileNotFoundError
                    else:
                        path.write_bytes(original + b" changed")
                        error = ValueError
                    saved = council.read(run["id"])
                    self.assertEqual(saved["unavailable_reports"], [entry["report_id"]])
                    self.assertFalse(council_outcome(saved)["complete"])
                    self.assertFalse(council_brief(saved)["complete"])
                    with self.assertRaises(error):
                        council.read(run["id"], show=True)
                    with self.assertRaises(error):
                        council.retry(run["id"])
                    self.assertEqual(summary.read_bytes(), original_summary)
                    self.assertEqual((len(self.alpha.calls), len(self.beta.calls)), calls)
                    path.write_bytes(original)
                    path.chmod(0o600)
                    self.assertTrue(council_outcome(council.read(run["id"]))["complete"])

    def test_status_propagates_unexpected_read_errors(self):
        council, run = self.completed_council()
        with patch.object(council, "_read_report", side_effect=PermissionError("report denied")):
            with self.assertRaisesRegex(PermissionError, "report denied"):
                council.read(run["id"])

    def test_show_reads_split_source_once(self):
        self.service = Council(self.engine, self.repo)
        run = claims.ClaimCouncilTests.run_council(self)
        self.service.split(run["id"], claims.PARENT, claims.ClaimCouncilTests.spans(self))
        with patch.object(self.service, "_read_report", wraps=self.service._read_report) as read_report:
            shown = self.service.read(run["id"], show=True)
        self.assertCountEqual([call.args[1]["file"] for call in read_report.call_args_list],
                              [entry["file"] for entry in run["round_reports"]["1"]])
        self.assertNotIn("split_issues", shown)
        self.assertEqual(shown["reports"][0]["report"], self.text)

    def test_legacy_summary_without_report_index_can_still_be_read(self):
        council, run = self.completed_council()
        del run["round_reports"]
        council._save_summary(Path(run["directory"]), run)
        self.assertNotIn("unavailable_reports", council.read(run["id"]))
        self.assertEqual(len(council.read(run["id"], show=True)["reports"]), 2)

    def test_redacted_source_key_is_rejected_before_saving_or_dispatching(self):
        path = "design_token_guide.md"
        (self.repo / path).write_text("Design guide fixture.\n", encoding="utf-8")
        self.git("add", path)
        self.git("commit", "-qm", "Add source fixture")
        self.alpha.supports_source_read_receipt = self.beta.supports_source_read_receipt = True
        council = Council(self.engine, self.repo)
        with self.assertRaisesRegex(ValueError, "Source files.*saved in review metadata"):
            council.run(f"Source files: solution.txt, {path}\nReview the fixture.", members=["alpha", "beta"])
        self.assertFalse(council.state.exists())
        self.assertFalse(self.alpha.calls or self.beta.calls)
