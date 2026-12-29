"""Managed failure memory, replay and bounded recovery context using only offline fixtures."""

import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.base import RunResult
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.opencode import OpenCodeModelSelection
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine, SubtaskSpec
from oksoko.models import Availability, ErrorKind, Mode, QuotaSnapshot, QuotaWindow, TaskStatus, utc_now_iso
from oksoko.opencode_models import OpenCodeModelHistory, rank_free_models


class ProjectFailureTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.root), "OKSOKO_HOME": str(self.root / "private"), "OKSOKO_MANAGED_ROLE": "",
        }))
        self.paths = resolve_paths(self.root / "private")
        self.primary = FakeAdapter("primary")
        self.peer = FakeAdapter("peer")
        self.registry = AdapterRegistry([self.primary, self.peer])
        self.engine = self.reopen()
        self.a, self.b = self.root / "alpha", self.root / "beta"
        for project in (self.a, self.b):
            project.mkdir()
            self.engine.init_project(project, allowed_providers=self.registry.names(), auto_failover=True)

    def reopen(self):
        return OksokoEngine(paths=self.paths, registry=self.registry)

    def run_task(self, prompt, *, project=None, provider="primary", **options):
        return self.engine.run_managed_task(
            project_path=project or self.a, prompt=prompt, director_provider=provider, idempotent=True, **options,
        )

    def auth_failure(self, key, *, project=None):
        self.primary.enqueue(FakeScriptStep(returncode=1, stderr="401 Unauthorized: Not logged in"))
        result = self.run_task("Inspect the fixture", project=project, idempotency_key=key)
        self.assertEqual(result.task.error_kind, ErrorKind.AUTH_REQUIRED)
        return result

    def payload(self, prompt):
        match = re.search(r'<untrusted_project_memory source="failure_memory">\n(.*?)\n</untrusted_project_memory>',
                          prompt, re.DOTALL)
        self.assertIsNotNone(match)
        return json.loads(match[1])

    def test_distinct_tasks_share_one_signature_and_replay_never_counts(self):
        first = self.auth_failure("one")
        self.engine = self.reopen()
        second = self.auth_failure("two")
        self.assertNotEqual(first.task.task_id, second.task.task_id)
        before, = self.engine.list_failure_memory(self.a)
        self.assertEqual((before["error_kind"], before["occurrences"]), ("auth_required", 2))
        for key, original in (("one", first), ("two", second)):
            replay = self.run_task("Inspect the fixture", idempotency_key=key)
            self.assertEqual(replay.task.task_id, original.task.task_id)
            # A repeated settlement notification also has to be a no-op.
            self.engine._remember_failure(original.task, original.task.error_kind)
        self.assertEqual(len(self.primary.calls), 2)
        self.assertEqual(self.reopen().list_failure_memory(self.a), [before])
        self.assertEqual(self.engine.list_failure_memory(self.b), [])
        self.auth_failure("one", project=self.b)
        other, = self.engine.list_failure_memory(self.b)
        self.assertEqual(other["occurrences"], 1)
        self.assertEqual(self.engine.list_failure_memory(self.a), [before])

    def test_no_free_text_in_database_or_reusable_failure_checkpoint(self):
        markers = ("private-goal", "private-output", "private-note", "private-profile@example.invalid",
                   "/private/hidden/file", "ghp_" + "Q" * 30, "opaque-key")
        self.engine.set_memory("personal", "note", markers[2])
        self.primary.enqueue(FakeScriptStep(
            returncode=1, stdout=markers[1], stderr="401 Not logged in " + " ".join(markers[2:]),
        ))
        result = self.run_task(markers[0], include_personal_memory=True, idempotency_key=markers[6])
        self.assertEqual(result.task.error_kind, ErrorKind.AUTH_REQUIRED)
        raw = self.engine._failure_memory.path.read_bytes()
        self.run_task("Investigate authentication")
        for marker in (*markers, str(self.a)):
            self.assertNotIn(marker.encode(), raw)
        for marker in markers:
            self.assertNotIn(marker, self.primary.calls[-1].prompt)

    def test_only_linked_verified_recovery_is_reused_in_scope(self):
        failure = self.auth_failure("failed")
        self.engine._failure_memory.record_failure(
            failure.task.project_id, "auth_required", "private legacy summary", "unverified legacy hint",
        )
        self.run_task("Investigate login")
        self.run_task("Verify auth_required")
        self.assertNotIn("failure_memory", self.primary.calls[-1].prompt)
        rerun = self.engine.rerun_task(failure.task.task_id, project_path=self.a, confirm=True)
        self.assertEqual(rerun.task.status, TaskStatus.SUCCEEDED)
        self.assertTrue(self.engine.store.completion_verified(rerun.task.task_id))
        self.engine = self.reopen()
        self.run_task("Check sign-in")
        prompt = self.primary.calls[-1].prompt
        source, = self.payload(prompt)["sources"]
        self.assertEqual(source["source_kind"], "verified_recovery")
        self.assertIn("auth_required", source["content"])
        self.assertNotIn("legacy", prompt)
        self.assertFalse(source["truncated"])
        self.assertRegex(source["source_ref"], r"^failure:[a-f0-9]{64}$")
        for goal, options in (("Review an unrelated change", {}), ("Check login", {"project": self.b}),
                              ("Check login", {"mode": Mode.CHAT})):
            with self.subTest(goal=goal, options=options):
                self.run_task(goal, **options)
                self.assertNotIn("failure_memory", self.primary.calls[-1].prompt)

    def test_failed_worker_is_counted_once_and_parent_is_not_another_occurrence(self):
        self.peer.enqueue(FakeScriptStep(returncode=1, stderr="401 Not logged in"))
        result = self.run_task("Review", mode=Mode.TEAM, subtasks=[SubtaskSpec("Check login", "peer")])
        self.assertEqual(result.task.error_kind, ErrorKind.AUTH_REQUIRED)
        row, = self.engine.list_failure_memory(self.a)
        self.assertEqual(row["occurrences"], 1)
        self.assertFalse(row["resolution_hint"])

    def test_follow_up_worker_and_handover_receive_the_same_verified_fact(self):
        failure = self.auth_failure("failed")
        rerun = self.engine.rerun_task(failure.task.task_id, project_path=self.a, confirm=True)
        self.assertEqual(rerun.task.status, TaskStatus.SUCCEEDED)
        self.run_task("Review the change", mode=Mode.TEAM, subtasks=[SubtaskSpec("Check login", "peer")])
        fact = self.payload(self.peer.calls[-1].prompt)
        self.assertNotIn("failure_memory", self.primary.calls[-1].prompt)
        self.primary.enqueue(FakeScriptStep(returncode=1, stderr="429 rate limit reached"))
        result = self.run_task("Investigate authentication")
        self.assertEqual((result.task.status, result.director_provider), (TaskStatus.SUCCEEDED, "peer"))
        self.assertIn("HANDOVER NOTICE", self.peer.calls[-1].prompt)
        self.assertEqual(self.payload(self.peer.calls[-1].prompt), fact)
        self.assertEqual(self.payload(self.primary.calls[-1].prompt), fact)

    def test_verified_handover_and_bounded_context_survive_restart(self):
        for adapter in (self.primary, self.peer):
            adapter.set_quota_snapshot(QuotaSnapshot(
                provider=adapter.name, availability=Availability.AVAILABLE, observed_at=utc_now_iso(),
                source="fake", confidence="high", windows=(QuotaWindow("5h", remaining_pct=80),),
            ))
        self.primary.enqueue(FakeScriptStep(returncode=1, stderr="429 rate limit reached"))
        outcome = self.run_task("Inspect available quota", idempotency_key="transfer")
        self.assertEqual((outcome.task.status, outcome.director_provider), (TaskStatus.SUCCEEDED, "peer"))
        self.assertIn("HANDOVER NOTICE", self.peer.calls[-1].prompt)
        self.assertNotIn("verified_recovery", self.peer.calls[-1].prompt)
        self.engine = self.reopen()
        row, = self.engine.list_failure_memory(self.a)
        self.assertEqual((row["error_kind"], row["occurrences"]), ("quota_exhausted", 1))
        self.assertIn("handover", row["resolution_hint"])
        self.run_task("Check quota", provider="peer")
        payload = self.payload(self.peer.calls[-1].prompt)
        self.assertEqual(payload["omitted"], 0)
        self.assertIn(row["resolution_hint"], payload["sources"][0]["content"])
        with patch("oksoko.memory_layers._FAILURE_CONTEXT_BYTES", 270):
            self.run_task("Check quota", provider="peer")
        self.assertEqual(self.payload(self.peer.calls[-1].prompt), {"sources": [], "omitted": 1})
        self.assertEqual(self.engine.list_failure_memory(self.a), [row])

    def test_execution_errors_remain_diagnostic_and_do_not_lower_model_rank(self):
        task = self.auth_failure("score").task
        attempt, = self.engine.store.list_attempts(task.task_id)
        model, peer = "opencode/alpha-free", "opencode/beta-free"
        selection = OpenCodeModelSelection()
        for kind in (ErrorKind.AUTH_REQUIRED, ErrorKind.QUOTA_EXHAUSTED, ErrorKind.NETWORK_ERROR,
                     ErrorKind.PROCESS_ERROR, ErrorKind.TIMEOUT, ErrorKind.PAID_API):
            self.engine._record_opencode_model_outcome(
                selection, RunResult("opencode", False, "", kind, raw_metadata={"opencode_model": model}),
                launched=True, project_id=task.project_id, task_id=task.task_id, attempt_id=attempt["attempt_id"],
            )
        rows = OpenCodeModelHistory(self.paths.state_dir).read()
        self.assertEqual(len(rows), 6)
        self.assertEqual(rank_free_models([peer, model], rows, selection.category, selection.role), (model, peer))
        history = OpenCodeModelHistory(self.paths.state_dir)
        history.record(model, selection.category, selection.role, ok=False, duration_seconds=1)
        self.assertEqual(rank_free_models([peer, model], history.read(), selection.category, selection.role),
                         (peer, model))
