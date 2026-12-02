"""Clock rollback must not weaken recorded provider or shared-pool holds."""

from datetime import datetime, timedelta, timezone
from unittest import TestCase

import test_rc5_stabilization as fixtures
from oksoko.adapters.fake import FakeAdapter
from oksoko.config import GlobalConfig
from oksoko.models import Availability, QuotaSnapshot, QuotaWindow
from oksoko.quota import QuotaRouter, clock_skew_suspected, merge_quota_observation


class QuotaClockTests(TestCase):
    setUp = fixtures.RC5StabilizationTests.setUp
    git = fixtures.RC5StabilizationTests.git
    engine = fixtures.RC5StabilizationTests.engine

    def test_future_dated_hold_survives_clock_rollback(self):
        now = datetime(2026, 11, 28, tzinfo=timezone.utc)
        future = now + timedelta(hours=1)
        blocked = QuotaSnapshot("a", Availability.EXHAUSTED, observed_at=future.isoformat(),
                                account_scope="fixture-account", quota_pool="shared",
                                auth_profile="default", model_scope="default",
                                source="runtime_error_signal", confidence="high")
        uncertainty = QuotaSnapshot("a", Availability.UNKNOWN, observed_at=now.isoformat(), quota_pool="shared")
        capacity = QuotaSnapshot("a", Availability.AVAILABLE, observed_at=now.isoformat(), account_scope="fixture-account",
                                 source="runtime_error_signal", confidence="high", quota_pool="shared",
                                 auth_profile="default", model_scope="default",
                                 windows=(QuotaWindow("fixture", remaining_pct=90),))
        router = QuotaRouter(GlobalConfig())
        options = dict(snapshots={"a": blocked}, quota_pools={"a": "shared", "b": "shared"}, now=now)
        choice = router.select_provider(allowed_providers=["b"], available_adapters={"b"}, **options)
        self.assertIsNone(choice.selected_provider)
        self.assertEqual(router.evaluate_proactive_handover("b", **options).action, "unavailable")
        self.assertEqual(merge_quota_observation(blocked, uncertainty, now), blocked)
        self.assertEqual(merge_quota_observation(blocked, capacity, now), capacity)
        self.assertTrue(clock_skew_suspected([blocked], now))

    def test_status_and_quota_report_clock_skew(self):
        future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        snapshot = QuotaSnapshot("d", Availability.EXHAUSTED, observed_at=future)
        engine = self.engine(FakeAdapter("d"))
        engine.store.save_quota_snapshot(snapshot)
        self.assertTrue(engine.get_status(self.repo)["clock_skew_suspected"])
        summary = engine.quota_summary(project_path=self.repo)
        self.assertTrue(summary["clock_skew_suspected"])
        self.assertEqual(summary["quotas"]["d"]["availability"], Availability.EXHAUSTED.value)
