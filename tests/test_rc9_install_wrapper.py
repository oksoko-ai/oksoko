"""Offline installer wrapper guarantees with special-character paths."""

import os
import shlex
import shutil
import subprocess
import sys
import unittest
import venv
from pathlib import Path
from tempfile import TemporaryDirectory

from installer_fixture import installer_path
from oksoko import __version__


class PythonDiscoveryTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.first_bin = root / "first bin"
        self.second_bin = root / "second bin"
        home = root / "home"
        for directory in (self.first_bin, self.second_bin, home):
            directory.mkdir()
        self.env = {"HOME": str(home), "TMPDIR": str(root),
                    "PATH": os.pathsep.join(map(str, (self.first_bin, self.second_bin)))}
        self.bash = shutil.which("bash")
        self.installer = Path(__file__).resolve().parents[1] / "scripts/install.sh"
        self.python = Path(sys.executable).resolve(strict=True)
        self.wrapper = home / ".local/bin/oksoko"

    def add_outdated_python(self):
        executable = self.first_bin / "python3"
        executable.write_text(
            f'#!/bin/sh\nexec {shlex.quote(str(self.python))} "$1" "$2" "$3" '
            "'import sys; sys.version_info = (3, 10); '\"$4\"\n"
        )
        executable.chmod(0o755)

    def run_installer(self):
        return subprocess.run([self.bash, str(self.installer)], env=self.env,
                              capture_output=True, text=True, timeout=10)

    def test_skips_outdated_python_for_supported_path_candidates(self):
        self.add_outdated_python()
        for utility in ("dirname", "mkdir", "sed", "mktemp", "chmod", "mv", "rm"):
            (self.second_bin / utility).symlink_to(shutil.which(utility))
        for name in ("python3", "python3.11", "python3.14"):
            with self.subTest(candidate=name):
                candidate = self.second_bin / name
                candidate.symlink_to(self.python)
                try:
                    result = self.run_installer()
                finally:
                    candidate.unlink()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"exec {shlex.quote(str(self.python))} -I -B -c",
                              self.wrapper.read_text())
                version = subprocess.run([str(self.wrapper), "--version"],
                                         env={**self.env, "PATH": ""}, check=True,
                                         capture_output=True, text=True, timeout=10)
                self.assertEqual(version.stdout.strip(), f"oksoko {__version__}")

    def test_missing_python_exits_before_creating_state(self):
        result = self.run_installer()
        self.assertEqual(result.returncode, 1)
        self.assertIn("Oksoko requires an executable Python 3.11 or newer", result.stderr)
        self.assertIn("No usable Python interpreter was found on PATH", result.stderr)
        self.assertEqual(list(Path(self.env["HOME"]).iterdir()), [])

    def test_outdated_python_exits_before_creating_state(self):
        self.add_outdated_python()
        result = self.run_installer()
        self.assertEqual(result.returncode, 1)
        self.assertIn("Oksoko requires an executable Python 3.11 or newer", result.stderr)
        self.assertIn("reported a version below 3.11", result.stderr)
        self.assertEqual(list(Path(self.env["HOME"]).iterdir()), [])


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
