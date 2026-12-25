"""Platform portability tests for Linux and macOS (Apple Silicon & Intel)."""

from __future__ import annotations

import os
import pathlib
import tempfile
import unittest
from unittest.mock import patch

from oksoko.config import resolve_paths
from oksoko.platform import LinuxPlatformAdapter, MacOSPlatformAdapter, detect_platform


class TestPlatformPortability(unittest.TestCase):
    def test_linux_platform_adapter_paths_and_metadata(self) -> None:
        plat = detect_platform("linux", arch="x86_64")
        self.assertIsInstance(plat, LinuxPlatformAdapter)
        self.assertEqual(plat.service_manager, "systemd")

        home = pathlib.Path("/home/alice")
        cfg, data, state = plat.resolve_dirs(home, {})
        self.assertEqual(cfg, home / ".config" / "oksoko")
        self.assertEqual(data, home / ".local" / "share" / "oksoko")
        self.assertEqual(state, home / ".local" / "state" / "oksoko")

        # XDG overrides respected
        cfg2, data2, state2 = plat.resolve_dirs(
            home,
            {
                "XDG_CONFIG_HOME": "/tmp/cfg",
                "XDG_DATA_HOME": "/tmp/data",
                "XDG_STATE_HOME": "/tmp/state",
            },
        )
        self.assertEqual(cfg2, pathlib.Path("/tmp/cfg/oksoko"))
        self.assertEqual(data2, pathlib.Path("/tmp/data/oksoko"))
        self.assertEqual(state2, pathlib.Path("/tmp/state/oksoko"))

    def test_macos_platform_adapter_apple_silicon_and_intel(self) -> None:
        for arch in ("arm64", "x86_64"):
            plat = detect_platform("darwin", arch=arch)
            self.assertIsInstance(plat, MacOSPlatformAdapter)
            self.assertEqual(plat.os_family, "macos")
            self.assertEqual(plat.arch, arch)
            self.assertEqual(plat.service_manager, "launchd")

            home = pathlib.Path("/Users/alice")
            cfg, data, state = plat.resolve_dirs(home, {})
            self.assertEqual(cfg, home / "Library" / "Application Support" / "oksoko" / "config")
            self.assertEqual(data, home / "Library" / "Application Support" / "oksoko" / "data")
            self.assertEqual(state, home / "Library" / "Logs" / "oksoko")

            # Candidate bin dirs cover both Apple Silicon (/opt/homebrew/bin) and Intel (/usr/local/bin)
            bins = plat.candidate_bin_dirs(home)
            self.assertIn(pathlib.Path("/opt/homebrew/bin"), bins)
            self.assertIn(pathlib.Path("/usr/local/bin"), bins)
            self.assertIn(home / ".local" / "bin", bins)

            # Explicit XDG_* overrides still work on macOS when user opts in
            cfg_xdg, _, _ = plat.resolve_dirs(home, {"XDG_CONFIG_HOME": "/tmp/mac_xdg"})
            self.assertEqual(cfg_xdg, pathlib.Path("/tmp/mac_xdg/oksoko"))

        # resolve_paths accepts explicit platform_adapter cleanly
        mac_paths = resolve_paths(platform_adapter=MacOSPlatformAdapter(arch="arm64"))
        self.assertIn("Application Support", str(mac_paths.data_dir))

    def test_core_modules_do_not_bypass_platform_adapter_for_linux_primitives(self) -> None:
        """Ensure `fcntl` and `os.killpg` stay strictly encapsulated inside platform.py."""
        src_root = pathlib.Path(__file__).resolve().parents[1] / "src" / "oksoko"
        for py_file in src_root.rglob("*.py"):
            if py_file.name == "platform.py":
                continue
            text = py_file.read_text(encoding="utf-8")
            self.assertNotIn("import fcntl", text, f"Direct fcntl import found in {py_file}")
            self.assertNotIn("os.killpg", text, f"Direct os.killpg call found in {py_file}")


class TestSharedFileCreation(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX file creation")
    def test_a_file_that_somebody_else_creates_at_the_same_time_is_opened(self) -> None:
        path = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / "shared.lock"
        open_file, calls = os.open, []

        def race(*args, **options):
            calls.append(args[1])
            if len(calls) == 1:
                os.close(open_file(path, os.O_WRONLY | os.O_CREAT, 0o600))
                raise FileNotFoundError(2, "No such file or directory")
            return open_file(*args, **options)

        platform = MacOSPlatformAdapter()
        with patch("oksoko.platform.os.open", race):
            os.close(platform.open_nofollow(path, os.O_RDWR | os.O_CREAT))
            self.assertEqual(len(calls), 2)
            calls.clear()
            with self.assertRaises(FileNotFoundError):  # A plain read is not repeated.
                platform.open_nofollow(path, os.O_RDONLY)
        self.assertEqual(len(calls), 1)


class TestOwnProcessGroupGuard(unittest.TestCase):
    def test_terminate_process_group_never_signals_own_group(self) -> None:
        from unittest import mock

        for adapter in (LinuxPlatformAdapter(), MacOSPlatformAdapter()):
            with self.subTest(adapter=type(adapter).__name__), \
                    mock.patch("oksoko.platform.os.getpgrp", return_value=424242), \
                    mock.patch("oksoko.platform.os.killpg") as killpg:
                self.assertFalse(adapter.terminate_process_group(424242, grace_seconds=0.1))
                killpg.assert_not_called()


if __name__ == "__main__":
    unittest.main()
