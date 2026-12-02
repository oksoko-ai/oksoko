"""Tests for Hermes-free Core, all 3 directors/workers, SOLO/TEAM, role enforcement, and idempotency."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine, PolicyViolationError, SubtaskSpec
from oksoko.models import ErrorKind, Mode, PermissionScope, TaskStatus
from oksoko.store import FencingTokenError


class TestCoreOrchestration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.proj = self.root / "demo_repo"
        self.proj.mkdir()
        self.paths = resolve_paths(self.root / "oksoko_home")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_engine(self, adapters: list[FakeAdapter], config: GlobalConfig | None = None) -> OksokoEngine:
        reg = AdapterRegistry(adapters)
        return OksokoEngine(paths=self.paths, registry=reg, config=config or GlobalConfig())

    def test_core_runs_without_hermes_installed(self) -> None:
        # Confirm no Hermes module is imported or required by Core
        self.assertFalse(any("hermes" in m.lower() for m in sys.modules))
        eng = self._make_engine([FakeAdapter("claude"), FakeAdapter("codex"), FakeAdapter("agy")])
        eng.init_project(self.proj)
        outcome = eng.run_managed_task(
            project_path=self.proj,
            prompt="SOLO: Verify Hermes-free execution",
            director_provider="claude",
        )
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(outcome.director_provider, "claude")

    def test_each_provider_can_be_director_with_others_as_workers(self) -> None:
        providers = ("claude", "codex", "third-fixture")
        for director in providers:
            peers = [p for p in providers if p != director]
            eng = self._make_engine([FakeAdapter(provider) for provider in providers])
            eng.init_project(self.proj, allowed_providers=list(providers))
            outcome = eng.run_managed_task(
                project_path=self.proj,
                prompt=f"TEAM: Coordinate as {director}",
                director_provider=director,
                subtasks=[
                    SubtaskSpec(description="Independent review 1", provider=peers[0]),
                    SubtaskSpec(description="Independent review 2", provider=peers[1]),
                ],
            )
            self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
            self.assertEqual(outcome.director_provider, director)
            worker_provs = [w["provider"] for w in outcome.worker_results]
            self.assertEqual(worker_provs, peers)

    def test_solo_mode_forbids_worker_delegation(self) -> None:
        eng = self._make_engine([FakeAdapter("claude"), FakeAdapter("codex")])
        eng.init_project(self.proj)
        with self.assertRaises(PolicyViolationError):
            eng.run_managed_task(
                project_path=self.proj,
                prompt="SOLO: Try to sneak a worker",
                director_provider="claude",
                mode=Mode.SOLO,
                subtasks=[SubtaskSpec(description="Disallowed worker")],
            )

    def test_worker_cannot_delegate_or_spoof_director(self) -> None:
        eng = self._make_engine([FakeAdapter("claude"), FakeAdapter("codex")])
        proj = eng.init_project(self.proj)
        dir_sess = eng.store.create_director_session(proj.project_id, "claude", Mode.TEAM)
        wrk_sess = eng.store.create_worker_session(
            proj.project_id, dir_sess.session_id, dir_sess.fencing_token, "codex"
        )

        # Worker attempting to delegate MUST fail with FencingTokenError
        with self.assertRaises(FencingTokenError):
            eng.delegate_subtask(
                project_path=self.proj,
                parent_session_id=wrk_sess.session_id,
                parent_fencing_token=wrk_sess.fencing_token,
                parent_task_id=None,
                spec=SubtaskSpec(description="Recursive delegation attempt"),
            )

        # Fake fencing token MUST fail
        with self.assertRaises(FencingTokenError):
            eng.delegate_subtask(
                project_path=self.proj,
                parent_session_id=dir_sess.session_id,
                parent_fencing_token=9999,
                parent_task_id=None,
                spec=SubtaskSpec(description="Spoofed token attempt"),
            )
        eng.store.release_session(dir_sess.session_id)

    def test_timeout_enforced_and_paid_api_fallback_blocked(self) -> None:
        slow_claude = FakeAdapter(
            "claude",
            script=[FakeScriptStep(returncode=0, stdout="too late", sleep_seconds=5.0)],
        )
        eng = self._make_engine([slow_claude])
        eng.init_project(self.proj)

        with self.assertRaises(PolicyViolationError):
            eng.run_managed_task(
                project_path=self.proj,
                prompt="Attempt paid fallback",
                director_provider="claude",
                allow_paid_api_fallback=True,
            )

        outcome = eng.run_managed_task(
            project_path=self.proj,
            prompt="Run with tight timeout",
            director_provider="claude",
            timeout_seconds=1,
        )
        self.assertEqual(outcome.task.status, TaskStatus.FAILED)
        self.assertEqual(outcome.task.error_kind, ErrorKind.TIMEOUT)

    def test_idempotency_key_prevents_duplicate_execution(self) -> None:
        claude = FakeAdapter("claude")
        eng = self._make_engine([claude])
        eng.init_project(self.proj)

        first = eng.run_managed_task(
            project_path=self.proj,
            prompt="Generate release summary",
            director_provider="claude",
            idempotency_key="release-summary-001",
        )
        second = eng.run_managed_task(
            project_path=self.proj,
            prompt="Generate release summary",
            director_provider="claude",
            idempotency_key="release-summary-001",
        )
        self.assertEqual(first.task.task_id, second.task.task_id)
        self.assertEqual(len(claude.calls), 1)


if __name__ == "__main__":
    unittest.main()
