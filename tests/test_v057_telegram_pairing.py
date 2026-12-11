"""Offline tests for Telegram pairing and bot lifecycle control."""

import json
import os
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from oksoko.config import resolve_paths
from oksoko.setup_wizard import TELEGRAM_TIMEOUT, TelegramRequestError, _telegram_request, telegram_request
from oksoko import telegram_bot as bot
from oksoko.telegram_pairing import (
    PAIRING_PROMPT, TelegramPairingManager, TelegramServiceController, _read_lock_record,
)


TOKEN = "12345678:" + "AbCd" * 9
OWNER = 123456789
CANDIDATE = 987654321
BOT_NAME = "oksoko_pairing_bot"


def update(text, *, sender=CANDIDATE, chat_id=CANDIDATE, chat_type="private", **fields):
    return {"update_id": 10, "message": {
        "chat": {"id": chat_id, "type": chat_type},
        "from": {"id": sender, "first_name": "Alice", "username": "alice"},
        "text": text, **fields,
    }}


class TelegramPairingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.paths = resolve_paths(Path(directory.name))
        self.clock = Mock(return_value=1000.0)
        self.api = Mock(return_value={"message_id": 12})
        self.probe = Mock(return_value={"username": BOT_NAME, "first_name": "Oksoko"})
        self.manager = self.make_manager()

    def make_manager(self, *, poll=False):
        return TelegramPairingManager(self.paths, get_me=self.probe, request=self.api, clock=self.clock,
                                      monotonic=self.clock, poll=poll)

    def start(self, manager=None, **kwargs):
        manager = manager or self.manager
        data = manager.start_pairing(TOKEN, **kwargs)
        self.assertEqual(data["state"], "waiting")
        self.addCleanup(manager.cancel_pairing, data["id"])
        return data

    def message(self, text, *, chat_type="private", chat_id=CANDIDATE, from_id=CANDIDATE,
                display_name="Alice", username="alice"):
        return self.manager.handle_incoming_message(chat_type, chat_id, from_id, text, display_name, username)

    def wait_for_state(self, manager, data, expected):
        deadline = time.monotonic() + 3
        state = None
        while time.monotonic() < deadline:
            state = manager.get_pairing(data["id"])
            if state["state"] == expected:
                return state
            time.sleep(0.01)
        self.fail(f"Expected {expected}, got {state}")

    def test_verifies_identity_and_redacts_probe_errors(self):
        self.assertEqual(self.manager.verify_token(TOKEN),
                         {"ok": True, "bot_username": BOT_NAME, "bot_name": "Oksoko"})
        self.probe.return_value["first_name"] = f"Oksoko {TOKEN}"
        self.assertNotIn(TOKEN, str(self.manager.verify_token(TOKEN)))
        self.probe.side_effect = RuntimeError(TOKEN)
        denied = self.manager.verify_token(TOKEN)
        self.assertFalse(denied["ok"])
        self.assertNotIn(TOKEN, str(denied))
        self.assertFalse(bot.config_path(self.paths).exists())

    def test_uses_all_40_bits_and_stores_only_a_digest(self):
        with patch("oksoko.telegram_pairing.secrets.randbits", return_value=2**40 - 1) as bits:
            data = self.start()
        bits.assert_called_once_with(40)
        self.assertEqual(data["code"], "ZZZZ-ZZZZ")
        self.assertRegex(data["code"], r"^[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}$")
        self.assertEqual(data["deep_link"], f"https://t.me/{BOT_NAME}?start=ZZZZ-ZZZZ")
        self.assertEqual(data["expires_at"], 1300)
        session = self.manager._session
        self.assertEqual(len(session.code_hash), 32)
        self.assertNotIn(data["code"], repr(vars(session).get("code_hash")))
        self.assertNotIn(TOKEN, repr(session))
        self.assertNotIn(TOKEN, str(data))
        self.assertFalse(bot.config_path(self.paths).exists())

    def test_ttl_and_cancellation_discard_secrets(self):
        data = self.start(ttl_seconds=2)
        self.clock.return_value = 1002
        self.assertIsNone(self.message("/start " + data["code"]))
        self.assertEqual(self.manager.get_pairing(data["id"])["state"], "expired")
        self.assertFalse(self.manager._session.token)
        replacement = self.start()
        self.assertEqual(self.manager.cancel_pairing(replacement["id"])["state"], "cancelled")
        self.assertIsNone(self.message("/start " + replacement["code"]))

    def test_private_chat_validation_and_single_use(self):
        data = self.start()
        command = "/START " + data["code"].replace("-", "").lower()
        for kind in ("group", "supergroup", "channel"):
            self.assertIsNone(self.message(command, chat_type=kind))
        self.assertIsNone(self.message(command, chat_id=CANDIDATE + 1))
        self.assertEqual(self.manager.get_pairing(data["id"])["state"], "waiting")
        self.assertEqual(self.message(command, display_name=" Alice\u202e\n Doe "),
                         {"message": PAIRING_PROMPT})
        self.assertIsNone(self.message(command, chat_id=OWNER, from_id=OWNER))
        simple = self.manager.get_pairing(data["id"])
        self.assertEqual(simple["candidate"], {"display_name": "Alice Doe", "username": "alice"})
        self.assertNotIn(str(CANDIDATE), str(simple))
        expert = self.manager.get_pairing(data["id"], include_expert=True)
        self.assertEqual(expert["candidate"]["user_id"], CANDIDATE)
        self.assertNotIn(TOKEN, str(expert))
        self.assertFalse(bot.config_path(self.paths).exists())

    def test_five_wrong_codes_expire_pairing(self):
        data = self.start()
        wrong = "0000-0000" if data["code"] != "0000-0000" else "1111-1111"
        for index in range(5):
            self.assertIsNone(self.message("/start " + wrong))
            self.assertEqual(self.manager.get_pairing(data["id"])["state"],
                             "waiting" if index < 4 else "expired")
        self.assertIsNone(self.message("/start " + data["code"]))

    def test_confirmation_requires_notice_and_merges_private_config(self):
        bot.save_config(self.paths, bot.BotConfig(TOKEN, OWNER, aliases={"app": "/app"},
                        miniapp_port=8765, miniapp_url="https://example.test/mini",
                        additional_user_ids=(4444,)))
        data = self.start()
        self.message("/start " + data["code"])
        denied = self.manager.confirm_pairing(data["id"], approve=True, acknowledged=False)
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["state"], "candidate")
        self.assertEqual(bot.load_config(self.paths).allowed_user_ids, (OWNER, 4444))

        done = self.manager.confirm_pairing(data["id"], approve=True)
        self.assertEqual(done["state"], "configured")
        self.assertNotIn(TOKEN, str(done))
        config = bot.load_config(self.paths)
        self.assertEqual(config.allowed_user_ids, (OWNER, 4444, CANDIDATE))
        self.assertEqual(config.aliases, {"app": "/app"})
        self.assertEqual((config.miniapp_port, config.miniapp_url), (8765, "https://example.test/mini"))
        if os.name != "nt":
            self.assertEqual(bot.config_path(self.paths).stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.manager.confirm_pairing(data["id"], approve=True), done)

    def test_first_pairing_and_removal_of_all_opaque_members(self):
        data = self.start()
        self.message("/start " + data["code"])
        self.assertEqual(self.manager.confirm_pairing(data["id"], approve=True)["state"], "configured")
        simple, = self.manager.list_members()
        self.assertEqual(set(simple), {"slot_id"})
        self.assertFalse(simple["slot_id"].isdigit())
        expert, = self.manager.list_members(include_expert=True)
        self.assertEqual(expert, {**simple, "user_id": CANDIDATE})
        self.assertFalse(self.manager.remove_member(str(CANDIDATE))["ok"])
        self.assertTrue(self.manager.remove_member(simple["slot_id"])["ok"])
        self.assertEqual(self.manager.list_members(), [])
        self.assertEqual(bot.load_config(self.paths).allowed_user_ids, ())
        self.assertFalse(self.manager.remove_member(simple["slot_id"])["ok"])

    def test_telegram_conflict_stops_at_first_request(self):
        self.api.side_effect = TelegramRequestError(409)
        manager = self.make_manager(poll=True)
        data = self.start(manager)
        result = self.wait_for_state(manager, data, "conflict")
        self.assertIn("Another Telegram client", result["message"])
        self.assertEqual(self.api.call_count, 1)
        self.assertEqual(self.api.call_args.args[1], "getUpdates")

    def test_polling_checks_private_sender_and_sends_one_prompt(self):
        ready = threading.Event()
        sent = threading.Event()
        payload = []

        def request(token, method, deadline, **params):
            if method == "getUpdates":
                if not ready.wait(2):
                    return []
                return payload
            sent.set()
            return {"message_id": 12}

        self.api.side_effect = request
        manager = self.make_manager(poll=True)
        data = self.start(manager)
        command = "/start " + data["code"]
        group = update(command, chat_type="group")
        valid = {**update(command), "update_id": 11}
        payload.extend((group, valid))
        ready.set()
        self.assertTrue(sent.wait(3))
        self.assertEqual(manager.get_pairing(data["id"])["state"], "candidate")
        self.api.assert_called_with(TOKEN, "sendMessage", TELEGRAM_TIMEOUT, chat_id=CANDIDATE, text=PAIRING_PROMPT)
        self.assertEqual(self.api.call_count, 2)

    def test_running_bot_handoff_uses_loopback_without_polling_telegram(self):
        bot.save_config(self.paths, bot.BotConfig(TOKEN, OWNER))
        manager = self.make_manager(poll=True)
        queued = queue.Queue()
        listener = Mock()
        listener.getsockname.return_value = ("127.0.0.1", 4242)

        def accept():
            try:
                return queued.get(timeout=0.05), ("127.0.0.1", 4242)
            except queue.Empty:
                raise TimeoutError from None

        def connect(address, timeout):
            self.assertEqual(address, ("127.0.0.1", 4242))
            client, server = socket.socketpair()
            client.settimeout(timeout)
            queued.put(server)
            return client

        listener.accept.side_effect = accept
        socket_type = socket.socket
        with (bot._telegram_lock(self.paths) as lock,
              patch("oksoko.telegram_pairing.socket.socket") as make_listener,
              patch("oksoko.telegram_pairing.socket.create_connection", side_effect=connect)):
            # socketpair also uses socket.socket to wrap the descriptors.
            make_listener.side_effect = lambda *args, **kwargs: socket_type(*args, **kwargs) if args else (
                nullcontext(listener)
            )
            bot._write_lock_owner(lock, "process")
            data = self.start(manager)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                try:
                    if _read_lock_record(self.paths, "pairing.lock"):
                        break
                except FileNotFoundError:
                    pass
                time.sleep(0.01)
            else:
                self.fail("The pairing handoff did not start")
            code = "/start " + data["code"]
            from oksoko.telegram_pairing import forward_pairing

            args = ("private", CANDIDATE, CANDIDATE, code, "Alice", "alice")
            self.assertIsNone(forward_pairing(self.paths, "different-token", *args))
            self.assertEqual(forward_pairing(self.paths, TOKEN, *args), {"message": PAIRING_PROMPT})
            self.assertEqual(manager.get_pairing(data["id"])["state"], "candidate")
            self.api.assert_not_called()
            self.assertFalse(bot.load_config(self.paths).additional_user_ids)
            self.assertEqual(manager.confirm_pairing(data["id"], approve=True)["state"], "configured")

    def test_test_message_rate_limit_and_token_redaction(self):
        bot.save_config(self.paths, bot.BotConfig(TOKEN, OWNER))
        self.api.side_effect = RuntimeError(f"https://api.telegram.org/bot{TOKEN}/sendMessage")
        denied = self.manager.send_test_message()
        self.assertFalse(denied["ok"])
        self.assertNotIn(TOKEN, str(denied))
        self.assertFalse(self.manager.send_test_message()["ok"])
        self.assertFalse(self.manager.send_test_message(user_id=CANDIDATE)["ok"])
        self.assertEqual(self.api.call_count, 1)
        self.clock.return_value += 5
        self.api.side_effect = None
        self.assertTrue(self.manager.send_test_message()["ok"])
        self.api.assert_called_with(TOKEN, "sendMessage", TELEGRAM_TIMEOUT, chat_id=OWNER, text="✅ Oksoko bağlandı!")

    def test_bot_hook_intercepts_only_the_pairing_command_and_preserves_allowlist(self):
        data = self.start()
        store = bot.BotStore(self.paths.state_dir / "bot.db")
        self.addCleanup(store.close)
        api = Mock()
        instance = bot.Bot(api, bot.BotConfig(TOKEN, OWNER), store, self.paths.state_dir / "jobs",
                           projects=list, pairing_hook=self.manager.handle_incoming_message)
        code = "/start " + data["code"]
        for message in (update("/start"), update("/status"), update("/help"),
                        update(code, chat_type="group"), update(code, chat_id=OWNER),
                        update(code, forward_date=1)):
            instance.handle_update(message)
        api.call.assert_not_called()
        instance.handle_update(update(code))
        api.call.assert_called_once_with("sendMessage", chat_id=CANDIDATE, text=PAIRING_PROMPT)
        instance.handle_update(update(code))
        api.call.assert_called_with("sendMessage", chat_id=CANDIDATE, text=bot.msg("pairing_invalid"))
        self.assertEqual(api.call.call_count, 2)
        instance.handle_update(update("/status"))
        self.assertEqual(api.call.call_count, 2)
        self.assertEqual(instance.config.allowed_user_ids, (OWNER,))
        instance.handle_update(update("/help", sender=OWNER, chat_id=OWNER))
        self.assertEqual(api.call.call_count, 3)


class TelegramTransportTests(unittest.TestCase):
    def test_post_uses_official_host_verified_tls_and_does_not_follow_redirects(self):
        with patch("oksoko.setup_wizard.http.client.HTTPSConnection") as https:
            connection = https.return_value
            response = connection.getresponse.return_value.__enter__.return_value
            response.status = 302
            self.assertEqual(_telegram_request(TOKEN, "sendMessage", 5, {"chat_id": OWNER}), (302, None))
            https.assert_called_once()
            self.assertEqual(https.call_args.args, ("api.telegram.org",))
            self.assertTrue(https.call_args.kwargs["context"].check_hostname)
            connection.request.assert_called_once_with(
                "POST", f"/bot{TOKEN}/sendMessage", json.dumps({"chat_id": OWNER}),
                {"Content-Type": "application/json"},
            )
            response.read.assert_not_called()
            connection.close.assert_called_once()

    def test_isolated_request_keeps_token_out_of_argv_and_reports_conflict(self):
        child = subprocess.CompletedProcess([], 0, b"[409, null]")
        with patch("oksoko.setup_wizard.subprocess.run", return_value=child) as run:
            with self.assertRaises(TelegramRequestError) as caught:
                telegram_request(TOKEN, "getUpdates", 5, timeout=1)
        self.assertEqual(caught.exception.status, 409)
        self.assertNotIn(TOKEN, str(caught.exception))
        self.assertNotIn(TOKEN, str(run.call_args.args))
        self.assertFalse(run.call_args.kwargs["shell"])
        self.assertEqual(json.loads(run.call_args.kwargs["input"]), [TOKEN, {"timeout": 1}])


class TelegramServiceControllerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.paths = resolve_paths(Path(directory.name))
        self.controller = TelegramServiceController()
        self.addCleanup(self.controller.shutdown)
        bot.save_config(self.paths, bot.BotConfig(TOKEN, OWNER))

    def test_legacy_lock_is_external_and_machine_pid_uses_platform(self):
        with patch("oksoko.telegram_pairing._launch_process") as spawn:
            with bot._telegram_lock(self.paths) as lock:
                self.assertEqual(self.controller.status(self.paths)["state"], "external")
                bot._write_lock_owner(lock, "systemd")
                from oksoko.platform import get_platform

                with patch.object(get_platform(), "is_pid_alive", return_value=True) as alive:
                    self.assertEqual(self.controller.start(self.paths)["manager"], "systemd")
                    self.assertEqual(self.controller.restart(self.paths)["state"], "external")
                    alive.assert_called_with(os.getpid())
                spawn.assert_not_called()
        self.assertEqual(self.controller.status(self.paths)["state"], "stopped")

    @unittest.skipIf(os.name == "nt", "Exercises the POSIX spawn options")
    def test_controller_owns_one_child_and_shutdown_terminates_the_group(self):
        proc = Mock(pid=12345)
        proc.poll.return_value = None
        lifecycle = [(False, None, "process"), (False, None, "process"),
                     (True, proc.pid, "process"), (True, proc.pid, "process"),
                     (False, None, "process")]
        with (patch("oksoko.telegram_pairing._launch_process", return_value=proc) as spawn,
              patch("oksoko.telegram_pairing._lock_owner", side_effect=lifecycle),
              patch("oksoko.telegram_pairing.get_platform") as platform):
            platform.return_value.terminate_process_group.return_value = True
            self.assertEqual(self.controller.start(self.paths)["state"], "running")
            self.assertEqual(self.controller.start(self.paths)["state"], "running")
            self.controller.shutdown()
        spawn.assert_called_once()
        self.assertEqual(spawn.call_args.args[0], [sys.executable, "-I", "-B", "-m", "oksoko", "bot", "run"])
        self.assertFalse(spawn.call_args.kwargs["shell"])
        self.assertTrue(spawn.call_args.kwargs["start_new_session"])
        self.assertNotIn(TOKEN, str(spawn.call_args))
        platform.return_value.terminate_process_group.assert_called_once_with(proc.pid)
        proc.wait.assert_called_once_with(timeout=3)
        self.assertEqual(self.controller.status(self.paths)["state"], "stopped")


if __name__ == "__main__":
    unittest.main()
