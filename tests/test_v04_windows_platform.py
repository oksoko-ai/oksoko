"""Offline tests for the Windows paths, safety checks, and locking foundation."""

from __future__ import annotations

import errno
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import patch

from oksoko.config import resolve_paths
from oksoko.git_utils import _publish_move, _restore_move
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

    @unittest.skipUnless(os.name == "nt", "requires native Windows")
    def test_held_directory_cannot_be_replaced_during_a_move_in_it(self) -> None:
        project = self.root / "project"
        for name in ("journal", "docs"):
            (project / name).mkdir(parents=True)
        source = project / "journal" / "new.txt"
        source.write_text("fixture")
        with self.platform.hold_directory(source.parent), self.platform.hold_directory(project / "docs"):
            for path in (project / "docs", project):
                with self.assertRaises(PermissionError):
                    path.rename(self.root / "elsewhere")
            _publish_move(source, project / "docs" / "new.txt")
        self.assertEqual((project / "docs" / "new.txt").read_text(), "fixture")
        project.rename(self.root / "elsewhere")
        with self.assertRaises(FileNotFoundError):
            with self.platform.hold_directory(project):
                pass

    @unittest.skipIf(os.name == "nt", "the native move is tested above")
    def test_windows_move_compares_the_directories_while_they_are_held(self) -> None:
        source, target = self.root / "journal" / "new.txt", self.root / "docs" / "new.txt"
        for path in (source, target):
            path.parent.mkdir()
        source.write_text("fixture")
        calls = []

        @contextmanager
        def hold(path):
            calls.append(f"hold {path.name}")
            yield
            calls.append(f"release {path.name}")

        platform = SimpleNamespace(verified_acl=lambda path, private: calls.append(f"acl {path.name}"),
                                   lstat=lambda path: calls.append("lstat"), hold_directory=hold)
        with patch("oksoko.git_utils.os.name", "nt"), patch("oksoko.git_utils.get_platform", return_value=platform), \
                patch("oksoko.git_utils._require_directories", side_effect=lambda expected: calls.append("compare")), \
                patch("oksoko.git_utils._publish_move", side_effect=lambda *paths: calls.append("move")):
            _restore_move(self.root, source, target, {self.root: "1:1"})
        self.assertEqual(calls, ["acl journal", "acl docs", "hold journal", "hold docs", "compare", "lstat", "move",
                                 "release docs", "release journal"])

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
import zoneinfo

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

    def test_windows_readonly_store_opens_checkpointed_db_and_keeps_immutable_wal_guard(self) -> None:
        from oksoko.store import StateStore, StoreError

        db_path = self.root / "state.db"
        store = StateStore(db_path)
        self.assertEqual(store.list_tasks(), [])
        wal_path = db_path.with_name(db_path.name + "-wal")
        self.assertFalse(wal_path.exists())

        with patch("oksoko.store.get_platform", return_value=self.platform):
            readonly = StateStore(db_path, read_only=True)
            self.assertEqual(readonly.list_tasks(), [])

            wal_path.write_bytes(b"synthetic-wal")
            try:
                with self.assertRaisesRegex(StoreError, "Windows read-only state requires an immutable, checkpointed database"):
                    StateStore(db_path, immutable=True)
            finally:
                wal_path.unlink(missing_ok=True)

    @unittest.skipUnless(os.name == "nt", "requires native Windows")
    def test_windows_mcp_serve_readonly_lists_five_tools(self) -> None:
        import json

        source = Path(__file__).resolve().parents[1] / "src"
        with tempfile.TemporaryDirectory(dir=os.environ["LOCALAPPDATA"]) as local_base:
            base = Path(local_base).resolve()
            project = base / "proj"
            project.mkdir()
            home = base / "oksoko-home"
            home.mkdir()
            env = {**os.environ, "PYTHONPATH": str(source), "OKSOKO_HOME": str(home)}
            init = subprocess.run(
                [sys.executable, "-B", "-m", "oksoko", "--project", str(project), "--json",
                 "init", "--workspace-type", "general_chat", "--allow", "claude,codex",
                 "--auto-failover", "off", "--auto-resume", "off"],
                env=env, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(init.returncode, 0, init.stderr)
            payload = (
                '{"jsonrpc":"2.0","id":1,"method":"initialize"}\n'
                '{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n'
            )
            mcp = subprocess.run(
                [sys.executable, "-B", "-m", "oksoko", "--project", str(project), "mcp-serve", "--read-only"],
                input=payload, env=env, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(mcp.returncode, 0, mcp.stderr)
            responses = [json.loads(line) for line in mcp.stdout.splitlines() if line.strip()]
            tools = {tool["name"] for tool in responses[1]["result"]["tools"]}
            self.assertEqual(tools, {"oksoko_status", "oksoko_quota", "oksoko_trace", "oksoko_route_explain", "oksoko_read_memory"})

    def test_windows_open_verified_file_treats_parent_directory_as_ancestor(self) -> None:
        from contextlib import contextmanager
        from oksoko import _windows

        target = self.root / ".claude.json"
        target.write_text("{}", encoding="utf-8")
        pinned_calls: list[tuple[Path, dict[str, object]]] = []
        leaf_acl_calls: list[tuple[int, dict[str, object]]] = []

        @contextmanager
        def fake_pinned(path: Path, **kwargs: object):
            pinned_calls.append((path, kwargs))
            yield b""

        def fake_private_acl(handle: int, **kwargs: object) -> bytes:
            leaf_acl_calls.append((handle, kwargs))
            return b""

        fake_msvcrt = type("FakeMsvcrt", (), {"open_osfhandle": staticmethod(lambda _h, _f: 99)})()
        with patch.object(_windows, "_pinned_path", side_effect=fake_pinned), \
                patch.object(_windows, "_private_acl", side_effect=fake_private_acl), \
                patch.object(_windows, "kernel", return_value=lambda *args: 42), \
                patch("oksoko.platform.get_platform", return_value=self.platform), \
                patch.object(self.platform, "canonical_state_path", side_effect=lambda p: p), \
                patch.object(self.platform, "lstat", side_effect=Path.lstat), \
                patch.object(os, "O_BINARY", 0, create=True), \
                patch.dict(sys.modules, {"msvcrt": fake_msvcrt}):
            fd = _windows.open_verified_file(target, os.O_RDONLY)
        self.assertEqual(fd, 99)
        self.assertEqual(pinned_calls, [(target.parent, {"ancestor_only": True})])
        self.assertEqual(leaf_acl_calls, [(42, {"private": True})])

    def test_windows_update_attempt_pid_uses_managed_job_without_getsid(self) -> None:
        from oksoko import store as store_module
        from oksoko.models import Mode, Role, TaskStatus
        from oksoko.store import StateStore, StoreError

        db_path = self.root / "state.db"
        project_dir = self.root / "project"
        project_dir.mkdir()
        store = StateStore(db_path)
        project = store.register_project(project_dir, allowed_providers=["codex"])
        session = store.create_director_session(project.project_id, "codex", Mode.SOLO)
        task, _ = store.create_task(
            project_id=project.project_id,
            session_id=session.session_id,
            director_provider="codex",
            assigned_provider="codex",
            role=Role.DIRECTOR,
            mode=Mode.SOLO,
            description="inspect",
            working_dir=str(project_dir),
            idempotency_key="win-job-pid",
        )
        store.transition_task(
            task.task_id,
            TaskStatus.RUNNING,
            expected_session_id=session.session_id,
            expected_fencing_token=session.fencing_token,
        )
        attempt_id = store.record_attempt_start(task.task_id, session.session_id, "codex", 1, None)

        fake_platform = WindowsPlatform()
        fake_platform._jobs[4321] = ("windows:filetime:999", object())
        with patch.object(store_module, "get_platform", return_value=fake_platform), \
                patch.object(fake_platform, "process_start_id", return_value="windows:filetime:999"), \
                patch.object(fake_platform, "lstat", side_effect=Path.lstat), \
                patch.object(fake_platform, "verify_owned_path", return_value=True), \
                patch.object(os, "getsid", side_effect=AttributeError("no getsid on Windows"), create=True):
            # Unattached PID must fail closed with StoreError (never AttributeError).
            with self.assertRaises(StoreError):
                store.update_attempt_pid(attempt_id, 9999, pgid=9999)
            # Attached managed Job Object PID succeeds.
            store.update_attempt_pid(attempt_id, 4321, pgid=4321)

        with patch.object(store_module, "get_platform", return_value=fake_platform), \
                patch.object(fake_platform, "lstat", side_effect=Path.lstat), \
                patch.object(fake_platform, "verify_owned_path", return_value=True):
            conn = store._connect()
            try:
                row = conn.execute(
                    "SELECT pid, pgid, process_start_id FROM attempts WHERE attempt_id = ?",
                    (attempt_id,),
                ).fetchone()
            finally:
                conn.close()
        self.assertEqual((row["pid"], row["pgid"], row["process_start_id"]), (4321, 4321, "windows:filetime:999"))

    def test_windows_pinned_path_share_delete_applies_only_to_leaf(self) -> None:
        from oksoko import _windows

        target = self.root / "state.db-wal"
        target.write_bytes(b"wal")
        share_modes: list[tuple[str, int]] = []

        def fake_kernel(name: str, _result, *_arguments):
            if name == "CreateFileW":
                def create_file(entry_path, _access, share_mode, *_rest):
                    share_modes.append((str(entry_path), int(share_mode)))
                    return 77
                return create_file
            if name == "GetFileInformationByHandleEx":
                def get_info(_handle, _info_class, attributes, _size):
                    attributes[0] = 0
                    return 1
                return get_info
            if name == "CloseHandle":
                return lambda _handle: 1
            raise AssertionError(name)

        with patch.object(_windows, "kernel", side_effect=fake_kernel), \
                patch.object(_windows, "_private_acl", return_value=b"acl"), \
                patch("oksoko.platform.get_platform", return_value=self.platform), \
                patch.object(self.platform, "canonical_state_path", side_effect=lambda p: p), \
                patch.object(self.platform, "lstat", side_effect=Path.lstat):
            acl = _windows.verified_acl(target, share_delete=True)

        self.assertEqual(acl, b"acl")
        self.assertTrue(len(share_modes) >= 2)
        for entry_path, mode in share_modes[:-1]:
            self.assertEqual(mode, 3, f"ancestor {entry_path} must not allow FILE_SHARE_DELETE")
        self.assertEqual(share_modes[-1], (str(target), 7))

    def test_windows_store_connect_handles_transient_wal_sidecar_and_rejects_unsafe_wal(self) -> None:
        from oksoko import store as store_module
        from oksoko.store import StateStore, StoreError

        db_path = self.root / "state.db"
        store = StateStore(db_path)
        wal_path = db_path.with_name("state.db-wal")
        wal_path.write_bytes(b"wal")

        calls: list[tuple[str, bool]] = []

        def verify_sidecar_unlinked(path: Path, info: os.stat_result, *, share_delete: bool = False) -> bool:
            calls.append((path.name, share_delete))
            if path == wal_path:
                # Simulate SQLite checkpoint unlinking state.db-wal mid-verification.
                wal_path.unlink(missing_ok=True)
                return False
            return True

        fake_platform = WindowsPlatform()
        with patch.object(store_module, "get_platform", return_value=fake_platform), \
                patch.object(fake_platform, "lstat", side_effect=Path.lstat), \
                patch.object(fake_platform, "verify_owned_path", side_effect=verify_sidecar_unlinked):
            conn = store._connect()
            conn.close()

        self.assertIn(("state.db", False), calls)
        self.assertIn(("state.db-wal", True), calls)

        # A persistent WAL sidecar that fails ACL verification must still fail closed.
        wal_path.write_bytes(b"unsafe-wal")

        def reject_wal(path: Path, info: os.stat_result, *, share_delete: bool = False) -> bool:
            return path != wal_path

        with patch.object(store_module, "get_platform", return_value=fake_platform), \
                patch.object(fake_platform, "lstat", side_effect=Path.lstat), \
                patch.object(fake_platform, "verify_owned_path", side_effect=reject_wal):
            with self.assertRaises(StoreError):
                store._connect()
