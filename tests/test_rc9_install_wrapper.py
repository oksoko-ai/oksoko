"""Offline installer wrapper guarantees with special-character paths."""

import shutil
import subprocess
import sys
import unittest
import venv
from pathlib import Path
from tempfile import TemporaryDirectory

from installer_fixture import installer_path
from oksoko import __version__


class WrapperTests(unittest.TestCase):
    def test_pinned_wrapper_survives_empty_and_misleading_path(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            source = Path(__file__).resolve().parents[1]
            home = root / "home 'ü' alias target"
            home.mkdir()
            alias = root / "home alias"
            alias.symlink_to(home, target_is_directory=True)
            copies = [root / "source 'ü' A", root / "source 'ü' B"]
            for copy in copies:
                for name in ("src", "scripts"):
                    shutil.copytree(source / name, copy / name,
                                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            env = {"HOME": str(alias), "TMPDIR": str(root),
                   "PATH": installer_path(root)}
            wrapper = home / ".local/bin/oksoko"
            fakebin = root / "fake Python path"
            fakebin.mkdir()
            python = fakebin / "python3"
            marker = root / "called"
            python.write_text(f'#!/bin/sh\nprintf called >"{marker}"\nexit 99\n')
            python.chmod(0o700)
            saved = []
            for copy in copies:
                install = subprocess.run(["bash", str(copy / "scripts/install.sh")], env=env,
                                         capture_output=True, text=True, timeout=10)
                self.assertEqual(install.returncode, 0, install.stderr)
                body = wrapper.read_text()
                self.assertEqual(body.splitlines()[:2], ["#!/bin/sh", "# OKSOKO-MANAGED-WRAPPER"])
                self.assertIn("-I -B -c", body)
                saved.append(body)
                for path in ("", str(fakebin)):
                    output = subprocess.run([str(wrapper), "--version"], env={**env, "PATH": path},
                                            check=True, capture_output=True, text=True, timeout=10).stdout
                    self.assertEqual(output.strip(), f"oksoko {__version__}")
            self.assertNotEqual(saved[0], saved[1])
            uninstall = subprocess.run(["bash", str(copies[-1] / "scripts/uninstall.sh")], env=env,
                                       capture_output=True, text=True, timeout=10)
            self.assertEqual(uninstall.returncode, 0, uninstall.stderr)
            self.assertFalse(wrapper.exists())
            self.assertFalse(marker.exists())
            self.assertFalse(any(file for copy in copies for file in copy.rglob("*.pyc")))


    def test_missing_pinned_interpreter_message(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            home.mkdir()
            interpreter = root / "interpreter"
            venv.EnvBuilder(symlinks=False, with_pip=False).create(interpreter)
            pinned = interpreter / "bin" / "python3"
            env = {"HOME": str(home), "TMPDIR": td, "PATH": f"{pinned.parent}:/usr/bin:/bin"}
            source = Path(__file__).resolve().parents[1]
            subprocess.run(["bash", str(source / "scripts/install.sh")], env=env, check=True,
                           capture_output=True, timeout=10)
            wrapper = home / ".local/bin/oksoko"
            self.assertIn(str(pinned), wrapper.read_text())
            pinned.unlink()
            result = subprocess.run([str(wrapper), "--version"], env=env, capture_output=True,
                                    text=True, timeout=10)
            self.assertEqual(result.returncode, 127)
            self.assertIn("Run install.sh again", result.stderr)
