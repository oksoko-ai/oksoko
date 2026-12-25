"""Exercise substantive, source-bound Round 2 assessment without providers."""

import json
import re
from pathlib import Path
from hashlib import sha256
from unittest import TestCase
from unittest.mock import patch
from test_v068_council_command import CouncilCommandCase
from test_v071_council_round2 import _PART, evaluation_for_prompt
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
              "observation": "three buttons", "reason": "Matches the expected count."}
FINDING = {"status": "findings", "location": "setup", "finding": "No recovery phase is listed.",
           "observation": "two phases"}
UNRESOLVED = {"status": "unresolved", "missing": "The onboarding acceptance specification."}


DENIAL = "I could not examine either supplied report."
DUPLICATE_ASSESSMENTS = (
    {key: dict(status="no_findings", criterion="Review", observation=DENIAL, reason=DENIAL)
     for key in REPORTS},
    {key: dict(status="findings", location=location, observation="OK", finding="OK")
     for key, location in zip(REPORTS, ("panel", "setup"))},
)


FOLLOWUP_ASSESSMENTS = (
    {key: dict(status="findings", location=location, observation="OK", finding="OK.")
     for key, location in zip(REPORTS, ("panel", "setup"))},
    {key: dict(status="no_findings", criterion="Review", observation=DENIAL, reason="Both reports were unavailable to me.")
     for key in REPORTS},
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
                current, legacy = packet(6), packet(5)
                self.assertFalse(current.evaluated(response(current, assessments=assessments)))
                self.assertEqual(current.source_assessments(response(current, assessments=assessments)),
                                 dict.fromkeys(REPORTS, "invalid"))
                self.assertTrue(legacy.evaluated(response(legacy, assessments=assessments)))

    def test_audited_shallow_assessments_remain_v6_receipts_and_fail_in_v7(self):
        current, legacy = packet(), packet(6)
        for assessments in FOLLOWUP_ASSESSMENTS:
            self.assertTrue(legacy.evaluated(response(legacy, assessments=assessments)))
            self.assertEqual(current.source_assessments(response(current, assessments=assessments)),
                             dict.fromkeys(REPORTS, "invalid"))

    def test_grounded_punctuation_only_basis_fails_and_technical_differences_pass(self):
        for observed, finding, accepted in (
            ("OK", "OK.", False), ("hazır", "hazır!", False),
            ("C", "C++", True), ("1.0", "1.1", True), ("x²", "x2", True), ("<", "<=", True),
        ):
            with self.subTest(observed=observed, finding=finding):
                report = f"État du paramètre {observed}"
                current = packet(reports={"r1-1": report})
                row = dict(status="findings", location="paramètre", observation=observed, finding=finding)
                reply = response(current, evidence={"r1-1": report}, assessments={"r1-1": row})
                self.assertEqual(current.evaluated(reply), accepted)

    def test_observation_must_be_in_the_verified_quote(self):
        report = REPORTS["r1-1"] + " There are also two lights."
        current = packet(reports={"r1-1": report})
        assessment = dict(NO_FINDING, observation="two lights")
        reply = response(current, evidence={"r1-1": REPORTS["r1-1"]}, assessments={"r1-1": assessment})
        self.assertEqual(current.source_assessments(reply), {"r1-1": "invalid"})

    def test_an_escaped_type_counts_for_evaluation_and_contradiction_from_version_eight(self):
        for version in (5, 6, 7, 8):
            with self.subTest(version=version):
                current = packet(version)
                valid = response(current, assessments={"r1-1": NO_FINDING, "r1-2": FINDING})
                escaped = valid.replace("EVALUATION", r"EVALUATIO\u004e").replace('"type"', r'"t\u0079pe"')
                conflict = escaped.replace("No recovery phase", "A recovery phase")
                self.assertEqual(current.evaluated(valid + "\n" + conflict), version < 8)
                self.assertEqual(current.evaluated(escaped), version >= 8)
                self.assertTrue(current.evaluated(valid + "\n" + escaped))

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
        evaluations = {"r1-1": dict(NO_FINDING, observation="猫"), "r1-2": dict(NO_FINDING, observation="İ")}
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
        reply = response(current, evidence={"r1-1": " \n "},
                         assessments={"r1-1": dict(NO_FINDING, observation=" \n ")})
        self.assertTrue(current.evaluated(reply))


class StructuredCouncilTests(CouncilCommandCase):
    def install_replies(self, first, second=None, *, failed_retry=None):
        valid = {"r1-1": NO_FINDING, "r1-2": FINDING}
        chair_prompts = []

        def reply(request, count, provider):
            prompt = request.prompt
            if "Reconsider your independent review" in prompt:
                template = evaluation_for_prompt(prompt)
                assessments = valid
                prefix = prompt.split("Reconsider your independent review", 1)[0]
                context = next((json.loads(line) for line in prefix.splitlines()
                                if line.startswith('{"type":"ROUND_2_RETRY",')), None)
                if provider == "alpha":
                    if context is None:
                        assessments = first
                    elif failed_retry is not None and count == 3:
                        return FakeScriptStep(stdout=failed_retry)
                    elif second is not None:
                        assessments = second
                    else:
                        assessments = {source: valid[source] for source in context["targets"]}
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
        for assessments in (*DUPLICATE_ASSESSMENTS, *FOLLOWUP_ASSESSMENTS):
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
        chair = self.install_replies({"r1-1": NO_FINDING, "r1-2": UNRESOLVED})
        council = Council(self.engine, self.repo)
        summary = council.run("Compare panels.", members=["alpha", "beta"], chair="alpha", rounds=2)
        directory = Path(summary["directory"])
        original_receipt = directory / "round-2-r2-1-all.md"
        original = original_receipt.read_bytes()
        calls, registration = len(self.alpha.calls), Council._registration
        for changed in ("beta", "alpha"):  # The chair would refuse a result that needs another review of a changed profile.
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, "profile.* changed"), \
                    patch.object(Council, "_registration", lambda council, name: (
                        "0" * 64 if name == changed else registration(council, name))):
                council.retry(summary["id"], retry_held="alpha", retry_part="all")
        self.assertEqual(len(self.alpha.calls), calls)
        council.retry(summary["id"], retry_held="alpha", retry_part="all")
        reopened = self.council("status", summary["id"], "--strict", expected=3)
        member = reopened["round_members"]["2"][0]
        part = member["round_2_parts"]["all"]
        self.assertEqual(part["source_revisions"], {"r1-1": 0, "r1-2": 1})
        dispatch = part["dispatch"]
        original_dispatch = part["previous_revisions"][0]["dispatch"]
        self.assertEqual(dispatch["targets"], ["r1-2"])
        self.assertEqual(dispatch["frozen_prompt_sha256"], original_dispatch["prompt_sha256"])
        self.assertNotEqual(dispatch["prompt_sha256"], original_dispatch["prompt_sha256"])
        prompt = self.alpha.calls[-1].prompt
        self.assertIn('"preserved":["r1-1"]', prompt)
        # The template asks for the targets only. A copied entry of a preserved source would count as an answer.
        template = json.loads(_PART.search(prompt)[1])
        self.assertEqual([list(template[key]) for key in ("evidence", "assessments")], [["r1-2"]] * 2)
        self.assertIn(REPORTS["r1-1"], prompt)
        self.assertEqual(list(json.loads(_PART.search(self.alpha.calls[1].prompt)[1])["evidence"]), list(REPORTS))
        self.assertEqual(part["prompt_bytes"], len(self.alpha.calls[-1].prompt.encode("utf-8")))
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

    def test_only_the_current_version_changes_the_template_of_a_retry(self):
        # A report may quote the template.
        quoted = {"r1-1": _PART.search(packet().prompt)[1], "r1-2": REPORTS["r1-2"]}
        for version, reports in ((3, REPORTS), (5, REPORTS), (6, REPORTS), (7, REPORTS), (8, REPORTS), (8, quoted)):
            current = packet(version, reports)
            for targets in (["r1-1", "r1-2"], ["r1-2"]):
                with self.subTest(version=version, targets=targets, quoted=reports is quoted):
                    prompt = current.retry_prompt(targets)
                    if version < 8 or len(targets) == 2:
                        self.assertTrue(prompt.endswith("\n\n" + current.prompt))
                        continue
                    self.assertFalse(prompt.endswith("\n\n" + current.prompt))
                    changed = [line for line in prompt.splitlines() if line not in current.prompt.splitlines()]
                    template = json.loads(changed[-1])
                    self.assertEqual((template["part"], list(template["assessments"])), (current.id, targets))

    def test_retry_targets_the_first_source_when_only_the_second_is_preserved(self):
        chair = self.install_replies({"r1-1": UNRESOLVED, "r1-2": FINDING})
        council = Council(self.engine, self.repo)
        run = council.run("Compare panels.", members=["alpha", "beta"], chair="alpha", rounds=2)
        council.retry(run["id"], retry_held="alpha", retry_part="all")
        opened = self.council("status", run["id"], "--strict", expected=3)
        part = opened["round_members"]["2"][0]["round_2_parts"]["all"]
        self.assertEqual(part["retry_targets"], ["r1-1"])
        self.assertEqual(part["source_revisions"], {"r1-1": 1, "r1-2": 0})
        self.assertEqual((len(self.alpha.calls), len(self.beta.calls), len(chair)), (3, 2, 0))

    def test_malformed_retry_preserves_effective_coverage_across_reopen(self):
        self.exercise_bad_retry('{"type":"ROUND_2_EVALUATION","part":"all"}', "invalid")

    def test_retry_without_evaluation_preserves_effective_coverage_across_reopen(self):
        self.exercise_bad_retry("Unstructured text only", "missing")

    def exercise_bad_retry(self, bad, status):
        chair = self.install_replies({"r1-1": NO_FINDING, "r1-2": UNRESOLVED}, failed_retry=bad)
        council = Council(self.engine, self.repo)
        run = council.run("Compare panels.", members=["alpha", "beta"], chair="alpha", rounds=2)
        directory = Path(run["directory"])
        original_path = directory / "round-2-r2-1-all.md"
        original = original_path.read_bytes()
        council.retry(run["id"], retry_held="alpha", retry_part="all")
        opened = self.council("status", run["id"], "--strict", expected=3)
        member = opened["round_members"]["2"][0]
        part = member["round_2_parts"]["all"]
        self.assertEqual(part["last_source_assessments"], dict.fromkeys(REPORTS, status))
        self.assertEqual(part["source_assessments"], {"r1-1": "evaluated", "r1-2": "unresolved"})
        self.assertEqual(member["evaluated_reports"], ["r1-1"])
        self.assertEqual((directory / "round-2-r2-1-all-retry-1.md").read_text(), bad)

        reopened = Council(self.engine, self.repo)
        saved = reopened.retry(run["id"], retry_held="alpha", retry_part="all")
        part = saved["round_members"]["2"][0]["round_2_parts"]["all"]
        self.assertEqual(part["source_revisions"], {"r1-1": 0, "r1-2": 2})
        self.assertEqual(part["previous_revisions"][1]["last_source_assessments"], dict.fromkeys(REPORTS, status))
        self.assertEqual(part["retry_targets"], ["r1-2"])
        self.assertEqual((len(self.alpha.calls), len(self.beta.calls), len(chair)), (4, 2, 0))
        self.assertEqual(original_path.read_bytes(), original)

    def test_interrupted_revision_is_reconciled_from_its_durable_receipt(self):
        chair = self.install_replies({"r1-1": NO_FINDING, "r1-2": UNRESOLVED})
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

    def test_changed_retry_targets_stop_recovery_without_another_dispatch(self):
        chair = self.install_replies({"r1-1": NO_FINDING, "r1-2": UNRESOLVED})
        council = Council(self.engine, self.repo)
        run = council.run("Compare panels.", members=["alpha", "beta"], chair="alpha", rounds=2)
        reconcile = council._reconcile_round_two_revisions

        def interrupt(directory, summary, member, packet, part):
            if part.get("revision") == 1:
                raise InterruptedError("Interrupted after receipt")
            return reconcile(directory, summary, member, packet, part)

        with (patch.object(council, "_reconcile_round_two_revisions", side_effect=interrupt),
              self.assertRaises(InterruptedError)):
            council.retry(run["id"], retry_held="alpha", retry_part="all")
        saved = council.read(run["id"])
        part = saved["round_members"]["2"][0]["round_2_parts"]["all"]
        part["retry_targets"] = ["r1-1"]
        council._save_summary(Path(saved["directory"]), saved)
        with self.assertRaisesRegex(ValueError, "retry targets have changed"):
            Council(self.engine, self.repo).retry(run["id"])
        self.assertEqual((len(self.alpha.calls), len(self.beta.calls), len(chair)), (3, 2, 0))

    def test_changed_original_receipt_stops_before_the_authorized_retry(self):
        chair = self.install_replies({"r1-1": NO_FINDING, "r1-2": UNRESOLVED})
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
