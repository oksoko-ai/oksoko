"""Offline regression tests for attempt and panel metric attribution."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationService
from oksoko.core import OksokoEngine
from oksoko.git_utils import _run_git
from oksoko.store import SCHEMA_VERSION, StateStore, StoreError
from oksoko.work import WorkService
from oksoko.work_execution import WorkExecution


class ModelAttributionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project = self.root / "project"
        self.project.mkdir()

    def engine(self, *adapters):
        names = [adapter.name for adapter in adapters]
        engine = OksokoEngine(
            paths=resolve_paths(self.root / "oksoko"),
            registry=AdapterRegistry(list(adapters)),
            config=GlobalConfig(allowed_providers=names, max_retries=0),
        )
        engine.init_project(self.project, allowed_providers=names)
        return engine

    def cli_run(self, engine, *args):
        output = StringIO()
        with redirect_stdout(output):
            status = main(["--project", str(self.project), "--json", "run", "Review this task", *args],
                          engine=engine)
        self.assertEqual(status, 0, output.getvalue())
        return json.loads(output.getvalue())

    def test_explicit_model_and_unspecified_model(self):
        fake = FakeAdapter("fixture")
        engine = self.engine(fake)
        for expected, flags in (("X", ["--model", "X"]), (None, [])):
            with self.subTest(model=expected):
                result = self.cli_run(engine, *flags)
                attempt, = engine.store.list_attempts(result["task_id"])
                self.assertEqual(fake.calls[-1].model, expected)
                self.assertEqual((attempt["model"], attempt["effort"]), (expected, None))

    def test_profile_models_recorded_on_director_and_worker(self):
        _run_git(["init", "-q"], self.project).check_returncode()
        _run_git(["-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit",
                  "--no-gpg-sign", "--allow-empty", "-qm", "Fixture"], self.project).check_returncode()
        director = FakeAdapter("director")
        worker = FakeAdapter("worker")
        for adapter in (director, worker):
            adapter.explicit_dispatch_only = True
            adapter.default_model = adapter.name + "-model"
        engine = self.engine(director, worker)
        result = self.cli_run(engine, "--agent", "director", "--delegate", "worker:Review the task")
        for adapter, task in ((director, result), (worker, result["worker_results"][0])):
            with self.subTest(provider=adapter.name):
                attempt, = engine.store.list_attempts(task["task_id"])
                self.assertEqual(adapter.calls[0].model, adapter.default_model)
                self.assertEqual((attempt["model"], attempt["effort"]), (adapter.default_model, None))

    def test_migrate_rc8_v2_and_v5_preserving_attempts(self):
        fixture = Path(__file__).with_name("fixtures") / "rc9" / "rc8_state.sql"
        for version in (0, 2, 5):
            with self.subTest(version=version):
                path = self.root / f"v{version}.db"
                with closing(sqlite3.connect(path)) as db:
                    db.executescript(fixture.read_text(encoding="utf-8"))
                    if version == 2:
                        db.execute("PRAGMA user_version = 2")
                    elif version == 5:
                        # Populate the rest of the state schema while retaining the original attempt rows.
                        db.execute("ALTER TABLE attempts RENAME TO legacy_attempts")
                        StateStore(path)
                        db.executescript("""
                            DROP TABLE attempts;
                            ALTER TABLE legacy_attempts RENAME TO attempts;
                            ALTER TABLE attempts ADD COLUMN worker_quota_pool TEXT;
                            CREATE INDEX idx_attempts_running_pool ON attempts(worker_quota_pool, provider)
                                WHERE status = 'running';
                            UPDATE attempts SET worker_quota_pool = 'legacy-pool';
                            PRAGMA user_version = 5;
                        """)
                    db.row_factory = sqlite3.Row
                    before = [dict(row) for row in db.execute("SELECT * FROM attempts")]
                    self.assertTrue(before)
                    self.assertNotIn("model", before[0])
                    self.assertNotIn("effort", before[0])
                    with self.assertRaisesRegex(StoreError, "migration before read-only access"):
                        StateStore(path, read_only=True)
                    self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], version)
                    StateStore(path)
                    self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                store = StateStore(path, read_only=True)
                for original in before:
                    migrated, = store.list_attempts(original["task_id"])
                    self.assertEqual({key: migrated[key] for key in original}, original)
                    self.assertEqual((migrated["model"], migrated["effort"]), (None, None))

    def test_future_schema_still_refused(self):
        path = self.root / "future.db"
        with closing(sqlite3.connect(path)) as db:
            db.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        for read_only in (True, False):
            with self.subTest(read_only=read_only), self.assertRaisesRegex(StoreError, "newer version"):
                StateStore(path, read_only=read_only)

    def test_metrics_copy_both_fields_from_the_attempt(self):
        engine = self.engine(FakeAdapter("fixture"))
        service = WorkService(ConversationService(engine), start=False)
        self.addCleanup(service.close)
        job = service.submit(None, {"text": "Review the task", "mode": "analysis", "request_id": "example"})
        record_attempt = engine.store.record_attempt_start

        # Seed a recorded effort independently of the current dispatch policy.
        def with_effort(*args, **kwargs):
            kwargs["effort"] = "high"
            return record_attempt(*args, **kwargs)

        with patch.object(engine.store, "record_attempt_start", side_effect=with_effort):
            outcome = engine.run_managed_task(project_path=self.project, prompt="Review the task", model="X")
        WorkExecution(service, service._claim())._metrics("author", outcome, {})
        metric, = service.get(job["id"])["metrics"]
        self.assertEqual((metric["model"], metric["effort"]), ("X", "high"))

    def test_legacy_panel_rows_preserve_performance(self):
        conversations = ConversationService(self.engine(FakeAdapter("fixture")))
        service = WorkService(conversations, start=False)
        self.addCleanup(service.close)
        jobs = [service.submit(None, {"text": "Review the task", "mode": "analysis", "request_id": str(i)})
                for i in range(3)]
        with conversations._database() as db:
            db.executescript("""
                DROP TABLE panel_work_metrics;
                CREATE TABLE panel_work_metrics (
                    attempt_id TEXT PRIMARY KEY, work_id TEXT NOT NULL REFERENCES panel_work(id),
                    stage TEXT NOT NULL, task_id TEXT NOT NULL, category TEXT NOT NULL,
                    role TEXT NOT NULL, provider TEXT NOT NULL, duration_seconds REAL NOT NULL,
                    quota_points REAL, tokens INTEGER, verification INTEGER, created_at TEXT NOT NULL
                );
            """)
            db.executemany(
                """INSERT INTO panel_work_metrics
                   (attempt_id, work_id, stage, task_id, category, role, provider, duration_seconds,
                    verification, created_at)
                   VALUES (?, ?, 'author', 'task', 'analysis:review', 'director', 'fixture', ?, ?, CURRENT_TIMESTAMP)""",
                [(f"attempt-{i}", job["id"], i + 1, i != 0) for i, job in enumerate(jobs)],
            )
        before = service.performance("analysis:review", "director")
        self.assertEqual(before, {"fixture": (2 / 3, 2.0, 3)})
        reopened = WorkService(conversations, start=False)
        self.addCleanup(reopened.close)
        for job in jobs:
            metric, = reopened.get(job["id"])["metrics"]
            self.assertEqual((metric["model"], metric["effort"]), (None, None))
        self.assertEqual(reopened.performance("analysis:review", "director"), before)
