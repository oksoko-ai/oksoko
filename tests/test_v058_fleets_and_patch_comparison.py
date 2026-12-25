"""Offline tests for saved rosters and approval-bound patch comparison."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.billing import BillingEvidence
from oksoko.cli import main as cli_main
from oksoko.config import GlobalConfig, load_global_config, resolve_paths, set_worker_limits
from oksoko.core import OksokoEngine, PolicyViolationError
from oksoko.fleets import FleetMember, parse_fleet_member, parse_fleet_members
from oksoko.git_utils import GitError
from oksoko.models import Availability, QuotaSnapshot


class SpecTests(unittest.TestCase):
    def test_parse_forms_and_preserve_order(self) -> None:
        self.assertEqual(parse_fleet_member("codex-team"), FleetMember("codex-team"))
        self.assertEqual(parse_fleet_member("agent@vendor/model-v2"), FleetMember("agent", "vendor/model-v2"))
        self.assertEqual(parse_fleet_members(["beta@fake-model:high", "beta@fake-model:low"]), (
            FleetMember("beta", "fake-model", "high"), FleetMember("beta", "fake-model", "low"),
        ))

    def test_invalid_specs_and_configuration(self) -> None:
        for spec in ("", "@model", "agent@", "agent:high", "agent@model:", "agent@@model", "agent@model:high:low",
                     "agent@--model", " agent", "agent@model\n", "agent@fake model", "agent@foo\x00", 3):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                parse_fleet_member(spec)
        for raw in ([], {"bad/name": ["alpha"]}, {"valid": "alpha"}, {"valid": []}, {"valid": ["alpha", "alpha"]}):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                GlobalConfig.from_dict({"fleets": raw})
        self.assertEqual(GlobalConfig.from_dict({}).fleets, {})


class FleetAndComparisonTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = resolve_paths(temp / "state")
        self.root = temp / "repo"
        self.root.mkdir()
        self.git("init", "--initial-branch=main")
        self.file = self.root / "solution.txt"
        self.file.write_text("original\n", encoding="utf-8")
        self.git("add", "solution.txt")
        self.git("commit", "--no-gpg-sign", "-m", "Shared base")
        self.base = self.git("rev-parse", "HEAD")

        self.alpha = FakeAdapter("alpha")
        self.beta = FakeAdapter("beta")
        self.exhausted = FakeAdapter("exhausted")
        self.noauth = FakeAdapter("noauth", authenticated=False)
        self.missing = FakeAdapter("missing", installed=False)
        self.paid = FakeAdapter("paid", billing=BillingEvidence("paid_api", "fixture", "fixture"))
        self.registry = AdapterRegistry([self.alpha, self.beta, self.exhausted, self.noauth, self.missing, self.paid])
        self.engine = self.reopen()
        self.project = self.engine.init_project(
            self.root, allowed_providers=["alpha", "beta", "exhausted", "noauth", "missing", "paid"],
        )

    def reopen(self, *, read_only: bool = False) -> OksokoEngine:
        return OksokoEngine(paths=self.paths, registry=self.registry, read_only=read_only)

    def git(self, *args: str) -> str:
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        return subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org",
             "-c", "core.hooksPath=" + os.devnull, *args],
            cwd=self.root, env=env, check=True, capture_output=True, text=True,
        ).stdout.strip()

    def cli(self, *args: str, expected: int = 0, engine: OksokoEngine | None = None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = cli_main(["--project", str(self.root), *args], engine=engine or self.engine)
        self.assertEqual(status, expected, stderr.getvalue())
        if status and not stdout.getvalue():
            return stderr.getvalue()
        self.assertEqual(stderr.getvalue(), "")
        return json.loads(stdout.getvalue())

    def test_save_list_remove_and_preserve_other_config(self) -> None:
        self.assertEqual(self.cli("agents", "fleet-list", "--json"), {"fleets": {}})
        self.assertEqual(self.cli("agents", "fleet-save", "review", "--member", "alpha@fake-model:high",
                                  "--member", "beta", "--json"),
                         {"fleet": "review", "members": ["alpha@fake-model:high", "beta"]})
        set_worker_limits(self.paths, max_parallel_workers=3)
        reader = self.reopen(read_only=True)
        self.assertEqual(reader.list_fleets(), {"review": ["alpha@fake-model:high", "beta"]})
        self.engine.save_fleet("review", ["beta"])
        self.engine.save_fleet("extra", ["alpha"])
        self.assertEqual(self.cli("agents", "fleet-remove", "review", "--json"), {"removed": "review"})
        self.assertEqual(self.reopen().list_fleets(), {"extra": ["alpha"]})
        self.assertEqual(load_global_config(self.paths).max_parallel_workers, 3)
        self.assertIn("Unknown fleet", self.cli("agents", "fleet-remove", "review", expected=1))

    def test_preview_reports_each_admission_dimension_with_no_project_writes(self) -> None:
        self.engine.save_fleet("review", ["alpha@fake-model:high", "alpha@fake-model:unsupported",
                                          "missing", "absent", "noauth", "paid", "exhausted", "beta"])
        self.engine.set_quota_snapshot(QuotaSnapshot("exhausted", Availability.EXHAUSTED, ttl_seconds=3600))
        self.engine.update_project_config(self.root, allowed_providers=["alpha", "missing", "noauth",
                                                                        "paid", "exhausted"])
        before_quotas = self.engine.store.list_quota_snapshots()
        before_db = self.paths.db_file.read_bytes()
        report = self.cli("agents", "fleet-preview", "review", "--json", engine=self.reopen(read_only=True))
        items = {item["spec"]: item for item in report["members"]}
        self.assertFalse(report["eligible"])
        self.assertTrue(items["alpha@fake-model:high"]["eligible"])
        self.assertFalse(items["alpha@fake-model:unsupported"]["model_effort_compatible"])
        self.assertFalse(items["missing"]["installed"])
        self.assertFalse(items["absent"]["allowlisted"])
        self.assertFalse(items["noauth"]["authenticated"])
        self.assertFalse(items["paid"]["billing_eligible"])
        self.assertFalse(items["exhausted"]["quota_eligible"])
        self.assertEqual(items["exhausted"]["quota_status"], "shared_pool_exhausted")
        self.assertTrue(items["beta"]["installed"])
        self.assertFalse(items["beta"]["allowlisted"])
        self.assertEqual(self.engine.store.list_quota_snapshots(), before_quotas)
        self.assertEqual(self.paths.db_file.read_bytes(), before_db)
        self.assertIsNone(self.engine.store.get_lease(self.project.project_id))
        self.assertFalse(self.alpha.calls)
        self.assertFalse(self.beta.calls)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_preview_can_probe_quota_without_persisting_the_result(self) -> None:
        self.engine.save_fleet("review", ["exhausted"])
        self.exhausted.set_quota_snapshot(QuotaSnapshot("exhausted", Availability.EXHAUSTED, ttl_seconds=3600))
        reader = self.reopen(read_only=True)
        cached = reader.preview_fleet_eligibility(self.root, "review")["members"][0]
        self.assertEqual(cached["quota_source"], "cached")
        self.assertEqual(cached["quota_status"], "stale_or_unknown")
        report = self.cli("agents", "fleet-preview", "review", "--probe", "--json", engine=reader)
        member, = report["members"]
        self.assertEqual(member["quota_source"], "probed")
        self.assertEqual(member["quota_status"], "shared_pool_exhausted")
        self.assertFalse(member["eligible"])
        self.assertIsNone(self.engine.store.get_quota_snapshot("exhausted"))

    def test_compare_from_pinned_base_with_checks_and_explicit_digest_apply(self) -> None:
        seen = []

        def run_first(request, _call):
            seen.append((request.working_dir, (request.working_dir / "solution.txt").read_text(encoding="utf-8")))
            # Move the project's branch without dirtying its checkout. The second candidate
            # must use the original commit even if HEAD has advanced.
            self.git("commit", "--no-gpg-sign", "--allow-empty", "-m", "Later commit")
            return FakeScriptStep(write_file=("solution.txt", "alpha\nsecond line\n"))

        def run_second(request, _call):
            seen.append((request.working_dir, (request.working_dir / "solution.txt").read_text(encoding="utf-8")))
            return FakeScriptStep(write_file=("solution.txt", "beta\n"))

        self.alpha._dynamic_handler = run_first
        self.beta._dynamic_handler = run_second
        self.engine.save_fleet("review", ["alpha@fake-model:high", "beta@fixture-model:low"])
        check_path = self.root.parent / "checks.json"
        check_path.write_text(json.dumps([{"id": "prefer-alpha", "argv": [
            sys.executable, "-c",
            "from pathlib import Path; p = Path('solution.txt'); "
            "ok = p.read_text().startswith('alpha'); p.write_text('check output'); raise SystemExit(not ok)",
        ]}]), encoding="utf-8")
        with patch("oksoko.core._COMPARISON_CHECKS", True):
            report = self.cli("deliverables", "compare", "--fleet", "review", "--prompt", "Update the solution.",
                              "--checks", str(check_path))  # JSON is also the default format here.
        first, second = report["candidates"]
        self.assertTrue(report["approval_required"])
        self.assertEqual(report["base_commit"], self.base)
        self.assertNotEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertEqual([text for _, text in seen], ["original\n", "original\n"])
        self.assertEqual(len({path for path, _ in seen}), 2)
        # The checkouts of the writers and of the checks stay.
        kept = {path: (path / "solution.txt").read_text(encoding="utf-8") for path, _ in seen}
        self.assertEqual(list(kept.values()), ["alpha\nsecond line\n", "beta\n"])
        checked = [path.with_name(f"{path.name}-checks") for path in kept]
        self.assertEqual([(path / "solution.txt").read_text(encoding="utf-8") for path in checked], ["check output"] * 2)
        listed = self.git("worktree", "list", "--porcelain").splitlines()
        self.assertEqual(sum(line.startswith("worktree ") for line in listed), 5)
        self.assertEqual(self.file.read_text(encoding="utf-8"), "original\n")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual((self.alpha.calls[0].model, self.alpha.calls[0].effort), ("fake-model", "high"))
        self.assertEqual((self.beta.calls[0].model, self.beta.calls[0].effort), ("fixture-model", "low"))
        for result, insertions, passed in ((first, 2, True), (second, 1, False)):
            self.assertEqual(result["status"], "succeeded")
            self.assertEqual(result["diff_stats"], {"files_changed": 1, "insertions": insertions,
                                                   "deletions": 1, "binary_files": 0})
            self.assertEqual(result["acceptance"]["passed"], passed)
            self.assertIn(Path(result["kept_checkout"]), kept)
            self.assertIn(Path(result["checks_checkout"]), checked)
            self.assertEqual(result["acceptance"]["bound_to"], result["manifest_sha256"])
            self.assertRegex(result["acceptance"]["digest"], "^[0-9a-f]{64}$")
            info = self.engine.inspect_deliverable(self.root, result["task_id"])
            self.assertTrue(info["verified"])
            self.assertEqual(info["manifest_sha256"], result["manifest_sha256"])
            self.assertEqual(info["manifest"]["base_ref"], self.base)
            self.assertEqual(self.engine.store.recorded_delivery_digest(self.project.project_id, result["task_id"]),
                             result["manifest_sha256"])
        self.assertIn("explicit user confirmation", self.cli("deliverables", "apply", first["task_id"], expected=1))
        self.assertIn("approved manifest SHA-256", self.cli("deliverables", "apply", first["task_id"],
                                                          "--confirm", expected=1))
        self.assertIn("manifest changed", self.cli("deliverables", "apply", first["task_id"], "--confirm",
                                                  "--expect-manifest-sha256", second["manifest_sha256"],
                                                  expected=1).lower())
        self.assertEqual(self.file.read_text(encoding="utf-8"), "original\n")
        applied = self.cli("deliverables", "apply", first["task_id"], "--confirm",
                           "--expect-manifest-sha256", first["manifest_sha256"], "--json")
        self.assertEqual(applied["applied_files"], ["solution.txt"])
        self.assertEqual(self.file.read_text(encoding="utf-8"), "alpha\nsecond line\n")

    def test_dirty_and_invalid_requests_leave_checkout_and_state_alone(self) -> None:
        with self.assertRaisesRegex(ValueError, "at least two"):
            self.engine.compare_worktree_patches(self.root, "Task", candidates=["alpha"])
        with self.assertRaisesRegex(ValueError, "either"):
            self.engine.compare_worktree_patches(self.root, "Task", candidates=["alpha", "beta"], fleet="review")
        self.file.write_text("user edit\n", encoding="utf-8")
        with self.assertRaisesRegex(GitError, "clean Git checkout"):
            self.engine.compare_worktree_patches(self.root, "Task", candidates=["alpha", "beta"])
        self.assertEqual(self.file.read_text(encoding="utf-8"), "user edit\n")
        self.assertIsNone(self.engine.store.get_lease(self.project.project_id))
        self.assertEqual(self.git("branch", "--list"), "* main")
        self.assertFalse(self.alpha.calls)
        with self.assertRaises(PolicyViolationError):
            self.engine.apply_deliverable(self.root, "anything", confirm=True)

    def test_blocked_candidate_does_not_get_replaced_and_other_candidates_run(self) -> None:
        self.alpha.enqueue(FakeScriptStep(write_file=("solution.txt", "alpha\n")))
        self.beta.enqueue(FakeScriptStep(write_file=("solution.txt", "beta\n")))
        self.engine.set_quota_snapshot(QuotaSnapshot("exhausted", Availability.EXHAUSTED, ttl_seconds=3600))
        report = self.engine.compare_worktree_patches(self.root, "Task", candidates=["exhausted", "alpha", "beta"])
        blocked, first, second = report["candidates"]
        self.assertEqual(blocked["status"], "blocked")
        self.assertIsNone(blocked["manifest_sha256"])
        self.assertEqual((first["status"], second["status"]), ("succeeded", "succeeded"))
        self.assertIsNone(first["acceptance"])
        self.assertEqual(len(self.alpha.calls), 1)
        self.assertEqual(len(self.beta.calls), 1)
        self.assertFalse(self.exhausted.calls)
        self.assertEqual(self.git("status", "--porcelain"), "")
