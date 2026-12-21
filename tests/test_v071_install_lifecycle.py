"""Run the Linux installer in a private home with a stub user service manager."""

import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from oksoko.web import _panel_answers


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux installer")
class PanelLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())) / "user's home"
        self.home.mkdir()
        manager = self.home / "systemctl"
        manager.write_text(
            '#!/bin/sh\necho "$@" >> "$HOME/calls"\n'
            'if [ "$2" = show ] && [ -f "$HOME/fragment" ]; then cat "$HOME/fragment"; fi\n'
        )
        manager.chmod(0o700)
        self.environment = dict(PATH=f"{self.home}:{Path(sys.executable).parent}:/usr/bin:/bin",
                                HOME=str(self.home), TMPDIR=str(self.home), BROWSER="/bin/true")

    def install(self, **overrides):
        installer = Path(__file__).resolve().parents[1] / "scripts/install.sh"
        return subprocess.run(["bash", str(installer), "--linux-panel"],
                              env=self.environment | overrides, cwd=self.home,
                              capture_output=True, text=True, timeout=45)

    def assert_installed(self, **overrides):
        result = self.install(**overrides)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_reinstall_preserves_legacy_unit_binding(self):
        state = self.home / "Oksoko's state"
        unit = self.home / ".config/systemd/user/oksoko-panel.service"
        self.assert_installed(OKSOKO_HOME=str(state))
        original = unit.read_bytes()
        self.assertIn(f'Environment="OKSOKO_HOME={state}"\n'.encode(), original)
        unrelated = unit.with_name("other.service")
        unrelated.write_text("Foreign unit\n")
        for _ in range(2):
            self.assert_installed()
            self.assertEqual(unit.read_bytes(), original)
            self.assertEqual(unrelated.read_text(), "Foreign unit\n")
            self.assertFalse((self.home / ".local/state/oksoko").exists())
        replacement = self.home / "new state"
        self.assert_installed(OKSOKO_HOME=str(replacement))
        self.assertIn(f'Environment="OKSOKO_HOME={replacement}"', unit.read_text())
        self.assertTrue((replacement / "state").is_dir())

    def test_reinstall_keeps_custom_xdg_unit_and_menu(self):
        config = self.home / "user's config"
        data = self.home / "user's data"
        state = self.home / 'user\'s "state" % \\ path'
        self.assert_installed(XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                              XDG_STATE_HOME=str(state))
        unit = config / "systemd/user/oksoko-panel.service"
        (self.home / "fragment").write_text(f"{unit}\n")
        desktop = data / "applications/oksoko.desktop"
        original_unit = unit.read_bytes()
        original_desktop = desktop.read_bytes()
        self.assertIn(b'Environment="XDG_STATE_HOME=', original_unit)
        self.assertIn(rb'''user's \"state\" %% \\ path"''', original_unit)
        for _ in range(2):
            self.assert_installed()
            self.assertEqual(unit.read_bytes(), original_unit)
            self.assertEqual(desktop.read_bytes(), original_desktop)
        self.assertFalse((self.home / ".config/systemd/user/oksoko-panel.service").exists())
        self.assertFalse((self.home / ".local/share/applications/oksoko.desktop").exists())
        self.assertTrue((state / "oksoko").is_dir())

        replacement = self.home / "new config"
        result = self.install(XDG_CONFIG_HOME=str(replacement))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already installed", result.stderr)
        self.assertEqual(unit.read_bytes(), original_unit)
        self.assertFalse(replacement.exists())

    def test_unmanaged_unit_blocks_reinstall_before_replacing_desktop(self):
        unit = self.home / ".config/systemd/user/oksoko-panel.service"
        unit.parent.mkdir(parents=True)
        unit.write_text("Foreign unit\n")
        result = self.install(OKSOKO_HOME=str(self.home / "new state"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("non-Oksoko entry", result.stderr)
        self.assertEqual(unit.read_text(), "Foreign unit\n")
        self.assertFalse((self.home / ".local/bin/oksoko").exists())
        self.assertFalse((self.home / ".local/share/applications/oksoko.desktop").exists())
        self.assertFalse((self.home / "new state").exists())
        self.assertEqual((self.home / "calls").read_text().splitlines(), ["--user show-environment"])

    def test_reinstall_and_bounded_foreground_launch(self):
        home = self.home
        environment = self.environment | {"OKSOKO_HOME": str(home / "local-state")}
        wrapper = home / ".local/bin/oksoko"
        for _ in range(2):
            self.assert_installed(OKSOKO_HOME=environment["OKSOKO_HOME"])
        units = list((home / ".config/systemd/user").glob("*.service"))
        self.assertEqual([unit.name for unit in units], ["oksoko-panel.service"])
        self.assertEqual((home / "calls").read_text().count("--user enable oksoko-panel.service"), 2)
        for flags in (["open"], ["--open"], ["--pair"]):
            with self.subTest(flags=flags):
                with socket.socket() as sock:
                    sock.bind(("127.0.0.1", 0))
                    port = sock.getsockname()[1]
                # A non-default port never starts a real user service. Never log pairing output.
                process = subprocess.Popen([str(wrapper), "web", *flags, "--port", str(port)],
                                           cwd=home, env=environment, stdin=subprocess.DEVNULL,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                try:
                    deadline = time.monotonic() + 30
                    while process.poll() is None and time.monotonic() < deadline:
                        if _panel_answers(port):
                            break
                        time.sleep(.1)
                    else:
                        self.fail(f"Panel did not become ready (exit={process.poll()})")
                    self.assertIsNone(process.poll())
                    if flags == ["open"]:
                        # Opening an existing panel exits and leaves the original server in place.
                        subprocess.run([str(wrapper), "web", "open", "--port", str(port)],
                                       cwd=home, env=environment, capture_output=True, timeout=35, check=True)
                        self.assertTrue(_panel_answers(port))
                finally:
                    if process.poll() is None:
                        process.send_signal(signal.SIGINT)
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                        raise
