"""Offline tests for verified outcomes and their use in managed work routing."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationService
from oksoko.core import OksokoEngine
from oksoko.models import AgentProfile, Availability, QuotaSnapshot, QuotaWindow
from oksoko.work import WorkService

_CATEGORY = "analysis:summary"
_ROLE = "director"
_ANSWER = "Fixture summary of the supplied material."


def _answer(request, _):
    if request.working_dir.name == "verify":
        return FakeScriptStep(stdout=json.dumps({
            "checks": [{"passed": True, "evidence": _ANSWER, "reason": "Grounded fixture criterion."}] * 3,
        }))
    return FakeScriptStep(stdout=_ANSWER)


class OutcomeEvidenceTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = datetime.now(timezone.utc)
        registry = AdapterRegistry()
        self.adapters = {}
        for name, family, quota in (("codex", "codex", 80), ("codex-2", "codex", 65), ("claude", "claude", 70)):
            adapter = FakeAdapter(name, dynamic_handler=_answer, quota_snapshot=QuotaSnapshot(
                name, Availability.AVAILABLE,
                windows=(QuotaWindow("5h", quota, reset_at=(self.now + timedelta(hours=1)).isoformat()),),
            ))
            self.adapters[name] = adapter
            registry.register(adapter, profile=AgentProfile(name, family, family, auth_profile=name))
        engine = OksokoEngine(
            paths=resolve_paths(root), config=GlobalConfig(allowed_providers=registry.names(), max_retries=0),
            registry=registry,
        )
        self.work = WorkService(ConversationService(engine), start=False)
        self.addCleanup(self.work.close)

    def submit(self):
        return self.work.submit(None, {"text": "Summarize this material", "mode": "auto", "request_id": uuid4().hex})

    def run_summary(self):
        job = self.submit()
        claimed = self.work._claim()
        self.assertEqual(claimed["id"], job["id"])
        self.work._run(claimed)
        result = self.work.get(job["id"])
        self.assertEqual(result["status"], "succeeded", result)
        author, = (metric for metric in result["metrics"] if metric["stage"] == "author")
        return result, author["provider"]

    def metric(self, provider, *, job_id=None, task_id=None, age=0, model=None, effort=None, duration=5.0):
        if job_id is None:
            job_id = self.submit()["id"]
            self.work.cancel(job_id)
        task_id = task_id or uuid4().hex
        self.work.record_metrics([{
            "attempt_id": uuid4().hex, "work_id": job_id, "stage": "author", "task_id": task_id,
            "category": _CATEGORY, "role": _ROLE, "provider": provider, "duration_seconds": duration,
            "quota_points": None, "tokens": None, "created_at": (self.now - timedelta(days=age)).isoformat(),
            "model": model, "effort": effort,
        }])
        return job_id, task_id

    def lookup(self, **kwargs):
        return self.work.outcomes.lookup(_CATEGORY, _ROLE, **kwargs)

    def test_routing_uses_performance_only_with_comparable_evidence_and_quota(self):
        initial, provider = self.run_summary()
        self.assertEqual(provider, "codex")
        with self.work.conversations._database() as connection:
            source, = connection.execute(
                "SELECT verifier FROM panel_work_metrics WHERE work_id = ? AND stage = 'author'", (initial["id"],),
            ).fetchone()
        self.assertEqual(source, "independent_agent")
        self.work.review(initial["id"], initial["review"]["digest"], False)
        with self.work.conversations._database() as connection:
            self.assertEqual(tuple(connection.execute(
                "SELECT verification, verifier FROM panel_work_metrics WHERE work_id = ? AND stage = 'author'",
                (initial["id"],),
            ).fetchone()), (0, "owner"))

        for name in ("codex", "codex-2"):
            self.work.record_verdict(*self.metric(name), False)
        for _ in range(2):
            self.work.record_verdict(*self.metric("claude"), True)
        _, provider = self.run_summary()
        self.assertEqual(provider, "codex")

        self.work.record_verdict(*self.metric("claude"), True)
        measured, provider = self.run_summary()
        self.assertEqual(provider, "claude")
        self.assertIn("3 verified work items", measured["selection"])

        claude = self.adapters["claude"]
        claude.set_quota_snapshot(replace(claude.probe_quota(), windows=(QuotaWindow("5h", 0),)))
        _, provider = self.run_summary()
        self.assertEqual(provider, "codex")

    def test_self_judging_is_rejected_across_profiles(self):
        attempt = self.metric("codex-2")
        for name in ("codex", "codex-2"):
            with self.subTest(verifier=name), self.assertRaisesRegex(ValueError, "own output"):
                self.work.record_verdict(*attempt, True, verifier="independent_agent", verifier_provider=name)
        with self.assertRaisesRegex(ValueError, "requires the verifier"):
            self.work.record_verdict(*attempt, True, verifier="independent_agent")
        self.assertEqual(self.lookup(min_samples=1), {})
        self.work.record_verdict(*attempt, True, verifier="independent_agent", verifier_provider="claude")
        self.assertEqual(self.lookup(min_samples=1), {("codex", None, None): (1.0, 5.0, 1)})

    def test_owner_and_fixed_tests_outrank_independent_agent_in_both_orders(self):
        for source in ("owner", "fixed_tests"):
            for high_first in (False, True):
                with self.subTest(source=source, high_first=high_first):
                    attempt = self.metric("codex", model=source, effort=str(high_first))
                    verdicts = [(False, {"verifier": "independent_agent", "verifier_provider": "claude"}),
                                (True, {"verifier": source})]
                    for passed, kwargs in reversed(verdicts) if high_first else verdicts:
                        self.work.record_verdict(*attempt, passed, **kwargs)
                    self.work.record_verdict(*attempt, False)
                    self.assertEqual(self.lookup(min_samples=1)["codex", source, str(high_first)], (1.0, 5.0, 1))

    def test_profiles_share_family_model_buckets_and_count_each_job_once(self):
        job, _ = self.metric("codex")
        first = self.metric("codex", job_id=job, model="model-a", effort="high", duration=2)
        duplicate = self.metric("codex-2", job_id=job, model="model-a", effort="high", duration=4)
        other_job = self.metric("codex-2", model="model-a", effort="high", duration=7)
        other_model = self.metric("codex-2", model="model-b", effort="high")
        other_effort = self.metric("codex", model="model-a", effort="low")
        for attempt, passed in ((first, True), (duplicate, False), (other_job, True),
                                (other_model, False), (other_effort, False)):
            self.work.record_verdict(*attempt, passed, verifier="fixed_tests")
        self.assertEqual(self.lookup(), {})
        self.assertEqual(self.lookup(min_samples=2), {("codex", "model-a", "high"): (0.75, 5.0, 2)})
        self.assertEqual(set(self.lookup(by=("agent", "model"), min_samples=1)),
                         {("codex", "model-a"), ("codex", "model-b")})

    def test_custom_window_and_minimum_apply_to_distinct_verified_jobs(self):
        recent = self.metric("codex", age=1, duration=3)
        older = self.metric("codex-2", age=20, duration=5)
        outside_default = self.metric("codex", age=75, duration=7)
        self.metric("codex", age=2)
        for attempt, passed in ((recent, True), (older, False), (outside_default, True)):
            self.work.record_verdict(*attempt, passed)
        self.assertEqual(self.lookup(), {})
        self.assertEqual(self.lookup(min_samples=2), {("codex", None, None): (0.5, 4.0, 2)})
        self.assertEqual(self.lookup(window_days=10, min_samples=2), {})
        self.assertEqual(self.lookup(window_days=10, min_samples=1), {("codex", None, None): (1.0, 3.0, 1)})
        self.assertEqual(self.lookup(window_days=90), {("codex", None, None): (2 / 3, 5.0, 3)})

    def test_migration_preserves_legacy_verdicts(self):
        for _ in range(3):
            self.work.record_verdict(*self.metric("codex"), True)
        conversations = self.work.conversations
        with conversations._database() as connection:
            connection.execute("ALTER TABLE panel_work_metrics DROP COLUMN verifier")
        expected = {"codex": (1.0, 5.0, 3), "codex-2": (1.0, 5.0, 3)}
        self.assertEqual(self.work.performance(_CATEGORY, _ROLE), expected)
        reopened = WorkService(conversations, start=False)
        self.addCleanup(reopened.close)
        with conversations._database() as connection:
            self.assertEqual(connection.execute("SELECT DISTINCT verifier FROM panel_work_metrics").fetchone()[0], None)
        self.assertEqual(reopened.performance(_CATEGORY, _ROLE), expected)
