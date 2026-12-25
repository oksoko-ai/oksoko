"""Offline tests for provider identity evidence and shared-workspace quota routing."""

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.context import NativeContext, _auth_file_projection
from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine
from oksoko.models import AgentProfile, Availability, QuotaSnapshot, QuotaWindow, RoutingPolicy
from oksoko.quota import QuotaRouter, merge_quota_observation
from oksoko.web import PanelJobs

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
WORKSPACE = "fixture-business-workspace"
FAMILIES = ("codex", "claude", "agy")


class PerSeatQuotaPoolTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.router = QuotaRouter(GlobalConfig())

    def reading(self, family, number, user, remaining, days, *, personal=False, ambiguous=False, denial=None,
                included=False, limit_id="codex", model=None):
        name = f"{family}-{number}"
        profile = AgentProfile(name, family, family, auth_profile=name)
        reset = NOW + timedelta(days=days)
        workspace = WORKSPACE if not personal else "fixture-personal-account"
        if family == "codex":
            claims = {"chatgpt_account_id": workspace, "chatgpt_plan_type": "plus" if personal else "business"}
            if user is not None:
                claims["chatgpt_user_id"] = ["invalid"] if ambiguous else user
            encoded = base64.urlsafe_b64encode(json.dumps({"https://api.openai.com/auth": claims}).encode())
            auth = self.root / "auth.json"
            auth.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {
                "id_token": "fixture." + encoded.decode().rstrip("=") + ".signature",
                "account_id": workspace,
            }}), encoding="utf-8")
            auth.chmod(0o600)
            context = NativeContext(
                self.root, "/fake/codex", {"HOME": str(self.root)}, {}, {}, "context",
                semantic_files={auth: ("codex_auth_file", _auth_file_projection(auth, codex=True))},
            )
            adapter = CodexAdapter()
            payload = {"rateLimits": {"limitId": limit_id, "planType": claims["chatgpt_plan_type"], "secondary": {
                "usedPercent": 100 - remaining, "windowDurationMins": 10080, "resetsAt": reset.timestamp(),
            }}}
            if included:
                payload["ordinaryUsageAllowed"] = True
            if model is not None:
                payload["rateLimits"]["modelId"] = model
            if denial:
                payload["ordinaryUsageAllowed"] = False
                payload["rateLimits"]["rateLimitReachedType"] = denial
            with patch.object(adapter, "native_context", return_value=context), patch.object(
                adapter, "discover_native", return_value=Mock(installed=True, healthy=True, authenticated=True),
            ), patch("oksoko.adapters.codex._query_codex_app_server_rate_limits", return_value=payload):
                snapshot = adapter.probe_quota()
            snapshot = replace(snapshot, quota_pool=profile.effective_quota_pool)
        elif family == "claude":
            adapter = ClaudeAdapter()
            email = f"{user}@fixture.example" if user is not None else None
            status = {"loggedIn": True, "authMethod": "claude.ai", "email": email, "orgId": workspace,
                      "subscriptionType": "max" if personal else "team"}
            if ambiguous:
                status["emailAddress"] = "different@fixture.example"
            snapshot = QuotaSnapshot(
                name, Availability.EXHAUSTED if remaining == 0 else Availability.AVAILABLE,
                source="claude_statusline", observed_at=NOW.isoformat(), fresh_until=(NOW + timedelta(minutes=5)).isoformat(),
                windows=(QuotaWindow("7d", remaining_pct=remaining, reset_at=reset.isoformat()),),
                quota_pool=profile.effective_quota_pool,
            )
            context = Mock(binary="/fake/claude")
            with patch.object(adapter, "native_context", return_value=context), patch(
                "oksoko.adapters.base.run_probe_cmd", side_effect=[(0, "2.1.42", "")],
            ), patch(
                "oksoko.adapters.claude.run_probe_cmd", side_effect=[(0, json.dumps(status), "")],
            ), patch("oksoko.adapters.claude.read_quota", return_value=snapshot):
                snapshot = adapter.probe_quota_for(profile=profile)
        else:
            adapter = AgyAdapter()
            usage = {"groups": [{"name": "Gemini Models", "description": "Models: Gemini 4 Neon", "buckets": [{
                "window": "weekly", "remaining_fraction": remaining / 100, "reset_time": reset.isoformat(),
            }]}]}
            if personal:
                usage["account_id"] = workspace
            else:
                usage.update(workspace_id=workspace, user_id=["invalid"] if ambiguous else user)
            response = {"status": "SUCCESS", "command": {"name": "usage", "data": usage}}
            with patch.object(adapter, "native_context", return_value=Mock(binary="/fake/agy")), patch(
                "oksoko.adapters.agy.run_probe_cmd", return_value=(0, json.dumps(response), ""),
            ):
                snapshot = adapter.probe_quota_for(profile=profile)
        return replace(snapshot, provider=name, auth_profile=name, observed_at=NOW.isoformat())

    def pools(self, *snapshots):
        observations = {snapshot.provider: snapshot for snapshot in snapshots}
        return self.router.summarize_quota_pools(providers=list(observations), snapshots=observations, now=NOW)

    def route(self, *snapshots, allowed=None):
        observations = {snapshot.provider: snapshot for snapshot in snapshots}
        return self.router.select_provider(
            allowed_providers=allowed or list(observations), available_adapters=set(observations),
            snapshots=observations, now=NOW, policy=RoutingPolicy.MAX_QUOTA,
        )

    def test_distinct_seats_keep_independent_capacity_and_route_to_the_best_sibling(self):
        for family in FAMILIES:
            with self.subTest(family=family):
                snapshots = [self.reading(family, n, f"user-{n}", pct, days)
                             for n, pct, days in ((3, 0, 1), (4, 76, 2), (5, 100, 3))]
                self.assertEqual(len({item.account_scope for item in snapshots}), 1)
                self.assertEqual(len({item.seat_scope for item in snapshots}), 3)
                pools = self.pools(*snapshots)
                self.assertEqual([pool["bottleneck_remaining_pct"] for pool in pools.values()], [0, 76, 100])
                self.assertTrue(all("observation_conflict" not in pool for pool in pools.values()))
                decision = self.route(*snapshots)
                self.assertEqual(decision.selected_provider, f"{family}-5")
                self.assertEqual(decision.candidates[1]["raw_pct"], 76)
                self.assertEqual(self.route(*snapshots[:2], allowed=[f"{family}-4"]).selected_provider, f"{family}-4")

    def test_same_seat_and_same_personal_account_merge_on_the_lowest_reading(self):
        for family in FAMILIES:
            for personal in (False, True):
                with self.subTest(family=family, personal=personal):
                    left = self.reading(family, 3, "same-user", 12, 1, personal=personal)
                    right = self.reading(family, 4, "same-user", 76, 2, personal=personal)
                    self.assertEqual(left.seat_scope, right.seat_scope)
                    self.assertEqual(left.seat_scope is None, personal)
                    pool, = self.pools(left, right).values()
                    self.assertEqual(pool["bottleneck_remaining_pct"], 12)
                    decision = self.route(left, right, allowed=[right.provider])
                    self.assertEqual(decision.candidates[0]["raw_pct"], 12)

    def test_missing_or_conflicting_identity_bridges_proven_siblings_fail_closed(self):
        for family in FAMILIES:
            for user, ambiguous in ((None, False), ("unknown-user", True)):
                with self.subTest(family=family, ambiguous=ambiguous):
                    left = self.reading(family, 3, "first-user", 0, 1)
                    right = self.reading(family, 4, "second-user", 76, 2)
                    unknown = self.reading(family, 5, user, 100, 3, ambiguous=ambiguous)
                    self.assertIsNone(unknown.seat_scope)
                    for samples in ((left, right, unknown), (unknown, right, left)):
                        pool, = self.pools(*samples).values()
                        self.assertEqual(pool["bottleneck_remaining_pct"], 0)
                        self.assertIsNone(self.route(*samples, allowed=[right.provider]).selected_provider)

    def test_missing_stale_or_matching_windows_cannot_prove_independence(self):
        for family in FAMILIES:
            left = self.reading(family, 3, "first-user", 0, 1)
            right = self.reading(family, 4, "second-user", 76, 2)
            window, = right.windows
            for reset in (None, left.windows[0].reset_at, NOW.isoformat(),
                          (NOW + timedelta(days=1, seconds=30)).isoformat()):
                with self.subTest(family=family, reset=reset):
                    peer = replace(right, windows=(replace(window, reset_at=reset),))
                    self.assertIsNone(self.route(left, peer).selected_provider)
            stale = replace(right, observed_at=(NOW - timedelta(hours=2)).isoformat(), fresh_until=None)
            self.assertEqual(len(self.pools(left, stale)), 1)

    def test_workspace_denial_and_explicit_pool_still_block_siblings(self):
        left = self.reading("codex", 3, "first-user", 0, 1)
        right = self.reading("codex", 4, "second-user", 76, 2)
        for reason in ("workspace_owner_usage_limit_reached", "workspace_member_credits_depleted"):
            with self.subTest(reason=reason):
                denied = self.reading("codex", 3, "first-user", 0, 1, denial=reason)
                self.assertIsNone(self.route(denied, right).selected_provider)
        self.assertIsNone(self.route(left, replace(right, quota_pool=left.quota_pool)).selected_provider)

    def test_business_included_weekly_allowances_can_reset_together(self):
        left = self.reading("codex", 3, "first-user", 0, 1, included=True)
        right = self.reading("codex", 5, "second-user", 64, 1, included=True)
        self.assertTrue(left.codex_included_meter and right.codex_included_meter)
        self.assertNotIn("codex_included_meter", left.to_dict())
        self.assertTrue(QuotaSnapshot.from_dict(left.to_dict(include_seat_scope=True)).codex_included_meter)
        right = replace(right, windows=(replace(
            right.windows[0], reset_at=(NOW + timedelta(days=1, seconds=12)).isoformat(),
        ),))
        self.assertEqual(
            [pool["bottleneck_remaining_pct"] for pool in self.pools(left, right).values()], [0, 64],
        )
        self.assertEqual(self.route(left, right).selected_provider, right.provider)
        self.assertIsNone(self.route(left, right, allowed=[left.provider]).selected_provider)

        for name, first, second in (
            ("unknown permission", left, replace(right, ordinary_usage_allowed=None)),
            ("different meter", left, self.reading("codex", 5, "second-user", 64, 1,
                                                  included=True, limit_id="other")),
            ("model-specific meter", left, self.reading("codex", 5, "second-user", 64, 1,
                                                        included=True, model="fixture-specific-model")),
            ("legacy stored reading", left, replace(right, codex_included_meter=False)),
            ("workspace denial", replace(left, ordinary_usage_allowed=False, provider_denied=True), right),
            ("not contemporaneous", replace(left, observed_at=(NOW - timedelta(seconds=61)).isoformat()), right),
            ("same seat", left, replace(right, seat_scope=left.seat_scope)),
            ("other plan", left, replace(right, subscription_plan="enterprise")),
            ("explicit shared pool", left, replace(right, quota_pool=left.quota_pool)),
        ):
            with self.subTest(name=name):
                self.assertEqual(len(self.pools(first, second)), 1)
                self.assertIsNone(self.route(first, second).selected_provider)

    def test_runtime_rejection_does_not_refresh_codex_included_meter_evidence(self):
        left = self.reading("codex", 3, "first-user", 0, 1, included=True)
        right = self.reading("codex", 5, "second-user", 64, 1, included=True)
        older = replace(left, observed_at=(NOW - timedelta(seconds=62)).isoformat())
        runtime = replace(left, source="runtime_error_signal", windows=(), ordinary_usage_allowed=None,
                          codex_included_meter=False)
        merged = merge_quota_observation(older, runtime, NOW)
        self.assertEqual(merged.observed_at, runtime.observed_at)
        self.assertFalse(merged.codex_included_meter)
        self.assertIsNone(self.route(merged, right).selected_provider)

    def test_codex_member_denial_stays_with_the_exhausted_seat(self):
        right = self.reading("codex", 4, "second-user", 76, 2)
        for reason in ("workspace_member_usage_limit_reached", "workspace_owner_credits_depleted"):
            with self.subTest(reason=reason):
                left = self.reading("codex", 3, "first-user", 0, 1, denial=reason)
                self.assertTrue(left.has_provider_denial)
                self.assertEqual(self.route(left, right).selected_provider, right.provider)
                self.assertIsNone(self.route(left, right, allowed=[left.provider]).selected_provider)
        # Without an exhausted window on the seat, workspace_owner_credits_depleted fails closed.
        unexhausted_denied = self.reading("codex", 3, "first-user", 40, 1, denial="workspace_owner_credits_depleted")
        self.assertIsNone(self.route(unexhausted_denied, right).selected_provider)

    def test_antigravity_workspace_without_seat_identity_shares_only_matching_model_groups(self):
        left = self.reading("agy", 3, None, 0, 1)
        right = self.reading("agy", 4, "second-user", 76, 2)
        self.assertIsNone(self.route(left, right).selected_provider)
        other_pool = "agy:agy-4:Claude and GPT models"
        other_group = replace(right, quota_pool=other_pool, model_pools={other_pool: right.windows})
        self.assertEqual(self.route(left, other_group).selected_provider, right.provider)

    def test_another_seat_cannot_clear_an_existing_codex_hold(self):
        left = self.reading("codex", 3, "first-user", 0, 1)
        right = self.reading("codex", 3, "second-user", 76, 2)
        self.assertEqual(merge_quota_observation(left, right, NOW), left)

    def test_another_seat_cannot_clear_an_existing_antigravity_hold(self):
        left = self.reading("agy", 3, "first-user", 0, 1)
        right = self.reading("agy", 3, "second-user", 76, 3)
        self.assertEqual(merge_quota_observation(left, right, NOW + timedelta(days=2)), left)

    def test_claude_reauthentication_does_not_reassign_the_same_statusline_reading(self):
        reading = self.reading("claude", 3, "first-user", 0, 1)
        new_seat = self.reading("claude", 3, "second-user", 0, 1)
        for _ in range(2):
            reading = merge_quota_observation(reading, new_seat, NOW)
            self.assertEqual(reading.account_scope, new_seat.account_scope)
            self.assertIsNone(reading.seat_scope)

    def test_antigravity_also_pools_an_unselected_model_group(self):
        left = self.reading("agy", 3, "same-user", 0, 1)
        right = self.reading("agy", 4, "same-user", 76, 2)
        alternate_pool = "agy:agy-3:Other Models"
        alternate_windows = (replace(left.windows[0], remaining_pct=45),)
        left = replace(left, quota_pool=alternate_pool, availability=Availability.AVAILABLE,
                       windows=alternate_windows, model_pools={**left.model_pools, alternate_pool: alternate_windows})
        self.assertIsNone(self.route(left, right, allowed=[right.provider]).selected_provider)
        pools = self.router.summarize_quota_pools(
            providers=[right.provider], snapshots={left.provider: left, right.provider: right}, now=NOW,
        )
        pool, = pools.values()
        self.assertEqual(pool["bottleneck_remaining_pct"], 0)

    def test_store_cli_summary_and_web_use_the_same_pools_without_exposing_seats(self):
        left = self.reading("codex", 3, "first-user", 0, 1)
        right = self.reading("codex", 4, "second-user", 76, 2)
        registry = AdapterRegistry([])
        for snapshot in (left, right):
            registry.register(FakeAdapter(snapshot.provider), profile=AgentProfile(
                snapshot.provider, "codex", "openai", auth_profile=snapshot.auth_profile,
                quota_pool=snapshot.quota_pool,
            ))
        engine = OksokoEngine(paths=resolve_paths(self.root / "oksoko"), registry=registry, config=GlobalConfig())
        for snapshot in (left, right):
            engine.store.save_quota_snapshot(snapshot)
        self.assertEqual(engine.store.get_quota_snapshot(left.provider).seat_scope, left.seat_scope)
        self.assertIsNone(QuotaSnapshot.from_dict(left.to_dict()).seat_scope)
        jobs = PanelJobs(engine)
        self.addCleanup(jobs.join)
        self.addCleanup(jobs.stop_accepting)
        with patch("oksoko.core.datetime", wraps=datetime) as core_clock, patch(
            "oksoko.web.datetime", wraps=datetime,
        ) as web_clock:
            core_clock.now.return_value = web_clock.now.return_value = NOW
            cli = engine.quota_summary(refresh=False)
            web = jobs.quota_state(expert=True, provider_names=[left.provider, right.provider])
        self.assertEqual(set(cli["quota_pools"]), {left.quota_pool, right.quota_pool})
        self.assertEqual({pool["name"] for pool in web["expert"]["quota_pools"]},
                         {left.quota_pool, right.quota_pool})
        close = replace(right, windows=(replace(
            right.windows[0], reset_at=(NOW + timedelta(days=1, seconds=12)).isoformat(),
        ),))
        engine.store.save_quota_snapshot(close)
        with patch("oksoko.web.datetime", wraps=datetime) as web_clock:
            web_clock.now.return_value = NOW
            scoped = jobs.quota_state(expert=True, provider_names=[right.provider])
        self.assertTrue(scoped["expert"]["codex_quota_seat_scope_unverified"])
        self.assertEqual([row["name"] for row in scoped["quotas"]], [right.provider])
        for payload in (cli, web, scoped):
            encoded = json.dumps(payload)
            for private in (left.account_scope, left.seat_scope, right.seat_scope, WORKSPACE, "first-user"):
                self.assertNotIn(private, encoded)


if __name__ == "__main__":
    unittest.main()
