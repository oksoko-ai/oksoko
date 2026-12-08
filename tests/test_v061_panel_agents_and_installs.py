"""Offline coverage for the Panel's agent management and installation routes."""

from __future__ import annotations

import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

if __package__:
    from . import test_v057_auth_flow_and_api as panel_fixture
else:
    import test_v057_auth_flow_and_api as panel_fixture

from oksoko import web
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import load_global_config, set_billing_ack, update_global_config
from oksoko.core import OksokoEngine, PolicyViolationError
from oksoko.free_tier import strip_free_tier_credentials
from oksoko.provider_install import ProviderInstaller


AGENTS = "/api/agents"
CREATE = AGENTS + "/profiles/create-clean"
CONFIG = AGENTS + "/adapter-config"
DOCTOR = "/api/system/doctor"
PAGES = {
    "ollama": "https://ollama.com/download",
    "opencode": "https://opencode.ai/download",
    "gemini": "https://github.com/google-gemini/gemini-cli",
    "qwen": "https://github.com/QwenLM/qwen-code",
    "aider": "https://aider.chat/docs/install.html",
    "kimi": "https://www.kimi.com/coding",
    "grok": "https://x.ai/",
}
ASSETS = Path(__file__).resolve().parents[1] / "src/oksoko/ui/static/js"


class PanelAgentsTests(panel_fixture.LocalStateCase):
    request = panel_fixture.TestPanelControlAPI.request
    assert_session_cookie = panel_fixture.TestPanelControlAPI.assert_session_cookie

    def setUp(self):
        super().setUp()
        self.server = self.run_server(web.PanelServer)
        self.enterContext(patch.object(AdapterRegistry, "discover_optional_clis"))
        for target in ("web", "cli", "setup_wizard", "onboarding"):
            self.enterContext(patch(f"oksoko.{target}.find_executable_on_path", return_value=None))
        self.server.provider_installer = ProviderInstaller(platform="linux")

    def sign_in(self):
        payload, headers = self.request("POST", "/api/auth/session", data={})
        cookie = self.assert_session_cookie(headers, secure=False)
        return {"Cookie": cookie, "X-Oksoko-CSRF": payload["csrf_token"]}

    def create_profile(self):
        profile, _ = self.request("POST", CREATE, 201,
                                  data={"provider": "codex", "name": "codex-office", "label": "Office account"})
        self.assertEqual(profile, {"name": "codex-office", "provider": "codex", "label": "Office account"})
        return profile["name"]

    def assert_cookie_write_protected(self, method, path, data, session):
        self.request(method, path, 401, data=data, bearer=False)
        self.request(method, path, 403, data=data, bearer=False, headers={"Cookie": session["Cookie"]})
        self.request(method, path, 403, data=data, bearer=False,
                     headers={**session, "X-Oksoko-CSRF": "wrong"})
        self.request(method, path, 403, data=data, bearer=False,
                     headers={**session, "Origin": "https://other.invalid"})

    def test_named_profile_delete_requires_authority_and_confirmation(self):
        name = self.create_profile()
        path = f"{AGENTS}/profiles/{name}"
        session = self.sign_in()
        self.assert_cookie_write_protected("DELETE", path, {"confirmed": True}, session)
        self.request("DELETE", path, 400, data={"confirmed": False})
        self.request("DELETE", path, 400, data={"confirmed": 1})
        self.request("DELETE", f"{AGENTS}/profiles/codex", 400, data={"confirmed": True})
        self.request("DELETE", f"{AGENTS}/profiles/codex-unknown", 404, data={"confirmed": True})
        with patch.object(self.engine.store, "_read_only", True):
            self.request("DELETE", path, 403, data={"confirmed": True})
        with patch.object(self.engine, "require_control_context", side_effect=PolicyViolationError("Worker")):
            self.request("DELETE", path, 403, data={"confirmed": True})

        root = Path(load_global_config(self.engine.paths).auth_profiles[name]["config_root"])
        set_billing_ack(self.engine.paths, name, {"binding": "a" * 64, "confirmed_at": "2026-12-08T00:00:00Z"})
        payload, _ = self.request("GET", AGENTS + "/status")
        card = next(card for card in payload["agents"] if card["id"] == name)
        self.assertTrue(card["removable"])
        self.assertTrue(card["billing_acknowledged"])
        self.assertEqual(card["label"], "Office account")

        result, _ = self.request("DELETE", path, data={"confirmed": True}, bearer=False, headers=session)
        self.assertEqual(result, {"name": name, "removed": True})
        config = load_global_config(self.engine.paths)
        self.assertNotIn(name, config.auth_profiles)
        self.assertNotIn(name, config.billing_acks)
        self.assertIsNone(self.engine.registry.get(name))
        self.assertTrue(root.is_dir())
        payload, _ = self.request("GET", AGENTS + "/status")
        self.assertNotIn(name, {card["id"] for card in payload["agents"]})

    def test_billing_revoke_does_not_probe_provider(self):
        name = self.create_profile()
        path = AGENTS + "/billing-revoke"
        data = {"profile": name}
        binding = {"binding": "b" * 64, "confirmed_at": "2026-12-08T00:00:00Z"}
        set_billing_ack(self.engine.paths, name, binding)
        set_billing_ack(self.engine.paths, "claude", binding)
        session = self.sign_in()
        self.assert_cookie_write_protected("POST", path, data, session)
        with patch.object(self.engine, "_discover_billing", side_effect=AssertionError("Live probe")):
            for _ in range(2):
                result, _ = self.request("POST", path, data=data, bearer=False, headers=session)
                self.assertIs(result["billing_ack"], False)
        self.assertEqual(load_global_config(self.engine.paths).billing_acks, {"claude": binding})
        self.assertIsNotNone(self.engine.registry.get(name))

    def test_unregistered_named_profile_can_still_be_removed(self):
        name = self.create_profile()
        self.engine.registry.unregister(name)
        set_billing_ack(self.engine.paths, name, {"binding": "a" * 64, "confirmed_at": "2026-12-08T00:00:00Z"})
        payload, _ = self.request("GET", AGENTS + "/status")
        card = next(card for card in payload["agents"] if card["id"] == name)
        self.assertTrue(card["removable"])
        self.assertFalse(card["checkable"])
        self.assertTrue(card["billing_acknowledged"])
        self.request("POST", AGENTS + "/billing-revoke", data={"profile": name})
        self.assertNotIn(name, load_global_config(self.engine.paths).billing_acks)
        self.request("DELETE", f"{AGENTS}/profiles/{name}", data={"confirmed": True})
        self.assertNotIn(name, load_global_config(self.engine.paths).auth_profiles)

    def test_doctor_has_no_mutating_or_live_probe_side_effects(self):
        self.create_profile()
        paths = self.engine.paths
        prior_config = paths.config_file.read_bytes()
        prior_store = paths.db_file.read_bytes()
        self.request("GET", DOCTOR, 401, bearer=False)
        self.request("GET", DOCTOR, 403, headers={"Origin": "https://other.invalid"})
        self.request("POST", DOCTOR, 405, data={})
        with (
            patch.object(self.engine.store, "reconcile_stale_leases", side_effect=AssertionError("Reconcile")),
            patch.object(self.engine.registry, "safe_discover", side_effect=AssertionError("Live probe")),
            patch.object(self.engine.store, "_read_only", True),
        ):
            report, _ = self.request("GET", DOCTOR)
        self.assertTrue(report["ok"])
        self.assertTrue(report["host"]["python_version"])
        self.assertTrue(report["store"]["read_only"])
        self.assertIn("git", report["tools"])
        self.assertTrue(PAGES.keys() <= report["tools"].keys())
        self.assertIn({"name": "codex-office", "installed": None, "authenticated": None,
                       "reason": "billing_unverified"}, report["providers"])
        self.assertEqual(paths.config_file.read_bytes(), prior_config)
        self.assertEqual(paths.db_file.read_bytes(), prior_store)

    def test_installs_expose_pinned_ollama_and_opencode_packages_and_manual_provider_links(self):
        self.enterContext(patch("oksoko.provider_install.shutil.which", return_value=None))
        for host, manager, package in (("win32", "winget", "Ollama.Ollama"), ("darwin", "homebrew", "ollama")):
            with self.subTest(host=host):
                runner = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
                self.server.provider_installer = ProviderInstaller(
                    platform=host, winget="winget.exe", brew="/opt/homebrew/bin/brew", runner=runner,
                )
                packages = {
                    "ollama": (package, "Ollama"),
                    "opencode": ("Anomaly.OpenCode" if host == "win32" else "opencode", "Anomaly"),
                }
                for provider, url in PAGES.items():
                    path = f"{AGENTS}/{provider}/install"
                    plan, _ = self.request("GET", path)
                    self.assertEqual(plan["url"], url)
                    if provider in packages:
                        self.assertEqual(plan["method"], manager)
                        self.assertEqual((plan["package"], plan["publisher"]), packages[provider])
                        self.request("POST", path, 400, data={"confirmed": False})
                    else:
                        self.assertEqual(plan["method"], "manual")
                        self.request("POST", path, 409, data={"confirmed": True})
                runner.assert_not_called()
                path = AGENTS + "/ollama/install"
                self.request("POST", path, 202, data={"confirmed": True})
                self.wait_for(lambda: runner.called)
                argv, _ = runner.call_args.args
                self.assertIn(package, argv)
                self.assertEqual(argv[:2], ["winget.exe" if host == "win32" else "/opt/homebrew/bin/brew", "install"])

        payload, _ = self.request("GET", AGENTS + "/status")
        cards = {item["id"]: item for item in payload["agents"]}
        self.assertEqual(payload["ollama_install"]["provider"], "ollama")
        for provider in PAGES.keys() - {"ollama"}:
            self.assertEqual(cards[provider]["state"], "missing")
            self.assertEqual(cards[provider]["install"]["url"], PAGES[provider])
        for provider in ("openrouter", "gemini-api", "deepseek"):
            self.assertTrue(cards[provider]["configurable"])
        self.request("GET", AGENTS + "/bogus/install", 404)

    def test_config_paths_use_locked_updates_and_reload(self):
        session = self.sign_in()
        self.request("GET", CONFIG, 401, bearer=False)
        defaults, _ = self.request("GET", CONFIG)
        self.assertEqual(defaults["adapters"]["ollama"]["base_url"], "http://127.0.0.1:11434")
        self.assertEqual(defaults["adapters"]["openrouter"]["api_key_env"], "OPENROUTER_API_KEY")
        paths = self.engine.paths
        env = "SLICE2_TEST_API_KEY"
        credential = "sk-or-v1-" + "a" * 64
        self.enterContext(patch.dict(os.environ, {env: credential}))
        api = {"provider": "openrouter", "model": "google/gemma:free", "api_key_env": env}
        self.assert_cookie_write_protected("POST", CONFIG, api, session)
        local = {"provider": "ollama", "base_url": "http://localhost:21434", "model": "gemma:4b",
                 "max_concurrency": 2, "max_model_memory_gb": 3.5}

        def update_after_other_writer(path, mutate):
            def set_limit(config):
                config.max_retries = 4
                return config
            update_global_config(path, set_limit)
            return update_global_config(path, mutate)

        with patch.object(web, "update_global_config", side_effect=update_after_other_writer) as update:
            self.request("POST", CONFIG, data=local, bearer=False, headers=session)
            self.request("POST", CONFIG, data=api, bearer=False, headers=session)
            self.assertEqual(update.call_count, 2)
        self.request("POST", CONFIG, data={"provider": "gemini-api", "model": "gemini-flash",
                                           "api_key_env": "GEMINI_API_KEY"})
        self.request("POST", CONFIG, data={"provider": "deepseek", "model": "deepseek-flash",
                                           "api_key_env": "DEEPSEEK_API_KEY"})
        saved = load_global_config(paths)
        self.assertEqual(saved.max_retries, 4)
        self.assertEqual(saved.adapter_configs["local-ollama"], {
            "enabled": True, "base_url": "http://127.0.0.1:21434/v1", "model": "gemma:4b",
            "max_concurrency": 2, "max_model_memory_gb": 3.5,
        })
        self.assertEqual(saved.adapter_configs["openrouter"], {"model": api["model"], "api_key_env": env})
        self.assertEqual(self.engine.registry.get("local-ollama").max_concurrency, 2)
        self.assertEqual(self.engine.registry.get("openrouter")._credential(), credential)
        self.assertNotIn(env, strip_free_tier_credentials())
        status, _ = self.request("GET", AGENTS + "/status")
        openrouter = next(card for card in status["agents"] if card["id"] == "openrouter")
        self.assertTrue(openrouter["checkable"])
        self.assertEqual(openrouter["state"], "unchecked")
        reloaded = OksokoEngine(paths=paths)
        self.assertEqual(reloaded.registry.get("openrouter").default_model, api["model"])
        self.assertEqual(reloaded.registry.get("openrouter").credential_env, env)
        self.assertEqual(reloaded.registry.get("local-ollama").default_model, "gemma:4b")
        self.assertNotIn(credential, paths.config_file.read_text())
        payload, _ = self.request("GET", CONFIG)
        self.assertNotIn(credential, json.dumps(payload))
        self.assertEqual(payload["adapters"]["ollama"]["base_url"], "http://127.0.0.1:21434/v1")
        with patch.object(web, "discover_ollama_models", return_value=[]) as discover:
            self.request("GET", "/api/setup/ollama/models")
            discover.assert_called_once_with("http://127.0.0.1:21434/v1", max_model_memory_gb=3.5)

        old_api = self.engine.registry.get("openrouter")
        old_api._paid_hold.set()
        self.request("POST", CONFIG, data={**api, "model": "google/another-model:free"})
        self.assertTrue(self.engine.registry.get("openrouter")._paid_hold.is_set())
        old_local = self.engine.registry.get("local-ollama")
        self.request("POST", CONFIG, data={**local, "max_concurrency": 1})
        self.assertIs(self.engine.registry.get("local-ollama")._capacity, old_local._capacity)

    def test_config_rejects_secrets_and_unsupported_options_without_saving(self):
        api = {"provider": "openrouter", "model": "google/gemma:free", "api_key_env": "OPENROUTER_API_KEY"}
        local = {"provider": "ollama", "base_url": "http://127.0.0.1:11434", "model": "gemma:4b"}
        secret = "sk-or-v1-" + "a" * 64
        cases = (
            {**api, "api_key": secret}, {**api, "api_key_env": secret}, {**api, "api_key_env": "AIza" + "a" * 35},
            {**api, "base_url": "https://other.invalid"}, {**api, "allow_paid_api": True},
            {**api, "model": "not-a-provider-model"}, {**local, "model": secret},
            {**local, "base_url": "http://user:pass@127.0.0.1:11434"},
            {**local, "base_url": "http://127.0.0.1:11434?v=secret"},
            {**local, "base_url": "http://192.0.2.20:11434"}, {**local, "model": "gemma:cloud"},
            {**local, "max_concurrency": True}, {**local, "max_concurrency": 0},
            {**local, "max_model_memory_gb": float("inf")}, {**local, "max_model_memory_gb": None},
            {**local, "provider": ["ollama"]},
        )
        before = load_global_config(self.engine.paths).adapter_configs
        for case in cases:
            with self.subTest(fields=sorted(case)):
                payload, _ = self.request("POST", CONFIG, 400, data=case)
                self.assertNotIn(secret, json.dumps(payload))
                self.assertEqual(load_global_config(self.engine.paths).adapter_configs, before)
        with patch.object(self.engine.store, "_read_only", True):
            self.request("GET", CONFIG)
            self.request("POST", CONFIG, 403, data=local)


class AgentsAssetsTests(unittest.TestCase):
    def test_actions_and_bilingual_controls_are_wired_without_html_injection(self):
        view = (ASSETS / "views/agents.js").read_text(encoding="utf-8")
        catalog = (ASSETS / "i18n.js").read_text(encoding="utf-8")
        for route in ("/api/agents/profiles/create-clean", "/api/agents/profiles/", "/api/agents/billing-revoke",
                      "/api/system/doctor", "/api/agents/adapter-config", "/api/setup/ollama/models"):
            self.assertIn(route, view)
        for key in ("profileName", "profileLabel", "removeProfile", "removeProfileHint", "billingRevoke",
                    "diagnostics", "configureAgent", "adapterField_base_url", "adapterField_model",
                    "adapterField_max_concurrency", "adapterField_max_model_memory_gb", "adapterField_api_key_env"):
            self.assertRegex(catalog, rf'{key}: \["[^"]+", "[^"]+"\]')
        self.assertIn("{confirmed: true}", view)
        self.assertIn("agent.removable &&", view)
        self.assertIn("agent.billing_acknowledged &&", view)
        self.assertIn("agent.configurable &&", view)
        self.assertIn("installAction(ctx, agent)", view)
        self.assertNotIn("innerHTML", view)
