"""Offline coverage for the event catalog and Flight Recorder."""

import ast
import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main as cli_main
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine, PolicyViolationError, SubtaskSpec
from oksoko.models import PermissionScope, TaskStatus
from oksoko.observability import EVENT_CATALOG, build_timeline, format_timeline, is_known_event_type, list_event_types
from oksoko.store import StateStore, StoreError


class EventCatalogTests(unittest.TestCase):
    def test_catalog_matches_event_emitters(self):
        literals = set()
        source = Path(__file__).resolve().parents[1] / "src" / "oksoko"
        for file in source.rglob("*.py"):
            for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
                if not isinstance(node, ast.Call):
                    continue
                name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
                if name not in {"append_event", "record_event"}:
                    continue
                event_arg = next((kw.value for kw in node.keywords if kw.arg == "event_type"), None)
                position = 0 if name == "append_event" else 1
                if event_arg is None and len(node.args) > position:
                    event_arg = node.args[position]
                branches = (event_arg.body, event_arg.orelse) if isinstance(event_arg, ast.IfExp) else (event_arg,)
                literals.update(branch.value for branch in branches
                                if isinstance(branch, ast.Constant) and isinstance(branch.value, str))
        # The records of an earlier version keep their explanation.
        earlier = {f"worktree.cleanup_{kind}" for kind in ("completed", "fingerprint", "pending")}
        self.assertEqual(set(EVENT_CATALOG), literals | earlier)
        self.assertEqual(list_event_types(), tuple(sorted(EVENT_CATALOG)))
        self.assertTrue(is_known_event_type("task.created"))
        self.assertFalse(is_known_event_type("fixture.unknown"))


class TimelineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.paths = resolve_paths(self.root / "home")
        self.enterContext(patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "", "OKSOKO_HOME": str(self.root / "home")}))
        self.director = FakeAdapter("director")
        self.limited = FakeAdapter("limited", script=[FakeScriptStep(returncode=1, stderr="429 quota exceeded")])
        self.writer = FakeAdapter("writer", script=[FakeScriptStep(write_file=("artifact.txt", "fixture"))])
        self.engine = OksokoEngine(
            paths=self.paths, registry=AdapterRegistry([self.director, self.limited, self.writer]),
        )
        self.project_id = self.engine.init_project(
            self.project, allowed_providers=["director", "limited", "writer"], auto_failover=True,
        ).project_id

    def run_solo(self):
        return self.engine.run_managed_task(
            project_path=self.project, prompt="SOLO: Inspect fixture", director_provider="director",
        ).task.task_id

    def timeline(self, task_id):
        return self.engine.get_task_timeline(self.project_id, task_id)

    def test_team_failover_and_checkpoint_deliverable(self):
        def git(*args):
            subprocess.run(["git", *args], cwd=self.project, check=True, capture_output=True)

        git("init", "-b", "main")
        git("-c", "user.name=Test", "-c", "user.email=test@oksoko.local", "commit", "--allow-empty", "-m", "Initial")
        outcome = self.engine.run_managed_task(
            project_path=self.project,
            prompt="TEAM: Review the fixture and write the artifact",
            director_provider="director",
            model="fixture-model",
            permission_scope=PermissionScope.WORKSPACE_WRITE,
            subtasks=[
                SubtaskSpec("Write artifact", provider="limited", permission_scope=PermissionScope.WORKSPACE_WRITE,
                            idempotent=True),
                SubtaskSpec("Review fixture", provider="director"),
            ],
        )
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        task_id = outcome.task.task_id
        worker_id = outcome.worker_results[0]["task_id"]
        manifest = Path(outcome.worker_results[0]["deliverable_path"]) / "manifest.json"
        digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
        timeline = self.timeline(task_id)
        self.assertEqual(timeline, self.timeline(task_id))
        self.assertEqual(timeline["task"]["director_provider"], "director")
        self.assertEqual({lane["task_id"] for lane in timeline["worker_lanes"]},
                         {worker["task_id"] for worker in outcome.worker_results})
        attempts = [entry["data"] for entry in timeline["entries"] if entry["kind"] == "attempt"]
        worker_attempts = [attempt for attempt in attempts if attempt["task_id"] == worker_id]
        self.assertEqual([(attempt["provider"], attempt["error_kind"]) for attempt in worker_attempts],
                         [("limited", "quota_exhausted"), ("writer", "none")])
        director_attempt, = [attempt for attempt in attempts if attempt["task_id"] == task_id]
        self.assertEqual(director_attempt["model"], "fixture-model")
        self.assertEqual(director_attempt["auth_profile"], "default")
        self.assertGreater(director_attempt["pid"], 0)
        self.assertGreater(director_attempt["pgid"], 0)
        self.assertGreaterEqual(director_attempt["duration_seconds"], 0)
        failover, = [entry for entry in timeline["entries"]
                     if entry["data"].get("event_type") == "failover.worker_subtask"]
        self.assertEqual((failover["lane"], failover["role"]), (worker_id, "worker"))
        self.assertEqual(failover["data"]["payload"]["to"], "writer")
        checkpoint, = [entry["data"] for entry in timeline["entries"]
                       if entry["data"].get("checkpoint_id") == outcome.checkpoint_id and entry["kind"] == "checkpoint"]
        self.assertFalse(checkpoint["pending_publication"])
        self.assertEqual(checkpoint["deliverables"], [
            {"task_id": worker_id, "manifest_sha256": digest, "status": "succeeded"},
        ])
        self.assertIn(digest, format_timeline(timeline))

        with self.engine.store.transaction() as conn:
            timestamp = "2026-01-01T00:00:00Z"
            conn.execute("UPDATE attempts SET started_at = ?, finished_at = ?", (timestamp, timestamp))
            conn.execute("UPDATE events SET created_at = ?", (timestamp,))
        worker_history = [entry["data"]["provider"] if entry["kind"] == "attempt" else "failover"
                          for entry in self.timeline(task_id)["entries"] if entry["lane"] == worker_id
                          and (entry["kind"] == "attempt"
                               or entry["data"].get("event_type") == "failover.worker_subtask")]
        self.assertEqual(worker_history, ["limited", "failover", "writer"])

    def test_redacts_legacy_state_and_keeps_log_as_reference(self):
        task_id = self.run_solo()
        corpus_path = Path(__file__).with_name("fixtures") / "rc9" / "redaction_corpus.json"
        corpus = json.loads(corpus_path.read_text(encoding="utf-8"))
        raw_inputs = [row["input"] for row in corpus]
        log_path = self.root / "raw.log"
        log_marker = "Opaque transcript unique to the log"
        log_path.write_text(log_marker, encoding="utf-8")
        legacy_text = "\n".join(raw_inputs)
        # Simulate state from before the journal sanitized payloads on insert.
        with self.engine.store.transaction() as conn:
            conn.execute("UPDATE tasks SET description = ? WHERE task_id = ?", (legacy_text, task_id))
            conn.execute("UPDATE attempts SET log_path = ?, output_summary = ? WHERE task_id = ?",
                         (str(log_path), log_marker, task_id))
            conn.execute("UPDATE checkpoints SET summary = ? WHERE task_id = ?", (legacy_text, task_id))
            conn.execute(
                "UPDATE events SET actor = ?, payload_json = ? WHERE event_type = 'task.created' AND task_id = ?",
                (legacy_text, json.dumps({"details": raw_inputs, raw_inputs[0]: {"token": "opaque secret"}}), task_id),
            )
        timeline = self.timeline(task_id)
        self.assertEqual(next(entry["data"]["log_path"] for entry in timeline["entries"]
                              if entry["kind"] == "attempt"), str(log_path))
        for output in (json.dumps(timeline), format_timeline(timeline)):
            self.assertIn("[REDACTED]", output)
            self.assertIn(str(log_path), output)
            self.assertNotIn(log_marker, output)
            self.assertNotIn("opaque secret", output)
            for row in corpus:
                for secret in row["absent"]:
                    with self.subTest(case=row["name"]):
                        self.assertNotIn(secret, output)

    def test_project_scope_and_managed_worker_context(self):
        task_id = self.run_solo()
        other = self.root / "other"
        other.mkdir()
        other_id = self.engine.init_project(other).project_id
        for project, task in ((other_id, task_id), (self.project_id, "missing")):
            with self.assertRaisesRegex(StoreError, "Task not found in the requested project"):
                self.engine.get_task_timeline(project, task)
        with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "worker"}):
            with self.assertRaisesRegex(PolicyViolationError, "Managed workers"):
                self.timeline(task_id)

    def test_read_only_store_and_event_paging(self):
        task_id = self.run_solo()
        with self.engine.store.transaction() as conn, patch(
            "oksoko.store.utc_now_iso", return_value="2020-01-01T00:00:00Z",
        ):
            expected_ids = [
                self.engine.store.append_event(
                    "fixture.unknown", "fixture", project_id=self.project_id, task_id=task_id, conn=conn,
                )
                for _ in range(501)
            ]
        store = StateStore(self.paths.db_file, read_only=True)
        with patch.object(store, "transaction", side_effect=AssertionError("trace must not write")):
            timeline = build_timeline(store, self.project_id, task_id)
        self.assertEqual(expected_ids, [entry["data"]["event_id"] for entry in timeline["entries"][:501]])

    def test_cli_prints_plain_text_and_json_in_read_only_mode(self):
        task_id = self.run_solo()
        flags = ["--project", str(self.project)]
        for command in ([*flags, "trace", task_id, "--json"], ["--json", *flags, "trace", task_id],
                        [*flags, "trace", task_id]):
            with self.subTest(command=command), redirect_stdout(io.StringIO()) as stdout, \
                    redirect_stderr(io.StringIO()) as stderr, patch.object(
                        StateStore, "transaction", side_effect=AssertionError("trace must not write"),
                    ):
                self.assertEqual(cli_main(command), 0, stderr.getvalue())
                self.assertEqual(stderr.getvalue(), "")
                if "--json" in command:
                    self.assertEqual(json.loads(stdout.getvalue()), self.timeline(task_id))
                else:
                    self.assertIn(f"Trace {task_id}", stdout.getvalue())
                    self.assertIn("Director director", stdout.getvalue())
                    self.assertIn("checkpoint", stdout.getvalue())

    def test_cli_trace_without_state_does_not_initialize_it(self):
        missing = self.root / "missing-state"
        with patch.dict(os.environ, {"OKSOKO_HOME": str(missing)}), redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(cli_main(["--project", str(self.project), "trace", "missing"]), 1)
        self.assertIn("requires existing state", stderr.getvalue())
        self.assertFalse(missing.exists())
