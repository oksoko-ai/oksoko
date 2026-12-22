"""Deterministic offline coverage for the Linux launcher and optional setup providers."""

from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
from urllib.request import url2pathname

from oksoko import cli, onboarding, setup_wizard, web

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "Install-Oksoko.sh"
UNINSTALLER = ROOT / "scripts/uninstall.sh"
UNIT = "oksoko-panel.service"


@unittest.skipUnless(os.name == "posix", "Linux installer fixtures require POSIX")
class LinuxInstallerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "home with spaces"
        self.bin = self.root / "fixture bin"
        self.home.mkdir()
        self.bin.mkdir()
        self.log = self.root / "commands.log"
        self.wrapper = self.home / ".local/bin/oksoko"
        self.unit = self.home / ".config/systemd/user" / UNIT
        self.desktop = self.home / ".local/share/applications/oksoko.desktop"
        self.env = {"HOME": str(self.home), "PATH": str(self.bin), "TMPDIR": str(self.root),
                    "OKSOKO_HOME": str(self.home / "state"), "FAKE_LOG": str(self.log)}
        for utility in ("bash", "dirname", "mkdir", "sed", "mktemp", "chmod", "mv", "rm"):
            (self.bin / utility).symlink_to(shutil.which(utility))
        self.fake(self.bin / "uname", "printf 'Linux\\n'")
        self.fake(self.bin / "systemctl", """
printf 'systemctl %s\\n' "$*" >> "$FAKE_LOG"
[ "${FAKE_NO_BUS:-}" = "" ]
""")
        for name in ("sudo", "apt", "apt-get", "dnf", "pacman", "zypper", "brew"):
            self.fake(self.bin / name, 'printf "Unexpected package command\\n" >> "$FAKE_LOG"; exit 1')

    def fake(self, path, script):
        path.write_text("#!/bin/sh\n" + script + "\n")
        path.chmod(0o755)

    def compatible_python(self, path):
        self.fake(path, f"""
case "${{4:-}}" in
    *'os.path.realpath(sys.executable)'*) printf '%s\\n' "$0"; exit 0 ;;
esac
if [ "${{7:-}}" = web ] && [ "${{8:-}}" = open ]; then
    printf 'oksoko web open\\n' >> "$FAKE_LOG"
    exit 0
fi
exec {shlex.quote(sys.executable)} "$@"
""")

    def run_script(self, script, *args, status=0, **env):
        result = subprocess.run([script, *args], cwd=self.root, env={**self.env, **env},
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15, shell=False)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result

    def test_missing_and_old_python_give_guidance_without_changes(self):
        self.assertTrue(LAUNCHER.stat().st_mode & stat.S_IXUSR)
        for diagnostic in ("No usable Python interpreter", "A Python interpreter reported a version below 3.11"):
            with self.subTest(diagnostic=diagnostic):
                result = self.run_script(LAUNCHER, status=1)
                for message in (diagnostic, "Python 3.11 or newer", "software center", "~/.local/bin", "no sudo"):
                    self.assertIn(message, result.stderr)
                self.assertFalse(self.log.exists())
                self.assertEqual(list(self.home.iterdir()), [])
            self.fake(self.bin / "python3", "exit 42")

    def test_double_click_installs_and_removes_the_service_and_launcher(self):
        self.fake(self.bin / "python3", "exit 42")
        self.compatible_python(self.bin / "python3.11")
        self.run_script(LAUNCHER)
        self.assertIn("python3.11", self.wrapper.read_text())
        service = self.unit.read_text()
        self.assertIn('ExecStart="%h/.local/bin/oksoko" web --port 8765\n', service)
        self.assertIn('Restart=on-failure\n', service)
        self.assertIn('WantedBy=default.target\n', service)
        self.assertIn(f'Environment="OKSOKO_HOME={self.env["OKSOKO_HOME"]}"', service)
        self.assertIn(r'Exec=/bin/sh -c "exec \\"\\$HOME/.local/bin/oksoko\\" web open"',
                      self.desktop.read_text().splitlines())
        commands = [
            "systemctl --user show-environment", "systemctl --user daemon-reload",
            f"systemctl --user enable {UNIT}", f"systemctl --user restart {UNIT}", "oksoko web open",
        ]
        self.assertEqual(self.log.read_text().splitlines(), commands)
        self.run_script(LAUNCHER)
        self.assertEqual(self.log.read_text().splitlines(), commands * 2)
        self.log.unlink()

        self.run_script(UNINSTALLER)
        self.assertEqual(self.log.read_text().splitlines(), [
            "systemctl --user show-environment", f"systemctl --user stop {UNIT}",
            f"systemctl --user --no-reload disable {UNIT}", "systemctl --user daemon-reload",
        ])
        for path in (self.wrapper, self.unit, self.desktop):
            self.assertFalse(path.exists())
        self.assertTrue(Path(self.env["OKSOKO_HOME"]).exists())
        self.run_script(UNINSTALLER)

    def test_home_python_and_desktop_entry_work_without_a_user_manager(self):
        self.wrapper.parent.mkdir(parents=True)
        self.compatible_python(self.wrapper.with_name("python3.13"))
        data_home = self.home / "custom data"
        env = {"XDG_DATA_HOME": str(data_home), "FAKE_NO_BUS": "1"}
        self.run_script(LAUNCHER, **env)
        desktop = data_home / "applications/oksoko.desktop"
        self.assertTrue(desktop.exists())
        self.assertFalse(self.unit.exists())
        self.assertEqual(self.log.read_text().splitlines(),
                         ["systemctl --user show-environment", "oksoko web open"])
        self.run_script(UNINSTALLER, **env)
        self.assertFalse(desktop.exists())

    def test_uninstall_removes_the_enablement_link_with_the_manager_offline(self):
        self.compatible_python(self.bin / "python3")
        self.run_script(LAUNCHER)
        link = self.unit.parent / "default.target.wants" / UNIT
        link.parent.mkdir()
        link.symlink_to(self.unit)
        self.run_script(UNINSTALLER, FAKE_NO_BUS="1")
        self.assertFalse(link.is_symlink())
        self.assertFalse(self.unit.exists())
        self.assertFalse(self.desktop.exists())


class LinuxWebOpenTests(unittest.TestCase):
    def setUp(self):
        self.engine = Mock(paths=SimpleNamespace(db_file=Path("/fixture/state.db"), state_dir=Path("/fixture/state")))
        self.enterContext(patch.object(sys, "platform", "linux"))
        self.enterContext(patch.object(cli, "is_managed_worker_readonly", return_value=False))
        self.enterContext(patch.object(cli, "has_managed_worker_marker", return_value=False))
        self.find = self.enterContext(patch.object(web, "find_executable_on_path", return_value="/fixture/systemctl"))
        self.systemctl = self.enterContext(patch.object(web.subprocess, "run", return_value=SimpleNamespace(returncode=0)))
        self.serve = self.enterContext(patch.object(web, "serve_panel", return_value=0))

    def test_starts_user_service_and_opens_private_launcher(self):
        pages = []

        def opener(uri):
            pages.append(Path(url2pathname(urlsplit(uri).path)).read_text())
            return True

        open_panel = partial(web.open_running_panel, opener=opener, launcher_seconds=0)
        with patch.object(web, "open_running_panel", open_panel), \
                patch.object(web, "_panel_answers", side_effect=[False, True, True]), \
                patch.object(web, "mint_running_panel_pair_code"), \
                patch.object(web, "_read_panel_access_key", return_value="a" * 64):
            self.assertEqual(cli.main(["web", "open"], engine=self.engine), 0)
            self.assertEqual(cli.main(["web", "open"], engine=self.engine), 0)
        self.systemctl.assert_called_once_with(
            ["/fixture/systemctl", "--user", "start", UNIT], shell=False, timeout=5,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.serve.assert_not_called()
        self.assertEqual(len(pages), 2)
        self.assertTrue(all("http://127.0.0.1:8765/#access=" + "a" * 64 in page for page in pages))

    def test_falls_back_for_missing_service_user_session_or_executable(self):
        self.systemctl.return_value = SimpleNamespace(returncode=1)
        with patch.object(web, "_panel_answers", return_value=False):
            self.assertEqual(cli.main(["web", "open"], engine=self.engine), 0)
            self.systemctl.assert_called_once()
            self.systemctl.reset_mock()
            self.serve.assert_called_once_with(self.engine, 8765, open_browser=True, remote_origin=None, pair=False)
            self.serve.reset_mock()

            self.find.return_value = None
            self.assertEqual(cli.main(["web", "open"], engine=self.engine), 0)
            self.systemctl.assert_not_called()
            self.serve.assert_called_once_with(self.engine, 8765, open_browser=True, remote_origin=None, pair=False)

    def test_custom_port_ignores_service_and_startup_timeout_falls_back(self):
        open_panel = partial(web.open_running_panel, wait_seconds=0)
        with patch.object(web, "open_running_panel", open_panel), \
                patch.object(web, "_panel_answers", return_value=False):
            self.assertEqual(cli.main(["web", "open", "--port", "9876"], engine=self.engine), 0)
            self.systemctl.assert_not_called()
            self.serve.assert_called_once_with(self.engine, 9876, open_browser=True, remote_origin=None, pair=False)
            self.serve.reset_mock()

            self.assertEqual(cli.main(["web", "open"], engine=self.engine), 0)
            self.systemctl.assert_called_once()
            self.serve.assert_called_once_with(self.engine, 8765, open_browser=True, remote_origin=None, pair=False)


class OptionalSetupProviderTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(sys, "platform", "linux"))
        self.enterContext(patch.object(onboarding, "Path", wraps=Path))
        onboarding.Path.home.return_value = folder
        paths = {name: f"/fixture/bin/{name}" for name in ("codex", "antigravity-ide", "opencode")}
        self.paths = paths
        self.enterContext(patch.object(onboarding, "find_executable_on_path", side_effect=paths.get))
        self.enterContext(patch.object(setup_wizard, "find_executable_on_path", side_effect=paths.get))
        self.enterContext(patch("oksoko.provider_install.shutil.which", side_effect={"npm": "/fixture/bin/npm"}.get))
        self.service = Mock()
        self.service.engine.registry.names.return_value = ["codex"]
        self.service.engine.registry.get_profile.return_value = SimpleNamespace(agent="codex")
        self.service.engine.store.list_projects.return_value = [
            SimpleNamespace(canonical_path=str(folder), allowed_providers=["codex"]),
        ]
        self.enterContext(patch.object(setup_wizard, "is_conversation_project", return_value=False))
        self.wizard = setup_wizard.SetupWizard(self.service)
        self.checks = [{"name": "codex", "agent": "codex", "admitted": True,
                        "installed": True, "authenticated": True, "reason": None}]

    def status(self):
        self.service.status.return_value = {
            "providers": self.checks,
            "optional_provider_discovery": onboarding.discover_optional_providers("codex"),
        }
        return self.wizard.status()

    def test_one_ready_provider_still_gets_every_optional_offer_and_can_skip(self):
        status = self.status()
        providers = {item["id"]: item for item in status["optional_providers"]}
        self.assertEqual(set(providers), {"claude", "codex", "agy", "opencode", "gemini", "qwen", "aider", "openrouter"})
        self.assertTrue(providers["codex"]["installed"])
        self.assertIs(providers["codex"]["authenticated"], True)
        self.assertTrue(providers["opencode"]["installed"])
        self.assertIsNone(providers["opencode"]["authenticated"])
        self.assertFalse(providers["claude"]["installed"])
        self.assertEqual(providers["claude"]["install_plan"]["method"], "manual")
        self.assertEqual(providers["gemini"]["install_plan"]["method"], "npm")
        self.assertEqual(providers["qwen"]["install_plan"]["method"], "npm")
        self.assertEqual(providers["aider"]["install_plan"]["method"], "manual")
        self.assertIsNone(providers["openrouter"]["install_plan"])
        self.assertTrue(status["ready"])
        self.assertEqual(status["pending"], [])
        self.assertIsNone(status["next_step"])
        # Skipping only closes the browser step. No activation or verification is needed.
        self.assertEqual(self.status(), status)
        self.service.verify.assert_not_called()

    def test_ide_only_yields_to_a_usable_cli_with_separate_account_status(self):
        agy = next(item for item in self.status()["optional_providers"] if item["id"] == "agy")
        self.assertTrue(agy["ide_only"])
        self.assertFalse(agy["installed"])
        self.assertIsNone(agy["authenticated"])
        self.assertEqual(agy["install_plan"]["method"], "manual")
        self.paths["agy"] = "/fixture/bin/agy"
        self.checks.append({"name": "agy-work", "agent": "agy", "installed": True, "authenticated": False})
        agy = next(item for item in self.status()["optional_providers"] if item["id"] == "agy")
        self.assertFalse(agy["ide_only"])
        self.assertTrue(agy["installed"])
        self.assertIs(agy["authenticated"], False)
