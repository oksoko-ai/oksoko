"""Offline Windows source installer, wrapper and update coverage."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import unittest
from contextlib import nullcontext
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from unittest.mock import patch

from oksoko import __version__, update_install, windows_install
from oksoko.platform import UnsafePathError, WindowsPlatform
from oksoko.updates import UpdateError


ROOT = Path(__file__).resolve().parents[1]


class WindowsWrapperTests(unittest.TestCase):
    def setUp(self):
        self.python = PureWindowsPath(r"C:\Python space\100%!\python.exe")
        self.source = PureWindowsPath(r"C:\Sources\Oksoko ä & ! 100%\src")
        self.contents = windows_install.wrapper_contents(self.python, self.source)

    def test_pins_paths_and_passes_arguments_without_delayed_expansion(self):
        self.assertEqual(windows_install.wrapper_paths(self.contents), (self.python, self.source))
        lines = self.contents.splitlines()
        self.assertEqual(lines[:3], [
            b"@echo off", b"rem OKSOKO-MANAGED-WRAPPER", b"setlocal EnableExtensions DisableDelayedExpansion",
        ])
        self.assertTrue(lines[-1].startswith(b'"C:\\Python space\\100%%!\\python.exe" -I -B -c '))
        self.assertTrue(lines[-1].endswith(b'"%~f0" %* & call exit /b %%errorlevel%%'))
        self.assertNotIn(str(self.source).encode("utf-8"), self.contents)
        self.assertTrue(self.contents.isascii())
        self.assertEqual(self.contents.count(b"\n"), self.contents.count(b"\r\n"))

    def test_unicode_interpreter_switches_codepage_before_launch(self):
        python = self.python.with_name("Pythön.exe")
        contents = windows_install.wrapper_contents(python, self.source)
        self.assertEqual(windows_install.wrapper_paths(contents), (python, self.source))
        self.assertLess(contents.index(b"chcp 65001"), contents.index("Pythön.exe".encode()))
        self.assertIn(b"call :restore_codepage & call exit /b %%errorlevel%%", contents)

    def test_refuses_foreign_or_modified_wrappers(self):
        for contents in (
            b"@echo off\r\nrem OKSOKO-MANAGED-WRAPPER\r\n",
            self.contents.replace(b"-I -B", b"-B"),
            self.contents.replace(b"100%%!", b"100%!"),
            self.contents + b"echo extra\r\n",
        ):
            with self.subTest(contents=contents), self.assertRaises(ValueError):
                windows_install.wrapper_paths(contents)
        with self.assertRaisesRegex(ValueError, "absolute"):
            windows_install.wrapper_contents(PureWindowsPath(r"C:python.exe"), self.source)

    def test_reparse_path_is_refused_before_the_wrapper_is_opened(self):
        with TemporaryDirectory() as name:
            root = Path(name).resolve()
            wrapper = root / "bin" / "oksoko.cmd"
            platform = WindowsPlatform()
            with patch.object(platform, "_check_file_attributes", side_effect=UnsafePathError("reparse point")), \
                    patch.object(platform, "open_nofollow") as open_file, \
                    patch.object(windows_install, "get_platform", return_value=platform):
                with self.assertRaisesRegex(ValueError, "reparse point"):
                    windows_install._owned_wrapper(wrapper)
            open_file.assert_not_called()


class WindowsUpdateTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.wrapper = self.root / "oksoko" / "bin" / "oksoko.cmd"
        self.wrapper.parent.mkdir(parents=True)
        self.interpreter = PureWindowsPath(r"C:\Python\python.exe")
        self.original = windows_install.wrapper_contents(self.interpreter, PureWindowsPath(r"C:\old\src"))
        self.replacement = windows_install.wrapper_contents(self.interpreter, PureWindowsPath(r"C:\new\src"))
        self.wrapper.write_bytes(self.original)
        installation = update_install._Installation(
            self.root, self.wrapper, Path(sys.executable), ROOT / "src",
            self.original, self.wrapper.stat(), windows=True,
        )
        self.enterContext(patch.object(update_install, "_installation", return_value=installation))
        self.enterContext(patch.object(update_install, "_find_git", return_value="offline-git"))
        self.resolve = self.enterContext(patch.object(update_install, "resolve_release", return_value="999.0.0"))
        self.enterContext(patch.object(windows_install, "directory_lock", side_effect=lambda _: nullcontext()))
        self.enterContext(patch.object(windows_install._windows, "_pinned_path", return_value=nullcontext()))
        platform = self.enterContext(patch.object(windows_install, "get_platform")).return_value
        platform.lstat.side_effect = Path.lstat
        platform.open_nofollow.side_effect = lambda path, flags: os.open(path, flags | getattr(os, "O_BINARY", 0))
        self.enterContext(patch.object(windows_install, "wrapper_contents", return_value=self.replacement))

        def move(source, target, *, replace=False):
            self.assertTrue(replace)
            self.assertEqual(source.parent, target.parent)
            os.replace(source, target)

        self.move = self.enterContext(patch.object(windows_install._windows, "move", side_effect=move))
        self.stage = self.enterContext(patch.object(update_install, "_stage_source", side_effect=self.stage_release))

    @staticmethod
    def stage_release(_git, repo, version):
        package = repo / "src" / "oksoko"
        package.mkdir(parents=True)
        (repo / "pyproject.toml").write_text(f'[project]\nname = "oksoko"\nversion = "{version}"\n')
        (package / "__init__.py").write_text(f'__version__ = "{version}"\n')
        (package / "cli.py").write_text("def main():\n    print('staged Windows release')\n")
        return "a" * 40

    def test_update_verifies_version_and_preserves_previous_wrapper(self):
        self.assertTrue(update_install.supports_apply())
        report = update_install._install_release("999.0.0")
        self.resolve.assert_called_once_with("999.0.0")
        backup = Path(report["rollback_path"])
        self.assertEqual(backup.name, "previous-wrapper.cmd")
        self.assertEqual(backup.read_bytes(), self.original)
        self.assertEqual(self.wrapper.read_bytes(), self.replacement)
        self.assertTrue((backup.parent / "source" / "src" / "oksoko" / "cli.py").is_file())
        self.move.assert_called_once()

    def test_wrong_staged_version_leaves_wrapper_and_cleans_staging(self):
        self.stage.side_effect = lambda git, repo, version: self.stage_release(git, repo, "998.0.0")
        with self.assertRaisesRegex(UpdateError, "does not declare"):
            update_install._install_release("999.0.0")
        self.assertEqual(self.wrapper.read_bytes(), self.original)
        self.assertEqual(list((self.wrapper.parents[1] / "updates").iterdir()), [])
        self.move.assert_not_called()

    def test_changed_wrapper_is_preserved(self):
        foreign = b"foreign wrapper"

        def stage(git, repo, version):
            self.wrapper.write_bytes(foreign)
            return self.stage_release(git, repo, version)

        self.stage.side_effect = stage
        with self.assertRaisesRegex(UpdateError, "wrapper changed"):
            update_install._install_release("999.0.0")
        self.assertEqual(self.wrapper.read_bytes(), foreign)
        self.move.assert_not_called()


@unittest.skipUnless(os.name == "nt", "requires native Windows PowerShell, cmd and ACLs")
class NativeWindowsInstallerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir=os.environ["LOCALAPPDATA"]))).resolve()
        self.checkout = self.root / "Oksoko source ä & ! 100%"
        shutil.copytree(ROOT / "scripts", self.checkout / "scripts")
        shutil.copytree(ROOT / "src", self.checkout / "src", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copyfile(ROOT / "pyproject.toml", self.checkout / "pyproject.toml")
        self.appdata = self.root / "Local AppData"
        self.roaming = self.root / "Roaming AppData"
        self.appdata.mkdir()
        self.roaming.mkdir()
        self.wrapper = self.appdata / "oksoko" / "bin" / "oksoko.cmd"
        self.state = self.appdata / "oksoko" / "state"
        self.env = {
            **os.environ, "LOCALAPPDATA": str(self.appdata), "APPDATA": str(self.roaming),
            "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
        }
        self.env.pop("OKSOKO_HOME", None)
        system = Path(os.environ["SystemRoot"]) / "System32"
        self.cmd = system / "cmd.exe"
        self.powershell = system / "WindowsPowerShell" / "v1.0" / "powershell.exe"

    def script(self, name, *args, check=True):
        result = subprocess.run(
            [str(self.powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(self.checkout / "scripts" / name), *args],
            cwd=self.root, env=self.env, text=True, errors="replace", capture_output=True, timeout=30,
        )
        if check:
            self.assertEqual(result.returncode, 0, result)
        return result

    def command(self, command):
        return subprocess.run(
            f'"{self.cmd}" /d /v:off /s /c "{command}"',
            executable=str(self.cmd), cwd=self.root, env=self.env,
            text=True, errors="replace", capture_output=True, timeout=30,
        )

    def launch(self, wrapper, args):
        return self.command(f'"{wrapper}" {args}')

    def test_missing_python_explains_how_to_install_for_current_user(self):
        self.env["PATH"] = str(self.root / "empty")
        result = self.script("install.ps1", check=False)
        self.assertNotEqual(result.returncode, 0, result)
        self.assertIn("No usable Python 3.11", result.stdout)
        self.assertIn("current-user installation", result.stderr)
        self.assertIn("existing system Python", result.stderr)
        self.assertFalse(self.wrapper.parent.exists())

    def test_install_executes_wrapper_and_purge_delegates_to_state_ownership(self):
        self.script("install.ps1")
        original = self.wrapper.read_bytes()
        interpreter, source = windows_install.wrapper_paths(original)
        self.assertEqual(Path(interpreter), Path(sys.executable).resolve())
        self.assertEqual(Path(source), self.checkout / "src")
        result = self.launch(self.wrapper, "--version")
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(result.stdout.strip(), f"oksoko {__version__}")
        result = self.launch(self.wrapper, '--project "Missing project" invalid-command')
        self.assertEqual(result.returncode, 2, result)
        self.assertIn("invalid choice: 'invalid-command'", result.stderr)
        self.script("install.ps1")
        self.assertEqual(self.wrapper.read_bytes(), original)

        dry_run = self.script("uninstall.ps1", "-PurgeState", "-DryRun")
        self.assertIn("Would remove", dry_run.stdout)
        self.assertEqual(self.wrapper.read_bytes(), original)
        self.assertTrue(self.state.is_dir())

        foreign = self.state / "keep.txt"
        foreign.write_text("Keep this file.")
        denied = self.script("uninstall.ps1", "-PurgeState", check=False)
        self.assertNotEqual(denied.returncode, 0, denied)
        self.assertTrue(foreign.is_file())
        self.assertTrue(self.wrapper.is_file())
        self.script("uninstall.ps1")
        self.assertFalse(self.wrapper.exists())
        self.assertTrue(foreign.is_file())
        foreign.unlink()
        self.script("uninstall.ps1", "-PurgeState")
        self.assertFalse(self.state.exists())

    def test_foreign_file_and_junction_are_preserved(self):
        self.wrapper.parent.mkdir(parents=True)
        self.wrapper.write_bytes(b"foreign")
        for script in ("install.ps1", "uninstall.ps1"):
            result = self.script(script, check=False)
            self.assertNotEqual(result.returncode, 0, result)
            self.assertIn("unverified Oksoko wrapper", result.stderr)
            self.assertEqual(self.wrapper.read_bytes(), b"foreign")
        self.wrapper.unlink()
        self.wrapper.parent.rmdir()
        other = self.root / "foreign directory"
        other.mkdir()
        foreign = other / self.wrapper.name
        foreign.write_bytes(b"foreign through junction")
        result = self.command(f'mklink /j "{self.wrapper.parent}" "{other}"')
        self.assertEqual(result.returncode, 0, result)
        for script in ("install.ps1", "uninstall.ps1"):
            result = self.script(script, check=False)
            self.assertNotEqual(result.returncode, 0, result)
            self.assertIn("reparse", result.stderr)
            self.assertEqual(foreign.read_bytes(), b"foreign through junction")

    def test_native_update_recognizes_install_and_both_wrappers_launch(self):
        self.script("install.ps1")
        original = self.wrapper.read_bytes()
        with patch.dict(os.environ, self.env), patch.object(sys, "argv", [str(self.wrapper)]), \
                patch.object(update_install, "__file__", str(self.checkout / "src" / "oksoko" / "update_install.py")), \
                patch.object(update_install, "_find_git", return_value="offline-git"), \
                patch.object(update_install, "resolve_release", return_value="999.0.0"), \
                patch.object(update_install, "_stage_source", side_effect=WindowsUpdateTests.stage_release):
            self.assertTrue(update_install.supports_apply())
            with patch.object(sys, "argv", [str(self.wrapper.with_name("other.cmd"))]):
                self.assertFalse(update_install.supports_apply())
            report = update_install._install_release("999.0.0")
        backup = Path(report["rollback_path"])
        self.assertEqual(backup.read_bytes(), original)
        for wrapper, output in ((self.wrapper, "staged Windows release"), (backup, f"oksoko {__version__}")):
            result = self.launch(wrapper, "--version")
            self.assertEqual(result.returncode, 0, result)
            self.assertEqual(result.stdout.strip(), output)


if __name__ == "__main__":
    unittest.main()
