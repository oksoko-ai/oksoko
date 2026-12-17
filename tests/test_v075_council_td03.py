"""Offline regression coverage for synthesis labels and operator decisions."""

import json
import unittest
from pathlib import Path
from uuid import uuid4

from oksoko.adapters.fake import FakeScriptStep
from oksoko.conversation import _private_directory
from oksoko.council import Council, _Coverage, _Packet, _digest, _extract, _save, council_outcome
from oksoko.platform import get_platform
from test_v068_council_command import CouncilCommandCase
from test_v070_council_findings import decision, finding


class SynthesisTargetTests(unittest.TestCase):
    def test_field_labels_and_source_targets_across_packets_and_retry(self):
        rows = [_extract(f"r1-{i}", finding("Finding", number=f"0{i}"))[0] for i in range(1, 6)]
        first, second, third, fourth, fifth = [row.id for row in rows]
        coverage = _Coverage(rows, [_Packet("", [first, second]), _Packet("", [third, fourth, fifth])])
        coverage.received.update((0, 1))
        coverage.record(0, "\n".join([decision(first, "merged", target="R2-F-07"),
                                      decision(second, "merged", target="R2-F-02")]))
        self.assertEqual(coverage.snapshot()["missing_findings"]["unresolved"], [first, second])
        coverage.record(1, "\n".join(["- **R2-F-07 · P2 · Retry accounting**", "## R2-F-02 | Coverage",
                                      decision(third, "merged", target="R2-F-08"), decision(fourth)]))
        self.assertEqual(coverage.missing(1), [fifth])
        coverage.record(1, "- **R2-F-08** · P2 · Source binding\n" + decision(fifth, "merged", target=fourth),
                        retry=True)
        snapshot = coverage.snapshot()
        self.assertEqual(snapshot["synthesis_targets"], ["R2-F-02", "R2-F-07", "R2-F-08"])
        self.assertFalse(snapshot["unresolved_loss"])
        self.assertEqual(snapshot["missing_findings"]["unresolved"], [])
        self.assertEqual([snapshot["finding_tracking"][key].get("target") for key in (first, second, third, fifth)],
                         ["R2-F-07", "R2-F-02", "R2-F-08", fourth])

    def test_undeclared_duplicate_and_malformed_labels_are_unknown(self):
        row, = _extract("r1-4", finding("Finding", number="06"))
        for target, declaration in (
            ("R2-F-99", "Mention R2-F-99 in prose.\n- **R2-F-07 · P2 · Other finding**"),
            ("R2-F-07", "## R2-F-07\n- **R2-F-07 · P2 · Duplicate**"),
            ("R2-F-07", "    - R2-F-07\n> - R2-F-07\n```md\n# R2-F-07\n```"),
            ("R2-F-07", "<!--\n# R2-F-07\n-->\n# R2-F-07extra"),
            ("R2-F-1234567", "# R2-F-1234567"),
        ):
            with self.subTest(target=target, declaration=declaration):
                coverage = _Coverage([row], [_Packet("", [row.id], index_only=True), _Packet("", [row.id])])
                coverage.received.update((0, 1))
                coverage.record(0, "## " + target)
                coverage.record(1, declaration + "\n" + decision(row.id, "merged", target=target))
                snapshot = coverage.snapshot()
                self.assertEqual(snapshot["missing_findings"]["unresolved"], [row.id])
                self.assertEqual(snapshot["finding_tracking"][row.id]["decision_issue"], "unknown_target")
                self.assertEqual(snapshot["finding_decision_history"][-1]["reason"], "unknown_target")

    def test_self_merge_and_cycle_stay_unresolved_with_declared_labels(self):
        rows = [_extract(f"r1-{i}", finding("Finding"))[0] for i in range(1, 4)]
        first, second, third = [row.id for row in rows]
        coverage = _Coverage(rows, [_Packet("", [first, second, third])])
        coverage.received.add(0)
        coverage.record(0, "\n".join(["# F-01", "## r2-F-2", decision(first, "merged", target=first),
                                      decision(second, "merged", target=third),
                                      decision(third, "merged", target=second)]))
        snapshot = coverage.snapshot()
        self.assertEqual(snapshot["synthesis_targets"], ["F-01", "r2-F-2"])
        self.assertEqual(snapshot["missing_findings"]["unresolved"], [first, second, third])
        self.assertEqual([row["decision_issue"] for row in snapshot["finding_tracking"].values()],
                         ["self_merge", "merge_cycle", "merge_cycle"])


class OperatorResolutionTests(CouncilCommandCase):
    def setUp(self):
        super().setUp()
        self.service = Council(self.engine, self.repo)

    def run_council(self, *lines):
        for adapter in (self.alpha, self.beta, self.gamma):
            adapter.enqueue(FakeScriptStep(stdout=finding(f"Finding from {adapter.name}")))
        self.alpha.enqueue(FakeScriptStep(stdout="\n".join(lines)))
        return self.service.run("Review", members=["alpha", "beta", "gamma"], chair="alpha")

    def saved_council(self, *lines, fix=False):
        council_id = uuid4().hex
        directory = self.service.state / council_id
        for parent in (self.service.state.parent, self.service.state, directory):
            _private_directory(parent)
        rows, members, reports = [], [], []
        for number, provider in enumerate(("alpha", "beta", "gamma"), 1):
            report = finding(f"Finding from {provider}")
            report_id, task_id = f"r1-{number}", f"task-{number}"
            filename = f"review-{number}.md"
            _save(directory / filename, report)
            rows.extend(_extract(provider, report))
            members.append(dict(provider=provider, status="reported", report_id=report_id))
            reports.append(dict(provider=provider, report_id=report_id, task_id=task_id,
                                file=filename, sha256=_digest(report)))
        synthesis = "\n".join(lines)
        coverage = _Coverage(rows, [_Packet("", [row.id for row in rows])])
        coverage.received.add(0)
        coverage.record(0, synthesis)
        _save(directory / "findings.md", synthesis)
        summary = dict(id=council_id, directory=str(directory), project_id=self.project.project_id,
                       fix=fix, status="stopped" if fix else "completed", phase="synthesis", chair="alpha",
                       writer=None, auditor=None, reviewers=reports, skipped=[], deliverable_task_ids=[],
                       round_members={"1": members}, round_reports={"1": reports},
                       findings_task_id="chair-task", findings_sha256=_digest(synthesis),
                       synthesis_status="incomplete", **coverage.snapshot())
        self.service._save_summary(directory, summary)
        return summary

    def test_saved_aliases_are_read_from_bound_synthesis(self):
        result = self.run_council(
            "- **R2-F-02 · P2 · Report coverage**", "### R2-F-07 | Retry", "## R2-F-08",
            decision("alpha:F-01", "merged", target="R2-F-02"),
            decision("beta:F-01", "merged", target="R2-F-07"),
            decision("gamma:F-01", "merged", target="R2-F-08"),
        )
        council_id = result["id"]
        self.assertFalse(result["unresolved_loss"])
        self.assertTrue(council_outcome(result)["complete"])
        self.assertTrue(self.council("show", council_id)["outcome"]["decisions_complete"])

        directory = Path(result["directory"])
        summary_path = directory / "summary.json"
        summary = json.loads(summary_path.read_text())
        summary["synthesis_targets"] = ["R2-F-99"]
        summary_path.write_text(json.dumps(summary))
        self.assertEqual(self.service.read(council_id)["synthesis_targets"], ["R2-F-02", "R2-F-07", "R2-F-08"])
        digest = summary.pop("findings_sha256")
        summary_path.write_text(json.dumps(summary))
        self.assertFalse(council_outcome(self.service.read(council_id))["decisions_complete"])
        summary["findings_sha256"] = digest
        summary["finding_tracking"]["alpha:F-01"]["target"] = "R2-F-99"
        summary_path.write_text(json.dumps(summary))
        self.assertEqual(self.service.unresolved_findings(council_id)["alpha:F-01"]["decision_issue"],
                         "unknown_target")
        with (directory / "findings.md").open("a", encoding="utf-8") as report:
            report.write("\n## R2-F-99")
        stale = self.service.read(council_id)
        self.assertEqual(stale["synthesis_status"], "stale")
        self.assertTrue(stale["unresolved_loss"])
        self.assertFalse(council_outcome(stale)["decisions_complete"])

    def test_accept_reject_and_merge_close_all_findings_with_append_only_audit(self):
        alpha, beta, gamma = ("alpha:F-01", "beta:F-01", "gamma:F-01")
        result = self.saved_council(*(decision(key, "unresolved") for key in (alpha, beta, gamma)))
        directory = Path(result["directory"])
        council_id = result["id"]
        original = {file.name: file.read_bytes() for file in directory.glob("*.md")}
        chair_history = result["finding_decision_history"]
        self.assertEqual(set(self.service.unresolved_findings(council_id)), {alpha, beta, gamma})
        self.assertFalse(council_outcome(result)["complete"])

        failed = self.council("resolve", council_id, beta, "--action", "reject", expected=1)
        self.assertIn("requires a rationale", failed["error"])
        accepted = self.council("resolve", council_id, alpha, "--action", "accept")
        self.assertEqual(accepted["finding_tracking"][alpha]["disposition"], "accepted")
        self.assertFalse(accepted["outcome"]["decisions_complete"])
        with self.assertRaisesRegex(ValueError, "Only unresolved"):
            self.service.resolve(council_id, alpha, "reject", rationale="Already closed")

        self.service.resolve(council_id, beta, "reject", rationale="api_key=synthetic-example\n" + "x" * 600)
        last = self.council("resolve", council_id, gamma, "--action", "merge", "--target", alpha)
        self.assertEqual(last["synthesis_status"], "valid")
        self.assertFalse(last["unresolved_loss"])
        self.assertTrue(last["outcome"]["complete"])
        self.assertEqual(self.council("status", council_id)["outcome"], last["outcome"])
        self.assertEqual(self.service.unresolved_findings(council_id), {})
        self.assertEqual(last["finding_decision_history"][:len(chair_history)], chair_history)
        records = last["operator_resolutions"]
        self.assertEqual(records, last["finding_decision_history"][len(chair_history):])
        self.assertEqual([entry["revision"] for entry in records], [1, 2, 3])
        self.assertTrue(all(entry["timestamp"].endswith("Z") and entry["actor"] == "operator"
                            and entry["old_disposition"] == "unresolved" for entry in records))
        self.assertIn("[REDACTED]", records[1]["rationale"])
        self.assertNotIn("synthetic-example", (directory / "summary.json").read_text())
        self.assertLessEqual(len(records[1]["rationale"]), 512)
        self.assertEqual(records[2]["target"], alpha)
        self.assertEqual({file.name: file.read_bytes() for file in directory.glob("*.md")}, original)
        self.assertEqual(last["round_reports"], result["round_reports"])

    def test_invalid_merge_targets_and_running_council_preserve_state(self):
        alpha, beta, gamma = ("alpha:F-01", "beta:F-01", "gamma:F-01")
        result = self.saved_council(decision(alpha, "unresolved"), decision(beta, "merged", target=alpha),
                                    decision(gamma, "rejected", rationale="Out of scope"))
        council_id = result["id"]
        directory = Path(result["directory"])
        summary_path = directory / "summary.json"
        before = summary_path.read_bytes()
        for bad_target, error in ((None, "requires a target"), ("R2-F-99", "requires a target"),
                                  (alpha, "itself"), (beta, "must resolve"), (gamma, "must resolve")):
            with self.subTest(target=bad_target), self.assertRaisesRegex(ValueError, error):
                self.service.resolve(council_id, alpha, "merge", target=bad_target)
        with get_platform().directory_lock(directory), self.assertRaisesRegex(ValueError, "already running"):
            self.service.resolve(council_id, alpha, "accept")
        self.assertEqual(summary_path.read_bytes(), before)
        summary = json.loads(before)
        for status in ("running", "active", "locked"):
            with self.subTest(status=status):
                summary["status"] = status
                summary_path.write_text(json.dumps(summary))
                with self.assertRaisesRegex(ValueError, "already running or active"):
                    self.service.resolve(council_id, alpha, "accept")
        summary["status"] = "completed"
        summary["round_2_complete"] = False
        summary["finding_tracking"][beta]["delivered"] = False
        summary_path.write_text(json.dumps(summary))
        closed = self.service.resolve(council_id, alpha, "accept")
        self.assertTrue(closed["unresolved_loss"])
        self.assertIn(beta, closed["missing_findings"]["not_delivered"])
        self.assertFalse(council_outcome(closed)["coverage_complete"])

    def test_resolution_rejects_missing_or_changed_source_report_without_saving(self):
        alpha, beta, gamma = ("alpha:F-01", "beta:F-01", "gamma:F-01")
        for damage in ("changed", "missing"):
            with self.subTest(damage=damage):
                council = self.saved_council(decision(alpha, "unresolved"), decision(beta), decision(gamma))
                directory = Path(council["directory"])
                summary = directory / "summary.json"
                before = summary.read_bytes()
                report = directory / "review-2.md"
                if damage == "changed":
                    report.write_text(finding("Changed source report"), encoding="utf-8")
                else:
                    report.unlink()
                with self.assertRaisesRegex(ValueError, f"report .*{damage}"):
                    self.service.resolve(council["id"], alpha, "accept")
                self.assertEqual(summary.read_bytes(), before)

    def test_closing_a_finding_preserves_unaddressed_findings_and_fix_audit_requirement(self):
        alpha, beta, gamma = ("alpha:F-01", "beta:F-01", "gamma:F-01")
        result = self.saved_council(decision(alpha, "unresolved"), decision(beta))
        council_id = result["id"]
        self.assertIn(gamma, result["missing_findings"]["unaddressed"])
        with self.assertRaisesRegex(ValueError, "Only unresolved"):
            self.service.resolve(council_id, gamma, "accept")
        closed = self.service.resolve(council_id, alpha, "accept")
        self.assertEqual(closed["missing_findings"]["unaddressed"], [gamma])
        self.assertTrue(closed["unresolved_loss"])
        self.assertFalse(council_outcome(closed)["decisions_complete"])

        result = self.saved_council(decision(alpha, "unresolved"), decision(beta), decision(gamma), fix=True)
        closed = self.service.resolve(result["id"], alpha, "accept")
        self.assertEqual(closed["synthesis_status"], "valid")
        self.assertTrue(council_outcome(closed)["decisions_complete"])
        self.assertFalse(council_outcome(closed)["audit_complete"])
        self.assertFalse(council_outcome(closed)["complete"])
        self.assertEqual(closed["deliverable_task_ids"], [])
