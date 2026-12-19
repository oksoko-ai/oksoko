"""A return to the initial identity must not hide changes inside a pool interval."""
from datetime import datetime, timedelta, timezone
import unittest

from oksoko.quota_history import compare_snapshots
from oksoko.quota_reporting import report


def make_row(index, binding="A", profile="work", source="fixture"):
    start = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=2 * index)
    end = start + timedelta(seconds=1)
    def point(when, pct):
        return dict(pool="pool", provider="fixture", profile=profile, source=source,
                    binding=binding, model_scope="m", observed_at=when.isoformat(),
                    availability="available", ttl_seconds=60, fresh_until=None,
                    windows=[dict(name="day", remaining_pct=pct, invalid_reset=False,
                                  reset_at="2026-01-02T00:00:00+00:00")])
    before = point(start, 90 - 5 * index)
    after = point(end, 85 - 5 * index)
    return dict(attempt_id=str(index), provider="fixture", profile_id=profile,
                project_id="project", quota_pool="pool", started_at=start.isoformat(),
                finished_at=end.isoformat(), outcome="succeeded", before=before, after=after,
                comparison=compare_snapshots(before, after, started=start, now=end))


class MixedIntervalTests(unittest.TestCase):
    def test_repeated_endpoint_does_not_mask_incompatible_middle(self):
        for changed in ({"binding": "B"}, {"profile": "other"}, {"source": "other"}):
            with self.subTest(changed=changed):
                rows = [make_row(0, "A"), make_row(1, **changed), make_row(2, "A")]
                result = report("demo", rows)
                detail = result["breakdowns"]["pool"][0]["intervals"][0]
                self.assertEqual(detail["changes"], [])
                self.assertIn("incompatible_scope", detail["signals"])
                pool = result["pools"][0]
                self.assertEqual(pool["changes"], [])
                self.assertIn("incompatible_scope", pool["signals"])
                self.assertEqual(pool["attempt_count"], 3)

    def test_compatible_interval_remains_measurable(self):
        rows = [dict(make_row(i), attempt_model=f"model-{i}") for i in range(3)]
        result = report("demo", rows + [rows[1]])
        pool = result["pools"][0]
        self.assertEqual(pool["changes"][0]["delta_pp"], -15)
        self.assertEqual(pool["attempt_count"], 3)
        self.assertEqual(pool["changes"], result["breakdowns"]["pool"][0]["intervals"][0]["changes"])
