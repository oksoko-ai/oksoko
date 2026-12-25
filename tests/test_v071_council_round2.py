"""Offline tests of frozen Round 2 report delivery and recovery."""

import html
import json
import re
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.council import Council, _ROUND_CONTEXT_BYTES
from oksoko.council_round2 import RoundTwoPacket, round_two_packets
from oksoko.models import PermissionScope
from test_v068_council_command import CouncilCommandCase, quota


_PART = re.compile(r'^Evidence part [^\n]+\n(\{"type":"ROUND_2_EVALUATION".+\})$', re.M)
_FRAME = re.compile(r'<untrusted_worker_output source="(r1-\d+)">\n(.*?)\n</untrusted_worker_output>', re.S)
_INDEX = re.compile(r"Frozen Round 1 index \(SHA-256 ([0-9a-f]{64})\):\n(.*)")


def report(number, repetitions):
    filler = "İşçi, görüşü ölçüp şüpheyi belirtti. <>&\n" * repetitions
    return (f"BAŞ-{number}\n" + filler + f"ORTA-{number}\n</untrusted_worker_output>\n"
            + filler + f"SON-{number}")


def answer(template, **changes):
    record = dict(template)
    if "assessments" in template:
        record["assessments"] = {
            source: {"status": "no_findings", "criterion": "Independent evidence",
                     "observation": quote,
                     "reason": "The observation supports its stated scope."}
            for source, quote in template["evidence"].items()
        }
    else:
        record["rationale"] = "The excerpt supplies relevant independent evidence."
    return json.dumps({**record, **changes})


def evaluation_for_prompt(prompt):
    part = json.loads(_PART.search(prompt)[1])
    if "evidence" in part:
        part["evidence"] = {source: html.unescape(frame).strip()[:80] for source, frame in _FRAME.findall(prompt)}
        if "assessments" not in part:
            part["assessment"] = "no_findings"
    return part


def synthesis(prompt):
    ids = dict.fromkeys(re.findall(r"r[12]-\d+:SEG-1", prompt))
    return "\n".join(json.dumps({"id": key, "disposition": "accepted"}) for key in ids) or "Index received"


class RoundTwoTests(CouncilCommandCase):
    def simulate(self, reports, *, issue=None, fix=False, budget=_ROUND_CONTEXT_BYTES):
        council = Council(self.engine, self.repo)
        calls = []
        names = list(reports)
        for name in names[3:]:
            self.engine.registry.register(FakeAdapter(name, quota_snapshot=quota(name)))
        if len(names) > 3:
            self.engine.init_project(self.repo, allowed_providers=names)

        def delegate(*args, spec, **kwargs):
            prompt = self.engine._worker_prompt(spec.provider, spec)
            calls.append((spec.provider, spec.permission_scope, prompt))
            match = _PART.search(prompt)
            if spec.permission_scope == PermissionScope.WORKSPACE_WRITE:
                self.fail("Round 2 loss allowed a writer request")
            if match:
                part = evaluation_for_prompt(prompt)
                output = issue(spec.provider, part) if issue else answer(part)
            elif issue and "Reconsider your independent review" in prompt:
                output = issue(spec.provider, None)
            elif "Synthesize the indexed" in prompt:
                output = synthesis(prompt)
            else:
                output = reports[spec.provider]
            return {"task_id": str(len(calls)), "status": "succeeded", "final_message": output, "output": output}

        with (patch.object(council, "_eligible", side_effect=lambda names, **kw: (names, {})),
              patch.object(self.engine, "delegate_subtask", side_effect=delegate),
              patch("oksoko.council._ROUND_CONTEXT_BYTES", budget)):
            result = council.run("Compare the independent reviews.", members=names, rounds=2, fix=fix)
        return result, calls

    def test_nine_large_turkish_reviews_reconstruct_for_every_member(self):
        names = ["alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta", "iota"]
        reports = {name: report(i, 800) for i, name in enumerate(names, 1)}

        def dissent(provider, part):
            output = answer(part)
            if provider == "alpha" and part["part"].startswith("r1-2:0-"):
                output += '\n{"type":"DISSENT","sources":["r1-2"],"rationale":"The evidence supports a narrower conclusion."}'
            if provider == "beta" and part["part"].startswith("r1-1:0-"):
                output += '\n{"type":"CHANGED","sources":["r1-1"],"rationale":"The excerpt resolves the concern."}'
            return output

        result, calls = self.simulate(reports, issue=dissent)
        self.assertEqual(result["status"], "completed", result.get("reason"))
        self.assertTrue(result["round_2_complete"])
        manifest = result["round_2_transfer"]
        source_ids = list(result["round_1_snapshot"])
        self.assertEqual(len(source_ids), 9)
        self.assertTrue(all(row["bytes"] > _ROUND_CONTEXT_BYTES for row in manifest["sources"]))
        for member in result["round_members"]["2"]:
            actual = [p for name, _, p in calls if name == member["provider"] and _PART.search(p)]
            self.assertEqual(len(actual), len(manifest["parts"]))
            self.assertEqual(member["accessible_reports"], source_ids)
            self.assertEqual(member["evaluated_reports"], source_ids)
            rebuilt = {source: bytearray() for source in source_ids}
            for prompt, entry in zip(actual, manifest["parts"]):
                self.assertLessEqual(len(prompt.encode("utf-8")), _ROUND_CONTEXT_BYTES)
                binding, index = _INDEX.search(prompt).groups()
                self.assertEqual(binding, result["frozen_binding"])
                self.assertEqual(json.loads(index), manifest["sources"])
                receipt = json.loads(_PART.search(prompt)[1])
                self.assertEqual(receipt["part"], entry["id"])
                self.assertNotIn("sha256", receipt)
                self.assertEqual(list(receipt["evidence"]), entry["sources"])
                (source, frame), = _FRAME.findall(prompt)
                self.assertEqual(entry["sources"], [source])
                data = html.unescape(frame).encode("utf-8")
                self.assertEqual(len(rebuilt[source]), entry["start_byte"])
                rebuilt[source].extend(data)
                self.assertEqual(len(rebuilt[source]), entry["end_byte"])
                self.assertEqual(sha256(data).hexdigest(), entry["sha256"])
                row = member["round_2_parts"][entry["id"]]
                self.assertEqual((row["delivery"], row["evaluation"]), ("delivered", "evaluated"))
                self.assertEqual(row["prompt_bytes"], len(prompt.encode("utf-8")))
            for i, (index, original) in enumerate(zip(manifest["sources"], reports.values()), 1):
                body = bytes(rebuilt[index["id"]])
                self.assertEqual(body, original.encode("utf-8"))
                self.assertEqual(sha256(body).hexdigest(), index["sha256"])
                for position in ("BAŞ", "ORTA", "SON"):
                    self.assertIn(f"{position}-{i}".encode(), body)
        shown = Council(self.engine, self.repo).read(result["id"], show=True)
        self.assertIn('"type":"DISSENT"', shown["second_round_reports"][0]["report"])
        self.assertIn('"type":"CHANGED"', shown["second_round_reports"][1]["report"])

    def test_loss_and_repeated_receipts_keep_delivery_and_evaluation_separate(self):
        faults = {
            "alpha": lambda part: "No evaluation was returned.",
            "beta": lambda part: answer(part, sha256="0" * 64),
            "gamma": lambda part: answer(part) + "\n" + answer(part),
        }
        result, calls = self.simulate(
            {name: report(i, 30) for i, name in enumerate(faults, 1)},
            issue=lambda name, part: faults[name](part), fix=True, budget=4096,
        )
        self.assertEqual((result["status"], result["phase"], result["stop_code"]),
                         ("stopped", "round_2", "round_2_incomplete"))
        self.assertTrue(result["unresolved_loss"])
        self.assertFalse(result["round_2_complete"])
        self.assertFalse(result["deliverable_task_ids"])
        for member in result["round_members"]["2"][:2]:
            first, *rest = member["round_2_parts"].values()
            self.assertEqual((first["delivery"], first["evaluation"]), ("delivered", "missing"))
            self.assertTrue(all(p["delivery"] == "pending" for p in rest))
        self.assertEqual(result["round_members"]["2"][2]["status"], "reported")
        self.assertEqual(len([1 for _, _, p in calls if "Synthesize the indexed" in p]), 0)
        with (patch("oksoko.council._ROUND_CONTEXT_BYTES", 4096),
              patch.object(self.engine, "delegate_subtask", side_effect=AssertionError("unexpected resend"))):
            retried = Council(self.engine, self.repo).retry(result["id"])
        self.assertEqual(retried["retry_status"], "partial")
        self.assertEqual(retried["round_reports"]["2"], result["round_reports"]["2"])

    def test_incomplete_round_stops_before_chair_at_either_packet_size(self):
        reports = {name: report(i, 20) for i, name in enumerate(("alpha", "beta", "gamma"), 1)}

        def missing_review(name, part):
            if name == "gamma":
                return ""
            return answer(part) if part else "The frozen reports confirm my assessment."

        for budget in (_ROUND_CONTEXT_BYTES, 4096):
            with self.subTest(budget=budget):
                result, calls = self.simulate(reports, issue=missing_review, budget=budget)
                self.assertEqual(result["round_2_transfer"]["mode"],
                                 "single" if budget == _ROUND_CONTEXT_BYTES else "partitioned")
                self.assertEqual((result["status"], result.get("stop_code")),
                                 ("stopped", "round_2_incomplete"))
                self.assertEqual(len(result["round_reports"]["2"]), 2)
                self.assertFalse(result["round_2_complete"])
                self.assertFalse(result.get("findings_task_id"))
                self.assertFalse(any("Synthesize the indexed" in prompt for _, _, prompt in calls))

    def test_successful_exit_without_source_evidence_leaves_evaluation_missing(self):
        reports = {name: report(i, 20) for i, name in enumerate(("alpha", "beta"), 1)}

        def incomplete(name, part):
            if name == "alpha":
                return answer(part, evidence={}, rationale="I could not inspect the supplied evidence.")
            return answer(part)

        result, _ = self.simulate(reports, issue=incomplete, budget=4096)
        self.assertEqual(result.get("stop_code"), "round_2_incomplete")
        self.assertEqual([m["status"] for m in result["round_members"]["2"]], ["held", "reported"])
        self.assertEqual(len(result["round_reports"]["2"]), 1)

    def test_source_evaluation_rejects_invented_missing_and_conflicting_quotes(self):
        body = "Structured evidence in the frozen report."
        reports = [("r1-1", sha256(body.encode()).hexdigest(), body)]
        _, (packet,) = round_two_packets("Review", "f" * 64, reports, 4096, version=4)
        part = evaluation_for_prompt(packet.prompt)
        valid = answer(part)
        invalid = (
            answer(part, evidence={"r1-1": "A quote from a different report."}),
            answer(part, evidence={"r1-2": body}),
            answer(part, evidence={}),
            answer(part, assessment="unresolved"),
            answer(part, part="unexpected-packet"),
            valid + "\n" + answer(part, rationale="A conflicting evaluation."),
            valid + '\n{"type":"ROUND_2_EVALUATION",',
        )
        for response in invalid:
            with self.subTest(response=response):
                self.assertFalse(packet.evaluated(response))
        self.assertTrue(packet.evaluated(valid))
        self.assertTrue(packet.evaluated(valid + "\n" + valid))

    def test_source_evaluation_requires_quotes_unique_to_each_source(self):
        heading = "## Shared review heading"
        excerpts = ("Project authorization checks the registered owner.",
                    "The retry preserves a completed reviewer result.")
        bodies = [f"\n{heading}\n{excerpt}" for excerpt in excerpts]
        reports = [(f"r1-{i}", sha256(body.encode()).hexdigest(), body)
                   for i, body in enumerate(bodies, 1)]
        _, (packet,) = round_two_packets("Review", "f" * 64, reports, 4096, version=4)
        part = evaluation_for_prompt(packet.prompt)
        self.assertTrue(packet.evaluated(answer(part, evidence=dict(zip(packet.sources, excerpts)))))
        for invalid in (
            {"r1-1": heading, "r1-2": heading},
            {"r1-1": heading + "\n", "r1-2": excerpts[1]},
            {"r1-1": excerpts[0], "r1-2": "\n" + heading},
        ):
            with self.subTest(evidence=invalid):
                self.assertFalse(packet.evaluated(answer(part, evidence=invalid)))

    def test_source_evaluation_accepts_identical_and_contained_reports(self):
        excerpt = "Project authorization checks the registered owner."
        additional_evidence = "The retry preserves a completed reviewer result."
        for body in (excerpt, f"{excerpt}\n{additional_evidence}"):
            with self.subTest(identical=body == excerpt):
                reports = [(f"r1-{i}", sha256(text.encode()).hexdigest(), text)
                           for i, text in enumerate((excerpt, body), 1)]
                _, (packet,) = round_two_packets("Review", "f" * 64, reports, 4096, version=4)
                part = evaluation_for_prompt(packet.prompt)
                quote = excerpt if body == excerpt else additional_evidence
                self.assertTrue(packet.evaluated(answer(part, evidence={"r1-1": excerpt, "r1-2": quote})))
                if body != excerpt:
                    self.assertFalse(packet.evaluated(answer(part, evidence={"r1-1": excerpt, "r1-2": excerpt})))
                self.assertIn("a quote that does not occur in any other source", packet.prompt)

    def scripted_council(self):
        council = Council(self.engine, self.repo)
        for i, adapter in enumerate((self.alpha, self.beta), 1):
            def handle(request, count, source_number=i):
                if count == 1:
                    return FakeScriptStep(stdout=report(source_number, 30))
                if _PART.search(request.prompt):
                    return FakeScriptStep(stdout=answer(evaluation_for_prompt(request.prompt)))
                return FakeScriptStep(stdout=synthesis(request.prompt))

            adapter._dynamic_handler = handle
        self.enterContext(patch("oksoko.council._ROUND_CONTEXT_BYTES", 4096))
        return council

    def test_retry_recovers_verified_part_and_dispatches_only_pending_parts(self):
        council = self.scripted_council()
        ids = []
        stage = council._stage

        def interrupt_after_result(summary, session, member, prompt, save, cancel_event, scope=PermissionScope.READ_ONLY):
            result = stage(summary, session, member, prompt, save, cancel_event, scope)
            if summary["phase"] == "round_2" and member["provider"] == "alpha" and member["attempts"] == 2:
                raise KeyboardInterrupt
            return result

        with patch.object(council, "_stage", side_effect=interrupt_after_result), self.assertRaises(KeyboardInterrupt):
            council.run("Review", members=["alpha", "beta"], rounds=2, on_start=ids.append)
        saved = council.read(ids[0])
        alpha, beta = saved["round_members"]["2"]
        first, second, *_ = alpha["round_2_parts"].values()
        self.assertEqual(first["evaluation"], "evaluated")
        self.assertEqual(second["evaluation"], "pending")
        self.assertEqual(beta["status"], "planned")
        self.assertFalse(saved["round_2_complete"])

        recovered = council.retry(ids[0])
        self.assertEqual(recovered["retry_status"], "completed")
        self.assertTrue(recovered["round_2_complete"])
        parts = [row["id"] for row in recovered["round_2_transfer"]["parts"]]
        for adapter in (self.alpha, self.beta):
            sent = [json.loads(match[1])["part"] for call in adapter.calls if (match := _PART.search(call.prompt))]
            self.assertEqual(sent, parts)
        with patch.object(self.engine, "delegate_subtask", side_effect=AssertionError("unexpected resend")):
            repeated = council.retry(ids[0])
        self.assertEqual(repeated["retry_status"], "noop")
        self.assertEqual(repeated["round_reports"]["2"], recovered["round_reports"]["2"])

    def test_retry_rejects_changed_frozen_source_then_resumes_unlaunched_part(self):
        council = self.scripted_council()
        ids = []
        delegate = self.engine.delegate_subtask

        def interrupt_before_launch(*args, spec, **kwargs):
            if _PART.search(spec.description):
                raise KeyboardInterrupt
            return delegate(*args, spec=spec, **kwargs)

        with (patch("oksoko.council.SOURCE_EVALUATION_VERSION", 3),
              patch.object(self.engine, "delegate_subtask", side_effect=interrupt_before_launch),
              self.assertRaises(KeyboardInterrupt)):
            council.run("Review", members=["alpha", "beta"], rounds=2, on_start=ids.append)
        saved = council.read(ids[0])
        self.assertEqual(saved["round_2_transfer"]["version"], 3)
        directory = Path(saved["directory"])
        source = directory / saved["round_reports"]["1"][0]["file"]
        original = source.read_bytes()
        source.write_bytes(original + b"\nChanged evidence")
        with self.assertRaisesRegex(ValueError, "saved council report has changed"):
            council.retry(ids[0])
        self.assertEqual([len(adapter.calls) for adapter in (self.alpha, self.beta)], [1, 1])
        source.write_bytes(original)
        member = saved["round_members"]["2"][0]
        active = member["round_2_parts"][member["active_round_2_part"]]
        with patch.dict(active, {"dispatch": {"task_key": "fixture-mismatch"}}):
            council._save_summary(directory, saved)
            with self.assertRaisesRegex(ValueError, "Round 2 dispatch binding has changed"):
                council.retry(ids[0])
            self.assertEqual([len(adapter.calls) for adapter in (self.alpha, self.beta)], [1, 1])
        council._save_summary(directory, saved)
        recovered = council.retry(ids[0])
        self.assertTrue(recovered["round_2_complete"])
        self.assertEqual(recovered["round_2_transfer"], saved["round_2_transfer"])
        for member, adapter in zip(recovered["round_members"]["2"], (self.alpha, self.beta)):
            part_ids = [json.loads(match[1])["part"] for call in adapter.calls if (match := _PART.search(call.prompt))]
            self.assertEqual(part_ids, list(member["round_2_parts"]))

    def test_round_two_does_not_start_when_the_profile_of_a_round_one_reviewer_changed(self):
        council = self.scripted_council()
        self.gamma._dynamic_handler = self.beta._dynamic_handler
        names, ids, changed, delegate = ["alpha", "beta", "gamma"], [], set(), self.engine.delegate_subtask
        registration, eligible, prepare = Council._registration, Council._eligible, Council._prepare_round_two

        def registered(council, name):
            return "0" * 64 if name in changed else registration(council, name)

        def probed(council, *args, **options):
            self.assertFalse(changed, "no probe after the change")
            return eligible(council, *args, **options)

        self.enterContext(patch.object(Council, "_registration", registered))
        self.enterContext(patch.object(Council, "_eligible", probed))

        def interrupt_before_launch(*args, spec, **kwargs):
            if _PART.search(spec.description):
                raise KeyboardInterrupt
            return delegate(*args, spec=spec, **kwargs)

        with patch.object(self.engine, "delegate_subtask", side_effect=interrupt_before_launch), \
                self.assertRaises(KeyboardInterrupt):
            council.run("Review", members=names, rounds=2, on_start=ids.append)
        calls = lambda: [len(adapter.calls) for adapter in (self.alpha, self.beta, self.gamma)]
        self.assertEqual(calls(), [1, 1, 1])
        changed.add("alpha")
        refused = council.retry(ids[0])
        self.assertEqual(refused["stop_code"], "eligibility_denied")
        self.assertEqual({m["status"] for m in refused["round_members"]["2"]}, {"skipped"})
        self.assertIn("alpha. Start a new council", next(
            row["reason"] for row in refused["skipped"] if row["provider"] == "beta"))
        self.assertEqual(calls(), [1, 1, 1])
        changed.clear()
        self.assertTrue(council.retry(ids[0])["round_2_complete"])
        # The same check comes before the first Round 2 call of a new council.
        before = calls()

        def prepared(*args):
            changed.add("alpha")
            return prepare(*args)

        with patch.object(Council, "_prepare_round_two", prepared):
            stopped = council.run("Review", members=names, rounds=2)
        self.assertEqual((stopped["status"], stopped["stop_code"]), ("stopped", "eligibility_denied"))
        self.assertIn("alpha. Start a new council", stopped["reason"])
        self.assertEqual(calls(), [count + 1 for count in before])

    def test_a_profile_that_changes_during_round_two_stops_the_next_request(self):
        council = self.scripted_council()
        self.gamma._dynamic_handler = self.beta._dynamic_handler
        names, registration = ["alpha", "beta", "gamma"], Council._registration
        changed, delegate, authorize = set(), self.engine.delegate_subtask, self.engine._authorize_launch
        calls = lambda: [len(adapter.calls) for adapter in (self.alpha, self.beta, self.gamma)]
        self.enterContext(patch.object(
            Council, "_registration", lambda council, name: "0" * 64 if name in changed else registration(council, name)))

        def after_the_first_part(*args, spec, **kwargs):
            result = delegate(*args, spec=spec, **kwargs)
            if _PART.search(spec.description):
                changed.add("gamma")
            return result

        def at_the_launch(*args, **kwargs):
            if self.alpha.calls:
                changed.add("gamma")
            return authorize(*args, **kwargs)

        with patch.object(self.engine, "delegate_subtask", side_effect=after_the_first_part):
            run = council.run("Review", members=names, rounds=2)
        self.assertGreater(len(run["round_2_transfer"]["parts"]), 1)
        self.assertEqual(calls(), [2, 1, 1])
        self.assertFalse(run["round_2_complete"])
        self.assertIn("gamma. Start a new council", json.dumps(run["skipped"]))
        self.assertEqual(council.retry(run["id"])["stop_code"], "eligibility_denied")
        self.assertEqual(calls(), [2, 1, 1])
        changed.clear()
        for adapter in (self.alpha, self.beta, self.gamma):
            adapter.calls.clear()
        rounds = council._review_round

        def second_round(directory, summary, session, round_no, *args, **kwargs):
            if round_no == 2:
                self.enterContext(patch.object(self.engine, "_authorize_launch", side_effect=at_the_launch))
            return rounds(directory, summary, session, round_no, *args, **kwargs)

        with patch.object(council, "_review_round", side_effect=second_round):
            run = council.run("Review", members=names, rounds=2)
        self.assertIn("gamma. Start a new council", json.dumps(run["skipped"]))
        self.assertFalse(run["round_2_complete"])

    def test_launched_part_with_unknown_delivery_is_held_on_retry(self):
        council = self.scripted_council()
        handle = self.alpha._dynamic_handler

        def fail(request, count):
            if _PART.search(request.prompt):
                return FakeScriptStep(returncode=1, stderr="Fixture lost its worker response")
            return handle(request, count)

        self.alpha._dynamic_handler = fail
        result = council.run("Review", members=["alpha", "beta"], rounds=2, fix=True)
        self.assertEqual(result["stop_code"], "round_2_incomplete")
        alpha = result["round_members"]["2"][0]
        part = next(iter(alpha["round_2_parts"].values()))
        self.assertEqual((alpha["status"], part["delivery"], part["evaluation"]), ("held", "uncertain", "missing"))
        self.assertFalse(result["deliverable_task_ids"])
        with patch.object(self.engine, "delegate_subtask", side_effect=AssertionError("unexpected resend")):
            retried = council.retry(result["id"])
            with self.assertRaisesRegex(ValueError, "delivery is unverified"):
                council.retry(result["id"], retry_held="alpha")
        self.assertEqual(retried["retry_status"], "partial")
        self.assertEqual(council.read(result["id"])["round_members"]["2"][0], alpha)

    def test_eight_small_reports_share_packets_just_below_single_request_boundary(self):
        names = ("alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta")
        reports = {name: f"Independent evidence from {name}. ".ljust(7500, "x") for name in names}
        single, calls = self.simulate(reports)
        prompt = next(prompt for _, _, prompt in calls if _INDEX.search(prompt))
        sources = tuple(single["round_1_snapshot"])
        boundary = len(RoundTwoPacket("all", sources, prompt).retry_prompt(sources).encode("utf-8"))
        self.assertEqual(single["round_2_transfer"]["mode"], "single")

        result, calls = self.simulate(reports, budget=boundary - 1)
        parts = result["round_2_transfer"]["parts"]
        self.assertEqual(len(parts), 2)
        second_round = [(member, prompt) for member, _, prompt in calls if _PART.search(prompt)]
        self.assertEqual(len(second_round), 16)
        self.assertTrue(result["round_2_complete"])
        for name in names:
            prompts = [prompt for member, prompt in second_round if member == name]
            self.assertTrue(all(len(prompt.encode("utf-8")) < boundary for prompt in prompts))
            actual = [(source, html.unescape(frame)) for prompt in prompts for source, frame in _FRAME.findall(prompt)]
            self.assertEqual(actual, list(zip(result["round_1_snapshot"], reports.values())))
        self.assertEqual([source for part in parts for source in part["sources"]], result["round_1_snapshot"])
        self.assertEqual(result["round_2_transfer"]["version"], 8)
        by_source = dict(zip(result["round_1_snapshot"], reports.values()))
        for entry in parts:
            if len(entry["sources"]) == 1:
                continue
            self.assertEqual([span["source"] for span in entry["spans"]], entry["sources"])
            for span in entry["spans"]:
                data = by_source[span["source"]].encode("utf-8")
                self.assertEqual((span["start_byte"], span["end_byte"]), (0, len(data)))
                self.assertEqual(span["sha256"], sha256(data).hexdigest())

    def test_worker_envelope_is_counted_even_at_the_single_request_boundary(self):
        reports = {name: report(i, 12) for i, name in enumerate(("alpha", "beta"), 1)}
        result, calls = self.simulate(reports)
        self.assertTrue(result["round_2_complete"])
        self.assertEqual(len(result["round_2_transfer"]["parts"]), 1)
        prompt = next(prompt for _, _, prompt in calls if _PART.search(prompt))
        sources = tuple(result["round_1_snapshot"])
        boundary = len(RoundTwoPacket("all", sources, prompt).retry_prompt(sources).encode("utf-8"))
        self.assertIn('{"type":"DISSENT","sources":["r1-2"],"rationale":"reason"}', prompt)
        exact, _ = self.simulate(reports, budget=boundary)
        self.assertEqual(len(exact["round_2_transfer"]["parts"]), 1)
        below, calls = self.simulate(reports, budget=boundary - 1)
        self.assertGreater(len(below["round_2_transfer"]["parts"]), 1)
        self.assertTrue(all(len(p.encode()) <= boundary - 1 for _, _, p in calls if _PART.search(p)))
