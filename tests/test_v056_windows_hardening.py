"""Offline regression tests for Windows file access and custom source installs."""

from __future__ import annotations

import ctypes
import io
import os
import re
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import patch

import test_v055_windows_recovery_and_wal as recovery
from oksoko import (
    _windows, context_bundle, interactive_update, memory, telegram_bot, update_install, windows_install, windows_services,
)
from oksoko.config import DEFAULT_SENSITIVE_EXCLUDES
from oksoko.platform import LinuxPlatformAdapter, PlatformUnsupportedError, UnsafePathError, WindowsPlatform
from oksoko.security import SecurityError
from oksoko.work_folders import FolderError, WorkFolders

ROOT = Path(__file__).resolve().parents[1]


class TelegramPidTests(unittest.TestCase):
    def test_liveness_uses_the_platform_and_never_sends_a_signal(self):
        platform = WindowsPlatform()
        with (
            patch.object(telegram_bot, "get_platform", return_value=platform),
            patch.object(platform, "is_pid_alive", side_effect=[
                True, False, OSError("query failed"), PlatformUnsupportedError("query unsupported"),
            ]) as probe,
            patch.object(os, "kill") as kill,
        ):
            for pid, expected in ((91, True), (None, False), (92, False), (93, False)):
                with self.subTest(pid=pid):
                    self.assertIs(telegram_bot._pid_alive(pid), expected)
            self.assertEqual([call.args for call in probe.call_args_list], [(91,), (None,), (92,), (93,)])
            kill.assert_not_called()


class WindowsAclTests(unittest.TestCase):
    def setUp(self):
        self.acl = recovery.CapabilityAclTests()
        self.addCleanup(self.acl.doCleanups)

    def test_short_capability_aces_are_rejected_at_both_acl_scopes(self):
        short_sids = [f"S-1-15-3-{index}" for index in range(1, 17)]
        short_sids.extend(("S-1-15-3-1024-1234", "S-1-15-3-1-2-3-4-5-6-7"))
        for sid in short_sids:
            for ancestor in (False, True):
                with self.subTest(sid=sid, ancestor=ancestor), self.assertRaisesRegex(UnsafePathError, sid):
                    self.acl.check_path(sid, flags=0x10, ancestor=ancestor)
        self.acl.check_path("S-1-15-3-1-2-3-4-5-6-7-8", flags=0x10)
        self.acl.check_path(self.acl.CAPABILITY, ancestor=True)

    def test_shared_acl_allows_builtin_users_read_access_and_rejects_write(self):
        users = "S-1-5-32-545"
        read_mask = 0x00120089  # FILE_GENERIC_READ
        self.acl.check_path(users, private=False, mask=read_mask)
        with self.assertRaisesRegex(UnsafePathError, users):
            self.acl.check_path(users, mask=read_mask)
        with self.assertRaisesRegex(UnsafePathError, users):
            self.acl.check_path(users, private=False, mask=read_mask | 0x2)

    def test_open_propagates_private_flag_to_the_handle_acl(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "file.md"
        path.touch()
        platform = WindowsPlatform()
        msvcrt = SimpleNamespace(open_osfhandle=lambda _handle, _flags: 42)
        with (
            patch.dict(sys.modules, {"msvcrt": msvcrt}),
            patch("oksoko.platform.get_platform", return_value=platform),
            patch.object(platform, "require_state_writes"),
            patch.object(platform, "lstat", side_effect=Path.lstat),
            patch.object(_windows, "_pinned_path", return_value=nullcontext()),
            patch.object(_windows, "kernel", return_value=lambda *_args: 17),
            patch.object(_windows, "_private_acl") as acl,
            patch.object(os, "O_BINARY", getattr(os, "O_BINARY", 0), create=True),
        ):
            self.assertEqual(platform.open_nofollow(path, os.O_RDONLY), 42)
            acl.assert_called_once_with(17, private=True)
            acl.reset_mock()
            self.assertEqual(platform.open_nofollow(path, os.O_RDONLY, private=False), 42)
            acl.assert_called_once_with(17, private=False)


class LongPathTests(unittest.TestCase):
    def test_win32_expansion_retries_with_the_required_buffer_size(self):
        short = Path("APP~1") / "DOC~1.TXT"
        long = Path("A" * 245) / ("B" * 30 + ".txt")
        sizes = []

        def expand(path, buffer, size):
            self.assertEqual(path, str(short))
            sizes.append(size)
            if size <= len(str(long)):
                return len(str(long)) + 1
            buffer.value = str(long)
            return len(str(long))

        with patch.object(_windows, "kernel", return_value=expand) as kernel:
            self.assertEqual(_windows.resolve_long_path(short), long)
        self.assertEqual(kernel.call_args.args[0], "GetLongPathNameW")
        self.assertEqual(sizes, [260, len(str(long)) + 1])
        self.assertIs(LinuxPlatformAdapter().resolve_long_path(short), short)

    def test_win32_missing_path_reports_file_not_found(self):
        with patch.object(_windows, "kernel", return_value=lambda *_args: 0), (
            patch.object(ctypes, "get_last_error", return_value=2, create=True)
        ), self.assertRaises(FileNotFoundError):
            _windows.resolve_long_path(Path("MISSING~1"))


class ProjectPathTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.platform = WindowsPlatform()
        self.info = self.root.stat()
        self.identity = f"{self.info.st_dev}:{self.info.st_ino}"
        self.aliases = {}
        self.expand = self.enterContext(patch.object(
            self.platform, "resolve_long_path", side_effect=lambda path: self.aliases.get(path, path),
        ))
        self.pin = self.enterContext(patch.object(
            self.platform, "pin_directory", side_effect=lambda path, **_kwargs: nullcontext(path.stat()),
        ))
        self.opener = self.enterContext(patch.object(
            self.platform, "open_nofollow", side_effect=lambda path, flags, **_kwargs: os.open(path, flags),
        ))
        for module in (context_bundle, memory, telegram_bot):
            self.enterContext(patch.object(module, "get_platform", return_value=self.platform))

    def test_project_notes_and_context_request_shared_reads(self):
        (self.root / "AGENTS.md").write_text("Project instructions", encoding="utf-8")
        (self.root / "devam.md").write_text("Owner notes", encoding="utf-8")
        self.assertEqual(memory.read_project_instructions(self.root), {"AGENTS.md": "Project instructions"})
        self.assertEqual(memory.DevamMemoryManager(self.root).read_notes(self.root), "Owner notes")
        self.aliases[self.root / "AGENTS~1.MD"] = self.root / "AGENTS.md"
        entry, = context_bundle.build_context_bundle(self.root, ["AGENTS~1.MD"])
        self.assertEqual(entry["content"], "Project instructions")
        self.assertEqual(entry["source_ref"], "AGENTS~1.MD")
        self.assertEqual(
            [call.args[0].name for call in self.opener.call_args_list if call.kwargs.get("private") is False],
            ["AGENTS.md", "CLAUDE.md", "GEMINI.md", "devam.md", "AGENTS.md"],
        )

    def test_context_and_telegram_reject_sensitive_file_and_directory_aliases(self):
        self.aliases.update({
            self.root / "ENV~1": self.root / ".env.local",
            self.root / "GIT~1" / "config": self.root / ".git" / "config",
        })
        for alias in (Path("ENV~1"), Path("GIT~1") / "config"):
            with self.subTest(alias=alias):
                entry, = context_bundle.build_context_bundle(self.root, [alias])
                self.assertTrue(entry["truncated"])
                self.assertEqual(entry["content"], "")
                with self.assertRaisesRegex(telegram_bot.BotError, "file_not_allowed"):
                    telegram_bot._check_attachment(
                        self.root, alias, DEFAULT_SENSITIVE_EXCLUDES, directory_identity=self.identity,
                    )
                self.assertIsNone(telegram_bot._read_regular(self.root, alias))
        self.opener.assert_not_called()

    def test_telegram_checks_expanded_project_root_and_opens_expanded_safe_file(self):
        self.aliases[self.root] = self.root.parent / ".git"
        with self.assertRaisesRegex(telegram_bot.BotError, "file_not_allowed"):
            telegram_bot._check_attachment(
                self.root, Path("config"), DEFAULT_SENSITIVE_EXCLUDES, directory_identity=self.identity,
            )
        self.opener.assert_not_called()
        self.aliases.clear()
        name = "Public Document.txt"
        (self.root / name).write_bytes(b"Public information")
        self.aliases[self.root / "PUBLIC~1.TXT"] = self.root / name
        requested, resolved, data = telegram_bot._check_attachment(
            self.root, Path("PUBLIC~1.TXT"), DEFAULT_SENSITIVE_EXCLUDES, directory_identity=self.identity,
        )
        self.assertEqual((requested, resolved, data), (Path("PUBLIC~1.TXT"), Path(name), b"Public information"))
        self.assertEqual(self.opener.call_args.args[0], self.root / name)
        self.assertTrue(self.opener.call_args.kwargs.get("private", True))

    def test_work_folders_rejects_sensitive_aliases_and_checks_state_overlap(self):
        self.aliases.update({
            self.root / "GIT~1" / "objects": self.root / ".git" / "objects",
            self.root / "ENV~1": self.root / ".env.local",
            self.root / "CREDEN~1": self.root / "credentials",
            self.root / "STATE~1": self.root / "State Data",
            self.root / "PUBLIC~1": self.root / "Public Data",
        })
        for name in ("State Data", "Public Data"):
            (self.root / name).mkdir()
        with patch("oksoko.work_folders.get_platform", return_value=self.platform), (
            patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(self.root)})
        ):
            folders = WorkFolders([], (self.root / "State Data",))
            for alias in ("GIT~1/objects", "ENV~1", "CREDEN~1"):
                with self.subTest(alias=alias), self.assertRaises(FolderError):
                    folders.bind(alias)
            self.pin.assert_not_called()
            with self.assertRaises(FolderError):
                folders.bind("STATE~1")
            binding = folders.bind("PUBLIC~1")
            self.assertEqual(binding["path"], "PUBLIC~1")
            self.pin.assert_called_with(self.root / "Public Data", private=False)

    def test_expansion_failure_refuses_reads(self):
        self.expand.side_effect = PermissionError("unable to expand name")
        with self.assertRaises(SecurityError):
            context_bundle.build_context_bundle(self.root, ["ENV~1"])
        with self.assertRaisesRegex(telegram_bot.BotError, "file_not_allowed"):
            telegram_bot._check_attachment(
                self.root, Path("ENV~1"), DEFAULT_SENSITIVE_EXCLUDES, directory_identity=self.identity,
            )
        self.opener.assert_not_called()


class CustomWindowsInstallTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.custom = self.root / "Custom install & tools"
        self.wrapper = self.custom / "bin" / "oksoko.cmd"
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": str(self.root / "Local")}, clear=True))
        self.find = self.enterContext(patch.object(windows_install, "find_executable_on_path", return_value=None))
        self.tasks = self.enterContext(patch.object(windows_services, "service_status", return_value="missing"))

    def test_uninstall_forwards_install_dir_for_all_actions(self):
        script = (ROOT / "scripts" / "uninstall.ps1").read_text(encoding="utf-8")
        self.assertIn("[ValidateNotNullOrEmpty()][string]$InstallDir", script)
        self.assertIn(" -InstallDir $InstallDir", script)
        helper = (ROOT / "scripts" / "windows-python.ps1").read_text(encoding="utf-8")
        entry = re.search(r"(?ms)^    \$entry = @'\n(.*?)^'@$", helper)[1]
        for action in ("uninstall", "purge", "dry-run"):
            with self.subTest(action=action), (
                patch.object(sys, "argv", ["-c", str(ROOT / "src"), action, "none", str(self.custom)])
            ), patch.object(sys, "path", sys.path.copy()), patch.object(windows_install, "run") as run:
                exec(compile(entry, "windows-python.ps1 embedded Python", "exec"), {})
                run.assert_called_once_with(action, install_dir=self.custom)

    def test_discovery_precedence_is_invoked_wrapper_then_override_then_path_then_default(self):
        with patch.object(sys, "argv", ["-m"]), patch.dict(os.environ, {"OKSOKO_INSTALL_DIR": str(self.custom)}):
            self.assertEqual(windows_install.installed_wrapper_path(), self.wrapper)
            other = self.root / "other" / "bin" / "OKSOKO.CMD"
            with patch.object(sys, "argv", [str(other)]):
                self.assertEqual(windows_install.installed_wrapper_path(), other)
        self.find.assert_not_called()
        with patch.object(sys, "argv", ["-m"]):
            self.find.return_value = str(self.wrapper)
            self.assertEqual(windows_install.installed_wrapper_path(), self.wrapper)
            self.find.assert_called_once_with("oksoko.cmd")
            self.find.return_value = None
            self.assertEqual(windows_install.installed_wrapper_path(), windows_install.wrapper_path())

    def test_updater_verifies_the_active_custom_wrapper_and_uses_its_update_storage(self):
        snapshot = (b"wrapper", self.root.stat())
        with (
            patch.object(sys, "argv", [str(self.wrapper), "update", "apply"]),
            patch.object(windows_install, "read_wrapper", return_value=snapshot) as read,
            patch.object(windows_install, "wrapper_paths", return_value=(Path(sys.executable), ROOT / "src")),
        ):
            installation = update_install._windows_installation()
        read.assert_called_once_with(self.wrapper)
        self.assertEqual(installation.wrapper, self.wrapper)
        self.assertEqual(installation.home, self.custom)
        self.assertEqual(update_install._storage(installation, create=False), self.custom / "updates")

    def test_updater_refuses_a_source_that_a_scheduled_task_runs(self):
        error = windows_services.WindowsServiceError
        cases = {
            "panel": lambda service: "ready" if service == "panel" else "missing",
            "bot": lambda service: "disabled" if service == "bot" else "missing",
            "a task of another definition": error("Refusing to manage an unverified OksokoPanel task."),
            "no answer": error("Could not execute schtasks.exe /Query."),
        }
        for name, effect in cases.items():
            for bootstrap in (False, True):
                with (
                    self.subTest(name, bootstrap=bootstrap),
                    patch.object(sys, "argv", [str(self.wrapper), "update", "apply"]),
                    patch.object(windows_install, "read_wrapper", return_value=(b"wrapper", self.root.stat())),
                    patch.object(windows_install, "wrapper_paths", return_value=(Path(sys.executable), ROOT / "src")),
                    patch.object(windows_services, "service_status", side_effect=effect),
                    self.assertRaisesRegex(update_install.UpdateError, "uninstall.ps1 -RemoveServices"),
                ):
                    update_install._windows_installation(bootstrap=bootstrap)

    def test_bootstrap_can_find_an_explicit_custom_root_but_direct_apply_requires_a_wrapper(self):
        with (
            patch.object(sys, "argv", ["-m"]),
            patch.dict(os.environ, {"OKSOKO_INSTALL_DIR": str(self.custom)}),
            patch.object(windows_install, "read_wrapper", return_value=(b"wrapper", self.root.stat())) as read,
            patch.object(windows_install, "wrapper_paths", return_value=(Path(sys.executable), ROOT / "src")),
        ):
            with self.assertRaisesRegex(update_install.UpdateError, "Run update apply through"):
                update_install._windows_installation()
            read.assert_not_called()
            self.assertEqual(update_install._windows_installation(bootstrap=True).wrapper, self.wrapper)
            read.assert_called_once_with(self.wrapper)

    def test_interactive_update_relaunches_the_custom_wrapper_with_original_arguments(self):
        python = PureWindowsPath(r"C:\Python\python.exe")
        source = PureWindowsPath(r"C:\Updated Source\src")
        contents = windows_install.wrapper_contents(python, source)
        args = ["run", "text with & and quotes"]
        stderr = io.StringIO()
        with (
            patch.object(sys, "argv", [str(self.wrapper)]),
            patch.object(sys, "stdin", isatty=lambda: True),
            patch.object(sys, "stderr", stderr),
            patch.object(stderr, "isatty", return_value=True),
            patch("builtins.input", return_value="yes"),
            patch.object(interactive_update, "get_platform", return_value=WindowsPlatform()),
            patch.object(interactive_update, "get_update_status", return_value={
                "status": "available", "latest_version": "0.5.6", "apply_supported": True,
            }),
            patch.object(windows_install, "read_wrapper", return_value=(contents, self.root.stat())) as read,
            patch.object(interactive_update.subprocess, "call", return_value=7) as relaunch,
        ):
            self.assertEqual(interactive_update.offer_job_update(None, args, lambda _version: 0), 7)
        read.assert_called_once_with(self.wrapper)
        command, = relaunch.call_args.args
        self.assertEqual(command[0], str(python))
        self.assertEqual(command[-3:], [str(self.wrapper), *args])
