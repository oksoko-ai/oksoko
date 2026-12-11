"""Regression coverage for the Telegram v0.6.5 audit fixes."""

import json
import unittest
from unittest.mock import patch

from oksoko import telegram_bot as tb
from oksoko import telegram_miniapp as miniapp
from tests.test_telegram_bot import OWNER, message, press


class TelegramFixRegressionTests(unittest.TestCase):
    def _fixture(self):
        from tests.test_telegram_bot import TelegramBotTests

        fixture = TelegramBotTests("test_sentence_to_confirmation_card_to_read_only_job")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        return fixture

    def test_needs_review_has_no_rerun_callback_and_warns_about_duplicate_execution(self):
        fixture = self._fixture()
        fixture.start_job()
        fixture.finish_job(0, {"status": "needs_review", "needs_human_action": "uncertain result"})
        fixture.bot.tick()
        buttons = fixture.api.buttons()
        self.assertFalse(any(button.get("text") == tb.msg("btn_retry") for button in buttons))
        self.assertIn("iki kez", fixture.api.texts()[-1])
        self.assertIn("Teknik ayrıntı:", fixture.api.texts()[-1])

    def test_running_status_names_the_assigned_agent(self):
        fixture = self._fixture()
        fixture.start_job()
        fixture.store.update_job(1, agent="codex-review")
        text = fixture.bot._status_line(fixture.store.job(1))
        self.assertIn("codex-review", text)

    def test_result_envelope_limit_covers_maximum_supported_answer(self):
        fixture = self._fixture()
        answer = "x" * 100_000
        out_path, _ = fixture.bot._paths_for(1)
        out_path.write_text(json.dumps({"final_message": answer}), encoding="utf-8")
        self.assertEqual(len(fixture.bot._read_outcome(1)["final_message"]), len(answer))
        self.assertGreaterEqual(tb.MAX_RESULT_READ, tb.MAX_ANSWER * 6)

    def test_miniapp_state_includes_redacted_answer_for_owner(self):
        answer = "Line one\nLine two sk-live-abcdefghijklmnopqrstuvwxyz123456"
        row = {"id": 3, "chat_id": OWNER, "project_name": "demo", "text": "question",
               "scope": "read_only", "agent": None, "status": "succeeded", "created_at": 1,
               "started_at": 1, "finished_at": 2, "answer": answer}
        payload = miniapp.build_state_payload([row], [], allowed_user_id=OWNER, now=3)
        self.assertEqual(payload["jobs"][0]["answer"].splitlines()[0], "Line one")
        self.assertNotIn("sk-live-", payload["jobs"][0]["answer"])

    def test_uncertain_result_does_not_launch_a_second_job(self):
        fixture = self._fixture()
        fixture.start_job()
        fixture.finish_job(0, {"status": "needs_review", "needs_human_action": "uncertain"})
        fixture.bot.tick()
        self.assertEqual(len(fixture.launcher.launched), 1)
        self.assertIn("inceleme", fixture.api.texts()[-1].lower())

    def test_callback_crash_before_telegram_ack_preserves_claimed_job(self):
        fixture = self._fixture()
        fixture.deliver(message("oksoko'da README'yi incele", update_id=70))
        callback = fixture.api.buttons()[0]["callback_data"]
        original_call = fixture.api.call

        def crash_before_ack(method, **params):
            if method == "answerCallbackQuery":
                raise KeyboardInterrupt("simulated crash before acknowledgement")
            return original_call(method, **params)

        fixture.api.call = crash_before_ack
        with patch.object(fixture.store, "put", side_effect=KeyboardInterrupt("simulated process exit")):
            with self.assertRaisesRegex(KeyboardInterrupt, "process exit"):
                fixture.deliver(press(callback, update_id=71))
        self.assertEqual(len(fixture.store.jobs()), 1)
        self.assertEqual(fixture.store.job(1)["status"], "queued")
        self.assertEqual(fixture.store.get("offset"), "71")
        self.assertFalse(fixture.api.answers())
        fixture.api.call = original_call
        fixture.deliver(press(callback, update_id=71))
        self.assertEqual(len(fixture.store.jobs()), 1)
        self.assertEqual(fixture.api.answers()[-1]["text"], tb.msg("expired"))

    def test_launcher_failure_uses_persisted_failure_notification(self):
        fixture = self._fixture()
        launcher_failed = False

        def broken(argv, out_path, err_path):
            nonlocal launcher_failed
            launcher_failed = True
            raise OSError("missing launcher")

        fixture.bot.launcher = broken
        original_call = fixture.api.call

        def fail_send(method, **params):
            if launcher_failed and method == "sendMessage":
                raise tb.BotError("temporary Telegram failure")
            return original_call(method, **params)

        fixture.api.call = fail_send
        fixture.start_job()
        job = fixture.store.job(1)
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["notify_pending"], 1)
        fixture.api.call = original_call
        fixture.bot.tick()
        self.assertEqual(fixture.store.job(1)["notify_pending"], 0)
        self.assertTrue(any("başlayamadı" in text for text in fixture.api.texts()))

    def test_engine_failure_is_not_described_as_a_launch_failure(self):
        fixture = self._fixture()
        fixture.start_job()
        fixture.finish_job(0, {"status": "failed", "reason": "process_error"})
        fixture.bot.tick()
        self.assertIn("çalıştı ancak başarısız oldu", fixture.api.texts()[-1])
        self.assertNotIn("başlayamadı", fixture.api.texts()[-1])

    def test_delivery_retry_resumes_after_the_already_sent_card(self):
        fixture = self._fixture()
        fixture.start_job(write=True)
        fixture.store.update_job(1, status="succeeded", task_id="parent", answer="done")
        fixture.bot._task_lookup = lambda *args, **kwargs: {"task": {"children": [
            {"task_id": "worker-a", "role": "worker", "status": "succeeded"},
            {"task_id": "worker-b", "role": "worker", "status": "succeeded"},
        ]}}
        manifest = {"files": [{"path": "README.md"}]}
        fixture.bot._inspect_delivery = lambda job, task_id: (fixture.root, manifest, "a" * 64)
        original_call = fixture.api.call
        sent_cards = []

        def fail_second_card(method, **params):
            text = params.get("text", "")
            if method == "sendMessage" and " bitti: 1 dosya değişti" in text:
                sent_cards.append(text)
                if len(sent_cards) == 2:
                    raise tb.BotError("simulated delivery failure")
            return original_call(method, **params)

        fixture.api.call = fail_second_card
        with self.assertRaises(tb.BotError):
            fixture.bot._send_deliveries(fixture.store.job(1))
        self.assertTrue(fixture.store.delivery_notified(1, "worker-a", "a" * 64))
        self.assertFalse(fixture.store.delivery_notified(1, "worker-b", "a" * 64))
        fixture.bot._send_deliveries(fixture.store.job(1))
        self.assertEqual(len(sent_cards), 3)
        self.assertEqual(sent_cards[0], sent_cards[2])


if __name__ == "__main__":
    unittest.main()
