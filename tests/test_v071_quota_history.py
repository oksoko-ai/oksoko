"""Offline tests for runtime quota history measurements."""

import tempfile
import unittest
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from datetime import datetime, timedelta, timezone

from oksoko.models import Availability, QuotaSnapshot, QuotaWindow
from oksoko.quota_history import compare_snapshots, quota_evidence
from oksoko.store import StateStore
from oksoko.core import OksokoEngine
from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import resolve_paths
import os
from unittest.mock import patch
import test_second_remediation as fixtures


class QuotaHistoryTests(unittest.TestCase):
    git = fixtures.SecondRemediationTests.git

    def snapshot(self, remaining, *, observed="2026-12-15T10:00:00+00:00", pool="p1", reset="2026-12-15T12:00:00+00:00"):
        return QuotaSnapshot(
            provider="fixture", availability=Availability.AVAILABLE, observed_at=observed,
            source="official", auth_profile="work", quota_pool=pool,
            windows=(QuotaWindow("day", remaining_pct=remaining, reset_at=reset),),
        )

    def test_evidence_is_allowlisted_and_delta_uses_percentage_points(self):
        evidence = quota_evidence(self.snapshot(90))
        self.assertEqual(evidence["windows"][0]["remaining_pct"], 90)
        self.assertNotIn("error_message", evidence)
        self.assertNotIn("raw", evidence)
        now = datetime(2026, 12, 15, 10, 2, tzinfo=timezone.utc)
        delta = compare_snapshots(self.snapshot(90), self.snapshot(85, observed="2026-12-15T10:01:00+00:00"), now=now)
        self.assertEqual(delta["changes"][0]["delta_pp"], -5)
        self.assertIn("external_or_shared_pool_change", delta["signals"])

    def test_unchanged_quota_does_not_report_a_shared_pool_change(self):
        now = datetime(2026, 12, 15, 10, 2, tzinfo=timezone.utc)
        before = self.snapshot(90)
        after = self.snapshot(90, observed="2026-12-15T10:01:00+00:00")
        result = compare_snapshots(before, after, now=now)
        self.assertEqual(result["changes"][0]["delta_pp"], 0)
        self.assertEqual(result["signals"], [])

    def test_missing_stale_reset_pool_and_incomplete_states_are_distinguished(self):
        now = datetime(2026, 12, 15, 10, 2, tzinfo=timezone.utc)
        self.assertIn("missing", compare_snapshots(None, self.snapshot(50), now=now)["signals"])
        stale = self.snapshot(50, observed="2020-01-01T00:00:00+00:00")
        self.assertIn("before_stale", compare_snapshots(stale, self.snapshot(40), now=now)["signals"])
        self.assertIn("pool_changed", compare_snapshots(self.snapshot(50), self.snapshot(40, pool="p2"), now=now)["signals"])
        self.assertIn("reset", compare_snapshots(self.snapshot(50), self.snapshot(100, reset="2026-12-16T00:00:00+00:00"), now=now)["signals"])

    def test_store_is_idempotent_and_retention_is_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            store.record_quota_measurement("a1", task_id="t1", parent_task_id=None, profile_id="work",
                                           provider="fixture", quota_pool="p1", before=self.snapshot(90),
                                           started_at="2026-12-15T10:00:00+00:00")
            store.finish_quota_measurement("a1", after=self.snapshot(85), outcome="succeeded",
                                           finished_at="2026-12-15T10:01:00+00:00")
            store.record_quota_measurement("a1", task_id="t1", parent_task_id=None, profile_id="work",
                                           provider="fixture", quota_pool="p1", before=self.snapshot(90),
                                           started_at="2026-12-15T10:00:00+00:00")
            rows = store.list_quota_measurements(task_id="t1")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["outcome"], "succeeded")
            self.assertEqual(store.prune_quota_measurements(keep=0), 1)
            self.assertEqual(store.list_quota_measurements(), [])

    def test_invalid_persisted_observation_preserves_other_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            for attempt in ("healthy", "incomplete"):
                store.record_quota_measurement(
                    attempt, task_id="t1", parent_task_id=None, profile_id="work", provider="fixture",
                    quota_pool="p1", before=self.snapshot(90), started_at="2026-12-15T10:00:00+00:00",
                )
                store.finish_quota_measurement(
                    attempt, after=self.snapshot(85, observed="2026-12-15T10:01:00+00:00"),
                    outcome="succeeded", finished_at="2026-12-15T10:01:00+00:00",
                )
            for invalid in ("[", '{"windows":[null]}', '{"windows":[],"ttl_seconds":"old"}'):
                with self.subTest(invalid=invalid):
                    with store.transaction() as tx:
                        tx.execute("UPDATE quota_history SET after_json = ? WHERE attempt_id = 'incomplete'",
                                   (invalid,))
                    rows = {row["attempt_id"]: row for row in store.list_quota_measurements()}
                    healthy = rows["healthy"]["comparison"]
                    self.assertEqual(healthy["changes"][0]["delta_pp"], -5)
                    self.assertIsNone(rows["incomplete"]["after"])
                    comparison = rows["incomplete"]["comparison"]
                    self.assertEqual(comparison["changes"], [])
                    self.assertIn("invalid_after_observation", comparison["signals"])

    def test_record_prunes_oversized_history_and_keeps_new_measurement(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            start = datetime(2026, 12, 15, 6, tzinfo=timezone.utc)
            with store.transaction() as tx:
                tx.executemany(
                    """INSERT INTO quota_history (attempt_id, task_id, profile_id, provider, started_at, outcome)
                       VALUES (?, 't1', 'work', 'fixture', ?, 'succeeded')""",
                    ((f"a{index:05d}", (start + timedelta(seconds=index)).isoformat()) for index in range(10001)),
                )
            store.record_quota_measurement(
                "new", task_id="t1", parent_task_id=None, profile_id="work", provider="fixture",
                quota_pool="p1", before=self.snapshot(90), started_at="2026-12-15T10:00:00+00:00",
            )
            store.finish_quota_measurement(
                "new", after=self.snapshot(85), outcome="succeeded", finished_at="2026-12-15T10:01:00+00:00",
            )
            with store.transaction() as tx:
                self.assertEqual(tx.execute("SELECT count(*) FROM quota_history").fetchone()[0], 10000)
                self.assertEqual(tx.execute("SELECT min(attempt_id) FROM quota_history").fetchone()[0], "a00002")
            row, = store.list_quota_measurements(attempt_id="new")
            self.assertEqual(row["outcome"], "succeeded")

    def test_schema_seven_database_gets_additive_table_and_concurrent_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "legacy.db"
            StateStore(db)
            connection = sqlite3.connect(db)
            connection.execute("DROP TABLE quota_history")
            connection.close()
            store = StateStore(db)
            check = store._connect()
            try:
                self.assertTrue(check.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='quota_history'"
                ).fetchone())
            finally:
                check.close()

            def write(index):
                store.record_quota_measurement(
                    f"a{index}", task_id=f"t{index}", parent_task_id=None, profile_id="work",
                    provider="fixture", quota_pool="p1", before=self.snapshot(90),
                    started_at=f"2026-12-15T10:00:{index:02d}+00:00",
                )

            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(write, range(8)))
            self.assertEqual(len(store.list_quota_measurements()), 8)

    def test_core_records_before_and_after_for_an_actual_adapter_call(self):
        fixtures.SecondRemediationTests.setUp(self)
        self.addCleanup(fixtures.SecondRemediationTests.tearDown, self)
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root), "PATH": os.defpath}, clear=True))
        paths = resolve_paths(self.root / "state")
        adapter = FakeAdapter("fixture")
        engine = OksokoEngine(paths=paths, registry=AdapterRegistry([adapter]))
        engine.init_project(self.repo, allowed_providers=["fixture"], auto_failover=False)
        outcome = engine.run_managed_task(project_path=self.repo, prompt="Inspect fixture", director_provider="fixture")
        rows = engine.store.list_quota_measurements(task_id=outcome.task.task_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["attempt_id"], engine.store.list_attempts(outcome.task.task_id)[0]["attempt_id"])
        self.assertIsNotNone(rows[0]["before"])
        self.assertIsNotNone(rows[0]["after"])
        self.assertEqual(rows[0]["outcome"], "succeeded")
        with engine.store.transaction() as tx:
            tx.execute("UPDATE attempts SET model = ? WHERE attempt_id = ?", ("selected", rows[0]["attempt_id"]))
        global_row, = engine.store.list_quota_measurements()
        self.assertEqual(global_row["project_id"], outcome.task.project_id)
        self.assertEqual(global_row["attempt_model"], "selected")


if __name__ == "__main__":
    unittest.main()
