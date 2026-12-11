"""Offline RC9 SQLite write-boundary checks."""

import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from threading import Event
from time import perf_counter
from unittest import TestCase
from unittest.mock import patch

import test_rc5_stabilization as fixtures
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.cli import main
from oksoko.mcp_server import OksokoMCPServer
from oksoko.models import TaskStatus
from oksoko.store import FencingTokenError, SCHEMA_VERSION, StateStore, StoreError, is_sqlite_contention
from oksoko.security import redact_secrets


class StoreBoundaries(TestCase):
    setUp = fixtures.RC5StabilizationTests.setUp
    git = fixtures.RC5StabilizationTests.git
    engine = fixtures.RC5StabilizationTests.engine
    run_task = fixtures.RC5StabilizationTests.run_task
    wait_for = fixtures.RC5StabilizationTests.wait_for

    def test_failed_run_writer_transactions_are_short(self):
        marker = "fixture-before-retention-limit"
        tail = "fixture-after-retention-limit"
        stderr = "PASSWORD=" + marker + "\n" + "0123456789abcdef" * (16 * 1024 - 8) + "\nAPI_KEY=" + tail
        fixture = self.root / "failed-stderr"
        fixture.write_text(stderr)
        command = [sys.executable, "-I", "-B", "-c",
                   "from pathlib import Path; import sys; sys.stderr.write(Path(sys.argv[1]).read_text()); sys.exit(1)",
                   str(fixture)]
        fake = FakeAdapter("d", script=[FakeScriptStep(returncode=1)])
        engine = self.engine(fake)
        original = engine.store.transaction
        open_transactions = 0
        writer_times = []
        observed_sizes = []

        @contextmanager
        def measured(**kwargs):
            nonlocal open_transactions
            with original(**kwargs) as db:
                start = perf_counter()
                open_transactions += 1
                try:
                    yield db
                finally:
                    open_transactions -= 1
                    writer_times.append(perf_counter() - start)

        def measured_redact(text):
            if open_transactions:
                observed_sizes.append(len(text))
            return redact_secrets(text)

        with (
            patch.object(fake, "build_command", return_value=command),
            patch.object(engine.store, "transaction", side_effect=measured),
            patch("oksoko.security.redact_secrets", side_effect=measured_redact),
            patch("oksoko.store.redact_secrets", side_effect=measured_redact),
        ):
            outcome = self.run_task(engine, idempotency_key="long-failure")
        self.assertEqual(outcome.task.status, TaskStatus.FAILED)
        stored = engine.store.get_task(outcome.task.task_id).error_message
        self.assertEqual(stored, "process_error")
        attempt, = engine.store.list_attempts(outcome.task.task_id)
        self.assertEqual(attempt["error_message"], stored)
        self.assertLessEqual(max(observed_sizes, default=0), 8192)
        self.assertLessEqual(max(writer_times), 0.25)
        for path in Path(engine.paths.state_dir).parent.rglob("*"):
            if path.is_file():
                body = path.read_bytes()
                self.assertNotIn(marker.encode(), body)
                self.assertNotIn(tail.encode(), body)
        print(f"RC9 longest writer body: {max(writer_times):.5f}s")

    def test_heartbeat_survives_transient_writer_lock(self):
        fake = FakeAdapter("d")
        engine = self.engine(fake)
        project = engine.require_project(self.repo)
        release_child = self.root / "release-child"
        command = [sys.executable, "-I", "-B", "-c", """
from pathlib import Path
import sys
import time

release = Path(sys.argv[1])
deadline = time.monotonic() + 30
while not release.exists():
    if time.monotonic() >= deadline:
        sys.exit("fixture never released the child")
    time.sleep(0.01)
print("OK")
""", str(release_child)]
        writer_acquired = Event()
        contention_observed = Event()
        renew = engine.store.renew_execution_lease

        def observe_renewal(session_id):
            try:
                renew(session_id)
            except sqlite3.OperationalError as exc:
                if writer_acquired.is_set() and is_sqlite_contention(exc):
                    contention_observed.set()
                raise

        def acknowledged():
            task = engine.store.find_task_by_idempotency_key(project.project_id, "delay")
            return task and any(row["launch_acknowledged"] for row in engine.store.list_attempts(task.task_id))

        def heartbeat_events():
            return engine.store.list_events(project_id=project.project_id, event_type="lease.heartbeat_delayed")

        with (
            patch("oksoko.core.LEASE_HEARTBEAT_SECONDS", 0.05),
            patch("oksoko.core.random.uniform", return_value=1.0),
            patch.object(fake, "build_command", return_value=command),
            patch.object(engine.store, "renew_execution_lease", side_effect=observe_renewal),
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            future = executor.submit(self.run_task, engine, idempotency_key="delay")
            try:
                self.wait_for(acknowledged)
                with closing(sqlite3.connect(engine.paths.db_file, isolation_level=None)) as writer, writer:
                    writer.execute("BEGIN IMMEDIATE")
                    writer_acquired.set()
                    started = perf_counter()
                    opened = StateStore(engine.paths.db_file)
                    self.assertTrue(opened.get_lease(project.project_id).active)
                    self.assertLess(perf_counter() - started, 1)
                    self.assertTrue(contention_observed.wait(8), "Heartbeat did not hit the writer lock")
                    prior_events = {event["event_id"] for event in heartbeat_events()}
                    writer.execute("ROLLBACK")

                def recovered():
                    return next((event for event in heartbeat_events() if event["event_id"] not in prior_events), None)

                delayed = self.wait_for(recovered)
                self.assertGreaterEqual(delayed["payload"]["retries"], 1)
            finally:
                release_child.touch()
            self.assertEqual(future.result(timeout=5).task.status, TaskStatus.SUCCEEDED)

    def test_heartbeat_definitive_loss_still_cancels(self):
        fake = FakeAdapter("d", script=[FakeScriptStep(sleep_seconds=30)])
        engine = self.engine(fake)
        project = engine.require_project(self.repo)
        original = engine.store.renew_execution_lease

        def fail_after_acknowledgement(session_id):
            task = engine.store.find_task_by_idempotency_key(project.project_id, "fenced")
            if task and any(attempt["launch_acknowledged"] for attempt in engine.store.list_attempts(task.task_id)):
                raise FencingTokenError("fixture fence revoked")
            original(session_id)

        with (
            patch("oksoko.core.LEASE_HEARTBEAT_SECONDS", 0.2),
            patch.object(engine.store, "renew_execution_lease", side_effect=fail_after_acknowledgement),
            self.assertRaisesRegex(FencingTokenError, "Lost execution heartbeat"),
        ):
            self.run_task(engine, idempotency_key="fenced")
        task = engine.store.find_task_by_idempotency_key(project.project_id, "fenced")
        self.assertTrue(any(attempt["launch_acknowledged"] for attempt in engine.store.list_attempts(task.task_id)))
        self.assertEqual(task.status, TaskStatus.NEEDS_REVIEW)

    def test_rc8_database_migrates_without_data_loss(self):
        db_path = self.root / "baseline.sqlite"
        original = (Path(__file__).with_name("fixtures") / "rc9" / "rc8_state.sql").read_text()
        sql = original.replace("__PROJECT_DIR__", str(self.repo)).replace("__LAB_ROOT__", str(self.root))
        sql = sql.replace("__DIRECTORY_IDENTITY__", StateStore._directory_identity(self.repo))
        with closing(sqlite3.connect(db_path)) as db, db:
            db.executescript(sql)
            original_tasks = db.execute("SELECT * FROM tasks ORDER BY task_id")
            original_columns = ", ".join(column[0] for column in original_tasks.description)
            before = original_tasks.fetchall()
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (0,))
        opened = StateStore(db_path)
        with closing(sqlite3.connect(opened.db_path)) as db, db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (SCHEMA_VERSION,))
            self.assertEqual(db.execute(f"SELECT {original_columns} FROM tasks ORDER BY task_id").fetchall(), before)
            self.assertEqual(db.execute("SELECT account_switch_json FROM tasks").fetchall(), [(None,)] * len(before))
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("wal",))
            db.execute("PRAGMA user_version = 999")
        with self.assertRaisesRegex(StoreError, "newer version"):
            StateStore(db_path)

    def test_sqlite_errors_in_cli_and_mcp_are_safe_and_recoverable(self):
        engine = self.engine(FakeAdapter("d"))
        failure = sqlite3.OperationalError("database is locked\nPASSWORD=fixture-sensitive-sql-error")
        err = StringIO()
        with patch.object(engine, "get_status", side_effect=failure), redirect_stderr(err), redirect_stdout(StringIO()):
            self.assertEqual(main(["--project", str(self.repo), "status"], engine=engine), 1)
        self.assertEqual(len(err.getvalue().splitlines()), 1)
        self.assertIn("busy", err.getvalue())
        self.assertNotIn("fixture-sensitive-sql-error", err.getvalue())
        server = OksokoMCPServer(engine, bound_project_path=self.repo)
        server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        request = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "oksoko_status", "arguments": {"project_path": str(self.repo)}}}
        with patch.object(server, "_call_tool", side_effect=failure):
            refusal = server.handle_message(request)
        self.assertTrue(refusal["result"]["isError"])
        self.assertNotIn("fixture-sensitive-sql-error", str(refusal))
        self.assertFalse(server.handle_message(request)["result"]["isError"])

    def test_cleanup_does_not_mask_original_error(self):
        engine = self.engine(FakeAdapter("d"))
        with (
            patch.object(engine.store, "save_checkpoint", side_effect=OSError("fixture publication failure")),
            patch.object(engine.store, "release_session", side_effect=sqlite3.OperationalError("database is locked")),
            self.assertLogs("oksoko.core", level="WARNING"),
            self.assertRaisesRegex(OSError, "fixture publication failure"),
        ):
            engine.handover(self.repo, "d")
