"""Offline regression tests for Claude status-line quota on Windows."""

from __future__ import annotations

import io
import json
import os
import stat
import tempfile
import unittest
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, patch

from oksoko import _windows, claude_statusline
from oksoko.adapters.base import AdapterDiscovery
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.config import SHARED_DEFAULT_STATUSLINE_STATE_ENV, resolve_paths
from oksoko.models import Availability, QuotaSnapshot
from oksoko.platform import UnsafePathError, WindowsPlatform, get_platform


NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
UNAVAILABLE = b"Claude quota unavailable\n"


class WindowsClaudeQuotaFixture:
    def setup_quota(self, local_app_data: Path) -> None:
        self.enterContext(patch.dict(os.environ, {
            "LOCALAPPDATA": str(local_app_data),
            "OKSOKO_HOME": "",
            SHARED_DEFAULT_STATUSLINE_STATE_ENV: "",
            "OKSOKO_CLAUDE_STATUSLINE_TTL_SECONDS": "300",
        }))
        self.state = resolve_paths().state_dir
        self.assertEqual(self.state, local_app_data / "oksoko" / "state")
        self.directory = self.state / "telemetry" / "claude"
        self.snapshot = self.directory / "default.json"
        self.lock_path = self.directory / ".rate-limit.lock"
        clock = self.enterContext(patch.object(claude_statusline, "datetime", wraps=datetime))
        clock.now.return_value = NOW
        self.enterContext(patch.object(claude_statusline, "utc_now_iso", return_value=NOW.isoformat()))
        adapter = ClaudeAdapter()
        self.discovery = self.enterContext(patch.object(ClaudeAdapter, "discover", return_value=AdapterDiscovery(
            provider="claude", installed=True, binary_path="claude.exe", version="2.1.232",
            authenticated=True, auth_method="claude.ai", capabilities=adapter.capabilities(),
        )))

    def write(self, used: int = 23, *, profile: str = "default") -> bytes:
        data = {
            "version": "2.1.232",
            "rate_limits": {
                "five_hour": {"used_percentage": used, "resets_at": int((NOW + timedelta(hours=1)).timestamp())},
            },
        }
        stdout = io.BytesIO()
        self.assertEqual(claude_statusline.write_statusline(
            profile, False, io.BytesIO(json.dumps(data).encode()), stdout,
        ), 0)
        return stdout.getvalue()

    def read(self) -> QuotaSnapshot:
        return claude_statusline.read_quota(self.state, ClaudeAdapter().default_profile(), now=NOW)

    def assert_available(self, snapshot: QuotaSnapshot, remaining: int) -> None:
        self.assertEqual(snapshot.availability, Availability.AVAILABLE)
        self.assertEqual(snapshot.source, "claude_statusline")
        self.assertEqual(snapshot.auth_profile, "default")
        self.assertEqual(snapshot.quota_pool, "anthropic:default")
        self.assertEqual([(window.name, window.remaining_pct) for window in snapshot.windows], [
            ("5h", remaining),
        ])


@unittest.skipIf(os.name == "nt", "simulates Windows on a POSIX host")
class SimulatedWindowsClaudeQuotaTests(WindowsClaudeQuotaFixture, unittest.TestCase):
    def setUp(self) -> None:
        import fcntl

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        platform = WindowsPlatform()
        self.enterContext(patch("oksoko.platform._DEFAULT_PLATFORM", platform))
        self.denied_acl = set()
        self.enterContext(patch.object(platform, "verified_acl", side_effect=self.verify_acl))
        self.pins = Counter()
        self.enterContext(patch.object(_windows, "_pinned_path", side_effect=self.pin))
        self.open_file = self.enterContext(patch.object(_windows, "open_verified_file", side_effect=self.open_verified))
        self.lock = self.enterContext(patch.object(platform, "lock_file",
                                                  side_effect=lambda stream: fcntl.flock(stream, fcntl.LOCK_EX)))
        self.unlock = self.enterContext(patch.object(platform, "unlock_file",
                                                    side_effect=lambda stream: fcntl.flock(stream, fcntl.LOCK_UN)))
        self.enterContext(patch.object(platform, "require_state_writes"))
        self.move = self.enterContext(patch.object(_windows, "move", side_effect=self.replace))
        self.setup_quota(self.root)
        for name in ("O_DIRECTORY", "O_NOFOLLOW", "getuid", "geteuid", "fchmod"):
            if hasattr(os, name):
                self.enterContext(patch.object(os, name))
                delattr(os, name)

    def verify_acl(self, path: Path) -> bytes:
        info = get_platform().lstat(path)
        if path.name.startswith(".snapshot-"):
            self.assertEqual(info.st_size, 0)
        if path in self.denied_acl or (path.name.startswith(".snapshot-") and ".snapshot-" in self.denied_acl):
            raise UnsafePathError("Unverified ACL")
        return b"verified ACL"

    @contextmanager
    def pin(self, path: Path, *, ancestor_only: bool = False):
        if not ancestor_only:
            get_platform().verified_acl(path)
        self.pins[path] += 1
        try:
            yield
        finally:
            self.pins[path] -= 1
            if not self.pins[path]:
                del self.pins[path]

    def open_verified(self, path: Path, flags: int, *, private: bool = True) -> int:
        self.assertIn(path.parent, self.pins)
        self.assertTrue(private)
        fd = os.open(path, flags, 0o600)
        try:
            get_platform().verified_acl(path)
        except BaseException:
            os.close(fd)
            raise
        return fd

    def replace(self, source: Path, target: Path, *, replace: bool) -> None:
        self.assertIn(target.parent, self.pins)
        self.assertTrue(replace)
        os.replace(source, target)

    def test_missing_snapshot_is_unknown_and_creates_no_state(self) -> None:
        quota = ClaudeAdapter().probe_quota()
        self.assertEqual(quota.availability, Availability.UNKNOWN)
        self.assertEqual(quota.source, "claude_statusline:missing")
        self.assertFalse(self.state.parent.exists())
        self.discovery.assert_called_once()

    def test_round_trip_and_replace(self) -> None:
        self.assertEqual(self.write(), b"5h 23%\n")
        self.assert_available(self.read(), 77)
        self.assertEqual(self.open_file.call_args_list, [
            call(self.lock_path, os.O_RDWR | os.O_CREAT, private=True),
            call(self.snapshot, os.O_RDONLY, private=True),
        ])
        self.assertEqual(self.write(68), b"5h 68%\n")
        self.assert_available(ClaudeAdapter().probe_quota(), 32)
        self.assertEqual(set(self.directory.iterdir()), {self.snapshot, self.lock_path})
        self.assertEqual(self.lock.call_count, 2)
        self.assertEqual(self.lock.call_args_list, self.unlock.call_args_list)
        self.assertFalse(self.pins)

    def test_directory_links_and_claude_config_paths_are_rejected(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        for directory in (self.state, self.directory.parent, self.directory):
            with self.subTest(directory=directory):
                directory.parent.mkdir(parents=True, exist_ok=True)
                directory.symlink_to(outside, target_is_directory=True)
                try:
                    self.assertEqual(self.read().source, "claude_statusline:invalid")
                    self.assertEqual(self.write(), UNAVAILABLE)
                    self.assertEqual(list(outside.iterdir()), [])
                finally:
                    directory.unlink()
        for home in (self.root / ".ClAuDe", self.root / "bad" / ".." / "other"):
            with self.subTest(home=home), patch.dict(os.environ, {"OKSOKO_HOME": str(home)}):
                self.assertEqual(self.write(), UNAVAILABLE)
                self.assertFalse(home.exists())

    def test_file_links_and_nonregular_targets_are_rejected(self) -> None:
        self.assertEqual(self.write(profile="other"), b"5h 23%\n")
        other = self.directory / "other.json"
        before = other.read_bytes()
        for link in (self.snapshot.symlink_to, lambda path: os.link(path, self.snapshot)):
            with self.subTest(link=link):
                link(other)
                try:
                    self.assertEqual(self.read().source, "claude_statusline:invalid")
                    self.assertEqual(self.write(), UNAVAILABLE)
                    self.assertEqual(other.read_bytes(), before)
                finally:
                    self.snapshot.unlink()
        self.snapshot.mkdir()
        self.assertEqual(self.read().source, "claude_statusline:invalid")
        self.assertEqual(self.write(), UNAVAILABLE)
        self.assertTrue(self.snapshot.is_dir())
        self.assertTrue(all(entry.args[0] == self.lock_path for entry in self.open_file.call_args_list))

    def test_nonsymlink_reparse_points_are_rejected(self) -> None:
        self.assertEqual(self.write(), b"5h 23%\n")
        real_lstat = Path.lstat
        for entry in (self.state.parent, self.directory, self.snapshot):
            with self.subTest(entry=entry):
                def with_reparse_point(path: Path):
                    info = real_lstat(path)
                    if path == entry:
                        return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                    return info

                with patch.object(Path, "lstat", with_reparse_point):
                    self.assertEqual(self.read().source, "claude_statusline:invalid")
                    self.assertEqual(self.write(68), UNAVAILABLE)
        self.assertTrue(all(entry.args[0] == self.lock_path for entry in self.open_file.call_args_list))
        self.move.assert_called_once()

    def test_acl_rejection_preserves_existing_snapshot_and_cleans_temp(self) -> None:
        self.assertEqual(self.write(), b"5h 23%\n")
        previous = self.snapshot.read_bytes()
        for path in (self.state, self.directory.parent, self.directory, self.snapshot, self.lock_path, ".snapshot-"):
            with self.subTest(path=path):
                self.denied_acl = {path}
                if path == self.lock_path:
                    self.assert_available(self.read(), 77)
                elif isinstance(path, Path):
                    self.assertEqual(self.read().source, "claude_statusline:invalid")
                self.assertEqual(self.write(68), UNAVAILABLE)
                self.assertEqual(self.snapshot.read_bytes(), previous)
                self.assertEqual(set(self.directory.iterdir()), {self.snapshot, self.lock_path})
        self.move.assert_called_once()

    def test_interrupted_replace_preserves_previous_snapshot(self) -> None:
        self.assertEqual(self.write(), b"5h 23%\n")
        self.move.side_effect = OSError("interrupted")
        self.assertEqual(self.write(68), UNAVAILABLE)
        self.assert_available(self.read(), 77)
        self.assertEqual(set(self.directory.iterdir()), {self.snapshot, self.lock_path})

    def test_oversized_snapshot_is_invalid(self) -> None:
        self.assertEqual(self.write(), b"5h 23%\n")
        self.snapshot.write_bytes(self.snapshot.read_bytes() + b" " * claude_statusline.MAX_BYTES)
        self.assertEqual(self.read().source, "claude_statusline:invalid")


@unittest.skipUnless(os.name == "nt", "requires native Windows ACL and file handles")
class NativeWindowsClaudeQuotaTests(WindowsClaudeQuotaFixture, unittest.TestCase):
    def setUp(self) -> None:
        local_app_data = self.enterContext(tempfile.TemporaryDirectory(dir=os.environ["LOCALAPPDATA"]))
        self.setup_quota(Path(local_app_data).resolve())

    def test_real_statusline_write_read_and_probe(self) -> None:
        self.assertEqual(ClaudeAdapter().probe_quota().source, "claude_statusline:missing")
        self.assertEqual(self.write(), b"5h 23%\n")
        self.assert_available(self.read(), 77)
        self.assert_available(ClaudeAdapter().probe_quota(), 77)
        self.assertEqual(self.write(68), b"5h 68%\n")
        self.assert_available(ClaudeAdapter().probe_quota(), 32)
        self.assertEqual(set(self.directory.iterdir()), {self.snapshot, self.lock_path})

    def test_real_hard_link_is_rejected(self) -> None:
        self.assertEqual(self.write(), b"5h 23%\n")
        link = self.directory / "alias.json"
        os.link(self.snapshot, link)
        self.assertEqual(ClaudeAdapter().probe_quota().source, "claude_statusline:invalid")
        self.assertEqual(self.write(68), UNAVAILABLE)
        link.unlink()
        self.assert_available(self.read(), 77)
