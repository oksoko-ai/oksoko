"""Offline coverage for attempt-bound advisory worker reports."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine, SubtaskSpec
from oksoko.models import Mode, Role, TaskStatus
from oksoko.store import (
    MAX_WORKER_REPORT_CHARS, WORKER_REPORT_KINDS, CheckpointEvidenceError, FencingTokenError, StateStore,
    StoreError, TaskCanceledError,
)


class WorkerReportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "project"
        self.path.mkdir()
        self.paths = resolve_paths(self.root / "oksoko")
        self.paths.ensure_all()
        self.store = StateStore(self.paths.db_file)
        self.project = self.store.register_project(self.path, allowed_providers=["director", "worker"])
        self.director = self.store.create_director_session(self.project.project_id, "director", Mode.TEAM)
        self.fence = {
            "expected_session_id": self.director.session_id,
            "expected_fencing_token": self.director.fencing_token,
        }
        self.session, self.task, self.attempt = self.start_worker()

    def start_worker(self):
        worker = self.store.create_worker_session(
            self.project.project_id, self.director.session_id, self.director.fencing_token,
            "worker", max_parallel_workers=4,
        )
        task, _ = self.store.create_task(
            project_id=self.project.project_id, session_id=worker.session_id, director_provider="director",
            assigned_provider="worker", role=Role.WORKER, mode=Mode.TEAM, description="Inspect the project",
            working_dir=str(self.path),
        )
        self.store.transition_task(task.task_id, TaskStatus.RUNNING, **self.fence)
        attempt = self.store.record_attempt_start(task.task_id, worker.session_id, "worker", 1, None)
        return worker, task, attempt

    def report(self, kind, message="Progress", **overrides):
        return self.store.record_worker_report(**{
            "project_id": self.project.project_id, "task_id": self.task.task_id,
            "attempt_id": self.attempt, "kind": kind, "message": message, **overrides,
        })

    def reports(self):
        return self.store.list_worker_reports(self.project.project_id, self.task.task_id)

    def events(self):
        return self.store.list_events(
            project_id=self.project.project_id, session_id=self.director.session_id,
            event_type="worker.reported", task_id=self.task.task_id,
        )

    def test_supported_kinds_and_done_leaves_managed_completion_evidence_unchanged(self):
        before_task = self.store.get_task(self.task.task_id)
        before_attempts = self.store.list_attempts(self.task.task_id)
        for kind in WORKER_REPORT_KINDS:
            report = self.report(kind)
            self.assertEqual(report["kind"], kind)
            self.assertIs(report["advisory_only"], kind == "done")
            self.assertEqual(report["project_id"], self.project.project_id)
            self.assertEqual(report["task_id"], self.task.task_id)
            self.assertEqual(report["attempt_id"], self.attempt)
            self.assertIn(report, self.reports())
            self.assertIn(report, [event["payload"] for event in self.events()])

        self.assertEqual(self.store.get_task(self.task.task_id), before_task)
        self.assertEqual(self.store.list_attempts(self.task.task_id), before_attempts)
        self.assertFalse(self.store.completion_verified(self.task.task_id))
        self.assertEqual(self.store.list_task_checkpoints(self.project.project_id, self.task.task_id), [])
        with self.assertRaisesRegex(CheckpointEvidenceError, "lacks verified task evidence"):
            self.store.repair_completion_checkpoint(self.project.project_id, self.task.task_id)
        with self.assertRaisesRegex(StoreError, "open execution attempt"):
            self.store.transition_task(self.task.task_id, TaskStatus.SUCCEEDED, **self.fence)
        self.store.record_attempt_finish(self.attempt, status="failed")
        with self.assertRaisesRegex(StoreError, "lacks verified completion evidence"):
            self.store.transition_task(self.task.task_id, TaskStatus.SUCCEEDED, **self.fence)

    def test_message_is_redacted_and_bounded_in_storage(self):
        secret = "fixture-key-value-987654321"
        padding = "x" * MAX_WORKER_REPORT_CHARS
        message = f"api_key={secret}\n{padding}\napi_key={secret}"
        report = self.report("needs_input", message)
        stored, = self.reports()
        notification, = self.events()
        for payload in (report, stored, notification["payload"]):
            self.assertNotIn(secret, payload["message"])
            self.assertIn("[REDACTED]", payload["message"])
            self.assertEqual(len(payload["message"]), MAX_WORKER_REPORT_CHARS)
        with self.assertRaises(ValueError):
            self.report("unsupported")
        with self.assertRaises(ValueError):
            self.report("checkpoint", "   ")
        self.assertEqual(self.reports(), [stored])

    def test_concurrent_reports_coalesce_without_merging_attempts_or_kinds(self):
        first = self.report("checkpoint")
        first_event, = self.events()
        with ThreadPoolExecutor(max_workers=4) as pool:
            submitted = list(pool.map(lambda n: self.report("checkpoint", f"Progress {n}"), range(12)))
        self.assertEqual({report["coalesced_count"] for report in submitted}, set(range(2, 14)))
        self.assertEqual(len({item["latest_report_id"] for item in [first, *submitted]}), 13)

        latest, = self.reports()
        event, = self.events()
        self.assertEqual(event["event_id"], first_event["event_id"])
        self.assertEqual(event["payload"], latest)
        self.assertEqual(latest, max(submitted, key=lambda item: item["coalesced_count"]))
        self.report("stuck")
        self.store.record_attempt_finish(self.attempt, status="failed")
        retry = self.store.record_attempt_start(self.task.task_id, self.session.session_id, "worker", 2, None)
        new = self.report("checkpoint", attempt_id=retry)
        self.assertEqual(new["coalesced_count"], 1)
        self.assertCountEqual(
            [(item["attempt_id"], item["kind"]) for item in self.reports()],
            [(self.attempt, "checkpoint"), (self.attempt, "stuck"), (retry, "checkpoint")],
        )
        self.assertEqual(len(self.events()), 3)

    def test_rejects_wrong_scope_inactive_attempt_and_canceled_task(self):
        other_path = self.root / "other"
        other_path.mkdir()
        other_project = self.store.register_project(other_path, allowed_providers=["worker"])
        other_session, other_task, other_attempt = self.start_worker()
        for wrong in (
            {"project_id": other_project.project_id}, {"project_id": "missing"},
            {"task_id": "missing"}, {"attempt_id": "missing"}, {"attempt_id": other_attempt},
            {"task_id": other_task.task_id}, {"expected_session_id": other_session.session_id},
        ):
            with self.subTest(wrong=wrong), self.assertRaises(FencingTokenError):
                self.report("checkpoint", **wrong)
        with self.assertRaises(StoreError):
            self.store.list_worker_reports(other_project.project_id, self.task.task_id)

        self.store.authorize_attempt_launch(self.attempt, lambda: None, lambda *_: None, in_process=True)
        self.store.record_attempt_finish(self.attempt, status="succeeded", completion_verified=True)
        with self.assertRaises(FencingTokenError):
            self.report("done")
        self.store.transition_task(self.task.task_id, TaskStatus.SUCCEEDED, **self.fence)
        with self.assertRaises(FencingTokenError):
            self.report("checkpoint")
        self.store.request_task_cancel(other_task.task_id, project_id=self.project.project_id)
        with self.assertRaises(TaskCanceledError):
            self.report("done", task_id=other_task.task_id, attempt_id=other_attempt)
        self.assertEqual(self.reports(), [])
        self.assertEqual(self.events(), [])

    def cli(self, *args, env=None, cwd=None):
        source = Path(__file__).resolve().parents[1] / "src"
        return subprocess.run(
            [sys.executable, "-B", "-W", "default", "-m", "oksoko", *args],
            env={**os.environ, "OKSOKO_HOME": str(self.paths.data_dir.parent), "PYTHONPATH": str(source), **(env or {})},
            cwd=cwd or self.root, capture_output=True, text=True, timeout=15, shell=False,
        )

    @unittest.skipIf(os.name == "nt", "The subprocess fixture uses the POSIX OKSOKO_HOME override")
    def test_cli_json_round_trip_from_managed_worker_directory(self):
        worker_dir = self.root / "worktree"
        worker_dir.mkdir()
        env = {
            "OKSOKO_MANAGED_ROLE": "worker", "OKSOKO_MANAGED_PROJECT_ID": self.project.project_id,
            "OKSOKO_MANAGED_SESSION_ID": self.session.session_id, "OKSOKO_TASK_ID": self.task.task_id,
            "OKSOKO_ATTEMPT_ID": self.attempt,
        }
        sent = self.cli("report", "--kind", "needs_input", "--message", "Which format?", "--json",
                        env=env, cwd=worker_dir)
        self.assertEqual((sent.returncode, sent.stderr), (0, ""))
        report = json.loads(sent.stdout)
        self.assertEqual(report["message"], "Which format?")
        for args, expected in [
            (["report", "--attempt", "different", "--kind", "done", "--message", "Finished"], "own attempt"),
            (["report", "--list"], "own attempt"),
            (["status"], "cannot invoke Oksoko control operations"),
        ]:
            denied = self.cli(*args, env=env, cwd=worker_dir)
            self.assertEqual(denied.returncode, 1)
            self.assertIn(expected, denied.stderr)

        base = ("--project", str(self.path))
        explicit = self.cli(
            *base, "--json", "report", "--task", self.task.task_id, "--attempt", self.attempt,
            "--kind", "checkpoint", "--message", "Files inspected",
        )
        self.assertEqual((explicit.returncode, explicit.stderr), (0, ""))
        self.store.record_attempt_finish(self.attempt, status="failed")
        listed = self.cli(*base, "report", "--task", self.task.task_id, "--list", "--json")
        self.assertEqual((listed.returncode, listed.stderr), (0, ""))
        self.assertCountEqual(json.loads(listed.stdout)["reports"], [report, json.loads(explicit.stdout)])
        self.assertEqual(len(self.events()), 2)

    def test_read_only_listing_accepts_an_existing_database_without_report_schema(self):
        with self.store.transaction() as tx:
            tx.execute("DROP TABLE worker_reports")
        reader = StateStore(self.paths.db_file, read_only=True)
        self.assertEqual(reader.list_worker_reports(self.project.project_id, self.task.task_id), [])
        with closing(reader._connect()) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'worker_reports'").fetchone())
        writer = StateStore(self.paths.db_file, create=False)
        report = writer.record_worker_report(
            self.project.project_id, self.task.task_id, self.attempt, "checkpoint", "Migrated",
        )
        self.assertEqual(reader.list_worker_reports(self.project.project_id, self.task.task_id), [report])

    def test_core_passes_current_attempt_binding_and_done_does_not_override_worker_failure(self):
        self.store.record_attempt_finish(self.attempt, status="failed")
        self.store.release_session(self.director.session_id)
        path = self.root / "integration"
        path.mkdir()
        seen = []

        def worker_result(request, _number):
            stdout, stderr = StringIO(), StringIO()
            with patch.dict(os.environ, request.env_overrides), redirect_stdout(stdout), redirect_stderr(stderr):
                status = main(["report", "--kind", "done", "--message", "Ready", "--json"], engine=engine)
            seen.append((status, stdout.getvalue(), stderr.getvalue()))
            return FakeScriptStep(returncode=1, stderr="The simulated worker failed")

        worker = FakeAdapter("worker", dynamic_handler=worker_result)
        engine = OksokoEngine(
            paths=self.paths, registry=AdapterRegistry([FakeAdapter("director"), worker]),
            config=GlobalConfig(max_retries=0),
        )
        project = engine.init_project(path, allowed_providers=["director", "worker"])
        outcome = engine.run_managed_task(
            project_path=path, prompt="TEAM: Gather evidence", director_provider="director", mode=Mode.TEAM,
            subtasks=[SubtaskSpec(description="Inspect the project", provider="worker")],
        )
        self.assertNotEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        status, stdout, stderr = seen[0]
        self.assertEqual((status, stderr), (0, ""))
        report = json.loads(stdout)
        task_id = report["task_id"]
        self.assertIs(report["advisory_only"], True)
        self.assertIn(report["attempt_id"], [row["attempt_id"] for row in self.store.list_attempts(task_id)])
        self.assertNotEqual(self.store.get_task(task_id).status, TaskStatus.SUCCEEDED)
        self.assertFalse(self.store.completion_verified(task_id))
        self.assertEqual(self.store.list_task_checkpoints(project.project_id, task_id), [])
