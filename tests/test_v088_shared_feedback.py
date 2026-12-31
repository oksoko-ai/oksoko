"""Offline shared-work receipts and delivery across fresh clients."""

import io
import json
from contextlib import redirect_stdout
from unittest.mock import Mock, patch
import unittest

from oksoko.cli import main
from oksoko.conversation import ConversationService
from oksoko.work import WorkService
import test_v081_mcp_multiproject as fixture


class SharedFeedbackTests(unittest.TestCase):
    setUp = fixture.MultiProjectTests.setUp
    client = fixture.MultiProjectTests.client
    call = fixture.MultiProjectTests.call

    def owner(self, key="a"):
        return self.client(external_workflows=True, external_owner_fingerprint=key * 64)

    def cli(self, *args, project=None):
        with redirect_stdout(output := io.StringIO()):
            prefix = ["--project", str(project)] if project else []
            self.assertEqual(main(["--json", *prefix, "work", *args], engine=self.engine), 0)
        return json.loads(output.getvalue())

    def test_reconnect_and_explicit_ack_are_owner_and_project_scoped(self):
        server = self.owner()
        request = dict(mode="shadow", text="Watch for risks", request_id="same")
        job = self.call(server, "work_submit", self.first, **request)
        key = dict(job_id=job["id"])
        self.assertEqual(job["plan"]["state"], "pending")
        self.assertEqual(job["task_attribution"], [])
        self.call(server, "work_ack", self.first, denied=True, **key)
        self.call(server, "work_status", self.first, denied=True, follow_seconds=31, **key)
        self.assertEqual(self.call(server, "work_missed", self.first)["jobs"], [])
        service = server._work_service
        service._run(service._claim())
        task = service.feedback(job["id"])["task_attribution"][0]
        with self.engine.store.transaction() as db:
            # Older stores did not create attribution rows for non-TEAM stages.
            db.execute("""INSERT OR IGNORE INTO attempt_attribution (attempt_id)
                          SELECT attempt_id FROM attempts WHERE task_id=?""", (task["task_id"],))
            db.execute("UPDATE attempts SET model='selected', effort='low' WHERE task_id=?", (task["task_id"],))
            db.execute("""UPDATE attempt_attribution SET report=?, before_quota=? WHERE attempt_id IN
                          (SELECT attempt_id FROM attempts WHERE task_id=?)""", (
                json.dumps({"model": "observed", "input_tokens": 11, "cached_input_tokens": 5, "output_tokens": 0}),
                json.dumps({"observed_at": "2026-01-01T00:00:00Z", "windows": [
                    {"name": "daily", "remaining_pct": 75, "reset_at": "2026-01-02T00:00:00Z"}]}),
                task["task_id"],
            ))
        root = self.engine.store.get_task(task["task_id"])
        self.engine.store.append_event("lease.transferred", "oksoko.core", {
            "from_provider": "earlier", "to_provider": root.assigned_provider, "stop_reason": "quota_exhausted",
        }, project_id=root.project_id, task_id=root.task_id)
        with patch.object(self.engine, "run_managed_task", side_effect=AssertionError("unexpected dispatch")), \
                patch.object(self.engine, "refresh_quotas", side_effect=AssertionError("unexpected probe")):
            for client, project in ((self.owner("b"), self.first), (self.owner(), self.second)):
                self.assertEqual(self.call(client, "work_missed", project)["jobs"], [])
                self.call(client, "work_ack", project, denied=True, **key)
            self.assertEqual(self.cli("missed")["jobs"], [])
            for _ in range(2):
                result, = self.call(self.owner(), "work_missed", self.first)["jobs"]
                self.assertEqual(result["job_id"], job["id"])
                self.assertEqual(result["status"], "succeeded")
                self.assertTrue(result["result"])
                self.assertEqual(result["task_attribution"][0]["workflow_role"], "observer")
                self.assertNotIn("quota_points", json.dumps(result))
                self.assertEqual(result["handovers"][0]["reason"], "quota_exhausted")
                attempt = result["task_attribution"][0]["attempts"][0]
                self.assertTrue(attempt["completion_verified"])
                self.assertEqual(attempt["planned"]["model"], "selected")
                self.assertEqual(attempt["reported"]["model"], "observed")
                self.assertIsNone(attempt["reported"]["effort"])
                self.assertEqual(attempt["reported_tokens"], {"input": 11, "output": 0})
                self.assertEqual(attempt["reported_cache"], {
                    "read": 5, "write": "unknown", "included_in_input": True,
                })
                self.assertEqual(attempt["account_quota_observations"][0]["windows"][0]["reset_at"],
                                 "2026-01-02T00:00:00Z")
            for expected in (False, True):
                ack = self.call(self.owner(), "work_ack", self.first, **key)
                self.assertEqual(ack["already_acknowledged"], expected)
            self.assertEqual(self.call(self.owner(), "work_missed", self.first)["jobs"], [])
            replay = self.call(self.owner(), "work_submit", self.first, **request)
            self.assertEqual(replay["task_attribution"], result["task_attribution"])

    def test_explicit_selection_survives_both_submission_paths(self):
        cli = self.cli("submit", "--mode", "auto", "--model", "fixture-model",
                       "--effort", "low", "Summarize", project=self.first)
        mcp = self.call(self.owner(), "work_submit", self.first, mode="auto", model="fixture-model",
                        effort="low", text="Summarize", request_id="explicit")
        for job in (cli, mcp):
            self.assertEqual(job["requested_model"], "fixture-model")
            self.assertEqual(job["requested_effort"], "low")
            self.assertEqual(job["plan"]["state"], "pending")

    def test_cli_follow_timeout_failed_result_and_recovery(self):
        job = self.cli("submit", "--mode", "analysis", "Review", project=self.first)
        self.assertEqual(job["plan"]["selection_reason"], "pending")
        service = WorkService(ConversationService(self.engine), start=False)
        self.addCleanup(service.close)
        stop = Mock()
        stop.wait.return_value = False
        with patch("oksoko.work.time", monotonic=Mock(side_effect=[0, 0, .5, 1.5, 3.5, 7.5, 11.5, 12])), \
                patch.object(service, "get", return_value=job):
            pending = service.feedback(job["id"], follow_seconds=12, canceled=stop)
        self.assertEqual([call.args[0] for call in stop.wait.call_args_list], [.5, 1, 2, 4, 4, .5])
        self.assertFalse(pending["terminal"])
        with service.conversations._database() as connection:
            connection.execute("UPDATE panel_work SET status='failed', error='fixture failure' WHERE id=?", (job["id"],))
        failed = self.cli("status", job["id"], "--follow", "1", project=self.first)
        self.assertTrue(failed["terminal"])
        self.assertIsNone(failed["result"])
        self.assertEqual(failed["plan"]["state"], "unknown")
        self.assertEqual(self.cli("missed", project=self.second)["jobs"], [])
        self.assertEqual(self.cli("missed")["jobs"], [])
        missed, = self.cli("missed", project=self.first)["jobs"]
        self.assertEqual(missed["error"], "fixture failure")
        self.assertTrue(self.cli("ack", job["id"], project=self.first)["acknowledged"])
        self.assertEqual(self.cli("missed", project=self.first)["jobs"], [])
        self.assertEqual(self.cli("status", job["id"])["error"], "fixture failure")
