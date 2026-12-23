"""Offline native and simulated coverage for Windows managed execution and paths."""

from __future__ import annotations

import csv
import ctypes
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import Mock, patch

from oksoko import _windows, git_utils
from oksoko import platform as platform_module
from oksoko.adapters import context
from oksoko.config import GlobalConfig, load_global_config, resolve_paths, save_global_config
from oksoko.git_utils import GitError, capture_worktree_deliverable, create_isolated_worktree, restore_deliverable
from oksoko.mcp_server import _windows_mcp_command, render_integration_dry_run
from oksoko.platform import ProcessIdentity, UnsafePathError, WindowsPlatform, compare_process_identity
from oksoko.runner import ProcessRunner, _spawn_windows_gate
from oksoko.state_ownership import classify_state_root
from oksoko.store import LeaseConflictError, StateStore


def _remove_tree(path: Path) -> None:
    """Remove a test tree, clearing read-only attributes that block deletion on Windows."""

    def retry(function, target, error):
        error = error if isinstance(error, BaseException) else error[1]
        if not isinstance(error, PermissionError):
            raise error
        os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
        function(target)

    if not os.path.lexists(path):
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:
        shutil.rmtree(path, onerror=retry)


def _address(value) -> int:
    if isinstance(value, int):
        return value
    if isinstance(value, ctypes.c_void_p):
        return value.value
    return ctypes.addressof(value)


class WindowsAclTests(unittest.TestCase):
    """Simulated Win32 security calls; the real ACL test only runs on Windows."""

    def setUp(self) -> None:
        names = ("user", "token_owner", "system", "admins", "installer", "everyone", "owner_rights")
        # 8-byte stand-ins for SIDs; an ACCESS_ALLOWED_ACE is then exactly 16 bytes.
        self.sids = {name: ctypes.create_string_buffer(bytes([index + 1]) * 8, 8) for index, name in enumerate(names)}
        self.addr = {name: ctypes.addressof(sid) for name, sid in self.sids.items()}

    def check(self, owner: str, grants: list[str], *, ancestor: bool, mask: int = 0x001F01FF, flags: int = 0,
              private: bool = True, directory: bool = False) -> bytes:
        aces = b"".join(
            bytes([0, flags]) + (16).to_bytes(2, "little") + mask.to_bytes(4, "little") + self.sids[name].raw
            for name in grants
        )
        acl = ctypes.create_string_buffer(
            bytes([2, 0]) + (8 + len(aces)).to_bytes(2, "little") + len(grants).to_bytes(2, "little") + b"\0\0" + aces,
        )
        base = ctypes.addressof(acl)
        freed = []

        def security_api(name, _result, *_arguments):
            def invoke(*args):
                if name == "GetSecurityInfo":
                    self.assertEqual(args[1:3], (1, 5))  # SE_FILE_OBJECT, OWNER | DACL
                    args[3]._obj.value = self.addr[owner]
                    args[5]._obj.value = base
                    args[7]._obj.value = base
                    return 0
                if name == "EqualSid":
                    return ctypes.string_at(_address(args[0]), 8) == ctypes.string_at(_address(args[1]), 8)
                if name == "GetAce":
                    args[2]._obj.value = base + 8 + 16 * args[1]
                    return 1
                if name == "ConvertSidToStringSidW":
                    sid = ctypes.string_at(_address(args[0]), 8)
                    name_index = sid[0]
                    args[1]._obj.value = "S-1-1-0" if sid == self.sids["everyone"].raw else f"S-1-5-21-{name_index}"
                    return 1
                raise AssertionError(name)
            return invoke

        def kernel(name, _result, *_arguments):
            self.assertEqual(name, "LocalFree")
            return lambda descriptor: freed.append(descriptor.value) if isinstance(descriptor, ctypes.c_void_p) else None

        @contextmanager
        def trusted_sids(*, shared_directory=False):
            leaf_owners = [self.addr["user"], self.addr["token_owner"]]
            trusted_owners = [*leaf_owners, self.sids["system"], self.sids["admins"]]
            ancestor_owners = [*trusted_owners, self.addr["installer"]]
            owner_rights = self.addr["owner_rights"]
            owners = trusted_owners if shared_directory else leaf_owners
            yield owners, ancestor_owners, [*trusted_owners, owner_rights], [*ancestor_owners, owner_rights]

        try:
            with patch.object(_windows, "_security_api", side_effect=security_api), \
                    patch.object(_windows, "kernel", side_effect=kernel), \
                    patch.object(_windows, "_trusted_sids", trusted_sids):
                return _windows._private_acl(99, ancestor=ancestor, private=private, directory=directory)
        finally:
            self.assertEqual(freed, [base])

    def test_elevated_leaf_owner_and_trusted_installer_ancestor(self) -> None:
        acl = self.check("token_owner", ["user", "token_owner", "system", "admins"], ancestor=False)
        self.assertEqual(len(acl), 64)
        self.check("user", ["token_owner"], ancestor=False)
        self.check("installer", ["installer", "system", "admins"], ancestor=True)
        self.check("admins", ["installer"], ancestor=True)
        # Ancestors may let others create siblings and traverse.
        self.check("installer", ["everyone"], ancestor=True, mask=0x001200A9 | 0x4)

    def test_owner_rights_grant_with_verified_owner(self) -> None:
        for owner, ancestor in (("user", False), ("installer", True)):
            with self.subTest(owner=owner, ancestor=ancestor):
                acl = self.check(owner, ["owner_rights"], ancestor=ancestor, flags=0x03)
                self.assertEqual(len(acl), 16)

    def test_shared_directory_allows_system_and_admin_owners_but_rejects_owner_rights(self) -> None:
        for owner in ("system", "admins"):
            with self.subTest(owner=owner):
                acl = self.check(owner, ["owner_rights"], ancestor=False, private=False, directory=True)
                self.assertEqual(len(acl), 16)
        for owner in ("owner_rights", "installer"):
            with self.subTest(owner=owner), self.assertRaisesRegex(UnsafePathError, "unverified owner"):
                self.check(owner, ["owner_rights"], ancestor=False, private=False, directory=True)

    def test_unverified_owners_and_principals_are_rejected(self) -> None:
        for owner, grants, ancestor, message in (
            ("installer", ["user"], False, "unverified owner"),
            ("system", ["user"], False, "unverified owner"),
            ("everyone", ["user"], True, "unverified owner"),
            ("everyone", ["owner_rights"], False, "unverified owner"),
            ("owner_rights", ["owner_rights"], False, "unverified owner"),
            ("owner_rights", ["owner_rights"], True, "unverified owner"),
            ("user", ["installer"], False, "unverified principal"),
            ("user", ["everyone"], False, "unverified principal"),
            ("installer", ["everyone"], True, "unverified principal"),
        ):
            with self.subTest(owner=owner, grants=grants, ancestor=ancestor), \
                    self.assertRaisesRegex(UnsafePathError, message):
                self.check(owner, grants, ancestor=ancestor)

    def test_trusted_sids_query_token_and_free_converted_sids(self) -> None:
        token_sids = {1: self.addr["user"], 4: self.addr["token_owner"]}
        installer = self.addr["installer"]
        owner_rights = self.addr["owner_rights"]
        string_sids = {_windows.TRUSTED_INSTALLER_SID: installer, "S-1-3-4": owner_rights}
        calls = []

        def security_api(name, _result, *_arguments):
            def invoke(*args):
                calls.append((name, args[0] if name != "OpenProcessToken" else args[1]))
                if name == "OpenProcessToken":
                    self.assertEqual(args[1], 0x0008)
                    args[2]._obj.value = 77
                    return 1
                if name == "GetTokenInformation":
                    self.assertEqual(args[0].value, 77)
                    if args[2] is None:
                        args[4]._obj.value = 16
                        return 0
                    ctypes.c_void_p.from_buffer(args[2]).value = token_sids[args[1]]
                    return 1
                if name == "CreateWellKnownSid":
                    args[2].value = bytes([args[0]])
                    return 1
                if name == "ConvertStringSidToSidW":
                    args[1]._obj.value = string_sids[args[0]]
                    return 1
                raise AssertionError(name)
            return invoke

        def kernel(name, _result, *_arguments):
            def invoke(*args):
                calls.append((name, args[0] if args else None))
                return 1
            return invoke

        with patch.object(_windows, "_security_api", side_effect=security_api), \
                patch.object(_windows, "kernel", side_effect=kernel):
            for shared_directory in (False, True):
                with self.subTest(shared_directory=shared_directory):
                    calls.clear()
                    with _windows._trusted_sids(shared_directory=shared_directory) as (
                        leaf_owners, ancestor_owners, leaf_aces, ancestor_aces,
                    ):
                        self.assertEqual(ancestor_owners[:2], [self.addr["user"], self.addr["token_owner"]])
                        self.assertEqual([sid.value for sid in ancestor_owners[2:4]], [bytes([22]), bytes([26])])
                        self.assertEqual(ancestor_owners[4:], [installer])
                        self.assertEqual(leaf_owners, ancestor_owners[:4 if shared_directory else 2])
                        self.assertEqual(leaf_aces, [*ancestor_owners[:4], owner_rights])
                        self.assertEqual(ancestor_aces, [*ancestor_owners, owner_rights])
                    self.assertCountEqual([sid for name, sid in calls if name == "ConvertStringSidToSidW"], string_sids)
                    self.assertEqual([name for name, _ in calls if name == "GetTokenInformation"],
                                     ["GetTokenInformation"] * 4)
                    self.assertCountEqual([sid.value for name, sid in calls if name == "LocalFree"], [installer, owner_rights])
                    self.assertEqual(calls[-1][0], "CloseHandle")


class WindowsJobTests(unittest.TestCase):
    def test_job_configuration_assignment_accounting_and_close(self) -> None:
        calls = []

        def api(name, _result, *_arguments):
            def invoke(*args):
                calls.append((name, args[:2]))
                if name == "CreateJobObjectW":
                    return 42
                if name == "SetInformationJobObject":
                    self.assertEqual(args[1], 9)
                    limits = ctypes.cast(args[2], ctypes.POINTER(_windows._ExtendedLimits)).contents
                    self.assertEqual(limits.basic.flags, 0x2000)
                if name == "QueryInformationJobObject":
                    ctypes.cast(args[2], ctypes.POINTER(_windows._Accounting)).contents.active = 1
                return 1
            return invoke

        with patch.object(_windows, "kernel", side_effect=api):
            job = _windows.Job()
            job.assign(51)
            self.assertTrue(job.is_alive())
            job.terminate()
            job.close()
        self.assertEqual(calls, [
            ("CreateJobObjectW", (None, None)), ("SetInformationJobObject", (42, 9)),
            ("AssignProcessToJobObject", (42, 51)), ("QueryInformationJobObject", (42, 1)),
            ("TerminateJobObject", (42, 125)), ("CloseHandle", (42,)),
        ])

    def test_job_process_id_list_grows_on_more_data(self) -> None:
        item = ctypes.sizeof(ctypes.c_size_t)
        sizes = []

        def api(name, _result, *_arguments):
            def invoke(*args):
                if name == "CreateJobObjectW":
                    return 42
                if name != "QueryInformationJobObject" or args[1] != 3:
                    return 1
                buffer = args[2]
                sizes.append(args[3])
                self.assertEqual(args[3], len(buffer))
                if len(sizes) == 1:
                    ctypes.c_uint32.from_buffer(buffer, 0).value = 70  # NumberOfAssignedProcesses
                    return 0
                pids = [11, 22, 0xFFFFFFF0]
                ctypes.c_uint32.from_buffer(buffer, 0).value = 3
                ctypes.c_uint32.from_buffer(buffer, 4).value = 3
                (ctypes.c_size_t * 3).from_buffer(buffer, 8)[:] = pids  # ProcessIdList at offset 8
                return 1
            return invoke

        with patch.object(_windows, "kernel", side_effect=api), \
                patch("ctypes.get_last_error", create=True, return_value=234):
            self.assertEqual(_windows.Job().process_ids(), [11, 22, 0xFFFFFFF0])
        self.assertEqual(sizes[0], 8 + 64 * item)
        self.assertGreaterEqual(sizes[1], 8 + 70 * item)

    def test_pid_liveness_falls_back_to_limited_query_on_access_denied(self) -> None:
        platform = WindowsPlatform()

        def simulate(open_results, errors, *, wait=0x102, exit_code=259):
            calls = []
            opens = iter(open_results)

            def api(name, _result, *_arguments):
                def invoke(*args):
                    calls.append((name, args[0]))
                    if name == "OpenProcess":
                        self.assertEqual(args[1:], (False, 4321))
                        return next(opens)
                    if name == "WaitForSingleObject":
                        self.assertEqual(args[1], 0)
                        return wait
                    if name == "GetExitCodeProcess":
                        args[1]._obj.value = exit_code
                    return 1
                return invoke

            with patch.object(_windows, "kernel", side_effect=api), \
                    patch.object(platform_module, "os", SimpleNamespace(name="nt", getpid=lambda: 1)), \
                    patch("ctypes.get_last_error", create=True, side_effect=errors):
                return platform.is_pid_alive(4321), calls

        def names(calls):
            return [call for call in calls if call[0] in ("OpenProcess", "WaitForSingleObject",
                                                         "GetExitCodeProcess", "CloseHandle")]

        alive, calls = simulate([None, 70], [5])
        self.assertTrue(alive)
        self.assertEqual(names(calls), [
            ("OpenProcess", 0x00101000), ("OpenProcess", 0x1000),
            ("GetExitCodeProcess", 70), ("CloseHandle", 70),
        ])
        alive, calls = simulate([None, 70], [5], exit_code=1)
        self.assertFalse(alive)
        self.assertEqual(names(calls)[-1], ("CloseHandle", 70))
        self.assertFalse(simulate([None, None], [5, 87])[0])
        self.assertTrue(simulate([None, None], [5, 5])[0])
        self.assertFalse(simulate([None], [87])[0])
        # SYNCHRONIZE granted: a signaled handle means exited, otherwise consult the exit code.
        alive, calls = simulate([80], [], wait=0)
        self.assertFalse(alive)
        self.assertEqual(names(calls), [
            ("OpenProcess", 0x00101000), ("WaitForSingleObject", 80), ("CloseHandle", 80),
        ])
        self.assertTrue(simulate([80], [])[0])
        self.assertFalse(simulate([80], [], exit_code=0)[0])

    def test_termination_waits_for_tracked_job_descendants(self) -> None:
        platform = WindowsPlatform()
        job = Mock()
        job.is_alive.side_effect = [True, False, False, False]
        job.process_ids.side_effect = [[7, 8], [], [], []]
        platform._jobs[7] = ("windows:filetime:1", job)
        rundown = {7: [False], 8: [True, False]}
        with patch.object(platform_module, "os", SimpleNamespace(name="nt", getpid=lambda: 1)), \
                patch.object(platform, "is_pid_alive", side_effect=lambda pid: rundown[pid].pop(0)) as alive:
            self.assertTrue(platform.terminate_process_group(7, 1))
        job.terminate.assert_called_once()
        self.assertEqual([call.args[0] for call in alive.call_args_list], [7, 8, 8])
        self.assertEqual(rundown, {7: [], 8: []})

    def test_creation_identity_and_stale_attempt_refusal(self) -> None:
        platform = WindowsPlatform()
        proc = SimpleNamespace(pid=9001, _handle=32)
        job = Mock()
        expected = "windows:filetime:4294967298"

        def process_times(handle, born, *_times):
            self.assertEqual(handle, 32)
            stamp = ctypes.cast(born, ctypes.POINTER(_windows.w.FILETIME)).contents
            stamp.dwHighDateTime, stamp.dwLowDateTime = 1, 2
            return True

        with patch.object(_windows, "kernel", return_value=process_times):
            self.assertEqual(_windows.creation_time(32), expected)
        with patch.object(platform, "require_managed_process_groups"), \
                patch.object(_windows, "creation_time", return_value=expected), \
                patch.object(_windows, "Job", return_value=job), \
                patch("oksoko.platform._DEFAULT_PLATFORM", platform):
            platform.attach_process(proc)
            job.assign.assert_called_once_with(32)
            for stale in (None, "windows:filetime:0", "windows:filetime:1", "linux:12"):
                with self.subTest(stale=stale), self.assertRaises(LeaseConflictError):
                    StateStore._stop_attempt_group(
                        {"pgid": proc.pid, "pid": proc.pid, "process_start_id": stale}, 0,
                    )
            job.terminate.assert_not_called()
            self.assertIs(compare_process_identity(expected, "windows:filetime:1"), ProcessIdentity.REUSED)
            self.assertIs(compare_process_identity(expected, None), ProcessIdentity.UNKNOWN)
            job.is_alive.side_effect = [OSError("Unknown job state")]
            self.assertFalse(platform.terminate_process_group(proc.pid, 0))
            job.is_alive.side_effect = [True, True, False, False]
            self.assertTrue(platform.verify_or_stop_attempt(proc.pid, expected, 1, verify_only=False))
            job.terminate.assert_called_once()
            platform.close_process_group(proc.pid)
            job.close.assert_called_once()
            self.assertTrue(platform.verify_or_stop_attempt(proc.pid, expected, 0, verify_only=True))
            # Without a job handle, a live matching process must be left alone.
            with patch.object(platform, "is_pid_alive", return_value=True), \
                    patch.object(platform, "process_start_id", return_value=expected):
                self.assertFalse(platform.verify_or_stop_attempt(proc.pid + 1, expected, 0, verify_only=False))

    def test_ambiguous_identity_and_assignment_failure_abort_the_gate(self) -> None:
        platform = WindowsPlatform()
        proc = Mock(pid=1234, _handle=33)
        with patch.object(_windows, "creation_time", return_value=None), patch.object(_windows, "Job") as job:
            with self.assertRaisesRegex(ValueError, "Cannot verify Windows process identity"):
                platform.attach_process(proc)
            job.assert_not_called()
        with patch.object(_windows, "creation_time", return_value="windows:filetime:7"), \
                patch.object(_windows, "Job") as make_job:
            make_job.return_value.assign.side_effect = OSError("Assignment denied")
            with self.assertRaisesRegex(OSError, "Assignment denied"):
                platform.attach_process(proc)
            make_job.return_value.close.assert_called_once()

        crt = SimpleNamespace(get_osfhandle=lambda fd: fd + 100)
        with patch.dict(sys.modules, {"msvcrt": crt}), \
                patch("oksoko.runner.subprocess.STARTUPINFO", create=True) as startup, \
                patch("oksoko.runner.os.set_handle_inheritable", create=True) as inherit, \
                patch("oksoko.runner.subprocess.Popen", return_value=proc) as spawn, \
                patch.object(platform, "attach_process", side_effect=OSError("Assignment denied")):
            with self.assertRaisesRegex(OSError, "Assignment denied"):
                _spawn_windows_gate(platform, ["python.exe"], 4, 5, stdin=None, shell=False)
        startup.assert_called_once_with(lpAttributeList={"handle_list": [104, 105]})
        self.assertEqual(spawn.call_args.kwargs["creationflags"], 0x08000200)
        self.assertTrue(spawn.call_args.kwargs["close_fds"])
        self.assertEqual(spawn.call_args.args[0][-3:], ["104", "105", "python.exe"])
        self.assertEqual([call.args for call in inherit.call_args_list], [
            (104, True), (105, True), (104, False), (105, False),
        ])
        proc.kill.assert_called_once()
        proc.wait.assert_called_once()


class WindowsPathTests(unittest.TestCase):
    def test_mkdir_private_preserves_windows_inheritance_and_posix_mode(self) -> None:
        for exist_ok in (False, True):
            with self.subTest(exist_ok=exist_ok):
                path = Mock(spec=Path)
                with patch.object(git_utils, "os", SimpleNamespace(name="nt")):
                    git_utils._mkdir_private(path, exist_ok=exist_ok)
                path.mkdir.assert_called_once_with(exist_ok=exist_ok)

                path.reset_mock()
                with patch.object(git_utils, "os", SimpleNamespace(name="posix")):
                    git_utils._mkdir_private(path, exist_ok=exist_ok)
                path.mkdir.assert_called_once_with(mode=0o700, exist_ok=exist_ok)

    def test_windows_argument_rendering_and_manifest_paths(self) -> None:
        base = PureWindowsPath(r"C:\Users\Mücahit Demir\My Project")
        command = str(base / "Python" / "python.exe")
        args = ["-I", "-B", "-c", context.SOURCE_MCP_LAUNCHER, str(base / "src"),
                "--project", str(base), "mcp-serve", "--read-only"]
        rendered = _windows_mcp_command(command, args, {})
        self.assertTrue(rendered.startswith(f'"{command}" -I -B -c '))
        self.assertIn(f'--project "{base}" mcp-serve --read-only', rendered)
        self.assertNotIn("/usr/bin/env", _windows_mcp_command(command, args, {"OKSOKO_HOME": str(base)}))
        relative = (base / "Örnek Folder" / "a.txt").relative_to(base).as_posix()
        self.assertEqual(relative, "Örnek Folder/a.txt")
        self.assertEqual(git_utils._windows_delivery_path(relative), PureWindowsPath(r"Örnek Folder\a.txt"))
        for name in (str(base), r"C:relative", r"\rooted", r"a\b", "a/../b", "a//b",
                     "a/report.txt:stream", "a/NUL.txt", "a/.git.", "a/PROJEC~1"):
            with self.subTest(name=name), self.assertRaises(GitError):
                git_utils._windows_delivery_path(name)

    def test_windows_launcher_requires_the_current_python_and_source(self) -> None:
        base = PureWindowsPath(r"C:\Users\Mücahit Demir\My Project")

        class SimulatedWindowsPath(PureWindowsPath):
            def expanduser(self):
                return self

            def resolve(self, *, strict=False):
                return self

            def is_dir(self):
                return self == base

        python = SimulatedWindowsPath(base / "Python" / "python.exe")
        source = SimulatedWindowsPath(base / "src")
        roots = tuple(SimulatedWindowsPath(base / "state home" / name) for name in ("config", "data", "state"))
        entry = {
            "command": str(python),
            "args": ["-I", "-B", "-c", context.SOURCE_MCP_LAUNCHER, str(source),
                     "--project", str(base), "mcp-serve", "--read-only"],
            "env": {"OKSOKO_HOME": str(base / "state home")},
        }

        def verify(candidate):
            context._verify_oksoko_mcp_entry(
                candidate, launch_env={}, cwd=base, project_root=base, expected_state_roots=roots, anchor_root=None,
            )

        with patch.object(context, "Path", SimulatedWindowsPath), patch.object(context, "_RUNNING_SOURCE_ROOT", source), \
                patch.object(context, "sys", SimpleNamespace(executable=str(python))), \
                patch.object(context, "os", SimpleNamespace(name="nt", X_OK=os.X_OK, access=lambda *_: True)):
            verify(entry)
            for candidate in (
                {**entry, "command": str(base / "Other Python" / "python.exe")},
                {**entry, "command": str(base / "oksoko.exe"), "args": entry["args"][5:]},
                {**entry, "args": [*entry["args"][:4], str(base / "foreign src"), *entry["args"][5:]]},
            ):
                with self.subTest(candidate=candidate), self.assertRaises(context.ProviderContextError):
                    verify(candidate)


class WindowsExecutionTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="oksoko-windows-", ignore_cleanup_errors=True)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        # Runs first: Git marks .git/objects files read-only on Windows.
        self.addCleanup(_remove_tree, self.root)
        self.platform = WindowsPlatform()

    @staticmethod
    def make_private(path: Path) -> None:
        output = subprocess.check_output(["whoami", "/user", "/fo", "csv", "/nh"], text=True, errors="replace")
        sid = next(csv.reader(output.splitlines()))[1]
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F"],
                       check=True, capture_output=True)

    def test_denied_gate_never_spawns_the_cli(self) -> None:
        from contextlib import ExitStack
        from oksoko.platform import _START_GATE

        marker = self.root / "child.txt"
        executable = Path(sys.executable)
        command = [str(executable), "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).touch()", str(marker)]

        def register(pid):
            self.assertGreater(pid, 0)
            self.assertFalse(marker.exists())
            if os.name == "nt":
                self.assertIsNotNone(self.platform.process_start_id(pid))

            def deny(_launch):
                self.assertFalse(marker.exists())
                raise ValueError("Gate denied")

            return deny

        with ExitStack() as stack:
            stack.enter_context(patch("oksoko.platform._DEFAULT_PLATFORM", self.platform))
            if os.name != "nt":
                # Use a real gated child and pipes under a simulated Job Object.
                alias = self.root / "python.exe"
                alias.symlink_to(executable)
                command[0] = str(alias)

                def spawn(_platform, argv, gate_read, ack_write, **kwargs):
                    return subprocess.Popen(
                        [sys.executable, "-I", "-c", _START_GATE, str(gate_read), str(ack_write), "", "inherit", *argv],
                        start_new_session=True, pass_fds=(gate_read, ack_write), **kwargs,
                    )

                from oksoko.platform import detect_platform
                posix = detect_platform()
                stack.enter_context(patch.object(self.platform, "require_managed_process_groups"))
                stack.enter_context(patch.object(self.platform, "close_process_group"))
                stack.enter_context(patch.object(self.platform, "terminate_process_group", posix.terminate_process_group))
                stack.enter_context(patch("oksoko.runner._spawn_windows_gate", side_effect=spawn))
            with self.assertRaisesRegex(ValueError, "Gate denied"):
                ProcessRunner(self.root, create=False).run(command, cwd=self.root, on_start=register)
        self.assertFalse(marker.exists())

    def test_native_spool_delivers_short_event_before_child_exit(self) -> None:
        from oksoko.attempt_spool import prepare_attempt_spool

        if os.name == "nt":
            self.make_private(self.root)
        spool = prepare_attempt_spool(self.root, "att-live-1", "tsk-live-1", fencing_token=1)
        seen = self.root / "observed"
        event = '{"type":"rate_limit_event"}'

        class Observer:
            def feed(self, chunk):
                if chunk and chunk.strip() == event.encode():
                    seen.touch()

            def result(self):
                return seen.exists(), None

        # EOF cannot release a buffered event in time to satisfy this handshake.
        child = """
import pathlib, sys, time
print(sys.argv[1], flush=True)
deadline = time.monotonic() + 10
while not pathlib.Path(sys.argv[2]).exists():
    if time.monotonic() >= deadline:
        sys.exit(42)
    time.sleep(0.02)
"""
        result = ProcessRunner(self.root, create=False).run(
            [sys.executable, "-c", child, event, str(seen)], cwd=self.root,
            timeout_seconds=30, spool=spool, stdout_observer=Observer(),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(seen.exists())
        self.assertFalse(result.output_incomplete)

    @unittest.skipUnless(os.name == "nt", "requires Windows Job Objects and anonymous pipes")
    def test_native_gate_stdin_and_descendant_cleanup(self) -> None:
        runner = ProcessRunner(self.root, create=False)

        def authorize(pid):
            self.assertIsNotNone(self.platform.process_start_id(pid))
            return lambda launch: launch()

        with patch("oksoko.platform._DEFAULT_PLATFORM", self.platform):
            result = runner.run([sys.executable, "-c", "import sys; print(sys.stdin.read())"],
                                cwd=self.root, stdin_text="gate open", on_start=authorize)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "gate open")
            self.assertFalse(result.output_incomplete)

            for cancel in (False, True):
                with self.subTest(cancel=cancel):
                    ready = self.root / f"grandchild-{cancel}.txt"
                    event = threading.Event()
                    child = (
                        "import pathlib,subprocess,sys; "
                        "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']); "
                        "pathlib.Path(sys.argv[1]).write_text(str(p.pid))"
                    )

                    def canceled():
                        if cancel and ready.is_file() and ready.stat().st_size:
                            event.set()
                        return event.is_set()

                    result = runner.run([sys.executable, "-c", child, str(ready)], cwd=self.root,
                                        timeout_seconds=3, is_canceled_fn=canceled, on_start=authorize)
                    self.assertEqual(result.timed_out, not cancel)
                    self.assertEqual(result.canceled, cancel)
                    self.assertFalse(self.platform.is_pid_alive(int(ready.read_text())))
                    self.assertFalse(self.platform.is_process_group_alive(result.pid))

    @unittest.skipUnless(os.name == "nt", "requires Windows Job Objects")
    def test_native_closing_job_kills_its_process(self) -> None:
        with subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)"]) as process:
            try:
                self.platform.attach_process(process)
                self.assertTrue(self.platform.is_process_group_alive(process.pid))
                self.platform.close_process_group(process.pid)
                process.wait(timeout=5)
            finally:
                if process.poll() is None:
                    process.kill()

    def _git(self, *args):
        return git_utils._capture_git(self.repo, list(args))

    def test_worktree_delivery_round_trip(self) -> None:
        self.repo = self.root / "My Project"
        self.repo.mkdir()
        if os.name == "nt":
            self.make_private(self.repo)
        self._git("init", "-q")
        project = self.repo / "Mücahit Demir"
        project.mkdir()
        file = project / "tracked file.txt"
        file.write_bytes(b"before\n")
        self._git("add", ".")
        self._git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "initial")
        with patch.dict(os.environ, {"OKSOKO_HOME": str(self.root / "State Home")}):
            rendered = render_integration_dry_run(str(self.root / "foreign oksoko.exe"), str(project))
            entry = rendered["antigravity_cli (mcp_config.json)"]["mcpServers"]["oksoko"]
            self.assertEqual(Path(entry["command"]).resolve(), Path(sys.executable).resolve())
            self.assertEqual(entry["args"][-3], str(project))
            toml = tomllib.loads(rendered["codex_cli (~/.codex/config.toml)"])
            self.assertEqual(toml["mcp_servers"]["oksoko"], entry)
            roots = resolve_paths()
            context._verify_oksoko_mcp_entry(
                entry, launch_env={}, cwd=project, project_root=project, anchor_root=None,
                expected_state_roots=(roots.config_dir, roots.data_dir, roots.state_dir),
            )
        handle = create_isolated_worktree(project, self.root / "Worktree Space", "portable")
        (handle.effective_working_dir / file.name).write_bytes(b"after\n")
        (handle.effective_working_dir / "Örnek.txt").write_bytes(b"new\n")
        bundle = capture_worktree_deliverable(handle, self.root / "Deliverable Space", "portable")
        self.assertEqual(git_utils.verify_deliverable(bundle.deliverable_dir)["project_rel_path"], project.name)
        restored = restore_deliverable(
            bundle.deliverable_dir, self.repo, project_rel_path=handle.project_rel_path,
            expected_manifest_sha256=bundle.manifest_sha256,
        )
        self.assertEqual(set(restored), {"Mücahit Demir/Örnek.txt", "Mücahit Demir/tracked file.txt"})
        self.assertEqual(file.read_bytes().splitlines(), [b"after"])
        self.assertEqual((project / "Örnek.txt").read_bytes().splitlines(), [b"new"])

    @unittest.skipUnless(os.name == "nt", "requires Windows ACLs")
    def test_explicit_private_state_and_ambiguous_acl(self) -> None:
        base = self.root / "Private State"
        base.mkdir()
        self.make_private(base)
        with patch("oksoko.platform._DEFAULT_PLATFORM", self.platform):
            paths = resolve_paths(base)
            paths.ensure_all()
            save_global_config(paths, GlobalConfig())
            self.assertIsInstance(load_global_config(paths), GlobalConfig)
            StateStore(paths.db_file)
            self.assertEqual(classify_state_root(paths.state_dir, "state").classification, "owned")
            subprocess.run(["icacls", str(paths.state_dir), "/grant", "*S-1-1-0:(OI)(CI)M"],
                           check=True, capture_output=True)
            self.assertEqual(classify_state_root(paths.state_dir, "state").classification, "unsafe")


if __name__ == "__main__":
    unittest.main()
