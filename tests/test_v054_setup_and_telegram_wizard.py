"""Offline tests for first-run and Telegram setup in the panel."""

from __future__ import annotations

import json
import stat
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from oksoko.adapters.fake import FakeAdapter
from oksoko.config import resolve_paths
from oksoko.panel_i18n import check_catalogs, get_catalog
from oksoko.setup_wizard import (
    MASKED_TOKEN, TELEGRAM_TIMEOUT, SetupError, TelegramSetupWizard, _telegram_get_me, evaluate_setup,
)
from oksoko.telegram_bot import Bot, BotConfig, BotStore, config_path, load_config, save_config

from test_telegram_bot import FakeApi
from test_v04_onboarding_and_remote import PanelHarness

TOKEN = "123456789:" + "A" * 35
TOKEN_2 = "987654321:" + "B" * 35
SETUP = "/api/setup/status"
PROVIDERS = "/api/setup/providers"
WORKSPACE = "/api/setup/workspace"
TELEGRAM = "/api/setup/telegram"
CHECK = f"{TELEGRAM}/check"
SAVE = f"{TELEGRAM}/save"
STATUS = f"{TELEGRAM}/status"


class SetupStepTests(unittest.TestCase):
    def test_setup_step_order_and_supported_python_versions(self):
        empty = evaluate_setup((3, 10, 12), [{"ready": False}], False)
        self.assertEqual(empty, {"steps": {"system": False, "providers": False, "workspace": False},
                                 "ready": False, "pending": ["system", "providers", "workspace"],
                                 "next_step": "system"})
        pending = evaluate_setup((3, 11), [{"ready": False}, {"ready": True}], False)
        self.assertEqual(pending["next_step"], "workspace")
        for version in ((3, 11, 0), (3, 12, 2), (4, 0, 0)):
            with self.subTest(version=version):
                ready = evaluate_setup(version, [{"ready": True}], True)
                self.assertTrue(ready["ready"])
                self.assertEqual(ready["pending"], [])
                self.assertIsNone(ready["next_step"])


class TelegramWizardTests(unittest.TestCase):
    def setUp(self):
        self.paths = resolve_paths(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.probe = Mock(return_value=True)
        self.wizard = TelegramSetupWizard(self.paths, get_me=self.probe)
        self.data = {"token": TOKEN, "allowed_user_ids": [101, 202]}

    def test_validation_refuses_invalid_input_without_probing_or_writing(self):
        for token in ("bad-token", TOKEN + "/getUpdates", TOKEN + "\n", TOKEN.replace("1", "١", 1), None):
            with self.subTest(token_type=type(token)):
                with self.assertRaisesRegex(SetupError, "^error.setup_telegram_token$"):
                    self.wizard.check({**self.data, "token": token})
        for ids in ([], None, "101", [True], [0], [-1], ["101"], [101.0], [101, False], [2**52]):
            with self.subTest(ids=ids):
                with self.assertRaisesRegex(SetupError, "^error.setup_telegram_users$"):
                    self.wizard.check({**self.data, "allowed_user_ids": ids})
        with self.assertRaisesRegex(SetupError, "^error.setup_telegram_acknowledge$"):
            self.wizard.save({**self.data, "acknowledged": 1})
        self.probe.assert_not_called()
        self.assertFalse(config_path(self.paths).exists())

    def test_get_me_uses_only_direct_official_https_and_bounds_response(self):
        with patch("oksoko.setup_wizard.http.client.HTTPSConnection") as https:
            connection = https.return_value
            response = connection.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b'{"ok":true,"result":{"is_bot":true,"id":123}}'
            self.assertTrue(_telegram_get_me(TOKEN, TELEGRAM_TIMEOUT))
            tls = https.call_args.kwargs["context"]
            self.assertEqual(https.call_args.args, ("api.telegram.org",))
            self.assertEqual(https.call_args.kwargs["timeout"], TELEGRAM_TIMEOUT)
            self.assertTrue(tls.check_hostname)
            connection.request.assert_called_once_with("GET", f"/bot{TOKEN}/getMe")
            connection.close.assert_called_once()
            response.status = 302
            response.read.reset_mock()
            self.assertFalse(_telegram_get_me(TOKEN, TELEGRAM_TIMEOUT))
            response.read.assert_not_called()
            self.assertEqual(https.call_count, 2)
            response.status = 200
            response.read.return_value = b"x" * 8193
            self.assertFalse(_telegram_get_me(TOKEN, TELEGRAM_TIMEOUT))

    def test_probe_masks_secret_errors_and_does_not_write(self):
        payload = self.wizard.check(self.data)
        self.assertEqual(payload["token"], MASKED_TOKEN)
        self.assertNotIn(TOKEN, json.dumps(payload))
        self.assertIn("end-to-end", payload["notice"])
        self.assertFalse(payload["end_to_end_encrypted"])
        self.assertTrue(payload["connected"])
        self.assertFalse(payload["configured"])
        self.probe.assert_called_once_with(TOKEN, TELEGRAM_TIMEOUT)
        self.probe.side_effect = OSError(f"https://api.telegram.org/bot{TOKEN}/getMe")
        with self.assertRaisesRegex(SetupError, "^error.setup_telegram_connection$") as caught:
            self.wizard.save({**self.data, "acknowledged": True})
        self.assertIsNone(caught.exception.__context__)
        self.assertFalse(config_path(self.paths).exists())

    def test_probe_lock_rejects_concurrent_checks_and_releases_on_timeout(self):
        release = threading.Event()
        entered = threading.Event()

        def blocked(token, timeout):
            entered.set()
            release.wait(2)
            raise TimeoutError

        self.wizard.get_me = blocked
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(self.wizard.save, {**self.data, "acknowledged": True})
            try:
                self.assertTrue(entered.wait(1))
                with self.assertRaisesRegex(SetupError, "^error.setup_telegram_busy$"):
                    self.wizard.check(self.data)
            finally:
                release.set()
            with self.assertRaisesRegex(SetupError, "^error.setup_telegram_timeout$"):
                pending.result(timeout=1)
        self.assertFalse(config_path(self.paths).exists())
        self.wizard.get_me = self.probe
        self.assertTrue(self.wizard.check(self.data)["connected"])

    def test_save_preserves_existing_options_and_allowlist_drives_bot(self):
        save_config(self.paths, BotConfig(TOKEN_2, 101, aliases={"project": "/p"}, miniapp_port=8765))
        payload = self.wizard.save({**self.data, "allowed_user_ids": [101, 202, 202], "acknowledged": True})
        self.assertTrue(payload["configured"])
        self.assertEqual(payload["token"], MASKED_TOKEN)
        self.assertNotIn(TOKEN, json.dumps(self.wizard.status()))
        self.assertEqual(stat.S_IMODE(config_path(self.paths).stat().st_mode), 0o600)
        config = load_config(self.paths)
        self.assertTrue(config.token == TOKEN)
        self.assertNotIn(TOKEN, repr(config))
        self.assertEqual(config.allowed_user_ids, (101, 202))
        self.assertEqual((config.aliases, config.miniapp_port), ({"project": "/p"}, 8765))

        store = BotStore(self.paths.state_dir / "wizard-bot.db")
        self.addCleanup(store.close)
        api = FakeApi()
        bot = Bot(api, config, store, self.paths.state_dir / "jobs", projects=lambda: [])
        for user in (101, 202, 303):
            bot.handle_update({"message": {"from": {"id": user}, "chat": {"id": user, "type": "private"},
                                           "text": "/start"}})
        bot.handle_update({"message": {"from": {"id": 202}, "chat": {"id": 202, "type": "group"}, "text": "/start"}})
        self.assertEqual([message["chat_id"] for message in api.sent()], [101, 202])
        public = store.add_job(202, "/p", "p", "allowed", 1.0)
        removed = store.add_job(303, "/p", "p", "removed", 1.0)
        self.assertEqual(store.cancel_jobs_outside_allowlist(config.allowed_user_ids, 2.0), 1)
        self.assertEqual((store.job(public)["status"], store.job(removed)["status"]), ("queued", "canceled"))


class SetupPanelTests(PanelHarness):
    def setUp(self):
        super().setUp()
        self.probe = Mock(return_value=True)
        self.server.telegram_wizard.get_me = self.probe
        self.data = {"token": TOKEN, "allowed_user_ids": [101, 202]}
        self.discovery = self.enterContext(patch("oksoko.onboarding.discover_optional_providers",
                                                return_value={"providers": {}}))
        self.ollama = self.enterContext(patch("oksoko.setup_wizard.find_executable_on_path", return_value=None))
        self.enterContext(patch("oksoko.cli._setup_check", return_value={}))

    def test_provider_status_before_and_after_explicit_read_only_check(self):
        codex = FakeAdapter("codex")
        claude = FakeAdapter("claude", authenticated=False)
        self.engine.registry.register(codex)
        self.engine.registry.register(claude)
        self.engine.config.allowed_providers = ["codex", "claude"]
        self.discovery.return_value = {"providers": {name: {"client_status": "cli_found"}
                                                     for name in ("claude", "codex")}}
        self.ollama.return_value = "/test/bin/ollama"
        before = self.snapshot()
        with patch.object(self.engine, "discover_onboarding_billing",
                          side_effect=lambda name: ({"claude": claude, "codex": codex}[name].discover(), None)) as probe:
            code, response, _ = self.request("GET", SETUP)
            self.assertEqual(code, 200)
            providers = {p["id"]: p for p in response["providers"]}
            self.assertEqual({name: item["state"] for name, item in providers.items()},
                             {"codex": "unchecked", "claude": "unchecked", "agy": "missing", "ollama": "unconfigured"})
            self.assertFalse(response["steps"]["providers"])
            probe.assert_not_called()
            code, response, _ = self.request("POST", PROVIDERS, {"providers": ["codex", "claude"]})
        self.assertEqual(code, 200, response)
        providers = {p["id"]: p for p in response["providers"]}
        self.assertEqual(providers["codex"]["state"], "ready")
        self.assertTrue(providers["codex"]["authenticated"])
        self.assertEqual(providers["claude"]["state"], "sign_in")
        self.assertFalse(providers["claude"]["authenticated"])
        self.assertEqual(response["next_step"], "workspace")
        self.assertEqual(self.snapshot(), before)

    def test_workspace_registration_and_retries_use_existing_folder(self):
        code, response, _ = self.request("GET", SETUP)
        self.assertEqual(code, 200)
        self.assertEqual(response["workspace_types"], [
            "development", "research", "social_media", "general_chat",
            "personal_assistant", "marketing", "business", "custom",
        ])
        self.assertFalse(response["steps"]["workspace"])
        request = {"folder": "first-site", "workspace_type": "research"}
        for invalid in ("../", str(self.projects / "first-site"), TOKEN):
            self.assertEqual(self.request("POST", WORKSPACE, {**request, "folder": invalid})[0], 400)
        self.assertEqual(self.engine.store.list_projects(), [])
        code, response, _ = self.request("POST", WORKSPACE, request)
        self.assertEqual(code, 201, response)
        workspace_id = response["workspace"]["id"]
        self.assertEqual(self.engine.store.get_project(workspace_id).workspace_type.value, "research")
        self.assertEqual(self.request("POST", WORKSPACE, request)[:2],
                         (200, {"workspace": {"id": workspace_id, "workspace_type": "research", "created": False}}))
        self.assertEqual(self.request("POST", WORKSPACE, {**request, "workspace_type": "social_media"})[0], 409)
        self.assertTrue(self.request("GET", SETUP)[1]["steps"]["workspace"])

    def test_panel_access_rules_and_masked_responses(self):
        for path in (SETUP, STATUS):
            self.assertEqual(self.request("GET", path, auth=False)[0], 401)
            self.assertEqual(self.request("POST", path, {})[0], 405)
        for path in (PROVIDERS, WORKSPACE, CHECK, SAVE):
            self.assertEqual(self.request("GET", path)[0], 405)
            self.assertEqual(self.request("POST", path, self.data, auth=False)[0], 401)
            self.assertEqual(self.request("POST", path, self.data, origin=False)[0], 403)
            self.assertEqual(self.request("POST", path, self.data, origin="https://wrong.local")[0], 403)
            self.assertEqual(self.request("POST", path + "?extra=1", self.data)[0], 400)
        with patch.object(self.engine.store, "_read_only", True):
            self.assertEqual(self.request("POST", SAVE, {**self.data, "acknowledged": True})[0], 403)
            self.assertEqual(self.request("POST", WORKSPACE, {"folder": "first-site", "workspace_type": "research"})[0], 403)
        self.probe.assert_not_called()

        self.assertEqual(self.request("POST", CHECK, {**self.data, "allowed_user_ids": []})[0], 400)
        self.probe.side_effect = RuntimeError(TOKEN)
        code, response, _ = self.request("POST", CHECK, self.data)
        self.assertEqual((code, response), (502, {"error": get_catalog("en")["error.setup_telegram_connection"]}))
        self.probe.side_effect = None
        for method, path, body in (("POST", CHECK, self.data),
                                   ("POST", SAVE, {**self.data, "acknowledged": True}),
                                   ("GET", STATUS, None)):
            code, response, headers = self.request(method, path, body)
            self.assertEqual(code, 200)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(response["token"], MASKED_TOKEN)
            self.assertNotIn(TOKEN, json.dumps(response))
            self.assertEqual(response["notice"], get_catalog("en")["setup.telegram_notice"])
            self.assertEqual(response["configured"], path != CHECK)


class SetupLocalizationTests(PanelHarness):
    def test_setup_headers_statuses_and_errors_have_english_and_turkish_keys(self):
        self.assertTrue(check_catalogs())
        tr, en = get_catalog("tr"), get_catalog("en")
        en_setup = {key for key in en if key.startswith(("setup.", "error.setup_"))}
        self.assertEqual(en_setup, {key for key in tr if key.startswith(("setup.", "error.setup_"))})
        self.assertTrue(all(tr[key] and en[key] for key in en_setup))
        for state in ("missing", "unconfigured", "unchecked", "sign_in", "blocked", "ready"):
            self.assertIn(f"setup.status.{state}", en_setup)
        self.assertIn("uçtan uca şifrelenmez", tr["setup.telegram_notice"])

    def test_served_telegram_settings_expose_localized_connection_and_pairing(self):
        settings = self.browser_script("/app/js/views/settings.js")
        self.assertIn('post("/api/telegram/token", {token: token.value.trim()})', settings)
        self.assertIn('post("/api/telegram/pairings", {})', settings)
        self.assertIn('type: "password"', settings)
        catalog = self.browser_script("/app/js/i18n.js")
        for key in ("telegramConnect", "telegramPairStep", "telegramNotice"):
            with self.subTest(key=key):
                self.assertIn(f't("{key}")', settings)
                self.assertRegex(catalog, rf'(?m)^  {key}: \["[^"]+", "[^"]+"\]')
