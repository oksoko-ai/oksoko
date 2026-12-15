"""Offline regression tests for replaced directories and project-scoped task lookups."""

import io
import json
import os
from contextlib import chdir, redirect_stderr, redirect_stdout
from unittest.mock import patch

from oksoko.adapters.fake import FakeScriptStep
from oksoko.cli import main
from oksoko.core import SubtaskSpec
from oksoko.models import Mode
from oksoko.store import ProjectIdentityError
from test_v068_council_command import CouncilCommandCase


class ProjectReadTests(CouncilCommandCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"PATH": os.defpath, "LC_ALL": "C"}, clear=True))
        super().setUp()

    def cli(self, *args, project=None, expected=0, human=False):
        out, err = io.StringIO(), io.StringIO()
        argv = ["--project", str(project)] if project else []
        if not human:
            argv.append("--json")
        with redirect_stdout(out), redirect_stderr(err):
            code = main([*argv, *args], engine=self.engine)
        self.assertEqual(code, expected, err.getvalue() + out.getvalue())
        if human:
            return out.getvalue(), err.getvalue()
        return json.loads(out.getvalue())

    def replace_directory(self):
        self.repo.rename(self.repo.with_name("original"))
        self.repo.mkdir()

    def test_global_diagnostics_warn_without_rebinding_or_mutating(self):
        self.engine.update_project_config(self.repo, allowed_providers=["alpha"], quota_reserves={"alpha": 91})
        store = self.engine.store
        before = store.list_project_directories()
        self.replace_directory()
        with (chdir(self.repo), patch.object(store, "reconcile_stale_leases", side_effect=AssertionError),
              patch.object(store, "save_quota_snapshot", side_effect=AssertionError)):
            doctor = self.cli("doctor")
            quota = self.cli("quota")
            for result in (doctor, quota):
                self.assertEqual(result["scope"], "global")
                self.assertIn("identity has changed", result["warnings"][0])
            self.assertTrue(doctor["ok"])
            self.assertEqual(set(quota["quotas"]), {"alpha", "beta", "gamma"})
            self.assertEqual(quota["reserves"], self.engine.config.quota_reserves)
            for command in (["doctor"], ["quota", "show"]):
                out, err = self.cli(*command, human=True)
                self.assertIn("alpha", out)
                self.assertIn("global information only", err)
        self.assertEqual(store.list_project_directories(), before)
        with self.assertRaises(ProjectIdentityError):
            self.engine.require_project(self.repo)
        with self.assertRaises(ProjectIdentityError):
            self.engine.quota_summary(self.repo)
        for command in (["init"], ["quota", "reserve", "alpha=5"], ["status"]):
            self.cli(*command, project=self.repo, expected=1, human=True)
        with patch.object(self.engine, "recover_quota", side_effect=AssertionError):
            self.cli("quota", "recover", "alpha", "--confirm", project=self.repo, expected=1, human=True)
        self.assertEqual(store.get_project(self.project.project_id).quota_reserves, {"alpha": 91})

    def test_valid_project_retains_own_quota_and_missing_directory_fails(self):
        self.engine.update_project_config(self.repo, allowed_providers=["alpha"], quota_reserves={"alpha": 31})
        data = self.cli("quota", project=self.repo)
        self.assertEqual(list(data["quotas"]), ["alpha"])
        self.assertEqual(data["reserves"], {"alpha": 31})
        self.assertNotIn("warnings", data)
        self.cli("quota", project=self.repo / "missing", expected=1, human=True)

    def test_council_worker_by_id_has_safe_attempt_metadata(self):
        for adapter in (self.alpha, self.beta, self.gamma):
            adapter.enqueue(FakeScriptStep(stdout="private review"))
        self.beta.enqueue(FakeScriptStep(stdout="1. [High] Validate input."))
        council = self.council("run", "private prompt", "--chair", "beta")
        member = council["reviewers"][0]
        data = self.cli("task-status", member["task_id"], project=self.repo)
        task = data["task"]
        self.assertEqual(task["task_id"], member["task_id"])
        self.assertEqual(task["profile"], member["provider"])
        self.assertEqual(task["project_id"], self.project.project_id)
        self.assertEqual(task["role"], "worker")
        self.assertIsNone(task["parent_task_id"])
        attempt, = task["attempts"]
        self.assertEqual((attempt["provider"], attempt["status"]), (member["provider"], "succeeded"))
        self.assertNotIn("private", json.dumps(data))
        self.assertNotIn("log_path", attempt)
        self.assertNotIn("output_summary", attempt)

    def test_team_parent_and_legacy_request_guard(self):
        self.alpha.enqueue(FakeScriptStep(stdout="verified reply"))
        outcome = self.engine.run_managed_task(
            project_path=self.repo, prompt="Inspect", director_provider="alpha", mode=Mode.TEAM,
            subtasks=[SubtaskSpec("Inspect files", provider="beta")], idempotency_key="team-key",
        )
        parent = outcome.task.task_id
        child, = self.engine.store.list_child_tasks(parent)
        with chdir(self.repo):
            worker = self.cli("task-status", "--task-id", child.task_id)["task"]
            self.assertEqual(worker["parent_task_id"], parent)
            self.assertEqual(worker["profile"], "beta")
            self.assertEqual(self.cli("task-status", parent)["task"]["children"][0]["task_id"], child.task_id)
            legacy = self.cli("task-status", "team-key", "--task-id", parent)
            self.assertEqual(legacy, self.engine.get_task_status(self.repo, "team-key"))
            self.assertIsNone(self.cli("task-status", "missing-key")["task"])
            self.cli("task-status", "team-key", "--task-id", child.task_id, expected=1)

    def test_literal_task_shaped_request_key_and_cross_project_links(self):
        key = "tsk-aaaa0000bbbb"
        local = self.engine.run_managed_task(
            project_path=self.repo, director_provider="alpha", prompt="Inspect", idempotency_key=key,
        ).task
        self.assertEqual(self.cli("task-status", key, project=self.repo)["task"]["task_id"], local.task_id)
        other = self.repo.with_name("other")
        other.mkdir()
        self.engine.init_project(other, allowed_providers=["gamma"])
        foreign = self.engine.run_managed_task(
            project_path=other, director_provider="gamma", prompt="private", idempotency_key=key,
        ).task
        # A damaged parent pointer must not expose either project to the other.
        with self.engine.store.transaction() as tx:
            tx.execute("UPDATE tasks SET parent_task_id = ? WHERE task_id = ?", (local.task_id, foreign.task_id))
        for identifier in (local.task_id, key):
            self.assertEqual(self.cli("task-status", identifier, project=self.repo)["task"]["children"], [])
        self.cli("task-status", foreign.task_id, project=other, expected=1)

    def test_missing_foreign_wrong_kind_and_inaccessible_never_reconcile(self):
        other = self.repo.with_name("other")
        other.mkdir()
        self.engine.init_project(other, allowed_providers=["gamma"])
        foreign = self.engine.run_managed_task(
            project_path=other, director_provider="gamma", prompt="private", idempotency_key="foreign-key",
        ).task
        with patch.object(self.engine.store, "reconcile_stale_leases", side_effect=AssertionError):
            def denied(value):
                return self.cli("task-status", value, "--reconcile", project=self.repo, expected=1)

            missing = denied("tsk-000000000000")
            self.assertEqual(denied(foreign.task_id), missing)
            self.assertEqual(missing["code"], "task_not_found")
            for value in (foreign.session_id, "att-000000000000", "a" * 32, "tsk-invalid"):
                self.assertEqual(denied(value)["code"], "wrong_id_type")
            self.replace_directory()
            error = denied(foreign.task_id)
            self.assertEqual(error["code"], "task_unavailable")
            self.assertNotIn(str(self.repo), json.dumps(error))
