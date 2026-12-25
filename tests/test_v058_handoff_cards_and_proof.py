"""Offline regression tests for quota handoff cards and delivery Proof."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if __package__:
    from . import test_v057_auth_flow_and_api as panel_fixture
    from . import test_v058_fleets_and_patch_comparison as git_fixture
else:
    import test_v057_auth_flow_and_api as panel_fixture
    import test_v058_fleets_and_patch_comparison as git_fixture
from oksoko.adapters.codex import CodexTurnEvidence
from oksoko.adapters.fake import FakeScriptStep
from oksoko.core import SubtaskSpec
from oksoko.git_utils import DeliverableManifestChanged
from oksoko.models import Availability, QuotaSnapshot, QuotaWindow
from oksoko.proof import delivery_evidence, extract_claims, summarize_proof
from oksoko.web import PanelServer

STATIC_JS = Path(__file__).resolve().parents[1] / "src" / "oksoko" / "ui" / "static" / "js"


class ProofTests(unittest.TestCase):
    def test_claims_and_structured_attempt_evidence(self):
        claims = extract_claims("**Tests passed.** Build succeeded. Lint clean. Tests passed.\n"
                                "Lint was not run.\nOKSOKO_TEST_RESULT=passed")
        observer = CodexTurnEvidence()
        for command, code in [
            ("/bin/bash -lc 'python3 -m unittest discover'", 0),
            ("npm run build", 1),
            ("echo lint clean; ruff check .", 0),
            ("npm run lint || true", 0),
            ("ruff check --help", 0),
            ("#/bin/bash -lc 'ruff check .'", 0),
            ("ruff check .", 127),
        ]:
            observer.feed(json.dumps({"type": "item.completed", "item": {
                "type": "command_execution", "status": "completed", "command": command, "exit_code": code,
                "aggregated_output": "arbitrary sensitive tool output",
            }}))
        observer.feed('{"type":"turn.completed","usage":{}}')
        commands = observer.output_summary(4096).metadata["check_commands"]
        records = delivery_evidence(claims, commands, "att-fixture", None, "a" * 64)
        proof = summarize_proof(**records)
        self.assertEqual([row["status"] for row in proof["claims"]],
                         ["verified", "contradicted", "unverified"])
        self.assertEqual(proof["counts"], {"verified": 1, "contradicted": 1, "unverified": 1})
        self.assertEqual(proof["claims"][0]["evidence"], [{
            "kind": "test", "exit_code": 0, "source": "attempt", "attempt_id": "att-fixture", "check_index": 1,
        }])
        self.assertEqual(proof["claims"][2]["evidence"], [])
        self.assertNotIn("sensitive", json.dumps(proof))

    def test_negative_claims_mixed_results_and_nonclaims(self):
        claims = extract_claims("The build did not succeed. Lint not checked. Tests did not run.")
        self.assertEqual(claims, [{"kind": "build", "claimed": "failed"}])
        outcomes = [
            {"kind": "build", "exit_code": 1},
            {"kind": "build", "exit_code": 0},
        ]
        self.assertEqual(summarize_proof(claims, outcomes[:1])["claims"][0]["status"], "verified")
        self.assertEqual(summarize_proof(claims, outcomes)["claims"][0]["status"], "unverified")
        self.assertEqual(extract_claims("Worker-reported tests (unverified): failed"),
                         [{"kind": "test", "claimed": "failed"}])

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Panel syntax checks")
    def test_panel_javascript_syntax(self):
        for name, fields in (("views/projects.js", ["handoff_cards", "reset_timing_source", "preview.proof"]),
                             ("i18n.js", ["handoffCards", "contradicted", "proofNoClaims"])):
            with self.subTest(asset=name):
                js = (STATIC_JS / name).read_text(encoding="utf-8")
                for field in fields:
                    self.assertIn(field, js)
                result = subprocess.run(
                    ["node", "--input-type=module", "--check"], input=js, text=True,
                    capture_output=True, shell=False, timeout=30, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")


class TimelineAndDeliveryTests(unittest.TestCase):
    setUp = git_fixture.FleetAndComparisonTests.setUp
    git = git_fixture.FleetAndComparisonTests.git
    reopen = git_fixture.FleetAndComparisonTests.reopen
    cli = git_fixture.FleetAndComparisonTests.cli
    run_server = panel_fixture.LocalStateCase.run_server
    request = panel_fixture.TestPanelControlAPI.request

    def start_panel(self):
        self.server = self.run_server(PanelServer)
        return f"/api/projects/{self.project.project_id}"

    def test_observed_proactive_handover_and_unknown_legacy_record(self):
        reset = (datetime.now(timezone.utc) + timedelta(hours=3)).replace(microsecond=0).isoformat()
        self.alpha.set_quota_snapshot(QuotaSnapshot(
            "alpha", Availability.AVAILABLE, confidence="high", source="fixture",
            windows=(QuotaWindow("5h", remaining_pct=13.0, reset_at=reset),),
        ))
        self.engine.update_project_config(self.root, quota_reserves={"alpha": 10.0}, auto_failover=True)
        run = self.engine.run_managed_task(project_path=self.root, prompt="Test handover", director_provider="alpha")
        handoff, = run.failovers
        task_id = run.task.task_id
        # Legacy worker events recorded selection but could omit the stop reason and reset provenance.
        self.engine.store.append_event(
            "failover.worker_subtask", "oksoko.core", {"from": "beta", "to": "alpha", "reason": "fixture route"},
            project_id=self.project.project_id, task_id=task_id,
        )
        api = self.start_panel()
        before = self.paths.db_file.read_bytes()
        timeline, _ = self.request("GET", f"{api}/tasks/{task_id}/trace")
        self.assertEqual(timeline, self.cli("trace", task_id, "--json", engine=self.reopen(read_only=True)))
        self.assertEqual(self.paths.db_file.read_bytes(), before)
        observed, unknown = timeline["handoff_cards"]
        self.assertEqual(observed["checkpoint_id"], handoff["checkpoint_id"])
        self.assertEqual((observed["stopped_provider"], observed["successor_provider"]), ("alpha", handoff["to"]))
        self.assertTrue(observed["stop_reason"])
        self.assertTrue(observed["qualification_reason"])
        self.assertEqual((observed["reset_timing_source"], observed["reset_at"]), ("observed", reset))
        self.assertEqual((unknown["reset_timing_source"], unknown["reset_at"]), ("unknown", None))
        self.assertEqual(unknown["qualification_reason"], "fixture route")
        self.assertIsNone(unknown["checkpoint_id"])
        for card in (observed, unknown):
            self.assertIsNone(card["usage"])
            self.assertIsNone(card["cost"])

    def test_runtime_quota_failover_keeps_estimated_reset_and_historical_reason(self):
        self.engine.update_project_config(self.root, allowed_providers=["alpha", "beta"], auto_failover=True)
        self.alpha.enqueue(FakeScriptStep(returncode=1, stderr="429 rate limit exceeded"))
        run = self.engine.run_managed_task(project_path=self.root, prompt="Test failover", director_provider="alpha")
        task_id = run.task.task_id
        timeline = self.engine.get_task_timeline(self.project.project_id, task_id)
        card, = timeline["handoff_cards"]
        self.assertEqual(card["stop_reason"], "quota_exhausted")
        self.assertEqual(card["qualification_reason"], run.failovers[0]["reason"])
        self.assertEqual(card["checkpoint_id"], run.failovers[0]["checkpoint_id"])
        self.assertEqual(card["reset_timing_source"], "estimated")
        self.assertIsNotNone(datetime.fromisoformat(card["reset_at"]).utcoffset())
        self.assertIsNone(card["usage"])
        self.assertIsNone(card["cost"])

        # Old director leases only carried the stop reason. Recover the selection and
        # checkpoint from the published, matching checkpoint in the outgoing session.
        event = next(entry["data"] for entry in timeline["entries"]
                     if entry["kind"] == "event" and entry["data"]["event_id"] == card["event_id"])
        legacy = {key: event["payload"][key] for key in ("from_session", "from_provider", "to_provider", "reason")}
        with self.engine.store.transaction() as db:
            db.execute("UPDATE events SET payload_json = ? WHERE event_id = ?",
                       (json.dumps(legacy), card["event_id"]))
        legacy_card, = self.engine.get_task_timeline(self.project.project_id, task_id)["handoff_cards"]
        self.assertEqual(legacy_card["checkpoint_id"], card["checkpoint_id"])
        self.assertEqual(legacy_card["qualification_reason"], card["qualification_reason"])
        self.assertEqual(legacy_card["reset_timing_source"], "unknown")
        self.assertIsNone(legacy_card["reset_at"])

    def test_worker_failover_keeps_parent_and_retains_explicit_zero_measurements(self):
        self.engine.update_project_config(
            self.root, allowed_providers=["alpha", "beta", "exhausted"], auto_failover=True,
        )
        self.beta.enqueue(FakeScriptStep(returncode=1, stderr="429 rate limit exceeded"))
        parse_output = self.beta.parse_output

        def measured(process):
            return replace(parse_output(process), raw_metadata={"usage_tokens": 0, "cost_usd": 0.0})

        with patch.object(self.beta, "parse_output", side_effect=measured):
            run = self.engine.run_managed_task(
                project_path=self.root, prompt="TEAM: Test worker failover", director_provider="alpha",
                subtasks=[SubtaskSpec(description="Review", provider="beta")],
            )
        timeline = self.engine.get_task_timeline(self.project.project_id, run.task.task_id)
        card, = timeline["handoff_cards"]
        worker, = run.worker_results
        self.assertEqual(card["task_id"], worker["task_id"])
        self.assertEqual((card["stopped_provider"], card["successor_provider"]), ("beta", "exhausted"))
        self.assertEqual(run.director_provider, "alpha")
        self.assertEqual(card["stop_reason"], "quota_exhausted")
        self.assertIsNone(card["checkpoint_id"])
        self.assertEqual(card["reset_timing_source"], "estimated")
        self.assertEqual((card["usage"], card["cost"]), (0, 0.0))

    def make_candidates(self, *, checks):
        self.alpha.enqueue(FakeScriptStep(stdout="Tests passed. Build succeeded. Lint clean.",
                                          write_file=("solution.txt", "alpha\n")))
        self.beta.enqueue(FakeScriptStep(stdout="Tests passed.", write_file=("solution.txt", "beta\n")))
        with patch("oksoko.core._COMPARISON_CHECKS", True):
            return self.engine.compare_worktree_patches(
                self.root, "Update the solution", candidates=["alpha", "beta"], acceptance_criteria=checks,
            )["candidates"]

    def test_delivery_api_cli_proof_parity_with_real_acceptance_evidence(self):
        script = (
            "import unittest\nfrom pathlib import Path\n"
            "class Check(unittest.TestCase):\n"
            "    def test_solution(self):\n"
            "        self.assertEqual(Path('solution.txt').read_text(), 'alpha\\n')\n"
        )
        (self.root / "test_solution.py").write_text(script, encoding="utf-8")
        self.git("add", "test_solution.py")
        self.git("commit", "--no-gpg-sign", "-m", "Add fixture check")
        first, second = self.make_candidates(checks=[{
            "id": "unit-tests", "argv": [sys.executable, "-B", "-m", "unittest", "test_solution"],
        }])
        api = self.start_panel()
        before = self.paths.db_file.read_bytes()
        for item, status in ((first, "verified"), (second, "contradicted")):
            task_id = item["task_id"]
            uri = f"{api}/deliverables/{task_id}"
            preview, _ = self.request("GET", uri + "/preview")
            review, _ = self.request("GET", uri)
            self.assertEqual(preview["unrelated_changed_files"], [])
            self.assertEqual(preview, self.cli("deliverables", "preview", task_id, "--json",
                                               engine=self.reopen(read_only=True)))
            self.assertEqual(review["proof"], preview["proof"])
            self.assertEqual(preview["manifest_sha256"], item["manifest_sha256"])
            self.assertTrue(any(line["kind"] == "add" for line in preview["lines"]))
            test, *other = preview["proof"]["claims"]
            self.assertEqual(test["status"], status)
            ref, = test["evidence"]
            self.assertEqual(ref["report_sha256"], item["acceptance"]["digest"])
            self.assertEqual(ref["source"], "acceptance")
            self.assertEqual(ref["exit_code"], int(status == "contradicted"))
            self.assertTrue(all(claim["status"] == "unverified" for claim in other))
        self.assertEqual(self.paths.db_file.read_bytes(), before)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_acceptance_reconstruction_rejects_wrong_digest_before_running_commands(self):
        first, second = self.make_candidates(checks=[])
        task = self.engine.store.get_task(first["task_id"])
        original_verify = self.engine._verify_project_delivery
        # Simulate the reviewed digest changing before the acceptance checkout is restored.
        def changed_digest(*args, **kwargs):
            path, manifest, digest = original_verify(*args, **kwargs)
            return path, manifest, second["manifest_sha256"] if manifest["task_id"] == task.task_id else digest

        with patch.object(self.engine, "_verify_project_delivery", side_effect=changed_digest), \
                patch("oksoko.core.run_acceptance_criteria") as runner:
            preview = self.engine.inspect_deliverable(self.root, task.task_id)
            self.assertEqual(preview["proof"]["claims"], [])
            runner.assert_not_called()

        # The same guard used by comparison acceptance must run before the command runner.
        bundle = SimpleNamespace(base_ref=self.base, deliverable_dir=Path(first["deliverable_path"]))
        with patch("oksoko.core.run_acceptance_criteria") as runner:
            with self.assertRaises(DeliverableManifestChanged):
                self.engine._check_comparison_acceptance(
                    self.project, task, bundle, second["manifest_sha256"],
                    [{"argv": [sys.executable, "-m", "unittest"]}],
                )
            runner.assert_not_called()
        self.assertEqual(self.git("status", "--porcelain"), "")
