"""Regression coverage for Codex and Council review markers."""

import json
from unittest import TestCase

from oksoko.adapters.codex import CodexAdapter
from oksoko.core import _council_worker_output
from test_v0712_council_assessment import FINDING, NO_FINDING, packet, response
from test_v072_codex_evidence import _proc


class CodexFinalReviewTests(TestCase):
    def test_unusable_final_message_supersedes_draft_until_a_valid_final_arrives(self):
        adapter = CodexAdapter()
        draft = {"type": "agent_message", "id": "draft", "text": "The draft finding."}
        answer = {"type": "agent_message", "id": "answer", "text": "The verified final finding."}
        done = {"type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 2}}
        for fields in ({}, {"text": None}, {"text": 42}, {"text": []}, {"text": ""}, {"text": " \t\u2003"}):
            bad = {"type": "agent_message", "id": "unusable", **fields}
            for items, expected in (((draft, bad), ""), ((draft, bad, answer), answer["text"])):
                lines = [json.dumps({"type": "item.completed", "item": item}) for item in items]
                lines.append(json.dumps(done))
                observer = adapter.stdout_observer()
                for line in lines:
                    observer.feed(line)
                for streamed in (False, True):
                    with self.subTest(fields=fields, expected=expected, streamed=streamed):
                        result = adapter.parse_output(_proc(
                            "\n".join(lines), stdout_validation=observer.result() if streamed else None,
                            stdout_json=observer.output_summary(4096) if streamed else None,
                        ))
                        self.assertTrue(result.ok)
                        self.assertEqual(result.raw_metadata.get("final_message", ""), expected)
                        self.assertEqual(bool(result.raw_metadata.get("missing_final_message")), not expected)
                        self.assertEqual(_council_worker_output(result), expected)
                        self.assertTrue(result.output_text.startswith(draft["text"]))

    def test_malformed_and_valid_post_terminal_messages_cannot_change_the_final(self):
        adapter = CodexAdapter()
        for first, expected in ((None, ""), ("Verified finding.", "Verified finding.")):
            with self.subTest(first=first):
                events = [
                    {"type": "item.completed", "item": {"type": "agent_message", "text": first}},
                    {"type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 2}},
                    {"type": "item.completed", "item": {"type": "agent_message"}},
                ]
                observer = adapter.stdout_observer()
                for event in events:
                    observer.feed(json.dumps(event))
                self.assertTrue(observer.output_summary(4096).metadata["post_terminal_message"])

                events.append({"type": "item.completed", "item": {"type": "agent_message", "text": "Late draft."}})
                result = adapter.parse_output(_proc("\n".join(map(json.dumps, events))))
                self.assertTrue(result.ok)
                self.assertEqual(result.output_text, expected)
                self.assertEqual(_council_worker_output(result), expected)


class ReconciledReviewMarkerTests(TestCase):
    def test_reconciliation_keeps_report_lines_and_replaces_prior_evaluations(self):
        current = packet()
        complete = response(current, assessments={"r1-1": NO_FINDING, "r1-2": FINDING})
        settled = {source: value for source, (_, value) in current.source_results(complete).items()}
        marker = '{"type":"ROUND_2_EVALUATION"}'
        report_lines = [
            f"DISSENT r1-1: The draft cites `{marker}` as evidence.",
            f"F-01 | parser.py:12 | high | Rejecting `{marker}` drops a citation. | review evidence",
            f"[Finding evidence] The source contains `{marker}`.",
            f'"type" is preserved in the example `{marker}`.',
            json.dumps({"type": "DISSENT", "sources": ["r1-2"], "rationale": f"The source quotes {marker}."}),
        ]
        invalid = [
            '  {"type": "ROUND_2_EVALUATION", "part": "unfinished"',
            '{"type":"ROUND_2_EVALUATION","type":"DISSENT"}',
            '{"type":"other","evidence":{"type":"ROUND_2_EVALUATION"}}',
            r'{"type":"ROUND_2_EVALUATIO\u004e","part":"all"}',
            '  "type": "ROUND_2_EVALUATION",',
        ]
        for line in invalid:
            with self.subTest(line=line):
                self.assertFalse(current.evaluated(line))

        early = "\n".join([*invalid, *report_lines])
        partial = response(current, assessments={"r1-1": NO_FINDING})
        reconciled = current.reconciled_response([partial, early, complete], settled).splitlines()
        self.assertEqual(json.loads(reconciled[0]), json.loads(complete))
        self.assertEqual(reconciled[1:], ["", *report_lines])
