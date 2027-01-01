"""Client-reported model selection and action refusal regressions."""

import json
import sys
import unittest
from contextlib import redirect_stdout
from io import StringIO

import test_agy_managed as agy
import test_v04_outcome_evidence as outcomes
import test_rc5_stabilization as fixtures
from oksoko.adapters.base import BoundedJsonObserver, RunResult
from oksoko.adapters.claude import ClaudeAdapter, ClaudeStreamObserver
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.cli import main
from oksoko.client_evidence import model_match_status, model_matches
from oksoko.conversation import ConversationService
from oksoko.core import SubtaskSpec, _client_issue
from oksoko.mcp_attribution import task_evidence
from oksoko.models import ErrorKind, PermissionScope, TaskStatus
from oksoko.work import WorkService


def claude_result(*models, **fields):
    return {"type": "result", "subtype": "success", "is_error": False,
            "session_id": "fixture", "result": "Bursa",
            "modelUsage": {model: {"inputTokens": 20, "outputTokens": 2} for model in models},
            **fields}


class ObserverTests(unittest.TestCase):
    def observe(self, observer, *records):
        observer.feed("\n".join(map(json.dumps, records)))
        outcome = observer.result()
        return outcome, observer.output_summary(1024).metadata

    def test_claude_model_usage_is_bounded_and_unambiguous(self):
        first, second = "claude-sonnet-5-5", "claude-haiku-5-5"
        outcome, meta = self.observe(ClaudeStreamObserver(), claude_result(first))
        self.assertEqual(outcome, (True, None))
        self.assertEqual(meta["model"], first)
        self.assertEqual(meta["model_source"], "modelUsage")
        _, meta = self.observe(ClaudeStreamObserver(), claude_result(first, second))
        self.assertNotIn("model", meta)
        self.assertCountEqual(meta["models"], [first, second])
        for records in (
            [claude_result(first), claude_result(second)],
            [claude_result(first, model=second)],
            [claude_result(first, "/private/path")],
            [claude_result(first, "x" * 150)],
            [claude_result(*(f"model-{i}" for i in range(20)))],
            [claude_result(modelUsage={first: 12})],
        ):
            with self.subTest(records=records):
                _, meta = self.observe(ClaudeStreamObserver(), *records)
                self.assertFalse({"models", "model", "model_source"} & meta.keys())

    def test_agy_denial_is_visible_even_on_an_incomplete_result(self):
        result = {"status": "SUCCESS", "response": ""}
        action = {"action": "command", "display_name": "Bash", "arguments": "/private/path"}
        (complete, _), meta = self.observe(BoundedJsonObserver("agy"), dict(result, denied_actions=[action]))
        self.assertFalse(complete)
        self.assertTrue(meta["tool_denied"])
        self.assertEqual(meta["denied_action_names"], ["Bash"])
        self.assertNotIn("/private/path", repr(meta))
        for invalid in ("command", {"action": "command"}, [action, 3]):
            _, meta = self.observe(BoundedJsonObserver("agy"), dict(result, denied_actions=invalid))
            self.assertTrue(meta["denied_actions_unreadable"])
            self.assertNotIn("tool_denied", meta)
        for fields in ({}, {"denied_actions": []}):
            _, meta = self.observe(BoundedJsonObserver("agy"), {**result, **fields})
            self.assertNotIn("tool_denied", meta)
            self.assertNotIn("denied_actions_unreadable", meta)

    def test_claude_alias_and_mixed_model_comparison(self):
        haiku = "claude-haiku-5-5-20261001"
        sonnet = "claude-sonnet-5-5"
        self.assertIs(model_matches("haiku", haiku), True)
        self.assertIs(model_matches("haiku[1m]", haiku + "[1m]"), True)
        self.assertIs(model_matches("sonnet[1m]", sonnet), True)
        self.assertIs(model_matches("haiku", sonnet), False)
        self.assertIsNone(model_matches("haiku", "unclassified-model"))
        self.assertIsNone(model_matches(haiku, "haiku"))
        self.assertIsNone(model_matches("claude-haiku-5-5", haiku))
        self.assertEqual(model_match_status("default", [sonnet]), "match")
        self.assertEqual(model_match_status("haiku", [haiku, sonnet]), "match")
        self.assertEqual(model_match_status("haiku", [sonnet, "unclassified-model"]), "unknown")
        self.assertEqual(model_match_status("haiku", [sonnet]), "mismatch")


class ClaudeEvidenceTests(unittest.TestCase):
    setUp = fixtures.RC5StabilizationTests.setUp
    git = fixtures.RC5StabilizationTests.git
    engine = fixtures.RC5StabilizationTests.engine

    def recorded_claude(self, *records):
        client = ClaudeAdapter()
        adapter = FakeAdapter("claude", script=[FakeScriptStep(stdout=json.dumps(record)) for record in records])
        build = adapter.build_command

        def recorded_command(request):
            command = client.build_command(request)
            self.assertEqual(command[command.index("--permission-mode") + 1], "plan")
            return build(request) + command[1:]

        adapter.build_command = recorded_command
        adapter.stdout_observer = client.stdout_observer
        adapter.parse_output = client.parse_output
        adapter.model_catalog = client.model_catalog
        return adapter

    def test_plan_mode_model_mismatch_is_visible_without_replay(self):
        adapter = self.recorded_claude(claude_result("claude-sonnet-5-5"))
        engine = self.engine(adapter)
        code, result = fixtures.RC5StabilizationTests.cli(
            self, engine, "run", "--agent", "claude", "--model", "haiku", "--scope", "read_only", "Inspect fixture",
        )
        self.assertEqual(code, 0, result)
        self.assertEqual(len(adapter.calls), 1)
        row, = result["receipt"]
        attempt, = row["attempts"]
        self.assertEqual(row["requested"]["model"], "haiku")
        self.assertEqual(attempt["planned"]["model"], "haiku")
        self.assertEqual(attempt["passed"]["model"], "haiku")
        self.assertEqual(attempt["reported"]["model"], "claude-sonnet-5-5")
        self.assertIn("claude-sonnet-5-5", attempt["model_warning"])
        self.assertTrue(result["warnings"])

    def test_mixed_worker_report_does_not_become_director_evidence(self):
        adapter = self.recorded_claude(claude_result("claude-haiku-5-5", "claude-sonnet-5-5"))
        engine = self.engine(adapter, FakeAdapter("codex"))
        outcome = engine.run_managed_task(
            project_path=self.repo, prompt="Summarize the worker's answer", director_provider="codex",
            subtasks=[SubtaskSpec("Find the city", "claude", model="haiku")],
        )
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED, outcome.needs_human_action)
        code, result = fixtures.RC5StabilizationTests.cli(self, engine, "task-status", outcome.task.task_id, "--receipt")
        self.assertEqual(code, 0)
        director, worker = result["receipt"]
        self.assertIsNone(director["attempts"][0]["reported"]["model"])
        attempt, = worker["attempts"]
        self.assertIsNone(attempt["model_warning"])
        self.assertIsNone(attempt["reported"]["model"])
        self.assertEqual(attempt["reported"]["model_status"], "mixed")
        self.assertCountEqual(attempt["reported"]["models"], ["claude-haiku-5-5", "claude-sonnet-5-5"])

    def test_shared_work_and_plain_cli_show_warning(self):
        adapter = self.recorded_claude(*(claude_result("claude-sonnet-5-5") for _ in range(2)))
        engine = self.engine(adapter)
        with redirect_stdout(StringIO()) as output:
            code = main(["--project", str(self.repo), "run", "--agent", "claude", "--model", "haiku",
                         "--scope", "read_only", "Find the city"], engine=engine)
        self.assertEqual(code, 0)
        self.assertIn("Warning:", output.getvalue())
        self.assertIn("claude-sonnet-5-5", output.getvalue())
        work = WorkService(ConversationService(engine), start=False)
        self.addCleanup(work.close)
        job = work.submit(None, {"text": "Observe the city", "mode": "shadow", "model": "haiku", "request_id": "client-evidence"})
        work._run(work._claim())
        result = work.feedback(job["id"], include_attribution=True)
        self.assertEqual(result["status"], "succeeded", result["error"])
        self.assertTrue(result["warnings"])
        self.assertTrue(work.get(job["id"])["warnings"])
        attempt, = result["task_evidence"][0]["attempts"]
        self.assertEqual(attempt["passed"]["model"], "haiku")
        self.assertEqual(attempt["reported"]["model"], "claude-sonnet-5-5")


class QuotaAfterDenialTests(unittest.TestCase):
    def test_usage_limit_stays_the_reason_after_a_declined_action(self):
        report = {"tool_denied": True, "denied_action_names": ["command_execution"]}
        for kind, named in ((ErrorKind.QUOTA_EXHAUSTED, False), (ErrorKind.PROCESS_ERROR, True)):
            result = RunResult(provider="codex", ok=False, output_text="", error_kind=kind, raw_metadata=report)
            self.assertEqual(_client_issue(result) is not None, named)


class RoutingEvidenceTests(unittest.TestCase):
    setUp = outcomes.OutcomeEvidenceTests.setUp
    submit = outcomes.OutcomeEvidenceTests.submit
    metric = outcomes.OutcomeEvidenceTests.metric
    lookup = outcomes.OutcomeEvidenceTests.lookup

    def test_compatible_alias_counts_and_mismatch_or_mixed_is_excluded(self):
        for model, mixed in (
            ("claude-haiku-5-5-20261001", None),
            ("claude-sonnet-5-5", None),
            (None, json.dumps(["claude-haiku-5-5", "claude-sonnet-5-5"])),
        ):
            job_id, task_id = self.metric("claude", model="haiku")
            with self.work.conversations._database() as database:
                database.execute(
                    "UPDATE panel_work_metrics SET reported_model=?, reported_models=? WHERE task_id=?",
                    (model, mixed, task_id),
                )
            self.work.record_verdict(job_id, task_id, True)
        result = self.lookup(min_samples=1)
        self.assertEqual(result, {("claude", "haiku", None): (1.0, 5.0, 1)})


class AgyEvidenceTests(unittest.TestCase):
    setUp = agy.AgyManagedTests.setUp
    git = agy.AgyManagedTests.git
    configure = agy.AgyManagedTests.configure
    sandbox = agy.AgyManagedTests.sandbox
    run_pin = agy.AgyManagedTests.run_pin
    calls = agy.AgyManagedTests.calls
    turns = agy.AgyManagedTests.turns

    def test_write_denial_retains_partial_delivery_and_blocks_replay(self):
        binary = self.home / "agy"
        before, _, _ = agy._AGY_FIXTURE.partition('print(json.dumps({"conversation_id": "fixture-uuid"')
        binary.write_text(f"#!{sys.executable} -IB\n" + before + 'print(json.dumps(config["result"]))\n')
        self.sandbox(False)
        for conversation, output, changed, actions, kind in (
            ("fixture", "", None, [], ErrorKind.NO_CHANGES),
            ("fixture", "", None, [{"display_name": "Bash"}], ErrorKind.POLICY_REFUSAL),
            ("fixture", "Some work", "partial.txt", [{"display_name": "Bash"}], ErrorKind.POLICY_REFUSAL),
            (None, "", None, [{"display_name": "Bash"}], ErrorKind.POLICY_REFUSAL),
            ("fixture", "Some text", None, "invalid", ErrorKind.PROCESS_ERROR),
        ):
            with self.subTest(conversation=conversation, output=output, changed=changed, actions=actions):
                result = {"status": "SUCCESS", "response": output, "denied_actions": actions}
                if conversation:
                    result["conversation_id"] = conversation
                self.configure(result=result, write=changed)
                launches = len(self.turns())
                outcome = self.run_pin(permission_scope=PermissionScope.WORKSPACE_WRITE, idempotent=False)
                self.assertEqual(outcome.task.status, TaskStatus.NEEDS_REVIEW)
                self.assertEqual(outcome.task.error_kind, kind)
                self.assertEqual(len(self.turns()), launches + 1)
                self.assertEqual(bool(outcome.task.deliverable_path), bool(changed))
                attempt, = task_evidence(self.eng.store, outcome.task)["attempts"]
                if kind == ErrorKind.POLICY_REFUSAL:
                    self.assertEqual(attempt["status"], "failed")
                    self.assertIn("Bash", attempt["error_message"])
                    self.assertIn("did not widen permissions", outcome.task.error_message)
                if changed:
                    delivery = self.eng.inspect_deliverable(self.repo, outcome.task.task_id)
                    self.assertTrue(delivery["verified"])
                    self.assertTrue(delivery["unfinished"])
                    self.assertIn("Bash", delivery["error_message"])

    def test_worker_denial_holds_parent_and_keeps_delivery(self):
        binary = self.home / "agy"
        before, _, _ = agy._AGY_FIXTURE.partition('print(json.dumps({"conversation_id": "fixture-uuid"')
        binary.write_text(f"#!{sys.executable} -IB\n" + before + 'print(json.dumps(config["result"]))\n')
        self.sandbox(False)
        self.configure(write="partial.txt", result={"status": "SUCCESS", "conversation_id": "fixture",
                                                   "response": "Partial", "denied_actions": [{"action": "command"}]})
        outcome = self.eng.run_managed_task(
            project_path=self.repo, prompt="Perform the authorized write", director_provider="claude",
            permission_scope=PermissionScope.WORKSPACE_WRITE,
            subtasks=[SubtaskSpec("Write one file", "agy", permission_scope=PermissionScope.WORKSPACE_WRITE)],
        )
        self.assertEqual(outcome.task.status, TaskStatus.NEEDS_REVIEW)
        self.assertIn("command", outcome.task.error_message)
        self.assertEqual(len(self.turns()), 1)
        worker, = outcome.worker_results
        self.assertEqual(worker["status"], "needs_review")
        self.assertIn("command", worker["error_message"])
        self.assertTrue(self.eng.inspect_deliverable(self.repo, worker["task_id"])["unfinished"])
