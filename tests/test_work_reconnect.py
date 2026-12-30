"""Offline reconnection, stored receipts and retained storage."""

import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import test_v088_shared_feedback as shared
import test_v088_validation_and_autopilot as bounded
import test_v089_smart_launch as launch
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.cli import main
from oksoko.conversation import ConversationService
from oksoko.work import WorkService
from oksoko.work_execution import AUTOPILOT_BUDGET_STAGE, WorkExecution, recovered_stage, work_workspace


class ReconnectTests(unittest.TestCase):
    setUp = shared.SharedFeedbackTests.setUp
    client = shared.SharedFeedbackTests.client
    call = shared.SharedFeedbackTests.call
    cli = shared.SharedFeedbackTests.cli
    owner = shared.SharedFeedbackTests.owner

    def denied(self, project, *args):
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            self.assertNotEqual(main(["--json", "--project", str(project), "work", *args], engine=self.engine), 0)

    def test_local_actions_check_owner_and_project_before_mutation(self):
        remote = self.call(self.owner(), "work_submit", self.first, mode="auto", request_id="id", text="Review")
        local = self.cli("submit", "--mode", "auto", "--request-id", "id", "Review", project=self.first)
        self.assertEqual(local["project_id"], self.engine.require_project(self.first).project_id)
        self.assertEqual([j["id"] for j in self.cli("list", project=self.first)["jobs"]], [local["id"]])
        for action in ("status", "cancel"):
            self.denied(self.first, action, remote["id"])
            self.denied(self.second, action, local["id"])
        self.denied(self.first, "submit", "--mode", "auto", "--folder", "second", "Review")
        self.denied(self.first, "submit", "--mode", "auto", "--request-id", "", "Review")
        self.assertEqual(self.cli("status", local["id"])["status"], "queued")
        self.assertEqual(self.call(self.owner(), "work_status", self.first, job_id=remote["id"])["status"], "queued")
        canceled = self.call(self.owner(), "work_cancel", self.first, job_id=remote["id"])
        self.assertTrue(canceled["terminal"])
        self.assertEqual(canceled["job_id"], remote["id"])

    def test_actionable_stops_are_not_terminal_or_replayed_on_reconnect(self):
        server = self.owner()
        job = self.call(server, "work_submit", self.first, mode="auto", text="Review", request_id="held")
        service = server._work_service
        for status in ("paused_quota", "blocked", "needs_review", "interrupted"):
            with service.conversations._database() as db:
                db.execute("UPDATE panel_work SET status=? WHERE id=?", (status, job["id"]))
            result = self.call(self.owner(), "work_missed", self.first)
            self.assertEqual(result["jobs"], [])
            item, = result["attention"]
            self.assertEqual((item["job_id"], item["status"]), (job["id"], status))
            self.assertFalse(self.call(self.owner("b"), "work_missed", self.first)["attention"])
            self.assertFalse(self.call(self.owner(), "work_missed", self.second)["attention"])
            self.assertFalse(self.cli("missed", project=self.first)["attention"])
            self.assertIsNone(service._claim())

    def test_confirmed_local_share_only_suppresses_local_notification(self):
        service = WorkService(ConversationService(self.engine), start=False)
        self.addCleanup(service.close)
        job = self.cli("submit", "--mode", "shadow", "Review", project=self.first)
        service._run(service._claim())
        for state in ("unknown", "sent"):
            service._share_status(job["id"], state)
            self.assertTrue(self.cli("missed", project=self.first)["jobs"])
        link = {"chat_id": 1, "owner_user_id": 1, "telegram_message_id": 42,
                "bot_binding": "fixture", "shared_digest": "fixture"}
        service._share_status(job["id"], "sent", link=link)
        self.assertFalse(self.cli("missed", project=self.first)["jobs"])
        self.assertEqual(self.cli("status", job["id"])["status"], "succeeded")
        remote = self.call(self.owner(), "work_submit", self.first, mode="shadow", request_id="id", text="Review")
        service._run(service._claim())
        service._share_status(remote["id"], "sent", link=dict(link, telegram_message_id=43))
        result, = self.call(self.owner(), "work_missed", self.first)["jobs"]
        self.assertEqual(result["job_id"], remote["id"])

    def test_empty_saved_stage_cannot_authorize_redispatch(self):
        service = WorkService(ConversationService(self.engine), start=False)
        self.addCleanup(service.close)
        job = service.submit(None, {"mode": "shadow", "text": "Review", "request_id": "empty"})
        claimed = service._claim()
        service.save_stage(job["id"], "watch", {})
        with patch.object(self.engine, "run_managed_task") as launch:
            service._run(claimed)
            launch.assert_not_called()
        self.assertEqual(service.get(job["id"])["status"], "needs_review")

    def test_retained_copy_size_does_not_follow_links(self):
        service = WorkService(ConversationService(self.engine), start=False)
        self.addCleanup(service.close)
        job = self.cli("submit", "--mode", "auto", "Review", project=self.first)
        with service.conversations._database() as db:
            db.execute("UPDATE panel_work SET status='blocked' WHERE id=?", (job["id"],))
        root = work_workspace(self.engine, job["id"], "snapshot")
        root.mkdir(parents=True)
        (root / "keep").write_bytes(b"1234")
        link = root / "link"
        link.symlink_to(self.first, target_is_directory=True)
        result = self.cli("status", job["id"], project=self.first)
        self.assertEqual(result["private_copy"], str(root.parent))
        self.assertEqual(result["private_copy_bytes"], 4 + link.lstat().st_size)
        self.assertTrue((root / "keep").exists())


class AutopilotRecoveryTests(unittest.TestCase):
    setUp = bounded.WorkExecutionAndBoundedAutopilotTests.setUp
    make_service = bounded.WorkExecutionAndBoundedAutopilotTests.make_service
    _claim_bounded = bounded.WorkExecutionAndBoundedAutopilotTests._claim_bounded

    def test_invalid_or_expired_clock_blocks_even_image_processing(self):
        agent = FakeAdapter("one")
        service = self.make_service([agent])
        for stamp, status in (("bad", "needs_review"),
                              ((datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(), "failed")):
            job = self._claim_bounded(service)
            job["attachment"] = '{"name":"test.png","data":"AQ=="}'
            service.save_stage(job["id"], AUTOPILOT_BUDGET_STAGE, {"complete": True, "started_at": stamp})
            with patch.object(WorkExecution, "_read_image") as image:
                service._run(job)
                image.assert_not_called()
            self.assertEqual(service.get(job["id"])["status"], status)
        self.assertFalse(agent.calls)


class DirectReceiptTests(unittest.TestCase):
    setUp = launch.SmartLaunchTests.setUp
    git = launch.SmartLaunchTests.git
    cli = launch.SmartLaunchTests.cli

    def test_team_recovery_needs_verified_required_children_and_known_recipe(self):
        result = self.cli("run", "--agent", "director", "--delegate", "worker:Review", "Review")
        store = self.engine.store
        parent = store.get_task(result["task_id"])
        attempts = store.list_attempts(parent.task_id)
        children = store.list_child_tasks(parent.task_id)
        self.assertTrue(parent.execution_spec["subtasks"][0]["mandatory"])
        for version in (1, 2, 3):
            task = replace(parent, execution_spec=dict(parent.execution_spec, version=version))
            self.assertIsNone(recovered_stage(self.engine, task, attempts, [], complete_frame=True))
            restored = recovered_stage(self.engine, task, attempts, children, complete_frame=True)
            self.assertEqual(restored is not None, version in (1, 2))
        with patch.object(store, "completion_verified", side_effect=lambda key: key == parent.task_id):
            self.assertIsNone(recovered_stage(self.engine, parent, attempts, children, complete_frame=True))

    def test_direct_write_reports_only_changes_observed_during_the_attempt(self):
        (self.repo / "already-dirty.txt").write_text("keep")
        self.director.enqueue(FakeScriptStep(write_file=("tracked.txt", "edited")))
        result = self.cli("run", "--agent", "director", "--scope", "workspace_write", "Edit")
        row, = result["receipt"]
        self.assertEqual(row["delivery"], {
            "state": "observed_in_project", "changed_files": ["tracked.txt"], "file_count": 1,
        })
        self.assertEqual(self.cli("task-status", result["task_id"], "--receipt")["receipt"], result["receipt"])
        self.assertEqual(len(self.director.calls), 1)

    def test_applied_delivery_requires_the_captured_digest(self):
        self.director.explicit_dispatch_only = True
        self.director.enqueue(FakeScriptStep(write_file=("delivered.txt", "done")))
        result = self.cli("run", "--agent", "director", "--scope", "workspace_write", "Edit")
        key = result["task_id"]
        project = self.engine.require_project(self.repo)
        digest = self.engine.store.recorded_delivery_digest(project.project_id, key)
        self.engine.apply_deliverable(self.repo, key, confirm=True, expected_manifest_sha256=digest)
        self.assertEqual(self.cli("task-status", key, "--receipt")["receipt"][0]["delivery"]["state"], "applied")
        self.assertFalse(self.cli("status")["kept_deliveries"]["deliveries"][0]["pending"])
        self.assertEqual(len(self.director.calls), 1)

    def test_delivery_receipt_is_recoverable_and_storage_includes_discarded_files(self):
        self.director.explicit_dispatch_only = True
        self.director.enqueue(FakeScriptStep(write_file=("result.txt", "done")))
        result = self.cli("run", "--agent", "director", "--scope", "workspace_write", "Edit")
        row, = result["receipt"]
        self.assertEqual(row["delivery"]["changed_files"], ["result.txt"])
        self.assertEqual(row["delivery"]["state"], "pending")
        self.assertEqual(row["delivery"]["checks"]["test"], "unknown")
        key = result["task_id"]
        self.assertEqual(self.cli("task-status", key, "--receipt")["receipt"], result["receipt"])
        inventory = self.cli("status")["kept_deliveries"]
        item, = inventory["deliveries"]
        self.assertTrue(item["pending"])
        path = Path(item["path"])
        self.assertEqual(inventory["total_bytes"], sum(p.stat().st_size for p in path.rglob("*") if p.is_file()))
        digest = self.engine.store.recorded_delivery_digest(self.engine.require_project(self.repo).project_id, key)
        self.engine.discard_deliverable(self.repo, key, confirm=True, expected_manifest_sha256=digest)
        self.assertEqual(self.cli("task-status", key, "--receipt")["receipt"][0]["delivery"]["state"], "discarded")
        kept = self.cli("status")["kept_deliveries"]
        self.assertFalse(kept["deliveries"][0]["pending"])
        self.assertEqual(kept["total_bytes"], inventory["total_bytes"])
        self.assertEqual(len(self.director.calls), 1)
