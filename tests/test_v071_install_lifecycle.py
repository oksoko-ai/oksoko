"""Run the Linux installer in a private home with a stub user service manager."""

import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from unittest.mock import patch

from oksoko import cli, web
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

    def test_foreground_desktop_round_trip(self):
        (self.home / "systemctl").write_text("#!/bin/sh\nexit 1\n")
        special = self.home / 'a "quoted" path %f \\ $USER `id`'
        state = {key: str(special / key) for key in
                 ("OKSOKO_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")}
        self.assert_installed(**state)
        desktop = Path(state["XDG_DATA_HOME"]) / "applications/oksoko.desktop"
        original = desktop.read_text()
        self.assertEqual(original.splitlines()[:2], [
            "# OKSOKO-MANAGED-PANEL", "# OKSOKO-STATE-ENV=" + json.dumps(state, separators=(",", ":")),
        ])
        self.assert_installed()
        self.assertEqual(desktop.read_text(), original)
        self.assertFalse((self.home / ".local/state/oksoko").exists())
        self.assert_panel_state(state)

        # Undo desktop string escaping, then Exec double quoting and field codes.
        line = next(line for line in original.splitlines() if line.startswith("Exec="))
        match = re.fullmatch(r'Exec=/bin/sh -c "(.*)"', line)
        self.assertIsNotNone(match)
        arg = match[1].replace("\\\\", "\\")
        self.assertRegex(arg, r'^(?:\\[\\"$`]|%%|[^\\%"$`])*$')
        script = re.sub(r'\\([\\"$`])', r'\1', arg).replace("%%", "%")
        wrapper = self.home / ".local/bin/oksoko"
        wrapper.write_text('#!/bin/sh\n[ "$*" = "web open" ] || exit 1\n'
                           + "".join(f'printf "%s\\\\0" "${key}"\n' for key in state))
        result = subprocess.run(["/bin/sh", "-c", script], env=self.environment,
                                capture_output=True, check=True, timeout=5)
        self.assertEqual(result.stdout.decode().split("\0"), [*state.values(), ""])

    def assert_panel_state(self, state):
        with patch.dict(os.environ, self.environment, clear=True), patch.object(
            web, "open_running_panel", return_value=True,
        ) as opened:
            self.assertEqual(web.pinned_panel_state_env(8765), state)
            self.assertEqual(web.pinned_panel_state_env(8766), {})
            self.assertEqual(cli.main(["web", "open"]), 0)
            self.assertEqual({k: os.environ[k] for k in state}, state)
            self.assertEqual(opened.call_args.kwargs["state_dir"], Path(state["OKSOKO_HOME"]) / "state")
        override = self.home / "override"
        with patch.dict(os.environ, self.environment | {"OKSOKO_HOME": str(override)}, clear=True), patch.object(
            web, "open_running_panel", return_value=True,
        ) as opened:
            self.assertEqual(cli.main(["web", "open"]), 0)
            self.assertEqual(opened.call_args.kwargs["state_dir"], override / "state")
            self.assertNotIn("XDG_STATE_HOME", os.environ)

    def test_web_open_reads_unit_and_registered_fragment(self):
        state = {"OKSOKO_HOME": str(self.home / 'quoted "state" \\ %'), "XDG_STATE_HOME": str(self.home)}
        self.assert_installed(**state)
        self.assert_panel_state(state)
        unit = self.home / ".config/systemd/user/oksoko-panel.service"
        custom = self.home / "custom/systemd/user/oksoko-panel.service"
        custom.parent.mkdir(parents=True)
        unit.rename(custom)
        (self.home / "fragment").write_text(str(custom))
        self.assert_panel_state(state)

    def test_invalid_desktop_state_is_refused_before_install(self):
        (self.home / "systemctl").write_text("#!/bin/sh\nexit 1\n")
        desktop = self.home / ".local/share/applications/oksoko.desktop"
        desktop.parent.mkdir(parents=True)
        prefix = "# OKSOKO-MANAGED-PANEL\n# OKSOKO-STATE-ENV="
        with patch.dict(os.environ, self.environment, clear=True):
            for raw in ("{", "[]", '{"PATH":"/tmp"}', '{"OKSOKO_HOME":"relative"}',
                        '{"OKSOKO_HOME":"/bad\\npath"}', '{"OKSOKO_HOME":42}'):
                with self.subTest(raw=raw):
                    desktop.write_text(prefix + raw + "\n")
                    self.assertEqual(web.pinned_panel_state_env(8765), {})
                    self.assertNotEqual(self.install().returncode, 0)
                    self.assertFalse((self.home / ".local/bin/oksoko").exists())
                    self.assertFalse((self.home / ".local/state/oksoko").exists())
            desktop.write_text(prefix + '{"OKSOKO_HOME":"/valid"}\n')
            with patch.object(os, "getuid", return_value=os.getuid() + 1):
                self.assertEqual(web.pinned_panel_state_env(8765), {})
            target = desktop.rename(self.home / "other")
            desktop.symlink_to(target)
            self.assertEqual(web.pinned_panel_state_env(8765), {})
            desktop.unlink()
            desktop.write_text(target.read_text().split("\n", 1)[1])
            self.assertEqual(web.pinned_panel_state_env(8765), {})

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
