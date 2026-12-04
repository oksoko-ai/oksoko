"""Offline tests for the Windows paths, safety checks, and locking foundation."""

from __future__ import annotations

import errno
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import patch

from oksoko.config import resolve_paths
from oksoko.platform import PlatformUnsupportedError, UnsafePathError, WindowsPlatform, detect_platform
from oksoko.runner import ProcessRunner
from oksoko.state_ownership import StateOwnershipError, classify_state_root
from oksoko.store import StateStore, is_managed_worker_readonly
from oksoko.work_folders import FolderError, WorkFolders


class WindowsPlatformTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.platform = detect_platform("win32", arch="AMD64")

    def test_windows_roots_and_override(self) -> None:
        self.assertIsInstance(self.platform, WindowsPlatform)
        home = self.root / "Jane Çağ"
        local = home / "Local Settings"
        roaming = home / "Roaming Profile"
        self.assertEqual(self.platform.resolve_dirs(home, {}), (
            home / "AppData" / "Local" / "oksoko" / "config",
            home / "AppData" / "Local" / "oksoko" / "data",
            home / "AppData" / "Local" / "oksoko" / "state",
        ))
        env = {"LOCALAPPDATA": str(local), "APPDATA": str(roaming)}
        self.assertEqual(self.platform.resolve_dirs(home, env), (
            roaming / "oksoko" / "config", local / "oksoko" / "data", local / "oksoko" / "state",
        ))
        self.assertEqual(self.platform.resolve_dirs(home, {**env, "APPDATA": "relative"}), (
            local / "oksoko" / "config", local / "oksoko" / "data", local / "oksoko" / "state",
        ))
        override = self.root / "Özel State"
        with patch.dict(os.environ, {**env, "OKSOKO_HOME": str(override)}):
            paths = resolve_paths(platform_adapter=self.platform)
        self.assertEqual((paths.config_dir, paths.data_dir, paths.state_dir),
                         (override / "config", override / "data", override / "state"))
        self.assertFalse(override.exists())
        override.mkdir()
        self.assertTrue(stat.S_ISDIR(self.platform.lstat(override).st_mode))

    def test_windows_path_comparisons(self) -> None:
        root = PureWindowsPath(r"C:\Users\Çağ User\Local AppData\Oksoko")
        self.assertTrue(self.platform.path_is_within(
            PureWindowsPath("c:/USERS/ÇAĞ USER/local appdata/OKSOKO/State"), root))
        self.assertFalse(self.platform.path_is_within(root.with_name("Oksoko-other"), root))
        self.assertFalse(self.platform.path_is_within(PureWindowsPath("D:/") / root.relative_to(root.anchor), root))

    def test_reparse_points_and_links_are_rejected_at_leaf_and_ancestors(self) -> None:
        folder = self.root / "project"
        folder.mkdir()
        selected = folder / "state"
        selected.mkdir()
        leaf = selected / "config"
        leaf.mkdir()
        original = Path.lstat
        for mode, attributes in (
            (stat.S_IFDIR, stat.FILE_ATTRIBUTE_REPARSE_POINT),  # A junction can look like a directory.
            (stat.S_IFLNK, 0),
        ):
            for blocked in (selected, leaf):
                def fake_lstat(path):
                    if path == blocked:
                        return SimpleNamespace(st_mode=mode, st_file_attributes=attributes)
                    return original(path)

                with self.subTest(mode=mode, blocked=blocked), patch.object(type(self.root), "lstat", fake_lstat), \
                        patch("oksoko.platform._DEFAULT_PLATFORM", self.platform):
                    with self.assertRaises(UnsafePathError):
                        self.platform.lstat(leaf)
                    self.assertEqual(classify_state_root(leaf, "config").classification, "unsafe")
                    with self.assertRaises(UnsafePathError):
                        is_managed_worker_readonly(leaf / "state.db", no_state_writes=True)
                    with patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(folder)}), \
                            self.assertRaisesRegex(FolderError, "links and reparse points"):
                        WorkFolders([], ()).bind("state/config")

    @unittest.skipIf(os.name == "nt", "non-native Windows adapter cannot verify ACLs")
    def test_ambiguous_ownership_blocks_state_writes(self) -> None:
        with patch("oksoko.platform._DEFAULT_PLATFORM", self.platform):
            path = self.root / "existing"
            path.mkdir(mode=0o700)
            self.assertFalse(self.platform.is_owned_by_current_user(path.stat()))
            self.assertEqual(classify_state_root(path, "state").classification, "unsafe")
            paths = resolve_paths(self.root / "Fresh Install")
            with self.assertRaisesRegex(PlatformUnsupportedError, "Windows state writes"):
                paths.ensure_all()
            self.assertFalse(paths.data_dir.parent.exists())
            with self.assertRaisesRegex(PlatformUnsupportedError, "Windows state writes"):
                StateStore(paths.db_file)
            self.assertFalse(paths.db_file.exists())
            paths.data_dir.mkdir(parents=True)
            with self.assertRaisesRegex(StateOwnershipError, "unverified state"):
                paths.ensure_all()

    def test_file_lock_uses_first_byte_and_preserves_offset(self) -> None:
        calls = []
        failure = OSError(errno.EACCES, "Lock is held")

        def locking(fd, mode, count):
            calls.append((fd, mode, count, os.lseek(fd, 0, os.SEEK_CUR)))
            if len(calls) == 3:
                raise failure

        crt = SimpleNamespace(locking=locking, LK_LOCK=1, LK_UNLCK=0)
        with (self.root / "file.lock").open("w+b", buffering=0) as lock:
            lock.seek(8)
            with patch.dict(sys.modules, {"msvcrt": crt}):
                self.platform.lock_file(lock)
                self.assertEqual(lock.tell(), 8)
                self.platform.unlock_file(lock)
                with self.assertRaises(OSError) as raised:
                    self.platform.lock_file(lock)
                self.assertIs(raised.exception, failure)
                self.assertEqual(lock.tell(), 8)
                self.assertEqual(calls, [(lock.fileno(), 1, 1, 0), (lock.fileno(), 0, 1, 0),
                                         (lock.fileno(), 1, 1, 0)])
            with patch.dict(sys.modules, {"msvcrt": None}):
                with self.assertRaisesRegex(PlatformUnsupportedError, "requires msvcrt"):
                    self.platform.lock_file(lock)
            self.assertEqual(os.fstat(lock.fileno()).st_size, 0)

    @unittest.skipUnless(os.name == "nt", "requires native Windows byte-range locking")
    def test_native_file_lock_excludes_another_handle(self) -> None:
        import msvcrt

        path = self.root / "native.lock"
        with path.open("w+b") as lock, path.open("r+b") as contender:
            self.platform.lock_file(lock)
            try:
                with self.assertRaises(OSError):
                    msvcrt.locking(contender.fileno(), msvcrt.LK_NBLCK, 1)
            finally:
                self.platform.unlock_file(lock)
            self.platform.lock_file(contender)
            self.platform.unlock_file(contender)
            self.assertEqual(path.stat().st_size, 0)

    @unittest.skipIf(os.name == "nt", "non-native Windows adapter cannot create jobs")
    def test_process_group_operations_and_launch_fail_before_spawn(self) -> None:
        self.assertEqual(self.platform.info()["process_isolation"], "unsupported")
        for operation in (self.platform.is_process_group_alive, self.platform.terminate_process_group):
            with self.assertRaisesRegex(PlatformUnsupportedError, "Managed process groups require native Windows"):
                operation(123)
        with patch("oksoko.platform._DEFAULT_PLATFORM", self.platform), \
                patch("oksoko.runner.subprocess.Popen") as spawn:
            with self.assertRaisesRegex(PlatformUnsupportedError, "Managed process groups require native Windows"):
                ProcessRunner(self.root / "logs", create=False).run(
                    [sys.executable, "-V"], cwd=self.root, timeout_seconds=1)
            spawn.assert_not_called()

    def test_core_modules_import_without_posix_primitives(self) -> None:
        source = Path(__file__).resolve().parents[1] / "src"
        script = """
# Initialize the standard library's host-specific backends before simulating Windows.
import asyncio
import importlib
import os
import shutil
import sys
import uuid

sys.path.insert(0, sys.argv[1])
sys.platform = "win32"
sys.modules.update(fcntl=None, pwd=None)
for name in ("getuid", "geteuid", "getpgrp", "killpg", "O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK"):
    if hasattr(os, name):
        delattr(os, name)
for name in ("platform", "config", "state_ownership", "store", "work_folders", "cli"):
    importlib.import_module("oksoko." + name)
from oksoko.platform import WindowsPlatform, get_platform
assert isinstance(get_platform(), WindowsPlatform)
"""
        result = subprocess.run([sys.executable, "-B", "-I", "-c", script, str(source)],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
