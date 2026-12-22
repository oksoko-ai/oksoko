"""Offline tests for panel account creation, Windows status-line guidance, and probe-fault recovery."""

from __future__ import annotations

import contextlib
import io
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse
from urllib.request import url2pathname

from oksoko import cli, web, windows_install, windows_services
from oksoko.models import Availability, QuotaSnapshot
from oksoko.provider_install import (
    INSTALL_PAGES, ProviderInstallError, ProviderInstaller, install_plan, winget_argv,
)
from oksoko.quota import merge_quota_observation
from oksoko.work_folders import WorkFolders

NOW = datetime(2026, 12, 8, 6, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src" / "oksoko" / "ui" / "static" / "js"


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class TestProbeFaultRecovery(unittest.TestCase):
    def fault(self) -> QuotaSnapshot:
        return QuotaSnapshot("claude", Availability.OFFLINE, observed_at=_iso(NOW - timedelta(minutes=5)),
                             source="adapter_fault_isolated", confidence="high",
                             error_message="Adapter quota probe error (isolated): settings override")

    def test_working_probe_replaces_fault_even_with_older_passive_reading(self) -> None:
        probed = QuotaSnapshot("claude", Availability.UNKNOWN, observed_at=_iso(NOW - timedelta(hours=1)),
                               source="claude_statusline:missing")
        merged = merge_quota_observation(self.fault(), probed, NOW)
        self.assertEqual(merged.availability, Availability.UNKNOWN)
        self.assertEqual(merged.source, "claude_statusline:missing")

    def test_new_fault_still_replaces_old_fault(self) -> None:
        newer = QuotaSnapshot("claude", Availability.OFFLINE, observed_at=_iso(NOW),
                              source="adapter_fault_isolated", confidence="high")
        self.assertEqual(merge_quota_observation(self.fault(), newer, NOW).observed_at, _iso(NOW))


class TestDoctorStatuslineGuidance(unittest.TestCase):
    def doctor_output(self, supported: bool) -> str:
        data = {
            "paths": {"db_file": "state.db"},
            "policy": {"routing_policy": "MAX_QUOTA", "allow_paid_api_fallback": False},
            "adapters": [{"provider": "claude", "installed": True, "authenticated": True, "auth_method": "claude.ai",
                          "notes": "", "version": "1", "managed_execution_block": None}],
            "claude_statusline": ({"default": {"statusLine": {"type": "command",
                                                               "command": "/x/oksoko claude-statusline --profile default"}}}
                                  if supported else {}),
        }
        out = io.StringIO()
        with patch.object(cli, "statusline_supported", return_value=supported), contextlib.redirect_stdout(out):
            cli._print_doctor(data)
        return out.getvalue()

    def test_windows_doctor_warns_instead_of_offering_snippet(self) -> None:
        text = self.doctor_output(False)
        self.assertNotIn("statusLine\"", text)
        self.assertIn("unsupported on Windows", text)

    def test_posix_doctor_keeps_snippet(self) -> None:
        text = self.doctor_output(True)
        self.assertIn("claude-statusline --profile default", text)
        self.assertNotIn("unsupported on Windows", text)


class TestMissingProjectRoot(unittest.TestCase):
    def test_missing_root_is_named(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "absent"
            with patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(root)}):
                listing = WorkFolders([], ()).list("")
        self.assertEqual(listing["folders"], [])
        self.assertEqual(listing["missing_root"], str(root))

    @unittest.skipIf(os.name == "nt", "Windows refuses temporary roots with inherited ACLs")
    def test_existing_root_has_no_missing_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "project").mkdir()
            with patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": tmp}):
                listing = WorkFolders([], ()).list("")
        self.assertNotIn("missing_root", listing)
        self.assertEqual([item["name"] for item in listing["folders"]], ["project"])


class TestProviderInstaller(unittest.TestCase):
    def setUp(self) -> None:
        self.calls: list[list[str]] = []
        self.release = threading.Event()
        self.result = subprocess.CompletedProcess([], 0, "Successfully installed", "")

    def runner(self, argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        self.release.wait(5)
        return self.result

    def installer(self, **kwargs) -> ProviderInstaller:
        return ProviderInstaller(runner=self.runner, winget=r"C:\WinGet\winget.exe", platform="win32", **kwargs)

    def wait_done(self, installer: ProviderInstaller, provider: str) -> dict:
        deadline = time.monotonic() + 5
        while (status := installer.status(provider))["state"] == "running" and time.monotonic() < deadline:
            time.sleep(0.01)
        return status

    def test_plan_names_official_package_and_falls_back_to_the_install_page(self) -> None:
        plan = install_plan("agy", platform="win32", winget_available=True)
        self.assertEqual((plan["method"], plan["package"], plan["publisher"]), ("winget", "Google.AntigravityCLI", "Google"))
        self.assertIn("--scope user", plan["command"])
        for platform, winget in (("darwin", False), ("linux", False), ("win32", False)):
            with self.subTest(platform=platform):
                manual = install_plan("codex", platform=platform, winget_available=winget, brew_available=False)
                self.assertEqual(manual, {"provider": "codex", "method": "manual", "url": INSTALL_PAGES["codex"]})
        with self.assertRaises(ProviderInstallError):
            install_plan("../../evil", platform="win32", winget_available=True)

    def test_install_requires_confirmation_and_runs_fixed_argv(self) -> None:
        installer = self.installer()
        with self.assertRaises(ProviderInstallError) as refused:
            installer.start("claude", confirmed=False)
        self.assertEqual(refused.exception.status, 400)
        self.assertEqual(self.calls, [])
        with patch("oksoko.provider_install._verify_provider_cli", return_value=True) as verify:
            self.assertEqual(installer.start("claude", confirmed=True)["state"], "running")
            self.release.set()
            status = self.wait_done(installer, "claude")
        verify.assert_called_once_with("claude")
        self.assertEqual((status["state"], status["exit_code"]), ("succeeded", 0))
        self.assertEqual(self.calls, [winget_argv("claude", r"C:\WinGet\winget.exe")])
        self.assertEqual(self.calls[0][1:5], ["install", "--id", "Anthropic.ClaudeCode", "--exact"])

    def test_one_install_at_a_time_and_failures_are_reported(self) -> None:
        installer = self.installer()
        installer.start("codex", confirmed=True)
        with self.assertRaises(ProviderInstallError) as busy:
            installer.start("agy", confirmed=True)
        self.assertEqual(busy.exception.status, 409)
        self.result = subprocess.CompletedProcess([], 1, "", "No applicable installer")
        self.release.set()
        status = self.wait_done(installer, "codex")
        self.assertEqual((status["state"], status["exit_code"]), ("failed", 1))
        self.assertIn("No applicable installer", status["output"])

    def test_manual_hosts_refuse_to_install(self) -> None:
        installer = ProviderInstaller(runner=self.runner, platform="linux")
        with self.assertRaises(ProviderInstallError) as manual:
            installer.start("claude", confirmed=True)
        self.assertEqual(manual.exception.status, 409)
        self.assertEqual(self.calls, [])


class TestOpenRunningPanel(unittest.TestCase):
    def test_returns_false_without_panel_or_starter(self) -> None:
        with patch.object(web, "_panel_answers", return_value=False):
            self.assertFalse(web.open_running_panel(8765, opener=self.fail))

    def test_starts_panel_then_opens_private_launcher(self) -> None:
        started, opened = [], []
        state = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "state"

        def opener(uri: str) -> bool:
            opened.append(Path(url2pathname(urlparse(uri).path)).read_text(encoding="utf-8"))
            return True

        with patch.object(web, "_panel_answers", side_effect=[False, False, True]), \
                patch.object(web, "mint_running_panel_pair_code", return_value={"code": "X"}), \
                patch.object(web, "_read_panel_access_key", return_value="k" * 64), \
                patch.object(web.time, "sleep"):
            self.assertTrue(web.open_running_panel(8765, start_panel=lambda: started.append(True),
                                                   opener=opener, launcher_seconds=0, state_dir=state))
        self.assertEqual(started, [True])
        self.assertIn("http://127.0.0.1:8765/#access=" + "k" * 64, opened[0])

    def test_running_panel_without_private_key_opens_plain_address_and_never_starts_another(self) -> None:
        opened, stderr = [], io.StringIO()
        with patch.object(web, "_panel_answers", return_value=True), contextlib.redirect_stderr(stderr), \
                patch.object(web, "mint_running_panel_pair_code", side_effect=ValueError("no private key")):
            self.assertTrue(web.open_running_panel(8765, start_panel=self.fail,
                                                   opener=lambda uri: opened.append(uri) or True))
        self.assertEqual(opened, ["http://127.0.0.1:8765/"])
        self.assertIn("without automatic sign-in. no private key", stderr.getvalue())


@unittest.skipUnless(os.name == "nt", "Requires native Windows ACLs")
class TestWindowsPanelKey(unittest.TestCase):
    GUESTS = "*S-1-5-32-546:(OI)(CI)M"  # A well-known group that never owns private state.

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.shared = self.root / "shared-temp"
        self.shared.mkdir()
        subprocess.run(["icacls", str(self.shared), "/grant", self.GUESTS], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.enterContext(patch.object(web.tempfile, "gettempdir", return_value=str(self.shared)))
        self.state = self.root / "home" / "state"

    def test_key_is_private_when_temp_grants_access_to_others(self) -> None:
        with web._panel_temp_directory(self.state) as directory:
            self.assertEqual(Path(directory).parent, self.state / "panel")
            key = Path(directory) / "access-key"
            with open(key, "x", encoding="ascii", opener=web._private_file) as stream:
                stream.write("a" * 64 + "\n")
            self.assertEqual(web._read_panel_access_key(web._panel_key_roots(self.state)), "a" * 64)
        self.assertFalse(Path(directory).exists())

    def test_key_file_is_refused_below_a_shared_directory(self) -> None:
        with self.assertRaisesRegex(ValueError, "S-1-5-32-546"):
            open(self.shared / "access-key", "x", encoding="ascii", opener=web._private_file)
        with self.assertRaisesRegex(ValueError, "S-1-5-32-546"):
            web._panel_temp_directory(self.shared / "state")

    def test_reader_names_the_skipped_file_and_reason_without_the_key(self) -> None:
        key = self.shared / "oksoko-web-old" / "access-key"
        key.parent.mkdir()
        key.write_text("b" * 64 + "\n", encoding="ascii")
        with self.assertRaisesRegex(ValueError, "No private access-key file was found") as refused:
            web._read_panel_access_key(web._panel_key_roots(self.state))
        message = str(refused.exception)
        self.assertIn(f"{key}: Windows path grants access to an unverified principal: S-1-5-32-546", message)
        self.assertNotIn("b" * 64, message)

    def test_missing_key_has_no_skip_details(self) -> None:
        with self.assertRaises(ValueError) as missing:
            web._read_panel_access_key(web._panel_key_roots(self.state))
        self.assertEqual(str(missing.exception), "No private access-key file was found for the running Oksoko panel")


class TestPanelOnlyService(unittest.TestCase):
    def test_installer_panel_action_registers_only_the_panel_task(self) -> None:
        helper = (ROOT / "scripts" / "windows-python.ps1").read_text(encoding="utf-8")
        install = (ROOT / "scripts" / "install.ps1").read_text(encoding="utf-8")
        self.assertIn("'none', 'install', 'panel', 'remove'", helper)
        self.assertIn("[switch]$OpenPanel", install)
        self.assertIn("elseif ($OpenPanel) { 'panel' }", install)
        entry = re.search(r"(?ms)^    \$entry = @'\n(.*?)^'@$", helper)[1]
        for action, expected in (("panel", ("panel",)), ("install", ("panel", "bot"))):
            with self.subTest(action=action), \
                    patch.object(sys, "argv", ["-c", str(ROOT / "src"), "install", action]), \
                    patch.object(sys, "path", sys.path.copy()), \
                    patch.object(windows_install, "run"), \
                    patch.object(windows_services, "install_source_services") as services:
                exec(compile(entry, "windows-python.ps1 embedded Python", "exec"), {})
                services.assert_called_once_with(Path(ROOT / "src"), expected)

    def test_double_click_installer_uses_the_user_scoped_script(self) -> None:
        launcher = (ROOT / "Install-Oksoko.cmd").read_bytes()
        self.assertIn(b"\r\n", launcher)
        self.assertIn(b'scripts\\install.ps1" -InstallPython -OpenPanel', launcher)
        self.assertNotRegex(launcher.decode("ascii"), r"(?i)RunAs|--scope\s+machine|Invoke-Expression")


class TestPanelCopy(unittest.TestCase):
    def test_add_account_and_missing_root_copy_exists(self) -> None:
        agents = (STATIC / "views" / "agents.js").read_text(encoding="utf-8")
        self.assertIn('primary(t("addAccount"), () => addAccountDialog(ctx))', agents)
        self.assertIn('"/api/agents/profiles/create-clean"', agents)
        copy = (STATIC / "i18n.js").read_text(encoding="utf-8")
        self.assertIn("installCli(ctx, agent)", agents)
        for key in ("addAccount:", "addAccountHint:", "missingProjectRoot:", "installConfirm:", "install_failed:",
                    "notAllowed:", "agentDescNotAllowed:", "allowRouting:"):
            self.assertIn(key, copy)

    def test_verified_profile_outside_routing_is_not_called_a_settings_conflict(self) -> None:
        agents = (STATIC / "views" / "agents.js").read_text(encoding="utf-8")
        self.assertIn('if (agent.reason === "settings_override") return ["conflict", "warn"]', agents)
        self.assertRegex(agents, r'agent\.admitted && !agent\.reason\)\) \{\s+return \["notAllowed", "info"\]')
        self.assertIn('copper(t("allowRouting", {name: agentLabel(agent)})', agents)
        self.assertIn('reviewRouting(ctx, plan)', agents)

    def test_card_refresh_also_reads_quota(self) -> None:
        agents = (STATIC / "views" / "agents.js").read_text(encoding="utf-8")
        self.assertIn('await post("/api/onboarding/verify", {providers: [agent.id], refresh_quota: true, ...scope})', agents)

    def test_plan_approval_says_it_is_still_working(self) -> None:
        projects = (STATIC / "views" / "projects.js").read_text(encoding="utf-8")
        self.assertIn('t("planApplying")', projects)
        self.assertIn("waiting.hidden = false;", projects)
        self.assertIn("planApplying:", (STATIC / "i18n.js").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
