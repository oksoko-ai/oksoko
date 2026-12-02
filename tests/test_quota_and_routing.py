"""Tests for MAX_QUOTA routing, Quota Reserve, Proactive Handover, and error classification."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from oksoko.adapters.base import classify_cli_error
from oksoko.config import GlobalConfig
from oksoko.models import Availability, ErrorKind, QuotaSnapshot, QuotaWindow, TaskPriority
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

        snap_warn = self._snap("claude", [QuotaWindow("5h", remaining_pct=18.0)])
        p_warn = self.router.evaluate_proactive_handover("claude", snap_warn, now=self.now)
        self.assertEqual(p_warn.action, "warn")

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


if __name__ == "__main__":
    unittest.main()
