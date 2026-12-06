"""Preservation of Codex assistant messages on success and connection failure."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from oksoko.adapters.codex import CodexAdapter, CodexTurnEvidence
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine
from oksoko.models import ErrorKind, Mode, TaskStatus, WorkspaceType
from oksoko.runner import ProcessResult
from oksoko.security import MAX_PERSISTED_TEXT_CHARS, sanitize_persisted_text


class CodexFinalMessageTests(unittest.TestCase):
    def test_last_agent_message_is_kept_whole(self):
        evidence = CodexTurnEvidence()
        final = "Önerilerim:\n\n1. Mesaj listesini sadeleştir.\n2. Gönder düğmesini büyüt.\n\nHangilerini yapalım?"
        for event in (
            {"type": "thread.started", "thread_id": "t-1"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "Dosyalara bakıyorum."}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": final}},
            {"type": "turn.completed", "usage": {}},
        ):
            evidence.feed(json.dumps(event, ensure_ascii=False))
        summary = evidence.output_summary(65536)
        self.assertEqual(summary.metadata["final_message"], final)
        self.assertIn("Dosyalara bakıyorum.", summary.text)

    def test_parse_output_passes_the_final_message_on(self):
        final = "Önerilerim:\n\n1. Kısalt.\n\nHangilerini yapalım?"
        stdout = "\n".join(json.dumps(event, ensure_ascii=False) for event in (
            {"type": "thread.started", "thread_id": "t-1"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "Bakıyorum."}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": final}},
            {"type": "turn.completed", "usage": {}},
        ))
        result = CodexAdapter().parse_output(ProcessResult(0, stdout, "", False, False, 1.0, 1))
        self.assertTrue(result.ok)
        self.assertEqual(result.raw_metadata["final_message"], final)

    def test_no_messages_means_no_final_message(self):
        evidence = CodexTurnEvidence()
        evidence.feed(json.dumps({"type": "turn.completed", "usage": {}}))
        self.assertNotIn("final_message", evidence.output_summary(65536).metadata)

    def test_websocket_idle_partial_is_persisted_only_for_conversation_work(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        paths = resolve_paths(root)
        text = "Partial answer.\n\npassword=fake-response-value\n" + "x" * MAX_PERSISTED_TEXT_CHARS
        error = "stream disconnected before completion: idle timeout waiting for websocket"
        stdout = "\n".join(map(json.dumps, (
            {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
            {"type": "turn.failed", "error": {"message": error}},
        )))
        fake = FakeAdapter("fixture", dynamic_handler=lambda *_: FakeScriptStep(returncode=1, stdout=stdout))
        codex = CodexAdapter()
        fake.stdout_observer = codex.stdout_observer
        fake.parse_output = codex.parse_output
        engine = OksokoEngine(paths=paths, config=GlobalConfig(allowed_providers=[fake.name]),
                              registry=AdapterRegistry([fake]))

        for workspace, retain in ((paths.conversation_workspace_dir / "fixture", True), (root / "repo", False)):
            with self.subTest(retain=retain):
                workspace.mkdir(parents=True)
                engine.init_project(workspace, workspace_type=WorkspaceType.GENERAL_CHAT if retain else None)
                outcome = engine.run_managed_task(project_path=workspace, prompt="Write an answer", mode=Mode.CHAT,
                                                  conversation_work=True, idempotent=True)
                self.assertEqual(outcome.task.status, TaskStatus.FAILED)
                self.assertEqual(outcome.task.error_kind, ErrorKind.PROCESS_ERROR)
                self.assertIsNone(outcome.final_message)
                self.assertIsNone(outcome.task.result_summary)
                self.assertFalse(outcome.failovers)
                attempt, = engine.store.list_attempts(outcome.task.task_id)
                self.assertEqual(attempt["status"], "failed")
                self.assertFalse(attempt["completion_verified"])
                self.assertEqual(attempt["output_summary"], sanitize_persisted_text(text) if retain else None)


if __name__ == "__main__":
    unittest.main()
