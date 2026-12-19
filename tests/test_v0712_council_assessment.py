"""Exercise substantive, source-bound Round 2 assessment without providers."""

import json
import re
from pathlib import Path
from hashlib import sha256
from unittest import TestCase
from unittest.mock import patch
from test_v068_council_command import CouncilCommandCase
from test_v071_council_round2 import evaluation_for_prompt
from oksoko.adapters.fake import FakeScriptStep
from oksoko.council import Council, council_outcome

from oksoko.council_round2 import round_two_packets


REPORTS = {
    "r1-1": "The panel shows three buttons.",
    "r1-2": "The setup has two phases.",
}


def packet(version=None, reports=REPORTS):
    frozen = [(key, sha256(body.encode()).hexdigest(), body) for key, body in reports.items()]
    options = {} if version is None else {"version": version}
    return round_two_packets("Compare controls and onboarding.", "a" * 64, frozen, 4096, **options)[1][0]


def response(p, **extra):
    return json.dumps({"type": "ROUND_2_EVALUATION", "part": p.id, "evidence": REPORTS, **extra})


NO_FINDING = {"status": "no_findings", "criterion": "Control count",
              "observation": "Three actions are visible.", "reason": "Matches the expected count."}
FINDING = {"status": "findings", "location": "setup", "finding": "No recovery phase is listed.",
           "observation": "Only two phases are listed."}
UNRESOLVED = {"status": "unresolved", "missing": "The onboarding acceptance specification."}


DENIAL = "I could not examine either supplied report."
DUPLICATE_ASSESSMENTS = (
    {key: dict(status="no_findings", criterion="Review", observation=DENIAL, reason=DENIAL)
     for key in REPORTS},
    {key: dict(status="findings", location=location, observation="OK", finding="OK")
     for key, location in zip(REPORTS, ("panel", "setup"))},
)


class StructuredAssessmentTests(TestCase):
    def test_legacy_rationale_alone_is_not_current_source_assessment(self):
        current = packet()
        for disposition, reason in (("no_findings", "I could not examine either supplied report."),
                                    ("findings", "OK")):
            with self.subTest(disposition=disposition):
                self.assertFalse(current.evaluated(response(current, assessment=disposition, rationale=reason)))

    def test_duplicate_basis_is_invalid_in_v6_and_unchanged_in_v5(self):
        for assessments in DUPLICATE_ASSESSMENTS:
            with self.subTest(assessments=assessments):
                current, legacy = packet(), packet(5)
                self.assertFalse(current.evaluated(response(current, assessments=assessments)))
                self.assertEqual(current.source_assessments(response(current, assessments=assessments)),
                                 dict.fromkeys(REPORTS, "invalid"))
                self.assertTrue(legacy.evaluated(response(legacy, assessments=assessments)))

    def test_nested_evaluation_marker_cannot_substitute_for_the_envelope_type(self):
        current = packet()
        reply = json.dumps({"type": "other", "part": current.id,
                            "evidence": {"r1-1": {"type": "ROUND_2_EVALUATION"}, "r1-2": REPORTS["r1-2"]},
                            "assessments": {"r1-2": FINDING}})
        self.assertEqual(current.source_assessments(reply), dict.fromkeys(REPORTS, "invalid"))

    def test_short_multilingual_assessments_can_share_words_and_quotes(self):
        current = packet(reports={"r1-1": "猫。", "r1-2": "kedi"})
        assessments = {
            "r1-1": dict(status="no_findings", criterion="動物", observation="猫", reason="猫です"),
            "r1-2": dict(status="no_findings", criterion="Tür", observation="kedi", reason="kedi mevcut"),
        }
        self.assertTrue(current.evaluated(response(current, assessments=assessments,
                                                   evidence={"r1-1": "猫。", "r1-2": "kedi"})))

    def test_criteria_and_findings_with_matching_sources_are_complete(self):
        current = packet()
        self.assertTrue(current.evaluated(response(current, assessments={"r1-1": NO_FINDING, "r1-2": FINDING})))

    def test_unresolved_source_preserves_valid_sibling(self):
        current = packet()
        reply = response(current, assessments={"r1-1": NO_FINDING, "r1-2": UNRESOLVED})
        self.assertFalse(current.evaluated(reply))
        self.assertEqual(current.source_assessments(reply), {"r1-1": "evaluated", "r1-2": "unresolved"})

    def test_existing_v4_response_retains_its_original_acceptance(self):
        old = packet(4)
        self.assertTrue(old.evaluated(response(old, assessment="findings", rationale="OK")))

    def test_quote_upper_bound_and_short_non_english_sources(self):
        current = packet(reports={"r1-1": "猫。", "r1-2": "İ" * 321})
        evaluations = {"r1-1": NO_FINDING, "r1-2": NO_FINDING}
        evidence = {"r1-1": "猫。", "r1-2": "İ" * 320}
        self.assertTrue(current.evaluated(response(current, assessments=evaluations, evidence=evidence)))
        evidence["r1-2"] += "İ"
        self.assertFalse(current.evaluated(response(current, assessments=evaluations, evidence=evidence)))


    def test_impossible_shared_quote_is_partitioned_before_dispatch(self):
        reports = {"r1-1": "a" * 330 + "b" * 330,
                   "r1-2": "z" + "a" * 330 + "b" * 319,
                   "r1-3": "a" * 319 + "b" * 330 + "z"}
        frozen = [(key, sha256(body.encode()).hexdigest(), body) for key, body in reports.items()]
        _, packets = round_two_packets("Review.", "a" * 64, frozen, 4096)
        self.assertGreater(len(packets), 1)
        self.assertEqual([key for part in packets for key in part.sources], list(reports))

    def test_small_whitespace_only_extent_can_be_assessed(self):
        current = packet(reports={"r1-1": " \n "})
        reply = response(current, evidence={"r1-1": " \n "}, assessments={"r1-1": NO_FINDING})
        self.assertTrue(current.evaluated(reply))


class StructuredCouncilTests(CouncilCommandCase):
    def install_replies(self, first, second=None):
        chair_prompts = []

        def reply(request, count, provider):
            prompt = request.prompt
            if "Reconsider your independent review" in prompt:
                template = evaluation_for_prompt(prompt)
                assessments = {"r1-1": NO_FINDING, "r1-2": FINDING}
                if provider == "alpha":
                    assessments = second if count > 2 and second is not None else first
                output = response(type("Packet", (), {"id": template["part"]})(), assessments=assessments)
            elif "Synthesize the indexed" in prompt:
                chair_prompts.append(prompt)
                ids = dict.fromkeys(re.findall(r"r[12]-[0-9]+:SEG-1", prompt))
                output = "\n".join(json.dumps({"id": ref, "disposition": "accepted"}) for ref in ids)
            else:
                output = REPORTS["r1-1" if provider == "alpha" else "r1-2"]
            return FakeScriptStep(stdout=output)

        for adapter in (self.alpha, self.beta):
            self.enterContext(patch.object(adapter, "_dynamic_handler",
                                           lambda req, count, provider=adapter.name: reply(req, count, provider)))
        return chair_prompts

    def test_duplicate_basis_is_retained_but_cannot_reach_chair_or_strict_success(self):
        for assessments in DUPLICATE_ASSESSMENTS:
            with self.subTest(assessments=assessments):
                with patch.object(self.alpha, "_dynamic_handler", None), patch.object(self.beta, "_dynamic_handler", None):
                    self.alpha.enqueue(FakeScriptStep(stdout=REPORTS["r1-1"]))
                    self.beta.enqueue(FakeScriptStep(stdout=REPORTS["r1-2"]))
                    current = packet()
                    self.alpha.enqueue(FakeScriptStep(stdout=response(current, assessments=assessments)))
                    self.beta.enqueue(FakeScriptStep(stdout=response(current, assessments={"r1-1": NO_FINDING,
                                                                                            "r1-2": FINDING})))
                    before = len(self.alpha.calls) + len(self.beta.calls)
                    council = Council(self.engine, self.repo)
                    summary = council.run("Compare panels.", members=["alpha", "beta"], chair="alpha", rounds=2)
                reopened = self.council("status", summary["id"], "--strict", expected=3)
                part = reopened["round_members"]["2"][0]["round_2_parts"]["all"]
                self.assertEqual(part["delivery"], "delivered")
                self.assertEqual(part["source_assessments"], dict.fromkeys(REPORTS, "invalid"))
                self.assertFalse(council_outcome(reopened)["complete"])
                self.assertTrue((Path(summary["directory"]) / "round-2-r2-1-all.md").is_file())
                self.assertEqual(len(self.alpha.calls) + len(self.beta.calls) - before, 4)

    def test_targeted_retry_preserves_omitted_source_and_requires_separate_chair_authorization(self):
        chair = self.install_replies({"r1-1": NO_FINDING, "r1-2": UNRESOLVED}, {"r1-2": FINDING})
        council = Council(self.engine, self.repo)
        summary = council.run("Compare panels.", members=["alpha", "beta"], chair="alpha", rounds=2)
        directory = Path(summary["directory"])
        original_receipt = directory / "round-2-r2-1-all.md"
        original = original_receipt.read_bytes()
        council.retry(summary["id"], retry_held="alpha", retry_part="all")
        reopened = self.council("status", summary["id"], "--strict", expected=3)
        member = reopened["round_members"]["2"][0]
        part = member["round_2_parts"]["all"]
        self.assertEqual(part["source_revisions"], {"r1-1": 0, "r1-2": 1})
        self.assertNotEqual(part["attempt_id"], part["previous_revisions"][0]["attempt_id"])
        self.assertEqual(self.engine.store.count_attempts(part["task_id"]), 1)
        self.assertEqual(original_receipt.read_bytes(), original)
        self.assertEqual(member["evaluated_reports"], list(REPORTS))
        self.assertEqual((len(self.alpha.calls), len(self.beta.calls), len(chair)), (3, 2, 0))
        council.retry(summary["id"], resume_chair=True)
        self.council("status", summary["id"], "--strict")
        self.assertEqual(len(chair), 1)
        self.assertIn(NO_FINDING["reason"], chair[0])
        self.assertIn(FINDING["finding"], chair[0])

    def test_interrupted_revision_is_reconciled_from_its_durable_receipt(self):
        chair = self.install_replies({"r1-1": NO_FINDING, "r1-2": UNRESOLVED}, {"r1-2": FINDING})
        council = Council(self.engine, self.repo)
        summary = council.run("Compare panels.", members=["alpha", "beta"], chair="alpha", rounds=2)
        reconcile = council._reconcile_round_two_revisions

        def interrupt(directory, saved, member, packet, part):
            if part.get("revision") == 1:
                self.assertTrue((directory / "round-2-r2-1-all-retry-1.md").is_file())
                raise InterruptedError("Interrupted after writing the new receipt")
            return reconcile(directory, saved, member, packet, part)

        with (patch.object(council, "_reconcile_round_two_revisions", side_effect=interrupt),
              self.assertRaises(InterruptedError)):
            council.retry(summary["id"], retry_held="alpha", retry_part="all")
        reopened_council = Council(self.engine, self.repo)
        saved = reopened_council.retry(summary["id"])
        part = saved["round_members"]["2"][0]["round_2_parts"]["all"]
        self.assertEqual(part["source_revisions"], {"r1-1": 0, "r1-2": 1})
        self.assertTrue(saved["round_2_complete"])
        self.assertEqual((len(self.alpha.calls), len(self.beta.calls), len(chair)), (3, 2, 0))
        self.council("status", summary["id"], "--strict", expected=3)

    def test_changed_original_receipt_stops_before_the_authorized_retry(self):
        chair = self.install_replies({"r1-1": NO_FINDING, "r1-2": UNRESOLVED}, {"r1-2": FINDING})
        council = Council(self.engine, self.repo)
        summary = council.run("Compare panels.", members=["alpha", "beta"], chair="alpha", rounds=2)
        path = Path(summary["directory"]) / "round-2-r2-1-all.md"
        with path.open("a", encoding="utf-8") as stream:
            stream.write("\nChanged receipt.")
        with self.assertRaisesRegex(ValueError, "response has changed"):
            council.retry(summary["id"], retry_held="alpha", retry_part="all")
        self.assertEqual((len(self.alpha.calls), len(self.beta.calls), len(chair)), (2, 2, 0))

    def test_explicit_withdrawal_survives_reopen_and_blocks_replay(self):
        chair = self.install_replies({"r1-1": NO_FINDING, "r1-2": UNRESOLVED},
                                    {"r1-1": UNRESOLVED, "r1-2": FINDING})
        council = Council(self.engine, self.repo)
        summary = council.run("Compare panels.", members=["alpha", "beta"], chair="alpha", rounds=2)
        council.retry(summary["id"], retry_held="alpha", retry_part="all")
        reopened = self.council("status", summary["id"], "--strict", expected=3)
        member = reopened["round_members"]["2"][0]
        part = member["round_2_parts"]["all"]
        self.assertEqual(part["source_assessments"], {"r1-1": "conflict", "r1-2": "evaluated"})
        self.assertEqual(part["source_revisions"], {"r1-1": 0, "r1-2": 1})
        with self.assertRaisesRegex(ValueError, "evaluation_conflict"):
            council.retry(summary["id"], retry_held="alpha", retry_part="all")
        self.assertEqual((len(self.alpha.calls), len(self.beta.calls), len(chair)), (3, 2, 0))

    def test_delivered_partial_response_is_visible_before_synthesis(self):
        council = Council(self.engine, self.repo)
        calls = []

        def delegate(*args, spec, **kwargs):
            calls.append(spec.description)
            if "Reconsider" in spec.description:
                template = evaluation_for_prompt(spec.description)
                output = response(
                    type("Packet", (), {"id": template["part"]})(),
                    assessments={"r1-1": NO_FINDING,
                                 "r1-2": UNRESOLVED if spec.provider == "alpha" else FINDING},
                )
            elif "Synthesize" in spec.description:
                self.fail("Incomplete assessment reached the chair")
            else:
                output = REPORTS["r1-1" if spec.provider == "alpha" else "r1-2"]
            return {"task_id": str(len(calls)), "status": "succeeded", "output": output}

        with (patch.object(council, "_eligible", side_effect=lambda names, **_: (names, {})),
              patch.object(self.engine, "delegate_subtask", side_effect=delegate)):
            summary = council.run("Compare panels.", members=["alpha", "beta"], rounds=2)

        alpha, beta = summary["round_members"]["2"]
        self.assertEqual(alpha["round_2_parts"]["all"]["delivery"], "delivered")
        self.assertEqual(alpha["round_2_parts"]["all"]["source_assessments"],
                         {"r1-1": "evaluated", "r1-2": "unresolved"})
        self.assertEqual(alpha["evaluated_reports"], ["r1-1"])
        self.assertEqual(beta["evaluated_reports"], list(REPORTS))
        self.assertEqual(len(calls), 4)
        self.assertFalse(council_outcome(summary)["complete"])
