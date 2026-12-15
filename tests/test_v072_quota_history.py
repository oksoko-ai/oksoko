"""Regression tests for quota_history pool attribution and running-row retention."""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from oksoko.models import Availability, QuotaSnapshot, QuotaWindow
from oksoko.quota import history_quota_pool, quota_pool_aliases
from oksoko.store import StateStore

NOW = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)


def snap(name, *, seat, remaining, reset, observed=NOW, account="org-1"):
    return QuotaSnapshot(
        provider="codex", availability=Availability.AVAILABLE, observed_at=observed.isoformat(),
        source="official", auth_profile=name, account_scope=account, seat_scope=seat,
        quota_pool=f"codex:{name}",
        windows=(QuotaWindow("weekly", remaining_pct=remaining, reset_at=reset.isoformat()),),
    )


class HistoryPoolTests(unittest.TestCase):
    pools = {"codex-3": "codex:codex-3", "codex-4": "codex:codex-4"}
    families = {"codex-3": "codex", "codex-4": "codex"}

    def test_distinct_seats_with_stale_peer_are_not_merged(self):
        stale = snap("codex-3", seat="seat-a", remaining=40, reset=NOW + timedelta(days=3),
                     observed=NOW - timedelta(hours=1))
        fresh = snap("codex-4", seat="seat-b", remaining=80, reset=NOW + timedelta(days=3, minutes=46))
        # Documents the original defect in the shared alias function.
        self.assertTrue(quota_pool_aliases({"codex-3": stale, "codex-4": fresh}, self.pools, NOW, self.families))
        pool = history_quota_pool("codex-4", fresh, {"codex-3": stale}, self.pools, NOW, self.families)
        self.assertEqual(pool, "codex:codex-4")

    def test_shared_pool_is_still_coalesced(self):
        reset = NOW + timedelta(days=3)
        peer = snap("codex-3", seat="seat-a", remaining=40, reset=reset)
        for seat in ("seat-a", None):
            probed = snap("codex-4", seat=seat, remaining=40, reset=reset)
            if seat is None:
                peer = snap("codex-3", seat=None, remaining=40, reset=reset)
            pool = history_quota_pool("codex-4", probed, {"codex-3": peer}, self.pools, NOW, self.families)
            self.assertEqual(pool, "codex:codex-3")

    def test_independent_seat_deltas_are_reported_per_seat(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            stale = snap("codex-3", seat="seat-a", remaining=40, reset=NOW + timedelta(days=3),
                         observed=NOW - timedelta(hours=1))
            before = snap("codex-4", seat="seat-b", remaining=80, reset=NOW + timedelta(days=3, minutes=46))
            after = snap("codex-4", seat="seat-b", remaining=60, reset=NOW + timedelta(days=3, minutes=46),
                         observed=NOW + timedelta(minutes=1))
            pool = history_quota_pool("codex-4", before, {"codex-3": stale}, self.pools, NOW, self.families)
            store.record_quota_measurement("a1", task_id="", parent_task_id=None, profile_id="codex-4",
                                           provider="codex", quota_pool=pool, before=before,
                                           started_at=NOW.isoformat())
            store.finish_quota_measurement("a1", after=after, outcome="succeeded",
                                           finished_at=(NOW + timedelta(minutes=1)).isoformat())
            row, = store.list_quota_measurements(attempt_id="a1")
            self.assertEqual(row["quota_pool"], "codex:codex-4")
            self.assertEqual(row["comparison"]["changes"][0]["delta_pp"], -20)


class RunningRetentionTests(unittest.TestCase):
    def test_running_row_survives_pruning_and_can_finish(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            start = datetime(2026, 12, 15, 6, tzinfo=timezone.utc)
            with store.transaction() as tx:
                tx.execute("""INSERT INTO quota_history (attempt_id, task_id, profile_id, provider, started_at, outcome)
                              VALUES ('old-running', 't1', 'work', 'fixture', ?, 'running')""",
                           ((start - timedelta(days=1)).isoformat(),))
                tx.executemany(
                    """INSERT INTO quota_history (attempt_id, task_id, profile_id, provider, started_at, outcome)
                       VALUES (?, 't1', 'work', 'fixture', ?, 'succeeded')""",
                    ((f"a{i:03d}", (start + timedelta(seconds=i)).isoformat()) for i in range(10)),
                )
            self.assertEqual(store.prune_quota_measurements(keep=3), 7)
            with store.transaction() as tx:
                ids = {r[0] for r in tx.execute("SELECT attempt_id FROM quota_history")}
            self.assertEqual(ids, {"old-running", "a007", "a008", "a009"})
            store.finish_quota_measurement("old-running", after=None, outcome="interrupted",
                                           finished_at=start.isoformat())
            row, = store.list_quota_measurements(attempt_id="old-running")
            self.assertEqual(row["outcome"], "interrupted")


if __name__ == "__main__":
    unittest.main()
