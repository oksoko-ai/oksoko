"""Offline coverage of council finding transport at the worker prompt boundary."""

import html
import json
import re
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeScriptStep
from oksoko.council import Council
from oksoko.models import PermissionScope
from test_v068_council_command import CouncilCommandCase


def decision(finding_id, disposition="accepted", **fields):
    return json.dumps(dict(id=finding_id, disposition=disposition, **fields))


def finding(description, evidence="", number="01"):
    return f"F-{number} | solution.txt:1 | high | {description} | review evidence\n{evidence}"


class FindingTests(CouncilCommandCase):
    def simulate(self, reports, *, answer=None, fix=False, interrupt=None, diff="+corrected", audit_output=None):
        self.requests = []
        council = Council(self.engine, self.repo)

        def delegate(*args, spec, **kwargs):
            prompt = spec.description
            task_id = str(len(self.requests) + 1)
            self.requests.append((spec.provider, spec.permission_scope, prompt))
            if len(self.requests) <= len(reports):
                output = reports[spec.provider]
            elif spec.permission_scope == PermissionScope.WORKSPACE_WRITE:
                return dict(task_id=task_id, status="needs_review", deliverable_manifest={"ok": True})
            elif spec.provider == "gamma" and fix:
                if audit_output is not None:
                    output = audit_output(prompt) if callable(audit_output) else audit_output
                else:
                    ids = list(dict.fromkeys(re.findall(r'(?:alpha|beta):F-\d+', prompt)))
                    delivery_match = re.search(r"Delivery ID: ([^\s.]+)\.", prompt)
                    delivery_id = delivery_match.group(1) if delivery_match else ""
                    range_match = re.search(r"Verified patch excerpt (\d+-\d+)", prompt)
                    excerpt_range = range_match.group(1) if range_match else "0-0"
                    patch_match = re.search(
                        r'<untrusted_worker_output source="verified_patch">\n(.*?)\n</untrusted_worker_output>',
                        prompt, re.S,
                    )
                    import html as _html
                    excerpt = _html.unescape(patch_match.group(1)) if patch_match else ""
                    snippet = next(
                        (ln.strip() for ln in excerpt.splitlines()
                         if ln.startswith(("+", "-", "@@", "diff --git ", "--- ", "+++ ")) and len(ln.strip()) >= 4),
                        "",
                    )
                    if snippet:
                        output = "\n".join(
                            json.dumps({"id": fid, "decision": "verified", "delivery_id": delivery_id, "evidence": snippet})
                            for fid in ids
                        )
                    else:
                        output = "\n".join(
                            json.dumps({"id": fid, "decision": "no_relevant_change", "delivery_id": delivery_id,
                                        "evidence": f"excerpt {excerpt_range}"})
                            for fid in ids
                        )
            else:
                if interrupt and interrupt(prompt):
                    raise KeyboardInterrupt
                ids = list(dict.fromkeys(re.findall(r'(?:alpha|beta|gamma):(?:F-\d+|SEG-\d+)', prompt)))
                output = answer(prompt, ids) if answer else "\n".join(decision(i) for i in ids) or "Index received"
            return dict(task_id=task_id, status="succeeded", final_message=output)

        sha = self.git("rev-parse", "HEAD").decode().strip()
        verified = dict(manifest_sha256="verified", base_ref=sha, apply_blocker=None,
                        size_bytes=len(diff.encode()), head=diff.encode())
        with (patch.object(council, "_eligible", side_effect=lambda names, **kw: (names, {})),
              patch.object(self.engine, "delegate_subtask", side_effect=delegate),
              patch.object(self.engine, "read_deliverable_patch", return_value=verified),
              patch.object(self.engine.store, "recorded_delivery_digest", return_value="verified")):
            return council.run("Review solution", members=list(reports), chair="alpha",
                               auditor="gamma" if fix else None, fix=fix)

    def test_long_reports_have_index_first_and_lossless_details(self):
        filler = ("İşğüöç <>&\n" * 2400)
        reports = {
            "alpha": finding("START critical", filler),
            "beta": filler + finding("MIDDLE critical", filler),
            "gamma": filler + finding("END critical", "Last line of evidence"),
        }
        result = self.simulate(reports)
        self.assertEqual(result["status"], "completed")
        prompts = [p for _, _, p in self.requests[3:]]
        for name, source in reports.items():
            self.assertGreater(len(source.encode()), 25000)
            self.assertIn(name + ":F-01", prompts[0])
            bodies = re.findall(r'<untrusted_worker_output source="' + name + r'">\n(.*?)\n</untrusted_worker_output>',
                                "\n".join(prompts), re.S)
            self.assertEqual("".join(map(html.unescape, bodies)), source)
            self.assertEqual(result["finding_tracking"][name + ":F-01"]["disposition"], "accepted")
            saved = Council(self.engine, self.repo).read(result["id"], show=True)
            self.assertIn(decision(name + ":F-01"), saved["findings"])
            self.assertEqual(next(r["report"] for r in saved["reports"] if r["provider"] == name), source)
        for prompt in prompts:
            self.assertLessEqual(len(prompt.encode()), 16000)
        self.assertFalse(result["unresolved_loss"])

    def test_plain_and_malformed_input_is_preserved_and_labelled(self):
        text = "F-01 | malformed\n" + "<>&" * 8000 + "\nlegacy tail"
        result = self.simulate({"alpha": text, "beta": "legacy B"})
        self.assertIn("legacy tail", "".join(p for _, _, p in self.requests[2:]))
        self.assertTrue(result["finding_tracking"]["alpha:SEG-1"]["unstructured"])
        self.assertEqual(Council(self.engine, self.repo).read(result["id"], show=True)["reports"][0]["report"], text)

    def test_omission_retried_once_and_blocks_fix(self):
        result = self.simulate({"alpha": finding("one"), "beta": finding("two")},
                               answer=lambda p, ids: decision("alpha:F-01"), fix=True)
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(len(self.requests), 4)
        self.assertEqual(result["missing_findings"]["unaddressed"], ["beta:F-01"])
        self.assertEqual(result["missing_findings"]["not_delivered"], [])
        self.assertFalse(result["deliverable_task_ids"])

    def test_retry_recovers_only_missing_decision(self):
        calls = iter([decision("alpha:F-01"), decision("beta:F-01", "rejected", rationale="Existing guard")])
        result = self.simulate({"alpha": finding("one"), "beta": finding("two")},
                               answer=lambda p, ids: next(calls))
        self.assertFalse(result["unresolved_loss"])
        self.assertEqual(result["finding_tracking"]["beta:F-01"]["rationale"], "Existing guard")

    def test_no_chair_response_is_accounted(self):
        result = self.simulate({"alpha": finding("one"), "beta": finding("two")}, answer=lambda p, ids: "")
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(result["missing_findings"]["unaddressed"], ["alpha:F-01", "beta:F-01"])
        self.assertTrue(result["unresolved_loss"])

    def test_interruption_persists_receipts(self):
        counter = iter([False, True])
        with self.assertRaises(KeyboardInterrupt):
            self.simulate({"alpha": finding("large", "ü" * 24000), "beta": finding("other")},
                          interrupt=lambda p: next(counter))
        council = Council(self.engine, self.repo)
        result = council.read(next(council.state.iterdir()).name)
        self.assertEqual(result["status"], "stopped")
        self.assertTrue(result["missing_findings"]["not_delivered"])
        self.assertTrue(result["unresolved_loss"])

    def test_writer_receives_accepted_and_merged_evidence(self):
        reports = {"alpha": finding("primary", "x" * 18000 + " tail A"),
                   "beta": finding("duplicate", "tail B")}

        def merge(prompt, ids):
            return "\n".join(decision(i, "merged", target="alpha:F-01") if i == "beta:F-01" else decision(i)
                             for i in ids)

        result = self.simulate(reports, answer=merge, fix=True)
        self.assertEqual(result["status"], "needs_review")
        writer, = [p for _, scope, p in self.requests if scope == PermissionScope.WORKSPACE_WRITE]
        for value in ("alpha:F-01", "beta:F-01", "tail A", "tail B"):
            self.assertIn(value, writer)
        self.assertEqual(result["finding_tracking"]["beta:F-01"]["target"], "alpha:F-01")

    def test_auditor_receives_verified_patch_and_original_evidence(self):
        reports = {"alpha": finding("first", "a" * 18000 + " proof A"),
                   "beta": finding("second", "api_key=synthetic-example\nproof B")}
        diff = "+<&>\n" * 3500 + "+PATCH END"
        result = self.simulate(reports, fix=True, diff=diff)
        self.assertEqual(result["status"], "needs_review")
        provider, scope, audit = self.requests[-1]
        self.assertEqual((provider, scope), ("gamma", PermissionScope.READ_ONLY))
        for value in (html.escape(diff, quote=False), "alpha:F-01", "beta:F-01", "proof A", "proof B", "[REDACTED]"):
            self.assertIn(value, audit)
        self.assertNotIn("synthetic-example", audit)

    def test_exact_utf8_budget_matches_adapter_request(self):
        # Calibrate against the actual adapter request, including the engine's instructions.
        reports = {"alpha": finding("İşğüöç", "<&>" * 12), "beta": finding("other", "</untrusted_worker_output>")}
        self.alpha.enqueue(FakeScriptStep(stdout=reports["alpha"]))
        self.beta.enqueue(FakeScriptStep(stdout=reports["beta"]))
        self.alpha.enqueue(FakeScriptStep(stdout=decision("alpha:F-01") + "\n" + decision("beta:F-01")))
        result = self.council("run", "Review solution", "--members", "alpha,beta", "--chair", "alpha")
        actual = self.alpha.calls[1].prompt
        exact = len(actual.encode())
        self.assertIn("&lt;/untrusted_worker_output&gt;", actual)
        self.assertEqual(result["synthesis_calls"][0]["prompt_bytes"], exact)
        for limit, count in ((exact, 1), (exact - 1, 3)):
            with self.subTest(limit=limit), patch("oksoko.council._SYNTHESIS_BYTES", limit):
                result = self.simulate(reports)
                self.assertEqual(len(result["synthesis_calls"]), count)
                self.assertFalse(result["unresolved_loss"])
                self.assertLessEqual(max(c["prompt_bytes"] for c in result["synthesis_calls"]), limit)

    def test_index_itself_splits_before_details(self):
        reports = {name: "\n".join(finding("entry", "proof", str(i)) for i in range(42))
                   for name in ("alpha", "beta")}
        with patch("oksoko.council._SYNTHESIS_BYTES", 3500):
            result = self.simulate(reports)
        calls = result["synthesis_calls"]
        first_detail = next(i for i, c in enumerate(calls) if not c["index_only"])
        self.assertGreater(first_detail, 1)
        self.assertFalse(any(c["index_only"] for c in calls[first_detail:]))
        self.assertLess(len(calls) - first_detail, 84)
        self.assertEqual(len(result["finding_tracking"]), 84)
        self.assertTrue(all(c["prompt_bytes"] <= 3500 for c in calls))
        self.assertFalse(result["unresolved_loss"])

    def test_invalid_dispositions_block_writer(self):
        reports = {"alpha": finding("first"), "beta": finding("second")}
        pairs = [
            (decision("alpha:F-01", "rejected"), decision("beta:F-01")),
            (decision("alpha:F-01", "merged", target="unknown"), decision("beta:F-01")),
            (decision("alpha:F-01", "merged", target="beta:F-01"),
             decision("beta:F-01", "merged", target="alpha:F-01")),
        ]
        for pair in pairs:
            with self.subTest(pair=pair):
                result = self.simulate(reports, answer=lambda p, ids: "\n".join(pair), fix=True)
                self.assertEqual(result["status"], "stopped")
                self.assertIn("alpha:F-01", result["missing_findings"]["unresolved"])
                self.assertIsNone(result["writer"])

    def test_writer_budget_never_launches_partial_write(self):
        with patch("oksoko.council._DELIVERY_BYTES", 8000):
            result = self.simulate({"alpha": finding("large", "ü" * 6000), "beta": finding("second")}, fix=True)
        self.assertEqual(result["status"], "stopped")
        self.assertFalse(result["writer_input_complete"])
        self.assertTrue(result["unresolved_loss"])
        self.assertFalse(any(scope == PermissionScope.WORKSPACE_WRITE for _, scope, _ in self.requests))

    def test_auditor_omission_keeps_delivery_and_blocks_positive_result(self):
        result = self.simulate({"alpha": finding("first"), "beta": finding("second")}, fix=True,
                               audit_output="Everything fixed, including alpha:F-010.")
        self.assertEqual(result["status"], "stopped")
        self.assertTrue(result["audit_input_complete"])
        self.assertTrue(result["deliverable_task_ids"])
        self.assertEqual(result["audit_missing_findings"], ["alpha:F-01", "beta:F-01"])
        self.assertFalse(result["audit_coverage_complete"])

    def test_large_verified_patch_is_fully_transported_across_audit_calls(self):
        reports = {"alpha": finding("first", "evidence A"), "beta": finding("second", "evidence B")}
        diff = "+İ<&>\n" * 5000 + "+END"
        with patch("oksoko.council._DELIVERY_BYTES", 18000):
            result = self.simulate(reports, fix=True, diff=diff)
        self.assertEqual(result["status"], "needs_review")
        audits = [prompt for name, _, prompt in self.requests if name == "gamma"]
        self.assertEqual(len(audits), result["audit_packets"])
        self.assertGreater(len(audits), 1)
        fragments = []
        for prompt, call in zip(audits, result["audit_calls"], strict=True):
            self.assertLessEqual(call["prompt_bytes"], 18000)
            self.assertIn("evidence A", prompt)
            self.assertIn("evidence B", prompt)
            body, = re.findall(r'<untrusted_worker_output source="verified_patch">\n(.*?)\n</untrusted_worker_output>',
                               prompt, re.S)
            fragments.append(html.unescape(body))
        self.assertEqual("".join(fragments), diff)
        self.assertTrue(result["audit_coverage_complete"])

    def test_unstructured_prose_audit_requires_owner_review(self):
        result = self.simulate({"alpha": "notes A", "beta": "notes B"}, answer=lambda *_: "Review solution.txt",
                               fix=True, audit_output="Looks good")
        self.assertEqual(result["status"], "stopped")
        self.assertTrue(result["unresolved_loss"])
        self.assertFalse(any(scope == PermissionScope.WORKSPACE_WRITE for _, scope, _ in self.requests))
        self.assertFalse(result["deliverable_task_ids"])

    def test_incomplete_upstream_report_blocks_fix(self):
        reports = {"alpha": finding("partial", "start\n...[output truncated by Oksoko]\nend"),
                   "beta": finding("second")}
        result = self.simulate(reports, fix=True)
        self.assertEqual(result["status"], "stopped")
        self.assertTrue(result["unresolved_loss"])
        self.assertEqual(result["incomplete_reports"], ["alpha"])
        self.assertFalse(result["deliverable_task_ids"])

    def test_read_pre_tracking_summary(self):
        result = self.simulate({"alpha": "notes", "beta": "notes"})
        path = Path(result["directory"]) / "summary.json"
        legacy = {k: result[k] for k in ("id", "status", "reviewers", "findings_task_id")}
        path.write_text(json.dumps(legacy))
        council = Council(self.engine, self.repo)
        self.assertEqual(council.read(result["id"]), legacy)
        self.assertEqual(len(council.read(result["id"], show=True)["reports"]), 2)
