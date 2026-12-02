"""The final agent message reaches `oksoko run --json` whole, paragraphs included."""

from __future__ import annotations

import json
import unittest

from oksoko.adapters.codex import CodexAdapter, CodexTurnEvidence
from oksoko.runner import ProcessResult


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


if __name__ == "__main__":
    unittest.main()
