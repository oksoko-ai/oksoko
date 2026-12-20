"""Offline coverage of report evidence from non-settling Round 2 revisions."""

import json
from pathlib import Path
import re
from unittest.mock import patch

from oksoko.adapters.fake import FakeScriptStep
from oksoko.council import Council, council_outcome
from test_v068_council_command import CouncilCommandCase
from test_v070_council_findings import decision, finding
from test_v0712_council_assessment import FINDING, NO_FINDING, REPORTS, UNRESOLVED, packet, response


VALID = {"r1-1": NO_FINDING, "r1-2": FINDING}
INVALID_OBSERVATION = "The report shows an unsupported control count."
EARLY_FINDING = "Review leaves a control unaccounted for."
DISSENT = "The stated controls do not satisfy the review criterion."


class DissentRetryTests(CouncilCommandCase):
    def prepare(self, retry_body=""):
        current = packet()
        early = "\n".join([
            response(current, assessments={"r1-1": dict(NO_FINDING, observation=INVALID_OBSERVATION),
                                           "r1-2": UNRESOLVED}),
            finding(EARLY_FINDING, "Control count evidence in the independent report."),
            f"DISSENT r1-1: {DISSENT}",
        ])
        complete = response(current, assessments=VALID)
        self.alpha.enqueue(FakeScriptStep(stdout=REPORTS["r1-1"]))
        self.beta.enqueue(FakeScriptStep(stdout=REPORTS["r1-2"]))
        self.alpha.enqueue(FakeScriptStep(stdout=early))
        self.beta.enqueue(FakeScriptStep(stdout=complete))
        self.alpha.enqueue(FakeScriptStep(stdout=complete + retry_body))
        council = Council(self.engine, self.repo)
        run = council.run("Compare panels.", members=["alpha", "beta"], chair="alpha", rounds=2)
        return council, run, early

    def retry_member(self, council, run):
        saved = council.retry(run["id"], retry_held="alpha", retry_part="all")
        self.assertEqual((len(self.alpha.calls), len(self.beta.calls)), (3, 2))
        self.assertTrue(saved["round_2_complete"])
        self.assertEqual(saved["chair_continuation"], "authorization_required")
        return saved

    def saved_report(self, saved):
        entry = next(entry for entry in saved["round_reports"]["2"] if entry["report_id"] == "r2-1")
        return (Path(saved["directory"]) / entry["file"]).read_text(encoding="utf-8")

    def chair_reply(self, request, _count, *, omit=()):
        ids = dict.fromkeys(re.findall(r'"id"\s*:\s*"(r[12]-\d+:(?:SEG-\d+|F-\d+(?:~\d+)?))"', request.prompt))
        return FakeScriptStep(stdout="\n".join(decision(ref) for ref in ids if ref not in omit))

    def test_non_settling_revision_reaches_authorized_chair(self):
        council, run, early = self.prepare()
        before = run["round_members"]["2"][0]["round_2_parts"]["all"]
        self.assertEqual(before["source_assessments"], {"r1-1": "invalid", "r1-2": "unresolved"})
        self.assertEqual(before["source_revisions"], {})
        saved = self.retry_member(council, run)
        part = saved["round_members"]["2"][0]["round_2_parts"]["all"]
        self.assertEqual(part["source_revisions"], dict.fromkeys(REPORTS, 1))
        self.assertEqual(part["dispatch"]["targets"], list(REPORTS))
        receipt = Path(run["directory"]) / "round-2-r2-1-all.md"
        self.assertEqual(receipt.read_text(encoding="utf-8"), early)
        report = self.saved_report(saved)
        evaluations = [json.loads(line) for line in report.splitlines() if line.startswith("{")]
        self.assertEqual(evaluations, [json.loads(response(packet(), assessments=VALID))])
        self.assertIn(EARLY_FINDING, report)
        self.assertIn(DISSENT, report)
        self.assertEqual([(item["type"], item["rationale"]) for item in saved["decisions"]],
                         [("dissent", DISSENT)])

        with patch.object(self.alpha, "_dynamic_handler", self.chair_reply):
            completed = Council(self.engine, self.repo).retry(run["id"], resume_chair=True)
        self.assertTrue(council_outcome(completed)["complete"])
        prompt = self.alpha.calls[-1].prompt
        for evidence in ("r2-1:F-01", EARLY_FINDING, DISSENT):
            self.assertIn(evidence, prompt)
        for invalid in (INVALID_OBSERVATION, UNRESOLVED["missing"]):
            self.assertNotIn(invalid, prompt)

    def test_reused_finding_id_keeps_both_claims_and_requires_both_decisions(self):
        later = "The same control is fully documented."
        council, run, _ = self.prepare("\n" + finding(later, "Contradictory evidence from the retry."))
        saved = self.retry_member(council, run)
        report = self.saved_report(saved)
        self.assertIn(EARLY_FINDING, report)
        self.assertIn(later, report)
        omitted = "r2-1:F-01~2"
        prompts = []

        def chair(request, count):
            prompts.append(request.prompt)
            return self.chair_reply(request, count, omit=(omitted,))

        with patch.object(self.alpha, "_dynamic_handler", chair):
            held = Council(self.engine, self.repo).retry(run["id"], resume_chair=True)
        for evidence in ("r2-1:F-01", omitted, EARLY_FINDING, later):
            self.assertIn(evidence, prompts[0])
        self.assertIn(omitted, held["missing_findings"]["unaddressed"])
        self.assertFalse(council_outcome(held)["complete"])

    def test_pending_report_is_rebuilt_without_another_worker_dispatch(self):
        council, run, _ = self.prepare()
        read_report = council._read_report

        def interrupt(directory, entry):
            if entry["file"] == "round-2-review-2.md":
                raise InterruptedError("Interrupted before writing the pending report")
            return read_report(directory, entry)

        with (patch.object(council, "_read_report", side_effect=interrupt),
              self.assertRaises(InterruptedError)):
            council.retry(run["id"], retry_held="alpha", retry_part="all")
        reopened = Council(self.engine, self.repo).retry(run["id"])
        self.assertEqual((len(self.alpha.calls), len(self.beta.calls)), (3, 2))
        self.assertTrue(reopened["round_2_complete"])
        report = self.saved_report(reopened)
        self.assertIn(EARLY_FINDING, report)
        self.assertIn(DISSENT, report)
