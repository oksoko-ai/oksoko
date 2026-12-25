"""Offline tests for the optional Telegram bot."""

import hashlib
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from oksoko import telegram_bot as tb
from oksoko.adapters.agy import AgyAdapter, UsageGroup
from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main as cli_main
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine
from oksoko.models import Availability, Mode, QuotaSnapshot, QuotaWindow, Role, TaskStatus
from oksoko.store import StateStore

OWNER = 1111
STRANGER = 2222
TOKEN = "123456789:" + "A" * 35


class FakeApi:
    def __init__(self, updates=None):
        self.calls = []
        self.updates = list(updates or [])
        self.next_message_id = 100
        self.files = {}
        self.downloads = {}
        self.download_calls = []
        self.download_error = None

    def call(self, method, **params):
        self.calls.append((method, params))
        if method == "getUpdates":
            batch, self.updates = self.updates, []
            return batch
        if method == "getMe":
            return {"username": "oksoko_test_bot"}
        if method == "sendMessage":
            self.next_message_id += 1
            return {"message_id": self.next_message_id}
        if method == "getFile":
            file_id = params.get("file_id")
            if file_id not in self.files:
                raise tb.BotError("Telegram getFile rejected: file not found")
            return self.files[file_id]
        return True

    def download_file(self, file_path, *, limit=tb.MAX_INCOMING_BYTES):
        self.download_calls.append((file_path, limit))
        if self.download_error is not None:
            raise self.download_error
        raw = self.downloads[file_path]
        data = BytesIO(raw).read(limit + 1)
        if len(data) > limit:
            raise tb._IncomingFileTooLarge("Telegram file download exceeded size limit")
        return data

    def sent(self):
        return [p for m, p in self.calls if m == "sendMessage"]

    def texts(self):
        return [p["text"] for p in self.sent()]

    def buttons(self, index=-1):
        markup = self.sent()[index].get("reply_markup") or {}
        return [b for row in markup.get("inline_keyboard", []) for b in row]

    def answers(self):
        return [p for m, p in self.calls if m == "answerCallbackQuery"]

    def documents(self):
        return [p for m, p in self.calls if m == "sendDocument"]


class FakeProc:
    def __init__(self, pid):
        self.pid = pid
        self.returncode = None

    def poll(self):
        return self.returncode


class FakeLauncher:
    def __init__(self):
        self.launched = []

    def __call__(self, argv, out_path, err_path):
        proc = FakeProc(40000 + len(self.launched))
        self.launched.append((argv, out_path, proc))
        return proc

    def finish(self, index, outcome):
        argv, out_path, proc = self.launched[index]
        out_path.write_text(json.dumps(outcome), encoding="utf-8")
        proc.returncode = 0


def message(text, sender=OWNER, chat_type="private", update_id=1):
    return {"update_id": update_id, "message": {
        "message_id": 5, "from": {"id": sender, "first_name": "Owner"},
        "chat": {"id": sender, "type": chat_type}, "text": text}}


def media_message(kind, payload, *, caption=None, sender=OWNER, chat_type="private", update_id=1, extra=None):
    body = {
        "message_id": 5, "from": {"id": sender, "first_name": "Owner"},
        "chat": {"id": sender, "type": chat_type}, kind: payload,
    }
    if caption is not None:
        body["caption"] = caption
    if extra:
        body.update(extra)
    return {"update_id": update_id, "message": body}


def press(data, sender=OWNER, update_id=2):
    return {"update_id": update_id, "callback_query": {
        "id": f"q{update_id}", "from": {"id": sender}, "data": data,
        "message": {"message_id": 101, "chat": {"id": OWNER, "type": "private"}}}}


class TelegramBotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve(strict=True)
        self.now = 1_000_000.0
        self.api = FakeApi()
        self.launcher = FakeLauncher()
        self.cli_calls = []
        self.logs = []
        self.apply_stderr = ""
        self.status_tasks = []
        self.allowed = ["codex", "codex-2", "claude"]
        self.adapters = []
        self.quota = {}
        self.deliveries = {}
        self.sensitive_excludes = []
        self.projects = [tb.Project("oksoko", "/p/oksoko"), tb.Project("kalem", "/p/kalem")]
        self.config = tb.BotConfig(TOKEN, OWNER, aliases={"Kırmızı Kalem": "/p/kalem"})
        self.store = tb.BotStore(self.root / "state" / "bot.db")
        self.oksoko_paths = resolve_paths(self.root / "engine")
        self.bot = self.make_bot()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def make_bot(self):
        return tb.Bot(self.api, self.config, self.store, self.root / "state" / "jobs",
                      projects=lambda: self.projects,
                      project_identity=lambda project: tb.registered_project_identity(self.oksoko_paths, project),
                      sensitive_excludes=lambda: self.sensitive_excludes,
                      launcher=self.launcher, cli=self.fake_cli,
                      clock=lambda: self.now, log=self.logs.append)

    def fake_cli(self, argv):
        self.cli_calls.append(argv)
        command, *args = argv[3:]
        data = {}
        if command == "status":
            data = {"tasks": self.status_tasks, "project": {"allowed_providers": self.allowed}}
        elif command == "task-status":
            task = next((item for item in self.status_tasks if item.get("idempotency_key") == args[0]), None)
            data = {"task": {"role": "director", "active": False, **task} if task else None, "allowed_providers": self.allowed}
        elif command == "agents":
            data = {"adapters": self.adapters}
        elif command == "quota":
            data = self.quota
        elif command == "cancel":
            data = {"task_id": args[0], "status": "canceled"}
        elif command == "deliverables" and args[0] == "inspect":
            data = self.deliveries.get(args[1], {})
        elif command == "deliverables" and args[0] == "apply":
            if self.apply_stderr:
                return subprocess.CompletedProcess(argv, 1, "", self.apply_stderr)
            data = {"applied_count": 1}
        return subprocess.CompletedProcess(argv, 0, json.dumps(data), "")

    def deliver(self, *updates):
        self.api.updates.extend(updates)
        self.bot.poll_once()

    def start_job(self, text="oksoko'da README'yi incele", update_id=1, *, write=False):
        self.deliver(message(text, update_id=update_id))
        start = self.api.buttons()[int(write)]
        self.assertEqual(start["text"], "Başlat · değişiklik" if write else "Başlat · sadece oku")
        self.deliver(press(start["callback_data"], update_id=update_id + 100))

    def finish_job(self, index, outcome):
        argv = self.launcher.launched[index][0]
        key = argv[argv.index("--idempotency-key") + 1]
        task = next((task for task in self.status_tasks if task["idempotency_key"] == key), None)
        if outcome:
            task_id = outcome.get("task_id") or (task and task["task_id"]) or f"task-{index}"
            if task is None:
                task = {"task_id": task_id, "idempotency_key": key}
                self.status_tasks.append(task)
            task.update(status=outcome["status"], reason=outcome.get("reason") or outcome.get("needs_human_action"))
            outcome = {**outcome, "task_id": task_id}
        self.launcher.finish(index, outcome)

    def test_unknown_sender_and_group_chats_get_no_reply(self):
        self.deliver(message("oksoko'da README'yi incele", sender=STRANGER),
                     message("durum", chat_type="group", update_id=2))
        self.assertEqual(self.api.sent(), [])
        self.assertEqual(self.launcher.launched, [])

    def test_sentence_to_confirmation_card_to_read_only_job(self):
        self.deliver(message("Oksoko'da README'yi incele"))
        self.assertIn("Proje: oksoko", self.api.texts()[-1])
        self.assertEqual([b["text"] for b in self.api.buttons()],
                         ["Başlat · sadece oku", "Başlat · değişiklik", "İptal"])
        self.assertEqual(self.launcher.launched, [])  # nothing starts before [Başlat]

        self.deliver(press(self.api.buttons()[0]["callback_data"]))
        argv = self.launcher.launched[0][0]
        self.assertIsInstance(argv, list)
        self.assertEqual(argv[argv.index("--project") + 1], "/p/oksoko")
        self.assertEqual(argv[argv.index("--scope") + 1], "read_only")
        self.assertEqual(argv[6:], [
            "--project", "/p/oksoko", "--json", "run", "--result-envelope", "--scope", "read_only", "--timeout", "1800",
            "--idempotency-key", self.store.job(1)["idempotency_key"], "--", "Oksoko'da README'yi incele" + tb._JOB_NOTE,
        ])
        self.assertIn("#1 başladı (oksoko).", self.api.texts()[-1])
        self.assertEqual(self.api.buttons()[0]["text"], "Durdur")

    def test_alias_with_turkish_letters_resolves_project(self):
        self.deliver(message("kirmizi kalem'de kayıt hatasına bak"))
        self.assertIn("Proje: kalem", self.api.texts()[-1])

    def test_unknown_project_asks_with_project_buttons(self):
        self.deliver(message("README'yi incele"))
        self.assertEqual(self.api.texts()[-1], "Bu iş hangi proje için?")
        labels = [b["text"] for b in self.api.buttons()]
        self.assertEqual(labels, ["oksoko", "kalem", "İptal"])
        self.deliver(press(self.api.buttons()[1]["callback_data"]))
        self.assertIn("Proje: kalem", self.api.texts()[-1])

    def test_finished_job_reports_redacted_output(self):
        self.start_job()
        secret = "ghp_" + "x" * 36
        self.finish_job(0, {"status": "succeeded", "task_id": "tsk-1", "output": f"Özet hazır {secret}"})
        self.bot.tick()
        last = self.api.texts()[-1]
        self.assertTrue(last.startswith("#1 bitti ✅ (oksoko)"))
        self.assertIn("Özet hazır", last)
        self.assertNotIn(secret, last)
        self.assertEqual(self.store.job(1)["status"], "succeeded")

    def test_failed_and_review_outcomes(self):
        self.start_job()
        self.finish_job(0, {"status": "needs_review", "needs_human_action": "check worker"})
        self.bot.tick()
        self.assertIn("inceleme gerektiriyor", self.api.texts()[-1])
        self.start_job(update_id=10)
        self.finish_job(1, {})
        self.bot.tick()
        self.assertEqual(self.store.job(2)["status"], "needs_review")
        self.assertIn(tb.msg("orphan_review"), self.api.texts()[-1])

    def reply(self, text, to_message_id, update_id=50):
        update = message(text, update_id=update_id)
        update["message"]["reply_to_message"] = {"message_id": to_message_id}
        return update

    def finish_first_job(self, answer="1. Kısalt\n\n2. Sadeleştir\n\nHangilerini yapalım?"):
        self.start_job()
        self.finish_job(0, {"status": "succeeded", "final_message": answer})
        self.bot.tick()
        return self.api.next_message_id  # the result message is the last one sent

    def test_result_message_records_answer_and_invites_a_reply(self):
        result_id = self.finish_first_job()
        job = self.store.job(1)
        self.assertEqual(job["result_message_id"], result_id)
        self.assertIn("Hangilerini yapalım?", job["answer"])
        self.assertTrue(self.api.texts()[-1].endswith("Devam etmek için bu mesajı yanıtlayın."))

    def test_reply_to_result_continues_the_job_with_its_context(self):
        result_id = self.finish_first_job()
        self.deliver(self.reply("1 ve 2", result_id))
        card = self.api.texts()[-1]
        self.assertIn("#1 işinin devamı", card)
        self.assertIn("Proje: oksoko", card)
        self.deliver(press(self.api.buttons()[0]["callback_data"], update_id=150))
        self.assertEqual(self.store.job(2)["parent_job"], 1)
        prompt = self.launcher.launched[1][0][-1]
        self.assertIn("Earlier request (#1):\noksoko'da README'yi incele", prompt)
        self.assertIn("Your answer (#1):\n1. Kısalt\n\n2. Sadeleştir", prompt)
        self.assertTrue(prompt.endswith("The owner's new message:\n1 ve 2" + tb._JOB_NOTE))
        self.assertEqual(self.store.job(2)["text"], "1 ve 2")

    def test_thread_context_walks_back_through_earlier_follow_ups(self):
        first = self.finish_first_job()
        self.deliver(self.reply("1 ve 2", first))
        self.deliver(press(self.api.buttons()[0]["callback_data"], update_id=150))
        self.finish_job(1, {"status": "succeeded", "final_message": "İkisini planladım. Başlayayım mı?"})
        self.bot.tick()
        second = self.api.next_message_id
        self.deliver(self.reply("evet", second, update_id=51))
        self.deliver(press(self.api.buttons()[0]["callback_data"], update_id=151))
        prompt = self.launcher.launched[2][0][-1]
        self.assertLess(prompt.index("Earlier request (#1)"), prompt.index("Earlier request (#2):\n1 ve 2"))
        self.assertIn("İkisini planladım", prompt)
        self.assertTrue(prompt.endswith("evet" + tb._JOB_NOTE))

    def test_reply_to_an_unrelated_message_is_a_normal_request(self):
        self.finish_first_job()
        self.deliver(self.reply("oksoko'da testlere bak", 5))
        self.assertIn("Yeni iş", self.api.texts()[-1])

    def test_unmatched_message_offers_recent_job_as_follow_up(self):
        self.finish_first_job()
        self.deliver(message("Seçim gelmedi?", update_id=60))
        labels = [b["text"] for b in self.api.buttons()]
        self.assertEqual(labels, ["↩️ #1 işinin devamı (oksoko)", "oksoko", "kalem", "İptal"])
        self.deliver(press(self.api.buttons()[0]["callback_data"], update_id=160))
        self.assertIn("#1 işinin devamı", self.api.texts()[-1])
        self.deliver(press(self.api.buttons()[0]["callback_data"], update_id=161))
        self.assertEqual(self.store.job(2)["parent_job"], 1)

    def test_old_jobs_are_not_offered_as_follow_ups(self):
        self.finish_first_job()
        self.now += tb.FOLLOW_UP_WINDOW_SECONDS + 1
        self.deliver(message("Seçim gelmedi?", update_id=60))
        self.assertEqual([b["text"] for b in self.api.buttons()], ["oksoko", "kalem", "İptal"])

    def test_long_answer_is_split_into_several_messages(self):
        paragraphs = [f"{i}. " + "x" * 900 for i in range(1, 9)]
        self.finish_first_job("\n\n".join(paragraphs))
        texts = self.api.texts()
        parts = [t for t in texts if "x" * 100 in t]
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(t) <= tb.MAX_TEXT for t in parts))
        joined = "\n\n".join(parts)
        for i in range(1, 9):
            self.assertIn(f"{i}. ", joined)
        self.assertTrue(parts[-1].endswith("Devam etmek için bu mesajı yanıtlayın."))

    def test_replayed_expired_and_foreign_callbacks_are_rejected(self):
        self.deliver(message("oksoko'da README'yi incele"))
        start = self.api.buttons()[0]["callback_data"]
        self.deliver(press(start, sender=STRANGER))
        self.assertEqual(self.launcher.launched, [])
        self.deliver(press(start))
        self.deliver(press(start, update_id=3))
        self.assertEqual(len(self.launcher.launched), 1)
        self.assertEqual(self.api.answers()[-1]["text"], tb.msg("expired"))

        self.deliver(message("kalem kayıt formuna bak", update_id=4))
        late = self.api.buttons()[0]["callback_data"]
        self.now += tb.CALLBACK_TTL_SECONDS + 1
        self.deliver(press(late, update_id=5))
        self.assertEqual(len(self.launcher.launched), 1)
        self.deliver(press("forged-id", update_id=6))
        self.assertEqual(len(self.launcher.launched), 1)

    def test_same_project_queues_and_global_cap_holds(self):
        self.start_job("oksoko README", update_id=1)
        self.start_job("oksoko CHANGELOG", update_id=10)
        self.assertEqual(len(self.launcher.launched), 1)
        self.assertIn("#2 sırada (oksoko)", self.api.texts()[-1])
        self.start_job("kalem ana sayfa", update_id=20)
        self.assertEqual(len(self.launcher.launched), 2)  # different project runs in parallel
        self.projects.append(tb.Project("third", "/p/third"))
        self.start_job("third kontrol", update_id=30)
        self.assertEqual(len(self.launcher.launched), 2)  # global cap 2
        self.finish_job(0, {"status": "succeeded", "output": "ok"})
        self.bot.tick()
        launched_projects = [a[a.index("--project") + 1] for a, _, _ in self.launcher.launched]
        self.assertEqual(launched_projects, ["/p/oksoko", "/p/kalem", "/p/oksoko"])

    def test_status_question_and_stop_by_sentence(self):
        self.start_job()
        self.deliver(message("durum", update_id=20))
        self.assertIn("#1 · oksoko · çalışıyor", self.api.texts()[-1])

        self.status_tasks = [{"task_id": "tsk-77", "idempotency_key": self.store.job(1)["idempotency_key"]}]
        self.deliver(message("#1 dur", update_id=21))
        self.assertIn(["--project", "/p/oksoko", "--json", "cancel", "tsk-77"], self.cli_calls)
        self.finish_job(0, {"status": "canceled"})
        self.bot.tick()
        self.assertEqual(self.api.texts()[-1], "#1 durduruldu (oksoko).")

    def test_stop_retries_until_task_id_is_known(self):
        self.start_job()
        self.deliver(press(self.api.buttons()[0]["callback_data"], update_id=200))
        self.assertFalse(any("cancel" in c for c in self.cli_calls))
        self.status_tasks = [{"task_id": "tsk-9", "idempotency_key": self.store.job(1)["idempotency_key"]}]
        self.bot.tick()
        self.assertIn(["--project", "/p/oksoko", "--json", "cancel", "tsk-9"], self.cli_calls)

    def test_queued_job_can_be_stopped_without_running(self):
        self.start_job("oksoko README", update_id=1)
        self.start_job("oksoko CHANGELOG", update_id=10)
        self.deliver(message("2 iptal", update_id=30))
        self.assertEqual(self.store.job(2)["status"], "canceled")
        self.finish_job(0, {"status": "succeeded", "output": "ok"})
        self.bot.tick()
        self.assertEqual(len(self.launcher.launched), 1)

    def test_restart_reconciles_a_job_whose_process_is_gone(self):
        self.start_job()
        out_path = self.launcher.launched[0][1]
        out_path.write_text(json.dumps({"status": "succeeded", "task_id": "tsk-1", "output": "done"}), encoding="utf-8")
        self.store.update_job(1, pid=2_147_000_000)  # no such process
        self.status_tasks = [{"task_id": "tsk-1", "status": "succeeded",
                              "idempotency_key": self.store.job(1)["idempotency_key"]}]
        restarted = self.make_bot()
        restarted.tick()
        self.assertEqual(self.store.job(1)["status"], "succeeded")
        self.assertTrue(self.api.texts()[-1].startswith("#1 bitti"))

    def test_offset_advances_so_updates_are_not_replayed(self):
        self.deliver(message("durum", update_id=41))
        self.assertEqual(self.store.get("offset"), "42")
        self.bot.poll_once()
        get_updates = [p for m, p in self.api.calls if m == "getUpdates"]
        self.assertEqual(get_updates[-1]["offset"], 42)

    # ---- review findings (Codex Account 1 via Oksoko, task review of phase 3a)
    def test_start_and_cancel_on_one_card_are_mutually_exclusive(self):
        self.deliver(message("oksoko'da README'yi incele"))
        start, _, cancel = [b["callback_data"] for b in self.api.buttons()]
        self.deliver(press(cancel))
        self.deliver(press(start, update_id=3))
        self.assertEqual(self.launcher.launched, [])
        self.assertEqual(self.store.jobs(), [])

    def test_repairing_to_a_new_owner_drops_the_old_owners_jobs(self):
        self.start_job("oksoko README", update_id=1)
        self.start_job("oksoko CHANGELOG", update_id=10)  # queued behind job 1
        sent_before = len(self.api.sent())
        self.config = tb.BotConfig(TOKEN, 3333)
        repaired = self.make_bot()
        self.finish_job(0, {"status": "succeeded", "output": "secret summary"})
        repaired.procs = self.bot.procs
        repaired.tick()
        self.assertEqual(self.store.job(2)["status"], "canceled")
        self.assertEqual(len(self.launcher.launched), 1)
        self.assertEqual(len(self.api.sent()), sent_before)  # nothing goes to the former owner

    def test_forwarded_messages_are_not_commands(self):
        self.start_job()
        forwarded = message("#1 dur", update_id=50)
        forwarded["message"]["forward_origin"] = {"type": "user"}
        self.deliver(forwarded)
        self.assertEqual(self.store.job(1)["status"], "running")
        self.assertFalse(any("cancel" in c for c in self.cli_calls))

    def test_unsupported_media_keeps_unsupported_reply_and_starts_nothing(self):
        unsupported = (
            ("voice", {"file_id": "v1"}, None),
            ("audio", {"file_id": "a1"}, None),
            ("video", {"file_id": "vd1"}, None),
            ("video_note", {"file_id": "vn1"}, None),
            ("animation", {"file_id": "an1"}, {"document": {"file_id": "an1", "file_name": "anim.mp4"}}),
            ("sticker", {"file_id": "st1"}, None),
        )
        for update_id, (key, payload, extra) in enumerate(unsupported, start=60):
            self.deliver(media_message(key, payload, caption="oksoko'da bunu düzelt",
                                       update_id=update_id, extra=extra))
            self.assertEqual(self.api.texts()[-1], tb.msg("media_unsupported"))
        self.assertIsNone(self.store.job(1))
        self.assertEqual(self.api.download_calls, [])

    def test_requests_that_look_like_secrets_are_refused_and_not_stored(self):
        self.deliver(message("oksoko'da şunu dene: ghp_" + "y" * 36))
        self.assertIn("gizli bilgi", self.api.texts()[-1])
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM callbacks").fetchone()[0], 0)

    def test_turkish_suffixes_and_empty_aliases(self):
        self.assertTrue(tb.name_in_text("oksoko", tb.normalize("oksokoda README'yi incele")))
        self.assertTrue(tb.name_in_text("Kırmızı Kalem", tb.normalize("Kırmızı Kalem'in kayıt formu")))
        self.assertFalse(tb.name_in_text("!!!", tb.normalize("herhangi bir şey")))
        self.assertFalse(tb.name_in_text("oksoko", tb.normalize("oksokolarimizdakilerden")))

    def test_failed_cancel_is_retried(self):
        self.start_job()
        self.status_tasks = [{"task_id": "tsk-5", "idempotency_key": self.store.job(1)["idempotency_key"]}]
        attempts = []

        def flaky_cli(argv):
            self.cli_calls.append(argv)
            if "cancel" in argv:
                attempts.append(argv)
                return subprocess.CompletedProcess(argv, 1 if len(attempts) == 1 else 0, "{}", "busy")
            return self.fake_cli(argv)

        self.bot.cli = flaky_cli
        self.bot.handle_update(message("#1 dur", update_id=60))
        self.assertEqual((len(attempts), self.store.job(1)["stop_requested"]), (1, 1))
        self.bot.tick()
        self.assertEqual(len(attempts), 2)
        self.assertEqual(self.store.job(1)["stop_requested"], 2)

    def test_engine_success_wins_over_a_late_stop_request(self):
        self.start_job()
        self.store.update_job(1, stop_requested=1)
        self.finish_job(0, {"status": "succeeded", "output": "done"})
        self.bot.tick()
        self.assertEqual(self.store.job(1)["status"], "succeeded")

    def test_launch_failure_is_reported_and_never_retried(self):
        def broken(argv, out_path, err_path):
            raise OSError("no such interpreter")

        self.bot.launcher = broken
        self.start_job()
        self.assertEqual(self.store.job(1)["status"], "failed")
        self.bot.tick()
        self.assertIn("#1 başlayamadı", self.api.texts()[-1])

    def test_orphan_with_running_engine_task_is_kept(self):
        self.start_job()
        self.store.update_job(1, pid=2_147_000_000)
        self.status_tasks = [{"task_id": "tsk-1", "status": "running", "active": True,
                              "idempotency_key": self.store.job(1)["idempotency_key"]}]
        restarted = self.make_bot()
        restarted.tick()
        self.assertEqual(self.store.job(1)["status"], "running")

    def test_exact_recovery_releases_old_and_abandoned_slots_and_preserves_live_work(self):
        adapter = FakeAdapter("fixture")
        engine = OksokoEngine(paths=resolve_paths(self.root / "engine"), registry=AdapterRegistry([adapter]))

        def register(name):
            path = self.root / name
            path.mkdir()
            project = engine.init_project(path, allowed_providers=["fixture"])
            job_id = self.store.add_job(OWNER, str(path), name, name, self.now)
            self.store.update_job(job_id, status="running", started_at=self.now, pid=2_147_000_000)
            return path, project, self.store.job(job_id)

        def create(project, session, key, state):
            task, _ = engine.store.create_task(
                project_id=project.project_id, session_id=session.session_id, director_provider="fixture",
                assigned_provider="fixture", role=Role.DIRECTOR, mode=Mode.SOLO, description=key,
                working_dir=project.canonical_path, idempotency_key=key,
            )
            if state != TaskStatus.PENDING:
                task = engine.store.transition_task(
                    task.task_id, state, expected_session_id=session.session_id,
                    expected_fencing_token=session.fencing_token,
                )
            return task

        old_path, old_project, old = register("old")
        session = engine.store.create_director_session(old_project.project_id, "fixture", Mode.SOLO)
        old_task = create(old_project, session, old["idempotency_key"], TaskStatus.CANCELED)
        for index in range(21):
            create(old_project, session, f"recent-{index}", TaskStatus.PENDING)
        engine.store.release_session(session.session_id)
        self.assertNotIn(old_task.task_id, [task["task_id"] for task in engine.get_status(old_path)["tasks"]])

        _, abandoned_project, abandoned = register("abandoned")
        session = engine.store.create_director_session(
            abandoned_project.project_id, "fixture", Mode.SOLO, pid=2_147_000_000,
        )
        abandoned_task = create(abandoned_project, session, abandoned["idempotency_key"], TaskStatus.RUNNING)

        live_path, live_project, live = register("live")
        session = engine.store.create_director_session(live_project.project_id, "fixture", Mode.SOLO)
        live_task = create(live_project, session, live["idempotency_key"], TaskStatus.RUNNING)
        # An identical key in another registered project must never match the live job.
        create(live_project, session, old["idempotency_key"], TaskStatus.PENDING)
        waiting = self.store.add_job(OWNER, str(live_path), "live", "next live request", self.now)
        independent = self.store.add_job(OWNER, str(self.root / "independent"), "independent", "free slot", self.now)

        def run_lookup(argv):
            stdout = StringIO()
            with redirect_stdout(stdout):
                code = cli_main(argv, engine=engine)
            return subprocess.CompletedProcess(argv, code, stdout.getvalue(), "")

        restarted = self.make_bot()
        restarted.cli = run_lookup
        restarted.tick()
        self.assertEqual(self.store.job(old["id"])["status"], "canceled")
        self.assertEqual(self.store.job(old["id"])["task_id"], old_task.task_id)
        self.assertEqual(self.store.job(abandoned["id"])["status"], "needs_review")
        self.assertEqual(engine.store.get_task(abandoned_task.task_id).status, TaskStatus.PENDING)
        self.assertFalse(engine.store.get_lease(abandoned_project.project_id).active)
        self.assertEqual(self.store.job(live["id"])["status"], "running")
        self.assertEqual(engine.store.get_task(live_task.task_id).status, TaskStatus.RUNNING)
        self.assertTrue(engine.store.get_lease(live_project.project_id).active)
        self.assertEqual(self.store.job(waiting)["status"], "queued")
        self.assertEqual(self.store.job(independent)["status"], "running")
        self.assertEqual(len(self.launcher.launched), 1)
        self.assertEqual(adapter.calls, [])
        engine.store.release_session(session.session_id)

    def test_outgoing_text_never_contains_the_bot_token(self):
        self.start_job()
        self.finish_job(0, {"status": "succeeded", "output": f"leaked {TOKEN} here"})
        self.bot.tick()
        self.assertNotIn(TOKEN, self.api.texts()[-1])

    def test_long_requests_are_refused(self):
        self.deliver(message("oksoko " + "a" * (tb.MAX_REQUEST + 1)))
        self.assertEqual(self.api.texts()[-1], "Mesaj çok uzun. Lütfen işi daha kısa anlatın.")

    def test_final_message_and_local_paths(self):
        self.start_job()
        self.finish_job(0, {
            "status": "succeeded",
            "output": "First progress update\n\nLast progress update",
            "final_message": "See [source](/p/oksoko/src/main.py) and file:///tmp/report.txt. "
                             "Also see `/p/oksoko/docs/README.md:10` and "
                             "[notes](<file:///p/oksoko/docs/My%20Notes.md>). https://example.com/docs",
        })
        self.bot.tick()
        self.assertEqual(self.api.texts()[-1].split("\n\n")[1],
                         "See src/main.py and report.txt. Also see `docs/README.md:10` and "
                         "docs/My Notes.md. https://example.com/docs")

    def test_last_paragraph_is_the_fallback_for_run_output(self):
        self.start_job()
        self.finish_job(0, {"status": "succeeded", "output": "Working…\n\nFinished.\n\n"})
        self.bot.tick()
        self.assertTrue(self.api.texts()[-1].endswith("\n\nFinished.\n\n↩️ Devam etmek için bu mesajı yanıtlayın."))
        self.assertNotIn("Working", self.api.texts()[-1])

    def attachment_project(self):
        project = self.root / "oksoko"
        project.mkdir()
        StateStore(self.oksoko_paths.db_file).register_project(project, allowed_providers=["codex"])
        self.projects = [tb.Project("oksoko", str(project))]
        return project

    def finish_with_attachments(self, final_message):
        self.start_job()
        self.finish_job(0, {"status": "succeeded", "final_message": final_message})
        self.bot.tick()
        return self.api.buttons()

    def test_final_answer_offers_up_to_four_files_in_first_mention_order(self):
        project = self.attachment_project()
        long_name = "a" * 75 + ".pdf"
        for name in ("source.txt", "My Notes.md", "result.bin", long_name, "fifth.txt"):
            (project / name).write_bytes(b"report")
        buttons = self.finish_with_attachments(
            f"See `result.bin`, {project / 'source.txt'}, [notes]({(project / 'My Notes.md').as_uri()}), "
            f"`source.txt`, `{long_name}` and `fifth.txt`."
        )
        self.assertEqual([button["text"] for button in buttons],
                         ["📎 result.bin", "📎 source.txt", "📎 My Notes.md", tb.safe_text(f"📎 {long_name}", 64)])
        self.assertTrue(all(len(button["callback_data"]) <= 64 for button in buttons))
        self.assertNotIn(str(project), self.api.texts()[-1])

    def test_unsafe_files_are_not_offered(self):
        project = self.attachment_project()
        outside = self.root / "outside.txt"
        outside.write_bytes(b"outside")
        (project / "escape.txt").symlink_to(outside)
        (project / ".git").mkdir()
        (project / ".ssh").mkdir()
        for name in (".git/config", ".env", ".ssh/readme", "private.pem", "private.txt", "safe.txt"):
            (project / name).write_bytes(b"data")
        (project / "alias.txt").symlink_to(project / ".env")
        (project / ".env.alias").symlink_to(project / "safe.txt")
        (project / "empty.txt").touch()
        with (project / "large.txt").open("wb") as handle:
            handle.truncate(tb.MAX_DOCUMENT_BYTES + 1)
        self.sensitive_excludes.append("private.txt")
        buttons = self.finish_with_attachments(
            f"{outside} `escape.txt` `.git/config` `.env` `.ssh/readme` `private.pem` `private.txt` "
            "`alias.txt` `.env.alias` `missing.txt` `empty.txt` `large.txt` `.git` `safe.txt`"
        )
        self.assertEqual([button["text"] for button in buttons], ["📎 safe.txt"])

    def test_attachment_rechecks_deleted_replaced_and_now_excluded_files(self):
        project = self.attachment_project()
        outside = self.root / "outside.txt"
        outside.write_bytes(b"outside")
        for name in ("gone.txt", "replaced.txt", "excluded.txt", "grown.txt"):
            (project / name).write_bytes(b"original")
        buttons = self.finish_with_attachments("`gone.txt` `replaced.txt` `excluded.txt` `grown.txt`")
        (project / "gone.txt").unlink()
        (project / "replaced.txt").unlink()
        (project / "replaced.txt").symlink_to(outside)
        self.sensitive_excludes.append("excluded.txt")
        with (project / "grown.txt").open("wb") as handle:
            handle.truncate(tb.MAX_DOCUMENT_BYTES + 1)
        for update_id, (button, reason) in enumerate(zip(
            buttons, ("file_gone", "file_not_allowed", "file_not_allowed", "file_too_large"), strict=True,
        ), start=102):
            self.deliver(press(button["callback_data"], update_id=update_id))
            self.assertEqual(self.api.answers()[-1]["text"], tb.msg(reason))
        self.assertEqual(self.api.documents(), [])
        self.assertEqual(sum("attachment refused" in log for log in self.logs), 4)

    def test_attachments_are_chat_bound_independent_and_single_use(self):
        project = self.attachment_project()
        files = {"alias.bin": b"\x00\xff\r\n", "second.txt": b"second"}
        (project / "target.bin").write_bytes(files["alias.bin"])
        (project / "alias.bin").symlink_to("target.bin")
        (project / "second.txt").write_bytes(files["second.txt"])
        first, second = [button["callback_data"] for button in self.finish_with_attachments(
            "`alias.bin` `target.bin` `second.txt`"
        )]
        foreign = press(first, sender=STRANGER, update_id=102)
        foreign["callback_query"]["message"]["chat"]["id"] = STRANGER
        self.deliver(foreign)
        self.assertEqual(self.api.documents(), [])
        self.deliver(press(first, update_id=103), press(first, update_id=104), press(second, update_id=105))
        self.assertEqual(self.api.documents(), [
            {"chat_id": OWNER, "files": {"document": item}} for item in files.items()
        ])
        self.assertEqual(self.api.answers()[-2]["text"], tb.msg("expired"))
        self.assertEqual(sum("attachment sent" in log for log in self.logs), 2)

    def test_attachment_buttons_refuse_replaced_project_and_changed_content(self):
        project = self.attachment_project()
        for name in ("changed.txt", "same.txt"):
            (project / name).write_bytes(b"approved")
        changed, same = [button["callback_data"] for button in self.finish_with_attachments(
            "`changed.txt` `same.txt`"
        )]
        (project / "changed.txt").write_bytes(b"modified")
        self.deliver(press(changed, update_id=102))
        project.rename(project.with_name("original"))
        project.mkdir()
        (project / "same.txt").write_bytes(b"approved")
        self.deliver(press(same, update_id=103))
        self.assertEqual([answer["text"] for answer in self.api.answers()[-2:]], [tb.msg("file_not_allowed")] * 2)
        self.assertEqual(self.api.documents(), [])

    def test_attachment_buttons_refuse_private_key_content_and_hard_links(self):
        project = self.attachment_project()
        (project / "key.txt").write_bytes(
            b"-----BEGIN PRIVATE KEY-----\nQUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo=\n-----END PRIVATE KEY-----\n"
        )
        (project / "data.txt").write_bytes(b"approved")
        (project / "safe.txt").write_bytes(b"safe")
        (project / "alias.txt").hardlink_to(project / "data.txt")
        buttons = self.finish_with_attachments("`key.txt` `data.txt` `alias.txt` `safe.txt`")
        self.assertEqual([button["text"] for button in buttons], ["📎 safe.txt"])
        (project / "new-alias.txt").hardlink_to(project / "safe.txt")
        self.deliver(press(buttons[0]["callback_data"], update_id=102))
        self.assertEqual(self.api.answers()[-1]["text"], tb.msg("file_not_allowed"))
        self.assertEqual(self.api.documents(), [])

    def test_write_job_uses_one_delegate_argument(self):
        request = "oksoko README'yi düzelt $(echo unsafe); && echo 'literal'"
        self.start_job(request, write=True)
        argv = self.launcher.launched[0][0]
        self.assertEqual(argv[6:], [
            "--project", "/p/oksoko", "--json", "run", "--result-envelope", "--scope", "workspace_write", "--timeout", "1800",
            "--idempotency-key", self.store.job(1)["idempotency_key"], "--delegate", request + tb._WORKER_NOTE,
            "--", tb._COORDINATOR_PROMPT + "\n\nOriginal owner request (context only):\n"
            + json.dumps({"original_request": request}, ensure_ascii=False),
        ])

    def test_production_launcher_starts_write_job(self):
        self.bot.launcher = tb.default_launcher
        with patch.object(tb.subprocess, "Popen", return_value=FakeProc(40000)) as popen:
            self.start_job(write=True)
        popen.assert_called_once()
        self.assertIn("--delegate", popen.call_args.args[0])
        self.assertEqual(self.store.job(1)["status"], "running")
        self.assertEqual(self.api.texts()[-1], tb.msg("started", job=1, project="oksoko"))

    def finished_write(self, *, current=b"old\n", proposed=b"new\n", final_message=None):
        project = self.root / "oksoko"
        project.mkdir()
        (project / "README.md").write_bytes(current)
        self.projects[0] = tb.Project("oksoko", str(project))
        self.start_job(write=True)
        directory = self.root / "delivery"
        files = directory / "files" / "nested"
        files.mkdir(parents=True)
        (files / "README.md").write_bytes(proposed)
        manifest = {"task_id": "worker", "project_rel_path": "nested", "files": [{
            "path": "nested/README.md", "status": "M", "sha256": hashlib.sha256(proposed).hexdigest(),
        }]}
        raw = json.dumps(manifest).encode()
        (directory / "manifest.json").write_bytes(raw)
        self.deliveries["worker"] = {
            "task_id": "worker", "deliverable_dir": str(directory), "verified": True, "manifest": manifest,
            "manifest_sha256": hashlib.sha256(raw).hexdigest(),
        }
        self.status_tasks = [{
            "task_id": "parent", "status": "succeeded", "idempotency_key": self.store.job(1)["idempotency_key"],
            "children": [{"task_id": "worker", "role": "worker", "status": "succeeded"}],
        }, {
            "task_id": "another-parent", "status": "succeeded", "idempotency_key": "unrelated",
            "children": [{"task_id": "other-worker", "role": "worker", "status": "succeeded"}],
        }]
        outcome = {"status": "succeeded", "task_id": "parent"}
        if final_message:
            outcome["final_message"] = final_message
        self.finish_job(0, outcome)
        self.bot.tick()
        return [button["callback_data"] for button in self.api.buttons()]

    def test_write_job_shows_summary_before_card_and_both_continue_the_job(self):
        self.finished_write(final_message="README.md güncellendi.")
        texts = self.api.texts()
        self.assertIn("README.md güncellendi.", texts[-2])
        self.assertTrue(texts[-2].endswith("Devam etmek için bu mesajı yanıtlayın."))
        self.assertTrue(texts[-1].startswith("#1 bitti: 1 dosya değişti"))
        card_id = self.api.next_message_id
        self.deliver(self.reply("localde görebilir miyiz?", card_id))
        self.assertIn("#1 işinin devamı", self.api.texts()[-1])
        self.deliver(press(self.api.buttons()[0]["callback_data"], update_id=150))
        self.assertIn("Your answer (#1):\nREADME.md güncellendi.", self.launcher.launched[1][0][-1])

    def test_write_job_without_changes_shows_review_reason_without_approval(self):
        self.start_job(write=True)
        self.finish_job(0, {"status": "needs_review", "task_id": "parent",
                            "reason": "The agent finished without changing any file."})
        self.status_tasks[0]["error_kind"] = "no_changes"
        self.bot.tick()
        self.assertEqual(self.store.job(1)["status"], "needs_review")
        self.assertIsNone(self.store.job(1)["answer"])
        self.assertIn("Ajan hiçbir dosyayı değiştirmeden bitirdi.", self.api.texts()[-1])
        self.assertEqual(self.api.buttons(), [])

    def test_write_job_tells_the_worker_not_to_run_the_app(self):
        self.start_job(write=True)
        argv = self.launcher.launched[0][0]
        self.assertIn("Do not install dependencies, start servers", argv[argv.index("--delegate") + 1])

    def test_excluded_files_are_explained_in_turkish(self):
        self.start_job(write=True)
        self.finish_job(0, {"status": "needs_review", "needs_human_action": (
            "Worker subtask requires attention: tsk-1=needs_review (Deliverable has excluded files; worktree "
            "retained for review.) (excluded paths: ['.env.local', 'node_modules'])")})
        self.bot.tick()
        last = self.api.texts()[-1]
        self.assertIn("inceleme gerektiriyor", last)
        self.assertIn(".env.local, node_modules", last)
        self.assertIn("sürekli açık kalan bir local sunucu başlatamaz", last)
        self.assertNotIn("Worker subtask", last)

    def test_delivery_card_lists_relative_files(self):
        self.finished_write()
        self.assertEqual(self.api.texts()[-1], "#1 bitti: 1 dosya değişti\nREADME.md")
        self.assertEqual([b["text"] for b in self.api.buttons()],
                         ["Değişikliği göster", "Uygula", "Reddet"])
        self.assertFalse(any("other-worker" in call for call in self.cli_calls))

    def test_preview_is_capped_redacted_and_keeps_approval_open(self):
        secret = "ghp_" + "x" * 36
        diff, apply, _ = self.finished_write(proposed=(f"{secret} {TOKEN}\n" + "n" * tb.MAX_TEXT).encode())
        self.deliver(press(diff))
        preview = self.api.texts()[-1]
        self.assertLessEqual(len(preview), tb.MAX_TEXT)
        self.assertIn("--- a/README.md\n+++ b/README.md", preview)
        self.assertIn("-old", preview)
        self.assertIn("[REDACTED_GH_TOKEN]", preview)
        self.assertNotIn(secret, preview)
        self.assertNotIn(TOKEN, preview)
        self.assertIn(tb.msg("diff_truncated"), preview)
        self.deliver(press(diff, update_id=3))
        self.assertEqual(self.api.answers()[-1]["text"], tb.msg("expired"))
        self.deliver(press(apply, update_id=4))
        self.assertEqual(self.api.texts()[-1], "#1 uygulandı: 1 dosya.")

    def test_apply_matching_manifest_calls_cli_only_once(self):
        _, apply, _ = self.finished_write()
        self.deliver(press(apply), press(apply, update_id=3))
        applies = [call for call in self.cli_calls if "apply" in call]
        self.assertEqual(applies, [["--project", str(self.root / "oksoko"), "--json",
                                   "deliverables", "apply", "worker", "--confirm", "--expect-manifest-sha256",
                                   self.deliveries["worker"]["manifest_sha256"]]])
        self.assertEqual(self.api.answers()[-1]["text"], tb.msg("expired"))

    def test_apply_refuses_changed_manifest_even_if_still_verified(self):
        _, apply, _ = self.finished_write()
        path = self.root / "delivery" / "manifest.json"
        raw = path.read_bytes() + b"\n"
        path.write_bytes(raw)
        self.deliveries["worker"]["manifest_sha256"] = hashlib.sha256(raw).hexdigest()
        self.deliver(press(apply))
        self.assertEqual(self.api.texts()[-1], tb.msg("delivery_changed"))
        self.assertFalse(any("apply" in call for call in self.cli_calls))

    def test_apply_refuses_failed_verification(self):
        _, apply, _ = self.finished_write()
        self.deliveries["worker"]["verified"] = False
        self.deliver(press(apply))
        self.assertEqual(self.api.texts()[-1], tb.msg("delivery_changed"))
        self.assertFalse(any("apply" in call for call in self.cli_calls))

    def test_apply_reports_manifest_change_detected_by_engine(self):
        _, apply, _ = self.finished_write()
        self.apply_stderr = f"oksoko error: {tb.DELIVERABLE_MANIFEST_CHANGED}"
        self.deliver(press(apply))
        self.assertEqual(self.api.texts()[-1], tb.msg("delivery_changed"))
        self.assertEqual(self.api.buttons(), [])
        self.assertEqual(len(self.logs), 1)
        self.assertIn(tb.DELIVERABLE_MANIFEST_CHANGED, self.logs[0])

    def test_apply_conflict_offers_rerun_and_logs_redacted_error(self):
        _, apply, reject = self.finished_write()
        path = f"{TOKEN}/CHANGELOG.md"
        self.apply_stderr = f"oksoko error: Restore conflict at {path!r}\n"
        self.deliver(press(apply), press(reject, update_id=3))
        self.assertEqual(self.api.texts()[-1], tb.msg("delivery_conflict", job=1, path="<token>/CHANGELOG.md"))
        self.assertEqual([b["text"] for b in self.api.buttons()], [tb.msg("btn_rerun")])
        self.assertEqual(self.api.answers()[-1]["text"], tb.msg("expired"))
        self.assertEqual(self.logs, ["delivery apply failed (job=1, task='worker', rc=1): "
                                     "oksoko error: Restore conflict at '<token>/CHANGELOG.md'"])

    def test_other_apply_failure_logs_only_first_line_with_a_length_cap(self):
        _, apply, _ = self.finished_write()
        secret = "ghp_" + "x" * 36
        self.apply_stderr = f"oksoko error: permission denied {secret} " + "x" * 400 + "\nsecond line"
        self.deliver(press(apply))
        self.assertEqual(self.api.texts()[-1], tb.msg("delivery_apply_failed", job=1))
        self.assertEqual(self.api.buttons(), [])
        self.assertEqual(len(self.logs), 1)
        self.assertEqual(len(self.logs[0]), 300)
        self.assertIn("permission denied [REDACTED_GH_TOKEN]", self.logs[0])
        self.assertNotIn(secret, self.logs[0])
        self.assertNotIn("second line", self.logs[0])

    def test_rerun_starts_a_fresh_job_with_the_original_request(self):
        self.start_job(write=True)
        self.finish_job(0, {"status": "failed", "reason": "process_error"})
        self.bot.tick()
        rerun = self.api.buttons()[0]["callback_data"]
        self.deliver(press(rerun, sender=STRANGER, update_id=3))
        self.assertIsNone(self.store.job(2))
        self.deliver(press(rerun, update_id=4))
        self.assertIn("iki kez", self.api.texts()[-1])
        confirm = self.api.buttons()[0]["callback_data"]
        self.deliver(press(confirm, update_id=5))
        self.deliver(press(rerun, update_id=6))
        self.assertEqual(self.api.answers()[-1]["text"], tb.msg("expired"))
        self.assertEqual(self.api.texts()[-1], tb.msg("started", job=2, project="oksoko"))
        original, rerun_job = self.store.job(1), self.store.job(2)
        for field in ("project_path", "project_name", "text", "scope"):
            self.assertEqual(rerun_job[field], original[field])
        self.assertNotEqual(rerun_job["idempotency_key"], original["idempotency_key"])
        expected = self.launcher.launched[0][0].copy()
        expected[expected.index("--idempotency-key") + 1] = rerun_job["idempotency_key"]
        self.assertEqual([argv for argv, _, _ in self.launcher.launched][1:], [expected])

    def test_rerun_queues_behind_another_job_for_the_same_project(self):
        self.start_job(write=True)
        self.finish_job(0, {"status": "failed", "reason": "process_error"})
        self.bot.tick()
        rerun = self.api.buttons()[0]["callback_data"]
        self.start_job(update_id=3)
        self.deliver(press(rerun, update_id=104))
        confirm = self.api.buttons()[0]["callback_data"]
        self.deliver(press(confirm, update_id=105))
        self.assertEqual(self.store.job(3)["status"], "queued")
        self.assertEqual(self.api.texts()[-1], tb.msg("queued", job=3, project="oksoko"))
        self.assertEqual(len(self.launcher.launched), 2)

    def test_rerun_refuses_missing_and_foreign_original_jobs(self):
        foreign = self.store.add_job(STRANGER, "/p/oksoko", "oksoko", "Foreign request", self.now)
        for job_id in (foreign, foreign + 1):
            with self.subTest(job_id=job_id):
                callback = self.store.new_callback(str(job_id), "rerun", {"job": job_id}, OWNER, self.now)
                self.deliver(press(callback, update_id=job_id))
                self.assertEqual(self.api.texts()[-1], tb.msg("unknown_job", job=job_id))
        self.assertEqual(len(self.store.jobs()), 1)
        self.assertEqual(self.launcher.launched, [])

    def test_reject_persists_and_closes_apply(self):
        _, apply, reject = self.finished_write()
        self.deliver(press(reject), press(apply, update_id=3))
        self.assertEqual(self.api.texts()[-1], tb.msg("delivery_rejected", job=1))
        self.assertEqual(self.api.answers()[-1]["text"], tb.msg("expired"))
        self.assertTrue(self.store.delivery_rejected(1, "worker"))
        self.assertTrue((self.root / "delivery" / "manifest.json").exists())
        self.assertFalse(any("apply" in call for call in self.cli_calls))

    def paused_job(self, *, worker_pause=False, assigned="codex"):
        self.start_job(write=worker_pause)
        children = []
        if worker_pause:
            children = [
                {"task_id": "worker-paused", "role": "worker", "status": "paused_quota", "assigned": assigned,
                 "scope": "workspace_write", "retained_worktree": True},
                {"task_id": "worker-completed", "role": "worker", "status": "succeeded", "retained_delivery": True},
            ]
        self.status_tasks = [{"task_id": "paused", "idempotency_key": self.store.job(1)["idempotency_key"],
                              "status": "paused_quota", "assigned": "codex" if worker_pause else assigned,
                              "children": children}]
        self.finish_job(0, {"status": "paused_quota", "task_id": "paused",
                                 "director": "codex" if worker_pause else assigned})
        self.bot.tick()
        return [button["callback_data"] for button in self.api.buttons()]

    def configure_agy_quota(self, *, sandbox=True):
        self.allowed = ["agy", "agy-2"]
        default = AgyAdapter()
        alternate = AgyAdapter(config_root=self.root / "agy-2", auth_profile="agy-2")
        registry = AdapterRegistry([default])
        registry.register(alternate, profile=alternate.default_profile())
        project = self.root / "quota-project"
        project.mkdir()
        config = GlobalConfig(agy_model="gemini-4-neon-medium", os_readonly_sandbox=sandbox)
        engine = OksokoEngine(paths=self.oksoko_paths, registry=registry, config=config)
        engine.init_project(project, allowed_providers=self.allowed)
        observed = datetime.now(timezone.utc).replace(microsecond=0)
        self.now = observed.timestamp()

        def synthetic_probe(adapter, *, profile, expected_state_roots):
            remaining = 80 if adapter is alternate else 0
            groups = (
                UsageGroup("Gemini Models", "Models: Gemini 4 Neon", (QuotaWindow("weekly", remaining),)),
                UsageGroup("Claude and GPT models", "Models: GPT 5.4", (QuotaWindow("weekly", 95),)),
            )
            return replace(adapter._snapshot(groups, profile.model, profile), observed_at=observed.isoformat())

        stdout = StringIO()
        with (
            patch.object(AgyAdapter, "probe_quota_for", autospec=True, side_effect=synthetic_probe),
            redirect_stdout(stdout),
        ):
            self.assertEqual(cli_main(["--project", str(project), "--json", "quota"], engine=engine), 0)
        self.quota = json.loads(stdout.getvalue())
        stdout = StringIO()
        with patch.object(AgyAdapter, "native_context", return_value=None), redirect_stdout(stdout):
            self.assertEqual(cli_main(["--json", "agents", "list"], engine=engine), 0)
        caps = {entry["provider"]: entry["capabilities"] for entry in json.loads(stdout.getvalue())["adapters"]}
        self.adapters = [{
            "provider": name, "enabled": True, "installed": True, "authenticated": True,
            "healthy": True, "billing_mode": "hybrid", "billing_ack": True,
            "account_binding": f"binding-{name}", "capabilities": caps[name],
            "profile": registry.get_profile(name).to_dict(),
        } for name in self.allowed]
        pool = self.quota["quotas"]["agy-2"]["quota_pool"]
        self.assertEqual(pool, "agy:agy-2:Gemini Models")
        self.assertNotIn("agy:agy-2", self.quota["quota_pools"])
        return pool

    def assert_agy_fresh_run(self, *, worker_pause):
        self.configure_agy_quota()
        switch, _ = self.paused_job(assigned="agy", worker_pause=worker_pause)
        self.deliver(press(switch))
        role = "işçi" if worker_pause else "yönetici"
        self.assertIn(f"Başlangıç profili: agy-2 ({role})", self.api.texts()[-1])
        self.assertIn("başka bir profile veya sağlayıcıya geçilebilir", self.api.texts()[-1])
        self.assertIn("Aynı profilde CLI’a farklı bir hesapla giriş yapılırsa", self.api.texts()[-1])
        self.assertIsNone(self.store.fresh_job(1))
        self.deliver(press(self.api.buttons()[0]["callback_data"], update_id=3))
        self.assertEqual(self.store.job(1)["status"], "paused_quota")
        argv = self.launcher.launched[1][0]
        option = "--delegate-agent" if worker_pause else "--agent"
        self.assertEqual(argv[argv.index(option) + 1], "agy-2")
        self.assertEqual(argv[argv.index("--account-binding") + 1], "binding-agy-2")
        self.assertEqual(argv[argv.index("--scope") + 1], "workspace_write" if worker_pause else "read_only")

    def test_agy_model_group_quota_for_director(self):
        self.assert_agy_fresh_run(worker_pause=False)

    def test_agy_model_group_quota_for_worker(self):
        self.assert_agy_fresh_run(worker_pause=True)

    def test_unsandboxed_agy_alternate_is_available_only_for_the_write_worker(self):
        self.configure_agy_quota(sandbox=False)
        self.paused_job(assigned="agy", worker_pause=True)
        job = self.store.job(1)
        director = {"role": "director", "assigned": "agy"}
        worker = self.status_tasks[0]["children"][0]
        self.assertIsNone(self.bot._alternate_agent(job, director, self.allowed))
        self.assertEqual(self.bot._alternate_agent(job, worker, self.allowed), ("agy-2", "binding-agy-2"))

    def test_agy_quota_refuses_unresolved_stale_exhausted_or_mismatched_snapshots(self):
        pool = self.configure_agy_quota()
        switch, _ = self.paused_job(assigned="agy", worker_pause=True)
        snapshots = self.quota["quotas"]
        available = snapshots["agy-2"]
        for change in (
            {"model_scope": "default", "confidence": "unknown", "availability": "unknown", "windows": []},
            {"observed_at": datetime.fromtimestamp(self.now - 301, timezone.utc).isoformat()},
            {"availability": "exhausted", "windows": [QuotaWindow("weekly", 0).to_dict()]},
            {"auth_profile": "default"},
            {"provider": "agy"},
            {"model_pools": {}},
        ):
            with self.subTest(change=change):
                snapshots["agy-2"] = {**available, **change}
                for target in ({"role": "director", "assigned": "agy"}, self.status_tasks[0]["children"][0]):
                    self.assertIsNone(self.bot._alternate_agent(self.store.job(1), target, self.allowed))
        snapshots["agy-2"] = available
        source = snapshots["agy"]
        snapshots["agy"] = {**source, "quota_pool": pool}
        target = self.status_tasks[0]["children"][0]
        self.assertIsNone(self.bot._alternate_agent(self.store.job(1), target, self.allowed))
        snapshots["agy"] = source

        self.deliver(press(switch))
        confirm = self.api.buttons()[0]["callback_data"]
        # A shared-pool reserve can make an otherwise fresh observation unusable before launch.
        self.quota["reserves"]["agy-2"] = self.quota["quota_pools"][pool]["bottleneck_remaining_pct"]
        self.deliver(press(confirm, update_id=3))
        self.assertEqual(self.store.fresh_job(1)["status"], "failed")
        self.assertEqual(self.api.texts()[-1], tb.msg("quota_changed", job=2))
        self.assertEqual(len(self.launcher.launched), 1)

    def configure_alternate_quota(self):
        for name, provider in (("codex", "openai"), ("codex-2", "codex"), ("claude", "anthropic")):
            pool = f"{provider}:{name}"
            self.adapters.append({
                "provider": name, "enabled": True, "installed": True, "authenticated": True,
                "healthy": True, "billing_mode": "subscription",
                "account_binding": f"binding-{name}",
                "capabilities": dict.fromkeys(
                    ("headless_exec", "worker_capable", "director_capable", "file_editing", "readonly_sandbox"),
                    "supported",
                ),
                "profile": {"provider": provider, "auth_profile": name, "quota_pool": pool},
            })
            remaining = 0 if name == "codex" else 80
            snapshot = QuotaSnapshot(
                name, Availability.AVAILABLE if remaining else Availability.EXHAUSTED,
                observed_at=datetime.fromtimestamp(self.now, timezone.utc).isoformat(),
                quota_pool=pool, windows=(QuotaWindow("weekly", remaining_pct=remaining),),
            )
            self.quota.setdefault("quotas", {})[name] = snapshot.to_dict()
            self.quota.setdefault("quota_pools", {})[pool] = {
                "availability": snapshot.availability.value, "fresh": True,
                "bottleneck_remaining_pct": remaining,
            }

    def test_paused_quota_prompt_and_wait(self):
        switch, wait = self.paused_job()
        self.assertEqual([b["text"] for b in self.api.buttons()], [tb.msg("btn_switch"), tb.msg("btn_wait")])
        self.deliver(press(wait), press(switch, update_id=3))
        self.assertEqual(self.store.job(1)["status"], "paused_quota")
        self.assertEqual(self.api.texts()[-1], tb.msg("quota_waiting", job=1))
        self.assertFalse(any("cancel" in call for call in self.cli_calls))

    def test_director_quota_fresh_run_preserves_original_and_requires_confirmation(self):
        options, _ = self.paused_job()
        self.configure_alternate_quota()
        self.deliver(press(options))
        self.assertIsNone(self.store.job(2))
        self.assertIn("codex-2 (yönetici)", self.api.texts()[-1])
        self.assertEqual(self.api.buttons()[0]["text"], tb.msg("btn_fresh"))
        self.deliver(press(self.api.buttons()[0]["callback_data"], update_id=3))
        self.assertFalse(any("cancel" in call for call in self.cli_calls))
        self.assertEqual(self.store.job(1)["status"], "paused_quota")
        argv = self.launcher.launched[1][0]
        self.assertEqual(argv[argv.index("--agent") + 1], "codex-2")
        self.assertEqual(argv[-1], self.store.job(1)["text"] + tb._JOB_NOTE)
        self.assertNotEqual(self.store.job(1)["idempotency_key"], self.store.job(2)["idempotency_key"])

    def test_worker_quota_confirmation_recovers_with_same_account_role_and_retained_original(self):
        self.paused_job(worker_pause=True)
        parent = self.store.add_job(OWNER, "/p/oksoko", "oksoko", "Earlier request", self.now)
        self.store.update_job(parent, status="succeeded", answer="Earlier answer", finished_at=self.now)
        file = self.bot._store_inbox_file(1, "context.txt", b"data", kind="document")
        metadata = json.dumps({"name": file.name, "path": str(file), "size": 4, "kind": "document"})
        self.store.update_job(1, parent_job=parent, attachment=metadata)
        self.now += tb.INBOX_TTL_SECONDS + 1
        self.configure_alternate_quota()
        self.bot = self.make_bot()
        self.assertTrue(file.is_file())
        self.deliver(message("durum", update_id=30))
        self.deliver(press(self.api.buttons()[0]["callback_data"], update_id=31))
        self.assertIn("worker-completed", self.api.texts()[-1])
        self.assertIn("worker-paused", self.api.texts()[-1])
        self.assertIn("codex-2 (işçi)", self.api.texts()[-1])
        confirm = self.api.buttons()[0]["callback_data"]
        self.deliver(message("durum", update_id=32))
        self.deliver(press(self.api.buttons()[0]["callback_data"], update_id=33))
        duplicate = self.api.buttons()[0]["callback_data"]

        # Interrupt after the callback transaction and before advancing the polling offset.
        with patch.object(self.store, "put", side_effect=RuntimeError("restart")):
            with self.assertRaisesRegex(RuntimeError, "restart"):
                self.deliver(press(confirm, update_id=34))
        fresh = self.store.fresh_job(1)
        self.assertEqual(fresh["status"], "queued")
        self.assertEqual(fresh["attachment"], metadata)
        self.assertEqual(fresh["parent_job"], parent)
        self.assertEqual(self.store.get("offset"), "34")
        self.store.conn.close()
        self.store = tb.BotStore(self.root / "state" / "bot.db")
        self.bot = self.make_bot()
        self.deliver(press(confirm, update_id=34), press(duplicate, update_id=35))
        self.assertEqual(len(self.store.jobs()), 3)
        self.assertEqual(len(self.launcher.launched), 2)
        self.assertEqual(self.store.job(1)["status"], "paused_quota")
        self.assertEqual(self.store.job(1)["task_id"], "paused")
        self.assertFalse(any("cancel" in call for call in self.cli_calls))
        argv = self.launcher.launched[1][0]
        self.assertNotIn("--agent", argv)
        delegate = argv[argv.index("--delegate") + 1]
        self.assertEqual(argv[argv.index("--delegate-agent") + 1], "codex-2")
        self.assertIn("Earlier answer", delegate)
        self.assertIn(str(file), delegate)

    def test_fresh_confirmation_cannot_dispatch_to_reconfigured_account(self):
        options, _ = self.paused_job()
        self.configure_alternate_quota()
        self.deliver(press(options))
        confirm = self.api.buttons()[0]["callback_data"]
        self.adapters[1]["account_binding"] = "different-account"
        self.deliver(press(confirm, update_id=3))
        self.assertEqual(len(self.launcher.launched), 1)
        self.assertEqual(self.store.job(1)["status"], "paused_quota")
        self.assertEqual(self.store.fresh_job(1)["status"], "failed")

    def test_cli_verifies_worker_account_binding_before_admitting_the_write_recipe(self):
        director = FakeAdapter("director-fixture")
        worker = FakeAdapter("worker-fixture")
        worker.config_root = self.root / "worker-config"
        worker.config_root.mkdir()
        project = self.root / "project"
        project.mkdir()
        engine = OksokoEngine(paths=resolve_paths(self.root / "engine"), registry=AdapterRegistry([director, worker]))
        engine.init_project(project, allowed_providers=[director.name, worker.name])
        flags = ["--project", str(project), "--json"]
        stdout = StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(cli_main([*flags, "agents", "list"], engine=engine), 0)
        info = next(item for item in json.loads(stdout.getvalue())["adapters"] if item["provider"] == worker.name)
        account = info["account_binding"]
        worker.config_root = self.root / "different-config"
        worker.config_root.mkdir()
        stderr = StringIO()
        run_stdout = StringIO()
        with redirect_stdout(run_stdout), redirect_stderr(stderr):
            code = cli_main([*flags, "run", "--delegate-agent", worker.name, "--account-binding", account,
                             "--delegate", "inspect the files", "coordination"], engine=engine)
        self.assertEqual(code, 1)
        self.assertIn("account binding changed", stderr.getvalue())
        self.assertIn("account binding changed", run_stdout.getvalue())
        self.assertEqual(director.calls + worker.calls, [])

    def test_quota_switch_refuses_unknown_quota_and_other_providers(self):
        switch, _ = self.paused_job()
        self.configure_alternate_quota()
        self.quota["quotas"]["codex-2"]["windows"] = []
        self.deliver(press(switch))
        self.assertEqual(self.api.texts()[-1], tb.msg("quota_no_account", job=1))
        self.assertEqual(self.store.job(1)["status"], "paused_quota")
        self.assertFalse(any("cancel" in call for call in self.cli_calls))
        self.assertEqual(len(self.launcher.launched), 1)

    def test_photo_with_caption_downloads_after_press_and_passes_note(self):
        photos = [
            {"file_id": "small_id", "width": 90, "height": 90, "file_size": 500},
            {"file_id": "large_id", "width": 1280, "height": 720, "file_size": 12},
            {"file_id": "mid_id", "width": 320, "height": 180, "file_size": 8},
        ]
        # Give largest photo the largest file_size to ensure selection is not index-only.
        photos[1]["file_size"] = 12000
        self.api.files["large_id"] = {"file_id": "large_id", "file_size": 12, "file_path": "photos/file_1.jpg"}
        self.api.downloads["photos/file_1.jpg"] = b"\xff\xd8\xff\xe0testjpg!"
        caption = "oksoko'da bu ekran görüntüsüne bak"
        self.deliver(media_message("photo", photos, caption=caption, update_id=1))

        self.assertIn("Proje: oksoko", self.api.texts()[-1])
        self.assertIn("📎 photo.jpg", self.api.texts()[-1])
        self.assertEqual(self.api.download_calls, [])
        self.assertFalse(any(method == "getFile" for method, _ in self.api.calls))
        self.assertEqual(self.launcher.launched, [])

        start = self.api.buttons()[0]["callback_data"]
        self.deliver(press(start, update_id=2))

        self.assertEqual([(m, p) for m, p in self.api.calls if m == "getFile"],
                         [("getFile", {"file_id": "large_id"})])
        self.assertEqual(self.api.download_calls, [("photos/file_1.jpg", 12)])
        job = self.store.job(1)
        self.assertEqual(job["text"], caption)
        attachment = json.loads(job["attachment"])
        stored = Path(attachment["path"])
        self.assertEqual(attachment["name"], "photo.jpg")
        self.assertEqual(attachment["kind"], "photo")
        self.assertEqual(attachment["size"], len(b"\xff\xd8\xff\xe0testjpg!"))
        self.assertEqual(stored.parent, (self.root / "state" / "inbox" / "1").resolve())
        self.assertEqual(stored.read_bytes(), b"\xff\xd8\xff\xe0testjpg!")
        self.assertEqual((self.root / "state" / "inbox").stat().st_mode & 0o777, 0o700)
        self.assertEqual(stored.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(stored.stat().st_mode & 0o777, 0o600)
        argv = self.launcher.launched[0][0]
        self.assertEqual(
            argv[-1],
            f"{caption}\n\nAttached file from the owner (read-only, outside the project): {stored}" + tb._JOB_NOTE,
        )

    def test_document_without_caption_prompts_in_turkish_and_album_only_cards_captioned(self):
        self.deliver(media_message("document", {"file_id": "d1", "file_name": "notes.txt"}, update_id=1))
        self.assertEqual(self.api.texts()[-1], tb.msg("media_caption_required"))
        self.assertIsNone(self.store.job(1))
        self.assertEqual(self.api.download_calls, [])

        # Media group (album): only the message carrying a caption opens a confirmation card.
        self.deliver(
            media_message("photo", [{"file_id": "p1"}], caption="oksoko'da incele",
                          update_id=2, extra={"media_group_id": "alb-1"}),
            media_message("photo", [{"file_id": "p2"}],
                          update_id=3, extra={"media_group_id": "alb-1"}),
        )
        self.assertIn("📎 photo.jpg", self.api.texts()[-2])
        self.assertEqual(self.api.texts()[-1], tb.msg("media_caption_required"))
        self.assertIsNone(self.store.job(1))

    def test_media_caption_skips_help_status_stop_and_project_picker_keeps_attachment(self):
        self.api.files["d1"] = {"file_id": "d1", "file_size": 4, "file_path": "docs/a.txt"}
        self.api.downloads["docs/a.txt"] = b"data"
        self.deliver(media_message("document", {"file_id": "d1", "file_name": "a.txt"},
                                   caption="durum", update_id=1))
        self.assertEqual(self.api.texts()[-1], tb.msg("choose_project"))
        pick_oksoko = self.api.buttons()[0]["callback_data"]
        self.deliver(press(pick_oksoko, update_id=2))
        self.assertIn("Proje: oksoko", self.api.texts()[-1])
        self.assertIn("📎 a.txt", self.api.texts()[-1])
        start_write = self.api.buttons()[1]["callback_data"]
        self.deliver(press(start_write, update_id=3))
        argv = self.launcher.launched[0][0]
        delegate_text = argv[argv.index("--delegate") + 1]
        self.assertIn("Attached file from the owner (read-only, outside the project):", delegate_text)
        self.assertEqual(self.store.job(1)["text"], "durum")

    def test_media_confirmation_recovers_after_partial_file_write(self):
        self.api.files["d1"] = {"file_size": 4, "file_path": "docs/a.txt"}
        self.api.downloads["docs/a.txt"] = b"data"
        self.deliver(media_message("document", {"file_id": "d1", "file_name": "a.txt"},
                                   caption="oksoko incele", update_id=1))
        confirm = self.api.buttons()[0]["callback_data"]

        def interrupt(job_id, name, data, *, kind):
            directory = self.bot.inbox_dir / str(job_id)
            directory.mkdir(parents=True)
            (directory / name).write_bytes(data[:1])
            raise RuntimeError("restart before publishing attachment")

        with patch.object(self.bot, "_store_inbox_file", side_effect=interrupt):
            with self.assertRaisesRegex(RuntimeError, "restart before publishing"):
                self.deliver(press(confirm, update_id=2))
        self.assertEqual(self.store.job(1)["status"], "staging_attachment")
        self.assertEqual(self.launcher.launched, [])
        self.store.conn.close()
        self.store = tb.BotStore(self.root / "state" / "bot.db")
        self.bot = self.make_bot()
        self.deliver(press(confirm, update_id=2))
        self.assertIsNone(self.store.job(2))
        self.assertEqual(len(self.launcher.launched), 1)
        job = self.store.job(1)
        path = Path(json.loads(job["attachment"])["path"])
        self.assertEqual(path.read_bytes(), b"data")
        self.assertIn(str(path), self.launcher.launched[0][0][-1])

    def test_queued_media_with_missing_file_releases_slot_without_dispatch(self):
        file = self.bot._store_inbox_file(1, "a.txt", b"data", kind="document")
        attachment = json.dumps({"name": file.name, "path": str(file), "size": 4, "kind": "document"})
        media = self.store.add_job(OWNER, "/p/oksoko", "oksoko", "inspect attachment", self.now,
                                   attachment=attachment)
        later = self.store.add_job(OWNER, "/p/oksoko", "oksoko", "text request", self.now)
        file.unlink()
        self.bot.tick()
        self.assertEqual(self.store.job(media)["status"], "failed")
        self.assertEqual(self.store.job(later)["status"], "running")
        self.assertIn(tb.msg("incoming_file_incomplete", job=media), self.api.texts())
        self.assertEqual(len(self.launcher.launched), 1)
        self.assertTrue(self.launcher.launched[0][0][-1].startswith("text request"))

    def test_oversize_and_missing_file_size_refused_before_download(self):
        cases = (
            ("missing_id", {"file_id": "missing_id", "file_path": "docs/m.bin"}, tb.msg("incoming_file_size_missing")),
            ("big_id", {"file_id": "big_id", "file_size": tb.MAX_INCOMING_BYTES + 1, "file_path": "docs/b.bin"},
             tb.msg("incoming_file_too_large")),
        )
        for idx, (file_id, file_info, expected) in enumerate(cases, start=1):
            self.api.files[file_id] = file_info
            self.deliver(media_message("document", {"file_id": file_id, "file_name": "doc.bin"},
                                       caption="oksoko'da bak", update_id=idx * 10))
            self.deliver(press(self.api.buttons()[0]["callback_data"], update_id=idx * 10 + 1))
            self.assertEqual(self.api.texts()[-1], expected)
        self.assertEqual(self.api.download_calls, [])
        self.assertEqual([job["status"] for job in self.store.jobs()], ["failed", "failed"])
        self.assertEqual(self.launcher.launched, [])
        self.assertFalse((self.root / "state" / "inbox").exists())

    def test_download_larger_than_declared_stops_and_fails_cleanly(self):
        self.api.files["lied"] = {"file_id": "lied", "file_size": 5, "file_path": "docs/lied.bin"}
        self.api.downloads["docs/lied.bin"] = b"0123456789"
        self.deliver(media_message("document", {"file_id": "lied", "file_name": "lied.bin"},
                                   caption="oksoko'da bak", update_id=1))
        self.deliver(press(self.api.buttons()[0]["callback_data"], update_id=2))
        self.assertEqual(self.api.download_calls, [("docs/lied.bin", 5)])
        self.assertEqual(self.api.texts()[-1], tb.msg("incoming_file_too_large"))
        self.assertEqual(self.store.job(1)["status"], "failed")
        self.assertEqual(self.launcher.launched, [])

    def test_secret_caption_and_forwarded_photo_are_refused(self):
        self.deliver(media_message("photo", [{"file_id": "p1"}],
                                   caption="oksoko'da şunu dene: ghp_" + "z" * 36, update_id=1))
        self.assertEqual(self.api.texts()[-1], tb.msg("secret_refused"))
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM callbacks").fetchone()[0], 0)

        self.deliver(media_message("photo", [{"file_id": "p2"}], caption="oksoko'da incele",
                                   update_id=2, extra={"forward_origin": {"type": "user"}}))
        self.assertEqual(self.api.texts()[-1], tb.msg("forward_ignored"))
        self.assertEqual(self.api.download_calls, [])
        self.assertEqual(self.store.jobs(), [])

    def test_filename_sanitization_handles_traversal_and_control_chars(self):
        self.assertEqual(tb._sanitize_filename("../../etc/passwd", kind="document"), "passwd")
        self.assertEqual(tb._sanitize_filename("..\\..\\evil.txt", kind="document"), "evil.txt")
        self.assertEqual(tb._sanitize_filename("../", kind="document"), "file")
        self.assertEqual(tb._sanitize_filename("..", kind="photo"), "photo.jpg")
        self.assertEqual(tb._sanitize_filename("bad\x00\r\n\tname.pdf", kind="document"), "bad_name.pdf")
        self.assertEqual(tb._sanitize_filename("\x00\x01\r\n", kind="document"), "file")
        self.assertEqual(tb._sanitize_filename(".env", kind="document"), "env")
        self.assertEqual(tb._sanitize_filename("report_2026-12.v1.pdf", kind="document"), "report_2026-12.v1.pdf")
        self.assertEqual(tb._sanitize_filename(None, kind="photo"), "photo.jpg")
        self.assertEqual(tb._sanitize_filename(None, kind="document"), "file")

    def test_rerun_with_present_and_with_deleted_attachment(self):
        project = self.root / "oksoko"
        project.mkdir()
        (project / "README.md").write_bytes(b"old\n")
        self.projects[0] = tb.Project("oksoko", str(project))
        self.api.files["doc1"] = {"file_id": "doc1", "file_size": 5, "file_path": "docs/spec.txt"}
        self.api.downloads["docs/spec.txt"] = b"hello"
        self.deliver(media_message("document", {"file_id": "doc1", "file_name": "spec.txt"},
                                   caption="oksoko README'yi güncelle", update_id=1))
        self.deliver(press(self.api.buttons()[1]["callback_data"], update_id=2))

        self.finish_job(0, {"status": "failed", "reason": "process_error"})
        self.bot.tick()

        rerun_present = self.api.buttons()[0]["callback_data"]
        self.deliver(press(rerun_present, update_id=4))
        confirm = self.api.buttons()[0]["callback_data"]
        self.deliver(press(confirm, update_id=6))

        original, rerun_job = self.store.job(1), self.store.job(2)
        self.assertEqual(rerun_job["attachment"], original["attachment"])
        self.assertEqual(len(self.launcher.launched), 2)
        stored_path = json.loads(original["attachment"])["path"]
        self.assertIn(stored_path, self.launcher.launched[1][0][self.launcher.launched[1][0].index("--delegate") + 1])

        # Now delete the stored file and try rerunning again.
        Path(stored_path).unlink()
        rerun_missing = self.store.new_callback("rerun-gone", "rerun", {"job": 1}, OWNER, self.now)
        self.deliver(press(rerun_missing, update_id=5))
        self.assertEqual(self.api.texts()[-1], tb.msg("rerun_file_gone"))
        self.assertIsNone(self.store.job(3))
        self.assertEqual(len(self.launcher.launched), 2)

    def test_inbox_cleanup_after_24h_and_on_startup(self):
        self.api.files["p1"] = {"file_id": "p1", "file_size": 4, "file_path": "photos/1.jpg"}
        self.api.downloads["photos/1.jpg"] = b"img1"
        self.deliver(media_message("photo", [{"file_id": "p1"}], caption="oksoko kontrol", update_id=1))
        self.deliver(press(self.api.buttons()[0]["callback_data"], update_id=2))
        inbox_one = self.root / "state" / "inbox" / "1"
        self.assertTrue(inbox_one.exists())

        # Still running after 25 hours -> must stay.
        self.now += tb.INBOX_TTL_SECONDS + 3600
        self.bot.tick()
        self.assertTrue(inbox_one.exists())

        # Finish job 1; must stay for 24h - 1s, then be removed at 24h.
        self.finish_job(0, {"status": "succeeded", "output": "ok"})
        self.bot.tick()
        self.now += tb.INBOX_TTL_SECONDS - 1
        self.bot.tick()
        self.assertTrue(inbox_one.exists())
        self.now += 1
        self.bot.tick()
        self.assertFalse(inbox_one.exists())

        # Startup cleanup removes unknown and expired finished dirs, keeps recent finished dirs.
        unknown_dir = self.root / "state" / "inbox" / "999"
        unknown_dir.mkdir(parents=True)
        (unknown_dir / "orphan.bin").write_bytes(b"x")
        stale_dir = self.root / "state" / "inbox" / "1"
        stale_dir.mkdir(parents=True)
        (stale_dir / "photo.jpg").write_bytes(b"old")
        recent_id = self.store.add_job(OWNER, "/p/oksoko", "oksoko", "recent", self.now)
        self.store.update_job(recent_id, status="succeeded", finished_at=self.now - 10)
        recent_dir = self.root / "state" / "inbox" / str(recent_id)
        recent_dir.mkdir(parents=True)
        (recent_dir / "keep.txt").write_bytes(b"keep")

        self.make_bot()
        self.assertFalse(unknown_dir.exists())
        self.assertFalse(stale_dir.exists())
        self.assertTrue(recent_dir.exists())

    def test_download_error_never_logs_token_or_url(self):
        self.api.files["bad"] = {"file_id": "bad", "file_size": 10, "file_path": "docs/bad.bin"}
        self.api.download_error = tb.BotError(
            f"failed fetching https://api.telegram.org/file/bot{TOKEN}/docs/bad.bin"
        )
        self.deliver(media_message("document", {"file_id": "bad", "file_name": "bad.bin"},
                                   caption="oksoko'da bak", update_id=1))
        self.deliver(press(self.api.buttons()[0]["callback_data"], update_id=2))
        self.assertEqual(self.api.texts()[-1], tb.msg("incoming_file_failed"))
        self.assertFalse(any(TOKEN in line for line in self.logs))
        self.assertFalse(any(TOKEN in line for line in self.api.texts()))

    def test_old_jobs_table_migrates_safely_to_add_attachment_column(self):
        legacy_db = self.root / "legacy" / "bot.db"
        legacy_db.parent.mkdir(parents=True)
        conn = sqlite3.connect(legacy_db)
        conn.executescript(
            """
            CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL, project_path TEXT NOT NULL, project_name TEXT NOT NULL,
                text TEXT NOT NULL, idempotency_key TEXT NOT NULL, status TEXT NOT NULL,
                pid INTEGER, task_id TEXT, created_at REAL NOT NULL, started_at REAL,
                finished_at REAL, stop_requested INTEGER NOT NULL DEFAULT 0,
                scope TEXT NOT NULL DEFAULT 'read_only', agent TEXT);
            INSERT INTO jobs(chat_id, project_path, project_name, text, idempotency_key, status, created_at)
            VALUES (1111, '/p/oksoko', 'oksoko', 'legacy job', 'k1', 'succeeded', 100.0);
            """
        )
        conn.close()

        migrated = tb.BotStore(legacy_db)
        try:
            cols = {row["name"] for row in migrated.conn.execute("PRAGMA table_info(jobs)")}
            self.assertIn("attachment", cols)
            self.assertIsNone(migrated.job(1)["attachment"])
            new_id = migrated.add_job(OWNER, "/p/oksoko", "oksoko", "with file", self.now,
                                      attachment=json.dumps({"name": "a.txt", "path": "/tmp/a.txt", "size": 1, "kind": "document"}))
            self.assertEqual(json.loads(migrated.job(new_id)["attachment"])["name"], "a.txt")
        finally:
            migrated.conn.close()

    def test_miniapp_button_appears_only_when_miniapp_url_is_set(self):
        # Default config has no miniapp_url -> no İşlerim button on greeting or status
        self.deliver(message("/start", update_id=1))
        self.assertEqual(self.api.buttons(), [])
        self.deliver(message("durum", update_id=2))
        self.assertEqual(self.api.buttons(), [])

        # With miniapp_url configured -> İşlerim web_app button appears on greeting and status
        self.config.miniapp_url = "https://oksoko-host.tail12345.ts.net"
        self.deliver(message("/start", update_id=3))
        self.assertEqual(
            self.api.buttons(),
            [{"text": "İşlerim", "web_app": {"url": "https://oksoko-host.tail12345.ts.net"}}],
        )
        self.deliver(message("durum", update_id=4))
        self.assertEqual(
            self.api.buttons(),
            [{"text": "İşlerim", "web_app": {"url": "https://oksoko-host.tail12345.ts.net"}}],
        )
        self.start_job(update_id=5)
        self.deliver(message("durum", update_id=20))
        self.assertEqual(
            self.api.buttons(),
            [{"text": "İşlerim", "web_app": {"url": "https://oksoko-host.tail12345.ts.net"}}],
        )


class TelegramConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = resolve_paths(Path(self.tmp.name) / "home")

    def tearDown(self):
        self.tmp.cleanup()

    def test_setup_stores_token_privately_for_the_confirmed_sender(self):
        api = FakeApi([message("merhaba", update_id=7)])
        out = []
        with patch.object(tb.BotStore, "close", autospec=True, side_effect=tb.BotStore.close) as close:
            rc = tb.setup(self.paths, ask_token=lambda _: TOKEN, ask=lambda _: "e", out=out.append,
                          api_factory=lambda token: api, wait_seconds=5)
            close.assert_called_once()
        self.assertEqual(rc, 0)
        path = tb.config_path(self.paths)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        config = tb.load_config(self.paths)
        self.assertEqual((config.token, config.allowed_user_id), (TOKEN, OWNER))
        self.assertFalse(any(TOKEN in line for line in out))
        with closing(tb.BotStore(self.paths.state_dir / "telegram" / "bot.db")) as store:
            self.assertEqual(store.get("offset"), "8")

    def test_run_closes_store_on_exit_and_miniapp_startup_failure(self):
        for port in (None, 8765):
            with self.subTest(miniapp_port=port):
                tb.save_config(self.paths, tb.BotConfig(TOKEN, OWNER, miniapp_port=port))
                api = FakeApi()
                with (
                    patch.object(tb, "TelegramAPI", return_value=api),
                    patch.object(tb.BotStore, "close", autospec=True, side_effect=tb.BotStore.close) as close,
                    patch("oksoko.telegram_miniapp.start_miniapp_server", side_effect=OSError("bind failed")) as start,
                ):
                    self.assertEqual(tb.run(self.paths, once=True), 0)
                    if port is None:
                        start.assert_not_called()
                    else:
                        start.assert_called_once()
                        self.assertIn(tb.msg("miniapp_failed", port=port), api.texts())
                    close.assert_called_once()

    def test_setup_declined_saves_nothing(self):
        api = FakeApi([message("merhaba")])
        rc = tb.setup(self.paths, ask_token=lambda _: TOKEN, ask=lambda _: "h", out=lambda _: None,
                      api_factory=lambda token: api, wait_seconds=5)
        self.assertEqual(rc, 1)
        self.assertFalse(tb.config_path(self.paths).exists())

    def test_setup_rejects_a_malformed_token(self):
        with self.assertRaises(tb.BotError):
            tb.setup(self.paths, ask_token=lambda _: "not-a-token", out=lambda _: None,
                     api_factory=lambda token: FakeApi())

    def test_config_readable_by_others_is_refused(self):
        tb.save_config(self.paths, tb.BotConfig(TOKEN, OWNER))
        os.chmod(tb.config_path(self.paths), 0o644)
        with self.assertRaisesRegex(tb.BotError, "mode 0600"):
            tb.load_config(self.paths)

    def test_api_errors_never_contain_the_token(self):
        api = tb.TelegramAPI(TOKEN, root="http://127.0.0.1:9")
        with patch.object(tb.urllib.request, "urlopen", side_effect=URLError(TOKEN)):
            with self.assertRaises(tb.BotError) as caught:
                api.call("getMe")
        self.assertNotIn(TOKEN, str(caught.exception))

    def test_download_file_bounds_read_and_scrubs_token_and_url(self):
        api = tb.TelegramAPI(TOKEN, root="https://api.telegram.org")
        url = f"https://api.telegram.org/file/bot{TOKEN}/photos/big.jpg"

        class CountingStream:
            def __init__(self, payload: bytes) -> None:
                self._buf = BytesIO(payload)
                self.bytes_read = 0

            def read(self, n: int = -1) -> bytes:
                chunk = self._buf.read(n)
                self.bytes_read += len(chunk)
                return chunk

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        stream = CountingStream(b"a" * 5000)
        with patch.object(tb.urllib.request, "urlopen", return_value=stream) as urlopen:
            with self.assertRaises(tb._IncomingFileTooLarge):
                api.download_file("photos/big.jpg", limit=16)
        self.assertEqual(urlopen.call_args.args[0].full_url, url)
        self.assertEqual(stream.bytes_read, 17)

        with patch.object(tb.urllib.request, "urlopen", side_effect=URLError(f"failed {url}")):
            with self.assertRaises(tb.BotError) as caught:
                api.download_file("photos/big.jpg", limit=16)
        self.assertNotIn(TOKEN, str(caught.exception))
        self.assertNotIn("/file/bot", str(caught.exception))

        http_err = HTTPError(url, 404, "Not Found", {}, None)
        with patch.object(tb.urllib.request, "urlopen", side_effect=http_err):
            with self.assertRaises(tb.BotError) as caught:
                api.download_file("photos/big.jpg", limit=16)
        self.assertNotIn(TOKEN, str(caught.exception))
        self.assertNotIn("/file/bot", str(caught.exception))

    def test_send_document_encodes_multipart_filename_and_bytes(self):
        api = tb.TelegramAPI(TOKEN)
        data = b"\x00\xff\r\npayload"
        with patch.object(tb.urllib.request, "urlopen", return_value=BytesIO(b'{"ok": true}')) as urlopen:
            api.call("sendDocument", chat_id=OWNER, files={"document": ("Türkçe dosya.bin", data)})
        request = urlopen.call_args.args[0]
        self.assertTrue(request.full_url.endswith("/sendDocument"))
        content_type = request.get_header("Content-type")
        self.assertTrue(content_type.startswith("multipart/form-data; boundary="))
        message = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {content_type}\r\n\r\n".encode() + request.data
        )
        chat, document = message.iter_parts()
        self.assertEqual(chat.get_param("name", header="content-disposition"), "chat_id")
        self.assertEqual(chat.get_payload(decode=True), str(OWNER).encode())
        self.assertEqual(document.get_param("name", header="content-disposition"), "document")
        self.assertEqual(document.get_filename(), "Türkçe dosya.bin")
        self.assertEqual(document.get_payload(decode=True), data)

    def test_multipart_filename_cannot_inject_headers(self):
        body, _ = tb._multipart({}, {"document": ('x"\r\nX-Extra: yes', b"data")})
        self.assertIn(b'filename="x%22%0D%0AX-Extra: yes"', body)
        self.assertNotIn(b"\r\nX-Extra:", body)

    def test_bot_module_never_uses_a_shell(self):
        source = Path(tb.__file__).read_text(encoding="utf-8")
        self.assertNotIn("shell=True", source)
        self.assertNotIn("os.system", source)

    def test_miniapp_config_validation_and_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = resolve_paths(Path(tmp))
            saved = tb.BotConfig(
                token=TOKEN,
                allowed_user_id=OWNER,
                aliases={"Kırmızı Kalem": "/p/kalem"},
                miniapp_port=8765,
                miniapp_url="https://oksoko-host.tail12345.ts.net",
            )
            tb.save_config(paths, saved)
            loaded = tb.load_config(paths)
            self.assertEqual(loaded.miniapp_port, 8765)
            self.assertEqual(loaded.miniapp_url, "https://oksoko-host.tail12345.ts.net")

            st = tb.status(paths)
            self.assertEqual(st["miniapp_port"], 8765)
            self.assertEqual(st["miniapp_url"], "https://oksoko-host.tail12345.ts.net")
            self.assertNotIn(TOKEN, json.dumps(st))

            # Reject invalid miniapp_port (bool or out of range) and non-https miniapp_url
            cfg_path = tb.config_path(paths)
            for bad in (
                {"token": TOKEN, "allowed_user_id": OWNER, "miniapp_port": True},
                {"token": TOKEN, "allowed_user_id": OWNER, "miniapp_port": 70000},
                {"token": TOKEN, "allowed_user_id": OWNER, "miniapp_url": "http://127.0.0.1:8765"},
            ):
                cfg_path.write_text(json.dumps(bad), encoding="utf-8")
                os.chmod(cfg_path, 0o600)
                with self.assertRaises(tb.BotError):
                    tb.load_config(paths)


if __name__ == "__main__":
    unittest.main()
