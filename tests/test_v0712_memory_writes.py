"""Regression tests for concurrent writes to private memory."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from oksoko import memory_layers
from oksoko.memory_layers import PrivateMemoryStore


class MemoryWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_concurrent_workspace_inserts_across_store_instances(self) -> None:
        start = threading.Barrier(4)
        connect = sqlite3.connect

        def connect_without_busy_wait(*args, **kwargs):
            return connect(*args, timeout=0, **kwargs)

        def insert_entries(worker: int) -> None:
            store = PrivateMemoryStore(self.root)
            start.wait(timeout=5)
            for index in range(25):
                project = f"project-{index % 5}"
                entry = f"entry-{worker}-{index}"
                store.set("workspace", project, entry, entry, expected_version=None)

        with patch.object(sqlite3, "connect", connect_without_busy_wait):
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(insert_entries, range(4)))

        store = PrivateMemoryStore(self.root)
        for project in range(5):
            expected = {f"entry-{worker}-{index}" for worker in range(4) for index in range(project, 25, 5)}
            entries = store.list("workspace", f"project-{project}")
            self.assertEqual({entry["id"] for entry in entries}, expected)

    def test_waiter_survives_rollback_and_other_databases_and_reads_can_proceed(self) -> None:
        store = PrivateMemoryStore(self.root)
        store.set("workspace", "project", "existing", "original", expected_version=None)
        other_dir = self.root / "other"
        other_dir.mkdir(mode=0o700)
        other = PrivateMemoryStore(other_dir)
        # Windows state validation rejects parent traversal components.
        alias = PrivateMemoryStore(self.root if os.name == "nt" else other_dir / "..")
        active = threading.Event()
        release = threading.Event()
        contender_at_lock = threading.Event()
        observed_locks = []
        write_lock = memory_layers._memory_write_lock

        def observe_lock(path: Path):
            lock = write_lock(path)
            if path in (store.path, alias.path):
                observed_locks.append(lock)
                if len(observed_locks) == 2:
                    contender_at_lock.set()
            return lock

        def fail_transaction() -> None:
            with self.assertRaisesRegex(RuntimeError, "injected transaction failure"):
                with store._database(write=True) as db:
                    db.execute("DELETE FROM entries")
                    active.set()
                    self.assertTrue(release.wait(timeout=10))
                    raise RuntimeError("injected transaction failure")

        def read_and_write_elsewhere() -> list[dict]:
            other.set("workspace", "project", "separate", "value", expected_version=None)
            return PrivateMemoryStore(self.root, read_only=True).list("workspace", "project")

        with patch.object(memory_layers, "_memory_write_lock", observe_lock):
            with ThreadPoolExecutor(max_workers=3) as pool:
                failed = pool.submit(fail_transaction)
                try:
                    self.assertTrue(active.wait(timeout=5))
                    waiter = pool.submit(alias.set, "workspace", "project", "after", "value", expected_version=None)
                    self.assertTrue(contender_at_lock.wait(timeout=5))
                    holder_lock, waiter_lock = observed_locks
                    self.assertIs(holder_lock, waiter_lock)
                    self.assertTrue(waiter_lock.locked())
                    visible = pool.submit(read_and_write_elsewhere).result(timeout=5)
                    self.assertEqual([entry["id"] for entry in visible], ["existing"])
                finally:
                    release.set()
                failed.result(timeout=5)
                waiter.result(timeout=5)

        self.assertEqual([entry["id"] for entry in store.list("workspace", "project")], ["after", "existing"])

    def test_failed_connection_releases_registry_entry(self) -> None:
        store = PrivateMemoryStore(self.root)
        key = os.path.normcase(os.path.realpath(store.path))
        with patch.object(sqlite3, "connect", side_effect=sqlite3.OperationalError("injected connect failure")):
            with self.assertRaisesRegex(sqlite3.OperationalError, "injected connect failure"):
                store.set("workspace", "project", "retry", "value", expected_version=None)
        self.assertNotIn(key, memory_layers._memory_write_locks)

        entry = PrivateMemoryStore(self.root).set("workspace", "project", "retry", "value", expected_version=None)
        self.assertEqual(store.list("workspace", "project"), [entry])
        self.assertNotIn(key, memory_layers._memory_write_locks)
