"""Offline tests for model and effort selection and hard quota admission."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, load_global_config, resolve_paths, save_global_config
from oksoko.core import OksokoEngine, WorkerUnavailable
from oksoko.models import Availability, QuotaSnapshot, QuotaWindow, RoutingPolicy, TaskPriority, utc_now_iso
from oksoko.quota import QuotaRouter
from oksoko.smart_routing import select_model_and_effort


NOW = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)
CLAUDE = ("claude", "model-a", "medium")
CODEX = ("codex", "model-b", "low")
CODEX_HIGH = ("codex", "model-b", "high")


def snapshot(provider, remaining, **overrides):
    return replace(QuotaSnapshot(
        provider, Availability.AVAILABLE, observed_at=NOW.isoformat(),
        windows=(QuotaWindow("5h", remaining),),
    ), **overrides)


def history(candidate, **overrides):
    provider, model, effort = candidate
    return [dict(
        provider=provider, model=model, effort=effort, category="analysis:summary", role="director",
        verification=1, verifier="fixed_tests", duration_seconds=1.5, tokens=100,
        created_at=(NOW - timedelta(days=1)).isoformat(), work_id=f"job-{index}", task_id=f"task-{index}",
        attempt_id=f"{provider}/{model}/{effort}/{index}",
    ) | overrides for index in range(3)]


class SmartRoutingTests(unittest.TestCase):
    def setUp(self):
        self.router = QuotaRouter(GlobalConfig())
        self.snapshots = {"claude": snapshot("claude", 80), "codex": snapshot("codex", 40)}

    def select(self, outcomes=(), *, candidates=(CLAUDE, CODEX, CODEX_HIGH), **options):
        defaults = dict(
            category="analysis:summary", role="director", now=NOW, snapshots=self.snapshots,
            allowed_providers=["claude", "codex"], available_adapters={"claude", "codex"},
        )
        return select_model_and_effort(self.router, candidates=candidates, outcomes=outcomes, **(defaults | options))

    def test_pass_rate_then_latency_select_a_specific_model_and_effort(self):
        rows = history(CLAUDE, verification=0, latency_ms=10) + history(CODEX, duration_seconds=4)
        rows += history(CODEX_HIGH, duration_seconds=2, tokens=1000)
        decision = self.select(rows)
        self.assertEqual(decision.selected, CODEX_HIGH)
        self.assertEqual(decision.source, "evidence")
        self.assertEqual(decision.quota_decision.selected_provider, "claude")
        self.assertIn("3 fresh verified work items", decision.reason)
        self.assertEqual([item.mean_latency_ms for item in decision.candidates], [10, 4000, 2000])
        self.assertEqual([item.pass_rate for item in decision.candidates], [0.0, 1.0, 1.0])
        self.assertEqual(self.select(reversed(rows)), decision)
        json.dumps(asdict(decision), allow_nan=False)

    def test_reported_tokens_break_ties_only_when_all_tied_choices_report(self):
        rows = history(CLAUDE, tokens=80) + history(CODEX, tokens=0) + history(CODEX_HIGH, tokens=120)
        decision = self.select(rows)
        self.assertEqual(decision.selected, CODEX)
        self.assertTrue(decision.compared_reported_tokens)
        newer = (NOW - timedelta(hours=1)).isoformat()
        rows = history(CLAUDE) + history(CODEX, tokens=0) + history(CODEX_HIGH, tokens=None, created_at=newer)
        decision = self.select(rows)
        self.assertEqual(decision.selected, CODEX_HIGH)
        self.assertFalse(decision.compared_reported_tokens)
        self.assertIsNone(decision.candidates[2].mean_reported_tokens)
        self.assertEqual(decision.candidates[2].token_samples, 0)
        self.assertEqual(decision.candidates[2].latest_outcome_at, newer)

    def test_exact_tie_respects_caller_preference(self):
        rows = history(CLAUDE) + history(CODEX)
        self.assertEqual(self.select(rows, candidates=(CODEX, CLAUDE)).selected, CODEX)
        self.assertEqual(self.select(reversed(rows), candidates=(CODEX, CLAUDE)).selected, CODEX)

    def test_insufficient_evidence_preserves_quota_winner_and_its_default_tuple(self):
        rows = history(CODEX) + history(CODEX_HIGH)
        for other in (
            history(CLAUDE, category="analysis:review"), history(CLAUDE, role="worker"),
            history(CLAUDE, model="another-model"), history(CLAUDE, effort="low"),
            history(CLAUDE, verification=None), history(CLAUDE, verifier="self_reported"),
            history(CLAUDE, latency_ms=float("inf")), history(CLAUDE, duration_seconds=10**400),
            history(CLAUDE, created_at="malformed"),
            history(CLAUDE, created_at=(NOW + timedelta(seconds=1)).isoformat()),
        ):
            with self.subTest(row=other[0]):
                decision = self.select(rows + other)
                self.assertEqual(decision.selected, CLAUDE)
                self.assertEqual(decision.source, "quota_fallback")
                self.assertEqual(decision.candidates[0].status, "insufficient_samples")
        decision = self.select(rows, snapshots={**self.snapshots, "claude": snapshot("claude", 15)})
        self.assertEqual(decision.selected, CODEX)
        self.assertEqual(decision.source, "quota_fallback")

    def test_window_boundary_and_stale_evidence(self):
        stale = (NOW - timedelta(days=60, seconds=1)).isoformat()
        boundary = (NOW - timedelta(days=60)).isoformat()
        rows = history(CLAUDE, created_at=stale) + history(CODEX, created_at=boundary)
        decision = self.select(rows, candidates=(CLAUDE, CODEX))
        self.assertEqual(decision.source, "quota_fallback")
        self.assertEqual(decision.candidates[0].status, "stale_evidence")
        self.assertEqual(decision.candidates[0].stale_samples, 3)
        self.assertEqual(decision.candidates[1].status, "comparable")
        self.assertEqual(self.select(rows, candidates=(CLAUDE, CODEX), window_days=61).selected, CODEX)

    def test_distinct_work_items_and_verifier_precedence(self):
        first = history(CLAUDE, verifier=None)[0]
        retry = first | dict(attempt_id="other-attempt", verifier="owner", verification=0, tokens=None)
        second_task = first | dict(attempt_id="second-task", task_id="second-task", duration_seconds=3.5)
        rows = [first, first, retry, second_task] + history(CODEX)
        decision = self.select(rows, candidates=(CLAUDE, CODEX))
        evidence = decision.candidates[0]
        self.assertEqual(decision.source, "quota_fallback")
        self.assertEqual(evidence.fresh_samples, 1)
        self.assertEqual(evidence.token_samples, 1)
        self.assertEqual(evidence.pass_rate, 0.5)
        self.assertEqual(evidence.mean_latency_ms, 2500)
        decision = self.select(rows, candidates=(CLAUDE, CODEX), min_samples=1)
        self.assertEqual(decision.selected, CODEX)

    def test_admission_and_preferences_constrain_evidence_ranking(self):
        rows = history(CLAUDE, verification=0) + history(CODEX_HIGH)
        for options in (
            {"preferred_providers": {"claude"}},
            {"exclude_providers": {"codex"}},
            {"available_adapters": {"claude"}},
            {"allowed_providers": ["claude"]},
            {"project_reserves": {"codex": 40}},
            {"policy": RoutingPolicy.FREE_ONLY, "billing_classes": {"claude": "free", "codex": "paid_api"}},
        ):
            with self.subTest(options=options):
                decision = self.select(rows, **options)
                self.assertEqual(decision.selected, CLAUDE)
                self.assertEqual(decision.source, "evidence")
                expected = "not_preferred" if "preferred_providers" in options else "not_admitted"
                self.assertEqual(decision.candidates[2].status, expected)
        self.router = QuotaRouter(GlobalConfig(hard_quota_threshold_pct=50))
        self.assertEqual(self.select(rows).selected, CLAUDE)

    def test_no_candidate_and_unknown_quota_fallback(self):
        decision = self.select(snapshots={}, exclude_providers={"claude", "codex"})
        self.assertIsNone(decision.selected)
        self.assertEqual(decision.source, "unavailable")
        self.assertEqual(self.select(candidates=()).source, "unavailable")
        decision = self.select(snapshots={}, active_loads={"claude": 2, "codex": 1})
        self.assertEqual(decision.selected, CODEX)
        self.assertEqual(decision.quota_decision.confidence, "unknown_fallback")

    def test_invalid_evidence_settings(self):
        for options in ({"min_samples": 0}, {"min_samples": True}, {"window_days": -1},
                        {"window_days": 1.5}, {"now": NOW.replace(tzinfo=None)}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.select(**options)


class HardQuotaTests(unittest.TestCase):
    def route(self, threshold, snapshots, **options):
        providers = ["claude", "codex"]
        defaults = dict(allowed_providers=providers, available_adapters=set(providers), now=NOW)
        router = QuotaRouter(GlobalConfig(hard_quota_threshold_pct=threshold))
        return router.select_provider(snapshots=snapshots, **(defaults | options))

    def test_config_missing_null_numeric_and_persistence(self):
        self.assertIsNone(GlobalConfig.from_dict({}).hard_quota_threshold_pct)
        with tempfile.TemporaryDirectory() as temp:
            paths = resolve_paths(Path(temp) / "state")
            for threshold in (None, 0, 42.5, 100):
                with self.subTest(threshold=threshold):
                    config = GlobalConfig(hard_quota_threshold_pct=threshold)
                    save_global_config(paths, config)
                    self.assertEqual(json.loads(paths.config_file.read_text())["hard_quota_threshold_pct"], threshold)
                    actual = load_global_config(paths).hard_quota_threshold_pct
                    self.assertEqual(actual, threshold)
                    if threshold is not None:
                        self.assertIs(type(actual), float)

    def test_config_rejects_invalid_thresholds(self):
        for value in (True, False, -1, 100.001, 10**400, float("nan"), float("inf"), "10", [], {}):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "hard_quota_threshold_pct"):
                    GlobalConfig(hard_quota_threshold_pct=value)
                with self.assertRaisesRegex(ValueError, "hard_quota_threshold_pct"):
                    GlobalConfig.from_dict({"hard_quota_threshold_pct": value})

    def test_strict_cutoff_and_critical_priority(self):
        snapshots = {"claude": snapshot("claude", 20), "codex": snapshot("codex", 10)}
        route = self.route(10, snapshots, project_reserves={"claude": 10.01})
        self.assertEqual(route.selected_provider, "codex")
        self.assertEqual(route.candidates[0]["status"], "hard_quota_threshold")
        self.assertIn("below hard quota threshold", route.candidates[0]["note"])
        self.assertEqual(self.route(10, snapshots, project_reserves={"claude": 10}).selected_provider, "claude")
        self.assertEqual(self.route(10, snapshots, project_reserves={"claude": 15},
                                    priority=TaskPriority.CRITICAL).selected_provider, "claude")
        self.assertIsNone(self.route(21, snapshots, priority=TaskPriority.CRITICAL).selected_provider)
        self.assertIsNone(self.route(0, {"claude": snapshot("claude", 0)}).selected_provider)
        self.assertEqual(self.route(100, {"claude": snapshot("claude", 100)}).selected_provider, "claude")

    def test_fractional_cutoff_includes_exact_usable_capacity(self):
        snapshots = {"claude": snapshot("claude", 50.3)}
        options = {"allowed_providers": ["claude"], "project_reserves": {"claude": 20.2}}
        at_cutoff = self.route(30.1, snapshots, **options)
        self.assertEqual(at_cutoff.selected_provider, "claude")
        self.assertEqual(at_cutoff.candidates[0]["usable_pct"], 30.1)
        below_cutoff = self.route(30.1001, snapshots, **options)
        self.assertEqual(below_cutoff.candidates[0]["status"], "hard_quota_threshold")

    def test_unknown_stale_expired_and_future_telemetry_fail_closed_when_enabled(self):
        options = {"allowed_providers": ["claude"]}
        for snap in (
            None, snapshot("claude", None),
            snapshot("claude", 90, observed_at=(NOW - timedelta(seconds=301)).isoformat()),
            snapshot("claude", 90, observed_at=(NOW + timedelta(seconds=1)).isoformat()),
            snapshot("claude", 90, windows=(QuotaWindow("expired", 90, reset_at=NOW.isoformat()),)),
            snapshot("claude", float("nan")),
        ):
            with self.subTest(snapshot=snap):
                snapshots = {"claude": snap} if snap else {}
                route = self.route(0, snapshots, **options)
                self.assertIsNone(route.selected_provider)
                self.assertEqual(route.candidates[0]["status"], "hard_quota_unknown")
                self.assertEqual(self.route(None, snapshots, **options).selected_provider, "claude")

    def test_shared_pool_bottleneck_and_hold_remain_authoritative(self):
        pool = {"claude": "shared", "codex": "shared"}
        snapshots = {"claude": snapshot("claude", 90), "codex": snapshot("codex", 9)}
        route = self.route(10, snapshots, quota_pools=pool)
        self.assertIsNone(route.selected_provider)
        self.assertEqual([row["raw_pct"] for row in route.candidates], [9, 9])
        snapshots["codex"] = replace(snapshots["codex"], provider_denied=True)
        route = self.route(10, snapshots, quota_pools=pool)
        self.assertEqual({row["status"] for row in route.candidates}, {"shared_pool_exhausted"})

    def test_proactive_warning_is_advisory_until_threshold_denies(self):
        obs = snapshot("claude", 8)
        advisory = QuotaRouter(GlobalConfig())
        warning = advisory.evaluate_proactive_handover("claude", obs, now=NOW)
        self.assertEqual(warning.action, "soft_stop")
        self.assertFalse(warning.quota_limited)
        self.assertEqual(self.route(None, {"claude": obs}).selected_provider, "claude")
        enforced = QuotaRouter(GlobalConfig(hard_quota_threshold_pct=10))
        denial = enforced.evaluate_proactive_handover("claude", obs, now=NOW)
        self.assertEqual(denial.action, "unavailable")
        self.assertTrue(denial.quota_limited)
        self.assertEqual(denial.usable_pct, 8)
        self.assertIn("below hard quota threshold", denial.reason)
        self.assertEqual(enforced.evaluate_proactive_handover("claude", now=NOW).action, "unavailable")
        self.assertEqual(enforced.evaluate_proactive_handover("claude", snapshot("claude", 10), now=NOW).action,
                         "soft_stop")

    def test_persisted_threshold_denies_explicit_managed_run(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            paths = resolve_paths(root / "state")
            save_global_config(paths, GlobalConfig(hard_quota_threshold_pct=15))
            adapter = FakeAdapter("claude", quota_snapshot=snapshot("claude", 14, observed_at=utc_now_iso()))
            engine = OksokoEngine(paths=paths, registry=AdapterRegistry([adapter]))
            project = root / "project"
            project.mkdir()
            engine.init_project(project, allowed_providers=["claude"])
            with self.assertRaisesRegex(WorkerUnavailable, "below hard quota threshold"):
                engine.run_managed_task(project_path=project, prompt="SOLO: Summarize this", director_provider="claude")
            explanation = engine.explain_route(project)
            self.assertIsNone(explanation["selected_provider"])
            self.assertEqual(explanation["candidates"][0]["admission_status"], "hard_quota_threshold")
            self.assertEqual(adapter.calls, [])
