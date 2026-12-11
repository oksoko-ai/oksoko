"""An elapsed runtime hold ends when Codex explicitly allows ordinary use again."""

import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from oksoko.adapters.codex import parse_codex_rate_limits_response
from oksoko.models import Availability, QuotaWindow
from oksoko.quota import merge_quota_observation


class ElapsedRuntimeHoldTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        probe = parse_codex_rate_limits_response(
            {"rateLimits": {"planType": "plus", "primary": {"usedPercent": 51}}, "ordinaryUsageAllowed": True},
            quota_account=("codex:fixture", None),
        )
        self.probe = replace(probe, auth_profile="default", quota_pool="openai:default")
        # The stored shape: identity lost and the denial flag kept after a conflicting merge.
        self.hold = replace(
            self.probe, availability=Availability.EXHAUSTED, source="runtime_error_signal",
            account_scope="unknown", provider_denied=True, ordinary_usage_allowed=False,
            observed_at=(self.now - timedelta(hours=9)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            windows=(QuotaWindow("runtime_limit", remaining_pct=0,
                                 reset_at=(self.now - timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M:%SZ")),),
        )

    def merge(self, hold=None, probe=None):
        return merge_quota_observation(hold or self.hold, probe or self.probe, self.now)

    def test_explicit_permission_after_reset_ends_the_hold(self):
        self.assertEqual(self.merge(), self.probe)

    def test_hold_stays_without_every_condition(self):
        future = (self.now + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        cases = {
            "not yet reset": (replace(self.hold, windows=(QuotaWindow("runtime_limit", 0, reset_at=future),)), None),
            "no reset time": (replace(self.hold, windows=(QuotaWindow("runtime_limit", 0),)), None),
            "permission not stated": (None, replace(self.probe, ordinary_usage_allowed=None)),
            "permission refused": (None, replace(self.probe, ordinary_usage_allowed=False)),
            "other profile": (None, replace(self.probe, auth_profile="codex-2")),
            "other pool": (None, replace(self.probe, quota_pool="codex:codex-2")),
            "other account": (replace(self.hold, account_scope="codex:other"), None),
            "other seat": (replace(self.hold, seat_scope="seat-a"), None),
            "medium confidence": (None, replace(self.probe, confidence="medium")),
            "not available": (None, replace(self.probe, availability=Availability.UNKNOWN)),
            "no remaining quota": (None, replace(self.probe, windows=(QuotaWindow("5h", 0),))),
            "provider denial hold": (replace(self.hold, source="codex_app_server:account/rateLimits/read"), None),
        }
        for name, (hold, probe) in cases.items():
            with self.subTest(name):
                held = hold or self.hold
                self.assertEqual(self.merge(held, probe), held)


if __name__ == "__main__":
    unittest.main()
