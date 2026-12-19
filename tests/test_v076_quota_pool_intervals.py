"""Offline tests for per-pool interval aggregation of quota measurements."""

import unittest
from dataclasses import replace
from datetime import datetime, timezone

from oksoko.models import Availability, QuotaSnapshot, QuotaWindow
from oksoko.quota_history import aggregate_measurements, compare_snapshots, quota_evidence

RESET = "2026-12-15T12:00:00+00:00"


def snap(remaining, observed, pool="p1", reset=RESET):
    windows = () if remaining is None and reset is None else (QuotaWindow("day", remaining_pct=remaining, reset_at=reset),)
    return QuotaSnapshot(
        provider="fixture", availability=Availability.AVAILABLE, observed_at=observed,
        source="official", auth_profile="work", quota_pool=pool, windows=windows,
    )


def row(attempt, pool, start, end, before, after):
    started = datetime.fromisoformat(start)
    finished = datetime.fromisoformat(end)
    return {
        "attempt_id": attempt, "quota_pool": pool, "started_at": start, "finished_at": end,
        "before": quota_evidence(before), "after": quota_evidence(after),
        "comparison": compare_snapshots(before, after, started=started, now=finished),
    }


def interval(attempt, pool, start_min, end_min, before_pct, after_pct):
    """Attempt on 2026-12-15 between 10:<start_min> and 10:<end_min> UTC."""
    s, e = f"2026-12-15T10:{start_min:02d}:00+00:00", f"2026-12-15T10:{end_min:02d}:00+00:00"
    return row(attempt, pool, s, e,
               snap(before_pct, f"2026-12-15T10:{start_min:02d}:00+00:00", pool),
               snap(after_pct, f"2026-12-15T10:{end_min:02d}:00+00:00", pool))


class QuotaPoolIntervalTests(unittest.TestCase):
    def test_overlapping_attempts_use_one_outer_interval(self):
        rows = [interval("a1", "p1", 0, 10, 90, 80), interval("a2", "p1", 5, 20, 85, 70)]
        pool, = aggregate_measurements(rows)["pools"]
        self.assertEqual(pool["attempt_count"], 2)
        change, = pool["changes"]
        # Outer interval is 90 -> 70, not 10 + 15 summed deltas.
        self.assertEqual((change["before_pct"], change["after_pct"]), (90, 70))
        self.assertEqual(change["delta_pp"], -20)
        self.assertEqual(change["decrease_pp"], 20)
        self.assertEqual(pool["signals"], ["external_or_shared_pool_change"])

    def test_duplicate_attempt_id_is_counted_once(self):
        first = interval("a1", "p1", 0, 10, 90, 80)
        rows = [first, dict(first), interval("a2", "p1", 12, 20, 80, 75)]
        pool, = aggregate_measurements(rows)["pools"]
        self.assertEqual(pool["attempt_count"], 2)
        self.assertEqual(pool["changes"][0]["decrease_pp"], 15)
        only, = aggregate_measurements([first, dict(first)])["pools"]
        self.assertEqual(only["attempt_count"], 1)
        self.assertEqual(only["changes"][0]["delta_pp"], -10)

    def test_separate_pools_stay_separate(self):
        rows = [interval("a1", "p1", 0, 10, 90, 80), interval("a2", "p2", 2, 12, 50, 45),
                interval("a3", "p1", 11, 20, 80, 78)]
        pools = {p["quota_pool"]: p for p in aggregate_measurements(rows)["pools"]}
        self.assertEqual(set(pools), {"p1", "p2"})
        self.assertEqual(pools["p1"]["attempt_count"], 2)
        self.assertEqual(pools["p1"]["changes"][0]["delta_pp"], -12)
        self.assertEqual(pools["p2"]["attempt_count"], 1)
        self.assertEqual(pools["p2"]["changes"][0]["delta_pp"], -5)

    def test_reset_suppresses_comparison(self):
        # The outer endpoints alone look like ordinary consumption.
        rows = [interval("a1", "p1", 0, 10, 90, 80), interval("a2", "p1", 12, 20, 80, 100),
                interval("a3", "p1", 21, 30, 100, 70)]
        pool, = aggregate_measurements(rows)["pools"]
        self.assertEqual(pool["changes"], [])
        self.assertEqual(pool["signals"], ["external_or_shared_pool_change", "reset"])

    def test_increase_between_attempts_is_not_counted_as_consumption(self):
        rows = [interval("a1", "p1", 0, 10, 90, 60),
                interval("a2", "p1", 12, 20, 100, 70)]
        pool, = aggregate_measurements(rows)["pools"]
        self.assertEqual(pool["changes"], [])
        self.assertIn("reset", pool["signals"])

    def test_repeated_timestamp_with_conflicting_percentages_is_ambiguous(self):
        rows = [interval("a1", "p1", 0, 10, 90, 80),
                interval("a2", "p1", 10, 20, 79, 70)]
        pool, = aggregate_measurements(rows)["pools"]
        self.assertEqual(pool["changes"], [])
        self.assertIn("ambiguous_window", pool["signals"])

    def test_missing_window_in_middle_preserves_continuous_window(self):
        def observation(minute, weekly, short):
            timestamp = f"2026-12-15T10:{minute:02d}:00+00:00"
            windows = [QuotaWindow("7d", remaining_pct=weekly, reset_at=RESET)]
            if short is not None:
                windows.append(QuotaWindow("5h", remaining_pct=short, reset_at=RESET))
            return replace(snap(weekly, timestamp), windows=tuple(windows))

        for middle_after in (None, 65):
            with self.subTest(middle_after=middle_after):
                pairs = [(observation(0, 90, 80), observation(5, 85, 75)),
                         (observation(10, 84, None), observation(15, 80, middle_after)),
                         (observation(20, 79, 64 if middle_after is not None else 90), observation(25, 75, 60))]
                rows = [row(f"a{i}", "p1", before.observed_at, after.observed_at, before, after)
                        for i, (before, after) in enumerate(pairs)]
                pool, = aggregate_measurements(rows)["pools"]
                self.assertEqual(pool["attempt_count"], 3)
                self.assertIn("window_missing", pool["signals"])
                self.assertEqual([(change["window"], change["delta_pp"]) for change in pool["changes"]],
                                 [("7d", -15)])

    def test_missing_intermediate_percentage_preserves_other_windows(self):
        def observation(minute, short, weekly):
            timestamp = f"2026-12-15T10:{minute:02d}:00+00:00"
            windows = (QuotaWindow("5h", remaining_pct=short, reset_at=RESET),
                       QuotaWindow("7d", remaining_pct=weekly, reset_at=RESET))
            return replace(snap(weekly, timestamp), windows=windows)

        for middle_after in (None, 65):
            with self.subTest(middle_after=middle_after):
                pairs = [(observation(0, 80, 90), observation(5, 75, 85)),
                         (observation(10, None, 84), observation(15, middle_after, 80)),
                         (observation(20, 64, 79), observation(25, 60, 75))]
                rows = [row(f"a{i}", "p1", before.observed_at, after.observed_at, before, after)
                        for i, (before, after) in enumerate(pairs)]
                pool, = aggregate_measurements(rows)["pools"]
                self.assertIn("window_missing", pool["signals"])
                self.assertEqual([(change["window"], change["delta_pp"]) for change in pool["changes"]],
                                 [("7d", -15)])

    def test_missing_measurements_remain_unknown(self):
        missing = row("a1", "p1", "2026-12-15T10:00:00+00:00", "2026-12-15T10:10:00+00:00",
                      snap(90, "2026-12-15T10:00:00+00:00"), None)
        pool, = aggregate_measurements([missing])["pools"]
        self.assertEqual(pool["changes"], [])
        self.assertEqual(pool["signals"], ["missing"])
        unknown_pct = interval("a2", "p2", 0, 10, None, 80)
        pool2, = aggregate_measurements([unknown_pct])["pools"]
        self.assertEqual(pool2["changes"], [])
        self.assertIn("percentage_missing", pool2["signals"])


if __name__ == "__main__":
    unittest.main()
