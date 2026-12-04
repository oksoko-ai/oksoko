"""Offline coverage for model catalogs and managed reasoning effort."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters import AgyAdapter, ClaudeAdapter, CodexAdapter, FakeAdapter, ModelOption, RunRequest
from oksoko.adapters.fake import FakeScriptStep
from oksoko.adapters.process_host import OfflineProcessAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine, PolicyViolationError
from oksoko.security import SecurityError


class AdapterEffortTests(unittest.TestCase):
    def test_supported_effort_argv(self):
        cases = (
            (CodexAdapter(), "gpt-5.4", "xhigh",
             ["-m", "gpt-5.4", "-c", 'model_reasoning_effort="xhigh"']),
            (CodexAdapter(), None, "low", ["-c", 'model_reasoning_effort="low"']),
            (ClaudeAdapter(), "sonnet", "high", ["--model", "sonnet", "--effort", "high"]),
            (ClaudeAdapter(), None, "medium", ["--effort", "medium"]),
            (AgyAdapter(), "gemini-4-neon", "medium", ["--model", "gemini-4-neon-medium"]),
            (AgyAdapter(), "gemini-4-neon", "high", ["--model", "gemini-4-neon-high"]),
            (AgyAdapter(), "gemini-4-carbon", "xhigh", ["--model", "gemini-4-carbon-xhigh"]),
        )
        for adapter, model, effort, expected in cases:
            with self.subTest(adapter=adapter.name, model=model, effort=effort):
                request = RunRequest("Review this task", Path("/"), binary_path="/fixture/provider",
                                     model=model, effort=effort)
                argv = adapter.build_command(request)
                end = -1 if isinstance(adapter, AgyAdapter) else -2
                self.assertEqual(argv[end - len(expected):end], expected)

    def test_non_catalog_effort_is_rejected(self):
        cases = (
            (CodexAdapter(), "gpt-5.4", 'high"'),
            (ClaudeAdapter(), "haiku", "high"),
            (AgyAdapter(), None, "high"),
            (AgyAdapter(), "gemini-4-neon-high", "medium"),
            (FakeAdapter("fixture"), None, "xhigh"),
        )
        for adapter, model, effort in cases:
            with self.subTest(adapter=adapter.name, model=model, effort=effort):
                request = RunRequest("Review this task", Path("/"), binary_path="/fixture/provider",
                                     model=model, effort=effort)
                with self.assertRaisesRegex(ValueError, "does not support the requested effort"):
                    adapter.build_command(request)

    def test_adapter_without_catalog_rejects_effort(self):
        adapter = OfflineProcessAdapter()
        request = RunRequest("Review this task", Path("/"), effort="high")
        self.assertEqual(adapter.model_catalog(), ())
        adapter.validate_model_selection("default", None)
        with self.assertRaisesRegex(ValueError, "does not support the requested model"):
            adapter.validate_model_selection("unknown-model", None)
        with self.assertRaisesRegex(ValueError, "does not support the requested effort"):
            adapter.build_command(request)
        result = adapter.execute(request, runner=None)
        self.assertFalse(result.ok)
        self.assertIn("does not support effort", result.error_message)


class ManagedEffortTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project = self.root / "project"
        self.project.mkdir()

    def engine(self, *adapters, max_retries=0):
        names = [adapter.name for adapter in adapters]
        engine = OksokoEngine(
            paths=resolve_paths(self.root / "oksoko"),
            registry=AdapterRegistry(list(adapters)),
            config=GlobalConfig(allowed_providers=names, provider_priority=names, max_retries=max_retries),
        )
        engine.init_project(self.project, allowed_providers=names)
        return engine

    def run_task(self, engine, **options):
        return engine.run_managed_task(project_path=self.project, prompt="Review this task", **options)

    def test_cli_records_effort_in_sqlite(self):
        adapter = FakeAdapter("fixture")
        engine = self.engine(adapter)
        output = StringIO()
        with redirect_stdout(output):
            status = main(["--project", str(self.project), "--json", "run", "Review this task",
                           "--model", "fake-model", "--effort", "high"], engine=engine)
        self.assertEqual(status, 0, output.getvalue())
        task_id = json.loads(output.getvalue())["task_id"]
        with closing(sqlite3.connect(engine.store.db_path)) as db:
            rows = db.execute("SELECT model, effort FROM attempts WHERE task_id = ?", (task_id,)).fetchall()
        self.assertEqual(rows, [("fake-model", "high")])
        self.assertEqual(adapter.calls[0].effort, "high")
        self.assertEqual(engine.store.get_task(task_id).execution_spec["effort"], "high")

    def test_idempotency_key_binds_effort(self):
        adapter = FakeAdapter("fixture")
        engine = self.engine(adapter)
        original = self.run_task(engine, idempotency_key="review", effort="high")
        replay = self.run_task(engine, idempotency_key="review", effort="high")
        self.assertEqual(replay.task.task_id, original.task.task_id)
        for effort in ("medium", None):
            with self.subTest(effort=effort), self.assertRaisesRegex(PolicyViolationError, "different effort"):
                self.run_task(engine, idempotency_key="review", effort=effort)
        # Simulate a task committed after the engine's initial lookup, before admission.
        with patch.object(engine.store, "find_task_by_idempotency_key", return_value=None):
            with self.assertRaisesRegex(PolicyViolationError, "different effort"):
                self.run_task(engine, idempotency_key="review", effort="low")
        self.assertEqual(len(adapter.calls), 1)

    def test_legacy_recipe_without_effort_can_be_replayed(self):
        adapter = FakeAdapter("fixture")
        engine = self.engine(adapter)
        original = self.run_task(engine, idempotency_key="legacy")
        spec = dict(original.task.execution_spec)
        del spec["effort"]
        with closing(sqlite3.connect(engine.store.db_path)) as db, db:
            db.execute("UPDATE tasks SET execution_spec_json = ? WHERE task_id = ?",
                       (json.dumps(spec), original.task.task_id))
        with patch.object(engine.store, "find_task_by_idempotency_key", return_value=None):
            replay = self.run_task(engine, idempotency_key="legacy")
        self.assertEqual(replay.task.task_id, original.task.task_id)
        self.assertEqual(len(adapter.calls), 1)

    def test_selection_rejects_invalid_overrides_before_dispatch(self):
        adapter = FakeAdapter("fixture")
        engine = self.engine(adapter)
        with self.assertRaisesRegex(SecurityError, "Invalid provider effort"):
            self.run_task(engine, effort="-invalid")
        with self.assertRaisesRegex(PolicyViolationError, "requested model"):
            self.run_task(engine, director_provider=adapter.name, model="unknown-model")
        with self.assertRaisesRegex(PolicyViolationError, "requested effort"):
            self.run_task(engine, director_provider=adapter.name, effort="xhigh")
        self.assertEqual(adapter.calls, [])

    def test_routing_and_failover_require_compatible_effort(self):
        first = FakeAdapter("first", script=[FakeScriptStep(returncode=1, stderr="rate limit exceeded")])
        incompatible = FakeAdapter("incompatible")
        last = FakeAdapter("last")
        engine = self.engine(first, incompatible, last, max_retries=1)
        with patch.object(incompatible, "model_catalog", return_value=(ModelOption("default"),)):
            outcome = self.run_task(engine, effort="medium")
        self.assertEqual(outcome.task.status.value, "succeeded")
        self.assertEqual([request.effort for request in first.calls + last.calls], ["medium", "medium"])
        self.assertEqual(incompatible.calls, [])
        self.assertEqual(
            [(attempt["provider"], attempt["effort"]) for attempt in engine.store.list_attempts(outcome.task.task_id)],
            [("first", "medium"), ("last", "medium")],
        )
