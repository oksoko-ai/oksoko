"""Offline coverage for the optional provider installers and Agents panel."""

from __future__ import annotations

import subprocess
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from oksoko.provider_install import (
    INSTALL_PAGES,
    INSTALL_TIMEOUT_SECONDS,
    ProviderInstallError,
    ProviderInstaller,
    install_plan,
)


ASSETS = Path(__file__).resolve().parents[1] / "src/oksoko/ui/static/js"


class InstallPlanTests(unittest.TestCase):
    def test_opencode_uses_winget_on_windows_and_a_homebrew_formula_on_macos(self):
        windows = install_plan("opencode", platform="win32", winget_available=True)
        self.assertEqual(windows, {
            "provider": "opencode", "method": "winget", "package": "Anomaly.OpenCode",
            "publisher": "Anomaly", "url": INSTALL_PAGES["opencode"],
            "command": "winget install --id Anomaly.OpenCode --exact --source winget --scope user "
                       "--accept-package-agreements --accept-source-agreements --disable-interactivity",
        })
        self.assertEqual(install_plan("opencode", platform="darwin", brew_available=True), {
            "provider": "opencode", "method": "homebrew", "package": "opencode", "publisher": "Anomaly",
            "command": "brew install opencode", "url": INSTALL_PAGES["opencode"],
        })
        self.assertEqual(install_plan("opencode", platform="linux", npm_available=False)["method"], "manual")

    def test_npm_and_uv_plans_use_platform_executable_names(self):
        for host, npm, uv in (("linux", "npm", "uv"), ("win32", "npm.cmd", "uv.exe")):
            for provider, manager, executable, package, publisher, arguments in (
                ("gemini", "npm", npm, "@google/gemini-cli", "Google", "install -g"),
                ("qwen", "npm", npm, "@qwen-code/qwen-code", "Alibaba / Qwen", "install -g"),
                ("aider", "uv", uv, "aider-chat", "Aider", "tool install --force"),
            ):
                with self.subTest(host=host, provider=provider), patch(
                    "oksoko.provider_install.shutil.which", return_value=executable,
                ) as which:
                    expected = {
                        "provider": provider, "method": manager, "package": package, "publisher": publisher,
                        "command": f"{executable} {arguments} {package}", "url": INSTALL_PAGES[provider],
                    }
                    self.assertEqual(install_plan(provider, platform=host), expected)
                    which.assert_called_once_with(executable)
                    which.reset_mock()
                    self.assertEqual(install_plan(provider, platform=host, **{manager + "_available": True}), expected)
                    which.assert_not_called()

    def test_manual_plans_when_a_manager_is_unavailable_or_unsupported(self):
        for provider in ("aider", "gemini", "qwen", "kimi", "grok"):
            manager_available = provider in ("kimi", "grok")
            with self.subTest(provider=provider):
                self.assertEqual(
                    install_plan(provider, platform="win32",
                                 npm_available=manager_available, uv_available=manager_available,
                                 winget_available=True, brew_available=True),
                    {"provider": provider, "method": "manual", "url": INSTALL_PAGES[provider]},
                )


class ProviderInstallerTests(unittest.TestCase):
    def test_confirmed_install_runs_exact_argv_and_redacts_output(self):
        for provider, host, option, executable, arguments in (
            ("gemini", "linux", "npm", "/test path/npm", ["install", "-g", "@google/gemini-cli"]),
            ("qwen", "win32", "npm", r"C:\test path\npm.cmd", ["install", "-g", "@qwen-code/qwen-code"]),
            ("aider", "win32", "uv", r"C:\test path\uv.exe", ["tool", "install", "--force", "aider-chat"]),
            ("opencode", "darwin", "brew", "/test path/brew", ["install", "opencode"]),
            ("opencode", "linux", "npm", "/test path/npm", ["install", "-g", "opencode-ai"]),
        ):
            with self.subTest(provider=provider):
                runner = Mock(return_value=subprocess.CompletedProcess([], 0, "token=fixture-secret\nDone", ""))
                installer = ProviderInstaller(platform=host, runner=runner, **{option: executable})
                for value in (False, 1, "true"):
                    with self.assertRaisesRegex(ProviderInstallError, "error.install_confirm"):
                        installer.start(provider, confirmed=value)
                runner.assert_not_called()
                self.assertEqual(installer.status(provider)["state"], "idle")

                real_thread = threading.Thread
                workers = []

                def create_thread(**kwargs):
                    worker = real_thread(**kwargs)
                    workers.append(worker)
                    return worker

                with (
                    patch("oksoko.provider_install.threading.Thread", side_effect=create_thread),
                    patch("oksoko.provider_install._verify_provider_cli", return_value=True) as verify,
                ):
                    installer.start(provider, confirmed=True)
                    self.assertEqual(len(workers), 1)
                    workers[0].join(timeout=5)
                verify.assert_called_once_with(provider)
                runner.assert_called_once_with([executable, *arguments], INSTALL_TIMEOUT_SECONDS)
                status = installer.status(provider)
                self.assertEqual((status["state"], status["exit_code"]), ("succeeded", 0))
                self.assertIn("[REDACTED", status["output"])
                self.assertIn("Done", status["output"])
                self.assertNotIn("fixture-secret", status["output"])

    def test_aider_manual_fallback_refuses_to_start(self):
        runner = Mock()
        installer = ProviderInstaller(platform="linux", runner=runner)
        with patch("oksoko.provider_install.shutil.which", return_value=None):
            self.assertEqual(installer.status("aider")["method"], "manual")
            with self.assertRaisesRegex(ProviderInstallError, "error.install_manual"):
                installer.start("aider", confirmed=True)
        runner.assert_not_called()


class AgentsPanelAssetsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agents = (ASSETS / "views/agents.js").read_text(encoding="utf-8")
        cls.catalog = (ASSETS / "i18n.js").read_text(encoding="utf-8")

    def test_install_actions_display_managers_and_label_manual_links(self):
        self.assertIn('grok: "Grok"', self.agents)
        for method, label in (("winget", "WinGet"), ("homebrew", "Homebrew"), ("npm", "npm"), ("uv", "uv")):
            self.assertIn(f'["{method}", "{label}"]', self.agents)
        action = self.agents.split("function installAction", 1)[1].split("function installCli", 1)[0]
        self.assertIn("installManagers.has(agent.install.method)", action)
        self.assertIn('copper(t("installCli")', action)
        self.assertIn('return h("a", {class: "button copper", href: agent.install.url', action)
        self.assertIn('svgIcon("external", 15), t("openInstallPage")', action)
        self.assertIn("installManagers.get(plan.method)", self.agents)
        self.assertIn('installOnHost: ["Set up {name} on the computer running Oksoko.",', self.catalog)
        setup = (ASSETS / "components/setup-modal.js").read_text(encoding="utf-8")
        self.assertIn("action = installAction(", setup)

    def test_unconfigured_api_providers_have_a_dedicated_status_and_description(self):
        self.assertIn(
            'agent.configurable && !agent.install && agent.state === "missing") return ["notConfigured", "neutral"]',
            self.agents,
        )
        self.assertIn('notConfigured: "agentDescNotConfigured"', self.agents)
        self.assertIn('notConfigured: ["Not Configured", "Yapılandırılmadı"]', self.catalog)
        self.assertIn(
            'agentDescNotConfigured: ["Set an API key environment variable to enable this provider.", '
            '"Bu sağlayıcıyı etkinleştirmek için API anahtarı ortam değişkeni tanımlayın."]',
            self.catalog,
        )

    def test_health_bar_excludes_missing_agents_with_a_core_fallback(self):
        app = (ASSETS / "app.js").read_text(encoding="utf-8")
        health = app.split("function renderHealth()", 1)[1].split("async function refreshHealth()", 1)[0]
        self.assertIn('agents.filter(agent => agent.state !== "missing")', health)
        self.assertIn("installed.length ? installed : agents.filter(agent => starterAgents.includes(agent.id))", health)
        self.assertIn('starterAgents = ["claude", "codex", "agy"]', self.agents)
        self.assertIn("visible.map(agent => agentPill(agent, true))", health)

    def test_agents_view_separates_installed_and_optional_provider_cards(self):
        view = self.agents.split("function mountAgents", 1)[1]
        self.assertIn('t("optionalProviders")), optionalCards', view)
        self.assertIn("clock, quotaConflict, startHeading, cards, optional, quickChat", view)
        self.assertIn('const installed = providers.filter(agent => agent.state !== "missing");', view)
        self.assertIn("const primaryCards = primaryAgents.map(", view)
        self.assertIn("if (telegramConfigured === false) primaryCards.push(telegramShortcutCard())", view)
        self.assertIn("cards.replaceChildren(...primaryCards)", view)
        self.assertIn("...providers.filter(agent => !primaryAgents.includes(agent)).map(", view)
        self.assertIn("ollamaCard(ctx, ollamaInstall, ollamaInstalled)", view)
        self.assertIn(
            'optionalProviders: ["Optional agents and local models", "Diğer ajanlar ve yerel modeller"]',
            self.catalog,
        )

    def test_agy_signin_accepts_google_oauth_slash_codes(self):
        from oksoko.auth_flow import SIGN_IN, _INPUT_CODE

        self.assertEqual(SIGN_IN["agy"][0], ("agy", "login", "--no-browser"))
        self.assertIsNotNone(_INPUT_CODE.fullmatch("4/0AanRRrv-sample_code+123="))
        self.assertIsNone(_INPUT_CODE.fullmatch("4/0A bad code"))
        self.assertIsNone(_INPUT_CODE.fullmatch("4/0A\ninject"))
        code_input = next(line for line in self.agents.splitlines() if 'const code = h("input"' in line)
        self.assertNotIn("maxlength", code_input)
        self.assertIn('post(flowPath + "/code", {code: code.value.trim()})', self.agents)

    def test_issue18_signin_reverify_and_broker_pythonpath(self):
        self.assertIn('const reverify = status === "signInRequired" && oauthHosts[agent.kind] && agent.checkable ? verify : null;', self.agents)
        self.assertIn("action, reverify, configure, paused && toggle", self.agents)
        self.assertIn('h("div", {class: "row"}, !paused && toggle, revoke, deleteProfile)', self.agents)
        broker_src = (Path(__file__).resolve().parents[1] / "src" / "oksoko" / "auth_broker.py").read_text(encoding="utf-8")
        self.assertIn('package_root = str(Path(__file__).resolve().parent.parent)', broker_src)
        self.assertIn('env["PYTHONPATH"]', broker_src)
        onboarding_src = (Path(__file__).resolve().parents[1] / "src" / "oksoko" / "onboarding.py").read_text(encoding="utf-8")
        self.assertIn('if item.get("authenticated") is not True or item.get("installed") is False:', onboarding_src)
        self.assertIn('if check.authenticated is not True or check.installed is False:', onboarding_src)
