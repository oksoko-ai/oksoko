"""The selected effort reaches delegated workers, and a provider default stays visible."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

import test_v068_no_change_write as fixture
from oksoko.adapters.base import ModelOption
from oksoko.adapters.fake import FakeScriptStep
from oksoko.cli import main
from oksoko.core import SubtaskSpec
from oksoko.models import Mode, PermissionScope, TaskPriority, TaskStatus, team_recipe
from oksoko.security import SecurityError
from oksoko.web import PanelJobs, Submission
from oksoko.work import team_work_summary

READ = PermissionScope.READ_ONLY


class WorkerEffortTests(unittest.TestCase):
    git = fixture.NoChangeWriteTests.git
    run_task = fixture.NoChangeWriteTests.run_task

    def setUp(self):
        fixture.NoChangeWriteTests.setUp(self)
        self.project = self.engine.require_project(self.repo)

    def cli(self, *args, json_output=True, expected=0):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            status = main(["--project", str(self.repo), *(["--json"] if json_output else []), "run",
                           "--agent", "director", *args, "Count the files"], engine=self.engine)
        self.assertEqual(status, expected, output.getvalue())
        return json.loads(output.getvalue()) if json_output else output.getvalue()

    @staticmethod
    def fields(row):
        return tuple(row[key] for key in ("requested", "planned", "reported", "source"))

    def test_subtask_round_trip_and_validation(self):
        spec = SubtaskSpec("Count", effort="low")
        self.assertEqual(SubtaskSpec.from_dict(spec.to_dict()), spec)
        self.assertNotIn("effort", SubtaskSpec("Count").to_dict())  # Recipes from earlier versions stay identical.
        with self.assertRaises(SecurityError):
            SubtaskSpec("Count", effort="--danger")
        recipe = {"version": 1, "idempotent": False, "has_external_side_effects": False,
                  "allow_paid_api_fallback": False, "subtasks": [spec.to_dict()]}
        self.assertEqual(team_recipe(recipe), [spec.to_dict()])
        recipe["subtasks"][0]["effort"] = 3
        self.assertIsNone(team_recipe(recipe))

    def test_cli_effort_reaches_director_and_worker(self):
        data = self.cli("--effort", "low", "--delegate", "worker:Count")
        self.assertEqual((self.director.calls[-1].effort, self.worker.calls[-1].effort), ("low", "low"))
        self.assertEqual([(row["role"], row["provider"], *self.fields(row)) for row in data["effort"]], [
            ("director", "director", "low", "low", None, "requested"),
            ("worker", "worker", "low", "low", None, "requested"),
        ])

    def test_cli_worker_effort_can_differ_or_use_the_visible_default(self):
        self.cli("--effort", "low", "--delegate-effort", "high", "--delegate", "worker:Count")
        self.assertEqual((self.director.calls[-1].effort, self.worker.calls[-1].effort), ("low", "high"))
        text = self.cli("--effort", "low", "--delegate-effort", "default", "--delegate", "worker:Count",
                        json_output=False)
        self.assertIsNone(self.worker.calls[-1].effort)
        self.assertIn("Effort: director director=low; worker worker=provider default\n", text)
        data = self.cli("--delegate", "worker:Count")
        self.assertEqual([self.fields(row) for row in data["effort"]], [(None, None, None, "provider_default")] * 2)
        self.assertIn("requires a --delegate subtask",
                      self.cli("--delegate-effort", "low", json_output=False, expected=1))

    def test_unsupported_worker_effort_is_refused_before_launch(self):
        only_low = (ModelOption(self.worker.default_model, ("low",)),)
        with patch.object(self.worker, "model_catalog", return_value=only_low):
            outcome = self.run_task(mode=Mode.TEAM, permission_scope=READ,
                                    subtasks=[SubtaskSpec("Count", "worker", READ, effort="high")])
            self.assertEqual(outcome.task.status, TaskStatus.BLOCKED)
            self.assertIn("does not support the requested effort", outcome.task.error_message)
            self.assertFalse(self.worker.calls or self.director.calls)
            # Without a named worker, routing moves on to a provider that supports the effort.
            outcome = self.run_task(mode=Mode.TEAM, permission_scope=READ,
                                    subtasks=[SubtaskSpec("Count", None, READ, effort="high")])
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(outcome.worker_results[0]["provider"], "director")
        self.assertEqual(self.director.calls[0].effort, "high")

    def test_failover_keeps_the_selected_effort(self):
        self.worker.enqueue(FakeScriptStep(returncode=1, stdout="", stderr="429 quota exceeded"))
        outcome = self.run_task(mode=Mode.TEAM, permission_scope=READ,
                                subtasks=[SubtaskSpec("Count", "worker", READ, effort="low")])
        self.assertEqual(outcome.worker_results[0]["failovers"][0]["to"], "director")
        self.assertEqual((self.worker.calls[0].effort, self.director.calls[0].effort), ("low", "low"))

    def test_panel_write_job_passes_effort_to_the_worker(self):
        self.worker.enqueue(FakeScriptStep(write_file=("result.txt", "done\n")))
        job = Submission("web-fixture", self.project.project_id, "Write the result", "director",
                         "workspace_write", None, "low", TaskPriority.NORMAL)
        self.assertIsNone(PanelJobs._dispatch(SimpleNamespace(engine=self.engine), job))
        store = self.engine.store
        task = store.find_task_by_idempotency_key(self.project.project_id, "web-fixture")
        self.assertEqual(task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(self.worker.calls[0].effort, "low")
        rows = team_work_summary(store, task)
        self.assertEqual([self.fields(row["effort_evidence"]) for row in rows], [("low", "low", None, "requested")] * 2)

    def test_reported_effort_is_kept_apart_from_the_selection(self):
        from oksoko.work import effort_evidence

        task = SimpleNamespace(execution_spec={})
        attempt = {"launch_acknowledged": 1, "effort": None, "report": json.dumps({"reasoning_effort": "high"})}
        self.assertEqual(self.fields(effort_evidence(task, [attempt])), (None, None, "high", "provider_default"))
        attempt["report"] = json.dumps({"reasoning_effort": "default"})
        self.assertEqual(self.fields(effort_evidence(task, [attempt])), (None, None, None, "provider_default"))
        self.assertEqual(self.fields(effort_evidence(None, [])), (None, None, None, "provider_default"))


if __name__ == "__main__":
    unittest.main()
