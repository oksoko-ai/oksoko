"""Tests for MAX_QUOTA routing, Quota Reserve, Proactive Handover, and error classification."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.base import classify_cli_error
from oksoko.adapters.codex import parse_codex_rate_limits_response
from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine
from oksoko.models import AgentProfile, Availability, ErrorKind, QuotaSnapshot, QuotaWindow, TaskPriority, TaskStatus
from oksoko.observability import EVENT_CATALOG
from oksoko.quota import QuotaRouter


class TestQuotaAndRouting(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)
        self.now_iso = self.now.strftime("%Y-%m-%dT%H:%M:%SZ")
        self.router = QuotaRouter(
            GlobalConfig(
                provider_priority=["claude", "codex", "agy"],
                proactive_warn_pct=20.0,
                proactive_soft_stop_pct=10.0,
                proactive_handover_pct=5.0,
            )
        )

    def _snap(
        self,
        provider: str,
        windows: list[QuotaWindow],
        *,
        availability: Availability = Availability.AVAILABLE,
        observed_at: str | None = None,
        ttl_seconds: int = 300,
    ) -> QuotaSnapshot:
        return QuotaSnapshot(
            provider=provider,
            availability=availability,
            observed_at=observed_at or self.now_iso,
            ttl_seconds=ttl_seconds,
            source="test",
            confidence="high",
            windows=tuple(windows),
        )

    def test_max_quota_uses_bottleneck_across_short_and_long_windows(self) -> None:
        # Claude has 90% on 5h window, but only 15% on weekly window -> bottleneck is 15%
        snaps = {
            "claude": self._snap(
                "claude",
                [
                    QuotaWindow("5h", remaining_pct=90.0),
                    QuotaWindow("7d", remaining_pct=15.0),
                ],
            ),
            "codex": self._snap("codex", [QuotaWindow("5h", remaining_pct=55.0)]),
            "agy": self._snap("agy", [QuotaWindow("daily", remaining_pct=40.0)]),
        }
        dec = self.router.select_provider(
            allowed_providers=["claude", "codex", "agy"],
            available_adapters={"claude", "codex", "agy"},
            snapshots=snaps,
            now=self.now,
        )
        self.assertEqual(dec.selected_provider, "codex")
        self.assertTrue(dec.estimated_comparison)

    def test_quota_reserve_protects_normal_tasks_and_unlocks_for_critical(self) -> None:
        snaps = {
            "claude": self._snap("claude", [QuotaWindow("5h", remaining_pct=25.0)]),
            "codex": self._snap("codex", [QuotaWindow("5h", remaining_pct=18.0)]),
        }
        reserves = {"claude": 20.0, "codex": 0.0}

        # Normal priority: claude usable=5%, codex usable=18% -> picks codex!
        dec_normal = self.router.select_provider(
            allowed_providers=["claude", "codex"],
            available_adapters={"claude", "codex"},
            snapshots=snaps,
            priority=TaskPriority.NORMAL,
            project_reserves=reserves,
            now=self.now,
        )
        self.assertEqual(dec_normal.selected_provider, "codex")

        # Critical priority: claude unlocks reserve (usable=25%) -> picks claude!
        dec_critical = self.router.select_provider(
            allowed_providers=["claude", "codex"],
            available_adapters={"claude", "codex"},
            snapshots=snaps,
            priority=TaskPriority.CRITICAL,
            project_reserves=reserves,
            now=self.now,
        )
        self.assertEqual(dec_critical.selected_provider, "claude")

        # If claude is at 15% with 20% reserve and codex is exhausted:
        # Normal task gets None (held for critical!), Critical task gets claude!
        snaps_tight = {
            "claude": self._snap("claude", [QuotaWindow("5h", remaining_pct=15.0)]),
            "codex": self._snap("codex", [], availability=Availability.EXHAUSTED),
        }
        self.assertIsNone(
            self.router.select_provider(
                allowed_providers=["claude", "codex"],
                available_adapters={"claude", "codex"},
                snapshots=snaps_tight,
                priority=TaskPriority.NORMAL,
                project_reserves={"claude": 20.0},
                now=self.now,
            ).selected_provider
        )
        self.assertEqual(
            self.router.select_provider(
                allowed_providers=["claude", "codex"],
                available_adapters={"claude", "codex"},
                snapshots=snaps_tight,
                priority=TaskPriority.CRITICAL,
                project_reserves={"claude": 20.0},
                now=self.now,
            ).selected_provider,
            "claude",
        )

    def test_unknown_and_stale_quota_never_beats_fresh_known_and_falls_back_honestly(self) -> None:
        stale_iso = (self.now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        snaps = {
            "claude": QuotaSnapshot(
                provider="claude",
                availability=Availability.UNKNOWN,
                observed_at=self.now_iso,
                confidence="unknown",
            ),
            "codex": self._snap(
                "codex", [QuotaWindow("5h", remaining_pct=95.0)], observed_at=stale_iso, ttl_seconds=60
            ),
            "agy": self._snap("agy", [QuotaWindow("daily", remaining_pct=35.0)]),
        }
        # Fresh known agy (35%) beats unknown claude and stale codex!
        dec = self.router.select_provider(
            allowed_providers=["claude", "codex", "agy"],
            available_adapters={"claude", "codex", "agy"},
            snapshots=snaps,
            now=self.now,
        )
        self.assertEqual(dec.selected_provider, "agy")
        self.assertEqual(dec.confidence, "normalized_known")

        # When all are unknown, falls back deterministically with explicit unknown_fallback confidence
        dec_unknown = self.router.select_provider(
            allowed_providers=["claude", "codex"],
            available_adapters={"claude", "codex"},
            snapshots={"claude": snaps["claude"]},
            active_loads={"claude": 1, "codex": 0},
            now=self.now,
        )
        self.assertEqual(dec_unknown.selected_provider, "codex")
        self.assertEqual(dec_unknown.confidence, "unknown_fallback")

    def test_no_eligible_reason_names_each_agent(self) -> None:
        decision = self.router.select_provider(
            allowed_providers=["claude", "codex"], available_adapters={"codex"},
            snapshots={"codex": self._snap("codex", [], availability=Availability.AUTH_REQUIRED)},
            now=self.now,
        )
        self.assertIsNone(decision.selected_provider)
        self.assertIn("claude: adapter not registered or unavailable", decision.reason)
        self.assertIn("codex: unavailable (auth_required)", decision.reason)
        empty = self.router.select_provider(
            allowed_providers=[], available_adapters=set(), snapshots={}, now=self.now)
        self.assertIn("no agent is allowed", empty.reason)

    def test_tie_break_prefers_earlier_reset_and_lower_load(self) -> None:
        r_soon = (self.now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        r_later = (self.now + timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
        snaps = {
            "claude": self._snap("claude", [QuotaWindow("5h", remaining_pct=50.0, reset_at=r_later)]),
            "codex": self._snap("codex", [QuotaWindow("5h", remaining_pct=50.0, reset_at=r_soon)]),
        }
        dec = self.router.select_provider(
            allowed_providers=["claude", "codex"],
            available_adapters={"claude", "codex"},
            snapshots=snaps,
            now=self.now,
        )
        self.assertEqual(dec.selected_provider, "codex")

    def test_proactive_handover_thresholds(self) -> None:
        # With 10% reserve, raw 14% -> usable 4% <= 5% handover threshold!
        snap = self._snap("claude", [QuotaWindow("5h", remaining_pct=14.0)])
        p = self.router.evaluate_proactive_handover(
            "claude", snap, project_reserves={"claude": 10.0}, now=self.now
        )
        self.assertEqual(p.action, "prepare_handover")
        self.assertAlmostEqual(p.usable_pct or 0.0, 4.0)

        snap_soft = self._snap("claude", [QuotaWindow("5h", remaining_pct=18.0)])
        p_soft = self.router.evaluate_proactive_handover(
            "claude", snap_soft, project_reserves={"claude": 10.0}, now=self.now
        )
        self.assertEqual(p_soft.action, "soft_stop")
        self.assertFalse(p_soft.quota_limited)
        self.assertAlmostEqual(p_soft.usable_pct or 0.0, 8.0)
        self.assertIn("Advisory low-quota warning", p_soft.reason)
        self.assertIn("govern admission", p_soft.reason)
        self.assertIn("Quota reserves", p_soft.reason)

        snap_warn = self._snap("claude", [QuotaWindow("5h", remaining_pct=18.0)])
        p_warn = self.router.evaluate_proactive_handover("claude", snap_warn, now=self.now)
        self.assertEqual(p_warn.action, "warn")
        self.assertFalse(p_warn.quota_limited)
        self.assertIn("Advisory quota warning", p_warn.reason)

    def test_advisory_low_quota_warning_does_not_block_admission_unlike_reserve(self) -> None:
        # 18% raw with 10% reserve -> 8% usable: triggers advisory soft_stop (<= 10%),
        # yet remains eligible for normal-priority admission.
        snap_advisory = self._snap("claude", [QuotaWindow("5h", remaining_pct=18.0)])
        proactive = self.router.evaluate_proactive_handover(
            "claude", snap_advisory, project_reserves={"claude": 10.0}, now=self.now
        )
        self.assertEqual(proactive.action, "soft_stop")
        admitted = self.router.select_provider(
            allowed_providers=["claude"],
            available_adapters={"claude"},
            snapshots={"claude": snap_advisory},
            priority=TaskPriority.NORMAL,
            project_reserves={"claude": 10.0},
            now=self.now,
        )
        self.assertEqual(admitted.selected_provider, "claude")
        self.assertTrue(admitted.candidates[0]["eligible"])
        self.assertEqual(admitted.candidates[0]["status"], "known_fresh")

        # 10% raw with 10% reserve -> 0% usable: enforced quota reserve blocks normal admission
        # while critical priority unlocks the reserve.
        snap_reserved = self._snap("claude", [QuotaWindow("5h", remaining_pct=10.0)])
        blocked = self.router.select_provider(
            allowed_providers=["claude"],
            available_adapters={"claude"},
            snapshots={"claude": snap_reserved},
            priority=TaskPriority.NORMAL,
            project_reserves={"claude": 10.0},
            now=self.now,
        )
        self.assertIsNone(blocked.selected_provider)
        self.assertFalse(blocked.candidates[0]["eligible"])
        self.assertEqual(blocked.candidates[0]["status"], "reserved_for_critical")

        critical = self.router.select_provider(
            allowed_providers=["claude"],
            available_adapters={"claude"},
            snapshots={"claude": snap_reserved},
            priority=TaskPriority.CRITICAL,
            project_reserves={"claude": 10.0},
            now=self.now,
        )
        self.assertEqual(critical.selected_provider, "claude")

    def test_advisory_soft_stop_event_stays_backward_compatible_and_admits_run(self) -> None:
        self.assertIn("quota.proactive_soft_stop", EVENT_CATALOG)
        self.assertIn("quota.proactive_warn", EVENT_CATALOG)
        self.assertIn("Advisory low-quota warning", EVENT_CATALOG["quota.proactive_soft_stop"])
        self.assertIn("govern admission", EVENT_CATALOG["quota.proactive_soft_stop"])

        observed_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        snap = QuotaSnapshot(
            provider="claude",
            availability=Availability.AVAILABLE,
            observed_at=observed_at,
            ttl_seconds=300,
            source="test",
            confidence="high",
            windows=(QuotaWindow("5h", remaining_pct=18.0),),
        )
        registry = AdapterRegistry([FakeAdapter("claude", quota_snapshot=snap)])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            project.mkdir()
            engine = OksokoEngine(paths=resolve_paths(root / "state"), registry=registry, config=GlobalConfig())
            project_rec = engine.init_project(
                project, allowed_providers=["claude"], quota_reserves={"claude": 10.0}
            )
            outcome = engine.run_managed_task(
                project_path=project, prompt="SOLO: Verify advisory low-quota warning", director_provider="claude"
            )
            self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
            events = engine.store.list_events(
                project_id=project_rec.project_id,
                task_id=outcome.task.task_id,
                event_type="quota.proactive_soft_stop",
            )
            self.assertEqual(len(events), 1)
            payload = events[0]["payload"]
            self.assertAlmostEqual(payload["usable_pct"], 8.0)
            self.assertIn("Advisory low-quota warning", payload["reason"])
            self.assertIn("govern admission", payload["reason"])

    def test_error_classification_separates_quota_auth_and_network(self) -> None:
        self.assertEqual(
            classify_cli_error(1, "", "Error 429: You hit your usage limit, resets in 2h", False, False),
            ErrorKind.QUOTA_EXHAUSTED,
        )
        self.assertEqual(
            classify_cli_error(1, "", "Error 401: Not logged in. Please run login.", False, False),
            ErrorKind.AUTH_REQUIRED,
        )
        self.assertEqual(
            classify_cli_error(1, "", "Temporary failure in name resolution (ECONNRESET)", False, False),
            ErrorKind.NETWORK_ERROR,
        )
        self.assertEqual(
            classify_cli_error(1, "", "", True, False),
            ErrorKind.TIMEOUT,
        )


class TestCodexQuotaConflicts(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 11, 27, 12, tzinfo=timezone.utc)
        self.router = QuotaRouter(GlobalConfig())
        self.snapshots = {
            "codex": self.reading("codex", "fixture-shared", 4, timedelta(days=1)),
            "codex-4": self.reading("codex-4", "fixture-shared", 87, timedelta(days=3),
                                    limit_id="fixture-limit-tag"),
            "codex-2": self.reading("codex-2", "fixture-separate", 87, timedelta(days=3)),
        }

    def reading(self, profile, account, remaining, until_reset, *, limit_id="codex"):
        snapshot = parse_codex_rate_limits_response({
            "accountId": account,
            "rateLimits": {
                "limitId": limit_id,
                "secondary": {
                    "usedPercent": 100 - remaining,
                    "windowDurationMins": 7 * 24 * 60,
                    "resetsAt": (self.now + until_reset).timestamp(),
                },
            },
        }, provider=profile, quota_pool=f"openai:{profile}")
        return replace(snapshot, observed_at=self.now.isoformat(), auth_profile=profile)

    def summarize(self, snapshots):
        return self.router.summarize_quota_pools(
            providers=list(snapshots), snapshots=snapshots, now=self.now,
        )

    def test_same_account_conflict_keeps_distinct_account_in_its_own_pool(self):
        pools = self.summarize(self.snapshots)
        shared, separate = pools["openai:codex"], pools["openai:codex-2"]
        self.assertEqual(shared["members"], ["codex", "codex-4"])
        self.assertEqual(shared["independent_capacity_units"], 1)
        self.assertEqual(shared["bottleneck_remaining_pct"], 4)
        self.assertEqual(shared["observation_conflict"]["windows"], [{
            "name": "7d",
            "observations": [
                {"profile": "codex", "remaining_pct": 4, "reset_at": "2026-11-28T12:00:00Z"},
                {"profile": "codex-4", "remaining_pct": 87, "reset_at": "2026-11-30T12:00:00Z"},
            ],
        }])
        self.assertEqual(separate["members"], ["codex-2"])
        self.assertEqual(separate["bottleneck_remaining_pct"], 87)
        self.assertNotIn("observation_conflict", separate)
        decision = self.router.select_provider(
            allowed_providers=list(self.snapshots), available_adapters=set(self.snapshots),
            snapshots=self.snapshots, project_reserves={"codex": 20, "codex-4": 20}, now=self.now,
        )
        self.assertEqual(decision.selected_provider, "codex-2")

    def test_only_comparable_fresh_windows_trigger_conflict(self):
        peer = self.snapshots["codex-4"]
        window = peer.windows[0]
        for snapshot in (
            replace(peer, observed_at=(self.now - timedelta(minutes=6)).isoformat()),
            replace(peer, windows=(replace(window, name="5h"),)),
            replace(peer, windows=(replace(window, reset_at=self.now.isoformat()),)),
            self.reading("codex-4", "fixture-shared", 5, timedelta(days=1, seconds=15)),
            self.reading("codex-4", "fixture-separate", 87, timedelta(days=3)),
            replace(peer, account_scope="unknown"),
        ):
            with self.subTest(snapshot=snapshot):
                pools = self.summarize({"codex": self.snapshots["codex"], "codex-4": snapshot})
                self.assertTrue(all("observation_conflict" not in pool for pool in pools.values()))

    def test_material_balance_or_reset_difference_alone_reports_conflict(self):
        for remaining, days in ((4, 3), (87, 1)):
            with self.subTest(remaining=remaining, days=days):
                snapshots = {
                    "codex": self.snapshots["codex"],
                    "codex-4": self.reading("codex-4", "fixture-shared", remaining, timedelta(days=days)),
                }
                self.assertIn("observation_conflict", self.summarize(snapshots)["openai:codex"])

    def test_close_resets_on_distinct_seats_explain_exhaustion_without_exposing_hidden_profile(self):
        now = datetime.now(timezone.utc)
        snapshots = {}
        registry = AdapterRegistry([])
        for name, remaining, offset, seat in (("codex-3", 0, 12, "a"), ("codex-5", 64, 0, "b")):
            reading = self.reading(name, "fixture-shared", remaining, timedelta(days=1, seconds=offset))
            windows = (replace(reading.windows[0], reset_at=(now + timedelta(days=1, seconds=offset)).isoformat()),)
            snapshot = replace(reading, observed_at=now.isoformat(), seat_scope=seat * 64, windows=windows)
            snapshots[name] = snapshot
            registry.register(FakeAdapter(name, quota_snapshot=snapshot), profile=AgentProfile(
                name, "codex", "openai", auth_profile=name, quota_pool=snapshot.effective_quota_pool,
            ))
        pool, = self.router.summarize_quota_pools(
            providers=list(snapshots), snapshots=snapshots, now=now,
        ).values()
        self.assertEqual(pool["bottleneck_remaining_pct"], 0)
        conflict = pool["observation_conflict"]
        self.assertTrue(conflict["windows"][0]["seat_scope_unverified"])
        self.assertEqual([row["remaining_pct"] for row in conflict["windows"][0]["observations"]], [0, 64])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            project.mkdir()
            engine = OksokoEngine(paths=resolve_paths(root / "state"), registry=registry, config=GlobalConfig())
            engine.init_project(project, allowed_providers=["codex-5"])
            for snapshot in snapshots.values():
                engine.store.save_quota_snapshot(snapshot)
            route = engine.explain_route(project)
        self.assertIsNone(route["selected_provider"])
        self.assertIn("Separate quota pools could not be verified", route["reason"])
        candidate, = route["candidates"]
        self.assertEqual(candidate["admission_status"], "shared_pool_exhausted")
        self.assertIn("Separate quota pools could not be verified", candidate["rejection_reason"])
        evidence = candidate["quota_observation_conflict"]["windows"][0]["observations"]
        self.assertEqual([row["profile"] for row in evidence], ["codex-5"])
        self.assertNotIn("a" * 64, json.dumps(route))
        self.assertNotIn("b" * 64, json.dumps(route))

    def test_conflict_keeps_reserve_and_quota_holds(self):
        snapshots = self.snapshots.copy()
        route = dict(allowed_providers=["codex-4"], available_adapters={"codex-4"},
                     snapshots=snapshots, project_reserves={"codex-4": 20}, now=self.now)
        normal = self.router.select_provider(**route)
        self.assertIsNone(normal.selected_provider)
        self.assertEqual(normal.candidates[0]["status"], "reserved_for_critical")
        self.assertEqual(normal.candidates[0]["raw_pct"], 4)
        self.assertEqual(self.router.select_provider(**route, priority=TaskPriority.CRITICAL).selected_provider,
                         "codex-4")
        for changes in ({"ordinary_usage_allowed": False},
                        {"availability": Availability.EXHAUSTED, "source": "runtime_error_signal"}):
            for fresh in (True, False):
                with self.subTest(hold=changes, fresh=fresh):
                    hold_time = self.now if fresh else self.now - timedelta(minutes=6)
                    snapshots["codex"] = replace(self.snapshots["codex"], observed_at=hold_time.isoformat(),
                                                 **changes)
                    pool = self.summarize(snapshots)["openai:codex"]
                    self.assertEqual(pool["availability"], "exhausted")
                    self.assertEqual(pool["bottleneck_remaining_pct"], 0)
                    decision = self.router.select_provider(**route, priority=TaskPriority.CRITICAL)
                    self.assertIsNone(decision.selected_provider)
                    self.assertEqual(decision.candidates[0]["status"], "shared_pool_exhausted")

    def test_scoped_summary_and_cli_use_existing_probes(self):
        registry = AdapterRegistry([])
        observed_at = datetime.now(timezone.utc)
        for name, snapshot in self.snapshots.items():
            reset = observed_at + (datetime.fromisoformat(snapshot.windows[0].reset_at) - self.now)
            snapshot = replace(snapshot, observed_at=observed_at.isoformat(),
                               windows=(replace(snapshot.windows[0], reset_at=reset.isoformat()),))
            registry.register(FakeAdapter(name, quota_snapshot=snapshot), profile=AgentProfile(
                name, "codex", "openai", auth_profile=name, quota_pool=snapshot.effective_quota_pool,
            ))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            project.mkdir()
            engine = OksokoEngine(paths=resolve_paths(root / "state"), registry=registry, config=GlobalConfig())
            engine.init_project(project, allowed_providers=["codex", "codex-4"])
            with patch("oksoko.cli.OksokoEngine", return_value=engine), patch.object(
                registry, "safe_probe_quota", wraps=registry.safe_probe_quota,
            ) as probe:
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(main(["--project", str(project), "quota", "show"]), 0)
                self.assertEqual([call.args for call in probe.call_args_list], [("codex",), ("codex-4",)])
                cli = output.getvalue()
                self.assertIn("Codex quota observation conflict", cli)
                self.assertIn("Routing uses the lowest shared reading", cli)
                self.assertIn("codex 7d: 4.0% remaining, reset=", cli)
                self.assertIn("codex-4 7d: 87.0% remaining, reset=", cli)
                self.assertNotIn("codex-2", cli)

                engine.update_project_config(project, allowed_providers=["codex-4"])
                summary = engine.quota_summary(project, refresh=False)
                self.assertEqual(probe.call_count, 2)
                pool = summary["quota_pools"]["openai:codex"]
                self.assertEqual(pool["members"], ["codex-4"])
                self.assertEqual(pool["bottleneck_remaining_pct"], 4)
                evidence = pool["observation_conflict"]["windows"][0]["observations"]
                self.assertEqual([item["profile"] for item in evidence], ["codex-4"])
                self.assertEqual(set(summary["quotas"]), {"codex-4"})
                payload = json.dumps(summary)
                self.assertNotIn(self.snapshots["codex"].account_scope, payload)
                self.assertNotIn("fixture-shared", payload)


if __name__ == "__main__":
    unittest.main()
