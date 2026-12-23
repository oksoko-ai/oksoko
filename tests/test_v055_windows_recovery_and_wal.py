"""Deterministic regression tests for Windows recovery and SQLite sidecars."""

from __future__ import annotations

import ctypes
import os
import re
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from oksoko import _windows, windows_install
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import CodexAdapter
from oksoko.platform import LinuxPlatformAdapter, UnsafePathError, WindowsPlatform
from oksoko.store import StateStore, StoreError, is_managed_worker_readonly

ROOT = Path(__file__).resolve().parents[1]


class WindowsCrashRecoveryTests(unittest.TestCase):
    def test_attempt_recovery_without_supervisor_job(self):
        platform = WindowsPlatform()
        expected = "windows:filetime:123"
        cases = (
            ("dead", False, None, True),
            ("exited during lookup", True, None, True),
            ("recycled", True, "windows:filetime:124", True),
            ("matching", True, expected, False),
            ("ambiguous", True, "windows:filetime:0", False),
            ("query error", True, PermissionError("access denied"), False),
        )
        for label, alive, current, result in cases:
            lookup_result = {"side_effect": current} if isinstance(current, OSError) else {"return_value": current}
            for verify_only in (False, True):
                with (
                    self.subTest(label=label, verify_only=verify_only),
                    patch.object(platform, "is_pid_alive", return_value=alive),
                    patch.object(platform, "process_start_id", **lookup_result) as lookup,
                    patch.object(platform, "terminate_process_group") as terminate,
                ):
                    self.assertIs(platform.verify_or_stop_attempt(1234, expected, 0, verify_only=verify_only), result)
                    if not alive:
                        lookup.assert_not_called()
                    terminate.assert_not_called()

    def test_missing_or_invalid_recorded_identity_cannot_prove_shutdown(self):
        platform = WindowsPlatform()
        for expected in (None, "windows:filetime:0", "windows:filetime:18446744073709551616", "linux:123"):
            with self.subTest(expected=expected), patch.object(platform, "is_pid_alive") as alive:
                self.assertFalse(platform.verify_or_stop_attempt(1234, expected, 0, verify_only=True))
                alive.assert_not_called()

    def test_native_identity_query_distinguishes_disappearance_from_access_denied(self):
        platform = WindowsPlatform()
        for code, result in ((87, True), (5, False)):
            with self.subTest(winerror=code), (
                patch("oksoko.platform.os", SimpleNamespace(name="nt"))
            ), patch.object(platform, "is_pid_alive", return_value=True), (
                patch.object(_windows, "kernel", return_value=lambda *_args: None)
            ), patch.object(ctypes, "get_last_error", return_value=code, create=True), (
                patch.object(ctypes, "WinError", return_value=PermissionError(code), create=True)
            ):
                self.assertIs(
                    platform.verify_or_stop_attempt(1234, "windows:filetime:123", 0, verify_only=True), result,
                )


class ManagedCheckRaceTests(unittest.TestCase):
    """The panel can commit while a command checks for a running worker."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.root / "state.db"
        self.write("CREATE TABLE sessions (session_id, role)",
                   "CREATE TABLE attempts (session_id, status, pid, pgid)",
                   "INSERT INTO sessions VALUES ('s', 'worker')")
        platform = WindowsPlatform()
        self.enterContext(patch("oksoko.store.get_platform", return_value=platform))
        self.lstat = self.enterContext(patch.object(platform, "lstat", side_effect=Path.lstat))
        self.enterContext(patch("oksoko.store.has_managed_worker_marker", return_value=False))
        self.reads = 0

    def write(self, *statements):
        with closing(sqlite3.connect(self.db)) as conn:
            for statement in statements:
                conn.execute(statement)
            conn.commit()

    def check(self, *statements, writes=1, wait=5.0):
        """Commit statements during the first reads of the check."""
        connect = sqlite3.connect

        def interrupted(*args, **kwargs):
            conn = connect(*args, **kwargs)
            self.reads += 1
            if self.reads <= writes:
                with closing(connect(self.db)) as writer:
                    for statement in statements:
                        writer.execute(statement)
                    writer.commit()
                info = self.db.stat()
                os.utime(self.db, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
            return conn

        with patch("oksoko.store.sqlite3.connect", side_effect=interrupted), \
                patch("oksoko.store.MANAGED_CHECK_WAIT_SECONDS", wait):
            return is_managed_worker_readonly(self.db)

    def test_retries_a_read_that_overlaps_a_commit(self):
        self.assertFalse(self.check("INSERT INTO sessions VALUES ('other', 'director')"))
        self.assertEqual(self.reads, 2)

    def test_retry_sees_a_worker_started_by_that_commit(self):
        self.assertTrue(self.check("INSERT INTO attempts VALUES ('s', 'running', 1, 1)"))
        self.assertEqual(self.reads, 2)

    def test_database_that_never_settles_is_still_refused(self):
        with self.assertRaisesRegex(StoreError, "stable, checkpointed Oksoko database"):
            self.check("INSERT INTO sessions VALUES ('other', 'director')", writes=10_000, wait=0.2)
        self.assertGreater(self.reads, 1)

    def test_check_without_state_writes_refuses_a_lasting_wal(self):
        self.db.with_name("state.db-wal").write_bytes(b"live")
        with patch("oksoko.store.MANAGED_CHECK_WAIT_SECONDS", 0.1), \
                self.assertRaisesRegex(StoreError, "stable, checkpointed Oksoko database"):
            is_managed_worker_readonly(self.db, no_state_writes=True)
        self.assertEqual({path.name for path in self.root.iterdir()}, {"state.db", "state.db-wal"})

    def test_checkpointed_check_refuses_unsafe_database_without_sleeping(self):
        cases = (
            SimpleNamespace(st_mode=stat.S_IFDIR, st_nlink=1),
            SimpleNamespace(st_mode=stat.S_IFREG, st_nlink=2),
        )
        for info in cases:
            self.assert_checkpointed_check_fails_immediately(info, "unsafe Oksoko database")

    def test_checkpointed_check_refuses_stat_errors_without_sleeping(self):
        for error in (FileNotFoundError("database disappeared"), PermissionError("access denied")):
            self.assert_checkpointed_check_fails_immediately(error, "stable, checkpointed Oksoko database")

    def assert_checkpointed_check_fails_immediately(self, failure, message):
        parent, database = self.root.lstat(), self.db.lstat()
        for after_query in (False, True):
            with self.subTest(failure=failure, after_query=after_query), patch("oksoko.store.time.sleep") as sleep:
                self.lstat.side_effect = [parent, database, database, failure] if after_query else [
                    parent, database, failure,
                ]
                with self.assertRaisesRegex(StoreError, message):
                    is_managed_worker_readonly(self.db, no_state_writes=True)
                sleep.assert_not_called()


class SidecarVerificationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.root / "state.db"
        self.db.touch()
        self.wal = self.root / "state.db-wal"
        self.store = StateStore.__new__(StateStore)
        self.store.db_path = self.db
        self.store._create = False
        self.store._read_only = self.store._immutable = False
        self.open_database = self.enterContext(patch("oksoko.store.sqlite3.connect"))

    def windows_platform(self):
        platform = WindowsPlatform()
        self.enterContext(patch("oksoko.store.get_platform", return_value=platform))
        self.enterContext(patch.object(platform, "lstat", side_effect=Path.lstat))
        return platform

    def test_windows_retries_transient_acl_probes(self):
        self.wal.touch()
        platform = self.windows_platform()
        errors = [self.winerror(code) for code in (2, 3, 5, 32, 33)]

        def acl(path, *, share_delete=False):
            if path == self.wal:
                self.assertTrue(share_delete)
                if errors:
                    raise errors.pop(0)
            return b"acl"

        with patch.object(platform, "verified_acl", side_effect=acl) as verify, patch("oksoko.platform.time.sleep") as sleep:
            self.store._connect()
        self.open_database.assert_called_once()
        self.assertEqual([call.args[0] for call in verify.call_args_list].count(self.wal), 6)
        self.assertEqual(sleep.call_count, 5)

    def test_windows_wal_is_optional_when_removed_during_verification(self):
        self.wal.touch()
        platform = self.windows_platform()

        def acl(path, *, share_delete=False):
            if path == self.wal:
                self.wal.unlink()
                raise self.winerror(5)
            return b"acl"

        with patch.object(platform, "verified_acl", side_effect=acl), patch("oksoko.platform.time.sleep"):
            self.store._connect()
        self.open_database.assert_called_once()

    def test_windows_retries_lstat_sharing_errors_with_a_fixed_limit(self):
        self.wal.touch()
        platform = self.windows_platform()

        def lstat(path):
            if path == self.wal:
                raise self.winerror(32)
            return path.lstat()

        with patch.object(platform, "lstat", side_effect=lstat) as lookup, (
            patch.object(platform, "verified_acl", return_value=b"acl")
        ), patch("oksoko.platform.time.sleep") as sleep:
            with self.assertRaisesRegex(StoreError, r"Cannot verify Windows SQLite sidecar: .*state.db-wal"):
                self.store._connect()
        self.assertEqual([call.args[0] for call in lookup.call_args_list].count(self.wal), 8)
        self.assertEqual(sleep.call_count, 7)
        self.assertLessEqual(sum(call.args[0] for call in sleep.call_args_list), 1)
        self.open_database.assert_not_called()

    def test_windows_rejects_unsafe_acl_immediately(self):
        self.wal.touch()
        platform = self.windows_platform()

        def acl(path, *, share_delete=False):
            if path == self.wal:
                raise UnsafePathError("unverified principal: S-1-1-0")
            return b"acl"

        with patch.object(platform, "verified_acl", side_effect=acl) as verify, patch("oksoko.platform.time.sleep") as sleep:
            with self.assertRaisesRegex(StoreError, r"Unsafe Windows state database file: .*state.db-wal.*S-1-1-0"):
                self.store._connect()
        self.assertEqual([call.args[0] for call in verify.call_args_list].count(self.wal), 1)
        sleep.assert_not_called()
        self.open_database.assert_not_called()

    @staticmethod
    def winerror(code):
        error = OSError("simulated Win32 error")
        error.winerror = code
        return error

    @unittest.skipUnless(os.name == "posix", "requires POSIX file modes and ownership")
    def test_posix_checks_every_sidecar(self):
        platform = LinuxPlatformAdapter()
        for suffix in ("-wal", "-shm", "-journal"):
            path = self.db.with_name(self.db.name + suffix)
            with self.subTest(suffix=suffix), patch("oksoko.store.get_platform", return_value=platform):
                path.touch(mode=0o600)
                self.store._connect()
                for mode in (0o620, 0o602):
                    path.chmod(mode)
                    with self.assertRaisesRegex(StoreError, "Unsafe state database sidecar"):
                        self.store._connect()
                path.chmod(0o600)
                with patch.object(platform, "is_owned_by_current_user", return_value=False):
                    with self.assertRaisesRegex(StoreError, "Unsafe state database sidecar"):
                        self.store._connect()
                link = self.root / "hardlink"
                link.hardlink_to(path)
                with self.assertRaisesRegex(StoreError, "Unsafe state database sidecar"):
                    self.store._connect()
                link.unlink()
                path.unlink()
                path.symlink_to(self.db)
                with self.assertRaisesRegex(StoreError, "Unsafe state database sidecar"):
                    self.store._connect()
                path.unlink()
                path.mkdir()
                with self.assertRaisesRegex(StoreError, "Unsafe state database sidecar"):
                    self.store._connect()
                path.rmdir()
        self.assertEqual(self.open_database.call_count, 3)

    @unittest.skipUnless(os.name == "posix", "requires POSIX file modes and ownership")
    def test_posix_ignores_sidecar_disappearing_at_lstat(self):
        self.wal.touch(mode=0o600)
        platform = LinuxPlatformAdapter()

        def lstat(path):
            if path == self.wal:
                path.unlink()
            return path.lstat()

        with patch("oksoko.store.get_platform", return_value=platform), patch.object(platform, "lstat", side_effect=lstat):
            self.store._connect()
        self.open_database.assert_called_once()


class CapabilityAclTests(unittest.TestCase):
    CAPABILITY = (
        "S-1-15-3-1024-3557520199-3666692283-3112367039-3524159787-"
        "2791857073-3163583606-3692855932-1779657839"
    )
    OWNER = "S-1-5-21-1000"

    def check_path(self, sid, *, ancestor=False, flags=0, owner=OWNER, private=True, mask=0x001F01FF):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        leaf = root / "state.db-wal"
        leaf.touch()
        offending = root if ancestor else leaf
        owner_id = ctypes.create_string_buffer(b"OWNER123", 8)
        other_id = ctypes.create_string_buffer(b"OTHERSID", 8)
        ace = struct.pack("<BBHI8s", 0, flags, 16, mask, b"ACESID12")
        dacl = ctypes.create_string_buffer(struct.pack("<BBHHH", 2, 0, 24, 1, 0) + ace)
        empty_dacl = ctypes.create_string_buffer(struct.pack("<BBHHH", 2, 0, 8, 0, 0))
        active_handle = 2

        def security_info(handle, _kind, _requested, owner_out, _group, dacl_out, _sacl, descriptor_out):
            owner_out._obj.value = ctypes.addressof(other_id if handle == active_handle and owner != self.OWNER else owner_id)
            dacl_out._obj.value = ctypes.addressof(dacl if handle == active_handle else empty_dacl)
            descriptor_out._obj.value = dacl_out._obj.value
            return 0

        def equal_sid(left, right):
            address = left.value if isinstance(left, ctypes.c_void_p) else left
            return address == right

        def get_ace(acl, _index, out):
            out._obj.value = acl.value + 8
            return True

        def convert_sid(pointer, out):
            out._obj.value = owner if pointer == ctypes.addressof(other_id) else sid
            return True

        win32 = {
            "CreateFileW": lambda name, *_args: active_handle if Path(name) == offending else 1,
            "GetFileInformationByHandleEx": lambda *_args: True,
            "CloseHandle": lambda _handle: True,
            "LocalFree": lambda _pointer: None,
            "GetSecurityInfo": security_info,
            "EqualSid": equal_sid,
            "GetAce": get_ace,
            "ConvertSidToStringSidW": convert_sid,
        }
        trusted = [ctypes.addressof(owner_id)]
        platform = WindowsPlatform()
        with patch.object(_windows, "kernel", side_effect=lambda name, *_args: win32[name]), (
            patch.object(_windows, "_security_api", side_effect=lambda name, *_args: win32[name])
        ), patch.object(_windows, "_trusted_sids", return_value=nullcontext((trusted,) * 4)), (
            patch("oksoko.platform.get_platform", return_value=platform)
        ), patch.object(platform, "lstat", side_effect=Path.lstat):
            try:
                _windows.verified_acl(leaf, private=private)
            except UnsafePathError as exc:
                self.assertIn(str(offending), str(exc))
                raise

    def test_capability_grants_on_ancestors_and_inherited_by_leaves(self):
        self.check_path(self.CAPABILITY, ancestor=True)
        self.check_path(self.CAPABILITY, flags=0x10)

    def test_explicit_leaf_capability_grant_is_rejected(self):
        with self.assertRaisesRegex(UnsafePathError, self.CAPABILITY):
            self.check_path(self.CAPABILITY)

    def test_inherited_grants_to_untrusted_principals_include_sid_and_path(self):
        for sid in ("S-1-1-0", "S-1-5-32-545", "S-1-5-11", "S-1-5-21-1001", "S-1-15-2-1024"):
            for ancestor in (False, True):
                with self.subTest(sid=sid, ancestor=ancestor), self.assertRaisesRegex(UnsafePathError, sid):
                    self.check_path(sid, flags=0x10, ancestor=ancestor)

    def test_capability_exception_requires_a_verified_owner(self):
        with self.assertRaisesRegex(UnsafePathError, "unverified owner: S-1-5-21-1001"):
            self.check_path(self.CAPABILITY, flags=0x10, owner="S-1-5-21-1001")


class WindowsDiscoveryAndInstallerTests(unittest.TestCase):
    def test_candidate_dirs_include_winget_with_or_without_localappdata(self):
        home = Path.cwd() / "home"
        local = home / "custom-local"
        platform = WindowsPlatform()
        for env, base in (({}, home / "AppData" / "Local"), ({"LOCALAPPDATA": str(local)}, local)):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                self.assertIn(base / "Microsoft" / "WinGet" / "Links", platform.candidate_bin_dirs(home))

    def test_adapters_discover_winget_executables_before_path_refresh(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        links = home / "Microsoft" / "WinGet" / "Links"
        links.mkdir(parents=True)
        with (
            patch.dict(os.environ, {"LOCALAPPDATA": str(home)}),
            patch.object(Path, "home", return_value=home),
            patch("oksoko.adapters.base.get_platform", return_value=WindowsPlatform()),
            patch("oksoko.adapters.base.find_executable_on_path", return_value=None),
        ):
            for adapter in (CodexAdapter(), ClaudeAdapter()):
                executable = links / f"{adapter.binary_name}.exe"
                executable.touch()
                with self.subTest(binary=adapter.binary_name):
                    self.assertEqual(adapter._find_binary(), str(executable))

    def test_powershell_forwards_install_dir_to_installer_without_changing_localappdata(self):
        install = (ROOT / "scripts" / "install.ps1").read_text(encoding="utf-8")
        helper = (ROOT / "scripts" / "windows-python.ps1").read_text(encoding="utf-8")
        self.assertIn("[string]$InstallDir", install)
        self.assertIn("-InstallDir $InstallDir", install)
        self.assertIn("GetUnresolvedProviderPathFromPSPath($InstallDir)", helper)
        entry = re.search(r"(?ms)^    \$entry = @'\n(.*?)^'@$", helper)[1]
        local = Path.cwd() / "Local AppData"
        custom = Path.cwd() / "Custom install"
        for args, kwargs in (([], {}), ([str(custom)], {"install_dir": custom})):
            with self.subTest(args=args), patch.dict(os.environ, {"LOCALAPPDATA": str(local)}), (
                patch.object(sys, "argv", ["-c", str(ROOT / "src"), "install", "none", *args])
            ), patch.object(sys, "path", sys.path.copy()), patch.object(windows_install, "run") as run:
                exec(compile(entry, "windows-python.ps1 embedded Python", "exec"), {})
                run.assert_called_once_with("install", **kwargs)
                self.assertEqual(os.environ["LOCALAPPDATA"], str(local))
                self.assertEqual(windows_install.wrapper_path(), local / "oksoko" / "bin" / "oksoko.cmd")
                self.assertEqual(windows_install.wrapper_path(custom), custom / "bin" / "oksoko.cmd")

    @unittest.skipUnless(os.name == "nt", "requires native Windows PowerShell and ACLs")
    def test_install_and_uninstall_ps1_use_the_custom_root(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=os.environ["LOCALAPPDATA"]))).resolve()
        custom = root / "Custom install & tools"
        powershell = Path(os.environ["SystemRoot"]) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        result = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(ROOT / "scripts" / "install.ps1"), "-InstallDir", str(custom)],
            check=False, capture_output=True, text=True, errors="replace", timeout=30,
            env={**os.environ, "OKSOKO_HOME": str(root / "state-root"),
                 "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]},
        )
        self.assertEqual(result.returncode, 0, result)
        wrapper = custom / "bin" / "oksoko.cmd"
        _, source = windows_install.wrapper_paths(wrapper.read_bytes())
        self.assertEqual(Path(source), ROOT / "src")
        result = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(ROOT / "scripts" / "uninstall.ps1"), "-InstallDir", str(custom)],
            check=False, capture_output=True, text=True, errors="replace", timeout=30,
            env={**os.environ, "OKSOKO_HOME": str(root / "state-root"),
                 "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]},
        )
        self.assertEqual(result.returncode, 0, result)
        self.assertFalse(wrapper.exists())


if __name__ == "__main__":
    unittest.main()
