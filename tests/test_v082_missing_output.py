"""A clean provider exit without an answer must not be recorded as success."""

import json
import unittest
from unittest.mock import Mock, patch

import test_v068_no_change_write as fixture
from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.fake import FakeScriptStep
from oksoko.core import SubtaskSpec
from oksoko.models import ErrorKind, Mode, PermissionScope, TaskStatus
from oksoko.telegram_bot import Bot, _telegram_engine_reason
from oksoko.web import _PanelHandler, _task_payload
from test_v0712_final_message import codex_turn
from test_v072_codex_evidence import _proc

REASON = "The agent finished without returning a usable answer."
REASON_TR = "Ajan kullanılabilir bir yanıt vermeden bitirdi."
READ = PermissionScope.READ_ONLY
WRITE = PermissionScope.WORKSPACE_WRITE


class AdapterEvidenceTests(unittest.TestCase):
    def test_antigravity_marks_blank_responses(self):
        for response, missing in (("", True), (" \n\t", True), ("20 files", False)):
            with self.subTest(response=response):
                raw = json.dumps({"conversation_id": "fixture", "status": "SUCCESS", "response": response})
                result = AgyAdapter().parse_output(_proc(raw))
                self.assertTrue(result.ok)
                self.assertEqual(result.raw_metadata.get("missing_final_message", False), missing)


class MissingOutputTests(unittest.TestCase):
    setUp = fixture.NoChangeWriteTests.setUp
    git = fixture.NoChangeWriteTests.git
    run_task = fixture.NoChangeWriteTests.run_task

    def assert_missing(self, task, status):
        self.assertEqual(task.status, status)
        self.assertEqual(task.error_kind, ErrorKind.PROCESS_ERROR)
        self.assertEqual(task.error_message, REASON)
        self.assertFalse(task.result_summary)
        self.assertFalse(self.engine.store.completion_verified(task.task_id))

    def test_blank_read_and_chat_answers_fail_with_a_reason(self):
        for mode, scope, stdout in ((Mode.SOLO, READ, ""), (Mode.SOLO, READ, " \n"),
                                    (Mode.CHAT, PermissionScope.CHAT_ONLY, "")):
            with self.subTest(mode=mode, stdout=stdout):
                self.director.enqueue(FakeScriptStep(stdout=stdout))
                outcome = self.run_task(mode=mode, permission_scope=scope)
                self.assert_missing(outcome.task, TaskStatus.FAILED)
                self.assertEqual(outcome.needs_human_action, REASON)
                self.assertEqual(outcome.final_output, "")
        self.assertEqual(len(self.director.calls), 3)  # No automatic replay.

    def test_codex_event_stream_is_not_an_answer(self):
        codex = CodexAdapter()
        with patch.object(self.director, "stdout_observer", codex.stdout_observer), \
                patch.object(self.director, "parse_output", codex.parse_output):
            for messages, answer in (((), None), (("Draft", ""), None), (("20 files",), "20 files")):
                with self.subTest(messages=messages):
                    self.director.enqueue(FakeScriptStep(stdout=codex_turn(*messages)))
                    outcome = self.run_task(permission_scope=READ)
                    if answer is None:
                        self.assert_missing(outcome.task, TaskStatus.FAILED)
                    else:
                        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
                        self.assertEqual(outcome.final_message, answer)

    def test_blank_worker_blocks_the_parent(self):
        self.worker.enqueue(FakeScriptStep(stdout=""))
        outcome = self.run_task(mode=Mode.TEAM, permission_scope=READ,
                                subtasks=[SubtaskSpec("Count the files", "worker", READ)])
        worker, = self.engine.store.list_child_tasks(outcome.task.task_id)
        self.assert_missing(worker, TaskStatus.FAILED)
        self.assertNotEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        self.assertIn(REASON, outcome.task.error_message)
        self.assertFalse(self.director.calls)

    def test_allowed_empty_write_still_needs_an_answer(self):
        self.director.enqueue(FakeScriptStep(stdout=""))
        outcome = self.run_task(allow_no_changes=True)
        self.assertEqual((outcome.task.status, outcome.task.error_message), (TaskStatus.NEEDS_REVIEW, REASON))
        self.worker.enqueue(FakeScriptStep(stdout=""))
        outcome = self.run_task(mode=Mode.TEAM, subtasks=[SubtaskSpec("Check", "worker", WRITE)],
                                allow_no_changes=True)
        worker, = self.engine.store.list_child_tasks(outcome.task.task_id)
        self.assertEqual((worker.status, worker.error_message), (TaskStatus.NEEDS_REVIEW, REASON))
        self.assertNotEqual(outcome.task.status, TaskStatus.SUCCEEDED)

    def test_verified_changes_are_a_result_without_a_message(self):
        self.director.enqueue(FakeScriptStep(stdout="", write_file=("tracked.txt", "solo\n")))
        self.assertEqual(self.run_task().task.status, TaskStatus.SUCCEEDED)
        self.worker.enqueue(FakeScriptStep(stdout="", write_file=("result.txt", "team\n")))
        outcome = self.run_task(mode=Mode.TEAM, subtasks=[SubtaskSpec("Edit", "worker", WRITE)])
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        self.assertTrue(outcome.worker_results[0]["deliverable_path"])

    def test_panel_and_telegram_translate_the_reason(self):
        self.director.enqueue(FakeScriptStep(stdout=""))
        task = self.run_task(permission_scope=READ).task
        for lang, reason in (("en", REASON), ("tr", REASON_TR)):
            job = _task_payload(task, lang)
            _PanelHandler._present_jobs(None, {"job": job}, lang)
            self.assertEqual(job["error_detail"], reason)
        self.assertEqual(_telegram_engine_reason(REASON)[0], REASON_TR)
        bot = Mock()
        Bot._send_result(bot, {"project_path": str(self.repo), "project_name": "Fixture", "id": 1, "chat_id": 1},
                         "needs_review", REASON)
        self.assertIn(REASON_TR, str(bot.send.call_args))


if __name__ == "__main__":
    unittest.main()
