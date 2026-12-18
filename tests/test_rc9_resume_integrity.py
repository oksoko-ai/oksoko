"""Prompt replay tests with synthetic credentials and no provider services."""

import json
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import TestCase

import test_rc5_stabilization as fixtures
from oksoko.adapters.fake import FakeAdapter
from oksoko.cli import main
from oksoko.core import PolicyViolationError, SubtaskSpec, requires_original_prompt
from oksoko.mcp_server import OksokoMCPServer
from oksoko.models import ErrorKind, TaskStatus
from oksoko.security import redact_secrets


class PromptReplayTests(TestCase):
    setUp = fixtures.RC5StabilizationTests.setUp
    git = fixtures.RC5StabilizationTests.git
    engine = fixtures.RC5StabilizationTests.engine

    def test_resume_and_colliding_resubmissions_do_not_launch(self):
        adapter = FakeAdapter("d", quota_snapshot=fixtures.quota("d", 0))
        engine = self.engine(adapter)
        project = engine.require_project(self.repo)
        key = "fixture-replay"
        first = "Keep going with PASSWORD=guess-one"
        second = "Keep going with PASSWORD=guess-two"
        self.assertNotEqual(first, second)
        self.assertEqual(redact_secrets(first), redact_secrets(second))

        def run(prompt):
            return engine.run_managed_task(project_path=self.repo, prompt=prompt, idempotency_key=key)

        original = run(first).task
        self.assertEqual(original.status, TaskStatus.PAUSED_QUOTA)
        self.assertTrue(requires_original_prompt(original))
        adapter.set_quota_snapshot(fixtures.quota("d", 90))

        out = StringIO()
        with redirect_stdout(out), redirect_stderr(StringIO()):
            self.assertEqual(main(["--project", str(self.repo), "--json", "resume", "--force", "--agent", "d"],
                                  engine=engine), 2)
        review, = json.loads(out.getvalue())["requires_original_prompt"]
        self.assertEqual((review["idempotency_key"], review["status"]), (key, "blocked"))
        for text in (first, second, redact_secrets(first)):
            with self.assertRaisesRegex(PolicyViolationError, "Manual review"):
                run(text)
        self.assertEqual(engine.store.get_task(original.task_id).status, TaskStatus.BLOCKED)
        self.assertEqual(engine.store.count_attempts(original.task_id), 0)
        self.assertEqual(engine.resume_project(self.repo, force=True), [])
        self.assertEqual(len(engine.store.list_events(project_id=project.project_id,
                                                     event_type="recovery.prompt_resubmission_required")), 1)
        self.assertFalse(adapter.calls)
        for p in Path(engine.paths.state_dir).parent.rglob("*"):
            if p.is_file():
                data = p.read_bytes()
                self.assertNotIn(b"guess-one", data)
                self.assertNotIn(b"guess-two", data)

        server = OksokoMCPServer(engine, bound_project_path=self.repo)
        server.handle_message({"jsonrpc": "2.0", "id": 0, "method": "initialize"})
        reply = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "oksoko_status", "arguments": {"project_path": str(self.repo)},
        }})
        task, = json.loads(reply["result"]["content"][0]["text"])["tasks"]
        self.assertEqual(task["idempotency_key"], key)
        self.assertTrue(task["requires_original_prompt"])

    def test_clean_task_after_many_prompt_blocks_still_runs(self):
        adapter = FakeAdapter("d", quota_snapshot=fixtures.quota("d", 0))
        engine = self.engine(adapter)
        engine.init_project(self.repo, allowed_providers=["d"], auto_resume=True)
        for i in range(25):
            engine.run_managed_task(project_path=self.repo, prompt=f"Work with TOKEN=opaque-{i}",
                                    idempotency_key=f"review-{i}")
        healthy = engine.run_managed_task(project_path=self.repo, prompt="Work on ordinary text",
                                          idempotency_key="healthy").task
        adapter.set_quota_snapshot(fixtures.quota("d", 90))
        actual, = engine.resume_project(self.repo, triggered_by_auto=True, force=True)
        self.assertEqual((actual.task.task_id, actual.task.status), (healthy.task_id, TaskStatus.SUCCEEDED))
        self.assertEqual(len(engine.prompt_review_tasks(self.repo)), 25)
        self.assertEqual(len(adapter.calls), 1)

    def test_team_prompt_review_preserves_completed_worker(self):
        director = FakeAdapter("d", quota_snapshot=fixtures.quota("d", 90))
        worker = FakeAdapter("w", quota_snapshot=fixtures.quota("w", 90))
        engine = self.engine(director, worker)
        opts = dict(project_path=self.repo, prompt="Use PASSWORD=opaque-fixture", director_provider="d",
                    idempotency_key="terminal", subtasks=[SubtaskSpec("Safe worker action", "w")])
        completed = engine.run_managed_task(**opts).task
        child, = engine.store.list_child_tasks(completed.task_id)
        self.assertEqual((completed.status, child.status), (TaskStatus.SUCCEEDED, TaskStatus.SUCCEEDED))
        with self.assertRaisesRegex(PolicyViolationError, "Manual review"):
            engine.run_managed_task(**opts)
        self.assertEqual(engine.resume_project(self.repo, force=True), [])
        self.assertEqual(engine.store.get_task(child.task_id), child)
        self.assertEqual((len(director.calls), len(worker.calls)), (1, 1))

    def test_completed_write_delivery_survives_coordinator_quota_restart(self):
        director = FakeAdapter("d", quota_snapshot=fixtures.quota("d", 90), script=[
            fixtures.FakeScriptStep(returncode=1, stderr="429 rate limit exceeded"),
        ])
        worker = FakeAdapter("w", quota_snapshot=fixtures.quota("w", 90), script=[
            fixtures.FakeScriptStep(write_file=("delivered.txt", "verified worker output")),
        ])
        engine = self.engine(director, worker)
        request = {
            "project_path": self.repo,
            "prompt": "Coordinate a workspace edit",
            "director_provider": "d",
            "idempotency_key": "delivery-restart",
            "permission_scope": fixtures.PermissionScope.WORKSPACE_WRITE,
            "subtasks": [SubtaskSpec(
                "Write the requested file", "w", permission_scope=fixtures.PermissionScope.WORKSPACE_WRITE,
            )],
        }
        outcome = engine.run_managed_task(**request)
        child, = engine.store.list_child_tasks(outcome.task.task_id)
        self.assertEqual((outcome.task.status, child.status),
                         (TaskStatus.NEEDS_REVIEW, TaskStatus.SUCCEEDED))
        self.assertEqual(outcome.task.error_kind, ErrorKind.QUOTA_EXHAUSTED)
        self.assertEqual((len(director.calls), len(worker.calls)), (1, 1))
        capture = engine.inspect_deliverable(self.repo, child.task_id)
        self.assertTrue(capture["verified"])
        self.assertFalse((self.repo / "delivered.txt").exists())
        self.assertEqual(engine.store.count_attempts(child.task_id), 1)

        new_director = FakeAdapter("d", quota_snapshot=fixtures.quota("d", 90))
        new_worker = FakeAdapter("w", quota_snapshot=fixtures.quota("w", 90))
        restarted = self.engine(new_director, new_worker, register=False)
        self.assertEqual(restarted.resume_project(self.repo, force=True), [])
        replay = restarted.run_managed_task(**request)
        self.assertEqual((replay.task.task_id, replay.task.status),
                         (outcome.task.task_id, TaskStatus.NEEDS_REVIEW))
        self.assertEqual(restarted.store.get_task(child.task_id), child)
        same_capture = restarted.inspect_deliverable(self.repo, child.task_id)
        self.assertTrue(same_capture["verified"])
        self.assertEqual(same_capture["manifest_sha256"], capture["manifest_sha256"])
        self.assertEqual(restarted.store.count_attempts(child.task_id), 1)
        self.assertEqual((new_director.calls, new_worker.calls), ([], []))
        self.assertFalse((self.repo / "delivered.txt").exists())

    def test_legacy_raw_header_and_altered_team_child_stop_before_dispatch(self):
        adapter = FakeAdapter("d", quota_snapshot=fixtures.quota("d", 0))
        engine = self.engine(adapter)
        old = engine.run_managed_task(project_path=self.repo, prompt="Ordinary RC8 fixture",
                                       idempotency_key="legacy").task
        with engine.store.transaction() as db:
            db.execute("UPDATE tasks SET description = ? WHERE task_id = ?",
                       ('-H "Authorization: Custom fixture-legacy-opaque"', old.task_id))
        team = engine.run_managed_task(project_path=self.repo, prompt="TEAM fixture",
                                        idempotency_key="team", subtasks=[SubtaskSpec("Use PASSWORD=opaque")]).task
        adapter.set_quota_snapshot(fixtures.quota("d", 90))
        self.assertEqual(engine.resume_project(self.repo, force=True), [])
        self.assertEqual(engine.store.get_task(old.task_id).status, TaskStatus.BLOCKED)
        self.assertEqual(engine.store.get_task(team.task_id).status, TaskStatus.BLOCKED)
        self.assertFalse(engine.store.list_child_tasks(team.task_id))
        self.assertFalse(adapter.calls)
