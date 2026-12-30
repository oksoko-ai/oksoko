"""Offline routing tests at the CLI, MCP and adapter boundaries."""

import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from unittest.mock import patch

import test_v068_no_change_write as write_fixture
import test_v080_mcp_attribution as mcp_fixture
from oksoko.adapters.base import ModelOption
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.fake import FakeScriptStep
from oksoko.cli import main
from oksoko.config import GlobalConfig, load_global_config, save_global_config
from oksoko.conversation import ConversationService
from oksoko.core import PolicyViolationError, SubtaskSpec
from oksoko.models import Availability, Mode, QuotaSnapshot, QuotaWindow, TaskStatus, team_recipe
from oksoko.work import WorkService
from oksoko.work_execution import WorkExecution


def seed(engine, *choices, count=3, age=1, category="analysis:review", workflow=None):
    service = WorkService(ConversationService(engine), start=False)
    try:
        for index in range(count):
            request = f"{category}-{age}-{index}"
            if workflow is None:
                job = service.submit(None, {"request_id": request, "text": "Review", "mode": "auto"})
                service.cancel(job["id"])
            else:
                mode = "council" if category.startswith("folder:council:") else "auto"
                job = workflow("work_submit", mode=mode, request_id=request, text="Summarize README")
                workflow("work_cancel", job_id=job["id"])
            for provider, role, model, effort, passed in choices:
                task_id = f"{provider}-{role}-{model}"
                service.record_metrics([{
                    "work_id": job["id"], "stage": "team", "task_id": task_id, "role": role,
                    "attempt_id": f"{request}-{task_id}", "provider": provider, "category": category,
                    "duration_seconds": 1, "quota_points": None, "tokens": None,
                    "created_at": (datetime.now(timezone.utc) - timedelta(days=age)).isoformat(),
                    "model": model, "effort": effort,
                }])
                service.record_verdict(job["id"], task_id, passed)
    finally:
        service.close()


def launched(adapter):
    request = adapter.calls[-1]
    return request.model, request.effort


class SmartLaunchTests(unittest.TestCase):
    setUp = write_fixture.NoChangeWriteTests.setUp
    git = write_fixture.NoChangeWriteTests.git
    director_choice = ("director", "director", "fixture-model", "high", True)
    worker_choice = ("worker", "worker", "custom-model-v1", "medium", True)

    def cli(self, *args, expected=0):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            status = main(["--project", str(self.repo), "--json", *args], engine=self.engine)
        self.assertEqual(status, expected, output.getvalue())
        return json.loads(output.getvalue()) if not expected else output.getvalue()

    def test_policy_scope_and_reinitialization(self):
        example = Path(__file__).resolve().parents[1] / "examples/config.json"
        self.assertEqual(json.loads(example.read_text()), GlobalConfig().to_dict())
        self.assertEqual(GlobalConfig.from_dict({"max_retries": 1}).routing_policy, "SMART_ROUTING")
        save_global_config(self.engine.paths, GlobalConfig(max_retries=1, allowed_providers=["worker"]))
        self.cli("config", "--global-routing-policy", "MAX_QUOTA")
        settings = self.cli("config", "--show")
        self.assertEqual((settings["global_routing_policy"], settings["project_routing_policy"]),
                         ("MAX_QUOTA", "SMART_ROUTING"))
        self.assertEqual(settings["max_retries"], 1)
        self.assertEqual(settings["allowed_providers"], ["worker"])
        other = self.repo.parent / "new"
        other.mkdir()
        self.assertEqual(self.engine.init_project(other).routing_policy, "MAX_QUOTA")
        self.cli("config", "--global-routing-policy", "SMART_ROUTING")
        self.assertEqual(self.engine.init_project(other).routing_policy, "MAX_QUOTA")
        self.cli("config", "--routing-policy", "MAX_QUOTA")
        self.cli("config", "--routing-policy", "SMART_ROUTING", "--global-routing-policy", "MAX_QUOTA", expected=1)
        self.assertEqual(load_global_config(self.engine.paths).routing_policy, "SMART_ROUTING")
        self.assertEqual(self.engine.init_project(self.repo).routing_policy, "MAX_QUOTA")

    def test_history_window_and_partial_requests_at_launch(self):
        for count, age in ((0, 1), (3, 61), (2, 2), (3, 1)):
            with self.subTest(count=count, age=age):
                seed(self.engine, self.director_choice, count=count, age=age)
                data = self.cli("run", "--scope", "chat_only", "--agent", "director", "Review")
                expected = ("fixture-model", "high") if count == 3 and age == 1 else (None, None)
                self.assertEqual(launched(self.director), expected)
                self.assertIn("verified" if expected[0] else "provider default", data["selection"][0])
        for option, value, expected in (
            ("--model", "fixture-model", ("fixture-model", "high")),
            ("--effort", "high", ("fixture-model", "high")),
            ("--model", "X", ("X", None)), ("--effort", "low", (None, "low")),
        ):
            self.cli("run", "--scope", "chat_only", "--agent", "director", option, value, "Review")
            self.assertEqual(launched(self.director), expected)
        self.cli("config", "--routing-policy", "MAX_QUOTA")
        self.cli("run", "--scope", "chat_only", "--agent", "director", "Review")
        self.assertEqual(launched(self.director), (None, None))

    def test_effort_only_requires_compatible_verified_model_for_each_role(self):
        for adapter in (self.director, self.worker):
            self.enterContext(patch.object(adapter, "model_catalog", return_value=ClaudeAdapter.model_catalog(adapter)))
        args = ("run", "--scope", "chat_only", "--agent", "director", "--effort", "max")
        self.cli(*args, "Review", expected=1)
        self.assertFalse(self.director.calls)
        seed(self.engine, ("director", "director", "opus", "max", True),
             ("worker", "worker", "opus", "max", True))
        self.cli(*args, "--model", "sonnet", "Review", expected=1)
        self.assertFalse(self.director.calls)
        preview = self.engine.explain_route(self.repo, scope="chat_only", prompt="Review", effort="max")
        self.assertEqual((preview["selected_provider"], preview["planned_model"]), ("director", "opus"))
        for extra in ((), ("--delegate", "worker:Review"), ("--delegate", "Review")):
            self.cli(*args, *extra, "Review")
            self.assertEqual(launched(self.director), ("opus", "max"))
        self.assertEqual([(req.model, req.effort) for req in self.worker.calls], [("opus", "max")] * 2)
        self.cli("config", "--routing-policy", "MAX_QUOTA")
        self.cli(*args, "Review", expected=1)
        self.assertEqual(len(self.director.calls), 3)

    def set_team_quota(self, director, worker):
        for adapter, left in ((self.director, director), (self.worker, worker)):
            snapshot = QuotaSnapshot(
                adapter.name, Availability.AVAILABLE if left else Availability.EXHAUSTED,
                source="fake", confidence="high", account_scope=f"fixture-{adapter.name}",
                windows=(QuotaWindow("5h", left),),
            )
            adapter.set_quota_snapshot(snapshot)
            self.engine.set_quota_snapshot(snapshot)

    def test_worker_recipe_versions_and_resume(self):
        for _ in range(3):
            result = self.cli("run", "--agent", "director", "--delegate", "worker:Review",
                              "--delegate-model", "custom-model-v1", "--delegate-effort", "medium", "Review")
            self.cli("verdict", result["worker_results"][0]["task_id"], "pass", "--confirm")
        self.set_team_quota(0, 0)
        for index, options in enumerate((
            {"effort": "low"}, {"model": "X"}, {"default_effort": True}, {},
        )):
            outcome = self.engine.run_managed_task(
                project_path=self.repo, prompt="Review", mode=Mode.TEAM, idempotency_key=f"plan-{index}",
                subtasks=[SubtaskSpec("Review", "worker", **options)],
            )
            self.assertEqual(outcome.task.status, TaskStatus.PAUSED_QUOTA)
            recipe = outcome.task.execution_spec
            self.assertEqual(recipe["version"], 2)
            self.assertEqual(team_recipe(recipe), recipe["subtasks"])
            self.assertIsNone(team_recipe(dict(recipe, version=3)))
            if "model" in options or "default_effort" in options:
                self.assertIsNone(team_recipe(dict(recipe, version=1)))
            else:
                self.assertEqual(team_recipe({k: v for k, v in recipe.items() if k != "version"}), recipe["subtasks"])
        self.set_team_quota(90, 60)
        for index, expected in enumerate(((None, "low"), ("X", None), (None, None), ("custom-model-v1", "medium"))):
            project = self.engine.require_project(self.repo)
            task = self.engine.store.find_task_by_idempotency_key(project.project_id, f"plan-{index}")
            resumed = self.engine.resume_project(self.repo, task_id=task.task_id, force=True)
            self.assertEqual([result.task.status for result in resumed], [TaskStatus.SUCCEEDED])
            self.assertEqual(launched(self.worker), expected)

    def test_paused_team_binds_automatic_and_explicit_default_separately(self):
        self.set_team_quota(0, 0)
        args = dict(project_path=self.repo, prompt="Review", mode=Mode.TEAM)
        automatic = [SubtaskSpec("Review", "worker")]
        default = [SubtaskSpec("Review", "worker", default_effort=True)]
        for key, original, changed in (("auto", automatic, default), ("default", default, automatic)):
            task = self.engine.run_managed_task(**args, idempotency_key=key, subtasks=original).task
            self.assertEqual(task.status, TaskStatus.PAUSED_QUOTA)
            with self.assertRaisesRegex(PolicyViolationError, "different execution plan"):
                self.engine.run_managed_task(**args, idempotency_key=key, subtasks=changed)
            self.assertEqual(self.engine.store.get_task(task.task_id).execution_spec, task.execution_spec)
        self.assertFalse(self.worker.calls)

    def test_legacy_default_effort_idempotency_binding(self):
        self.set_team_quota(0, 0)
        args = dict(project_path=self.repo, prompt="Review", mode=Mode.TEAM,
                    idempotency_key="legacy")
        automatic = [SubtaskSpec("Review", "worker")]
        default = [SubtaskSpec("Review", "worker", default_effort=True)]
        task = self.engine.run_managed_task(**args, subtasks=automatic).task
        legacy = dict(task.execution_spec, version=1)
        with self.engine.store.transaction() as db:
            db.execute("UPDATE tasks SET execution_spec_json=? WHERE task_id=?", (json.dumps(legacy), task.task_id))
        replay = self.engine.run_managed_task(**args, subtasks=default).task
        self.assertEqual(replay.status, TaskStatus.PAUSED_QUOTA)
        self.assertEqual(replay.execution_spec, legacy)
        self.set_team_quota(90, 60)
        resumed, = self.engine.resume_project(self.repo, task_id=task.task_id, force=True)
        self.assertEqual(resumed.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(launched(self.worker), (None, None))
        self.engine.run_managed_task(**args, subtasks=default)
        with self.assertRaisesRegex(PolicyViolationError, "different execution plan"):
            self.engine.run_managed_task(**args, subtasks=[SubtaskSpec("Review", "worker", model="X")])
        self.assertEqual(len(self.worker.calls), 1)
        rerun = self.engine.rerun_task(task.task_id, project_path=self.repo, confirm=True,
                                       ack_replay_risk=self.engine._rerun_risks(resumed.task))
        self.assertEqual(rerun.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(rerun.task.execution_spec["version"], 1)
        self.assertEqual(launched(self.worker), (None, None))

    def test_reopened_stage_keeps_original_attempt_reason(self):
        save_global_config(self.engine.paths, GlobalConfig(allowed_providers=["director", "worker"]))
        service = WorkService(ConversationService(self.engine), start=False)
        self.addCleanup(service.close)
        service.submit(None, {"request_id": "reopen", "text": "Review", "mode": "auto"})
        execution = WorkExecution(service, service._claim())
        with patch.object(execution, "_saved_stage", return_value=None), patch.object(
            service, "record_metrics", wraps=service.record_metrics,
        ) as record:
            execution._stage("author", "Review", pinned="director")
            first, = record.call_args.args[0]
            seed(self.engine, self.director_choice)
            execution._stage("author", "Review", pinned="director")
            cached, = record.call_args.args[0]
        self.assertEqual(len(self.director.calls), 1)
        self.assertIn("Insufficient comparable", first["selection_reason"])
        self.assertEqual(cached["selection_reason"], first["selection_reason"])

    def test_saved_preference_and_solo_runtime_report(self):
        seed(self.engine, self.director_choice)
        self.cli("preferences", "set", "agent", "director")
        self.cli("preferences", "set", "effort", "high")
        parse = self.director.parse_output
        with patch.object(self.director, "parse_output", side_effect=lambda result: replace(
            parse(result), raw_metadata={"model": "runtime", "reasoning_effort": "medium"},
        )):
            data = self.cli("run", "--scope", "chat_only", "Review")
        self.assertEqual(launched(self.director), ("fixture-model", "high"))
        for reason in ("saved profile", "saved effort", "reported runtime", "reported medium"):
            self.assertIn(reason, data["selection"][0])
        explicit = self.cli("run", "--scope", "chat_only", "--effort", "low", "Review")
        self.assertIn("explicit effort", explicit["selection"][0])
        self.assertEqual(launched(self.director), (None, "low"))

    def test_team_write_and_runtime_report(self):
        seed(self.engine, self.director_choice, self.worker_choice)
        args = ("run", "--scope", "workspace_write", "--agent", "director", "--delegate", "worker:Review and edit")
        self.worker.enqueue(FakeScriptStep(write_file=("result.txt", "initial")))
        cold = self.cli(*args, "Review")
        for adapter in (self.director, self.worker):
            self.assertEqual(launched(adapter), (None, None))
        self.assertNotIn("verified work items", str(cold["selection"]))
        for index in range(3):
            self.worker.enqueue(FakeScriptStep(write_file=("result.txt", str(index))))
            result = self.cli(*args, "--model", "fixture-model", "--effort", "high",
                              "--delegate-model", "custom-model-v1", "--delegate-effort", "medium", "Review")
            for task in (result, result["worker_results"][0]):
                self.cli("verdict", task["task_id"], "pass", "--confirm")
        preview = self.cli("route", "explain", "--mode", "team", "--scope", "workspace_write", "--prompt", "Review")
        self.assertEqual((preview["effective_scope"], preview["verified_work_items"]), ("read_only", 3))
        solo = self.cli("route", "explain", "--scope", "workspace_write", "--prompt", "Review")
        self.assertIsNone(solo["verified_work_items"])
        self.assertIsNone(self.cli("route", "explain", "--prompt", "Summarize")["verified_work_items"])
        self.worker.enqueue(FakeScriptStep(write_file=("result.txt", "partial")))
        partial = self.cli(*args, "--model", "fixture-model", "--delegate-effort", "medium", "Review")
        self.assertTrue(all("3 verified" in line for line in partial["selection"]))
        self.assertEqual(launched(self.director), ("fixture-model", "high"))
        self.assertEqual(launched(self.worker), ("custom-model-v1", "medium"))
        self.worker.enqueue(FakeScriptStep(write_file=("result.txt", "done\n")))
        parse = self.worker.parse_output
        with patch.object(self.worker, "parse_output", side_effect=lambda result: replace(
            parse(result), raw_metadata={"model": "runtime", "reasoning_effort": "low"},
        )):
            data = self.cli(*args, "--delegate-model", "custom-model-v1", "Review")
        self.assertEqual(launched(self.director), ("fixture-model", "high"))
        self.assertEqual(launched(self.worker), ("custom-model-v1", "medium"))
        self.assertIn("reported runtime", data["selection"][1])
        self.assertIn("reported low", data["selection"][1])
        self.cli("verdict", data["worker_results"][0]["task_id"], "pass", "--confirm")
        self.worker.enqueue(FakeScriptStep(write_file=("result.txt", "reverse")))
        reverse = self.cli(*args, "--effort", "high", "--delegate-effort", "medium", "Review")
        self.assertIn("3 verified", reverse["selection"][0])
        self.assertIn("3 verified", reverse["selection"][1])
        self.assertEqual(launched(self.director), ("fixture-model", "high"))
        self.assertEqual(launched(self.worker), ("custom-model-v1", "medium"))
        self.cli("run", "--agent", "director", "--delegate", "worker:Review", "--delegate-effort", "default", "Review")
        self.assertIsNone(self.worker.calls[-1].effort)
        self.cli("run", "--agent", "director", "--delegate", "worker:Review", "--delegate-model", "X", "Review")
        self.assertEqual(launched(self.worker), ("X", None))

    def test_solo_write_requires_owner_review_of_distinct_real_launches(self):
        seed(self.engine, self.director_choice, ("worker", "director", "fixture-model", "high", True))
        args = ("run", "--scope", "workspace_write", "--agent", "director")
        tasks = []
        for index in range(3):
            self.director.enqueue(FakeScriptStep(write_file=("tracked.txt", str(index))))
            tasks.append(self.cli(*args, "--model", "X", "--effort", "low", "Review")["task_id"])
        preview = ("route", "explain", "--scope", "workspace_write", "--prompt", "Review")
        self.assertIsNone(self.cli(*preview)["verified_work_items"])
        self.cli("verdict", "unknown", "pass", "--confirm", expected=1)
        for role in ("worker", "director"):
            with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": role}):
                self.cli("verdict", tasks[0], "pass", "--confirm", expected=1)
        for task in (tasks[0], tasks[0], tasks[1]):
            self.cli("verdict", task, "pass", "--confirm")
        self.assertIsNone(self.cli(*preview)["verified_work_items"])
        self.cli("verdict", tasks[2], "fail", "--confirm")
        self.assertEqual(self.cli(*preview)["verified_work_items"], 3)
        self.cli("verdict", tasks[2], "pass", "--confirm")
        self.assertEqual(self.cli(*preview, "--effort", "low")["planned_model"], "X")
        self.assertIsNone(self.cli(*preview, "--effort", "high")["verified_work_items"])
        self.assertIsNone(self.cli("route", "explain", "--prompt", "Review")["verified_work_items"])
        self.director.enqueue(FakeScriptStep(write_file=("tracked.txt", "final")))
        result = self.cli(*args, "--model", "X", "Review")
        self.assertEqual(launched(self.director), ("X", "low"))
        self.assertIn("3 verified", result["selection"][0])

        self.director.enqueue(FakeScriptStep(returncode=1, stdout="", stderr="429 quota exceeded"))
        self.worker.enqueue(FakeScriptStep(write_file=("tracked.txt", "replacement")))
        result = self.cli(*args, "--idempotent", "Review")
        self.assertEqual(launched(self.director), ("X", "low"))
        self.assertEqual(launched(self.worker), (None, None))
        self.assertNotIn("verified work items", result["selection"][-1])

    def test_verified_provider_beats_quota_then_fails_over_without_inheriting_overrides(self):
        seed(self.engine, self.director_choice, ("worker", "director", "X", "low", False))
        for adapter, left in ((self.director, 60), (self.worker, 90)):
            adapter.set_quota_snapshot(QuotaSnapshot(adapter.name, Availability.AVAILABLE,
                                                     windows=(QuotaWindow("5h", left),)))
        self.engine.refresh_quotas(["director", "worker"])
        preview = self.engine.explain_route(self.repo, scope="chat_only", prompt="Review")
        self.assertEqual((preview["selected_provider"], preview["planned_model"], preview["planned_effort"]),
                         ("director", "fixture-model", "high"))
        self.assertEqual(self.engine.explain_route(self.repo, scope="chat_only", prompt="Review", routing_policy="MAX_QUOTA")[
            "selected_provider"], "worker")
        self.director.enqueue(FakeScriptStep(returncode=1, stdout="", stderr="429 quota exceeded"))
        with patch.object(self.worker, "model_catalog", return_value=(
            ModelOption(self.worker.default_model, ("low",)), ModelOption("X", ("low",)),
        )):
            data = self.cli("run", "--scope", "chat_only", "Review")
        self.assertEqual(launched(self.director), ("fixture-model", "high"))
        self.assertEqual(launched(self.worker), ("X", "low"))
        self.assertEqual(len(data["selection"]), 2)


class SmartMCPTests(unittest.TestCase):
    setUp = mcp_fixture.MCPAttributionTests.setUp
    client = mcp_fixture.MCPAttributionTests.client
    call = mcp_fixture.MCPAttributionTests.call

    def test_delegated_worker_uses_its_own_history(self):
        seed(self.engine, ("codex", "worker", "fixture-model", "high", True))
        server = self.client(read_only=False)
        session = self.call(server, "register_session", provider="claude", **self.path)
        receipt = self.call(server, "delegate_worker", description="Review README", provider="codex",
                            session_id=session["session_id"], fencing_token=session["fencing_token"], **self.path)
        self.assertEqual(launched(self.worker), (None, None))
        self.assertNotIn("3 verified", receipt["task_evidence"]["attempts"][0]["selection"])
        for _ in range(3):
            reviewed = self.call(server, "delegate_worker", description="Review README", provider="codex",
                                 model="fixture-model", effort="high", session_id=session["session_id"],
                                 fencing_token=session["fencing_token"], **self.path)
            self.engine.record_routing_verdict(self.project, reviewed["task_id"], True)
        receipt = self.call(server, "delegate_worker", description="Review README", provider="codex",
                            session_id=session["session_id"], fencing_token=session["fencing_token"], **self.path)
        self.assertEqual(launched(self.worker), ("fixture-model", "high"))
        self.assertIn("3 verified", receipt["task_evidence"]["attempts"][0]["selection"])
        self.call(server, "delegate_worker", description="Review README", provider="codex", effort="low",
                  session_id=session["session_id"], fencing_token=session["fencing_token"], **self.path)
        self.assertEqual(launched(self.worker), (None, "low"))

    def seed_workflow(self, *choices, category):
        server = self.client(external_workflows=True, external_owner_fingerprint="a" * 64)
        seed(self.engine, *choices, category=category, workflow=partial(self.call, server))
        return server

    def test_council_selects_and_launches_peers_with_worker_history(self):
        claude = self.engine.registry.get("claude")
        for adapter in (claude, self.worker):
            self.enterContext(patch.object(adapter, "model_catalog", return_value=ClaudeAdapter.model_catalog(adapter)))
        server = self.seed_workflow(("claude", "worker", "opus", "max", True),
             ("codex", "worker", "opus", "max", True), ("codex", "director", "opus", "max", True),
             category="folder:council:summary")
        job = self.call(server, "work_submit", text="Summarize README", mode="council", effort="max", request_id="max")
        service = server._work_service
        service._run(service._claim())
        receipt = service.get(job["id"])
        self.assertEqual(receipt["status"], "succeeded", receipt)
        self.assertEqual(launched(claude), ("opus", "max"))
        self.assertIn("Oksoko Role: WORKER", claude.calls[0].prompt)
        self.assertIn("Oksoko Role: DIRECTOR", self.worker.calls[-1].prompt)
        self.assertCountEqual([(row["provider"], row["role"]) for row in receipt["metrics"]],
                              [("claude", "worker"), ("codex", "worker"), ("codex", "director")])

    def test_auto_effort_only_uses_verified_claude_model(self):
        claude = self.engine.registry.get("claude")
        self.enterContext(patch.object(claude, "model_catalog", return_value=ClaudeAdapter.model_catalog(claude)))
        server = self.seed_workflow(("claude", "director", "opus", "max", True), category="folder:analysis:summary")
        self.call(server, "work_submit", text="Summarize README", mode="auto", effort="max", request_id="max")
        service = server._work_service
        service._run(service._claim())
        self.assertEqual(launched(claude), ("opus", "max"))
        self.assertFalse(self.worker.calls)

    def test_auto_work_uses_project_history_and_preserves_requested_effort(self):
        server = self.seed_workflow(("codex", "director", "fixture-model", "high", True),
             ("claude", "director", "X", "high", False), category="folder:analysis:summary")
        job = self.call(server, "work_submit", text="Summarize README", mode="auto", effort="high", request_id="one")
        service = server._work_service
        service._run(service._claim())
        receipt = self.call(server, "work_status", job_id=job["id"])
        self.assertEqual(launched(self.worker), ("fixture-model", "high"))
        self.assertIn("SMART_ROUTING", receipt["selection"])
        self.assertIn("3 verified", receipt["selection"])
