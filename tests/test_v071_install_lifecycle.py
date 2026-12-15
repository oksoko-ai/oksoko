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
    def test_reinstall_and_bounded_foreground_launch(self):
        source = Path(__file__).resolve().parents[1]
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        manager = home / "systemctl"
        manager.write_text('#!/bin/sh\necho "$@" >> "$HOME/calls"\n')
        manager.chmod(0o700)
        environment = dict(PATH=f"{home}:{Path(sys.executable).parent}:/usr/bin:/bin",
                           HOME=str(home), TMPDIR=str(home), BROWSER="/bin/true",
                           PYTHONDONTWRITEBYTECODE="1", OKSOKO_HOME=str(home / "local-state"))
        wrapper = home / ".local/bin/oksoko"
        for _ in range(2):
            subprocess.run(["bash", str(source / "scripts/install.sh"), "--linux-panel"],
                           env=environment, cwd=home, capture_output=True, check=True, timeout=45)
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
