"""Tests for director/worker quota failover, proactive handover, persistent queue, and auto-resume."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine, SubtaskSpec
from oksoko.models import (
    Availability,
    ErrorKind,
    Mode,
    QuotaSnapshot,
    QuotaWindow,
    TaskStatus,
    utc_now_iso,
)


class TestFailoverAndQueue(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.proj = self.root / "failover_repo"
        self.proj.mkdir()
        self.paths = resolve_paths(self.root / "oksoko_home")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _snap(self, provider: str, remaining_pct: float) -> QuotaSnapshot:
        return QuotaSnapshot(
            provider=provider,
            availability=Availability.AVAILABLE,
            observed_at=utc_now_iso(),
            source="fake",
            confidence="high",
            account_scope=f"fixture-{provider}",
            windows=(QuotaWindow("5h", remaining_pct=remaining_pct),),
        )

    def test_director_quota_exhausted_fails_over_to_max_quota_peer(self) -> None:
        claude = FakeAdapter(
            "claude",
            script=[FakeScriptStep(returncode=1, stderr="Error 429: usage limit reached, retry-after: 600")],
            quota_snapshot=self._snap("claude", 20.0),
        )
        codex = FakeAdapter(
            "codex",
            script=[FakeScriptStep(returncode=0, stdout="Codex picked up from checkpoint")],
            quota_snapshot=self._snap("codex", 45.0),
        )
        agy = FakeAdapter(
            "agy",
            script=[FakeScriptStep(returncode=0, stdout="Agy picked up with highest capacity")],
            quota_snapshot=self._snap("agy", 85.0),
        )
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([claude, codex, agy]))
        eng.init_project(self.proj, allowed_providers=["claude", "codex", "agy"], auto_failover=True)

        outcome = eng.run_managed_task(
            project_path=self.proj,
            prompt="Implement feature X",
            director_provider="claude",
        )
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        # Agy had highest remaining capacity (85% vs 45%)!
        self.assertEqual(outcome.director_provider, "agy")
        self.assertEqual(len(outcome.failovers), 1)
        self.assertEqual(outcome.failovers[0]["from"], "claude")
        self.assertEqual(outcome.failovers[0]["to"], "agy")
        # Handover notice must be delivered to new director
        self.assertIn("HANDOVER NOTICE", agy.calls[0].prompt)

    def test_proactive_handover_transfers_before_hard_exhaustion(self) -> None:
        claude = FakeAdapter(
            "claude",
            script=[FakeScriptStep(returncode=0, stdout="Should not even be called")],
            quota_snapshot=self._snap("claude", 13.0),  # reserve 10% -> usable 3% <= 5% handover threshold!
        )
        codex = FakeAdapter(
            "codex",
            script=[FakeScriptStep(returncode=0, stdout="Codex completed proactively")],
            quota_snapshot=self._snap("codex", 70.0),
        )
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([claude, codex]))
        eng.init_project(
            self.proj,
            allowed_providers=["claude", "codex"],
            auto_failover=True,
            quota_reserves={"claude": 10.0},
        )

        outcome = eng.run_managed_task(
            project_path=self.proj,
            prompt="Refactor parser",
            director_provider="claude",
        )
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(outcome.director_provider, "codex")
        self.assertEqual(len(claude.calls), 0)
        self.assertEqual(outcome.failovers[0]["scope"], "proactive_director")

    def test_worker_quota_exhausted_only_replaces_subtask_not_director(self) -> None:
        claude = FakeAdapter(
            "claude",
            script=[FakeScriptStep(returncode=0, stdout="Claude stayed director and synthesized")],
            quota_snapshot=self._snap("claude", 80.0),
        )
        codex = FakeAdapter(
            "codex",
            script=[FakeScriptStep(returncode=1, stderr="429 rate limit exceeded")],
            quota_snapshot=self._snap("codex", 50.0),
        )
        agy = FakeAdapter(
            "agy",
            script=[FakeScriptStep(returncode=0, stdout="Agy completed worker review")],
            quota_snapshot=self._snap("agy", 75.0),
        )
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([claude, codex, agy]))
        eng.init_project(self.proj, allowed_providers=["claude", "codex", "agy"], auto_failover=True)

        outcome = eng.run_managed_task(
            project_path=self.proj,
            prompt="TEAM: Review and ship",
            director_provider="claude",
            subtasks=[SubtaskSpec(description="Audit edge cases", provider="codex")],
        )
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(outcome.director_provider, "claude")
        self.assertEqual(outcome.worker_results[0]["provider"], "agy")
        self.assertEqual(outcome.worker_results[0]["director_unchanged"], "claude")
        self.assertEqual(len(outcome.worker_results[0]["failovers"]), 1)

    def test_all_exhausted_queues_durably_and_respects_project_auto_resume(self) -> None:
        claude = FakeAdapter(
            "claude",
            script=[FakeScriptStep(returncode=1, stderr="429 quota exceeded")],
            quota_snapshot=self._snap("claude", 40.0),
        )
        codex = FakeAdapter(
            "codex",
            script=[FakeScriptStep(returncode=1, stderr="429 usage limit reached")],
            quota_snapshot=self._snap("codex", 50.0),
        )
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([claude, codex]))
        eng.init_project(
            self.proj,
            allowed_providers=["claude", "codex"],
            auto_failover=True,
            auto_resume=False,
        )

        outcome = eng.run_managed_task(
            project_path=self.proj,
            prompt="Build reporting module",
            director_provider="claude",
        )
        self.assertEqual(outcome.task.status, TaskStatus.PAUSED_QUOTA)
        self.assertIsNotNone(outcome.task.next_retry_at)

        # Refresh codex quota -> auto_resume is OFF, so triggered_by_auto=True MUST NOT run!
        codex.set_quota_snapshot(self._snap("codex", 90.0))
        codex.enqueue(FakeScriptStep(returncode=0, stdout="Completed after quota reset"))
        eng.set_quota_snapshot(self._snap("codex", 90.0))

        auto_skipped = eng.resume_project(self.proj, triggered_by_auto=True)
        self.assertEqual(auto_skipped, [])

        # Enable persistent project-level auto_resume -> now auto resume succeeds!
        eng.update_project_config(self.proj, auto_resume=True)
        resumed = eng.resume_project(self.proj, triggered_by_auto=True)
        self.assertEqual(len(resumed), 1)
        self.assertEqual(resumed[0].task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(resumed[0].director_provider, "codex")

        # Pause disables auto_resume cleanly
        paused = eng.pause_project(self.proj)
        self.assertFalse(paused.auto_resume)

    def test_auth_error_does_not_false_trigger_quota_failover(self) -> None:
        claude = FakeAdapter(
            "claude",
            script=[FakeScriptStep(returncode=1, stderr="401 Unauthorized: Not logged in")],
            quota_snapshot=self._snap("claude", 90.0),
        )
        codex = FakeAdapter(
            "codex",
            script=[FakeScriptStep(returncode=0, stdout="Should not run")],
            quota_snapshot=self._snap("codex", 90.0),
        )
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([claude, codex]))
        eng.init_project(self.proj, allowed_providers=["claude", "codex"], auto_failover=True)

        outcome = eng.run_managed_task(
            project_path=self.proj, prompt="Check auth classification", director_provider="claude"
        )
        self.assertEqual(outcome.task.status, TaskStatus.FAILED)
        self.assertEqual(outcome.task.error_kind, ErrorKind.AUTH_REQUIRED)
        self.assertEqual(len(codex.calls), 0)

    def test_ambiguous_external_side_effect_stops_for_manual_review(self) -> None:
        claude = FakeAdapter(
            "claude",
            script=[FakeScriptStep(returncode=1, stderr="429 rate limit")],
            quota_snapshot=self._snap("claude", 60.0),
        )
        codex = FakeAdapter(
            "codex",
            script=[FakeScriptStep(returncode=0, stdout="Should not auto-replay external call")],
            quota_snapshot=self._snap("codex", 80.0),
        )
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([claude, codex]))
        eng.init_project(self.proj, allowed_providers=["claude", "codex"], auto_failover=True)

        outcome = eng.run_managed_task(
            project_path=self.proj,
            prompt="Publish external release",
            director_provider="claude",
            has_external_side_effects=True,
        )
        self.assertEqual(outcome.task.status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(len(codex.calls), 0)


if __name__ == "__main__":
    unittest.main()
