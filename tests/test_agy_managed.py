"""Deterministic Antigravity managed execution and routing fixtures."""

import json
import os
import sys
import unittest
from contextlib import redirect_stderr
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.base import RunRequest
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import (
    load_global_config, resolve_paths, save_global_config, set_agy_model, set_cross_account_failover,
)
from oksoko.conversation import ConversationService
from oksoko.core import OksokoEngine, PolicyViolationError, SubtaskSpec
from oksoko.council import Council
from oksoko.git_utils import _run_git
from oksoko.adapters.context import NativeContext, ProviderContextError
from oksoko.models import AgentProfile, Availability, ErrorKind, Mode, PermissionScope, TaskStatus
from oksoko.mcp_server import EXTERNAL_JOB_RESERVE, EXTERNAL_JOB_START, EXTERNAL_WORKER_PREFLIGHT, OksokoMCPServer
from oksoko.runner import ProcessResult, ProcessRunner
from oksoko.web import PanelJobs
from oksoko.work import WorkService
from oksoko.work_execution import WorkExecution, WorkFailed, remove_folder_copy
from oksoko.work_folders import FolderError
import test_rc5_stabilization as fixtures


_REFUSAL = (
    "Antigravity takes read-only work only inside the read-only system sandbox (os_readonly_sandbox, Linux), "
    "because its plan mode does not reliably stop writes. Choose another agent."
)
_READ_ONLY_GUIDANCE = (
    "Headless read-only mode: interactive command approvals are unavailable. "
    "Never run shell/terminal commands (such as run_command); inspect repository files only with "
    "built-in read-only file/search tools (read_file, grep, glob/find) or answer directly from the "
    "provided text.\n\n"
)
_CHAT_ONLY_GUIDANCE = (
    "Headless chat-only mode: interactive approvals are unavailable. "
    "Do not run shell commands or tools; answer directly from the provided prompt.\n\n"
)


_AGY_FIXTURE = r"""
import json
import os
import sys
from pathlib import Path

home = Path.home()
config = json.loads((home / "config.json").read_text())
argv = sys.argv[1:]
try:
    tty = os.open("/dev/tty", os.O_RDONLY)
except OSError:
    has_tty = False
else:
    os.close(tty)
    has_tty = True
with (home / "calls.jsonl").open("a") as ledger:
    ledger.write(json.dumps({
        "argv": argv, "cwd": os.getcwd(), "env": sorted(os.environ),
        "isolated_session": os.getsid(0) == os.getpgrp(), "has_tty": has_tty, "stdin": sys.stdin.read(),
    }) + "\n")
if argv == ["--version"]:
    if Path.cwd().name.startswith("tsk-") and config.get("isolated_version_rc", 0) != 0:
        if config.get("probe_stderr"):
            print(config["probe_stderr"], file=sys.stderr)
        sys.exit(config["isolated_version_rc"])
    print("agy 1.5.20")
    sys.exit(0)
if argv == ["models"]:
    print("Fetching available models...")
    for model_id, display in config.get("catalog", []):
        print(f"{model_id}\t{display}")
    sys.exit(0)
command = {"-p=/usage": "usage", "-p=/credits": "credits"}.get(argv[-1])
if command:
    rc = config.get(f"{command}_rc", 0)
    data = config[command]
    status = config.get(f"{command}_status", "SUCCESS")
    if command == "credits" and Path.cwd().name.startswith("tsk-"):
        rc = config.get("isolated_credits_rc", rc)
        if "isolated_credits_balance" in config:
            data = {**data, "remaining_credits": config["isolated_credits_balance"]}
    if "-p=/usage" in argv and os.getcwd() != "/" and config.get("reject_isolated"):
        if Path.cwd().name.startswith("tsk-"):
            status = "ERROR"
    if Path.cwd().name.startswith("tsk-") and config.get("probe_stderr"):
        print(config["probe_stderr"], file=sys.stderr)
    if command == "usage" and Path.cwd().name.startswith("tsk-") and config.get("exhausted_isolated"):
        data["groups"][0]["buckets"][1]["remaining_fraction"] = 0
    print(json.dumps({"conversation_id": "", "status": status, "response": "table",
                      "duration_seconds": 0, "num_turns": 0, "usage": {"input_tokens": 0},
                      "command": {"name": command, "data": data}}))
    sys.exit(rc)
if config.get("write"):
    Path(config["write"]).write_text("Antigravity edit\n")
if config.get("empty_dir"):
    Path(config["empty_dir"]).mkdir()
if config.get("turn_error"):
    print(json.dumps({"status": "ERROR", "finished_reason": "error", "response": config["turn_error"]}))
    sys.exit(3)
print(json.dumps({"conversation_id": "fixture-uuid", "status": "SUCCESS",
                  "response": "OKSOKO_AGY_OK\n", "duration_seconds": 18.7, "num_turns": 1,
                  "usage": {"input_tokens": 11423, "output_tokens": 39, "total_tokens": 11462}}))
"""


class AgyManagedTests(unittest.TestCase):
    git = fixtures.RC5StabilizationTests.git

    def setUp(self):
        fixtures.RC5StabilizationTests.setUp(self)
        self.root = self.root.resolve(strict=True)
        self.repo = self.repo.resolve(strict=True)
        self.home = self.root / "home"
        self.home.mkdir()
        binary = self.home / "agy"
        binary.write_text(f"#!{sys.executable} -IB\n" + _AGY_FIXTURE)
        binary.chmod(0o755)
        self.adapter = AgyAdapter()
        strip_keys = self.adapter.strip_env_keys(False)
        self.env = {**dict.fromkeys(strip_keys, "fixture-value"),
                    "HOME": str(self.home), "PATH": f"{self.home}:/usr/bin:/bin"}
        self.enterContext(patch.dict(os.environ, self.env, clear=True))
        self.config = {
            "usage": {"groups": [
                {"name": "Gemini Models", "description": "Models within this group: Gemini 4 Neon, Gemini Flash",
                 "buckets": [{"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 1,
                              "reset_time": "2026-12-08T10:35:26Z"},
                             {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.75}]},
                {"name": "Claude and GPT models", "description": "Models within this group: Claude Sonnet, GPT 5.4",
                 "buckets": [{"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.9,
                              "reset_time": "2026-12-08T10:35:26Z"},
                             {"id": "3p-5h", "window": "5h", "remaining_fraction": 1, "disabled": True}]},
            ]},
            "credits": {"remaining_credits": 0, "upgrade_uri": "https://example.invalid"},
        }
        self.configure()
        registry = AdapterRegistry([self.adapter, FakeAdapter("claude")])
        self.eng = OksokoEngine(paths=resolve_paths(self.root / "state-agy"), registry=registry)
        wrapper = self.home / "sandbox"
        wrapper.write_text(
            f"#!{sys.executable} -IB\nimport os, sys\n"
            "assert '--ro-bind' in sys.argv\n"
            "args = sys.argv[sys.argv.index('--') + 1:]\n"
            "os.execv(args[0], args)\n"
        )
        wrapper.chmod(0o755)
        self.verify = self.enterContext(
            patch.object(ProcessRunner, "verify_readonly_sandbox", return_value=str(wrapper))
        )
        self.sandbox(True)
        self.eng.init_project(self.repo, allowed_providers=["agy", "claude"], auto_failover=False, auto_resume=True)

    def sandbox(self, enabled, **options):
        config = replace(load_global_config(self.eng.paths), os_readonly_sandbox=enabled, **options)
        save_global_config(self.eng.paths, config)
        self.eng.refresh_config()

    def configure(self, **updates):
        self.config.update(updates)
        (self.home / "config.json").write_text(json.dumps(self.config))

    def calls(self):
        ledger = self.home / "calls.jsonl"
        return [json.loads(line) for line in ledger.read_text().splitlines()] if ledger.exists() else []

    def turns(self):
        return [call for call in self.calls() if call["argv"] not in (["--version"], ["models"])
                and call["argv"][-1] not in ("-p=/usage", "-p=/credits")]

    def run_pin(self, **kwargs):
        return self.eng.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="agy", **kwargs)

    def test_unsandboxed_pins_are_refused_before_probes(self):
        root, _ = self.agy_profile()
        self.eng.update_project_config(self.repo, allowed_providers=["agy", "agy-2", "claude"])
        self.sandbox(False)
        for options in (
            {"mode": Mode.SOLO}, {"mode": Mode.CHAT},
            {"mode": Mode.TEAM, "permission_scope": PermissionScope.WORKSPACE_WRITE},
            {"director_provider": "agy-2"},
            {"director_provider": "claude", "subtasks": [SubtaskSpec("Read", "agy")]},
        ):
            with self.subTest(options=options):
                with self.assertRaises(PolicyViolationError) as refused:
                    self.eng.run_managed_task(project_path=self.repo, prompt="Read",
                                              **{"director_provider": "agy", **options})
                self.assertEqual(str(refused.exception), _REFUSAL)
        with redirect_stderr(StringIO()) as error:
            self.assertNotEqual(main(["--project", str(self.repo), "run", "--agent", "agy", "Read"],
                                     engine=self.eng), 0)
        self.assertIn(_REFUSAL, error.getvalue())
        self.assertFalse((root / "calls.jsonl").exists())
        self.assertEqual(self.calls(), [])

    def test_unsandboxed_automatic_routes_and_reruns_use_another_profile(self):
        codex = self.routing_project()
        self.sandbox(False)
        for mode in (Mode.SOLO, Mode.CHAT):
            result = self.eng.run_managed_task(project_path=self.repo, prompt="Read", mode=mode)
            self.assertEqual(result.director_provider, "codex")
            candidate = next(c for c in result.routing_decision.candidates if c["provider"] == "agy")
            self.assertEqual((candidate["status"], candidate["note"]), ("unsupported_capability", _REFUSAL))
        plan = self.eng.rerun_task(result.task.task_id, project_path=self.repo)
        self.assertEqual(plan["candidate_providers"], ["codex"])
        team = self.eng.run_managed_task(project_path=self.repo, prompt="Read", subtasks=[SubtaskSpec("Read")])
        self.assertEqual(team.worker_results[0]["provider"], "codex")
        self.assertEqual(len(codex.calls), 4)
        self.assertEqual(self.calls(), [])

    def test_unsandboxed_council_skips_review_and_keeps_selection_for_retry(self):
        self.sandbox(False)
        model = self.adapter.model_catalog()[0]
        council = Council(self.eng, self.repo)
        summary = council.run("Read", members=[f"agy@{model.id}:highest", "claude"])
        self.assertIn(("agy", _REFUSAL), [(row["provider"], row["reason"]) for row in summary["skipped"]])
        self.assertEqual(self.turns(), [])
        self.sandbox(True)
        council.retry(summary["id"])
        call, = self.turns()
        argv = call["argv"]
        self.assertIn("--model", argv)
        self.assertEqual(argv[argv.index("--model") + 1], f"{model.id}-{model.efforts[-1]}")

    def test_unsandboxed_external_worker_refuses_preflight_reserve_and_start(self):
        server = OksokoMCPServer(self.eng, bound_project_path=self.repo, external_worker="agy",
                                 external_dispatch=True, external_owner_fingerprint="a" * 64)
        args = {"description": "Read", "request_id": "fixture"}
        receipt = server._external_job_receipt(EXTERNAL_JOB_RESERVE, args)
        self.sandbox(False)
        with patch.object(server, "_external_launcher") as launch:
            for name, request in (
                (EXTERNAL_WORKER_PREFLIGHT, {}),
                (EXTERNAL_JOB_RESERVE, args),
                (EXTERNAL_JOB_START, {"description": "Read", "job_id": receipt["job_id"]}),
            ):
                with self.subTest(name=name):
                    with self.assertRaises(PolicyViolationError) as refused:
                        if name == EXTERNAL_WORKER_PREFLIGHT:
                            server._external_worker_preflight()
                        else:
                            server._external_job_receipt(name, request)
                    self.assertEqual(str(refused.exception), _REFUSAL)
            launch.assert_not_called()
        self.assertEqual(self.calls(), [])

    def test_unsandboxed_panel_and_telegram_candidates_keep_quota_and_write_capability(self):
        self.sandbox(False, allowed_providers=["agy"])
        panel = PanelJobs(self.eng)
        try:
            state = panel.quota_state(expert=True)
        finally:
            panel.stop_accepting()
            panel.join()
        self.assertEqual([q["name"] for q in state["quotas"]], ["agy"])
        self.assertEqual(state["expert"]["eligible_agents"], [])
        code, data = fixtures.RC5StabilizationTests.cli(self, self.eng, "agents", "list")
        self.assertEqual(code, 0)
        caps = next(row["capabilities"] for row in data["adapters"] if row["provider"] == "agy")
        self.assertEqual(caps["readonly_sandbox"], "unsupported")
        self.assertEqual(caps["file_editing"], "supported")
        self.assertEqual(self.adapter.capabilities().readonly_sandbox.value, "partial")

    def test_unsandboxed_resume_after_quota_pause_is_blocked_then_uses_another_profile(self):
        codex = self.routing_project(allow=["agy"])
        self.configure(exhausted_isolated=True)
        task = self.run_pin().task
        self.assertEqual(task.status, TaskStatus.PAUSED_QUOTA)
        before = self.calls()
        self.configure(exhausted_isolated=False)
        self.sandbox(False)
        self.eng.resume_project(self.repo, task_id=task.task_id, force=True)
        blocked = self.eng.store.get_task(task.task_id)
        self.assertEqual(blocked.status, TaskStatus.BLOCKED)
        self.assertIn(_REFUSAL, blocked.error_message)
        self.assertEqual(self.eng.resume_project(self.repo, triggered_by_auto=True), [])
        self.eng.update_project_config(self.repo, allowed_providers=["agy", "codex"])
        resumed, = self.eng.resume_project(self.repo, task_id=task.task_id, force=True)
        self.assertEqual(resumed.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(len(codex.calls), 1)
        self.assertEqual(self.calls(), before)

    def test_unsandboxed_resume_records_director_refusal_with_unassigned_worker(self):
        self.routing_project(allow=["agy"])
        bucket = self.config["usage"]["groups"][0]["buckets"][1]
        bucket.update(remaining_fraction=0, reset_time="2020-01-01T00:00:00Z")
        self.configure()
        task = self.eng.run_managed_task(
            project_path=self.repo, prompt="Read", subtasks=[SubtaskSpec("Review")],
        ).task
        self.assertEqual(task.status, TaskStatus.PAUSED_QUOTA)
        self.assertEqual(task.assigned_provider, "agy")
        before = self.calls()
        bucket.update(remaining_fraction=0.8)
        self.configure()
        self.sandbox(False)
        self.eng.resume_project(self.repo, task_id=task.task_id, force=True)
        blocked = self.eng.store.get_task(task.task_id)
        self.assertEqual(blocked.status, TaskStatus.BLOCKED)
        self.assertEqual(blocked.error_message, _REFUSAL)
        self.assertEqual(self.eng.resume_project(self.repo, triggered_by_auto=True), [])
        self.assertEqual(self.calls(), before)

    def test_refused_director_resumes_with_unassigned_worker_and_missing_alternative(self):
        self.routing_project(allow=["agy"])
        bucket = self.config["usage"]["groups"][0]["buckets"][1]
        bucket.update(remaining_fraction=0, reset_time="2020-01-01T00:00:00Z")
        self.configure()
        task = self.eng.run_managed_task(
            project_path=self.repo, prompt="Read", subtasks=[SubtaskSpec("Review")],
        ).task
        self.assertEqual((task.status, task.assigned_provider), (TaskStatus.PAUSED_QUOTA, "agy"))
        self.eng.registry.register(FakeAdapter("missing", installed=False))
        self.eng.update_project_config(self.repo, allowed_providers=["agy", "missing"])
        bucket.update(remaining_fraction=0.8)
        self.configure()
        self.sandbox(False)
        outcomes = self.eng.resume_project(self.repo, task_id=task.task_id, force=True)
        blocked = self.eng.store.get_task(task.task_id)
        self.assertEqual((blocked.status, blocked.error_message), (TaskStatus.BLOCKED, _REFUSAL))
        self.assertEqual([outcome.needs_human_action for outcome in outcomes], [_REFUSAL])
        self.assertEqual(self.eng.resume_project(self.repo, triggered_by_auto=True), [])
        self.assertEqual(self.turns(), [])

        self.sandbox(True)
        resumed, = self.eng.resume_project(self.repo, task_id=task.task_id, force=True)
        self.assertEqual((resumed.task.task_id, resumed.task.status), (task.task_id, TaskStatus.SUCCEEDED))
        self.assertEqual(resumed.director_provider, "agy")
        self.assertEqual(resumed.worker_results[0]["status"], "succeeded")
        self.assertEqual(len(self.turns()), 2)

    def test_unsandboxed_resume_records_refusal_for_required_paused_worker(self):
        self.configure(exhausted_isolated=True)
        paused = self.eng.run_managed_task(
            project_path=self.repo, prompt="Read", director_provider="claude", subtasks=[SubtaskSpec("Read", "agy")],
        )
        self.assertEqual(paused.task.status, TaskStatus.PAUSED_QUOTA)
        before = self.calls()
        self.sandbox(False)
        outcomes = self.eng.resume_project(self.repo, task_id=paused.task.task_id, force=True)
        self.assertEqual([outcome.task.status for outcome in outcomes], [TaskStatus.BLOCKED])
        self.assertEqual(outcomes[0].needs_human_action, _REFUSAL)
        task = self.eng.store.get_task(paused.task.task_id)
        self.assertEqual(task.error_message, _REFUSAL)
        self.assertIsNone(task.next_retry_at)
        events = self.eng.store.list_events(task_id=task.task_id)
        self.assertEqual(events[0]["payload"]["reason"], _REFUSAL)
        self.assertEqual(self.eng.resume_project(self.repo, triggered_by_auto=True), [])
        self.assertEqual(self.eng.store.get_task(task.task_id), task)
        self.assertEqual(self.eng.store.list_events(task_id=task.task_id), events)
        self.assertEqual(self.calls(), before)

    def pause_team_before_dependent(self):
        first = FakeAdapter("first", quota_snapshot=fixtures.quota("first", 80),
                            script=[FakeScriptStep(returncode=1, stderr="429 quota exceeded")])
        self.eng.registry.register(first)
        self.eng.registry.register(FakeAdapter("lead", quota_snapshot=fixtures.quota("lead", 100)))
        self.eng.update_project_config(self.repo, allowed_providers=["lead", "first", "agy"])
        paused = self.eng.run_managed_task(
            project_path=self.repo, prompt="Read", director_provider="lead", subtasks=[
                SubtaskSpec("Collect", "first", subtask_id="collect"),
                SubtaskSpec("Review", "agy", depends_on=("collect",)),
            ],
        )
        self.assertEqual(paused.task.status, TaskStatus.PAUSED_QUOTA)
        self.assertEqual([row["status"] for row in paused.worker_results], ["paused_quota", "blocked"])
        self.assertEqual(len(first.calls), 1)
        self.assertEqual(self.turns(), [])
        first.set_quota_snapshot(fixtures.quota("first", 90))
        return paused.task.task_id, first

    def test_unsandboxed_resume_records_refusal_before_dependency_finishes(self):
        task_id, first = self.pause_team_before_dependent()
        before = self.calls()
        self.sandbox(False)
        outcomes = self.eng.resume_project(self.repo, task_id=task_id, force=True)
        task = self.eng.store.get_task(task_id)
        self.assertEqual(task.status, TaskStatus.BLOCKED)
        self.assertEqual(task.error_message, _REFUSAL)
        self.assertIsNone(task.next_retry_at)
        self.assertEqual([outcome.needs_human_action for outcome in outcomes], [_REFUSAL])
        events = self.eng.store.list_events(task_id=task_id)
        self.assertEqual(events[0]["payload"]["reason"], _REFUSAL)
        self.assertEqual(self.eng.resume_project(self.repo, triggered_by_auto=True), [])
        self.assertEqual(self.eng.store.get_task(task_id), task)
        self.assertEqual(self.eng.store.list_events(task_id=task_id), events)
        self.assertEqual(self.calls(), before)
        self.assertEqual(len(first.calls), 1)

    def test_refused_dependent_resumes_without_repeating_completed_worker(self):
        done = FakeAdapter("done", quota_snapshot=fixtures.quota("done", 70))
        collect = FakeAdapter("collect", quota_snapshot=fixtures.quota("collect", 0))
        self.eng.registry.register(done)
        self.eng.registry.register(collect)
        self.eng.registry.register(FakeAdapter("lead", quota_snapshot=fixtures.quota("lead", 100)))
        self.eng.update_project_config(self.repo, allowed_providers=["lead", "done", "collect", "agy"])
        paused = self.eng.run_managed_task(
            project_path=self.repo, prompt="Read", director_provider="lead", subtasks=[
                SubtaskSpec("Prepare", "done", subtask_id="prepare"),
                SubtaskSpec("Collect", "collect", subtask_id="collect", depends_on=("prepare",)),
                SubtaskSpec("Review", "agy", depends_on=("collect",)),
            ],
        )
        task_id = paused.task.task_id
        self.assertEqual(paused.task.status, TaskStatus.PAUSED_QUOTA)
        self.assertEqual([row["status"] for row in paused.worker_results], ["succeeded", "paused_quota", "blocked"])
        collect.set_quota_snapshot(fixtures.quota("collect", 90))
        self.sandbox(False)
        blocked, = self.eng.resume_project(self.repo, task_id=task_id, force=True)
        self.assertEqual((blocked.task.status, blocked.needs_human_action), (TaskStatus.BLOCKED, _REFUSAL))
        self.assertEqual((len(done.calls), len(collect.calls), len(self.turns())), (1, 0, 0))

        self.sandbox(True)
        resumed, = self.eng.resume_project(self.repo, task_id=task_id, force=True)
        self.assertEqual((resumed.task.task_id, resumed.task.status), (task_id, TaskStatus.SUCCEEDED))
        self.assertEqual(resumed.worker_results[0]["task_id"], paused.worker_results[0]["task_id"])
        self.assertTrue(resumed.worker_results[0]["reused_cached"])
        self.assertEqual((len(done.calls), len(collect.calls), len(self.turns())), (1, 1, 1))

    def test_worker_refusal_preserves_leased_and_canceled_tasks(self):
        task_id, _ = self.pause_team_before_dependent()
        store = self.eng.store
        task = store.get_task(task_id)
        session = store.create_director_session(task.project_id, "lead", Mode.TEAM)
        for state in ("leased", "cancel_requested", "canceled"):
            with self.subTest(state=state):
                if state == "cancel_requested":
                    store.release_session(session.session_id)
                    task = store.request_task_cancel(task_id)
                elif state == "canceled":
                    task = store.finalize_task_cancel(task_id)
                events = store.list_events(task_id=task_id)
                self.assertIsNone(store.quarantine_legacy_team(task_id, task.project_id, reason=_REFUSAL, block=True))
                self.assertEqual(store.get_task(task_id), task)
                self.assertEqual(store.list_events(task_id=task_id), events)

    def test_sandboxed_resume_retries_prerequisite_then_runs_dependent(self):
        task_id, first = self.pause_team_before_dependent()
        resumed, = self.eng.resume_project(self.repo, task_id=task_id, force=True)
        self.assertEqual(resumed.task.task_id, task_id)
        self.assertEqual(resumed.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual([row["status"] for row in resumed.worker_results], ["succeeded", "succeeded"])
        self.assertEqual(len(first.calls), 2)
        self.assertEqual(len(self.turns()), 1)

    def test_unsandboxed_launch_rechecks_configuration(self):
        for owner, method in ((self.eng, "_safe_execute_adapter"), (self.eng.store, "authorize_attempt_launch")):
            with self.subTest(method=method):
                self.sandbox(True)
                execute = getattr(owner, method)

                def switch_off(*args, **kwargs):
                    save_global_config(self.eng.paths, replace(self.eng.config, os_readonly_sandbox=False))
                    return execute(*args, **kwargs)

                with patch.object(owner, method, switch_off):
                    outcome = self.run_pin()
                self.assertEqual(outcome.task.status, TaskStatus.BLOCKED)
                self.assertEqual(outcome.task.error_message, _REFUSAL)
                self.assertEqual(self.turns(), [])

    def test_pin_read_only_argv_environment_and_probe_order(self):
        result = self.run_pin(mode=Mode.SOLO, timeout_seconds=60, model="gemini-4-neon")
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED, result.needs_human_action)
        self.verify.assert_called()
        self.assertEqual(result.final_output.strip(), "OKSOKO_AGY_OK")
        call, = self.turns()
        self.assertEqual(call["argv"][:-1], [
            "--output-format", "json", "--print-timeout", "60s",
            '--settings={"useG1Credits":false}', "--sandbox", "--mode", "plan", "--model", "gemini-4-neon",
        ])
        self.assertTrue(call["argv"][-1].startswith("-p="))
        self.assertTrue(call["argv"][-1].startswith("-p=" + _READ_ONLY_GUIDANCE + "Oksoko Role: DIRECTOR"))
        self.assertTrue(call["argv"][-1].endswith("User Goal:\nfixture"))
        self.assertEqual(self.eng.store.get_task(result.task.task_id).description, "fixture")
        self.assertTrue(Path(call["cwd"]).is_relative_to(self.eng.paths.worktrees_dir))
        self.assertEqual(result.kept_checkout, call["cwd"])
        self.assertTrue(Path(result.kept_checkout).is_dir())
        branch = f"oksoko/{result.task.task_id}"
        self.assertEqual(self.git(self.repo, "branch", "--format=%(refname:short)", "--list", branch).strip(),
                         branch.encode())
        registered = self.git(self.repo, "worktree", "list", "--porcelain", "-z").split(b"\0")
        self.assertIn(f"worktree {result.kept_checkout}".encode(), registered)
        self.assertIsNone(result.task.deliverable_path)
        launch_probes = [row["argv"][-1] for row in self.calls() if row["cwd"] == call["cwd"]][:-1]
        self.assertEqual(launch_probes[:3], ["--version", "-p=/usage", "-p=/credits"])
        self.assertTrue(launch_probes[3:])
        self.assertTrue(all(probe == "models" for probe in launch_probes[3:]))
        for invocation in self.calls():
            self.assertTrue(invocation["isolated_session"])
            self.assertFalse(invocation["has_tty"])
            self.assertEqual(invocation["stdin"], "")
            self.assertFalse(set(self.adapter.strip_env_keys(False)) & set(invocation["env"]))

    def test_delegated_read_only_worker_has_headless_guidance(self):
        description = "Inspect fixture files\nReport the findings verbatim."
        team = self.eng.run_managed_task(
            project_path=self.repo, prompt="fixture", director_provider="claude",
            subtasks=[SubtaskSpec(description, "agy", permission_scope=PermissionScope.READ_ONLY)],
        )
        worker, = team.worker_results
        self.assertEqual(worker["status"], "succeeded", worker)
        call, = self.turns()
        self.assertEqual(worker["kept_checkout"], call["cwd"])
        self.assertTrue(Path(worker["kept_checkout"]).is_dir())
        argv = call["argv"]
        sandbox = argv.index("--sandbox")
        self.assertEqual(argv[sandbox:sandbox + 3], ["--sandbox", "--mode", "plan"])
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertTrue(argv[-1].startswith("-p=" + _READ_ONLY_GUIDANCE + "Oksoko Role: WORKER"))
        self.assertTrue(argv[-1].endswith(f"Subtask:\n{description}"))
        self.assertEqual(self.eng.store.get_task(worker["task_id"]).description, description)

    def test_chat_only_has_headless_guidance(self):
        result = self.run_pin(mode=Mode.CHAT, permission_scope=PermissionScope.CHAT_ONLY)
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED, result.needs_human_action)
        call, = self.turns()
        self.assertTrue(call["argv"][-1].startswith("-p=" + _CHAT_ONLY_GUIDANCE + "Oksoko Role: DIRECTOR"))
        self.assertTrue(call["argv"][-1].endswith("User Goal:\nfixture"))

    def test_non_agy_providers_receive_standard_prompts(self):
        codex = self.routing_project()
        claude = FakeAdapter("claude", quota_snapshot=fixtures.quota("claude", 100))
        self.eng.registry.register(claude)
        self.eng.update_project_config(self.repo, allowed_providers=["codex", "claude", "agy"])
        team = self.eng.run_managed_task(
            project_path=self.repo, prompt="fixture", director_provider="codex",
            subtasks=[SubtaskSpec("fixture worker", "claude")],
        )
        self.assertEqual(team.task.status, TaskStatus.SUCCEEDED, team.needs_human_action)
        director_request, = codex.calls
        worker_request, = claude.calls
        self.assertTrue(director_request.prompt.startswith("Oksoko Role: DIRECTOR"))
        self.assertTrue(worker_request.prompt.startswith("Oksoko Role: WORKER"))

    def test_pin_and_delegate_write_deliver_verified_patch(self):
        self.sandbox(False)
        self.configure(write="agy-output.txt")
        outcome = self.run_pin(permission_scope=PermissionScope.WORKSPACE_WRITE)
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED, outcome.needs_human_action)
        self.assertTrue(self.eng.inspect_deliverable(self.repo, outcome.task.task_id)["verified"])
        self.assertFalse((self.repo / "agy-output.txt").exists())
        self.assertEqual(outcome.kept_checkout, outcome.task.worktree_path)
        self.assertTrue((Path(outcome.kept_checkout) / "agy-output.txt").is_file())

        code, team = fixtures.RC5StabilizationTests.cli(
            self, self.eng, "run", "--agent", "claude", "--scope", "workspace_write",
            "--delegate", "agy:fixture worker", "fixture team",
        )
        self.assertEqual(code, 0, team)
        self.assertEqual(team["status"], "succeeded")
        worker, = team["worker_results"]
        self.assertEqual(worker["provider"], "agy")
        self.assertTrue((Path(worker["kept_checkout"]) / "agy-output.txt").is_file())
        self.assertTrue(self.eng.inspect_deliverable(self.repo, worker["task_id"])["verified"])
        for turn in self.turns():
            self.assertEqual(turn["argv"][-4:-1], ["--mode", "accept-edits", "--disable-slash-commands"])
            self.assertIn("--sandbox", turn["argv"])
            self.assertTrue(turn["argv"][-1].startswith("-p=Oksoko Role: "))
            self.assertTrue(Path(turn["cwd"]).is_relative_to(self.eng.paths.worktrees_dir))

    def test_read_only_worker_preserves_changed_checkout_without_delivery(self):
        self.configure(empty_dir="unexpected")
        team = self.eng.run_managed_task(
            project_path=self.repo, prompt="fixture", director_provider="claude",
            subtasks=[SubtaskSpec("fixture worker", "agy")],
        )
        worker, = team.worker_results
        self.assertEqual(worker["status"], TaskStatus.NEEDS_REVIEW.value)
        self.assertIn("read-only worktree", worker["error_message"])
        attempt, = self.eng.store.list_attempts(worker["task_id"])
        self.assertEqual(self.eng.store.get_session(attempt["session_id"]).status, "needs_review")
        self.assertTrue((Path(worker["worktree_preserved"]) / "unexpected").is_dir())
        self.assertFalse((self.repo / "unexpected").exists())
        self.assertEqual(self.eng.list_deliverables(self.repo), [])

    def test_read_only_pin_requires_review_on_changes(self):
        self.configure(write="unexpected")
        result = self.run_pin()
        self.assertEqual(result.task.status, TaskStatus.NEEDS_REVIEW)
        self.assertIn("read-only worktree", result.needs_human_action)
        self.assertEqual(self.eng.store.get_session(result.session.session_id).status, "needs_review")
        self.assertTrue((Path(result.task.worktree_path) / "unexpected").is_file())
        self.assertIsNone(result.task.deliverable_path)
        self.assertFalse((self.repo / "unexpected").exists())

    def test_read_only_refuses_slash_prompt(self):
        prompt = "  /usage"
        self.assertEqual(self.eng._augment_provider_prompt("agy", prompt, PermissionScope.READ_ONLY), prompt)
        with self.assertRaisesRegex(PolicyViolationError, "slash command"):
            self.eng.run_managed_task(project_path=self.repo, prompt=prompt, director_provider="agy")
        self.assertEqual(self.calls(), [])

    def test_billing_gate_refuses_unknown_or_api_key_sessions(self):
        for updates in ({"usage_rc": 2}, {"usage_rc": 0, "usage_status": "ERROR"},
                        {"usage_status": "SUCCESS", "credits": {"remaining_credits": None}},
                        {"credits": {"remaining_credits": -1}}, {"credits": {"remaining_credits": True}}):
            with self.subTest(updates=updates):
                self.configure(**updates)
                with self.assertRaises(PolicyViolationError):
                    self.run_pin()
                with self.assertRaises(PolicyViolationError):
                    self.eng.acknowledge_billing("agy", confirm=True, revoke=False)
        self.assertFalse(self.turns())

    def test_positive_credit_balance_requires_current_profile_ack(self):
        self.configure(credits={"remaining_credits": 3})
        with self.assertRaisesRegex(PolicyViolationError, "profile acknowledgement required"):
            self.run_pin()
        self.assertFalse(self.turns())
        ack = self.eng.acknowledge_billing("agy", confirm=True, revoke=False)
        self.assertTrue(ack["billing_ack"])
        # The acknowledgement applies to the profile, not a particular observed balance.
        self.configure(credits={"remaining_credits": 2})
        self.assertEqual(self.run_pin().task.status, TaskStatus.SUCCEEDED)
        self.configure(usage_rc=2)
        with self.assertRaises(PolicyViolationError):
            self.run_pin()
        self.assertEqual(len(self.turns()), 1)

    def test_fresh_billing_check_blocks_after_successful_original_checkout_probe(self):
        self.configure(reject_isolated=True)
        outcome = self.run_pin()
        self.assertEqual(outcome.task.status, TaskStatus.BLOCKED)
        error = "auth_required (phase=usage_probe, reason=metadata_probe_failed)"
        self.assertEqual(outcome.needs_human_action, error)
        self.assert_prelaunch_attempt(outcome.task.task_id, "usage_probe", "metadata_probe_failed")
        self.assertFalse(self.turns())

    def test_quota_reports_two_profile_pools_and_only_denies_matching_model(self):
        self.config["usage"]["groups"][1]["buckets"][0]["remaining_fraction"] = 0
        self.configure()
        code, summary = fixtures.RC5StabilizationTests.cli(self, self.eng, "quota")
        self.assertEqual(code, 0)
        self.assertEqual(summary["quotas"]["agy"]["confidence"], "high")
        self.assertEqual(summary["quotas"]["agy"]["availability"], "exhausted")
        self.assertEqual(summary["quotas"]["agy"]["quota_pool"], "agy:default:Claude and GPT models")
        gemini = summary["quota_pools"]["agy:default:Gemini Models"]
        third_party = summary["quota_pools"]["agy:default:Claude and GPT models"]
        self.assertEqual(gemini["auth_profile"], "default")
        self.assertEqual(gemini["bottleneck_remaining_pct"], 75)
        self.assertEqual(gemini["windows"][0]["reset_at"], "2026-12-08T10:35:26Z")
        self.assertEqual(third_party["availability"], Availability.EXHAUSTED.value)
        self.assertEqual([w["name"] for w in third_party["windows"]], ["weekly"])
        self.assertEqual(summary["quotas"]["agy"]["windows"], third_party["windows"])
        denied = self.run_pin(model="gpt-5.4")
        self.assertEqual(denied.task.status, TaskStatus.PAUSED_QUOTA)
        self.assertEqual(denied.task.error_kind, ErrorKind.QUOTA_EXHAUSTED)
        self.assertFalse(self.turns())
        self.assertEqual(self.eng.resume_project(self.repo, preferred_provider="agy", triggered_by_auto=True), [])
        self.assertFalse(self.turns())
        self.assertEqual(self.run_pin(model="gemini-4-neon").task.status, TaskStatus.SUCCEEDED)

    def agy_profile(self, name="agy-2", **usage_updates):
        root = self.root / name
        root.mkdir(mode=0o700)
        config = json.loads(json.dumps(self.config))
        config["usage"]["groups"][0]["buckets"][1].update(usage_updates)
        (root / "config.json").write_text(json.dumps(config))
        adapter = AgyAdapter(config_root=root, auth_profile=name)
        self.eng.registry.register(adapter, profile=AgentProfile(name, "agy", "agy", auth_profile=name))
        return root, adapter

    def test_named_profile_context_uses_profile_home_and_keeps_user_home_exempt(self):
        (self.home / ".gemini").mkdir()  # The default account's state is not project configuration.
        work = self.home / "work"
        work.mkdir()
        root, adapter = self.agy_profile()
        self.enterContext(patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.home / ".config")}))
        default = self.adapter.native_context(work)
        bound = adapter.native_context(work)
        self.assertEqual(default.env["HOME"], str(self.home))
        self.assertEqual(default.env["XDG_CONFIG_HOME"], str(self.home / ".config"))
        self.assertEqual(bound.env["HOME"], str(root))
        self.assertNotIn("XDG_CONFIG_HOME", bound.env)
        self.assertEqual(bound.binary, default.binary)
        self.assertNotEqual(bound.account_context, default.account_context)
        (root / "work").mkdir()
        with self.assertRaises(ProviderContextError):
            adapter.native_context(root / "work")
        (work / ".gemini").mkdir()
        for candidate in (self.adapter, adapter):
            with self.subTest(profile=candidate.auth_profile), self.assertRaises(ProviderContextError):
                candidate.native_context(work)
        with self.assertRaises(ValueError):
            AgyAdapter(auth_profile="agy-2")

    def test_empty_settings_exemption_applies_only_outside_the_project(self):
        ancestor = self.home / "ancestor"
        project = ancestor / "project"
        subdir = project / "subdir"
        subdir.mkdir(parents=True)
        ancestor_settings = ancestor / ".agents"
        ancestor_settings.mkdir(mode=0o700)
        _, named = self.agy_profile()
        for candidate in (self.adapter, named):
            with self.subTest(profile=candidate.auth_profile):
                ctx = candidate.native_context(subdir, project_root=project)
                ctx.verify()
                project_settings = project / ".agents"
                project_settings.mkdir(mode=0o700)
                with self.assertRaises(ProviderContextError):
                    candidate.native_context(subdir, project_root=project)
                project_settings.rmdir()
                ctx = candidate.native_context(subdir, project_root=project)
                rule = ancestor_settings / "rules.txt"
                rule.write_text("fixture rule", encoding="utf-8")
                with self.assertRaises(ProviderContextError):
                    ctx.verify()
                rule.unlink()
                ancestor_settings.chmod(0o777)
                with self.assertRaises(ProviderContextError):
                    candidate.native_context(subdir, project_root=project)
                ancestor_settings.chmod(0o700)

    def test_named_profile_discovers_runs_and_records_quota_under_its_own_name(self):
        root, adapter = self.agy_profile(remaining_fraction=0.5)
        self.eng.update_project_config(self.repo, allowed_providers=["agy", "agy-2", "claude"])
        self.assertEqual(self.eng.registry.native_agy_names(), {"agy", "agy-2"})
        self.assertIs(adapter.discover().authenticated, True)

        quota = self.eng.refresh_quotas(["agy-2"])["agy-2"]
        self.assertEqual((quota.provider, quota.auth_profile), ("agy-2", "agy-2"))
        self.assertEqual(quota.effective_quota_pool, "agy:agy-2:Gemini Models")
        self.assertIn("agy:agy-2:Claude and GPT models", quota.model_pools)
        self.assertEqual(quota.model_pools["agy:agy-2:Gemini Models"][1].remaining_pct, 50)

        # The configured default model makes the launch probe record its observation.
        result = self.eng.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="agy-2")
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED, result.needs_human_action)
        self.assertEqual(result.final_output.strip(), "OKSOKO_AGY_OK")
        self.assertEqual(self.turns(), [])  # The default account HOME only saw routing probes.
        ledger = [json.loads(line) for line in (root / "calls.jsonl").read_text().splitlines()]
        turn, = [call for call in ledger if call["argv"][-1].startswith("-p=") and call["argv"][-1][3:4] != "/"]
        self.assertTrue(Path(turn["cwd"]).is_relative_to(self.eng.paths.worktrees_dir))
        self.assertFalse(set(adapter.strip_env_keys(False)) & set(turn["env"]))
        stored = self.eng.store.list_quota_snapshots()
        self.assertEqual(stored["agy"].auth_profile, "default")
        self.assertEqual(stored["agy"].effective_quota_pool, "agy:default:Gemini Models")
        self.assertEqual(stored["agy-2"].auth_profile, "agy-2")
        self.assertEqual(stored["agy-2"].effective_quota_pool, "agy:agy-2:Gemini Models")

    def test_two_named_profiles_keep_home_and_selected_model_identity_separate(self):
        first_root, first = self.agy_profile("agy-2", remaining_fraction=0.25)
        second_root, second = self.agy_profile("agy-3", remaining_fraction=0.75)
        self.assertIs(first.discover().authenticated, True)
        self.assertIs(second.discover().authenticated, True)
        first_context = first.native_context(self.repo)
        second_context = second.native_context(self.repo)
        self.assertEqual(first_context.env["HOME"], str(first_root))
        self.assertEqual(second_context.env["HOME"], str(second_root))
        self.assertNotEqual(first_context.account_context, second_context.account_context)
        self.eng.update_project_config(self.repo, allowed_providers=["agy-2", "agy-3"])
        for name, root, model in (
            ("agy-2", first_root, "gemini-4-neon"),
            ("agy-3", second_root, "gemini-4-carbon"),
        ):
            result = self.eng.run_managed_task(
                project_path=self.repo, prompt="fixture", director_provider=name, model=model,
            )
            self.assertEqual(result.task.status, TaskStatus.SUCCEEDED, result.needs_human_action)
            self.assertEqual(result.director_provider, name)
            calls = [json.loads(line) for line in (root / "calls.jsonl").read_text().splitlines()]
            turns = [call["argv"] for call in calls if "--model" in call["argv"]]
            self.assertEqual([argv[argv.index("--model") + 1] for argv in turns], [model])

    def test_project_context_blocks_customization_paths_before_probing(self):
        for name in (".agents", ".gemini", ".agy", ".mcp.json"):
            with self.subTest(name=name):
                path = self.repo / name
                path.touch()
                with self.assertRaises(PolicyViolationError) as denied:
                    self.run_pin()
                self.assertIn(str(path), str(denied.exception))
                path.unlink()
        self.assertFalse(self.calls())

    def test_plain_rule_files_do_not_block_antigravity(self):
        # Rule files are ordinary project text that every agent reads; only configuration paths block.
        for name in ("AGENTS.md", "GEMINI.md"):
            (self.repo / name).write_text("Project rules.\n")
        self.assertEqual(self.run_pin().task.status, TaskStatus.SUCCEEDED)

    def test_terminal_json_and_exit_classification(self):
        cases = [
            (0, {"status": "SUCCESS", "response": "answer", "result": "ignore"}, "", ErrorKind.NONE),
            (0, {"status": "SUCCESS", "result": "missing response"}, "", ErrorKind.PROCESS_ERROR),
            (3, {"status": "ERROR", "finished_reason": "print_timeout"}, "", ErrorKind.TIMEOUT),
            (3, {"status": "ERROR", "finished_reason": "interrupted"}, "", ErrorKind.CANCELED),
            (3, {"status": "ERROR", "finished_reason": "error", "response": "model failure"}, "",
             ErrorKind.PROCESS_ERROR),
            (3, {"status": "ERROR", "response": "quota exhausted"}, "warning", ErrorKind.QUOTA_EXHAUSTED),
            (3, {"status": "ERROR"}, 'AGY_ERROR {"code":"BILLING_DENIED"}', ErrorKind.AUTH_REQUIRED),
            (1, {}, "unknown model", ErrorKind.PROCESS_ERROR),
        ]
        for rc, doc, stderr, expected in cases:
            with self.subTest(doc=doc):
                doc["conversation_id"] = "fixture-uuid"
                proc = ProcessResult(rc, json.dumps(doc), stderr, False, False, 0.1, 1)
                result = self.adapter.parse_output(proc)
                self.assertEqual(result.error_kind, expected)
                self.assertEqual(result.ok, expected == ErrorKind.NONE)
                if result.ok:
                    self.assertEqual(result.output_text, "answer")
                    self.assertEqual(result.raw_metadata["final_message"], "answer")
                    self.assertEqual(result.provider_session_id, "fixture-uuid")
        missing = self.adapter.parse_output(ProcessResult(0, "", "", False, False, 0.1, 1))
        self.assertEqual(missing.error_kind, ErrorKind.PROCESS_ERROR)

    def test_build_command_rejects_read_only_slash_prompt(self):
        with self.assertRaisesRegex(ValueError, "slash command"):
            self.adapter.build_command(RunRequest("  /usage", self.repo, binary_path="/fixture/agy"))

    def test_quota_error_in_response_preserves_possible_result_text(self):
        for response, error, expected in (
            ("quota exhausted", None, ""),
            ("quota exhausted\nPartial fixture findings", None, "quota exhausted\nPartial fixture findings"),
            ("quota exhausted", "429 rate limit exceeded", "quota exhausted"),
        ):
            with self.subTest(response=response, error=error):
                doc = {"status": "ERROR", "response": response, "error": error}
                result = self.adapter.parse_output(ProcessResult(3, json.dumps(doc), "", False, False, 0.1, 1))
                self.assertEqual(result.error_kind, ErrorKind.QUOTA_EXHAUSTED)
                self.assertEqual(result.output_text, expected)
                self.assertEqual(result.raw_metadata.get("final_message"), expected or None)

    def routing_project(self, model="gemini-4-neon", *, codex_quota=20, script=None, allow=None):
        self.config["usage"]["groups"][0]["buckets"][1]["remaining_fraction"] = 0.8
        self.configure()
        codex = FakeAdapter("codex", quota_snapshot=fixtures.quota("codex", codex_quota), script=script)
        paths = resolve_paths(self.root / "routing")
        set_agy_model(paths, model)
        self.eng = OksokoEngine(paths=paths, registry=AdapterRegistry([codex, self.adapter]))
        self.sandbox(True)
        self.eng.init_project(self.repo, allowed_providers=allow or ["codex", "agy"],
                              auto_failover=True, auto_resume=True)
        return codex

    def test_known_group_routes_to_agy_with_configured_model(self):
        self.routing_project()
        result = self.eng.run_managed_task(project_path=self.repo, prompt="route fixture")
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED, result.needs_human_action)
        self.assertEqual(result.director_provider, "agy")
        candidate = next(c for c in result.routing_decision.candidates if c["provider"] == "agy")
        self.assertEqual(candidate["quota_pool"], "agy:default:Gemini Models")
        self.assertEqual(candidate["raw_pct"], 80)
        call, = self.turns()
        self.assertEqual(call["argv"][-3:-1], ["--model", "gemini-4-neon"])
        attempt, = self.eng.store.list_attempts(result.task.task_id)
        self.assertEqual((attempt["model"], attempt["effort"]), ("gemini-4-neon", None))

    def test_default_model_routes_ahead_of_lower_codex_capacity(self):
        self.routing_project(model="default")
        result = self.eng.run_managed_task(project_path=self.repo, prompt="route fixture")
        self.assertEqual(result.director_provider, "agy")
        candidate = next(c for c in result.routing_decision.candidates if c["provider"] == "agy")
        self.assertEqual(candidate["raw_pct"], 80)
        self.assertEqual(candidate["status"], "known_fresh")
        self.assertNotIn("--model", self.turns()[0]["argv"])

    def test_director_override_routes_using_the_actual_model_group(self):
        self.config["usage"]["groups"][1]["buckets"][0]["remaining_fraction"] = 0
        self.routing_project()
        result = self.eng.run_managed_task(project_path=self.repo, prompt="fixture", model="gpt-5.4")
        self.assertEqual(result.director_provider, "codex")
        candidate = next(c for c in result.routing_decision.candidates if c["provider"] == "agy")
        self.assertEqual(candidate["quota_pool"], "agy:default:Claude and GPT models")
        self.assertEqual(candidate["status"], "shared_pool_exhausted")
        self.assertEqual(self.eng.store.get_quota_snapshot("agy").model_scope, "gemini-4-neon")

    def test_codex_quota_failover_to_agy_is_fresh_and_isolated(self):
        self.routing_project(script=[FakeScriptStep(returncode=1, stderr="quota exhausted")])
        result = self.eng.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="codex")
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED, result.needs_human_action)
        self.assertEqual([(f["from"], f["to"]) for f in result.failovers], [("codex", "agy")])
        call, = self.turns()
        self.assertTrue(Path(call["cwd"]).is_relative_to(self.eng.paths.worktrees_dir))
        self.assertNotIn("--resume", call["argv"])
        self.assertIn("Previous director stopped", call["argv"][-1])

    def test_agy_quota_failover_to_codex_records_group_hold(self):
        self.routing_project()
        self.configure(turn_error="quota exhausted")
        request = {"project_path": self.repo, "prompt": "fixture", "idempotency_key": "cached-failover"}
        result = self.eng.run_managed_task(**request)
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED, result.needs_human_action)
        self.assertEqual([(f["from"], f["to"]) for f in result.failovers], [("agy", "codex")])
        self.assertIsNone(result.task.worktree_path)
        self.assertEqual(result.failovers[0]["kept_checkout"], self.turns()[0]["cwd"])
        self.assertTrue(Path(result.failovers[0]["kept_checkout"]).is_dir())
        observed = self.eng.refresh_quotas(["agy"])["agy"]
        self.assertEqual(observed.availability, Availability.EXHAUSTED)
        self.assertEqual(observed.effective_quota_pool, "agy:default:Gemini Models")
        self.assertEqual(self.eng.run_managed_task(**request).failovers, result.failovers)

    def test_read_only_failover_to_another_profile_keeps_both_checkouts(self):
        self.agy_profile(remaining_fraction=0.5)
        self.eng.update_project_config(self.repo, allowed_providers=["agy", "agy-2"], auto_failover=True)
        set_cross_account_failover(self.eng.paths, True)
        self.configure(turn_error="quota exhausted")
        result = self.run_pin()
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED, result.needs_human_action)
        failover, = result.failovers
        self.assertEqual((failover["from"], failover["to"]), ("agy", "agy-2"))
        first, second = map(Path, (failover["kept_checkout"], result.kept_checkout))
        self.assertEqual((first.name, second.name), (result.task.task_id, f"{result.task.task_id}-2"))
        for path in (first, second):
            self.assertTrue(path.is_dir())
            self.assertIn(f"oksoko/{path.name}".encode(), self.git(self.repo, "branch", "--list"))

    def test_read_only_worker_failover_keeps_the_checkout_of_the_first_attempt(self):
        self.routing_project(allow=["agy", "codex"])
        self.configure(turn_error="quota exhausted")
        request = dict(
            project_path=self.repo, prompt="fixture", director_provider="codex",
            subtasks=[SubtaskSpec("Inspect fixture", permission_scope=PermissionScope.READ_ONLY)],
            idempotency_key="cached-worker-failover",
        )
        result = self.eng.run_managed_task(**request)
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED, result.needs_human_action)
        worker, = result.worker_results
        failover, = worker["failovers"]
        self.assertEqual((failover["from"], failover["to"]), ("agy", "codex"))
        self.assertIsNone(self.eng.store.get_task(worker["task_id"]).worktree_path)
        self.assertTrue(Path(failover["kept_checkout"]).is_dir())
        cached, = self.eng.run_managed_task(**request).worker_results
        self.assertEqual(cached["failovers"], worker["failovers"])

    def test_cached_delegation_reports_the_first_checkout_after_failover(self):
        lead = self.routing_project()
        self.configure(turn_error="quota exhausted")
        project = self.eng.require_project(self.repo)
        session = self.eng.store.create_director_session(project.project_id, lead.name, Mode.TEAM)
        self.addCleanup(self.eng.store.release_session, session.session_id)
        request = dict(project_path=self.repo, parent_session_id=session.session_id,
                       parent_fencing_token=session.fencing_token, parent_task_id=None,
                       spec=SubtaskSpec("Inspect fixture", idempotency_key="cached-delegation"))
        worker = self.eng.delegate_subtask(**request)
        self.assertEqual(worker["status"], "succeeded", worker)
        failover, = worker["failovers"]
        self.assertTrue(Path(failover["kept_checkout"]).is_dir())
        cached = self.eng.delegate_subtask(**request)
        self.assertTrue(cached["reused_cached"])
        self.assertEqual(cached["failovers"], worker["failovers"])

    def test_shared_metrics_keep_past_attempts_but_probe_only_eligible_profiles(self):
        outcome = self.eng.run_managed_task(
            project_path=self.repo, prompt="Read", director_provider="claude", subtasks=[SubtaskSpec("Read", "agy")],
        )
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        self.sandbox(False, allowed_providers=["agy", "claude"])
        work = WorkService(ConversationService(self.eng), start=False)
        self.addCleanup(work.close)
        job = work.submit(None, {"text": "Review", "mode": "analysis", "request_id": "metrics"})
        execution = WorkExecution(work, work._claim())
        with patch.object(self.eng, "refresh_quotas", return_value={}) as refresh:
            execution._metrics("team", outcome, {})
        refresh.assert_called_once_with(["claude"])
        self.assertCountEqual([row["provider"] for row in work.get(job["id"])["metrics"]], ["agy", "claude"])

    def test_shared_folder_preparation_continues_after_an_interrupted_git_command(self):
        projects = self.root / "projects"
        folder = projects / "source"
        folder.mkdir(parents=True)
        (folder / "note.txt").write_bytes(b"fixture\n")
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(projects)}))
        work = WorkService(ConversationService(self.eng), start=False)
        self.addCleanup(work.close)
        work.submit(None, {"text": "Summarize", "mode": "auto", "request_id": uuid4().hex, "folder": folder.name})
        execution = WorkExecution(work, work._claim())
        for step in ("partial", "init", "add", "empty", "file", "link"):
            with self.subTest(step=step):
                stage = execution._workspace(step, include_folder=True)
                if step == "file":
                    (stage / ".git").write_bytes(b"incomplete")
                elif step == "link":
                    try:
                        (stage / ".git").symlink_to(stage / "missing", target_is_directory=True)
                    except OSError as exc:
                        self.skipTest(str(exc))
                elif step == "partial":
                    (stage / ".git").mkdir()
                    (stage / ".git/config.lock").touch()
                else:
                    self.git(stage, "init", "--template=", "--initial-branch=main")
                    if step == "add":
                        self.git(stage, "add", "project")
                    if step == "empty":
                        self.git(stage, "commit", "--allow-empty", "-m", "Before the copy")
                    (stage / ".git/index.lock").touch()
                if step == "link":
                    with self.assertRaises(FolderError):
                        execution._workspace(step, [self.adapter.name], include_folder=True)
                    self.assertTrue((stage / ".git").is_symlink())
                    self.assertEqual(list(stage.glob(".git-*")), [])
                    continue
                execution._workspace(step, [self.adapter.name], include_folder=True)
                self.assertEqual(self.git(stage, "show", "HEAD:project/note.txt"), b"fixture\n")
                kept, = stage.glob(".git-*")
                if step == "file":
                    self.assertEqual(kept.read_bytes(), b"incomplete")
                else:
                    self.assertTrue((kept / ("config.lock" if step == "partial" else "index.lock")).exists())
                head = self.git(stage, "rev-parse", "HEAD")
                execution._workspace(step, [self.adapter.name], include_folder=True)
                self.assertEqual(self.git(stage, "rev-parse", "HEAD"), head)

    def test_failed_private_commit_leaves_the_old_repository_and_lock_alone(self):
        work = WorkService(ConversationService(self.eng), start=False)
        self.addCleanup(work.close)
        work.submit(None, {"text": "Summarize", "mode": "auto", "request_id": uuid4().hex})
        execution = WorkExecution(work, work._claim())
        stage = execution._workspace("plan")
        self.git(stage.parent, "init", "-b", "main")
        self.git(stage.parent, "commit", "--allow-empty", "-m", "Outer")
        self.git(stage, "init", "-b", "main")
        lock = stage / ".git/index.lock"
        lock.write_bytes(b"unfinished")
        (stage / "project").mkdir()
        (stage / "project/note.txt").write_bytes(b"fixture\n")

        def stop_before_commit(command, cwd):
            if "commit" in command:
                raise OSError
            return _run_git(command, cwd)

        with patch.dict(os.environ, {"GIT_DIR": str(stage.parent / ".git")}):
            with patch("oksoko.work_execution._run_git", stop_before_commit), self.assertRaises(WorkFailed):
                execution._workspace("plan", [self.adapter.name])
            self.assertTrue(lock.exists())
            self.assertEqual(lock.read_bytes(), b"unfinished")
            self.assertFalse((stage / ".git/index").exists())
            execution._workspace("plan", [self.adapter.name])
        self.assertEqual(self.git(stage, "show", "HEAD:project/note.txt"), b"fixture\n")
        self.assertEqual(self.git(stage.parent, "log", "-1", "--format=%s").strip(), b"Outer")

    def test_shared_checkout_stays_with_the_stage_until_the_job_finishes(self):
        self.sandbox(True, allowed_providers=["agy"])
        work = WorkService(ConversationService(self.eng), start=False)
        self.addCleanup(work.close)
        self.configure(exhausted_isolated=True)
        job = work.submit(None, {"text": "Summarize", "mode": "auto", "request_id": uuid4().hex})
        claim = work._claim()
        # Seed the private repository directly. A shared job with a selected folder cannot use this profile.
        stage = WorkExecution(work, claim)._workspace("author")
        (stage / "project").mkdir()
        (stage / "project/note.txt").write_bytes(b"fixture\n")
        seen = []
        run = self.eng.run_managed_task

        def observe(**request):
            outcome = run(**request)
            if outcome.kept_checkout:
                checkout = Path(outcome.kept_checkout)
                seen.append((request, checkout, (checkout / "project/note.txt").read_bytes()))
            return outcome

        with patch.object(self.eng, "run_managed_task", observe):
            work._run(claim)
            self.assertEqual(work.get(job["id"])["status"], "paused_quota")
            (request, first, body), = seen
            stage = request["project_path"]
            self.assertTrue(first.is_dir())
            if os.name != "nt":
                self.assertEqual(first.parent.stat().st_mode & 0o777, stage.stat().st_mode & 0o777)
            kept = self.eng.get_status(stage, include_kept_checkouts=True)["kept_checkouts"]
            self.assertEqual([entry["path"] for entry in kept["checkouts"]], [str(first)])
            self.configure(exhausted_isolated=False)
            work.resume(job["id"])
            work._run(work._claim())
        self.assertEqual(work.get(job["id"])["status"], "succeeded")
        self.assertEqual(body, b"fixture\n")
        self.assertEqual(first.parent, stage.with_name(stage.name + "-checkouts"))
        self.assertEqual(seen[1][1], first.with_name(first.name + "-2"))
        remove_folder_copy(self.eng, job["id"], identity=work.private_workspace_identity(job["id"]))
        self.assertFalse(stage.parent.exists())
        self.assertEqual(list(self.eng.paths.worktrees_dir.glob("*/*")), [])
        task = self.eng.store.find_task_by_idempotency_key(request["expected_project_id"], request["idempotency_key"])
        self.assertTrue(task.worktree_path)
        self.assertIsNone(self.eng._cached_director_outcome(task).kept_checkout)

    def test_prelaunch_quota_refusal_keeps_the_checkout_and_can_resume(self):
        self.configure(exhausted_isolated=True)
        paused = self.run_pin()
        self.assertEqual(paused.task.status, TaskStatus.PAUSED_QUOTA)
        self.assertIsNone(paused.task.worktree_path)
        self.assertEqual(self.turns(), [])
        old = Path(paused.kept_checkout)
        self.assertTrue(old.is_dir())
        self.configure(exhausted_isolated=False)
        resumed, = self.eng.resume_project(self.repo, task_id=paused.task.task_id, force=True)
        self.assertEqual(resumed.task.status, TaskStatus.SUCCEEDED, resumed.needs_human_action)
        self.assertEqual(Path(resumed.kept_checkout), old.with_name(f"{old.name}-2"))
        self.assertTrue(old.is_dir())

    def test_agy_quota_with_possible_result_requires_review(self):
        codex = self.routing_project()
        self.configure(turn_error="quota exhausted\nPartial fixture findings")
        result = self.eng.run_managed_task(project_path=self.repo, prompt="fixture")
        self.assertEqual(result.task.status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(result.task.error_kind, ErrorKind.QUOTA_EXHAUSTED)
        self.assertEqual(result.failovers, [])
        self.assertEqual(result.final_output, "")
        self.assertEqual(self.eng.resume_project(self.repo, task_id=result.task.task_id, force=True), [])
        self.assertEqual(codex.calls, [])

    def test_agy_zero_bucket_at_launch_fails_over_without_a_turn(self):
        self.routing_project()
        self.configure(exhausted_isolated=True)
        result = self.eng.run_managed_task(project_path=self.repo, prompt="fixture")
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED, result.needs_human_action)
        failover, = result.failovers
        self.assertEqual((failover["from"], failover["to"], failover["scope"]),
                         ("agy", "codex", "director_quota_failover"))
        self.assertEqual(self.turns(), [])
        self.assertEqual(self.eng.store.get_quota_snapshot("agy").availability, Availability.EXHAUSTED)

    def test_read_only_worker_failover_into_agy_creates_an_isolated_worktree(self):
        codex = self.routing_project(script=[FakeScriptStep(returncode=1, stderr="quota exhausted")])
        self.eng.registry.register(FakeAdapter("claude", quota_snapshot=fixtures.quota("claude", 100)))
        self.eng.update_project_config(self.repo, allowed_providers=["claude", "codex", "agy"])
        team = self.eng.run_managed_task(
            project_path=self.repo, prompt="fixture", director_provider="claude",
            subtasks=[SubtaskSpec("fixture worker", "codex", permission_scope=PermissionScope.READ_ONLY)],
        )
        worker, = team.worker_results
        self.assertEqual(worker["status"], "succeeded", worker)
        self.assertEqual([(f["from"], f["to"]) for f in worker["failovers"]], [("codex", "agy")])
        self.assertEqual(codex.calls[0].working_dir, self.repo)
        call, = self.turns()
        self.assertTrue(Path(call["cwd"]).is_relative_to(self.eng.paths.worktrees_dir))
        self.assertIn("plan", call["argv"])

    def test_manual_handover_can_target_agy_without_launching_a_turn(self):
        self.routing_project()
        result = self.eng.handover(self.repo, "agy")
        self.assertEqual(result["to_provider"], "agy")
        self.assertEqual(self.turns(), [])

    def test_launch_billing_denial_fails_over_without_quota_hold(self):
        for returncode, error in ((2, None), (3, None), (0, "BILLING_DENIED")):
            with self.subTest(returncode=returncode, error=error):
                self.routing_project()
                self.configure(isolated_credits_rc=returncode, turn_error=error)
                result = self.eng.run_managed_task(project_path=self.repo, prompt="fixture")
                self.assertEqual(result.task.status, TaskStatus.SUCCEEDED, result.needs_human_action)
                failover, = result.failovers
                self.assertEqual((failover["from"], failover["to"]), ("agy", "codex"))
                self.assertEqual(failover["scope"], "director_admission_failover")
                self.assertEqual(self.eng.store.get_quota_snapshot("agy").availability, Availability.AVAILABLE)

    def test_auto_resume_agy_director_uses_fresh_turn_after_group_reset(self):
        self.routing_project(allow=["agy"])
        bucket = self.config["usage"]["groups"][0]["buckets"][1]
        bucket.update(remaining_fraction=0, reset_time="2020-01-01T00:00:00Z")
        self.configure()
        result = self.run_pin()
        self.assertEqual(result.task.status, TaskStatus.PAUSED_QUOTA)
        self.assertEqual(result.task.director_provider, "agy")
        self.assertEqual(self.turns(), [])
        bucket["remaining_fraction"] = 0.8
        self.configure()
        resumed, = self.eng.resume_project(self.repo, triggered_by_auto=True)
        self.assertEqual(resumed.task.task_id, result.task.task_id)
        self.assertEqual(resumed.task.status, TaskStatus.SUCCEEDED, resumed.needs_human_action)
        call, = self.turns()
        self.assertNotIn("--resume", call["argv"])
        self.assertTrue(Path(call["cwd"]).is_relative_to(self.eng.paths.worktrees_dir))

    def test_group_stays_exhausted_until_bucket_reset(self):
        self.routing_project()
        bucket = self.config["usage"]["groups"][0]["buckets"][1]
        reset = datetime.now(timezone.utc) + timedelta(hours=1)
        bucket.update(remaining_fraction=0, reset_time=reset.isoformat())
        self.configure()
        first = self.eng.refresh_quotas(["agy"])["agy"]
        self.assertEqual(first.availability, Availability.EXHAUSTED)
        bucket["remaining_fraction"] = 0.8
        self.configure()
        result = self.eng.run_managed_task(project_path=self.repo, prompt="fixture")
        self.assertEqual(result.director_provider, "codex")
        self.assertFalse(self.turns())

    def test_config_agy_model_round_trip_and_validation(self):
        for model in ("gemini-4-neon", "default"):
            code, data = fixtures.RC5StabilizationTests.cli(self, self.eng, "config", "--agy-model", model)
            self.assertEqual((code, data), (0, {"agy_model": model}))
            self.assertEqual(load_global_config(self.eng.paths).agy_model, model)
        for value in ("", "--model", "bad model", "foo\nbar"):
            with self.subTest(value=value):
                with redirect_stderr(StringIO()) as error:
                    code = main(["config", f"--agy-model={value}"], engine=self.eng)
                self.assertNotEqual(code, 0)
                self.assertIn("Invalid provider Antigravity model", error.getvalue())
                self.assertEqual(load_global_config(self.eng.paths).agy_model, "default")


    def assert_prelaunch_attempt(self, task_id, phase, reason, *, timeline_task_id=None, private_marker=None):
        from oksoko.observability import format_timeline

        attempt, = self.eng.store.list_attempts(task_id)
        error = f"auth_required (phase={phase}, reason={reason})" if phase else "auth_required"
        self.assertEqual((attempt["status"], attempt["launch_authorized"]), ("not_started", 0))
        self.assertEqual((attempt["error_kind"], attempt["error_message"]), ("auth_required", error))
        self.assertIsNone(attempt["log_path"])
        self.assertIsNone(attempt["output_summary"])
        project = self.eng.require_project(self.repo)
        timeline = self.eng.get_task_timeline(project.project_id, timeline_task_id or task_id)
        traced = next(
            entry["data"] for entry in timeline["entries"]
            if entry["kind"] == "attempt" and entry["data"]["task_id"] == task_id
        )
        self.assertEqual(traced["status"], "not_started")
        self.assertEqual(traced["error_message"], error)
        self.assertEqual(traced.get("prelaunch_phase"), phase)
        self.assertEqual(traced.get("prelaunch_reason"), reason)
        rendered = format_timeline(timeline)
        if phase:
            self.assertIn(f"phase={phase} reason={reason}", rendered)
        else:
            self.assertNotIn("reason=", rendered)
        if private_marker:
            self.assertNotIn(private_marker, json.dumps(attempt))
            self.assertNotIn(private_marker, json.dumps(timeline))
            self.assertNotIn(private_marker, rendered)

    def test_workspace_write_worker_prelaunch_diagnostics_survive_persistence_and_trace(self):
        from contextlib import nullcontext

        private_marker = "/private/path/ACCOUNT_user@example.invalid_FIXTURE_CREDENTIAL"
        native_context = AgyAdapter.native_context
        discover_native = AgyAdapter.discover_native

        def reject_isolated_context(adapter, cwd, **kwargs):
            if cwd.name.startswith("tsk-"):
                raise ProviderContextError(private_marker)
            return native_context(adapter, cwd, **kwargs)

        def reject_isolated_verification(adapter, context):
            if context is not None and context.cwd.name.startswith("tsk-"):
                with patch.object(NativeContext, "verify", side_effect=ProviderContextError(private_marker)):
                    return discover_native(adapter, context)
            return discover_native(adapter, context)

        cases = (
            ("usage_probe", "metadata_probe_failed", {"reject_isolated": True}, nullcontext()),
            ("credits_probe", "metadata_probe_failed", {"isolated_credits_rc": 3}, nullcontext()),
            ("version_probe", "metadata_probe_failed", {"isolated_version_rc": 1}, nullcontext()),
            ("billing", "billing_denied", {"isolated_credits_rc": 2}, nullcontext()),
            ("billing", "billing_denied", {"isolated_credits_balance": 5}, nullcontext()),
            (
                "provider_context", "provider_context_invalid", {},
                patch.object(AgyAdapter, "native_context", autospec=True, side_effect=reject_isolated_context),
            ),
            (
                "metadata_discovery", "provider_context_changed", {},
                patch.object(AgyAdapter, "discover_native", autospec=True, side_effect=reject_isolated_verification),
            ),
        )
        default_config = self.config.copy()
        for phase, reason, updates, simulated_context in cases:
            with self.subTest(phase=phase, updates=updates):
                self.config = default_config.copy()
                self.configure(probe_stderr=private_marker, **updates)
                with simulated_context:
                    team = self.eng.run_managed_task(
                        project_path=self.repo, prompt="fixture diagnostics", director_provider="claude",
                        permission_scope=PermissionScope.WORKSPACE_WRITE,
                        subtasks=[SubtaskSpec("Write fixture", "agy", permission_scope=PermissionScope.WORKSPACE_WRITE)],
                    )
                worker, = team.worker_results
                self.assertEqual(worker["status"], TaskStatus.BLOCKED.value)
                self.assertEqual(worker["error_kind"], ErrorKind.AUTH_REQUIRED.value)
                error = f"auth_required (phase={phase}, reason={reason})"
                self.assertEqual(worker["error_message"], error)
                persisted = self.eng.store.get_task(worker["task_id"])
                self.assertEqual((persisted.status, persisted.error_kind), (TaskStatus.BLOCKED, ErrorKind.AUTH_REQUIRED))
                self.assertEqual(persisted.error_message, error)
                self.assert_prelaunch_attempt(
                    worker["task_id"], phase, reason,
                    timeline_task_id=team.task.task_id, private_marker=private_marker,
                )
        self.assertEqual(self.turns(), [])

    def test_isolation_diagnostic_is_retained_for_read_only_worker(self):
        iso_result = self.adapter.execute(RunRequest("x", self.repo, isolated_worktree=None))
        self.assertEqual(iso_result.error_kind, ErrorKind.AUTH_REQUIRED)
        with patch.object(AgyAdapter, "execute", return_value=iso_result):
            team = self.eng.run_managed_task(
                project_path=self.repo, prompt="fixture isolation", director_provider="claude",
                subtasks=[SubtaskSpec("Inspect fixture", "agy")],
            )
        worker, = team.worker_results
        self.assertEqual(worker["error_message"], "auth_required (phase=isolation, reason=isolation_required)")
        self.assert_prelaunch_attempt(
            worker["task_id"], "isolation", "isolation_required", timeline_task_id=team.task.task_id,
        )
        self.assertEqual(self.turns(), [])

    def test_director_records_launch_gate_context_and_billing_denials(self):
        marker = "/private/launch-settings/FIXTURE_CREDENTIAL"
        run = ProcessRunner.run
        cases = (
            ("launch_verification", "provider_context_changed",
             patch("oksoko.adapters.context.NativeContext.verify", side_effect=ProviderContextError(marker))),
            ("launch_billing", "billing_denied",
             patch.object(self.eng, "_billing_denial", return_value=("billing_unverified", marker))),
        )
        for phase, reason, gate_change in cases:
            with self.subTest(phase=phase):
                def run_with_changed_admission(*args, **kwargs):
                    with gate_change:
                        return run(*args, **kwargs)

                with patch.object(ProcessRunner, "run", run_with_changed_admission):
                    outcome = self.run_pin()
                self.assertEqual(outcome.task.status, TaskStatus.BLOCKED)
                self.assert_prelaunch_attempt(outcome.task.task_id, phase, reason, private_marker=marker)
        self.assertEqual(self.turns(), [])

    def test_director_prelaunch_persistence_rejects_untrusted_fields_and_pairs(self):
        from oksoko.adapters.base import RunResult

        private_marker = "/private/path/ACCOUNT_user@example.invalid_FIXTURE_CREDENTIAL"
        for phase, reason in (("billing", private_marker), (private_marker, "billing_denied"),
                              ("isolation", "billing_denied"), ("billing", {"value": private_marker})):
            with self.subTest(phase=phase, reason=reason):
                forged = RunResult(
                    "agy", False, private_marker, ErrorKind.AUTH_REQUIRED, private_marker, returncode=-1,
                    log_path=private_marker,
                    raw_metadata={"admission_denied": True, "prelaunch_phase": phase, "prelaunch_reason": reason,
                                  "parse_error": private_marker, "final_message": private_marker},
                )
                with patch.object(AgyAdapter, "execute", return_value=forged):
                    outcome = self.run_pin()
                self.assertEqual(outcome.task.status, TaskStatus.BLOCKED)
                self.assertEqual(outcome.task.error_message, "auth_required")
                self.assertEqual(outcome.final_output, "")
                self.assert_prelaunch_attempt(outcome.task.task_id, None, None, private_marker=private_marker)
        self.assertEqual(self.turns(), [])


class AgyModelGroupMatchingTests(unittest.TestCase):
    def test_catalog_ids_with_effort_suffix_map_to_their_group(self):
        adapter = AgyAdapter()
        groups = adapter._groups({"groups": [
            {"name": "Gemini Models", "description": "Models within this group: Gemini 4 Neon, Gemini 4 Carbon",
             "buckets": [{"window": "5h", "remaining_fraction": 0.5, "reset_time": "2026-12-01T15:00:00Z"}]},
            {"name": "Claude and GPT models", "description": "Models within this group: Claude Opus 5.5",
             "buckets": [{"window": "weekly", "remaining_fraction": 0, "reset_time": "2026-12-04T08:00:00Z"}]},
        ]})
        profile = adapter.default_profile()
        for model in ("gemini-4-neon-medium", "gemini-4-carbon-xhigh", "gemini-4-neon"):
            with self.subTest(model=model):
                snap = adapter._snapshot(groups, model, profile)
                self.assertEqual((snap.confidence, snap.quota_pool), ("high", "agy:default:Gemini Models"))
        for model in ("gemini-4-neonx-medium", "gemini-pro-orchestrator-neon"):
            with self.subTest(model=model):
                self.assertEqual(adapter._snapshot(groups, model, profile).confidence, "unknown")

    def test_catalog_display_names_map_orchestrator_models(self):
        adapter = AgyAdapter()
        groups = adapter._groups({"groups": [
            {"name": "Gemini Models", "description": "Models within this group: Gemini 4 Neon, Orchestrator (Neon)",
             "buckets": [{"window": "5h", "remaining_fraction": 0.5, "reset_time": "2026-12-01T15:00:00Z"}]},
        ]})
        catalog = (("gemini-pro-orchestrator-neon", "Orchestrator (Neon)"),
                   ("gemini-4-neon-high", "Gemini 4 Neon (High)"))
        profile = adapter.default_profile()
        for model in ("gemini-pro-orchestrator-neon", "gemini-4-neon-high"):
            with self.subTest(model=model):
                snap = adapter._snapshot(groups, model, profile, lambda: catalog)
                self.assertEqual((snap.confidence, snap.quota_pool), ("high", "agy:default:Gemini Models"))


class AgyLaunchCheckTests(unittest.TestCase):
    def test_catalog_context_change_denies_launch_instead_of_raising(self):
        from oksoko.adapters.agy import AgyDiscovery
        from oksoko.adapters.context import NativeContext, ProviderContextError
        from oksoko.billing import BillingEvidence

        adapter = AgyAdapter()
        groups = adapter._groups({"groups": [
            {"name": "Gemini Models", "description": "Models within this group: Gemini 4 Neon",
             "buckets": [{"window": "5h", "remaining_fraction": 0.5}]},
        ]})
        discovery = AgyDiscovery("agy", True, "/usr/bin/agy", "1.5.20", True, "Antigravity subscription",
                                 adapter.capabilities(), billing=BillingEvidence("subscription", "zero", "test"),
                                 groups=groups)
        request = RunRequest(prompt="x", working_dir=Path("/"), model="gemini-pro-orchestrator-neon")
        with patch.object(AgyAdapter, "_catalog", side_effect=ProviderContextError("context changed")):
            denial = adapter.check_native_launch(request, discovery, context=object())
        self.assertIsNotNone(denial)
        self.assertEqual(denial.error_kind, ErrorKind.AUTH_REQUIRED)
        self.assertTrue(denial.raw_metadata["admission_denied"])
        self.assertEqual(denial.raw_metadata["prelaunch_phase"], "model_catalog")
        self.assertEqual(denial.raw_metadata["prelaunch_reason"], "provider_context_changed")

    def test_resume_request_is_denied_before_any_probe(self):
        adapter = AgyAdapter()
        request = RunRequest(prompt="x", working_dir=Path("/"), resume_session_id="abc")
        with patch("oksoko.adapters.agy.run_probe_cmd") as probe:
            result = adapter.execute(request)
        probe.assert_not_called()
        self.assertFalse(result.ok)
        self.assertTrue(result.raw_metadata["admission_denied"])
