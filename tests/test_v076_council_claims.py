"""Offline coverage for TD-03 child claims and one-shot member clarification."""

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import oksoko.council as council_module
from oksoko.adapters.fake import FakeScriptStep
from oksoko.cli import main
from oksoko.core import OksokoEngine, SubtaskSpec
from oksoko.council import Council, council_outcome
from oksoko.council_claims import build_children, digest, parse_spans, split_issues
from oksoko.models import PermissionScope, TaskStatus
from oksoko.security import redact_secrets
from test_v068_council_command import CouncilCommandCase
from test_v070_council_findings import decision, finding

PARENT = "alpha:F-01"
REPORT = ("F-01 | solution.txt:1 | high | Input and retry problems | review evidence\n"
          "Claim A: the input check accepts empty values.\n"
          "Claim B: the retry loop has no upper bound.\n")


def halves(text):
    middle = text.index("Claim B")
    return [(0, middle), (middle, len(text.rstrip()))]


class ClaimHelperTests(unittest.TestCase):
    def tracking(self, text=REPORT):
        return {PARENT: dict(source="alpha", span=[0, len(text)], unstructured=False, delivered=True,
                             packets=[1], disposition="unresolved", decision_issue="explicitly_unresolved",
                             location="solution.txt:1", severity="high", description="Input and retry problems",
                             evidence="review evidence")}

    def test_span_parsing_is_strict_and_sorted(self):
        self.assertEqual(parse_spans(["10:20", "0:10"]), [(0, 10), (10, 20)])
        self.assertEqual(parse_spans([[0, 4], (4, 9)]), [(0, 4), (4, 9)])
        for bad in ([], ["0:10"], ["0-10", "10:20"], ["-1:3", "3:4"], [[0, True], [1, 2]], ["0:1"] * 17):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_spans(bad)

    def test_children_partition_the_exact_parent_span(self):
        tracking = self.tracking()
        children = build_children(tracking, PARENT, halves(REPORT), REPORT, dissent=[{"index": 0}])
        self.assertEqual(list(children), [PARENT + "#C1", PARENT + "#C2"])
        for (start, end), child in zip(halves(REPORT), children.values()):
            self.assertEqual(child["span"], [start, end])
            self.assertEqual(child["excerpt_sha256"], digest(REPORT[start:end]))
            self.assertEqual((child["parent"], child["split_root"], child["packets"]), (PARENT, PARENT, [1]))
            self.assertEqual(child["disposition"], "unresolved")
            self.assertEqual(child["dissent"], [{"index": 0}])
        self.assertTrue(children[PARENT + "#C2"]["description"].startswith("Claim B"))
        middle = REPORT.index("Claim B")
        for spans, error in (
            ([(0, middle - 10), (middle, len(REPORT))], "uncovered"),
            ([(0, middle), (middle, middle + 10)], "uncovered"),
            ([(0, middle + 1), (middle, len(REPORT))], "overlaps"),
            ([(0, middle), (middle, len(REPORT) + 5)], "outside"),
            ([(0, middle), (len(REPORT) - 1, len(REPORT))], "uncovered"),
        ):
            with self.subTest(spans=spans), self.assertRaisesRegex(ValueError, error):
                build_children(tracking, PARENT, spans, REPORT)
        padded = REPORT[:middle] + "   \n" + REPORT[middle:]
        tracking = self.tracking(padded)
        self.assertEqual(len(build_children(tracking, PARENT, [(0, middle), (middle + 4, len(padded))], padded)), 2)
        with self.assertRaisesRegex(ValueError, "whitespace"):
            build_children(tracking, PARENT, [(0, middle), (middle, middle + 4)], padded)

    def test_lineage_validation_detects_orphans_cycles_and_drift(self):
        tracking = self.tracking()
        tracking.update(build_children(tracking, PARENT, halves(REPORT), REPORT))
        first, second = PARENT + "#C1", PARENT + "#C2"
        tracking[PARENT].update(disposition="split", children=[first, second])
        self.assertEqual(split_issues(tracking), {})
        for damage, expected in (
            (lambda t: t[PARENT].update(children=[first]), {PARENT: "split_children_missing",
                                                            second: "split_parent_mismatch"}),
            (lambda t: t.pop(PARENT), {first: "split_parent_missing", second: "split_parent_missing"}),
            (lambda t: (t[first].update(parent=second), t[second].update(parent=first)),
             {first: "split_cycle", second: "split_cycle", PARENT: "split_children_missing"}),
            (lambda t: t[second].update(span=[0, len(REPORT) + 9]), {second: "split_span_invalid",
                                                                     PARENT: "split_span_invalid"}),
            (lambda t: t[first].update(span=[0, len(REPORT)]), {PARENT: "split_span_invalid"}),
            (lambda t: t[first].pop("excerpt_sha256"), {first: "split_span_invalid"}),
        ):
            with self.subTest(expected=expected):
                damaged = json.loads(json.dumps(tracking))
                damage(damaged)
                self.assertEqual(split_issues(damaged), expected)


class ClaimCouncilTests(CouncilCommandCase):
    def setUp(self):
        super().setUp()
        self.service = Council(self.engine, self.repo)

    def run_council(self, report=REPORT):
        self.alpha.enqueue(FakeScriptStep(stdout=report))
        for adapter in (self.beta, self.gamma):
            adapter.enqueue(FakeScriptStep(stdout=finding(f"Finding from {adapter.name}")))
        self.alpha.enqueue(FakeScriptStep(stdout="\n".join([
            "# Synthesis", decision(PARENT, "unresolved"), decision("beta:F-01"), decision("gamma:F-01"),
        ])))
        result = self.service.run("Review", members=["alpha", "beta", "gamma"], chair="alpha")
        self.assertEqual(result["finding_tracking"][PARENT]["disposition"], "unresolved")
        self.directory = Path(result["directory"])
        self.text = (self.directory / "review-1.md").read_text(encoding="utf-8")
        return result

    def files(self):
        return {file.name: file.read_bytes() for file in self.directory.glob("*.md")}

    def calls(self):
        return [len(adapter.calls) for adapter in (self.alpha, self.beta, self.gamma)]

    def spans(self):
        return [f"{start}:{end}" for start, end in halves(self.text)]

    def edit_summary(self, council_id, **updates):
        summary = self.service.read(council_id)
        summary.update(updates)
        self.service._save_summary(self.directory, summary)
        return summary

    def test_split_children_resolve_independently_and_preserve_original_evidence(self):
        result = self.run_council()
        cid = result["id"]
        original, parent = self.files(), result["finding_tracking"][PARENT]
        first, second = PARENT + "#C1", PARENT + "#C2"
        split = self.council("split", cid, PARENT, *[f"--span={span}" for span in reversed(self.spans())],
                             "--rationale", "Two independent claims")
        tracking = split["finding_tracking"]
        self.assertEqual(list(tracking)[:3], [PARENT, first, second])
        self.assertEqual(tracking[PARENT]["disposition"], "split")
        self.assertEqual(tracking[PARENT]["children"], [first, second])
        self.assertEqual({key: tracking[PARENT][key] for key in ("span", "packets", "source", "delivered")},
                         {key: parent[key] for key in ("span", "packets", "source", "delivered")})
        for child, (start, end) in zip((first, second), halves(self.text)):
            self.assertEqual(tracking[child]["span"], [start, end])
            self.assertEqual(tracking[child]["excerpt_sha256"], digest(self.text[start:end]))
            self.assertEqual(tracking[child]["packets"], parent["packets"])
        record = split["operator_resolutions"][-1]
        self.assertEqual((record["action"], record["children"], record["old_decision_issue"]),
                         ("split", [first, second], "explicitly_unresolved"))
        self.assertEqual(split["missing_findings"]["unresolved"], [first, second])
        self.assertFalse(split["outcome"]["decisions_complete"])
        self.assertEqual(self.files(), original)
        self.assertEqual(split["finding_decision_history"][:len(result["finding_decision_history"])],
                         result["finding_decision_history"])

        # The same request after a restart is a no-op; a different split of a split parent is refused.
        again = self.council("split", cid, PARENT, *[f"--span={span}" for span in self.spans()])
        self.assertEqual(again["operator_resolutions"], split["operator_resolutions"])
        with self.assertRaisesRegex(ValueError, "Only unresolved findings can be split"):
            self.service.split(cid, PARENT, ["0:5", f"5:{len(self.text)}"])
        with self.assertRaisesRegex(ValueError, "Only unresolved findings can be closed"):
            self.service.resolve(cid, PARENT, "accept")

        partial = self.council("resolve", cid, first, "--action", "accept")
        self.assertEqual(partial["finding_tracking"][first]["disposition"], "accepted")
        self.assertEqual(partial["finding_tracking"][second]["disposition"], "unresolved")
        self.assertEqual(partial["missing_findings"]["unresolved"], [second])
        self.assertFalse(partial["outcome"]["complete"])
        self.assertEqual(partial["operator_resolutions"][-1]["parent"], PARENT)
        done = self.council("resolve", cid, second, "--action", "reject", "--rationale", "Bounded elsewhere")
        self.assertTrue(done["outcome"]["complete"])
        self.assertEqual(done["synthesis_status"], "valid")
        self.assertEqual([row["revision"] for row in done["operator_resolutions"]], [1, 2, 3])
        restarted = Council(OksokoEngine(paths=self.engine.paths, registry=self.engine.registry), self.repo)
        self.assertTrue(council_outcome(restarted.read(cid))["complete"])
        self.assertEqual(self.files(), original)

    def test_nested_split_and_lineage_merge_cycles_are_rejected(self):
        cid = self.run_council()["id"]
        first, second = PARENT + "#C1", PARENT + "#C2"
        self.service.split(cid, PARENT, self.spans())
        start, end = halves(self.text)[0]
        cut = self.text.index("Claim A")
        nested = self.service.split(cid, first, [(start, cut), (cut, end)])
        grandchild = first + "#C1"
        self.assertEqual(nested["finding_tracking"][grandchild]["split_root"], PARENT)
        for target, error in ((PARENT, "own split lineage"), (first, "own split lineage"),
                              (second, "must resolve")):
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, error):
                self.service.resolve(cid, grandchild, "merge", target=target)
        with self.assertRaisesRegex(ValueError, "Only unresolved findings can be closed"):
            self.service.resolve(cid, first, "merge", target=second)
        with self.assertRaisesRegex(ValueError, "own split lineage"):
            self.service.resolve(cid, second, "merge", target=PARENT)
        with self.assertRaisesRegex(ValueError, "own split lineage"):
            self.service.resolve(cid, first + "#C2", "merge", target=first)
        self.service.resolve(cid, second, "accept")
        merged = self.service.resolve(cid, grandchild, "merge", target=second)
        self.assertEqual(merged["finding_tracking"][grandchild]["target"], second)
        self.assertEqual(split_issues(merged["finding_tracking"]), {})

        summary = self.service.read(cid)
        tracking = summary["finding_tracking"]
        tracking[first]["parent"], tracking[second]["parent"] = second, first
        self.service._save_summary(self.directory, summary)
        damaged = self.service.read(cid)
        self.assertIn(first, damaged["split_issues"])
        self.assertTrue(damaged["unresolved_loss"])
        self.assertFalse(council_outcome(damaged)["decisions_complete"])
        before = (self.directory / "summary.json").read_bytes()
        for action in (lambda: self.service.resolve(cid, first + "#C2", "accept"),
                       lambda: self.service.split(cid, first + "#C2", ["0:1", "1:2"]),
                       lambda: self.service.clarify(cid, first + "#C2")):
            with self.assertRaisesRegex(ValueError, "split lineage is invalid"):
                action()
        self.assertEqual((self.directory / "summary.json").read_bytes(), before)

    def test_dissent_and_missing_audit_guardrails_survive_retry_and_restart(self):
        cid = self.run_council()["id"]
        dissent = dict(type="dissent", sources=["r1-1"], rationale="Claim B is unreachable", report="r2-2",
                       line=4, source="r1-1", detail="Claim B is unreachable")
        self.edit_summary(cid, decisions=[dissent], fix=True, status="needs_review", audit_status="valid")
        split = self.service.split(cid, PARENT, self.spans())
        first, second = PARENT + "#C1", PARENT + "#C2"
        self.assertEqual(split["audit_status"], "stale")
        self.assertEqual(split["finding_tracking"][first]["dissent"],
                         [dict(index=0, report="r2-2", line=4, sources=["r1-1"])])
        with self.assertRaisesRegex(ValueError, "dissent"):
            self.service.resolve(cid, first, "accept")

        with patch.object(self.engine, "delegate_subtask", side_effect=AssertionError("unexpected dispatch")):
            retried = self.service.retry(cid)
            self.assertEqual(retried["retry_status"], "noop")
            with self.assertRaisesRegex(ValueError, "Round 2 member"):
                self.service.retry(cid, retry_held="alpha")
        self.assertEqual(retried["finding_tracking"], split["finding_tracking"])
        self.assertEqual(retried["decisions"], [dissent])

        restarted = Council(OksokoEngine(paths=self.engine.paths, registry=self.engine.registry), self.repo)
        accepted = restarted.resolve(cid, first, "accept", rationale="Dissent reviewed; claim A stands")
        self.assertEqual(accepted["operator_resolutions"][-1]["dissent"], split["finding_tracking"][first]["dissent"])
        done = restarted.resolve(cid, second, "reject", rationale="Dissent upheld")
        outcome = council_outcome(done)
        self.assertTrue(outcome["decisions_complete"])
        self.assertFalse(outcome["audit_complete"])
        self.assertFalse(outcome["complete"])
        self.assertEqual(done["audit_status"], "stale")

    def test_clarification_is_one_shot_read_only_and_never_resolves(self):
        result = self.run_council()
        cid = result["id"]
        original = self.files()
        before = self.calls()
        self.alpha.enqueue(FakeScriptStep(stdout="Claim B is in retry.py:40.\n" + decision(PARENT, "accepted")))
        answered = self.council("clarify", cid, PARENT)
        self.assertEqual(self.calls(), [before[0] + 1, *before[1:]])
        request = self.alpha.calls[-1]
        self.assertEqual(request.permission_scope, PermissionScope.READ_ONLY)
        self.assertIn("Claim B: the retry loop has no upper bound.", request.prompt)
        self.assertIn("Do not decide", request.prompt)
        self.assertIn("explicitly_unresolved", request.prompt)
        record = answered["clarifications"][PARENT]
        self.assertEqual((record["status"], record["provider"], record["report_id"]), ("answered", "alpha", "r1-1"))
        self.assertEqual(record["span"], result["finding_tracking"][PARENT]["span"])
        self.assertEqual(record["excerpt_sha256"], digest(self.text[slice(*record["span"])]))
        self.assertTrue(record["task_id"])
        response = (self.directory / record["file"]).read_text(encoding="utf-8")
        self.assertEqual(digest(response), record["sha256"])
        self.assertIn("retry.py:40", response)
        # The member's own decision line is evidence only.
        self.assertEqual(answered["finding_tracking"], result["finding_tracking"])
        self.assertEqual(answered["synthesis_status"], result["synthesis_status"])
        self.assertEqual(answered["finding_decision_history"], result["finding_decision_history"])
        self.assertEqual(answered["phase"], result["phase"])
        self.assertNotIn("operator_resolutions", answered)
        self.assertEqual({k: v for k, v in self.files().items() if k != record["file"]}, original)
        shown = self.council("show", cid)
        self.assertEqual(shown["clarification_reports"], [dict(id=PARENT, provider="alpha",
                                                               task_id=record["task_id"], report=response,
                                                               stale=False)])

        restarted = Council(OksokoEngine(paths=self.engine.paths, registry=self.engine.registry), self.repo)
        with self.assertRaisesRegex(ValueError, "only one is allowed"):
            restarted.clarify(cid, PARENT)
        self.assertEqual(self.calls(), [before[0] + 1, *before[1:]])
        split = self.service.split(cid, PARENT, self.spans())
        with self.assertRaisesRegex(ValueError, f"already requested for {PARENT}"):
            self.service.clarify(cid, PARENT + "#C1")
        self.assertEqual(split["clarifications"], answered["clarifications"])
        with self.assertRaisesRegex(ValueError, "Only unresolved findings can be clarified"):
            self.service.clarify(cid, "beta:F-01")

    def test_clarification_never_escalates_and_failures_consume_the_guard(self):
        cid = self.run_council()["id"]
        summary_path = self.directory / "summary.json"
        before, saved = self.calls(), summary_path.read_bytes()
        with patch.object(self.service, "_eligible", return_value=([], {"alpha": ("quota_wait", "Alpha waits")})):
            with self.assertRaisesRegex(ValueError, "Alpha waits"):
                self.service.clarify(cid, PARENT)
        self.file.write_text("changed\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "checkout has changed"):
            self.service.clarify(cid, PARENT)
        self.file.write_text("original\n", encoding="utf-8")
        self.assertEqual((self.calls(), summary_path.read_bytes()), (before, saved))

        self.alpha.enqueue(FakeScriptStep(returncode=1, stderr="member failure"))
        failed = self.council("clarify", cid, PARENT, expected=1)
        record = failed["clarifications"][PARENT]
        self.assertEqual((record["status"], record["code"]), ("failed", "nonzero_exit"))
        self.assertNotIn("file", record)
        self.assertEqual(failed["skipped"][-1]["phase"], "clarification")
        self.assertEqual(failed["finding_tracking"][PARENT]["disposition"], "unresolved")
        self.assertEqual(self.calls(), [before[0] + 1, *before[1:]])
        error = self.council("clarify", cid, PARENT, expected=1)
        self.assertIn("only one is allowed", error["error"])
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["council", "status", cid, "--project", str(self.repo)], engine=self.engine), 0)
        self.assertIn(f"Clarification {PARENT} failed alpha", out.getvalue())

    def test_interrupted_clarification_recovers_without_a_second_request(self):
        cid = self.run_council()["id"]
        prompts = []

        def interrupt(*args, spec, **kwargs):
            prompts.append(spec.description)
            raise KeyboardInterrupt

        with patch.object(self.engine, "delegate_subtask", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.service.clarify(cid, PARENT)
        pending = self.service.read(cid)
        record = pending["clarifications"][PARENT]
        self.assertEqual(record["status"], "requested")
        self.assertTrue(record["member"]["task_key"].startswith("council:"))
        self.assertEqual(pending["phase"], "synthesis")

        task = SimpleNamespace(task_id="recovered-task", status=TaskStatus.SUCCEEDED, assigned_provider="alpha",
                               description=redact_secrets(prompts[0]), result_summary="Recovered answer\n")
        store = self.engine.store
        with (patch.object(self.engine, "delegate_subtask", side_effect=AssertionError("second request")),
              patch.object(store, "find_task_by_idempotency_key", return_value=task) as lookup,
              patch.object(store, "completion_verified", return_value=True)):
            recovered = self.service.clarify(cid, PARENT)
            self.assertEqual(lookup.call_args.args[1], record["member"]["task_key"])
            record = recovered["clarifications"][PARENT]
            self.assertEqual((record["status"], record["task_id"], record["recovered"]),
                             ("answered", "recovered-task", True))
            self.assertEqual((self.directory / record["file"]).read_text(encoding="utf-8"), "Recovered answer")
            with self.assertRaisesRegex(ValueError, "only one is allowed"):
                self.service.clarify(cid, PARENT)

        # Without a verified saved result the guard closes as interrupted.
        self.service.split(cid, PARENT, self.spans())
        child = PARENT + "#C2"
        summary = self.service.read(cid)
        summary["clarifications"].pop(PARENT)
        self.service._save_summary(self.directory, summary)
        with patch.object(self.engine, "delegate_subtask", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.service.clarify(cid, child)
        with patch.object(self.engine, "delegate_subtask", side_effect=AssertionError("second request")):
            closed = self.service.clarify(cid, child)
            self.assertEqual(closed["clarifications"][child]["status"], "interrupted")
            with self.assertRaisesRegex(ValueError, "only one is allowed"):
                self.service.clarify(cid, child)
        self.assertEqual(closed["finding_tracking"][child]["disposition"], "unresolved")

    def test_oversized_clarification_is_refused_until_the_finding_is_split(self):
        report = REPORT.replace("Claim B: the retry loop has no upper bound.",
                                "Claim B: the retry loop has no upper bound. " + "Unbounded attempt. " * 200)
        cid = self.run_council(report)["id"]
        envelope = self.engine._worker_prompt(
            "alpha", SubtaskSpec("", provider="alpha", permission_scope=PermissionScope.READ_ONLY))
        before = self.calls()
        with patch.object(council_module, "CLARIFICATION_BYTES", len(envelope.encode("utf-8")) + 2500):
            with self.assertRaisesRegex(ValueError, "split the finding"):
                self.service.clarify(cid, PARENT)
            self.assertNotIn("clarifications", self.service.read(cid))
            self.service.split(cid, PARENT, self.spans())
            self.alpha.enqueue(FakeScriptStep(stdout="Claim A concerns the empty-value branch."))
            answered = self.service.clarify(cid, PARENT + "#C1")
        self.assertEqual(self.calls(), [before[0] + 1, *before[1:]])
        self.assertEqual(answered["clarifications"][PARENT + "#C1"]["status"], "answered")
        self.assertNotIn("Unbounded attempt", self.alpha.calls[-1].prompt)


if __name__ == "__main__":
    unittest.main()
