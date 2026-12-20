"""Offline regressions for Council retry evidence and Codex turn boundaries."""

import json
import unittest
from hashlib import sha256
from unittest.mock import patch

from oksoko.adapters.codex import CodexAdapter, CodexTurnEvidence
from oksoko.council import Council
from oksoko.council_round2 import round_two_packets
from oksoko.council_sources import source_review
from oksoko.runner import ProcessProgress, ProcessResult


def packet(reports, version=7):
    frozen = [(key, sha256(body.encode()).hexdigest(), body) for key, body in reports.items()]
    _, (result,) = round_two_packets("Review the reports.", "a" * 64, frozen, 65536, version=version)
    return result


def evaluation(packet, evidence, assessments):
    return json.dumps({"type": "ROUND_2_EVALUATION", "part": packet.id,
                       "evidence": evidence, "assessments": assessments})


def no_findings(observation):
    return {"status": "no_findings", "criterion": "Expected content",
            "observation": observation, "reason": "The extent matches the expected fixture."}


class RoundTwoEvidenceGuardTests(unittest.TestCase):
    def test_retry_quote_without_assessment_cannot_hide_contradictory_evidence(self):
        reports = {"r1-1": "The panel shows three buttons.", "r1-2": "The setup has two phases."}
        first_assessment = no_findings("three buttons")
        second_assessment = no_findings("two phases")
        for version, extra, expected in (
            (7, {}, "evaluated"),
            (7, {"r1-1": reports["r1-1"]}, "evaluated"),
            (7, {"r1-1": reports["r1-2"]}, "conflict"),
            (7, {"r1-1": None}, "conflict"),
            (6, {"r1-1": reports["r1-2"]}, "evaluated"),
        ):
            with self.subTest(version=version, extra=extra):
                current = packet(reports, version)
                first = evaluation(current, {"r1-1": reports["r1-1"]}, {
                    "r1-1": first_assessment,
                    "r1-2": {"status": "unresolved", "missing": "Expected phase count."},
                })
                retry = evaluation(current, {"r1-2": reports["r1-2"], **extra}, {"r1-2": second_assessment})
                part = {"revision": 1, "task_id": "retry", "retry_targets": ["r1-2"],
                        "previous_revisions": [{"revision": 0, "task_id": "first"}]}
                council = object.__new__(Council)
                with patch.object(council, "_round_two_revision_response", side_effect=(first, retry)):
                    states, origins, settled, _ = council._reconcile_round_two_revisions(
                        None, {}, {}, current, part)
                self.assertEqual(states, {"r1-1": expected, "r1-2": "evaluated"})
                self.assertEqual(origins, {"r1-1": 0, "r1-2": 1})
                self.assertEqual(settled["r1-1"], (first_assessment, reports["r1-1"]))

    def test_blank_observation_still_requires_a_v7_whitespace_only_extent(self):
        quote = " " * 20
        for current in (packet({"r1-1": quote}, version=6), packet({"r1-1": quote + "Result"})):
            with self.subTest(version=current.version):
                reply = evaluation(current, {"r1-1": quote}, {"r1-1": no_findings(quote)})
                self.assertEqual(current.source_assessments(reply), {"r1-1": "invalid"})


class CodexEvidenceGuardTests(unittest.TestCase):
    def test_source_review_message_must_precede_turn_completion(self):
        path = "docs/example.txt"
        body = "fixture row\n"
        review = json.dumps({"type": "SOURCE_REVIEW", "path": path, "observation": "The row is present."})
        read = {"type": "item.completed", "item": {
            "id": "read", "type": "command_execution", "command": f"cat -- {path}",
            "status": "completed", "exit_code": 0, "aggregated_output": body,
        }}
        report = {"type": "item.completed", "item": {"id": "review", "type": "agent_message", "text": review}}
        note = {"type": "item.completed", "item": {
            "id": "note", "type": "agent_message", "text": "Reviewed the fixture.",
        }}
        done = {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}
        trailer = {"type": "response.completed"}
        binding = dict(project="project", commit="commit", task="task", attempt="attempt")
        context = dict(project_id="project", base_commit="commit", task_id="task",
                       attempt_id="attempt", scope="read_only")
        for events, expected in (
            ((read, done, report), ""),
            ((read, note, done, report), "Reviewed the fixture."),
            ((read, report, done, trailer), review),
            ((read, report, done, note), review),
        ):
            with self.subTest(events=[event.get("item", {}).get("id", event["type"]) for event in events]):
                lines = [json.dumps(event) for event in events]
                observer = CodexTurnEvidence()
                progress = [observer.feed(line) for line in lines]
                self.assertEqual(progress[events.index(done)], ProcessProgress.TURN_COMPLETED)
                self.assertTrue(all(item is None for item in progress[events.index(done) + 1:]))
                self.assertEqual(observer.result(), (True, None))
                summary = observer.output_summary(4096)
                self.assertEqual(summary.text, expected)
                self.assertEqual(summary.metadata.get("final_message", ""), expected)
                for streamed in (False, True):
                    with self.subTest(streamed=streamed):
                        proc = ProcessResult(
                            returncode=0, stdout="\n".join(lines), stderr="", timed_out=False,
                            canceled=False, duration_seconds=0, pid=123,
                            stdout_validation=observer.result() if streamed else None,
                            stdout_json=summary if streamed else None,
                        )
                        result = CodexAdapter().parse_output(proc)
                        self.assertTrue(result.ok)
                        self.assertEqual(result.output_text, expected)
                        proof = result.raw_metadata["source_reads"]
                        self.assertEqual(len(proof), 1)
                        coverage = source_review({path: sha256(body.encode()).hexdigest()}, result.output_text,
                                                 proof, context, **binding)
                        self.assertEqual(coverage["status"], "verified" if expected == review else "unverified")
