"""Offline end-to-end coverage for project councils and their reviewed deliveries."""

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from oksoko import git_utils
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.billing import BillingEvidence
from oksoko.cli import main
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine
from oksoko.models import Availability, CapabilitySupport, PermissionScope, QuotaSnapshot, QuotaWindow, TaskStatus


def quota(name, pct=80):
    return QuotaSnapshot(name, Availability.AVAILABLE, windows=(QuotaWindow("daily", remaining_pct=pct),))


def round_two_evaluation(*reports):
    return json.dumps({
        "type": "ROUND_2_EVALUATION", "part": "all",
        "evidence": {f"r1-{i}": report for i, report in enumerate(reports, 1)},
        "assessments": {
            f"r1-{i}": {"status": "no_findings", "criterion": "Independent evidence",
                        "observation": report,
                        "reason": "The recorded observations support the review."}
            for i, report in enumerate(reports, 1)
        },
    })


class CouncilCommandCase(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = root / "repo"
        self.repo.mkdir()
        self.file = self.repo / "solution.txt"
        self.file.write_text("original\n", encoding="utf-8")
        self.git("init", "-q")
        self.git("add", "solution.txt")
        self.git("commit", "-qm", "Council fixture")
        self.alpha = FakeAdapter("alpha", quota_snapshot=quota("alpha"))
        self.beta = FakeAdapter("beta", quota_snapshot=quota("beta"))
        self.gamma = FakeAdapter("gamma", quota_snapshot=quota("gamma"))
        registry = AdapterRegistry([self.alpha, self.beta, self.gamma])
        self.engine = OksokoEngine(paths=resolve_paths(root / "state"), registry=registry)
        self.project = self.engine.init_project(self.repo, allowed_providers=["alpha", "beta", "gamma"])
        self.enterContext(patch.dict(os.environ, LC_ALL="C"))

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org",
             "-c", "core.hooksPath=" + os.devnull, *args], cwd=self.repo, check=True, capture_output=True,
            env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
        ).stdout

    def council(self, *args, expected=0, project=None, engine=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["council", *args, "--project", str(project or self.repo), "--json"],
                        engine=engine or self.engine)
        if expected is not None:
            self.assertEqual(code, expected, err.getvalue() + out.getvalue())
        return json.loads(out.getvalue())


class CouncilCommandTests(CouncilCommandCase):
    def test_default_read_only_council_and_saved_reports(self):
        for adapter in (self.alpha, self.beta, self.gamma):
            adapter.enqueue(FakeScriptStep(stdout=f"Finding from {adapter.name}"))
        self.beta.enqueue(FakeScriptStep(stdout="1. [High] Correct the input check."))
        result = self.council("run", "Check input handling", "--chair", "beta", "--timeout", "21")
        self.assertEqual(result["status"], "completed")
        self.assertEqual([a["provider"] for a in result["reviewers"]], ["alpha", "beta", "gamma"])
        self.assertEqual(result["deliverable_task_ids"], [])
        for adapter in (self.alpha, self.beta, self.gamma):
            self.assertIn("Check input handling", adapter.calls[0].prompt)
            self.assertIn(f"Finding from {adapter.name}", self.beta.calls[1].prompt)
            for call in adapter.calls:
                self.assertEqual(call.permission_scope, PermissionScope.READ_ONLY)
                self.assertEqual(call.timeout_seconds, 21)
        reader = OksokoEngine(paths=self.engine.paths, registry=self.engine.registry, read_only=True)
        self.assertEqual(self.council("status", result["id"], engine=reader), result)
        shown = self.council("show", result["id"], engine=reader)
        self.assertEqual(shown["findings"], "1. [High] Correct the input check.")
        self.assertEqual(shown["reports"][2]["report"], "Finding from gamma")
        self.assertNotIn("audit", shown)
        self.assertTrue(Path(result["directory"]).is_relative_to(self.engine.paths.state_dir))
        self.assertEqual(self.git("status", "--porcelain"), b"")

    def test_fix_is_isolated_held_and_the_verified_diff_is_audited(self):
        import re
        self.alpha.enqueue(FakeScriptStep(stdout="alpha report"))
        self.alpha.enqueue(FakeScriptStep(stdout='{"id": "alpha:SEG-1", "disposition": "accepted"}\n{"id": "beta:SEG-1", "disposition": "accepted"}'))
        self.alpha.enqueue(FakeScriptStep(write_file=("solution.txt", "corrected\n")))
        recorded_audit = []

        def audit_handler(req, _attempt=None):
            delivery_id = re.search(r"Delivery ID: ([^\s.]+)\.", req.prompt).group(1)
            body = "\n".join(
                json.dumps({"id": fid, "decision": "verified", "delivery_id": delivery_id, "evidence": "+corrected"})
                for fid in ("alpha:SEG-1", "beta:SEG-1")
            )
            recorded_audit.append(body)
            return FakeScriptStep(stdout=body)

        self.gamma._dynamic_handler = audit_handler
        result = self.council("run", "Correct the solution", "--members", "alpha,beta", "--chair", "alpha",
                              "--auditor", "gamma", "--fix", "--timeout", "12")
        self.assertEqual(result["status"], "needs_review")
        task_id, = result["deliverable_task_ids"]
        task = self.engine.store.get_task(task_id, project_id=self.project.project_id)
        self.assertEqual(task.status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(task.assigned_provider, "alpha")
        self.assertEqual(self.alpha.calls[-1].permission_scope, PermissionScope.WORKSPACE_WRITE)
        self.assertNotEqual(self.alpha.calls[-1].working_dir, self.repo)
        self.assertEqual(len(self.gamma.calls), 1)
        audit = self.gamma.calls[0]
        self.assertEqual(audit.permission_scope, PermissionScope.READ_ONLY)
        self.assertEqual(audit.timeout_seconds, 12)
        self.assertIn("+corrected", audit.prompt)
        self.assertIn("-original", audit.prompt)
        shown = self.council("show", result["id"])
        self.assertEqual(shown["audit"], recorded_audit[0])
        self.assertEqual(self.file.read_text(), "original\n")
        self.assertEqual(self.git("status", "--porcelain"), b"")
        delivery = self.engine.inspect_deliverable(self.repo, task_id)
        self.assertEqual(delivery["manifest_sha256"], result["manifest_sha256"])
        self.engine.apply_deliverable(self.repo, task_id, confirm=True, expected_manifest_sha256=result["manifest_sha256"])
        self.assertEqual(self.file.read_text(), "corrected\n")
        self.assertTrue(Path(task.worktree_path).is_dir())

    def test_applying_a_council_delivery_keeps_the_writer_checkout(self):
        def capture(handle, *args, **kwargs):
            path = handle.worktree_path
            (path / ".pytest_cache").mkdir()
            (path / ".pytest_cache/note").write_text("keep")
            bundle = git_utils.capture_worktree_deliverable(handle, *args, **kwargs)
            (path / "later.txt").write_text("added")
            (path / "solution.txt").write_text("changed")
            return bundle

        for step in ("alpha report", '{"id": "alpha:SEG-1", "disposition": "accepted"}\n'
                     '{"id": "beta:SEG-1", "disposition": "accepted"}'):
            self.alpha.enqueue(FakeScriptStep(stdout=step))
        self.alpha.enqueue(FakeScriptStep(write_file=("solution.txt", "delivered\n")))
        with patch("oksoko.core.capture_worktree_deliverable", capture):
            result = self.council("run", "Correct the solution", "--members", "alpha,beta", "--chair", "alpha",
                                  "--auditor", "gamma", "--fix", expected=None)
        task = self.engine.store.get_task(result["deliverable_task_ids"][0], project_id=self.project.project_id)
        self.assertEqual(task.status, TaskStatus.NEEDS_REVIEW)
        checkout = Path(task.worktree_path)

        def apply():
            return self.engine.apply_deliverable(self.repo, task.task_id, confirm=True,
                                                 expected_manifest_sha256=result["manifest_sha256"])

        apply()
        self.assertEqual(self.file.read_text(), "delivered\n")
        with self.assertRaisesRegex(git_utils.GitError, "already been applied"):
            apply()
        self.assertEqual((checkout / ".pytest_cache/note").read_text(), "keep")
        self.assertEqual((checkout / "later.txt").read_text(), "added")
        self.assertEqual((checkout / "solution.txt").read_text(), "changed")
        self.assertTrue(self.git("branch", "--list", f"oksoko/{task.task_id}"))

    def test_preflight_skips_unknown_reserved_unavailable_and_paid(self):
        extras = [
            FakeAdapter("unknown"), FakeAdapter("reserved", quota_snapshot=quota("reserved", 20)),
            FakeAdapter("missing", installed=False),
            FakeAdapter("paid", billing=BillingEvidence("paid_api", "fixture", "fixture")),
        ]
        for adapter in extras:
            self.engine.registry.register(adapter)
        self.engine.init_project(self.repo, allowed_providers=["alpha", "beta", *(a.name for a in extras)],
                                 quota_reserves={"reserved": 20})
        result = self.council("run", "Check")
        self.assertEqual(result["status"], "completed")
        reasons = {s["provider"]: s["reason"] for s in result["skipped"]}
        self.assertEqual(set(reasons), {a.name for a in extras})
        self.assertIn("reserve", reasons["reserved"])
        self.assertIn("paid", reasons["paid"].lower())
        self.assertTrue(all(not a.calls for a in extras))

    def test_runtime_quota_stop_is_skipped_without_failover(self):
        self.alpha.enqueue(FakeScriptStep(returncode=1, stderr="429 quota exceeded"))
        result = self.council("run", "Review", "--members", "alpha,beta,gamma,outside")
        self.assertEqual(result["status"], "completed")
        self.assertEqual([r["provider"] for r in result["reviewers"]], ["beta", "gamma"])
        self.assertEqual(result["chair"], "beta")
        self.assertEqual([len(a.calls) for a in (self.alpha, self.beta, self.gamma)], [1, 2, 1])
        reasons = {s["provider"]: s["reason"] for s in result["skipped"]}
        self.assertIn("quota", reasons["alpha"].lower())
        self.assertTrue(reasons["outside"])

    def test_too_few_reviewers_stops_before_synthesis(self):
        result = self.council("run", "Review", "--members", "alpha,alpha,absent", "--fix", expected=1)
        self.assertIn("at least two", result["reason"])
        self.assertEqual(result["phase"], "review")
        self.assertEqual(result["deliverable_task_ids"], [])
        self.assertEqual(self.council("show", result["id"])["reports"], [])
        self.assertFalse(any(a.calls for a in (self.alpha, self.beta, self.gamma)))

    def test_auditor_cannot_be_writer_or_an_alias_of_the_writer(self):
        alias = replace(self.alpha.default_profile(), profile_id="alpha-alias")
        self.engine.registry.register(self.alpha, profile=alias)
        beta_reads = FakeAdapter("beta", capabilities_override=replace(
            self.beta.capabilities(), file_editing=CapabilitySupport.UNSUPPORTED))
        self.engine.registry.register(beta_reads)
        self.engine.init_project(self.repo, allowed_providers=["alpha", "alpha-alias", "beta"])
        for auditor in ("alpha", "alpha-alias"):
            with self.subTest(auditor=auditor):
                self.alpha.enqueue(FakeScriptStep(stdout="Review"))
                self.alpha.enqueue(FakeScriptStep(stdout='{"id": "alpha:SEG-1", "disposition": "accepted"}\n{"id": "beta:SEG-1", "disposition": "accepted"}'))
                result = self.council("run", "Review", "--members", "alpha,beta", "--fix", "--auditor", auditor,
                                      expected=1)
                self.assertIn("independent auditor", result["reason"])
                self.assertEqual(result["deliverable_task_ids"], [])
        self.assertTrue(all(call.permission_scope == PermissionScope.READ_ONLY for call in self.alpha.calls))

    def test_auditor_failure_preserves_delivery_without_fallback(self):
        self.alpha.enqueue(FakeScriptStep(stdout="Review"))
        self.alpha.enqueue(FakeScriptStep(stdout='{"id": "alpha:SEG-1", "disposition": "accepted"}\n{"id": "beta:SEG-1", "disposition": "accepted"}'))
        self.alpha.enqueue(FakeScriptStep(write_file=("solution.txt", "corrected\n")))
        self.gamma.enqueue(FakeScriptStep(returncode=1, stderr="429 quota exceeded"))
        result = self.council("run", "Review", "--members", "alpha,beta", "--auditor", "gamma", "--fix", expected=1)
        self.assertEqual(result["phase"], "audit")
        self.assertIn("auditor", result["reason"])
        task_id, = result["deliverable_task_ids"]
        self.assertEqual(self.engine.store.get_task(task_id).status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(len(self.beta.calls), 1)
        self.assertNotIn("audit", self.council("show", result["id"]))

    def test_oversize_diff_is_kept_for_review_without_sending_a_partial_audit(self):
        self.alpha.enqueue(FakeScriptStep(stdout="Check the solution."))
        self.alpha.enqueue(FakeScriptStep(stdout='{"id": "alpha:SEG-1", "disposition": "accepted"}\n{"id": "beta:SEG-1", "disposition": "accepted"}'))
        self.alpha.enqueue(FakeScriptStep(write_file=("solution.txt", "fixture text\n" * 5100)))
        result = self.council("run", "Review", "--members", "alpha,beta", "--auditor", "gamma", "--fix", expected=1)
        self.assertIn("64 KiB", result["reason"])
        self.assertFalse(self.gamma.calls)
        task_id, = result["deliverable_task_ids"]
        self.assertEqual(self.engine.store.get_task(task_id).status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(self.file.read_text(), "original\n")

    def test_explicit_chair_receives_redacted_report_and_saved_copy_matches(self):
        self.alpha.enqueue(FakeScriptStep(stdout="api_key=synthetic-fixture-value"))
        result = self.council("run", "Review", "--members", "alpha,beta", "--chair", "gamma")
        self.assertEqual(result["status"], "completed")
        shown = self.council("show", result["id"])
        self.assertNotIn("synthetic-fixture-value", json.dumps(shown))
        self.assertNotIn("synthetic-fixture-value", self.gamma.calls[0].prompt)
        self.assertIn("[REDACTED]", shown["reports"][0]["report"])

    def test_turkish_quorum_reason(self):
        with patch.dict(os.environ, LC_ALL="tr_TR.UTF-8"):
            result = self.council("run", "İnceleyin", "--members", "alpha", expected=1)
        self.assertIn("en az iki incelemeci", result["reason"])

    def test_status_is_project_scoped_and_rejects_traversal(self):
        result = self.council("run", "Review")
        other = self.repo.parent / "other"
        other.mkdir()
        self.engine.init_project(other)
        for project, requested in ((other, result["id"]), (self.repo, "../summary.json")):
            with self.subTest(project=project, requested=requested):
                denied = self.council("show", requested, expected=1, project=project)
                self.assertEqual(denied["status"], "failed")

    def test_subdirectory_project_cannot_save_council_inside_its_checkout(self):
        child = self.repo / "src"
        child.mkdir()
        paths = resolve_paths(self.repo / "state")
        engine = OksokoEngine(paths=paths, registry=AdapterRegistry([self.alpha, self.beta]))
        engine.init_project(child, allowed_providers=["alpha", "beta"])
        denied = self.council("run", "Review", expected=1, project=child, engine=engine)
        self.assertIn("outside", denied["error"])
        self.assertFalse((paths.state_dir / "councils").exists())
        self.assertFalse(self.alpha.calls)
