"""Exercise durable quota observations across the public execution paths."""

import io
import json
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from oksoko.adapters.fake import FakeScriptStep
from oksoko.cli import main
from oksoko.models import Availability, QuotaSnapshot, QuotaWindow
from oksoko.quota_history import compare_snapshots, quota_evidence
from oksoko.quota_reporting import report, work_history
from test_v068_council_command import CouncilCommandCase
import test_work_panel as work_fixtures


class ReportTests(CouncilCommandCase):
    def cli(self, *args, expected=0):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["--project", str(self.repo), "--json", *args], engine=self.engine), expected)
        return json.loads(out.getvalue())

    def test_council_failed_member_and_retry_have_distinct_attempts(self):
        self.gamma.enqueue(FakeScriptStep(returncode=1, stderr="failure"))
        result = self.council("run", "Review")
        initial = result["quota_history"]
        self.assertEqual(initial["measurement_count"], 4)
        self.assertIn("failed", [row["outcome"] for row in initial["attempts"]])
        self.gamma.enqueue(FakeScriptStep(returncode=1, stderr="second failure"))
        retried = self.council("retry", result["id"], expected=1)
        self.assertEqual(retried["quota_history"]["measurement_count"], 5)
        with patch.object(self.engine.registry, "safe_probe_quota") as probe:
            saved = self.cli("quota", "history", result["id"])
            probe.assert_not_called()
        self.assertEqual(saved, retried["quota_history"])

    def test_team_uses_project_bound_history_and_child_tasks_once(self):
        result = self.cli("run", "--agent", "alpha", "--mode", "team", "--delegate", "beta:review", "Check")
        saved = self.cli("quota", "history", result["task_id"])
        self.assertEqual(saved, result["quota_history"])
        self.assertEqual(saved["measurement_count"], 2)
        self.assertIn(result["task_id"], {r["parent_task_id"] for r in saved["attempts"]})
        other = self.repo.parent / "other"
        other.mkdir()
        self.engine.init_project(other, allowed_providers=["alpha"])
        self.repo = other
        self.assertEqual(self.cli("quota", "history")["measurement_count"], 0)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--project", str(other), "quota", "history", result["task_id"]],
                                  engine=self.engine), 1)

    def test_telemetry_failure_does_not_fail_a_task(self):
        with patch.object(self.engine.store, "finish_quota_measurement", side_effect=RuntimeError):
            result = self.cli("run", "--agent", "alpha", "Review")
        self.assertEqual(result["status"], "succeeded")
        saved = self.cli("quota", "history", result["task_id"])
        self.assertEqual(len(saved["missing_end"]), 1)
        self.assertEqual(saved["pools"][0]["changes"], [])
        self.assertIn("incomplete_interrupted_or_in_flight", saved["pools"][0]["signals"])


class WorkflowTests(unittest.TestCase):
    setUp = work_fixtures.WorkPanelTests.setUp
    make_service = work_fixtures.WorkPanelTests.make_service
    execute = work_fixtures.WorkPanelTests.execute

    def test_tournament_candidates_judges_and_final_step(self):
        service = self.make_service()
        job = service.submit(None, work_fixtures.WorkPanelTests.data(mode="tournament"))
        self.execute(service, job)
        result = work_history(service, job["id"])
        rows = result["attempts"]
        self.assertEqual(len(rows), len({row["attempt_id"] for row in rows}))
        self.assertGreaterEqual(len(rows), 4)
        self.assertTrue(any(row["stage"].startswith("judge") for row in rows))


class ComparisonTests(unittest.TestCase):
    def test_no_unsafe_delta_and_no_duplicate_pool_arithmetic(self):
        start = "2026-12-15T10:00:00Z"
        end = "2026-12-15T10:01:00Z"
        now = datetime(2026, 12, 15, 10, 1, tzinfo=timezone.utc)
        before = QuotaSnapshot("fixture", Availability.AVAILABLE, observed_at=start, quota_pool="shared",
                               error_message="private response", account_scope="private account",
                               windows=tuple(QuotaWindow(k, 90) for k in ["5h", "7d", "30d"]))
        after = replace(before, observed_at=end, windows=tuple(replace(w, remaining_pct=85) for w in before.windows))
        self.assertNotIn("private", json.dumps(quota_evidence(before)))
        for invalid in (None, replace(after, quota_pool="other"), replace(after, account_scope="switched"),
                        replace(after, observed_at="2020-05-05T01:00:00Z"), replace(after, source="other"),
                        replace(after, windows=tuple(replace(w, reset_at=end) for w in after.windows))):
            self.assertEqual(compare_snapshots(before, invalid, now=now)["changes"], [])
        comparison = compare_snapshots(before, after, now=now)
        self.assertIn("external_or_shared_pool_change", comparison["signals"])
        row = dict(task_id="one", attempt_id="a", quota_pool="shared", started_at=start, finished_at=end,
                   before=quota_evidence(before), after=quota_evidence(after), comparison=comparison)
        child = dict(row, task_id="two", attempt_id="b", parent_task_id="one")
        result = report("one", [row, child, row])
        self.assertEqual(result["measurement_count"], 2)
        pool, = result["pools"]
        self.assertEqual({x["window"]: x["decrease_pp"] for x in pool["changes"]},
                         {"5h": 5, "7d": 5, "30d": 5})

    def test_legacy_stage_metrics_do_not_conflate_accounts_or_windows(self):
        from oksoko.work_execution import _observation_delta

        now = datetime.now(timezone.utc)
        reset = (now + timedelta(hours=1)).isoformat()
        before = QuotaSnapshot("one", Availability.AVAILABLE, quota_pool="p", account_scope="a",
                               observed_at=(now - timedelta(seconds=2)).isoformat(),
                               windows=(QuotaWindow("5h", 90, reset_at=reset),))
        after = replace(before, observed_at=now.isoformat(), windows=(QuotaWindow("5h", 85, reset_at=reset),))
        self.assertEqual(_observation_delta(before, after), 5)
        self.assertIsNone(_observation_delta(before, replace(after, account_scope="b")))
        self.assertIsNone(_observation_delta(before, replace(after, seat_scope="b")))
        self.assertFalse(compare_snapshots(before, before)["changes"])
        week = (QuotaWindow("7d", 95, reset_at=reset),)
        self.assertIsNone(_observation_delta(replace(before, windows=before.windows + week),
                                             replace(after, windows=after.windows + week)))
