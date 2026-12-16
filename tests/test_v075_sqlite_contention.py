"""v0.7.5 FIELD-V073-01: StateStore.transaction() survives SQLite write-lock contention."""

from __future__ import annotations

import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from oksoko import store as store_module
from oksoko.store import HEARTBEAT_BUSY_TIMEOUT_MS, StateStore, StoreError


class SqliteContentionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.root.chmod(0o700)
        self.store = StateStore(self.root / "state.db")

    def count_events(self, event_type: str | None = None) -> int:
        conn = sqlite3.connect(self.store.db_path)
        try:
            if event_type is None:
                return conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            return conn.execute("SELECT COUNT(*) FROM events WHERE event_type = ?", (event_type,)).fetchone()[0]
        finally:
            conn.close()

    def hold_lock(self, seconds: float, mode: str = "IMMEDIATE") -> tuple[threading.Thread, threading.Event]:
        locked = threading.Event()

        def run() -> None:
            conn = sqlite3.connect(self.store.db_path, isolation_level=None)
            try:
                conn.execute(f"BEGIN {mode}")
                locked.set()
                time.sleep(seconds)
                conn.execute("ROLLBACK")
            finally:
                conn.close()

        thread = threading.Thread(target=run)
        thread.start()
        self.assertTrue(locked.wait(5))
        return thread, locked

    def test_write_succeeds_after_brief_competing_lock(self) -> None:
        # Per-attempt busy timeout is tiny, so success requires the retry loop.
        thread, _ = self.hold_lock(0.6)
        try:
            with mock.patch.object(store_module, "SQLITE_BUSY_TIMEOUT_MS", 20):
                event_id = self.store.append_event("contention.ok", "test", {"n": 1})
        finally:
            thread.join()
        self.assertGreater(event_id, 0)
        self.assertEqual(self.count_events("contention.ok"), 1)

    def test_exclusive_lock_also_recovers(self) -> None:
        thread, _ = self.hold_lock(0.4, "EXCLUSIVE")
        try:
            with mock.patch.object(store_module, "SQLITE_BUSY_TIMEOUT_MS", 20):
                self.store.append_event("contention.excl", "test")
        finally:
            thread.join()
        self.assertEqual(self.count_events("contention.excl"), 1)

    def test_sustained_contention_fails_bounded_with_original_error(self) -> None:
        thread, _ = self.hold_lock(2.5)
        try:
            with mock.patch.object(store_module, "SQLITE_BUSY_TIMEOUT_MS", 20), \
                    mock.patch.object(store_module, "SQLITE_ACQUIRE_BUDGET_MS", 300):
                start = time.monotonic()
                with self.assertRaises(sqlite3.OperationalError) as ctx:
                    self.store.append_event("never", "test")
                elapsed = time.monotonic() - start
        finally:
            thread.join()
        self.assertTrue(store_module.is_sqlite_contention(ctx.exception))
        self.assertLess(elapsed, 1.5)
        self.assertEqual(self.count_events("never"), 0)
        # Store remains usable once the lock is gone.
        self.store.append_event("after", "test")
        self.assertEqual(self.count_events("after"), 1)

    def test_heartbeat_probe_is_bounded(self) -> None:
        thread, _ = self.hold_lock(2.5)
        try:
            with mock.patch.object(store_module, "SQLITE_EXPLICIT_ACQUIRE_BUDGET_MS", 400):
                start = time.monotonic()
                with self.assertRaises(sqlite3.OperationalError):
                    with self.store.transaction(busy_timeout_ms=HEARTBEAT_BUSY_TIMEOUT_MS):
                        self.fail("body must not run without the lock")  # pragma: no cover
                elapsed = time.monotonic() - start
        finally:
            thread.join()
        self.assertGreaterEqual(elapsed, 0.3)
        self.assertLess(elapsed, 1.5)

    def test_non_contention_connect_error_not_retried(self) -> None:
        calls = []

        def boom() -> sqlite3.Connection:
            calls.append(1)
            raise sqlite3.OperationalError("disk I/O error")

        with mock.patch.object(self.store, "_connect", boom):
            with self.assertRaisesRegex(sqlite3.OperationalError, "disk I/O"):
                with self.store.transaction():
                    pass
        self.assertEqual(len(calls), 1)

    def test_non_contention_begin_error_not_retried_and_conn_closed(self) -> None:
        attempts = []
        closed = []

        class FakeConn:
            in_transaction = False

            def execute(self, sql: str, *args: object) -> None:
                if sql.startswith("BEGIN"):
                    attempts.append(1)
                    raise sqlite3.OperationalError("attempt to write a readonly database")

            def close(self) -> None:
                closed.append(1)

        with mock.patch.object(self.store, "_connect", lambda: FakeConn()):
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                with self.store.transaction():
                    pass
        self.assertEqual(len(attempts), 1)
        self.assertEqual(len(closed), 1)

    def test_failed_attempts_close_connections(self) -> None:
        closed = []
        real_connect = self.store._connect
        fail_first = [3]

        def flaky() -> sqlite3.Connection:
            conn = real_connect()
            if fail_first[0] > 0:
                fail_first[0] -= 1

                class Wrapper:
                    in_transaction = False

                    def execute(self, sql: str, *args: object) -> None:
                        raise sqlite3.OperationalError("database is locked")

                    def close(self) -> None:
                        closed.append(1)
                        conn.close()

                return Wrapper()  # type: ignore[return-value]
            return conn

        with mock.patch.object(self.store, "_connect", flaky):
            self.store.append_event("flaky", "test")
        self.assertEqual(len(closed), 3)
        self.assertEqual(self.count_events("flaky"), 1)

    def test_body_exception_rolls_back_and_runs_once(self) -> None:
        runs = []
        with self.assertRaises(ValueError):
            with self.store.transaction() as tx:
                runs.append(1)
                self.store.append_event("partial", "test", conn=tx)
                raise ValueError("body failed")
        self.assertEqual(len(runs), 1)
        self.assertEqual(self.count_events("partial"), 0)

    def test_body_contention_error_is_not_retried(self) -> None:
        runs = []
        with self.assertRaises(sqlite3.OperationalError):
            with self.store.transaction() as tx:
                runs.append(1)
                self.store.append_event("partial2", "test", conn=tx)
                raise sqlite3.OperationalError("database is locked")
        self.assertEqual(len(runs), 1)
        self.assertEqual(self.count_events("partial2"), 0)

    def test_read_only_store_still_rejects_writes(self) -> None:
        reader = StateStore.live_read(self.store.db_path)
        with self.assertRaises((StoreError, sqlite3.OperationalError)):
            with reader.transaction():
                pass  # pragma: no cover

    def test_parallel_writers_all_complete(self) -> None:
        threads_n, per_thread = 8, 10
        errors: list[BaseException] = []

        def worker(idx: int) -> None:
            try:
                for n in range(per_thread):
                    self.store.append_event("parallel", f"w{idx}", {"n": n})
            except BaseException as exc:  # noqa: BLE001 - collected for assertion
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(threads_n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(errors, [])
        self.assertEqual(self.count_events("parallel"), threads_n * per_thread)


if __name__ == "__main__":
    unittest.main()
