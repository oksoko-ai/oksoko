"""Telegram continuity for explicitly shared panel reports (v0.4 Workspaces Card 7).

Every Telegram call goes to an in-memory fake. Any real HTTP request fails the test.
"""

from __future__ import annotations

import inspect
import json
import os
import sqlite3
import stat
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from oksoko import telegram_bot as tb
from oksoko import telegram_miniapp as ma
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationError, ConversationService
from oksoko.core import OksokoEngine
from oksoko.work import WorkService

TOKEN = "123456:" + "A" * 35
OWNER = 4242
STRANGER = 9999


def answer(request, _):
    stage = request.working_dir.name
    if stage == "plan":
        return FakeScriptStep(stdout=json.dumps({"steps": ["First question", "Second question"]}))
    if stage.startswith(("verify", "judge")):
        return FakeScriptStep(stdout=json.dumps({
            "checks": [{"passed": True, "evidence": "fixture written answer", "reason": "Grounded."}] * 3,
        }))
    if "Telegram follow-up" in request.prompt:
        return FakeScriptStep(stdout="fixture follow-up answer")
    return FakeScriptStep(stdout="fixture written answer")


class FakeTelegram:
    """Records every Bot API call. sendMessage returns increasing message IDs."""

    def __init__(self, *, fail_send: bool = False, first_id: int = 500):
        self.calls: list[tuple[str, dict]] = []
        self.fail_send = fail_send
        self.next_id = first_id

    def call(self, method, **params):
        self.calls.append((method, params))
        if method in ("sendMessage", "sendDocument"):
            if self.fail_send:
                raise tb.BotError("Telegram sendMessage failed: timed out")
            self.next_id += 1
            return {"message_id": self.next_id}
        return True

    def download_file(self, file_path, *, limit=0):
        raise AssertionError("no downloads expected")

    def sent(self):
        return [params for method, params in self.calls if method == "sendMessage"]


def _no_network(*args, **kwargs):
    raise AssertionError("network access is not allowed in this test")


class TelegramContinuityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = resolve_paths(self.root / "home")
        self.enterContext(patch("urllib.request.urlopen", _no_network))
        self.config = tb.BotConfig(TOKEN, OWNER)
        self.enterContext(patch("oksoko.work.load_telegram_config", lambda paths: self.config))
        self.share_api = FakeTelegram()
        self.enterContext(patch("oksoko.work.TelegramAPI", lambda token: self.share_api))
        self.adapter = FakeAdapter("one", dynamic_handler=answer)
        self.now = 1_000_000.0
        self.services: list[WorkService] = []
        self.addCleanup(lambda: [service.close() for service in self.services])

    # ---- helpers
    def service(self) -> WorkService:
        """A fresh engine and service on the same home: one service restart."""
        engine = OksokoEngine(
            paths=self.paths, config=GlobalConfig(allowed_providers=["one"], max_retries=0),
            registry=AdapterRegistry([self.adapter]),
        )
        work = WorkService(ConversationService(engine), start=False)
        self.services.append(work)
        return work

    def bot(self, work: WorkService, api: FakeTelegram) -> tb.Bot:
        store = tb.BotStore(self.root / "state" / "bot.db")
        self.addCleanup(store.close)
        return tb.Bot(api, self.config, store, self.root / "state" / "jobs", projects=lambda: [],
                      clock=lambda: self.now, threads=work)

    def shared_report(self, work: WorkService) -> tuple[dict, int]:
        job = work.submit(None, {"text": "Compare two approaches", "mode": "analysis", "request_id": uuid4().hex})
        claimed = work._claim()
        self.assertEqual(claimed["id"], job["id"])
        work._run(claimed)
        self.assertEqual(work.get(job["id"])["status"], "succeeded")
        preview = work.share(job["id"])
        self.assertEqual(self.share_api.calls, [])
        shared = work.share(job["id"], confirm=True, digest=preview["digest"])
        self.assertEqual(shared["share_state"], "sent")
        return work.get(job["id"]), self.share_api.next_id

    @staticmethod
    def reply(update_id: int, to_message: int, text: str, *, sender: int = OWNER) -> dict:
        return {"update_id": update_id, "message": {
            "message_id": 9000 + update_id, "from": {"id": sender}, "chat": {"id": sender, "type": "private"},
            "text": text, "reply_to_message": {"message_id": to_message},
        }}

    @staticmethod
    def press(data: str, *, sender: int = OWNER, message_id: int = 1) -> dict:
        return {"update_id": 77, "callback_query": {
            "id": "q", "from": {"id": sender}, "data": data,
            "message": {"message_id": message_id, "chat": {"id": sender, "type": "private"}},
        }}

    def turns(self, work: WorkService, conversation_id: str) -> int:
        with work.conversations._database() as connection:
            return connection.execute("SELECT COUNT(*) FROM turns WHERE chat_id = ?", (conversation_id,)).fetchone()[0]

    # ---- tests
    def test_shared_report_link_survives_restart_in_private_state(self):
        job, message_id = self.shared_report(self.service())
        database = self.paths.data_dir / "conversations" / "history.db"
        self.assertEqual(stat.S_IMODE(database.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(database.parent.stat().st_mode), 0o700)

        restarted = self.service()
        link = restarted.telegram_thread(user_id=OWNER, chat_id=OWNER, message_id=message_id,
                                         bot_binding=tb.bot_binding(TOKEN))
        self.assertEqual(link["conversation_id"], job["chat_id"])
        self.assertEqual(link["work_job_id"], job["id"])
        self.assertEqual(link["telegram_message_id"], message_id)
        self.assertIsNone(link["owner_scope"])
        self.assertIsNone(link["workspace_id"])
        self.assertRegex(link["shared_digest"], r"^[0-9a-f]{64}$")
        self.assertTrue(link["created_at"])
        with closing(sqlite3.connect(database)) as connection:
            stored = connection.execute("SELECT * FROM telegram_thread_links").fetchall()
        self.assertEqual(len(stored), 1)
        self.assertNotIn(TOKEN, json.dumps(stored))

    def test_phone_reply_continues_the_same_panel_thread_after_restart(self):
        job, message_id = self.shared_report(self.service())

        phone = FakeTelegram(first_id=700)
        work = self.service()
        self.bot(work, phone).handle_update(self.reply(10, message_id, "Telegram follow-up: kısaca özetle"))
        reply = phone.sent()[-1]
        self.assertEqual(reply["chat_id"], OWNER)
        self.assertIn("fixture follow-up answer", reply["text"])
        follow_up = [call for call in self.adapter.calls if "Telegram follow-up" in call.prompt]
        self.assertEqual(len(follow_up), 1)
        self.assertIn("fixture written answer", follow_up[0].prompt)  # shared report was the context

        panel = self.service().conversations.get_chat(job["chat_id"])
        self.assertEqual(panel["messages"][-2:], [
            {"role": "user", "text": "Telegram follow-up: kısaca özetle"},
            {"role": "assistant", "text": "fixture follow-up answer"},
        ])
        # The bot's own answer is part of the linked thread, so the owner can keep replying.
        again = self.service()
        self.bot(again, phone).handle_update(self.reply(11, phone.next_id, "Telegram follow-up: devam et"))
        self.assertEqual(len(again.conversations.get_chat(job["chat_id"])["messages"]), 4)

    def test_duplicate_update_produces_one_turn(self):
        job, message_id = self.shared_report(self.service())
        work, phone = self.service(), FakeTelegram(first_id=700)
        bot = self.bot(work, phone)
        update = self.reply(20, message_id, "Telegram follow-up: tek sefer")
        bot.handle_update(update)
        bot.handle_update(update)
        self.bot(self.service(), phone).handle_update(update)  # redelivered after a restart
        self.assertEqual(self.turns(work, job["chat_id"]), 1)
        self.assertEqual(len([c for c in self.adapter.calls if "tek sefer" in c.prompt]), 1)
        self.assertEqual(len(phone.sent()), 1)
        direct = work.telegram_follow_up(user_id=OWNER, update_id=20, chat_id=OWNER, message_id=message_id,
                                         text="Telegram follow-up: tek sefer", bot_binding=tb.bot_binding(TOKEN))
        self.assertEqual(direct, {"duplicate": True})
        self.assertEqual(self.turns(work, job["chat_id"]), 1)

    def test_foreign_users_and_bad_bindings_are_rejected_fail_closed(self):
        job, message_id = self.shared_report(self.service())
        work, phone = self.service(), FakeTelegram()
        bot = self.bot(work, phone)
        bot.handle_update(self.reply(30, message_id, "Telegram follow-up: yabancı", sender=STRANGER))
        self.assertEqual(phone.calls, [])
        binding = tb.bot_binding(TOKEN)
        for user_id, chat_id, current in ((STRANGER, STRANGER, binding), (STRANGER, OWNER, binding),
                                          (OWNER, OWNER, tb.bot_binding("654321:" + "B" * 35)),
                                          (OWNER, OWNER, "0" * 64)):
            self.assertIsNone(work.telegram_thread(user_id=user_id, chat_id=chat_id, message_id=message_id,
                                                   bot_binding=current))
            with self.assertRaises(ConversationError):
                work.telegram_follow_up(user_id=user_id, update_id=31, chat_id=chat_id, message_id=message_id,
                                        text="Telegram follow-up: yabancı", bot_binding=current)
            with self.assertRaises(ConversationError):
                work.telegram_cancel(user_id=user_id, update_id=None, chat_id=chat_id, message_id=message_id,
                                     bot_binding=current)
        # The allowlist changed: the new owner cannot reach the previous owner's shared thread.
        self.config = tb.BotConfig(TOKEN, STRANGER)
        self.bot(work, phone).handle_update(self.reply(32, message_id, "Telegram follow-up: eski sahip", sender=STRANGER))
        self.assertEqual([p["text"] for p in phone.sent()], [tb.msg("no_projects")])  # handled as unlinked
        self.assertEqual(self.turns(work, job["chat_id"]), 0)
        self.assertFalse(any("yabancı" in c.prompt or "eski sahip" in c.prompt for c in self.adapter.calls))

    def test_status_and_cancel_callbacks_are_owner_bound_single_use_and_expire(self):
        job, message_id = self.shared_report(self.service())
        work, phone = self.service(), FakeTelegram(first_id=700)
        pending = work.submit(job["chat_id"], {"text": "Bir sonraki adım", "mode": "analysis",
                                               "request_id": uuid4().hex})
        bot = self.bot(work, phone)
        bot.handle_update(self.reply(40, message_id, "durum"))
        card = phone.sent()[-1]
        self.assertIn("Bir sonraki adım", card["text"])
        buttons = {b["text"]: b["callback_data"] for row in card["reply_markup"]["inline_keyboard"] for b in row}
        cancel = buttons[tb.msg("btn_thread_cancel")]

        before = len(phone.calls)
        bot.handle_update(self.press(cancel, sender=STRANGER))
        bot.handle_update(self.press("f" * 32))
        bot.handle_update(self.press(cancel[:-1] + ("0" if cancel[-1] != "0" else "1")))
        self.assertEqual(work.get(pending["id"])["status"], "queued")
        self.assertEqual([m for m, _ in phone.calls[before:]], ["answerCallbackQuery", "answerCallbackQuery"])
        self.assertTrue(all(p["text"] == tb.msg("expired") for m, p in phone.calls[before:]))

        bot.handle_update(self.press(cancel))
        self.assertEqual(work.get(pending["id"])["status"], "canceled")
        self.assertEqual(phone.sent()[-1]["text"], tb.msg("thread_canceled", count=1))
        bot.handle_update(self.press(cancel))
        self.assertEqual(phone.calls[-1], ("answerCallbackQuery", {"callback_query_id": "q",
                                                                   "text": tb.msg("expired")}))

        second = work.submit(job["chat_id"], {"text": "Yine sırada", "mode": "analysis", "request_id": uuid4().hex})
        bot.handle_update(self.reply(41, message_id, "durum"))
        row = phone.sent()[-1]["reply_markup"]["inline_keyboard"][0]
        self.now += tb.CALLBACK_TTL_SECONDS + 1
        bot.handle_update(self.press(row[-1]["callback_data"]))
        self.assertEqual(work.get(second["id"])["status"], "queued")
        self.assertEqual(phone.calls[-1][1]["text"], tb.msg("expired"))

        # A typed cancel reply routes through the shared WorkService once per update.
        bot.handle_update(self.reply(42, message_id, "iptal"))
        bot.handle_update(self.reply(42, message_id, "iptal"))
        self.assertEqual(work.get(second["id"])["status"], "canceled")
        self.assertEqual(phone.sent()[-1]["text"], tb.msg("thread_canceled", count=1))
        self.assertEqual(sum(p["text"] == tb.msg("thread_canceled", count=1) for p in phone.sent()), 2)

    def test_an_older_waiting_job_than_the_shown_ones_can_be_canceled(self):
        job, message_id = self.shared_report(self.service())
        work, binding = self.service(), tb.bot_binding(TOKEN)

        def submit(text, status, created_at=None):
            item = work.submit(job["chat_id"], {"text": text, "mode": "analysis", "request_id": uuid4().hex})
            with work.conversations._database() as connection:
                connection.execute(
                    "UPDATE panel_work SET status = ?, created_at = COALESCE(?, created_at) WHERE id = ?",
                    (status, created_at, item["id"]),
                )
            return item

        waiting = submit("Kota bekleyen iş", "paused_quota", "2000-01-01T00:00:00+00:00")
        for index in range(20):
            submit(f"Biten iş {index}", "succeeded")
        status = work.telegram_status(user_id=OWNER, update_id=None, chat_id=OWNER, message_id=message_id,
                                      bot_binding=binding)
        self.assertEqual(len(status["jobs"]), 20)
        self.assertNotIn(waiting["id"], [item["id"] for item in status["jobs"]])
        self.assertEqual(status["cancelable"], [waiting["id"]])
        canceled = work.telegram_cancel(user_id=OWNER, update_id=None, chat_id=OWNER, message_id=message_id,
                                        bot_binding=binding)
        self.assertEqual(canceled["canceled"], [{"id": waiting["id"], "status": "canceled"}])
        self.assertEqual(work.get(waiting["id"])["status"], "canceled")

    def test_uncertain_share_is_marked_for_review_and_never_resent(self):
        work = self.service()
        job = work.submit(None, {"text": "Compare two approaches", "mode": "analysis", "request_id": uuid4().hex})
        work._run(work._claim())
        preview = work.share(job["id"])
        self.share_api.fail_send = True
        with self.assertRaises(ConversationError) as raised:
            work.share(job["id"], confirm=True, digest=preview["digest"])
        self.assertEqual(raised.exception.status, 502)
        self.assertEqual(work.get(job["id"])["share_state"], "unknown")
        self.share_api.fail_send = False
        for service in (work, self.service()):
            with self.assertRaises(ConversationError) as again:
                service.share(job["id"], confirm=True, digest=preview["digest"])
            self.assertEqual(again.exception.status, 409)
            self.assertEqual(service.get(job["id"])["share_state"], "unknown")
        self.assertEqual(len([c for c in self.share_api.calls if c[0] == "sendMessage"]), 1)
        with work.conversations._database() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM telegram_thread_links").fetchone()[0], 0)

        # A crash between the claim and the send outcome is also left for review on recovery.
        other = work.submit(None, {"text": "Second report", "mode": "analysis", "request_id": uuid4().hex})
        work._run(work._claim())
        with work.conversations._database() as connection:
            connection.execute("UPDATE panel_work SET share_state = 'sending' WHERE id = ?", (other["id"],))
        restarted = self.service()
        restarted._recover()
        self.assertEqual(restarted.get(other["id"])["share_state"], "unknown")
        with self.assertRaises(ConversationError):
            restarted.share(other["id"])
        self.assertEqual(len([c for c in self.share_api.calls if c[0] == "sendMessage"]), 1)

    def test_miniapp_remains_get_only(self):
        handler = ma._MiniAppHandler
        methods = {name for name, _ in inspect.getmembers(handler, inspect.isfunction) if name.startswith("do_")}
        self.assertIn("do_GET", methods)
        for name in ("do_POST", "do_PUT", "do_DELETE", "do_PATCH"):
            self.assertIn(name, methods)
        for name in methods - {"do_GET"}:
            refused = []
            stub = handler.__new__(handler)
            stub._method_not_allowed = lambda: refused.append(True)
            getattr(handler, name)(stub)
            self.assertEqual(refused, [True], name)
        source = inspect.getsource(ma)
        for writer in ("telegram_follow_up", "telegram_cancel", "WorkService", "ConversationService", ".share("):
            self.assertNotIn(writer, source)


if __name__ == "__main__":
    unittest.main()
