"""Deterministic offline tests for the macOS installer and in-panel CLI setup."""

from __future__ import annotations

import os
import plistlib
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from urllib.parse import urlsplit
from urllib.request import url2pathname

from oksoko import cli, provider_install, web
from oksoko.provider_install import (
    INSTALL_PAGES, INSTALL_TIMEOUT_SECONDS, ProviderInstallError, ProviderInstaller, install_plan,
)

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "Install-Oksoko.command"


class HomebrewInstallTests(unittest.TestCase):
    def test_plans_pin_casks_and_keep_antigravity_manual(self):
        with patch.object(provider_install.shutil, "which", return_value="/opt/homebrew/bin/brew") as which:
            for provider, package, publisher in (
                ("claude", "claude-code", "Anthropic PBC"), ("codex", "codex", "OpenAI, Inc."),
            ):
                with self.subTest(provider=provider):
                    self.assertEqual(install_plan(provider, platform="darwin"), {
                        "provider": provider, "method": "homebrew", "package": package, "publisher": publisher,
                        "command": f"brew install --cask {package}", "url": INSTALL_PAGES[provider],
                    })
            self.assertEqual(which.call_args_list, [call("brew"), call("brew")])
            self.assertEqual(install_plan("agy", platform="darwin"), {
                "provider": "agy", "method": "manual",
                "url": "https://antigravity.google/download#antigravity-cli",
            })
            runner = Mock()
            with self.assertRaisesRegex(ProviderInstallError, "error.install_manual"):
                ProviderInstaller(platform="darwin", runner=runner).start("agy", confirmed=True)
            runner.assert_not_called()

    def test_checks_standard_prefixes_then_falls_back_to_official_pages(self):
        for directory in ("/opt/homebrew/bin", "/usr/local/bin"):
            with self.subTest(directory=directory), patch.object(
                provider_install.shutil, "which", side_effect=[None, f"{directory}/brew"],
            ) as which:
                self.assertEqual(install_plan("claude", platform="darwin")["method"], "homebrew")
                self.assertEqual(which.call_args_list, [call("brew"), call(
                    "brew", path=os.pathsep.join(("/opt/homebrew/bin", "/usr/local/bin")),
                )])
        with patch.object(provider_install.shutil, "which", return_value=None):
            for host in ("darwin", "linux"):
                for provider, url in INSTALL_PAGES.items():
                    with self.subTest(host=host, provider=provider):
                        self.assertEqual(install_plan(provider, platform=host),
                                         {"provider": provider, "method": "manual", "url": url})
                        with self.assertRaisesRegex(ProviderInstallError, "error.install_manual"):
                            ProviderInstaller(platform=host).start(provider, confirmed=True)

    def test_confirmation_serializes_installs_and_redacts_before_truncation(self):
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        calls = []
        secret = "sensitivevalue" * 160

        def run(argv, timeout):
            calls.append((argv, timeout))
            started.set()
            release.wait(5)
            return subprocess.CompletedProcess(argv, 1, f"token={secret}\n", "x" * 1920 + "\nFailure")

        installer = ProviderInstaller(platform="darwin", brew="/Homebrew Path/brew", runner=run)
        for invalid in (False, 1, "true"):
            with self.subTest(confirmed=invalid), self.assertRaisesRegex(ProviderInstallError, "error.install_confirm"):
                installer.start("claude", confirmed=invalid)
        self.assertEqual(calls, [])
        real_thread = threading.Thread
        workers = []

        def worker_thread(**kwargs):
            worker = real_thread(**kwargs)
            workers.append(worker)
            return worker

        with patch.object(provider_install.threading, "Thread", side_effect=worker_thread):
            installer.start("claude", confirmed=True)
            try:
                self.assertTrue(started.wait(5))
                with self.assertRaisesRegex(ProviderInstallError, "error.install_busy"):
                    installer.start("codex", confirmed=True)
                self.assertEqual(len(workers), 1)
                self.assertEqual(calls, [
                    (["/Homebrew Path/brew", "install", "--cask", "claude-code"], INSTALL_TIMEOUT_SECONDS),
                ])
            finally:
                release.set()
                workers[0].join(5)
            installer.start("codex", confirmed=True)
            workers[1].join(5)
            self.assertEqual(calls[-1][0], ["/Homebrew Path/brew", "install", "--cask", "codex"])
        status = installer.status("claude")
        self.assertEqual((status["state"], status["exit_code"]), ("failed", 1))
        self.assertIn("[REDACTED", status["output"])
        self.assertNotIn("sensitivevalue", status["output"])
        self.assertLessEqual(len(status["output"]), 2000)

    def test_subprocess_disables_shell_and_bounds_capture(self):
        argv = [sys.executable, "-I", "-B", "-c", "print('x' * 70000)"]
        with patch.object(provider_install.subprocess, "Popen", wraps=subprocess.Popen) as popen:
            result = provider_install._run(argv, timeout=5)
        self.assertEqual(popen.call_args.args, (argv,))
        self.assertIs(popen.call_args.kwargs["shell"], False)
        self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(result.returncode, 0)
        self.assertIn("capture limit", result.stdout)
        self.assertNotIn("xxxxxxxx", result.stdout)

    def test_subprocess_timeout_reaps_the_installer(self):
        argv = [sys.executable, "-I", "-B", "-c", "import time; time.sleep(10)"]
        processes = []

        def popen(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            return process

        real_popen = subprocess.Popen
        with patch.object(provider_install.subprocess, "Popen", side_effect=popen):
            with self.assertRaises(subprocess.TimeoutExpired):
                provider_install._run(argv, timeout=0.1)
        self.assertIsNotNone(processes[0].poll())
        self.assertTrue(processes[0].stdout.closed)


@unittest.skipUnless(os.name == "posix", "macOS shell installer requires POSIX")
class MacOSLauncherTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "home & 'user'"
        self.bin = self.root / "fake bin"
        self.home.mkdir()
        self.bin.mkdir()
        self.log = self.root / "launchctl log"
        self.plist = self.home / "Library/LaunchAgents/io.oksoko.panel.plist"
        self.wrapper = self.home / ".local/bin/oksoko"
        self.env = {
            "HOME": str(self.home), "TMPDIR": str(self.root), "PATH": str(self.bin),
            "OKSOKO_HOME": str(self.home / "state"), "FAKE_LOG": str(self.log),
        }
        for utility in ("bash", "dirname", "mkdir", "sed", "mktemp", "chmod", "mv", "rm"):
            (self.bin / utility).symlink_to(shutil.which(utility))
        self.fake("uname", "printf 'Darwin\\n'")
        self.fake("id", "printf '501\\n'")
        self.fake("python3", "exit 42")
        self.fake("python3.12", f"""
case "${{4:-}}" in
    *'os.path.realpath(sys.executable)'*) printf '%s\\n' "$0"; exit 0 ;;
esac
if [ "${{7:-}}" = web ] && [ "${{8:-}}" = open ]; then
    printf 'oksoko web open\\n' >> "$FAKE_LOG"
    exit 0
fi
exec {shlex.quote(sys.executable)} "$@"
""")
        self.fake("launchctl", """
printf '%s\\n' "$*" >> "$FAKE_LOG"
case "$1" in
    bootstrap|bootout) [ "${FAKE_LEGACY:-}" = "" ] ;;
    load|unload) exit 0 ;;
    *) exit 1 ;;
esac
""")

    def fake(self, name, source):
        executable = self.bin / name
        executable.write_text("#!/bin/sh\n" + source + "\n", encoding="utf-8")
        executable.chmod(0o755)

    def run_script(self, *argv, **env):
        result = subprocess.run(argv, env={**self.env, **env}, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def test_clean_reinstall_and_web_open_preserve_home(self):
        self.run_script(str(LAUNCHER))
        original = self.env.pop("OKSOKO_HOME")
        self.run_script(str(LAUNCHER))
        env = plistlib.loads(self.plist.read_bytes())["EnvironmentVariables"]
        self.assertEqual(env["OKSOKO_HOME"], original)
        self.assertFalse((self.home / ".local/state/oksoko").exists())
        override = str(self.home / "new home")
        with patch.object(sys, "platform", "darwin"), patch.dict(os.environ, self.env, clear=True), patch.object(
            web, "open_running_panel", return_value=True,
        ) as opened:
            self.assertEqual(web.pinned_panel_state_env(8765), {"OKSOKO_HOME": original})
            self.assertEqual(web.pinned_panel_state_env(8766), {})
            for home in (original, override):
                if home == override:
                    os.environ["OKSOKO_HOME"] = override
                self.assertEqual(cli.main(["web", "open"]), 0)
                self.assertEqual(opened.call_args.kwargs["state_dir"], Path(home) / "state")
        self.run_script(str(LAUNCHER), OKSOKO_HOME=override)
        self.assertEqual(plistlib.loads(self.plist.read_bytes())["EnvironmentVariables"]["OKSOKO_HOME"], override)

    def test_clean_reinstall_preserves_xdg_and_partial_override(self):
        self.env.pop("OKSOKO_HOME")
        state = {key: str(self.home / key) for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")}
        self.run_script(str(LAUNCHER), **state)
        for overrides in ({}, {"XDG_STATE_HOME": str(self.home / "changed")}):
            self.run_script(str(LAUNCHER), **overrides)
            env = plistlib.loads(self.plist.read_bytes())["EnvironmentVariables"]
            self.assertEqual({key: env[key] for key in state}, state | overrides)
            self.assertFalse((self.home / ".local/state/oksoko").exists())

    def test_unsafe_launch_agent_refused_before_writes(self):
        self.plist.parent.mkdir(parents=True)
        self.wrapper.parent.mkdir(parents=True)
        original = b"#!/bin/sh\n# OKSOKO-MANAGED-WRAPPER\n# original\n"
        self.wrapper.write_bytes(original)
        valid = {"Label": "io.oksoko.panel", "EnvironmentVariables": {"OKSOKO_HOME": "/valid"}}
        target = self.root / "other.plist"
        target.write_bytes(plistlib.dumps(valid))
        for settings in (b"invalid", [], {}, {"Label": "other"}, valid | {"EnvironmentVariables": []},
                         valid | {"EnvironmentVariables": {"OKSOKO_HOME": 5}},
                         valid | {"EnvironmentVariables": {"OKSOKO_HOME": "relative"}}, None):
            with self.subTest(settings=settings):
                if settings is None:
                    self.plist.symlink_to(target)
                else:
                    self.plist.write_bytes(settings if isinstance(settings, bytes) else plistlib.dumps(settings))
                before = self.plist.read_bytes()
                result = subprocess.run([str(ROOT / "scripts/install.sh"), "--macos-panel"], env=self.env,
                                        capture_output=True, text=True, timeout=15)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Oksoko install refused", result.stderr)
                self.assertEqual(self.wrapper.read_bytes(), original)
                self.assertEqual(self.plist.read_bytes(), before)
                self.assertEqual(self.plist.is_symlink(), settings is None)
                self.assertFalse(Path(self.env["OKSOKO_HOME"]).exists())
                self.assertFalse(self.log.exists())
                with patch.object(sys, "platform", "darwin"), patch.dict(os.environ, self.env, clear=True):
                    self.assertEqual(web.pinned_panel_state_env(8765), {})
                self.plist.unlink()

    def test_double_click_install_reinstall_and_uninstall(self):
        self.assertTrue(LAUNCHER.stat().st_mode & stat.S_IXUSR)
        self.run_script(str(LAUNCHER))
        self.assertIn("# OKSOKO-MANAGED-WRAPPER", self.wrapper.read_text())
        with self.plist.open("rb") as file:
            settings = plistlib.load(file)
        self.assertEqual(settings["Label"], "io.oksoko.panel")
        self.assertEqual(settings["ProgramArguments"], [str(self.wrapper), "web", "--port", "8765"])
        self.assertIs(settings["RunAtLoad"], True)
        self.assertIs(settings["KeepAlive"], True)
        self.assertIn("/opt/homebrew/bin", settings["EnvironmentVariables"]["PATH"].split(":"))
        self.assertEqual(self.log.read_text().splitlines(),
                         ["bootout gui/501/io.oksoko.panel", f"bootstrap gui/501 {self.plist}", "oksoko web open"])

        self.log.unlink()
        self.run_script(str(LAUNCHER), FAKE_LEGACY="1")
        self.assertEqual(self.log.read_text().splitlines(), [
            "bootout gui/501/io.oksoko.panel", f"unload {self.plist}",
            f"bootstrap gui/501 {self.plist}", f"load {self.plist}", "oksoko web open",
        ])

        self.log.unlink()
        self.run_script(str(ROOT / "scripts/uninstall.sh"), FAKE_LEGACY="1")
        self.assertEqual(self.log.read_text().splitlines(),
                         ["bootout gui/501/io.oksoko.panel", f"unload {self.plist}"])
        self.assertFalse(self.plist.exists())
        self.assertFalse(self.wrapper.exists())
        self.assertTrue(Path(self.env["OKSOKO_HOME"]).exists())
        self.run_script(str(ROOT / "scripts/uninstall.sh"))

    def test_missing_python_offers_homebrew_and_pauses_when_declined(self):
        checkout = self.root / "checkout"
        scripts = checkout / "scripts"
        scripts.mkdir(parents=True)
        (checkout / "src").symlink_to(ROOT / "src", target_is_directory=True)
        launcher = checkout / LAUNCHER.name
        shutil.copy2(LAUNCHER, launcher)
        # Remap system search paths so installed host interpreters cannot satisfy this fixture.
        install = (ROOT / "scripts/install.sh").read_text()
        for host_dir in ("/opt/homebrew", "/usr/local", "/Library/Frameworks"):
            install = install.replace(host_dir, f"{self.root}/host{host_dir}")
        installer = scripts / "install.sh"
        installer.write_text(install)
        installer.chmod(0o755)
        prefix = self.root / "python-keg"
        (prefix / "bin").mkdir(parents=True)
        (self.bin / "python3.12").rename(prefix / "bin/python3.12")
        self.fake("brew", f"""
printf 'brew %s\\n' "$*" >> "$FAKE_LOG"
case "$*" in
    "install python@3.12") exit 0 ;;
    "--prefix python@3.12") printf '%s\\n' {shlex.quote(str(prefix))} ;;
    *) exit 1 ;;
esac
""")
        declined = subprocess.run([str(launcher)], env=self.env, input="n\n\n",
                                  text=True, capture_output=True, timeout=10)
        self.assertEqual(declined.returncode, 1)
        self.assertIn("Install Python 3.12 with Homebrew?", declined.stdout)
        self.assertIn("press Return", declined.stdout)
        self.assertIn("https://www.python.org/downloads/macos/", declined.stderr)
        self.assertFalse(self.log.exists())
        self.assertFalse(self.wrapper.exists())

        accepted = subprocess.run([str(launcher)], env=self.env, input="yes\n",
                                  text=True, capture_output=True, timeout=15)
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)
        self.assertEqual(self.log.read_text().splitlines()[:2],
                         ["brew install python@3.12", "brew --prefix python@3.12"])
        self.assertIn(str(prefix / "bin/python3.12"), self.wrapper.read_text())


@unittest.skipUnless(os.name == "posix", "launchctl starter uses the POSIX user ID")
class MacOSWebOpenTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.plist = self.home / "Library/LaunchAgents/io.oksoko.panel.plist"
        self.plist.parent.mkdir(parents=True)
        self.plist.touch()
        self.engine = Mock(paths=SimpleNamespace(db_file=self.home / "state.db", state_dir=self.home / "state"))
        self.enterContext(patch.object(sys, "platform", "darwin"))
        self.enterContext(patch.object(web.Path, "home", return_value=self.home))
        self.enterContext(patch.object(web.os, "getuid", return_value=501))
        self.enterContext(patch.object(cli, "is_managed_worker_readonly", return_value=False))
        self.enterContext(patch.object(cli, "has_managed_worker_marker", return_value=False))

    def test_cli_kickstarts_then_opens_private_signed_in_launcher(self):
        pages = []

        def opener(uri):
            pages.append(Path(url2pathname(urlsplit(uri).path)).read_text())
            return True

        open_panel = partial(web.open_running_panel, opener=opener, launcher_seconds=0)
        with patch.object(web, "open_running_panel", open_panel), \
                patch.object(web, "_panel_answers", side_effect=[False, True]), \
                patch.object(web, "mint_running_panel_pair_code"), \
                patch.object(web, "_read_panel_access_key", return_value="a" * 64), \
                patch.object(web.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as launchctl:
            self.assertEqual(cli.main(["web", "open"], engine=self.engine), 0)
        launchctl.assert_called_once_with(
            ["/bin/launchctl", "kickstart", "gui/501/io.oksoko.panel"], shell=False, timeout=5,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.assertIn("http://127.0.0.1:8765/#access=" + "a" * 64, pages[0])

    def test_unloaded_agent_bootstraps_and_can_use_legacy_load(self):
        starter = web.macos_panel_starter(8765)
        with patch.object(web.subprocess, "run", side_effect=[
            SimpleNamespace(returncode=1), SimpleNamespace(returncode=1), SimpleNamespace(returncode=0),
        ]) as launchctl:
            self.assertTrue(starter())
        self.assertEqual([c.args[0] for c in launchctl.call_args_list], [
            ["/bin/launchctl", "kickstart", "gui/501/io.oksoko.panel"],
            ["/bin/launchctl", "bootstrap", "gui/501", str(self.plist)],
            ["/bin/launchctl", "load", str(self.plist)],
        ])

    def test_failed_or_absent_service_and_custom_ports_use_foreground(self):
        with patch.object(web, "_panel_answers", return_value=False), \
                patch.object(web.subprocess, "run", return_value=SimpleNamespace(returncode=1)) as launchctl, \
                patch.object(web, "serve_panel", return_value=0) as serve:
            self.assertEqual(cli.main(["web", "open"], engine=self.engine), 0)
            self.assertEqual(launchctl.call_count, 3)
            serve.assert_called_once_with(self.engine, 8765, open_browser=True, remote_origin=None, pair=False)

            launchctl.reset_mock()
            serve.reset_mock()
            self.assertEqual(cli.main(["web", "open", "--port", "9876"], engine=self.engine), 0)
            launchctl.assert_not_called()
            serve.assert_called_once_with(self.engine, 9876, open_browser=True, remote_origin=None, pair=False)

            self.plist.unlink()
            serve.reset_mock()
            self.assertEqual(cli.main(["web", "open"], engine=self.engine), 0)
            launchctl.assert_not_called()
            serve.assert_called_once_with(self.engine, 8765, open_browser=True, remote_origin=None, pair=False)

    def test_startup_timeout_falls_back_and_runtime_dir_is_shared(self):
        open_panel = partial(web.open_running_panel, wait_seconds=0)
        with patch.object(web, "open_running_panel", open_panel), \
                patch.object(web, "_panel_answers", return_value=False), \
                patch.object(web.subprocess, "run", return_value=SimpleNamespace(returncode=0)), \
                patch.object(web, "serve_panel", return_value=0) as serve:
            self.assertEqual(cli.main(["web", "open"], engine=self.engine), 0)
        serve.assert_called_once_with(self.engine, 8765, open_browser=True, remote_origin=None, pair=False)
        macos_runtime = self.home / "Library/Caches/io.oksoko.panel"
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.home / "xdg")}, clear=True):
            self.assertIn(macos_runtime, web._panel_key_roots())
        with patch.dict(os.environ, clear=True):
            self.assertEqual(web._panel_runtime_parent(), macos_runtime)
