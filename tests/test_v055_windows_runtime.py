"""Exercise Windows application paths with native or simulated filesystem primitives."""

from __future__ import annotations

import errno
import gc
import io
import os
import shutil
import stat
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import Mock, patch

from oksoko import _windows, telegram_bot, windows_install
from oksoko.artifacts import ArtifactRegistry
from oksoko.config import resolve_paths
from oksoko.context_bundle import FailureMemoryStore, build_context_bundle
from oksoko.conversation import ConversationError, ConversationService
from oksoko.core import OksokoEngine
from oksoko.interactive_update import offer_job_update
from oksoko.memory import DevamMemoryManager, read_project_instructions
from oksoko.memory_layers import PrivateMemoryStore
from oksoko.models import CheckpointRecord
from oksoko.outcomes import OutcomeEvidence
from oksoko.platform import UnsafePathError, WindowsPlatform, get_platform
from oksoko.security import SecurityError
from oksoko.web import PanelServer
from oksoko.work import WorkService


_POSIX_ONLY = ("getuid", "geteuid", "O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK")


@contextmanager
def simulated_windows():
    """Substitute host primitives at the Win32 boundary, keeping adapter logic active."""
    import fcntl

    platform = WindowsPlatform()
    uid = os.geteuid()
    nofollow = os.O_NOFOLLOW | os.O_NONBLOCK

    @contextmanager
    def pinned(path, **options):
        if platform.lstat(path).st_uid != uid:
            raise UnsafePathError("Unverified owner")
        yield b""

    def open_file(path, flags, *, private=True):
        platform.lstat(path.parent)
        try:
            platform.lstat(path)
        except FileNotFoundError:
            if not flags & os.O_CREAT:
                raise
        fd = os.open(path, flags | nofollow, 0o600)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != uid:
            os.close(fd)
            raise UnsafePathError("Unverified file")
        return fd

    def locking(fd, mode, count):
        operation = {0: fcntl.LOCK_UN, 1: fcntl.LOCK_EX, 2: fcntl.LOCK_EX | fcntl.LOCK_NB}[mode]
        try:
            fcntl.flock(fd, operation)
        except BlockingIOError:
            raise OSError(errno.EACCES, "Lock is held") from None

    crt = SimpleNamespace(locking=locking, LK_UNLCK=0, LK_LOCK=1, LK_NBLCK=2)
    with ExitStack() as stack:
        stack.enter_context(patch("oksoko.platform._DEFAULT_PLATFORM", platform))
        stack.enter_context(patch.object(WindowsPlatform, "require_state_writes"))
        stack.enter_context(patch.object(WindowsPlatform, "require_managed_process_groups"))
        stack.enter_context(patch.object(_windows, "_pinned_path", pinned))
        stack.enter_context(patch.object(_windows, "open_verified_file", open_file))
        stack.enter_context(patch.dict(sys.modules, {"msvcrt": crt}))
        stack.enter_context(patch.object(shutil, "_use_fd_functions", False))
        # patch.object restores the real attributes on exit after we remove them.
        for name in _POSIX_ONLY:
            if hasattr(os, name):
                stack.enter_context(patch.object(os, name))
                delattr(os, name)
        yield


class WindowsRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(
            dir=os.environ.get("LOCALAPPDATA") if os.name == "nt" else None,
        ))).resolve()
        home = self.root / "home"
        home.mkdir()
        self.project = self.root / "projects" / "example"
        self.project.mkdir(parents=True)
        self.document = self.project / "docs" / "sample.txt"
        self.document.parent.mkdir()
        self.document.write_text("Sample project text", encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(self.project.parent)}))

        # Boot real state with the host adapter. Simulated tests replace Win32
        # primitives only for the runtime operations covered by this slice.
        self.paths = resolve_paths(home)
        self.engine = OksokoEngine(paths=self.paths)
        self.addCleanup(self._release_engine)
        if os.name != "nt":
            self.enterContext(simulated_windows())
        self.assertIsInstance(get_platform(), WindowsPlatform)
        for name in _POSIX_ONLY:
            self.assertFalse(hasattr(os, name), name)

    def _release_engine(self):
        del self.engine
        gc.collect()

    def test_memory_and_project_notes(self):
        self.assertEqual(read_project_instructions(self.project), {})
        (self.project / "AGENTS.md").write_text("Project instructions", encoding="utf-8")
        self.assertEqual(read_project_instructions(self.project), {"AGENTS.md": "Project instructions"})
        # This fixture is inside the disposable project, outside the checkout.
        (self.project / "devam.md").write_text("Owner notes", encoding="utf-8")
        manager = DevamMemoryManager(self.paths.locks_dir)
        self.assertEqual(manager.read_notes(self.project), "Owner notes")
        checkpoint = CheckpointRecord(
            "checkpoint", "project", "session", None, "offline", [], "Saved progress",
            [], [], [], [], [], [], "Continue", {}, "2026-01-01T00:00:00Z",
        )
        _, version = manager.read(self.project)
        manager.write_checkpoint(self.project, checkpoint, expected_sha256=version)
        self.assertIn("Saved progress", manager.read(self.project)[0])
        self.assertEqual(manager.read_notes(self.project), "Owner notes")

        memory = PrivateMemoryStore(self.paths.data_dir)
        self.assertEqual(memory.list("personal", ""), [])
        entry = memory.set("personal", "", "language", "English", expected_version=None)
        self.assertEqual(memory.list("personal", ""), [entry])
        self.assertTrue(memory.delete("personal", "", "language"))
        self.assertEqual(memory.list("personal", ""), [])

        failures = FailureMemoryStore(self.paths.data_dir)
        evidence = failures.record_failure("project", "setup", "Local configuration missing")
        self.assertEqual(failures.list_failures("project"), [evidence])

    def test_conversations_work_and_panel(self):
        conversations = ConversationService(self.engine)
        chat = conversations.create_chat()
        with conversations._inference_slot():
            with self.assertRaises(ConversationError) as busy:
                with ConversationService(self.engine)._inference_slot():
                    self.fail("A second conversation acquired the lock")
            self.assertEqual(busy.exception.status, 409)
        with patch.object(conversations, "status", return_value={"status": "ready"}), \
                patch.object(conversations, "_run", return_value="Offline reply"):
            completed = conversations.send(chat["id"], "Offline request", "request-1")
        self.assertEqual(completed["messages"][-1], {"role": "assistant", "text": "Offline reply"})
        self.assertEqual(conversations.list_chats()[0]["id"], chat["id"])

        work = WorkService(conversations, start=False)
        self.assertEqual(work.folders.list("")["folders"], [{"path": "example", "name": "example"}])
        snapshot = self.paths.data_dir / "snapshot"
        work.folders.snapshot(work.folders.bind("example"), snapshot)
        self.assertEqual((snapshot / "docs" / "sample.txt").read_bytes(), self.document.read_bytes())
        run_at = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        queued = work.submit(chat["id"], {
            "text": "Summarize this project", "mode": "autopilot", "request_id": "work-1",
            "folder": "example", "run_at": run_at,
        })
        self.assertEqual(work.list()[0]["id"], queued["id"])
        evidence = OutcomeEvidence.read_only(self.paths.data_dir / "conversations" / "history.db", str)
        self.assertEqual(evidence.lookup("analysis:summary", "director"), {})

        recovered = threading.Event()
        recover = WorkService._recover

        def observe_recovery(service):
            waiting = recover(service)
            recovered.set()
            return waiting

        with ExitStack() as server:
            server.enter_context(patch.object(WorkService, "_recover", observe_recovery))
            if os.name != "nt":
                # Native Windows binds a real loopback socket. Simulation also runs
                # in sandboxes that deny socket creation.
                listener = Mock()
                listener.getsockname.return_value = ("127.0.0.1", 43123)
                server.enter_context(patch("socketserver.socket.socket", return_value=listener))
                server.enter_context(patch("socketserver.socket.getfqdn", return_value="localhost"))
            panel = server.enter_context(PanelServer(self.engine))
            self.assertIsInstance(panel.work, WorkService)
            self.assertTrue(recovered.wait(5), "Work runner did not acquire its lock and recover")
            self.assertEqual(panel.conversations.list_chats()[0]["id"], chat["id"])
            self.assertEqual(panel.work.list()[0]["id"], queued["id"])
            with self.assertRaises(BlockingIOError):
                with get_platform().directory_lock(conversations._history_dir / "work-runner"):
                    self.fail("A second work runner acquired the lock")

    def test_artifacts_context_and_telegram(self):
        project = self.engine.init_project(self.project)
        registry = ArtifactRegistry(self.paths.data_dir, self.engine.store)
        relative = Path("docs", "sample.txt")
        artifact = registry.register_artifact(project.project_id, relative)
        self.assertEqual(registry.list_artifacts(project.project_id), [artifact])
        self.assertEqual(build_context_bundle(self.project, [relative])[0]["content"], "Sample project text")

        token = "123456:AA" + "x" * 32
        telegram_bot.save_config(self.paths, telegram_bot.BotConfig(token=token, allowed_user_id=123))
        self.assertEqual(telegram_bot.load_config(self.paths).allowed_user_id, 123)
        with patch.object(telegram_bot.Bot, "poll_once", autospec=True) as poll:
            self.assertEqual(telegram_bot.run(self.paths, once=True), 0)
        poll.assert_called_once()

        identity = self.engine.store.registered_directory_identity(self.project)
        self.assertIsNotNone(identity)
        _, _, content = telegram_bot._check_attachment(self.project, relative, [], directory_identity=identity)
        self.assertEqual(content, self.document.read_bytes())

    def test_linked_private_memory_is_rejected(self):
        memory = PrivateMemoryStore(self.paths.data_dir)
        original = self.paths.data_dir / "alias.db"
        original.touch(mode=0o600)
        os.link(original, memory.path)
        with self.assertRaises(SecurityError):
            memory.list("personal", "")

    def test_update_relaunch_uses_wrapper_without_cmd(self):
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root)}):
            wrapper = windows_install.wrapper_path()
            wrapper.parent.mkdir(parents=True)
            python = PureWindowsPath(r"C:\Oksoko Test\python.exe")
            source = PureWindowsPath(r"C:\Oksoko Test\source")
            wrapper.write_bytes(windows_install.wrapper_contents(python, source))
            args = ["run", 'text with & and "quotes"']
            with patch("oksoko.interactive_update.get_update_status", return_value={
                "status": "available", "latest_version": "0.5.5", "apply_supported": True,
            }), patch.object(sys, "argv", [str(wrapper)]), patch("oksoko.interactive_update.sys.stdin", isatty=lambda: True), \
                    patch("oksoko.interactive_update.sys.stderr", io.StringIO()) as stderr, \
                    patch.object(stderr, "isatty", return_value=True), patch("builtins.input", return_value="y"), \
                    patch("oksoko.interactive_update.subprocess.call", return_value=7) as relaunch, \
                    patch("oksoko.interactive_update.os.execv") as execv:
                self.assertEqual(offer_job_update(self.paths, args, lambda version: 0), 7)
                command, = relaunch.call_args.args
                self.assertEqual(command[0], str(python))
                self.assertEqual(command[-3:], [str(wrapper), *args])
                execv.assert_not_called()
                relaunch.reset_mock()
                wrapper.unlink()
                self.assertEqual(offer_job_update(self.paths, args, lambda version: 0), 1)
                relaunch.assert_not_called()
