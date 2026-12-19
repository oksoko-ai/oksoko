"""Exercise substantive, source-bound Round 2 assessment without providers."""

import json
from hashlib import sha256
from unittest import TestCase
from unittest.mock import patch
from test_v068_council_command import CouncilCommandCase
from test_v071_council_round2 import evaluation_for_prompt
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


class StructuredAssessmentTests(TestCase):
    def test_legacy_rationale_alone_is_not_current_source_assessment(self):
        current = packet()
        for disposition, reason in (("no_findings", "I could not examine either supplied report."),
                                    ("findings", "OK")):
            with self.subTest(disposition=disposition):
                self.assertFalse(current.evaluated(response(current, assessment=disposition, rationale=reason)))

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
