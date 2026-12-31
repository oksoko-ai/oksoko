"""Offline installer wrapper guarantees with special-character paths."""

import json
import os
import shlex
import shutil
import struct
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

    def test_clean_install_and_reinstall_preserve_routing_choice(self):
        (self.first_bin / "python3").symlink_to(self.python)
        self.env["PATH"] = os.pathsep.join((str(self.first_bin), os.defpath))

        def config(*args):
            result = subprocess.run([str(self.wrapper), "--json", "config", *args], env=self.env,
                                    cwd=self.env["HOME"], capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        for policy in ("SMART_ROUTING", "MAX_QUOTA"):
            installed = self.run_installer()
            self.assertEqual(installed.returncode, 0, installed.stderr)
            self.assertEqual(config("--show")["global_routing_policy"], policy)
            config("--global-routing-policy", "MAX_QUOTA")

    def test_new_directories_are_closed_to_the_group_under_a_shared_umask(self):
        (self.first_bin / "python3").symlink_to(self.python)
        self.env["PATH"] = os.pathsep.join((str(self.first_bin), os.defpath))
        # The fixture itself may inherit a group-writable home from the test runner.
        # Only directories created by the installer are under test here.
        Path(self.env["HOME"]).chmod(0o700)
        result = subprocess.run([self.bash, "-c", 'umask 0002 && exec "$0" "$1"', self.bash, str(self.installer)],
                                env=self.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Warning:", result.stderr)
        local = self.wrapper.parent.parent
        for directory in (local / "bin", local, *([] if sys.platform == "darwin" else [local / "share"])):
            with self.subTest(directory=directory.name):
                self.assertEqual(directory.stat().st_mode & 0o022, 0)
        # An existing one belongs to the owner's setup. It is named, not changed.
        self.wrapper.parent.chmod(0o775)
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Run: chmod go-w ~/.local/bin", result.stderr)
        self.assertEqual(self.wrapper.parent.stat().st_mode & 0o777, 0o775)

    @unittest.skipUnless(sys.platform.startswith("linux"), "uses Linux ACLs")
    def test_new_directories_are_closed_under_a_shared_default_acl(self):
        home = Path(self.env["HOME"])
        entries = ((1, 7), (4, 7), (0x20, 7))  # The owner, the group and all others may write.
        acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", tag, bits, 0xFFFFFFFF) for tag, bits in entries)
        try:
            os.setxattr(home, "system.posix_acl_default", acl)
        except OSError as exc:
            self.skipTest(f"no ACL support: {exc}")
        (home / "probe").mkdir()
        self.assertEqual((home / "probe").stat().st_mode & 0o022, 0o022)
        (self.first_bin / "python3").symlink_to(self.python)
        self.env["PATH"] = os.pathsep.join((str(self.first_bin), os.defpath))
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        local = home / ".local"
        for directory in (local, local / "bin", local / "share", local / "state", home / ".config"):
            with self.subTest(directory=directory.name):
                self.assertEqual(directory.stat().st_mode & 0o022, 0)

    def test_a_program_put_at_the_wrapper_path_during_the_installation_is_kept(self):
        (self.first_bin / "python3").symlink_to(self.python)
        self.env["PATH"] = os.pathsep.join((str(self.first_bin), os.defpath))
        trigger, folder = self.first_bin.parent / "trigger", self.first_bin.parent / "folder"
        other = "#!/bin/sh\necho other program\n"
        # The installer sets the mode of the new wrapper right before it publishes it.
        chmod = self.first_bin / "chmod"
        chmod.write_text(f'#!/bin/sh\n{shlex.quote(shutil.which("chmod"))} "$@" || exit\n'
                         f'if [ -e {shlex.quote(str(trigger))} ]; then rm -f {shlex.quote(str(trigger))}; '
                         f'printf %s {shlex.quote(other)} >{shlex.quote(str(self.wrapper))}; fi\n'
                         f'if [ -e {shlex.quote(str(folder))} ]; then rm -f {shlex.quote(str(folder))}; '
                         f'rm -f {shlex.quote(str(self.wrapper))}; mkdir {shlex.quote(str(self.wrapper))}; fi\n')
        os.chmod(chmod, 0o755)
        # A copy whose system knows no rename that replaces nothing.
        unsupported = self.first_bin.parent / "unsupported"
        for name in ("src", "scripts"):
            shutil.copytree(self.installer.parents[1] / name, unsupported / name,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        with (unsupported / "src/oksoko/git_utils.py").open("a", encoding="utf-8") as module:
            module.write("\n\ndef _restore_move(*_args, **_kwargs):\n"
                         "    raise OSError(errno.EINVAL, os.strerror(errno.EINVAL))\n")

        def install(installer, *, intruder):
            if intruder:
                intruder.touch()
            result = subprocess.run([self.bash, str(installer)], env=self.env,
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual([path.name for path in self.wrapper.parent.iterdir() if path != self.wrapper], [])
            return result

        for installer in (self.installer, unsupported / "scripts/install.sh"):
            for earlier in (False, True):  # Without a wrapper at the start, and with one of an earlier installation.
                for intruder in (trigger, folder):
                    with self.subTest(installer=installer.parents[1].name, earlier=earlier, intruder=intruder.name):
                        if earlier:
                            result = install(installer, intruder=None)
                            self.assertEqual(result.returncode, 0, result.stderr)
                            self.assertEqual(self.wrapper.read_text().splitlines()[1], "# OKSOKO-MANAGED-WRAPPER")
                            self.assertEqual(self.wrapper.stat().st_nlink, 1)
                        result = install(installer, intruder=intruder)
                        self.assertEqual(result.returncode, 1, result.stdout)
                        self.assertIn("Refusing to overwrite", result.stderr)
                        if intruder == folder:
                            self.assertEqual(list(self.wrapper.iterdir()), [])  # Nothing went into it.
                            self.wrapper.rmdir()
                        else:
                            self.assertEqual(self.wrapper.read_text(), other)
                            self.wrapper.unlink()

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
