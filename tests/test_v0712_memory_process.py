"""Offline regression tests for Linux private memory writer contention."""

from __future__ import annotations

import multiprocessing
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from oksoko import memory_layers
from oksoko.memory_layers import PrivateMemoryStore
from oksoko.security import SecurityError


def _write_entries(root: Path, worker: int, control) -> None:
    import fcntl

    store = PrivateMemoryStore(root)
    connect = sqlite3.connect
    flock = fcntl.flock
    reported = False

    def connect_without_busy_wait(*args, **kwargs):
        db = connect(*args, timeout=0, **kwargs)
        try:
            # Keep the process test independent of fsync latency.
            db.execute("PRAGMA synchronous = OFF")
        except BaseException:
            db.close()
            raise
        return db

    def report_contention(fd: int, operation: int) -> None:
        nonlocal reported
        try:
            flock(fd, operation)
        except BlockingIOError:
            if not reported:
                control.send("waiting")
                reported = True
            raise

    with control, patch.object(sqlite3, "connect", connect_without_busy_wait), patch.object(
        fcntl, "flock", report_contention
    ):
        control.send("ready")
        control.recv()
        if worker == 0:
            with store._database(write=True):
                control.send("holding")
                control.recv()
        for index in range(worker, 400, 4):
            store.set("workspace", f"project-{index % 7}", f"entry-{index}", f"value-{index}",
                      expected_version=None)


def _check_inherited_lock(control, fd: int, lock_info: os.stat_result) -> None:
    with control:
        try:
            inherited = os.path.samestat(os.fstat(fd), lock_info)
        except OSError:
            inherited = False
        control.send("open" if inherited else "closed")


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux writer locking")
class MemoryProcessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def _receive(self, control, expected: str) -> None:
        self.assertTrue(control.poll(10), f"Timed out waiting for writer to report {expected}")
        try:
            self.assertEqual(control.recv(), expected)
        except EOFError:
            self.fail(f"Writer exited before reporting {expected}")

    @staticmethod
    def _stop(process) -> None:
        if process.is_alive():
            process.kill()
        process.join(5)
        process.close()

    def test_four_processes_commit_all_workspace_entries(self) -> None:
        context = multiprocessing.get_context("spawn")
        workers = []
        for worker in range(4):
            control, child = context.Pipe()
            self.addCleanup(control.close)
            process = context.Process(target=_write_entries, args=(self.root, worker, child))
            with child:
                process.start()
            self.addCleanup(self._stop, process)
            workers.append((process, control))

        for _, control in workers:
            self._receive(control, "ready")
        holder = workers[0][1]
        holder.send("start")
        self._receive(holder, "holding")
        for _, control in workers[1:]:
            control.send("start")
        for _, control in workers[1:]:
            self._receive(control, "waiting")

        self.assertEqual(PrivateMemoryStore(self.root, read_only=True).list("workspace", "project-0"), [])
        other = self.root / "other"
        other.mkdir(mode=0o700)
        PrivateMemoryStore(other).set("personal", "", "separate", "value", expected_version=None)
        holder.send("release")

        deadline = time.monotonic() + 60
        for process, _ in workers:
            process.join(max(0, deadline - time.monotonic()))
            self.assertEqual(process.exitcode, 0, f"{process.name} did not complete its writes")
        store = PrivateMemoryStore(self.root)
        for project in range(7):
            entries = store.list("workspace", f"project-{project}")
            self.assertEqual({entry["id"]: entry["value"] for entry in entries},
                             {f"entry-{index}": f"value-{index}" for index in range(project, 400, 7)})

    def test_writer_lock_rejects_unsafe_files(self) -> None:
        store = PrivateMemoryStore(self.root)
        lock = self.root / "memory.db.writer-lock"
        target = self.root / "unrelated"
        target.touch(mode=0o600)
        for kind, create in (
            ("symlink", lambda: lock.symlink_to(target)),
            ("hardlink", lambda: os.link(target, lock)),
            ("fifo", lambda: os.mkfifo(lock, mode=0o600)),
        ):
            with self.subTest(kind=kind), self.assertRaisesRegex(SecurityError, "writer lock"):
                create()
                try:
                    store.set("personal", "", "key", "value", expected_version=None)
                finally:
                    lock.unlink()
        self.assertEqual(target.read_bytes(), b"")

    def test_writer_timeout_occurs_before_sqlite(self) -> None:
        import fcntl

        store = PrivateMemoryStore(self.root)
        lock = self.root / "memory.db.writer-lock"
        lock.touch(mode=0o600)
        with lock.open("rb") as holder, patch.object(memory_layers, "_WRITER_LOCK_TIMEOUT", 0.01), patch.object(
            sqlite3, "connect"
        ) as connect:
            fcntl.flock(holder, fcntl.LOCK_EX)
            with self.assertRaisesRegex(sqlite3.OperationalError, "private memory writer lock"):
                store.set("personal", "", "key", "value", expected_version=None)
            connect.assert_not_called()
        store.set("personal", "", "key", "value", expected_version=None)

    def test_fork_closes_the_child_copy_of_the_writer_lock(self) -> None:
        import fcntl

        store = PrivateMemoryStore(self.root)
        context = multiprocessing.get_context("fork")
        control, child = context.Pipe()
        self.addCleanup(control.close)
        with store._database(write=True):
            fd, = memory_layers._memory_writer_fds
            process = context.Process(target=_check_inherited_lock, args=(child, fd, os.fstat(fd)))
            with child:
                process.start()
            self.addCleanup(self._stop, process)
            self._receive(control, "closed")
            process.join(10)
            self.assertEqual(process.exitcode, 0)
            lock = self.root / "memory.db.writer-lock"
            with lock.open("rb") as contender, self.assertRaises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
