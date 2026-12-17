import io
import unittest
from contextlib import redirect_stdout

from oksoko.quota_history import breakdown_measurements
from oksoko.quota_reporting import display_history, report


def point(pool="p", profile="a", model="m", binding="b", pct=90.0, at="2026-01-01T00:00:%02d+00:00", sec=0):
    return {"provider": "alpha", "pool": pool, "profile": profile, "model_scope": model, "binding": binding,
            "observed_at": at % sec, "source": "s", "ttl_seconds": 600, "fresh_until": None,
            "availability": "available",
            "windows": [{"name": "w", "remaining_pct": pct, "reset_at": "2027-01-01T00:00:00+00:00",
                         "invalid_reset": False}]}


def row(aid, outcome="succeeded", start=1, end=2, before=None, after=None, project="prj", pool="p",
        profile="a", provider="alpha", pcts=(90.0, 85.0)):
    before = point(pool=pool, profile=profile, sec=start, pct=pcts[0]) if before is None else before
    after = point(pool=pool, profile=profile, sec=end, pct=pcts[1]) if after is None else after
    return {"attempt_id": aid, "task_id": "t" + aid, "parent_task_id": None, "profile_id": profile,
            "provider": provider, "quota_pool": pool, "started_at": "2026-01-01T00:00:%02d+00:00" % start,
            "finished_at": "2026-01-01T00:00:%02d+00:00" % end if outcome != "running" else None,
            "outcome": outcome, "before": before or None, "after": after or None, "project_id": project,
            "comparison": {"changes": [], "signals": [] if after else ["missing"]}}


def entry(result, dimension, key):
    return next(e for e in result[dimension] if e["key"] == key)


class BreakdownTests(unittest.TestCase):
    def test_all_dimensions_and_unique_attempts(self):
        rows = [row("1"), row("1"), row("2", start=3, end=4, pcts=(85.0, 80.0))]
        result = report("r", rows)
        self.assertIn("pools", result)
        self.assertEqual(set(result["breakdowns"]), {"project", "provider", "profile", "model", "pool"})
        item = entry(result["breakdowns"], "pool", "p")
        self.assertEqual(item["attempt_count"], 2)
        self.assertEqual(len(item["intervals"]), 1)
        self.assertEqual(item["intervals"][0]["changes"][0]["decrease_pp"], 10.0)

    def test_unknowns_fail_closed(self):
        rows = [row("1", project=None, pool=None, profile="")]
        result = breakdown_measurements([dict(rows[0], before=None, after=None,
                                              comparison={"changes": [], "signals": ["missing"]})])
        self.assertIn("unknown_project", entry(result, "project", "unknown")["signals"])
        self.assertIn("unknown_pool", entry(result, "provider", "alpha")["signals"])
        self.assertEqual(entry(result, "model", "unknown")["missing_before"], 1)
        self.assertEqual(entry(result, "pool", "unknown")["intervals"][0]["changes"], [])

    def test_one_project_with_two_pools_keeps_both_intervals(self):
        result = breakdown_measurements([row("1", pool="p"), row("2", pool="q")])
        project = entry(result, "project", "prj")
        self.assertEqual({p["quota_pool"]: (p["attempt_count"], p["changes"][0]["decrease_pp"])
                          for p in project["intervals"]}, {"p": (1, 5.0), "q": (1, 5.0)})

    def test_model_uses_attempt_not_quota_scope(self):
        observed = row("a")
        result = breakdown_measurements([dict(observed, attempt_model="actual"), row("b")])
        self.assertEqual([x["key"] for x in result["model"]], ["actual", "unknown"])

    def test_no_cross_binding_comparison(self):
        rows = [row("1"), row("2", start=3, end=4, after=point(binding="other", sec=4, pct=80.0))]
        rows[1]["comparison"] = {"changes": [], "signals": ["scope_changed"]}
        item = entry(breakdown_measurements(rows), "pool", "p")
        self.assertIn("incompatible_scope", item["signals"])
        self.assertEqual(item["intervals"][0]["changes"], [])

    def test_reset_is_not_compared(self):
        rows = [row("1", pcts=(10.0, 95.0))]
        rows[0]["comparison"] = {"changes": [], "signals": ["reset"]}
        item = entry(breakdown_measurements(rows), "pool", "p")
        self.assertEqual(item["intervals"][0]["changes"], [])
        self.assertIn("reset", item["intervals"][0]["signals"])

    def test_incomplete_outcomes_remain_visible(self):
        rows = [row("1", "failed"), row("2", "canceled", start=3, end=4),
                row("3", "interrupted", start=5, end=6), row("4", "running", start=7, after=False)]
        rows[3]["after"] = None
        item = entry(breakdown_measurements(rows), "profile", "a")
        self.assertEqual(item["outcomes"], {"failed": 1, "canceled": 1, "interrupted": 1, "running": 1})
        self.assertEqual(item["missing_after"], 1)
        self.assertEqual(item["incomplete"], 2)

    def test_projects_are_not_summed(self):
        rows = [row("1", project="x"), row("2", project="y", start=3, end=4)]
        result = breakdown_measurements(rows)
        self.assertEqual([e["attempt_count"] for e in result["project"]], [1, 1])
        self.assertEqual(entry(result, "pool", "p")["attempt_count"], 2)

    def test_display_is_safe_and_old_history_works(self):
        out = io.StringIO()
        with redirect_stdout(out):
            display_history(report("r", [row("1", "failed")]))
            display_history({"measurement_count": 0, "attempts": []})
        text = out.getvalue()
        self.assertIn("By project: prj: 1 attempts (failed=1)", text)


if __name__ == "__main__":
    unittest.main()
