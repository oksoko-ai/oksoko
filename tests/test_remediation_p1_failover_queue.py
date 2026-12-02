"""Regression tests for P1-01, P1-06, P1-07, P2-04, and P2-05 (failover replay safety, durable recipe, mandatory workers, idempotency)."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine, PolicyViolationError, SubtaskSpec
from oksoko.models import (
    Availability,
    Mode,
    PermissionScope,
    QuotaSnapshot,
    QuotaWindow,
    TaskStatus,
    utc_now_iso,
)


def ledger_adapter(name: str, ledger: Path, returncode: int, stderr: str = "", quota_snapshot=None):
    """Use a trusted offline fixture that records every launched side effect."""
    adapter = FakeAdapter(name, quota_snapshot=quota_snapshot)

    def build_command(request):
        adapter.calls.append(request)
        code = (
            f"import pathlib, sys\n"
            f"p = pathlib.Path({str(ledger)!r})\n"
            f"with open(p, 'a', encoding='utf-8') as f: f.write({name!r} + '\\n')\n"
            f"sys.stdout.write('ran ' + {name!r})\n"
            f"sys.stderr.write({stderr!r})\n"
            f"sys.exit({returncode!r})\n"
        )
        return [sys.executable, "-I", "-B", "-c", code]

    adapter.build_command = build_command
    return adapter


class TestP1FailoverQueueAndMandatoryWorkers(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.proj = self.root / "proj"
        self.proj.mkdir()
        (self.proj / "subdir").mkdir()
        self.paths = resolve_paths(self.root / "state")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _snap(self, provider: str, pct: float) -> QuotaSnapshot:
        return QuotaSnapshot(
            provider=provider,
            availability=Availability.AVAILABLE,
            observed_at=utc_now_iso(),
            source="fake",
            confidence="high",
            account_scope=f"fixture-{provider}",
            windows=(QuotaWindow("5h", remaining_pct=pct),),
        )

    def test_p1_01_write_scope_failover_blocks_double_execution_unless_explicitly_idempotent(self) -> None:
        ledger = self.root / "ledger.txt"
        a1 = ledger_adapter(
            "claude", ledger, returncode=1, stderr="429 quota exceeded", quota_snapshot=self._snap("claude", 40.0)
        )
        a2 = ledger_adapter(
            "codex", ledger, returncode=0, quota_snapshot=self._snap("codex", 80.0)
        )
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([a1, a2], opt_in_approved=True))
        eng.init_project(self.proj, allowed_providers=["claude", "codex"], auto_failover=True)

        # WORKSPACE_WRITE without explicit idempotent=True MUST stop at NEEDS_REVIEW after first attempt!
        out = eng.run_managed_task(
            project_path=self.proj,
            prompt="Apply non-idempotent migration",
            director_provider="claude",
            permission_scope=PermissionScope.WORKSPACE_WRITE,
            idempotency_key="mig-001",
        )
        self.assertEqual(out.task.status, TaskStatus.NEEDS_REVIEW)
        lines = ledger.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1, f"Expected exactly 1 attempt, got {lines}")
        self.assertEqual(len(a2.calls), 0)

    def test_p1_06_queued_team_task_preserves_subdir_model_and_subtasks_on_resume(self) -> None:
        # Start with claude exhausted so TEAM task queues immediately!
        exhausted = QuotaSnapshot(
            provider="claude",
            availability=Availability.EXHAUSTED,
            observed_at=utc_now_iso(),
            source="fake",
            confidence="high",
            account_scope="fixture-claude",
        )
        claude = FakeAdapter("claude", quota_snapshot=exhausted)
        codex = FakeAdapter(
            "codex",
            quota_snapshot=QuotaSnapshot(
                provider="codex",
                availability=Availability.EXHAUSTED,
                observed_at=utc_now_iso(),
                source="fake",
                confidence="high",
                account_scope="fixture-codex",
            ),
        )
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([claude, codex]))
        eng.init_project(
            self.proj,
            allowed_providers=["claude", "codex"],
            auto_failover=True,
            auto_resume=True,
        )

        queued_out = eng.run_managed_task(
            project_path=self.proj,
            prompt="TEAM: Analyze subdir carefully",
            mode=Mode.TEAM,
            working_subdir="subdir",
            model="custom-model-v1",
            subtasks=[SubtaskSpec(description="Mandatory check", provider="codex", mandatory=True)],
        )
        self.assertEqual(queued_out.task.status, TaskStatus.PAUSED_QUOTA)

        # Refresh both quotas and resume!
        claude.set_quota_snapshot(self._snap("claude", 90.0))
        codex.set_quota_snapshot(self._snap("codex", 85.0))
        eng.set_quota_snapshot(self._snap("claude", 90.0))
        eng.set_quota_snapshot(self._snap("codex", 85.0))

        resumed = eng.resume_project(self.proj, force=True)
        self.assertEqual(len(resumed), 1)
        self.assertEqual(resumed[0].task.status, TaskStatus.SUCCEEDED)
        # Verify exact subdir, model, and mandatory worker WERE preserved and executed!
        self.assertEqual(len(resumed[0].worker_results), 1)
        self.assertEqual(resumed[0].worker_results[0]["provider"], "codex")
        self.assertEqual(claude.calls[0].working_dir.name, "subdir")
        self.assertEqual(claude.calls[0].model, "custom-model-v1")

    def test_p1_07_mandatory_worker_paused_blocks_parent_success_and_resumes_cleanly(self) -> None:
        claude = FakeAdapter(
            "claude",
            script=[FakeScriptStep(stdout="Director finished after worker succeeded")],
            quota_snapshot=self._snap("claude", 80.0),
        )
        codex = FakeAdapter(
            "codex",
            script=[
                FakeScriptStep(returncode=1, stderr="429 quota exceeded"),
                FakeScriptStep(returncode=0, stdout="Worker completed on retry"),
            ],
            quota_snapshot=self._snap("codex", 50.0),
        )
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([claude, codex]))
        eng.init_project(
            self.proj,
            allowed_providers=["claude", "codex"],
            auto_failover=False,
        )

        out = eng.run_managed_task(
            project_path=self.proj,
            prompt="TEAM: Ship only after mandatory review",
            director_provider="claude",
            subtasks=[SubtaskSpec(description="Mandatory review", provider="codex", mandatory=True)],
        )
        # Parent MUST NOT succeed while mandatory worker is paused_quota!
        self.assertEqual(out.task.status, TaskStatus.PAUSED_QUOTA)
        self.assertEqual(len(claude.calls), 0)

        # Once codex recovers, resume executes worker AND completes parent!
        codex.set_quota_snapshot(self._snap("codex", 80.0))
        eng.set_quota_snapshot(self._snap("codex", 80.0))
        resumed = eng.resume_project(self.proj, force=True)
        self.assertEqual(len(resumed), 1)
        self.assertEqual(resumed[0].task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(resumed[0].worker_results[0]["status"], "succeeded")

    def test_p2_05_idempotent_replay_with_disabled_adapter_returns_cached_without_leaking_lease(self) -> None:
        claude = FakeAdapter("claude", quota_snapshot=self._snap("claude", 90.0))
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([claude]))
        proj = eng.init_project(self.proj, allowed_providers=["claude"])

        first = eng.run_managed_task(
            project_path=self.proj,
            prompt="Compute summary",
            idempotency_key="idem-fixed-1",
        )
        self.assertEqual(first.task.status, TaskStatus.SUCCEEDED)

        # Disable the ONLY adapter, then replay the exact same idempotent request ->
        # MUST return cached SUCCEEDED result cleanly AND leave NO leaked active lease!
        eng.disable_adapter("claude")
        replay = eng.run_managed_task(
            project_path=self.proj,
            prompt="Compute summary",
            idempotency_key="idem-fixed-1",
        )
        self.assertEqual(replay.task.task_id, first.task.task_id)
        self.assertEqual(replay.task.status, TaskStatus.SUCCEEDED)
        lease = eng.store.get_lease(proj.project_id)
        self.assertFalse(lease.active if lease else False)

        # Reusing the same idempotency_key with a DIFFERENT prompt MUST raise PolicyViolationError!
        with self.assertRaises(PolicyViolationError):
            eng.run_managed_task(
                project_path=self.proj,
                prompt="Completely different prompt!",
                idempotency_key="idem-fixed-1",
            )


if __name__ == "__main__":
    unittest.main()
