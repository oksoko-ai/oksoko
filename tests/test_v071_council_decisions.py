"""Regression tests for round-two and synthesis decision accounting."""

import unittest

from oksoko.adapters.fake import FakeScriptStep
from oksoko.council import Council, _Coverage, _Packet, _extract
from oksoko.models import PermissionScope
from test_v068_council_command import CouncilCommandCase, round_two_evaluation
from test_v070_council_findings import decision, finding


class CoverageTests(unittest.TestCase):
    def coverage(self, rows, *packet_ids):
        coverage = _Coverage(rows, [_Packet("", ids) for ids in packet_ids])
        coverage.received.update(range(len(packet_ids)))
        return coverage

    def test_conflict_survives_82_decision_lines_for_60_ids(self):
        first = "r1-3:F-01"
        target = "r1-2:F-05"
        rows = _extract("r1-3", finding("Duplicate")) + _extract(
            "r1-2", "\n".join(finding("Finding", number=f"{i:02}").strip() for i in range(1, 60))
        )
        coverage = self.coverage(rows, [row.id for row in rows])
        merge = decision(first, "merged", target=target)
        bad_merge = decision(first, "merged", target="UX-F-02")
        lines = [merge, *(decision(row.id) for row in rows[1:]), bad_merge, *([merge] * 21)]
        coverage.record(0, "\n".join(lines))
        snapshot = coverage.snapshot()
        self.assertEqual(len(snapshot["finding_decision_history"]), 82)
        self.assertEqual(len(snapshot["finding_tracking"]), 60)
        self.assertEqual(snapshot["missing_findings"]["unresolved"], [first])
        self.assertEqual(snapshot["finding_tracking"][first]["decision_issue"], "conflicting_decisions")
        claims = [entry for entry in snapshot["finding_decision_history"] if entry["id"] == first]
        self.assertEqual([entry["target"] for entry in claims[:2]], [target, "UX-F-02"])
        self.assertEqual(claims[1]["reason"], "unknown_target")
        coverage.record(0, merge, retry=True)
        self.assertTrue(coverage.snapshot()["unresolved_loss"])

    def test_source_and_duplicate_fields_are_audited(self):
        rows = [_extract(name, finding("Finding"))[0] for name in ("r1-1", "r1-2", "r1-3")]
        one, two, three = [row.id for row in rows]
        coverage = self.coverage(rows, [one, two, three])
        coverage.record(0, "\n".join([
            decision(one, source="r1-2"),
            f'{{"id":"{two}","id":"{three}","disposition":"accepted"}}',
            decision(two), decision(three),
        ]))
        result = coverage.snapshot()
        self.assertEqual(result["missing_findings"]["unresolved"], [one, two, three])
        mismatch, duplicate, *_ = result["finding_decision_history"]
        self.assertEqual((mismatch["source"], mismatch["claimed_source"], mismatch["reason"]),
                         ("r1-1", "r1-2", "source_mismatch"))
        self.assertEqual(duplicate["ids"], [two, three])
        self.assertEqual(duplicate["reason"], "duplicate_fields")

    def test_merge_graph_and_conflict_across_packets(self):
        rows = [_extract(f"r1-{i}", finding("Finding"))[0] for i in range(1, 9)]
        a, b, c, d, e, f, g, h = [row.id for row in rows]
        coverage = self.coverage(rows, [a, b, c, d, e, f, g, h], [f])
        coverage.record(0, "\n".join([
            decision(a, "merged", target=b), decision(b, "merged", target=a), decision(c, "merged", target=a),
            decision(d, "merged", target=e), decision(e), decision(f, "merged", target=e),
            decision(g, "merged", target=f), decision(h, "merged", target=d),
        ]))
        coverage.record(1, decision(f, "merged", target=d))
        result = coverage.snapshot()
        tracking = result["finding_tracking"]
        self.assertEqual(result["missing_findings"]["unresolved"], [a, b, c, f, g])
        self.assertTrue(all(tracking[key]["decision_issue"] == "merge_cycle" for key in (a, b, c)))
        self.assertEqual(tracking[f]["decision_issue"], "conflicting_packets")
        self.assertEqual(tracking[g]["decision_issue"], "merge_target_unresolved")
        self.assertEqual([tracking[key]["disposition"] for key in (d, e, h)], ["merged", "accepted", "merged"])

    def test_plain_prose_and_index_acknowledgment_do_not_decide(self):
        row, = _extract("r1-1", finding("Finding"))
        coverage = _Coverage([row], [_Packet("", [row.id], index_only=True), _Packet("", [row.id])])
        coverage.received.update((0, 1))
        coverage.record(0, decision(row.id))
        coverage.record(1, f"Accepted {row.id} after review.")
        self.assertEqual(coverage.snapshot()["missing_findings"]["unaddressed"], [row.id])


class CouncilDecisionTests(CouncilCommandCase):
    def test_round_two_records_each_explicit_line_and_keeps_legacy_fields(self):
        council = Council(self.engine, self.repo)
        self.alpha.enqueue(FakeScriptStep(stdout="First report"))
        self.beta.enqueue(FakeScriptStep(stdout="Second report"))
        evaluation = round_two_evaluation("First report", "Second report")
        self.alpha.enqueue(FakeScriptStep(stdout="\n".join([
            '{"type":"DISSENT","sources":["r1-2","r1-1"],"rationale":"Independent evidence"}',
            "CHANGED r1-1 (F-04), r1-2: I agree with both findings.",
            "**DISSENT r1-2:** The guard misses a case.",
            "CHANGED r1-1 and r1-99: This claim mixes valid and invented sources.",
            '{"type":"CHANGED","sources":["r1-1"],"rationale":" "}',
            '{"type":"DISSENT","sources":["r1-2"]',
            "In prose I DISSENT r1-1: it was incomplete.",
            evaluation,
        ])))
        self.beta.enqueue(FakeScriptStep(stdout=evaluation))
        self.alpha.enqueue(FakeScriptStep(stdout="Reviewed both rounds."))
        result = council.run("Review", members=["alpha", "beta"], chair="alpha", rounds=2)
        saved = council.read(result["id"])
        self.assertEqual(saved["status"], "completed")
        self.assertEqual([item["line"] for item in saved["decisions"]], [1, 2, 3])
        self.assertEqual([item["type"] for item in saved["decisions"]], ["dissent", "changed", "dissent"])
        self.assertEqual([item["sources"] for item in saved["decisions"]],
                         [["r1-2", "r1-1"], ["r1-1", "r1-2"], ["r1-2"]])
        self.assertEqual(saved["decisions"][2]["source"], "r1-2")
        self.assertEqual(saved["decisions"][2]["detail"], "The guard misses a case.")
        self.assertEqual([(item["line"], item["reason"]) for item in saved["decision_reviews"]],
                         [(4, "unknown_source"), (5, "missing_rationale"), (6, "malformed_json")])

    def test_retry_requests_only_omissions_and_conflict_stops_writer(self):
        council = Council(self.engine, self.repo)
        for adapter in (self.alpha, self.beta, self.gamma):
            adapter.enqueue(FakeScriptStep(stdout=finding(f"Finding from {adapter.name}")))
        alpha, beta, gamma = (f"{name}:F-01" for name in ("alpha", "beta", "gamma"))
        self.alpha.enqueue(FakeScriptStep(stdout="\n".join([
            decision(alpha, "merged", target=beta), decision(alpha, "merged", target="UX-F-02"), decision(beta),
        ])))
        self.alpha.enqueue(FakeScriptStep(stdout=decision(gamma) + "\n" + decision(alpha, "merged", target=beta)))
        result = council.run("Review", members=["alpha", "beta", "gamma"], chair="alpha", fix=True)
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(result["synthesis_status"], "incomplete")
        self.assertEqual(result["missing_findings"], {"not_delivered": [], "unaddressed": [], "unresolved": [alpha]})
        retry, = [call for call in result["synthesis_calls"] if call["retry"]]
        self.assertEqual(retry["requested_ids"], [gamma])
        self.assertIn(gamma, self.alpha.calls[-1].prompt)
        self.assertNotIn(alpha, self.alpha.calls[-1].prompt)
        self.assertNotIn(beta, self.alpha.calls[-1].prompt)
        self.assertEqual(result["finding_decision_history"][-1]["reason"], "unexpected_id")
        self.assertEqual(result["deliverable_task_ids"], [])
        self.assertFalse(any(call.permission_scope == PermissionScope.WORKSPACE_WRITE
                             for adapter in (self.alpha, self.beta, self.gamma) for call in adapter.calls))
