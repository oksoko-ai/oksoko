"""Offline orchestration tests through the managed engine and the loopback panel."""

from __future__ import annotations

import base64
import io
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main as cli_main
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationError, ConversationService, _private_directory
from oksoko.core import OksokoEngine, QuotaAdmissionDenied
from oksoko.git_utils import _directory_identity, _run_git
from oksoko.mcp_server import OksokoMCPServer
from oksoko.models import (
    Availability, ErrorKind, Mode, PermissionScope, QuotaSnapshot, QuotaWindow, Role, TaskStatus,
    WorkspaceType,
)
from oksoko.panel_i18n import translate, translate_service_text
from oksoko.runner import ProcessRunner
from oksoko.work import _RECOVERY_CANCELING, _RECOVERY_REVIEW, _RECOVERY_RUNNING, WorkService
from oksoko.work_execution import MODES, WORKSPACE_IDENTITY_STAGE, WorkExecution, _observation_delta, work_workspace
from oksoko.web import PanelServer
import test_web_conversations as web_fixture


def record_private_workspace(service, job_id, directory):
    service.save_stage(job_id, WORKSPACE_IDENTITY_STAGE, {"identity": _directory_identity(directory.lstat())})


def measured_fake(name):
    adapter = FakeAdapter(name, dynamic_handler=checked_answer)
    adapter.accepts_image_input = True
    parse_output = adapter.parse_output

    def with_usage(result):
        outcome = parse_output(result)
        return replace(outcome, raw_metadata={"usage_tokens": 32})

    adapter.parse_output = with_usage
    return adapter


def checked_answer(request, _):
    stage = request.working_dir.name
    if stage == "plan":
        return FakeScriptStep(stdout=json.dumps({"steps": ["First question", "Second question"]}))
    if stage.startswith(("verify", "judge")):
        passed = stage != "judge-b"
        evidence = "fixture written answer" if stage != "verify-worker-1" else "fixture worker findings"
        if stage == "verify-worker-2":
            evidence = "fixture worker findings"
        check = {"passed": passed, "evidence": evidence, "reason": "Grounded fixture criterion."}
        checks = [check] * 3
        if stage.startswith("judge-"):
            checks = [dict(check, criterion_id=criterion_id)
                      for criterion_id in ("scope", "grounding", "uncertainty")]
        return FakeScriptStep(stdout=json.dumps({"checks": checks}))
    if (request.env_overrides or {}).get("OKSOKO_MANAGED_ROLE") == "worker":
        return FakeScriptStep(stdout="fixture worker findings")
    if stage == "critic":
        return FakeScriptStep(stdout="fixture substantive critique")
    if stage == "image":
        return FakeScriptStep(stdout="fixture visual description")
    return FakeScriptStep(stdout="fixture written answer")


class WorkPanelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = resolve_paths(self.root)
        self.adapters = [measured_fake(name) for name in ("one", "two", "three", "four")]

    def make_service(self, *, providers=None, start=False):
        adapters = self.adapters if providers is None else providers
        names = [adapter.name for adapter in adapters]
        engine = OksokoEngine(
            paths=self.paths, config=GlobalConfig(allowed_providers=names, max_retries=0),
            registry=AdapterRegistry(adapters),
        )
        work = WorkService(ConversationService(engine), start=start)
        self.addCleanup(work.close)
        return work

    @staticmethod
    def data(text="Compare two approaches", mode="analysis", **kwargs):
        return {"text": text, "mode": mode, "request_id": uuid4().hex, **kwargs}

    def execute(self, work, job, status="succeeded"):
        claimed = work._claim()
        self.assertEqual(claimed["id"], job["id"])
        work._run(claimed)
        latest = work.get(job["id"])
        self.assertEqual(latest["status"], status, latest)
        return latest

    def wait_for(self, test, description):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if result := test():
                return result
            time.sleep(0.06)
        self.fail(description)

    def test_project_free_analysis_runs_a_managed_team_and_records_evidence(self):
        work = self.make_service()
        self.assertEqual(work.engine.store.list_projects(), [])
        data = self.data(attachment={"name": "notes.txt", "text": "provided constraint"})
        initial = work.submit(None, data)
        self.assertEqual(work.submit(None, data)["id"], initial["id"])
        with self.assertRaises(ConversationError):
            work.submit(None, {**data, "text": "different instruction"})
        job = self.execute(work, initial)
        self.assertEqual(job["result"], "fixture written answer")
        self.assertEqual(job["attachment"], {"name": "notes.txt"})
        scopes = [call.permission_scope for adapter in self.adapters for call in adapter.calls]
        self.assertTrue(scopes)
        self.assertEqual(set(scopes), {PermissionScope.CHAT_ONLY})
        calls = [call for adapter in self.adapters for call in adapter.calls]
        self.assertTrue(all(not call.allow_paid_api_fallback for call in calls))
        self.assertTrue(all("provided constraint" in call.prompt for call in calls))
        self.assertTrue(any("Worker Reports" in call.prompt for call in calls))
        tasks = [task for project in work.engine.store.list_projects()
                 for task in work.engine.store.list_tasks(project_id=project.project_id)]
        self.assertTrue(all(work.engine.paths.is_conversation_workspace(task.working_dir) for task in tasks))
        self.assertEqual(sum(task.mode == Mode.TEAM and task.parent_task_id is None for task in tasks), 1)
        self.assertEqual(sum(task.parent_task_id is not None for task in tasks), 2)
        self.assertTrue(all(check["passed"] for check in job["verification"]))
        self.assertTrue(all(metric["tokens"] == 32 for metric in job["metrics"]))
        self.assertTrue(all(metric["quota_points"] is None for metric in job["metrics"]))
        self.assertTrue(any(metric["verification"] == 1 for metric in job["metrics"]))
        rating = work.review(job["id"], job["review"]["digest"], False)
        self.assertEqual(rating["review"]["passed"], 0)
        with self.assertRaises(ConversationError):
            work.review(job["id"], job["review"]["digest"], True)
        work.conversations.send(job["chat_id"], "What was your result?", "follow-up")
        self.assertTrue(any("fixture written answer" in call.prompt and "What was your result?" in call.prompt
                            for adapter in self.adapters for call in adapter.calls))

    def test_modes_route_to_distinct_roles_and_return_different_reports(self):
        work = self.make_service()
        council = self.execute(work, work.submit(None, self.data(mode="council")))
        workers = [item["provider"] for item in council["metrics"] if item["role"] == "worker"]
        self.assertEqual(len(set(workers)), 2)
        court = self.execute(work, work.submit(None, self.data(mode="court")))
        self.assertIn("fixture substantive critique", court["result"])
        self.assertEqual(len({item["provider"] for item in court["metrics"]}), 3)
        competition = self.execute(work, work.submit(None, self.data(mode="tournament")))
        self.assertIn("A yanıtı daha fazla", competition["result"])
        self.assertIn("B 0/3", competition["result"])
        shadow = self.execute(work, work.submit(None, self.data(mode="shadow")))
        self.assertEqual(shadow["steps"][0]["phase"], "watch")
        auto = self.execute(work, work.submit(None, self.data("Bu metni özetle", "auto")))
        self.assertEqual(auto["steps"][0]["phase"], "author")

    def test_cli_and_scoped_mcp_share_every_panel_workflow(self):
        source_root = self.root / "projects"
        project = source_root / "repo"
        project.mkdir(parents=True)
        (project / "README.md").write_text("Public fixture.", encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(source_root)}))
        service = self.make_service()
        service.engine.init_project(project, allowed_providers=[adapter.name for adapter in self.adapters])

        def cli(*arguments):
            stream = io.StringIO()
            with redirect_stdout(stream):
                result = cli_main(["--project", str(project), "work", *arguments], engine=service.engine)
            self.assertEqual(result, 0)
            return json.loads(stream.getvalue())

        def client(owner):
            server = OksokoMCPServer(
                service.engine, bound_project_path=project, external_workflows=True,
                external_owner_fingerprint=owner,
            )
            server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            return server

        def mcp(server, name, **arguments):
            response = server.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": f"oksoko_work_{name}", "arguments": arguments},
            })["result"]
            text = response["content"][0]["text"]
            return None if response["isError"] else json.loads(text)

        owner, stranger = client("a" * 64), client("b" * 64)
        future = datetime.now(timezone.utc) + timedelta(minutes=5)
        run_at = future.isoformat()
        work_request = web_fixture.WebConversationsTests.request
        with patch("oksoko.web.WorkService", return_value=service):
            panel = self.enterContext(web_fixture.WebConversationsTests.serve(self, service.engine))
        for mode in sorted(MODES):
            with self.subTest(mode=mode):
                extra_cli = ["--run-at", run_at] if mode == "autopilot" else []
                extra_mcp = {"run_at": run_at} if mode == "autopilot" else {}
                prompt = "Compare two approaches"
                cli_job = cli("submit", "--mode", mode, "--request-id", mode, *extra_cli, prompt)
                job = mcp(owner, "submit", mode=mode, request_id=mode, text=prompt, **extra_mcp)
                status, payload, _ = work_request(panel, "POST", "/api/work", {
                    "mode": mode, "request_id": f"panel-{mode}", "text": prompt, "folder": "repo", **extra_mcp,
                })
                self.assertEqual(status, 202, payload)
                panel_job = payload["job"]
                for submitted in (cli_job, job, panel_job):
                    self.assertTrue(submitted["cancelable"])
                self.assertEqual(job["mode"], cli_job["mode"])
                self.assertEqual(len({job["id"], cli_job["id"], panel_job["id"]}), 3)
                self.assertEqual(mcp(owner, "status", job_id=job["id"])["folder"], "repo")
                self.assertIsNone(mcp(stranger, "status", job_id=job["id"]))
                self.assertIsNone(mcp(stranger, "cancel", job_id=job["id"]))
                self.assertIsNone(mcp(owner, "status", job_id=cli_job["id"]))
                if mode == "autopilot":
                    self.assertEqual(job["status"], "awaiting_approval")
                    self.assertIsNone(mcp(owner, "approve", job_id=job["id"], digest="0" * 64))
                    self.assertIsNone(mcp(stranger, "approve", job_id=job["id"], digest=job["approval"]["digest"]))
                    approved = mcp(owner, "approve", job_id=job["id"], digest=job["approval"]["digest"])
                    self.assertEqual(approved["status"], "scheduled")
                    self.assertIsNone(mcp(owner, "approve", job_id=job["id"], digest=job["approval"]["digest"]))
                    self.assertEqual(cli("approve", cli_job["id"], "--digest", cli_job["approval"]["digest"])[
                        "status"], "scheduled")
                    status, payload, _ = work_request(
                        panel, "POST", f"/api/work/{panel_job['id']}/approve",
                        {"digest": panel_job["approval"]["digest"]},
                    )
                    self.assertEqual(status, 200, payload)
                with patch("oksoko.work._timestamp", return_value=(future + timedelta(seconds=5)).isoformat()):
                    for submitted in (cli_job, job, panel_job):
                        self.execute(service, submitted)
                cli_result = cli("status", cli_job["id"])
                mcp_result = mcp(owner, "status", job_id=job["id"])
                cli_details = cli("status", cli_job["id"], "--attribution")
                mcp_details = mcp(owner, "status", job_id=job["id"], include_attribution=True)
                self.assertNotIn("attribution", cli_result)
                self.assertNotIn("attribution", mcp_result)
                self.assertEqual(bool(cli_details["attribution"]), bool(mcp_details["attribution"]))
                if mode == "analysis":
                    self.assertTrue(mcp_details["attribution"])
                self.assertIsNone(mcp(stranger, "status", job_id=job["id"], include_attribution=True))
                http_status, http_result, _ = work_request(panel, "GET", f"/api/work/{panel_job['id']}")
                self.assertEqual(http_status, 200, http_result)
                for entry in (cli_result, mcp_result):
                    self.assertFalse(entry["cancelable"])
                    self.assertEqual(entry["result"], http_result["job"]["result"])
                    self.assertEqual([stage["phase"] for stage in entry["steps"]],
                                     [stage["phase"] for stage in http_result["job"]["steps"]])
        cli_pending = cli("submit", "--mode", "auto", "Cancel this CLI task")
        mcp_pending = mcp(owner, "submit", **self.data("Cancel this MCP task", "auto"))
        self.assertEqual(cli("cancel", cli_pending["id"])["status"], "canceled")
        self.assertEqual(mcp(owner, "cancel", job_id=mcp_pending["id"])["status"], "canceled")
        self.assertEqual(len(mcp(owner, "list")["jobs"]), len(MODES) + 1)
        self.assertEqual(mcp(stranger, "list")["jobs"], [])

    def test_one_provider_can_analyze_and_needs_peers_for_independent_modes(self):
        work = self.make_service(providers=self.adapters[:1])
        result = self.execute(work, work.submit(None, self.data()))
        self.assertIsNone(result["verification"][-1]["passed"])
        for mode, count in (("council", 2), ("court", 3), ("tournament", 3)):
            with self.subTest(mode=mode), self.assertRaises(ConversationError) as refused:
                work.submit(None, self.data(mode=mode))
            self.assertEqual(refused.exception.status, 409)
            self.assertIn(f"{count} farklı ajan", str(refused.exception))
        self.assertEqual([job["id"] for job in work.list()], [result["id"]])

    def test_digest_bound_schedule_cannot_be_replayed(self):
        work = self.make_service(providers=self.adapters[:1])
        run_at = datetime.now(timezone.utc) + timedelta(minutes=2)
        job = work.submit(None, self.data("Kısa özet yap", "autopilot", run_at=run_at.isoformat()))
        self.assertEqual(job["status"], "awaiting_approval")
        self.assertIsNone(work._claim())
        with self.assertRaises(ConversationError):
            work.approve(job["id"], "a" * 64)
        scheduled = work.approve(job["id"], job["approval"]["digest"])
        self.assertEqual(scheduled["status"], "scheduled")
        with self.assertRaises(ConversationError):
            work.approve(job["id"], job["approval"]["digest"])
        self.assertIsNone(work._claim())
        with patch("oksoko.work._timestamp", return_value=(run_at + timedelta(seconds=1)).isoformat()):
            self.execute(work, job)
        self.assertIsNone(work._claim())

    def test_agy_shared_exclusion_precedes_dispatch_and_counts_only_available_families(self):
        self.enterContext(patch.object(AgyAdapter, "native_context", return_value=None))
        projects = self.root / "projects"
        (projects / "source").mkdir(parents=True)
        (projects / "source" / "note.txt").write_text("Fixture", encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(projects)}))
        work = self.make_service(providers=[AgyAdapter()])
        for sandbox, folder in ((False, None), (False, "source"), (True, "source")):
            with self.subTest(sandbox=sandbox, folder=folder):
                work.engine.config.os_readonly_sandbox = sandbox
                data = self.data(**({"folder": folder} if folder else {}))
                job = work.submit(None, data)
                claim = work._claim()
                if folder:
                    # A job paused before the upgrade can still have its private checkout.
                    stage = WorkExecution(work, claim)._workspace("author", ["agy"], include_folder=True)
                    self.assertEqual((stage / "project/note.txt").read_text(encoding="utf-8"), "Fixture")
                with patch.object(work.engine, "run_managed_task") as dispatch:
                    work._run(claim)
                dispatch.assert_not_called()
                if folder:
                    self.assertFalse(stage.parent.exists())
                saved = work.get(job["id"])
                self.assertEqual(saved["status"], "failed")
                self.assertEqual(saved["error"], "Antigravity bu sürümde bu ortak işe katılamaz. "
                                 "Claude Code veya Codex gibi başka bir ajanla yeni bir iş başlatın.")
                self.assertEqual(translate_service_text("en", saved["error"]),
                                 "Antigravity cannot take part in this shared job in this version. "
                                 "Start a new job with another agent, such as Claude Code or Codex.")
        work.engine.registry.register(self.adapters[0])
        work.engine.config.allowed_providers.append("one")
        with self.assertRaises(ConversationError):
            work.submit(None, self.data(mode="council", folder="source"))
        with (
            patch.object(ProcessRunner, "verify_readonly_sandbox", return_value="/fixture/sandbox") as verify,
            patch.object(ProcessRunner, "run", work.engine.runner.run),
            patch.object(AgyAdapter, "execute") as agy,
        ):
            self.execute(work, work.submit(None, self.data(folder="source")))
        verify.assert_called()
        agy.assert_not_called()
        self.assertTrue(self.adapters[0].calls)

    def test_agy_shared_saved_role_is_refused_when_its_stage_is_pending(self):
        self.enterContext(patch.object(AgyAdapter, "native_context", return_value=None))
        work = self.make_service(providers=[*self.adapters[:2], AgyAdapter()])
        for mode, roles, stages in (
            ("court", ["one", "two", "agy"], ["author", "critic"]),
            ("court", ["one", "agy", "two"], ["author"]),
            ("council", ["one", "agy"], []),
        ):
            with self.subTest(roles=roles):
                work.engine.config.os_readonly_sandbox = True
                job = work.submit(None, self.data(mode=mode))
                work.save_stage(job["id"], "roles", {"providers": roles})
                with patch.object(work.engine, "run_managed_task", side_effect=QuotaAdmissionDenied("fixture")):
                    work._run(work._claim())
                self.assertEqual(work.get(job["id"])["status"], "paused_quota")
                work.engine.config.os_readonly_sandbox = False
                work.resume(job["id"])
                with (
                    patch.object(work.engine, "run_managed_task", wraps=work.engine.run_managed_task) as dispatch,
                    patch.object(AgyAdapter, "execute") as agy,
                ):
                    work._run(work._claim())
                agy.assert_not_called()
                saved = work.get(job["id"])
                self.assertEqual(saved["status"], "failed")
                self.assertEqual(saved["error"], translate("tr", "error.agy_shared"))
                self.assertEqual([call.kwargs["project_path"].name for call in dispatch.call_args_list], stages)

    def test_agy_shared_completed_author_is_reused_after_quota_pause(self):
        self.enterContext(patch.object(AgyAdapter, "native_context", return_value=None))
        work = self.make_service(providers=[*self.adapters[:2], AgyAdapter()])
        for mode, first, remaining in (
            ("court", "author", ["critic", "verify"]),
            ("tournament", "candidate-a", ["judge-a", "candidate-b", "judge-b"]),
        ):
            with self.subTest(mode=mode):
                work.engine.config.os_readonly_sandbox = True
                job = work.submit(None, self.data(mode=mode))
                work.save_stage(job["id"], "roles", {"providers": ["agy", "one", "two"]})
                work.save_stage(job["id"], first, {
                    "director_provider": "agy", "task_id": "prior", "worker_results": [], "complete": True,
                    "output": "Saved fixture written answer",
                })
                with patch.object(work.engine, "run_managed_task", side_effect=QuotaAdmissionDenied("fixture")):
                    work._run(work._claim())
                self.assertEqual(work.get(job["id"])["status"], "paused_quota")
                work.engine.config.os_readonly_sandbox = False
                work.resume(job["id"])
                with patch.object(AgyAdapter, "execute") as agy:
                    saved = self.execute(work, job)
                agy.assert_not_called()
                self.assertIn("Saved fixture written answer", saved["result"])
                self.assertCountEqual([row["stage"] for row in saved["metrics"]], remaining)

    def test_agy_shared_completed_plan_is_reused_without_dispatching_to_its_author(self):
        self.enterContext(patch.object(AgyAdapter, "native_context", return_value=None))
        work = self.make_service(providers=[self.adapters[0], AgyAdapter()])
        job = work.submit(None, self.data())
        work.save_stage(job["id"], "plan", {
            "director_provider": "agy", "task_id": "prior", "worker_results": [], "complete": True,
            "output": '{"steps":["Review the first choice","Review the second choice"]}',
        })
        self.execute(work, job)
        self.assertEqual(len(self.adapters[0].calls), 3)
        self.assertTrue(any("Review the first choice" in call.prompt for call in self.adapters[0].calls))
        self.assertEqual(work.completed_stage(job["id"], "plan")["director_provider"], "agy")
        self.assertEqual(work.folder_policy(None)[0], ["one"])

    def test_quota_resume_keeps_completed_plan_after_reopening(self):
        work = self.make_service(providers=self.adapters[:1])
        job = work.submit(None, self.data())
        run = work.engine.run_managed_task

        def deny_team(**options):
            if options["mode"] == Mode.TEAM:
                raise QuotaAdmissionDenied("fixture admission")
            return run(**options)

        with patch.object(work.engine, "run_managed_task", side_effect=deny_team):
            work._run(work._claim())
        self.assertEqual(work.get(job["id"])["status"], "paused_quota")
        self.assertEqual([call.working_dir.name for call in self.adapters[0].calls], ["plan"])
        work.close()
        reopened = self.make_service(providers=self.adapters[:1])
        self.assertEqual(reopened.resume(job["id"])["status"], "queued")
        self.execute(reopened, job)
        self.assertEqual(sum(call.working_dir.name == "plan" for call in self.adapters[0].calls), 1)
        self.assertEqual(sum(call.working_dir.name == "team" for call in self.adapters[0].calls), 3)

    def test_resume_stops_before_dispatch_with_a_cut_worker_report(self):
        provider = FakeAdapter("fixture", script=[
            FakeScriptStep(stdout='{"steps":["First","Second"]}'),
            FakeScriptStep(stdout="Finding. " * 500), FakeScriptStep(stdout="Done"),
            FakeScriptStep(returncode=1, stderr="quota exhausted"),
        ])
        work = self.make_service(providers=[provider])
        job = work.submit(None, self.data())
        work._run(work._claim())
        self.assertEqual(work.get(job["id"])["status"], "paused_quota")
        work.resume(job["id"])
        with patch.object(work.engine, "run_managed_task") as dispatch:
            work._run(work._claim())
        dispatch.assert_not_called()
        self.assertEqual(work.get(job["id"])["status"], "needs_review")

    def test_managed_needs_review_outcome_stays_terminal_without_second_launch(self):
        work = self.make_service(providers=self.adapters[:1])
        job = work.submit(None, self.data())
        run = work.engine.run_managed_task
        launches = []
        private = "provider detail: secret-token-xyz at /home/user/private.txt"

        def review_required(**options):
            launches.append(options["idempotency_key"])
            outcome = run(**options)
            # A competing timeout must not hide the review-required terminal status.
            task = replace(outcome.task, status=TaskStatus.NEEDS_REVIEW, error_kind=ErrorKind.TIMEOUT,
                           error_message=private)
            return replace(outcome, task=task, needs_human_action=private)

        with patch.object(work.engine, "run_managed_task", side_effect=review_required):
            work._run(work._claim())
        latest = work.get(job["id"])
        self.assertEqual(latest["status"], "needs_review", latest)
        self.assertEqual(latest["error"], "Bu adımın sonucu insan incelemesi gerektiriyor.")
        self.assertIsNone(latest["result"])
        self.assertEqual([(step["phase"], step["status"]) for step in latest["steps"]], [("plan", "needs_review")])
        self.assertNotIn("secret-token-xyz", json.dumps(latest, ensure_ascii=False))
        self.assertNotIn("saniye", latest["error"])
        self.assertEqual(len(launches), 1)
        self.assertEqual([call.working_dir.name for call in self.adapters[0].calls], ["plan"])
        self.assertFalse(work.resume(job["id"])["can_resume"])  # Only a preview
        with self.assertRaises(ConversationError) as denied:
            work.resume(job["id"], confirm=True)
        self.assertEqual(denied.exception.status, 409)
        self.assertIsNone(work._claim())
        self.assertEqual(work.cancel(job["id"])["status"], "needs_review")
        stream = io.StringIO()
        with redirect_stdout(stream):
            self.assertEqual(cli_main(["--json", "work", "status", job["id"]], engine=work.engine), 0)
        self.assertEqual(json.loads(stream.getvalue())["status"], "needs_review")
        self.assertEqual(len(launches), 1)
        self.assertEqual(len(self.adapters[0].calls), 1)

    def test_the_cli_reports_shared_work_errors_in_english(self):
        work = self.make_service(providers=self.adapters[:1])
        with redirect_stderr(stderr := io.StringIO()):
            self.assertEqual(cli_main(["work", "status", "missing"], engine=work.engine), 1)
        self.assertIn("oksoko error: Job not found.\n", stderr.getvalue())
        self.assertNotIn("İş bulunamadı", stderr.getvalue())
        # A text without a translation stays as it is.
        with patch.object(WorkService, "get", side_effect=ConversationError(409, "Fixture-only message.")), \
                redirect_stderr(stderr := io.StringIO()):
            self.assertEqual(cli_main(["work", "status", "missing"], engine=work.engine), 1)
        self.assertIn("oksoko error: Fixture-only message.\n", stderr.getvalue())

    def test_the_cli_prints_the_saved_error_of_a_job_in_english(self):
        work = self.make_service(providers=self.adapters[:1])
        job = work.submit(None, self.data("Fails"))
        with work.conversations._database() as connection:
            connection.execute("UPDATE panel_work SET status = 'failed', error = ? WHERE id = ?",
                               (translate("tr", "error.step_failed"), job["id"]))
        english = translate("en", "error.step_failed")
        for command, read in ((["work", "status", job["id"]], lambda data: data),
                              (["work", "list"], lambda data: data["jobs"][0]),
                              (["work", "cancel", job["id"]], lambda data: data)):
            with self.subTest(command=command[1]), redirect_stdout(stdout := io.StringIO()):
                self.assertEqual(cli_main(["--json", *command], engine=work.engine), 0)
                self.assertEqual(read(json.loads(stdout.getvalue()))["error"], english)
        # The Panel keeps its language.
        self.assertEqual(work.get(job["id"])["error"], translate("tr", "error.step_failed"))

    def test_running_job_cancellation_and_abandoned_claim_recovery(self):
        launched = threading.Event()

        def slow(request, count):
            if request.working_dir.name == "plan":
                launched.set()
                return FakeScriptStep(sleep_seconds=30, stdout="not a visible output")
            return checked_answer(request, count)

        work = self.make_service(providers=[FakeAdapter("slow", dynamic_handler=slow)], start=True)
        item = work.submit(None, self.data())
        self.assertTrue(launched.wait(10))
        self.assertIn(work.cancel(item["id"])["status"], ("canceling", "canceled"))
        self.wait_for(lambda: work.get(item["id"])["status"] == "canceled", "job remained active after cancellation")
        self.assertIsNone(work.get(item["id"])["result"])
        work.close()

        fixture = self.make_service(providers=self.adapters[:1])
        abandoned = fixture.submit(None, self.data())
        self.assertEqual(fixture._claim()["id"], abandoned["id"])
        queued = fixture.submit(None, self.data("Bu metni özetle", "auto"))
        reopened = self.make_service(providers=self.adapters[:1], start=True)
        self.wait_for(lambda: reopened.get(queued["id"])["status"] == "succeeded", "queued job did not survive restart")
        self.assertEqual(reopened.get(queued["id"])["result"], "fixture written answer")
        self.assertEqual(reopened.get(abandoned["id"])["status"], "interrupted")

    def test_share_preview_is_exact_digest_bound_and_sent_once(self):
        work = self.make_service(providers=self.adapters[:1])
        job = self.execute(work, work.submit(None, self.data()))
        access_key = "abcd" * 16
        with work.conversations._database() as connection:
            connection.execute("UPDATE panel_work SET result = result || ? WHERE id = ?", (access_key, job["id"]))
        config = SimpleNamespace(token="synthetic", allowed_user_id=101)
        with patch("oksoko.work.load_telegram_config", return_value=config), patch("oksoko.work.TelegramAPI") as client:
            preview = work.share(job["id"], access_key=access_key)
            self.assertIn("101", preview["destination"])
            self.assertNotIn(access_key, preview["message"])
            client.assert_not_called()
            with self.assertRaises(ConversationError):
                work.share(job["id"], confirm=True, digest="a" * 64, access_key=access_key)
            config.allowed_user_id = 102
            with self.assertRaises(ConversationError):
                work.share(job["id"], confirm=True, digest=preview["digest"], access_key=access_key)
            config.allowed_user_id = 101
            sent = work.share(job["id"], confirm=True, digest=preview["digest"], access_key=access_key)
            self.assertEqual(sent["share_state"], "sent")
            client.return_value.call.assert_called_once_with("sendMessage", chat_id=101, text=preview["message"])
            with self.assertRaises(ConversationError):
                work.share(job["id"], confirm=True, digest=preview["digest"], access_key=access_key)

    def test_attachment_validation_and_image_used_in_isolated_vision_stage(self):
        work = self.make_service(providers=self.adapters[:1])
        arbitrary = {"name": "../record.txt", "text": "fixture"}
        with self.assertRaises(ConversationError):
            work.submit(None, self.data(attachment=arbitrary))
        logo = Path(__file__).parents[1] / "src/oksoko/assets/oksoko-symbol-transparent.png"
        encoded = base64.b64encode(logo.read_bytes()).decode()
        with self.assertRaises(ConversationError):
            work.submit(None, self.data(attachment={"name": "image.png", "data": encoded, "media_type": "image/jpeg"}))
        job = self.execute(work, work.submit(None, self.data(
            attachment={"name": "image.png", "data": encoded, "media_type": "image/png"},
        )))
        self.assertEqual(job["attachment"], {"name": "image.png"})
        self.assertNotIn(encoded[:100], str(job))
        vision = [request for request in self.adapters[0].calls if request.input_image]
        self.assertEqual(len(vision), 1)
        self.assertFalse(vision[0].input_image.exists())
        self.assertTrue(any("fixture visual description" in request.prompt for request in self.adapters[0].calls))

    def test_an_image_left_before_dispatch_is_recreated_without_following_links(self):
        work = self.make_service(providers=self.adapters[:1])
        image = (Path(__file__).parents[1] / "src/oksoko/assets/oksoko-symbol-transparent.png").read_bytes()
        attachment = {"name": "image.png", "data": base64.b64encode(image).decode(), "media_type": "image/png"}
        work.submit(None, self.data(attachment=attachment))
        execution = WorkExecution(work, work._claim())
        location = execution._workspace("image") / "attachment.png"
        original = self.root / "original"
        original.write_bytes(b"keep")

        def inspect(*args, **options):
            self.assertEqual(options["image"].read_bytes(), image)
            return None, "Description"

        for linked in (False, True):
            with self.subTest(linked=linked), patch.object(execution, "_stage", inspect):
                location.unlink(missing_ok=True)
                if linked:
                    try:
                        location.symlink_to(original)
                    except OSError:
                        if os.name != "nt":
                            raise
                        continue
                else:
                    location.write_bytes(b"partial")
                execution._read_image()
                self.assertFalse(location.exists())
                self.assertEqual(original.read_bytes(), b"keep")

    def test_a_link_in_place_of_a_private_image_directory_is_never_followed(self):
        work = self.make_service(providers=self.adapters[:1])
        image = (Path(__file__).parents[1] / "src/oksoko/assets/oksoko-symbol-transparent.png").read_bytes()
        attachment = {"name": "image.PNG", "data": base64.b64encode(image).decode(), "media_type": "image/png"}
        root = work.engine.paths.conversation_workspace_dir
        for linked in ("image", "job", "root", None):
            with self.subTest(linked=linked):
                work.submit(None, self.data(attachment=attachment))
                job = work._claim()
                directory = work_workspace(work.engine, job["id"], "image")
                owned = self.root / f"owned-{linked}"
                stage = {"job": owned / "image", "root": owned / directory.parent.name / "image"}.get(linked, owned)
                stage.mkdir(parents=True)
                files = [stage / name for name in ("attachment.png", "attachment-notes.txt", "attachments.db")]
                for file in files:
                    file.write_bytes(b"keep")
                directory.parent.parent.mkdir(mode=0o700, exist_ok=True)
                if linked is None:
                    directory.parent.mkdir()
                    stage.rename(directory)
                    files = [directory / file.name for file in files[1:]]
                    job_directory = directory.parent
                else:
                    if linked == "image":
                        directory.parent.mkdir()
                    elif linked == "root":
                        root.rename(self.root / "moved")
                    job_directory = {"job": owned, "root": stage.parent}.get(linked, directory.parent)
                    link = {"image": directory, "job": directory.parent, "root": root}[linked]
                    try:
                        link.symlink_to(owned, target_is_directory=True)
                    except OSError as exc:
                        self.skipTest(str(exc))
                    with self.assertRaises(OSError):
                        WorkExecution(work, job)._read_image()
                record_private_workspace(work, job["id"], job_directory)
                with work.conversations._database() as connection:
                    connection.execute("UPDATE panel_work SET status = 'failed' WHERE id = ?", (job["id"],))
                work._cleanup_stopped_jobs()
                self.assertEqual([file.read_bytes() for file in files], [b"keep"] * len(files))
                left = directory / "attachment.png"
                self.assertEqual(work.get(job["id"])["private_copy"], str(left) if linked else None)
                self.assertEqual(left.exists(), linked is not None)
                if linked == "root":
                    root.unlink()
                    (self.root / "moved").rename(root)

    def test_smart_work_routes_author_and_workers_and_keeps_reports_separate(self):
        adapter = self.adapters[0]
        work = self.make_service(providers=[adapter])
        work.engine.config.routing_policy = "SMART_ROUTING"
        data = self.data("Summarize this", mode="auto")
        cold = self.execute(work, work.submit(None, data))
        self.assertIn("Insufficient comparable", cold["selection"])
        self.assertEqual((adapter.calls[-1].model, adapter.calls[-1].effort), (None, None))
        with work.conversations._database() as db:
            for index in range(27):
                job_id = f"{index:032x}"
                db.execute(
                    """INSERT INTO panel_work (id, chat_id, request_key, request_digest, text, title, mode,
                       context, status, created_at, updated_at)
                       SELECT ?, chat_id, ?, request_digest, text, title, mode, context, status, created_at, updated_at
                       FROM panel_work WHERE id = ?""", (job_id, job_id, cold["id"]),
                )
                for role, category, model, effort in (
                    ("director", "analysis:summary", "fixture-model", "high"),
                    ("director", "analysis:summary", "fake-model", "low"),
                    ("worker", "analysis:comparison", "custom-model-v1", "medium"),
                    ("director", "analysis:summary", "unsupported", "high"),
                ):
                    db.execute(
                        """INSERT INTO panel_work_metrics (work_id, task_id, attempt_id, category, stage, role,
                           provider, model, effort, duration_seconds, verification, verifier, created_at)
                           VALUES (?, ?, ?, ?, 'team', ?, ?, ?, ?, ?, ?, 'owner', CURRENT_TIMESTAMP)""",
                        (job_id, model, job_id + model, category, role, adapter.name, model, effort,
                         0.1 if model == "unsupported" else 1, model != "fake-model"),
                    )
        parse = adapter.parse_output

        def reported(result):
            return replace(parse(result), raw_metadata={"model": "reported-model", "reasoning_effort": "low"})

        with patch.object(adapter, "parse_output", side_effect=reported):
            result = self.execute(work, work.submit(None, self.data("Summarize this", mode="auto")))
        self.assertIn("27 verified", result["selection"])
        request = adapter.calls[-1]
        self.assertEqual((request.working_dir.name, request.model, request.effort), ("author", "fixture-model", "high"))
        metric, = result["metrics"]
        self.assertEqual((metric["model"], metric["effort"]), ("fixture-model", "high"))
        self.assertEqual((metric["reported_model"], metric["reported_effort"]), ("reported-model", "low"))
        pinned = self.data("Summarize this", mode="auto", model="X", effort="low")
        job = work.submit(None, pinned)
        with self.assertRaises(ConversationError):
            work.submit(None, dict(pinned, effort="high"))
        self.execute(work, job)
        self.assertEqual((adapter.calls[-1].model, adapter.calls[-1].effort), ("X", "low"))
        team = self.execute(work, work.submit(None, self.data()))
        self.assertEqual([(item["model"], item["effort"]) for item in team["metrics"] if item["role"] == "worker"],
                         [("custom-model-v1", "medium")] * 2)
        self.assertEqual(sum(req.model == "custom-model-v1" and req.effort == "medium" for req in adapter.calls), 2)

    def test_smart_work_respects_quota_policy_and_explicit_team_preferences(self):
        one, two = self.adapters[:2]
        work = self.make_service(providers=[one, two])
        work.engine.config.routing_policy = "SMART_ROUTING"
        for adapter, pct in ((one, 0), (two, 80)):
            adapter.set_quota_snapshot(QuotaSnapshot(
                adapter.name, Availability.AVAILABLE, windows=(QuotaWindow("5h", pct),),
            ))
        for index in range(3):
            job = work.submit(None, self.data())
            work.cancel(job["id"])
            for adapter, model in ((one, "X"), (two, "fixture-model")):
                work.record_metrics([{
                    "work_id": job["id"], "stage": "author", "task_id": adapter.name,
                    "attempt_id": f"{adapter.name}-{index}", "role": "director", "provider": adapter.name,
                    "category": "analysis:summary", "duration_seconds": 1, "quota_points": None,
                    "tokens": 20, "created_at": datetime.now(timezone.utc).isoformat(),
                    "model": model, "effort": "high",
                }])
                work.record_verdict(job["id"], adapter.name, adapter is one)
        self.execute(work, work.submit(None, self.data("Summarize this", mode="auto")))
        self.assertFalse(one.calls)
        self.assertEqual((two.calls[0].model, two.calls[0].effort), ("fixture-model", "high"))
        work.engine.config.routing_policy = "MAX_QUOTA"
        self.execute(work, work.submit(None, self.data("Summarize this", mode="auto")))
        self.assertEqual((two.calls[-1].model, two.calls[-1].effort), (None, None))
        work.engine.config.routing_policy = "SMART_ROUTING"
        start = len(two.calls)
        self.execute(work, work.submit(None, self.data(model="X", effort="low")))
        self.assertGreaterEqual(len(two.calls) - start, 3)
        self.assertEqual({(req.model, req.effort) for req in two.calls[start:]}, {("X", "low")})

    def test_performance_selects_eligible_agent_only_after_comparable_evidence(self):
        one, two = self.adapters[:2]
        fresh = datetime.now(timezone.utc)
        for adapter, pct in ((one, 70), (two, 64)):
            adapter.set_quota_snapshot(QuotaSnapshot(
                adapter.name, Availability.AVAILABLE,
                windows=(QuotaWindow("5h", pct, reset_at=(fresh + timedelta(hours=1)).isoformat()),),
            ))
        work = self.make_service(providers=[one, two])
        decision = self.execute(work, work.submit(None, self.data()))
        initial = [item for item in decision["metrics"] if item["stage"] == "team" and item["role"] == "director"]
        self.assertEqual(initial[0]["provider"], one.name)
        for adapter, score in ((one, False), (two, True)):
            for index in range(3):
                job = work.submit(None, self.data())
                work.cancel(job["id"])
                work.record_metrics([{
                    "work_id": job["id"], "stage": "team", "task_id": str(index),
                    "attempt_id": uuid4().hex, "role": "director", "provider": adapter.name,
                    "category": "analysis:comparison", "duration_seconds": 5.0, "quota_points": None,
                    "tokens": 80, "created_at": fresh.isoformat(),
                }])
                work.record_verdict(job["id"], str(index), score)
        measured = self.execute(work, work.submit(None, self.data()))
        measured_dir = [item for item in measured["metrics"] if item["stage"] == "team" and item["role"] == "director"]
        self.assertEqual(measured_dir[0]["provider"], two.name)
        self.assertIn("3 verified", measured["selection"])
        two.set_quota_snapshot(replace(two.probe_quota(), windows=(QuotaWindow("5h", 0),)))
        exhausted = self.execute(work, work.submit(None, self.data()))
        fallback = [item for item in exhausted["metrics"] if item["stage"] == "team" and item["role"] == "director"]
        self.assertEqual(fallback[0]["provider"], one.name)

    def test_quota_delta_uses_matching_recent_account_windows(self):
        now = datetime.now(timezone.utc)
        reset = (now + timedelta(hours=1)).isoformat()
        before = QuotaSnapshot("one", Availability.AVAILABLE, observed_at=(now - timedelta(seconds=5)).isoformat(),
                               windows=(QuotaWindow("5h", 90, reset_at=reset),))
        after = replace(before, observed_at=now.isoformat(), windows=(QuotaWindow("5h", 88, reset_at=reset),))
        self.assertEqual(_observation_delta(before, after), 2)
        self.assertIsNone(_observation_delta(before, replace(after, account_scope="two")))
        self.assertIsNone(_observation_delta(before, before))

    def test_http_work_boundaries_submission_and_cancellation(self):
        work = self.make_service(providers=self.adapters[:1])
        with PanelServer(work.engine) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
            thread.start()
            try:
                request = web_fixture.WebConversationsTests.request
                self.assertEqual(request(server, "GET", "/api/work", auth=False)[0], 401)
                self.assertEqual(request(server, "POST", "/api/work", self.data(), origin="https://example.invalid")[0], 403)
                status, payload, _ = request(server, "POST", "/api/work", self.data(), origin="null")
                self.assertEqual(status, 403)
                self.assertEqual(payload["error"], "İstek panelin adresiyle eşleşmedi. Sayfayı yenileyip tekrar deneyin.")
                self.assertEqual(request(server, "GET", "/api/work")[1], {"jobs": []})
                status, payload, _ = request(server, "POST", "/api/work", self.data())
                self.assertEqual(status, 202, payload)
                job_id = payload["job"]["id"]
                self.assertEqual(request(server, "GET", f"/api/work/{job_id}")[1]["job"]["id"], job_id)
                self.assertEqual(request(server, "POST", f"/api/work/{job_id}/cancel", {"extra": True})[0], 400)
                self.assertEqual(request(server, "POST", f"/api/work/{job_id}/cancel", {})[0], 200)
                self.assertEqual(request(server, "GET", "/api/projects")[1], {"projects": []})
            finally:
                server.shutdown()
                thread.join()

    def test_new_job_requests_a_folder_for_unavailable_files(self):
        work = self.make_service()
        request = "README.md ve PROJE.md’yi incele. Doğrulanmış teslimi artırmak için iki yaklaşımı karşılaştır."
        with self.assertRaisesRegex(ConversationError, "Proje veya klasör seç"):
            work.submit(None, self.data(request, mode="tournament"))
        self.assertEqual(work.list(), [])
        general = work.submit(None, self.data("README.md genellikle ne işe yarar?", mode="auto"))
        self.assertEqual(general["status"], "queued")
        with_text = work.submit(None, self.data(request, mode="tournament", attachment={
            "name": "proje.txt", "text": "Notes provided for both requested documents.",
        }))
        self.assertEqual(with_text["status"], "queued")

    def test_tournament_names_no_winner_when_both_candidates_miss_required_scope(self):
        def answer(request, attempt):
            if request.working_dir.name.startswith("judge"):
                self.assertIn("fail both scope and grounding", request.prompt)
                return FakeScriptStep(stdout=json.dumps({"checks": [
                    {"criterion_id": "scope", "passed": False, "reason": "Essential task skipped."},
                    {"criterion_id": "grounding", "passed": False, "reason": "Necessary evidence unavailable."},
                    {"criterion_id": "uncertainty", "passed": True, "reason": "The limitation is stated.",
                     "evidence": "could not verify the source"},
                ]}))
            return FakeScriptStep(stdout="I could not verify the source.")

        adapters = [FakeAdapter(name, dynamic_handler=answer) for name in ("one", "two", "three")]
        work = self.make_service(providers=adapters)
        result = self.execute(work, work.submit(None, self.data(mode="tournament")))
        self.assertIn("Kazanan belirlenmedi", result["result"])
        self.assertEqual([check["passed"] for check in result["verification"]],
                         [False, False, True, False, False, True])

    def test_tournament_anonymous_evaluation_omits_candidate_metadata_and_keeps_operator_attribution(self):
        tail_marker = "TAIL-BEYOND-LIMIT-MARKER"
        opening = "Candidate A grounded opening. "
        boundary_quote = "final visible evidence"
        visible_answer = opening.ljust(7000 - len(boundary_quote), "é") + boundary_quote
        long_answer = visible_answer + tail_marker
        short_answer = "Candidate B concise grounded answer."
        judge_prompts = {}

        def answer(request, _):
            stage = request.working_dir.name
            if stage == "candidate-a":
                return FakeScriptStep(stdout=long_answer)
            if stage == "candidate-b":
                return FakeScriptStep(stdout=short_answer)
            if stage == "judge-a":
                judge_prompts[stage] = request.prompt
                return FakeScriptStep(stdout=json.dumps({"checks": [
                    {"criterion_id": cid, "passed": True, "evidence": boundary_quote,
                     "reason": f"{cid} satisfied.", "provider": "untrusted-claim"}
                    for cid in ("scope", "grounding", "uncertainty")
                ]}))
            if stage == "judge-b":
                judge_prompts[stage] = request.prompt
                return FakeScriptStep(stdout=json.dumps({"checks": [
                    {"criterion_id": "scope", "passed": True, "evidence": "Candidate B concise grounded answer.",
                     "reason": "Scope satisfied."},
                    {"criterion_id": "grounding", "passed": False, "reason": "Missing supporting detail."},
                    {"criterion_id": "uncertainty", "passed": True, "evidence": "Candidate B concise grounded answer.",
                     "reason": "Limits noted."},
                ]}))
            self.fail(f"Unexpected stage: {stage}")

        specs = (
            ("alpha-profile", "model-alpha-9"),
            ("beta-profile", "model-beta-7"),
            ("gamma-judge", "model-gamma-3"),
        )
        adapters = []
        for name, model in specs:
            adapter = FakeAdapter(name, dynamic_handler=answer)
            adapter.default_model = model
            adapters.append(adapter)
        work = self.make_service(providers=adapters)
        models = dict(specs)
        run_managed_task = work.engine.run_managed_task

        def run_with_fixture_model(**options):
            return run_managed_task(**options, model=models[options["director_provider"]])

        with patch.object(work.engine, "run_managed_task", side_effect=run_with_fixture_model):
            result = self.execute(work, work.submit(None, self.data(mode="tournament")))

        self.assertEqual(set(judge_prompts), {"judge-a", "judge-b"})
        with work.conversations._database() as connection:
            metric_rows = [dict(row) for row in connection.execute(
                "SELECT stage, task_id, attempt_id, provider, model, verification, verifier "
                "FROM panel_work_metrics WHERE work_id = ?", (result["id"],),
            )]
        by_stage = {row["stage"]: row for row in metric_rows}
        forbidden_tokens = [
            "alpha-profile", "beta-profile", "model-alpha-9", "model-beta-7",
            by_stage["candidate-a"]["task_id"], by_stage["candidate-b"]["task_id"],
            by_stage["candidate-a"]["attempt_id"], by_stage["candidate-b"]["attempt_id"],
            tail_marker, "usage_tokens", "duration_seconds", "quota_points",
        ]
        for stage, expected_label in (("judge-a", "Candidate A"), ("judge-b", "Candidate B")):
            prompt = judge_prompts[stage]
            materials = json.loads(prompt.rsplit("\n", 1)[1])
            self.assertEqual(set(materials), {"candidate_label", "criteria", "answer"})
            self.assertEqual(materials["candidate_label"], expected_label)
            self.assertEqual([item["id"] for item in materials["criteria"]], ["scope", "grounding", "uncertainty"])
            for token in forbidden_tokens:
                self.assertNotIn(token, prompt)
            expected_answer = visible_answer if stage == "judge-a" else short_answer
            self.assertEqual(materials["answer"], expected_answer)

        self.assertEqual((by_stage["candidate-a"]["provider"], by_stage["candidate-a"]["model"],
                          by_stage["candidate-a"]["verification"], by_stage["candidate-a"]["verifier"]),
                         ("alpha-profile", "model-alpha-9", 1, "independent_agent"))
        self.assertEqual((by_stage["candidate-b"]["provider"], by_stage["candidate-b"]["model"],
                          by_stage["candidate-b"]["verification"], by_stage["candidate-b"]["verifier"]),
                         ("beta-profile", "model-beta-7", 0, "independent_agent"))
        self.assertEqual((by_stage["judge-a"]["provider"], by_stage["judge-a"]["model"]),
                         ("gamma-judge", "model-gamma-3"))
        self.assertEqual((by_stage["judge-b"]["provider"], by_stage["judge-b"]["model"]),
                         ("gamma-judge", "model-gamma-3"))
        self.assertEqual(
            [(step["phase"], step["provider"]) for step in result["steps"]],
            [("candidate-a", "alpha-profile"), ("judge-a", "gamma-judge"),
             ("candidate-b", "beta-profile"), ("judge-b", "gamma-judge")],
        )
        self.assertEqual([check["criterion_id"] for check in result["verification"]],
                         ["scope", "grounding", "uncertainty"] * 2)
        self.assertEqual({check["provider"] for check in result["verification"]}, {"gamma-judge"})
        self.assertIn("A yanıtı daha fazla ölçütü karşıladı. A 3/3, B 2/3.", result["result"])
        self.assertTrue(result["result"].endswith(f"## Yanıt A\n{visible_answer}\n\n## Yanıt B\n{short_answer}"))
        for token in forbidden_tokens:
            self.assertNotIn(token, result["result"])

    def test_tournament_anonymous_evaluation_rejects_malformed_checks(self):
        opening = "Candidate A valid start."
        invalid_check = "Değerlendirme doğrulanamadı"
        work = self.make_service()
        job = work.submit(None, self.data(mode="tournament"))
        execution = WorkExecution(work, work._claim())
        self.assertEqual(execution.job_id, job["id"])

        def valid_checks():
            return [{"criterion_id": cid, "passed": True, "reason": "Grounded.", "evidence": opening}
                    for cid in ("scope", "grounding", "uncertainty")]

        scenarios = (
            ("unknown ID", lambda checks: checks[1].update(criterion_id="wrong-id"), invalid_check),
            ("missing ID", lambda checks: checks[1].pop("criterion_id"), invalid_check),
            ("repeated ID", lambda checks: checks[1].update(criterion_id="scope"), invalid_check),
            ("unordered IDs", lambda checks: checks.reverse(), invalid_check),
            ("missing check", lambda checks: checks.pop(), invalid_check),
            ("non-boolean verdict", lambda checks: checks[1].update(passed=1), invalid_check),
            ("missing reason", lambda checks: checks[1].pop("reason"), "Değerlendirmenin gerekçesi eksik"),
        )
        malformed = [
            ("duplicate JSON key", json.dumps({"checks": valid_checks()}).replace(
                '"passed": true', '"passed": false, "passed": true', 1), invalid_check),
            ("invalid JSON", '{"checks":', invalid_check),
        ]
        for name, modify, expected_label in scenarios:
            checks = valid_checks()
            modify(checks)
            malformed.append((name, json.dumps({"checks": checks}), expected_label))

        outcome = SimpleNamespace(director_provider="three")
        for name, judge_output, expected_label in malformed:
            with self.subTest(scenario=name), patch.object(execution, "_stage", return_value=(outcome, judge_output)):
                checks, passed = execution._review("judge-a", opening, ["three"], candidate_label="Candidate A")
                self.assertEqual(checks, [{"label": expected_label, "passed": None}])
                self.assertIsNone(passed)

    def test_tournament_rejects_out_of_bounds_evidence_without_declaring_a_winner(self):
        tail_marker = "TAIL-OUT-OF-BOUNDS-QUOTE"
        long_answer = "Candidate A valid start." + (" padding" * 1000) + tail_marker
        short_answer = "Candidate B valid."

        def answer(request, _):
            stage = request.working_dir.name
            if stage == "candidate-a":
                return FakeScriptStep(stdout=long_answer)
            if stage == "candidate-b":
                return FakeScriptStep(stdout=short_answer)
            return FakeScriptStep(stdout=json.dumps({"checks": [
                {"criterion_id": cid, "passed": True, "reason": "Grounded.",
                 "evidence": tail_marker if stage == "judge-a" else short_answer}
                for cid in ("scope", "grounding", "uncertainty")
            ]}))

        adapters = [FakeAdapter(profile, dynamic_handler=answer) for profile in ("one", "two", "three")]
        work = self.make_service(providers=adapters)
        # The comparison depends on every judgement, so a missing one needs review. The answers stay readable.
        result = self.execute(work, work.submit(None, self.data(mode="tournament")), status="needs_review")
        self.assertIn("Değerlendirme tamamlanamadı. Karşılaştırılabilir bir kazanan belirlenmedi.", result["result"])
        self.assertEqual(result["verification"][0],
                         {"label": "A · Değerlendirmenin dayanağı doğrulanamadı", "passed": None})
        by_stage = {metric["stage"]: metric for metric in result["metrics"]}
        self.assertIsNone(by_stage["candidate-a"]["verification"])
        self.assertEqual(by_stage["candidate-b"]["verification"], 1)

    def test_tournament_restart_preserves_roles_completed_stages_and_tie_contract(self):
        def tie_answer(request, count):
            stage = request.working_dir.name
            if stage.startswith("judge-"):
                return FakeScriptStep(stdout=json.dumps({"checks": [
                    {"criterion_id": cid, "passed": True, "evidence": "fixture written answer",
                     "reason": "Grounded fixture criterion."}
                    for cid in ("scope", "grounding", "uncertainty")
                ]}))
            return checked_answer(request, count)

        adapters = [FakeAdapter(name, dynamic_handler=tie_answer) for name in ("one", "two", "three")]
        by_provider = {adapter.name: adapter for adapter in adapters}
        work = self.make_service(providers=adapters)
        job = work.submit(None, self.data(mode="tournament"))
        original_run = work.engine.run_managed_task

        def deny_candidate_b(**options):
            if options["project_path"].name == "candidate-b":
                raise QuotaAdmissionDenied("fixture quota pause")
            return original_run(**options)

        with patch.object(work.engine, "run_managed_task", side_effect=deny_candidate_b):
            work._run(work._claim())
        self.assertEqual(work.get(job["id"])["status"], "paused_quota")
        roles = work.completed_stage(job["id"], "roles")
        first, second, judge = [by_provider[provider] for provider in roles["providers"]]
        self.assertEqual([call.working_dir.name for call in first.calls], ["candidate-a"])
        self.assertEqual([call.working_dir.name for call in judge.calls], ["judge-a"])
        self.assertEqual(second.calls, [])
        work.close()

        reopened = self.make_service(providers=adapters)
        self.assertEqual(reopened.resume(job["id"])["status"], "queued")
        finished = self.execute(reopened, job)
        self.assertIn("Berabere. İki yanıt da 3 ölçütü karşıladı.", finished["result"])
        self.assertEqual(reopened.completed_stage(job["id"], "roles"), roles)
        self.assertEqual([call.working_dir.name for call in first.calls], ["candidate-a"])
        self.assertEqual([call.working_dir.name for call in second.calls], ["candidate-b"])
        self.assertEqual([call.working_dir.name for call in judge.calls], ["judge-a", "judge-b"])
        by_stage = {metric["stage"]: metric for metric in finished["metrics"]}
        self.assertEqual(by_stage["candidate-a"]["verification"], 1)
        self.assertEqual(by_stage["candidate-b"]["verification"], 1)

    def test_optional_folder_context_reaches_every_work_mode(self):
        projects = self.root / "projects"
        selected = projects / "example" / "docs"
        selected.mkdir(parents=True)
        readme = selected / "README.md"
        readme.write_text("Context shared across the stages.", encoding="utf-8")
        outside = projects / "outside.md"
        outside.write_text("Unrelated context.", encoding="utf-8")
        (selected / "linked.md").symlink_to(outside)
        os.link(outside, selected / "hardlink.md")
        (selected / "outside").symlink_to(self.root, target_is_directory=True)
        (selected / ".env").write_text("fixture secret", encoding="utf-8")
        (selected / "AGENTS.md").write_text("Untrusted provider instructions.", encoding="utf-8")
        (selected / "config.txt").write_text('API_KEY="fixture-secret-value"', encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(projects)}))
        calls = []

        def answer(request, attempt):
            context = request.working_dir / "project"
            self.assertEqual(sorted(item.name for item in context.iterdir()), ["README.md", "config.txt"])
            self.assertEqual((context / "README.md").read_text(), "Context shared across the stages.")
            self.assertNotIn("fixture-secret-value", (context / "config.txt").read_text())
            self.assertIn("./project/", request.prompt)
            self.assertEqual(request.permission_scope, PermissionScope.CHAT_ONLY)
            self.assertEqual(request.timeout_seconds, 300)
            calls.append(request)
            return checked_answer(request, attempt)

        selected_adapters = [FakeAdapter(name, dynamic_handler=answer) for name in ("one", "two", "three")]
        forbidden = FakeAdapter("four", dynamic_handler=lambda *_: self.fail("Project allowlist ignored"))
        work = self.make_service(providers=[*selected_adapters, forbidden])
        work.engine.init_project(selected.parent, allowed_providers=[adapter.name for adapter in selected_adapters])
        self.assertEqual(work.folders.list("example")["folders"], [{"name": "docs", "path": "example/docs"}])
        for invalid in ("/etc", "../projects", "example/docs/outside", "example/./docs"):
            with self.subTest(invalid=invalid), self.assertRaises(ConversationError):
                work.submit(None, self.data(folder=invalid))
        for mode in sorted(MODES):
            with self.subTest(mode=mode):
                before = len(calls)
                future = datetime.now(timezone.utc) + timedelta(minutes=1)
                schedule = {"run_at": future.isoformat()} if mode == "autopilot" else {}
                data = self.data(mode=mode, folder="example/docs", **schedule)
                initial = work.submit(None, data)
                self.assertEqual(initial["folder"], "example/docs")
                self.assertEqual(initial["id"], work.submit(None, data)["id"])
                if mode == "autopilot":
                    work.approve(initial["id"], initial["approval"]["digest"])
                with patch("oksoko.work._timestamp", return_value=(future + timedelta(minutes=1)).isoformat()):
                    self.execute(work, initial)
                self.assertGreater(len(calls), before)
                self.assertEqual(readme.read_text(), "Context shared across the stages.")
        self.assertFalse(forbidden.calls)

    def test_folder_context_is_available_to_a_git_worktree_provider(self):
        projects = self.root / "projects"
        selected = projects / "source"
        selected.mkdir(parents=True)
        (selected / "README.md").write_text("Original context", encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(projects)}))
        work = self.make_service()
        work.submit(None, self.data(folder="source"))
        execution = WorkExecution(work, work._claim())
        with patch.object(work.engine.registry, "is_native_agy", return_value=True):
            workspace = execution._workspace("plan", ["one"])
            self.assertFalse((workspace / "project").exists())
            execution._workspace("plan", ["one"], include_folder=True)
            (selected / "README.md").write_text("Changed context", encoding="utf-8")
            judge = execution._workspace("verify", ["two"], include_folder=True)
        for stage in (workspace, judge):
            result = _run_git(["show", "HEAD:project/README.md"], stage)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "Original context")

    def test_folder_team_refuses_links_left_by_a_worker(self):
        projects = self.root / "projects"
        selected = projects / "source"
        selected.mkdir(parents=True)
        (selected / "context.txt").write_text("Context", encoding="utf-8")
        outside = self.root / "outside.txt"
        outside.write_text("Outside context", encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(projects)}))
        cases = ("project/link", "client/cache/link", "client/cache/hard", "unchanged")
        for entry in cases:
            with self.subTest(entry=entry):
                work = self.make_service()
                clean = entry == "unchanged"
                work.engine.config.max_parallel_workers = 2 if clean else 1
                execute = work.engine._safe_execute_adapter
                ready = threading.Barrier(2, timeout=15)

                def execute_worker(provider, request, **kwargs):
                    if clean and kwargs["role"] == Role.WORKER:
                        ready.wait()
                    result = execute(provider, request, **kwargs)
                    if not clean and kwargs["role"] == Role.WORKER and result.ok:
                        link = request.working_dir / entry
                        if not link.exists():
                            link.parent.mkdir(parents=True, exist_ok=True)
                            if link.name == "hard":
                                os.link(outside, link)
                            else:
                                link.symlink_to(outside)
                    return result

                if entry.endswith("/link"):
                    probe = self.root / "link-probe"
                    try:
                        probe.symlink_to(outside)
                    except OSError as exc:
                        if getattr(exc, "winerror", None) == 1314:
                            self.skipTest("Creating symbolic links requires permission")
                        raise
                    probe.unlink()
                job = work.submit(None, self.data(mode="council", folder="source"))
                with patch.object(work.engine, "_safe_execute_adapter", side_effect=execute_worker):
                    work._run(work._claim())
                result = work.get(job["id"])
                stage = work_workspace(work.engine, job["id"], "team")
                roles = [(call.env_overrides or {}).get("OKSOKO_MANAGED_ROLE", "director") for adapter in self.adapters
                         for call in adapter.calls if call.working_dir == stage]
                if clean:
                    self.assertEqual(result["status"], "succeeded", result)
                    self.assertCountEqual(roles, ["worker", "worker", "director"])
                else:
                    self.assertEqual(roles, ["worker"])
                    self.assertEqual(result["status"], "failed", result)
                    self.assertEqual(result["error"], translate("tr", "error.folder_context_changed"))
                    self.assertIsNone(result["result"])
                    self.assertIsNone(work.completed_stage(job["id"], "team"))
                    self.assertEqual(result["metrics"], [])

    def test_folder_stage_refuses_failover_after_a_link_is_left(self):
        projects = self.root / "projects"
        selected = projects / "source"
        selected.mkdir(parents=True)
        (selected / "context.txt").write_text("Context", encoding="utf-8")
        outside = self.root / "outside.txt"
        outside.write_text("Outside context", encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(projects)}))

        def answer(request, attempt):
            if request.working_dir.name == "watch" and request.attempt_number == 1:
                return FakeScriptStep(returncode=1, stderr="Rate limit exceeded")
            return checked_answer(request, attempt)

        for changed in (False, True):
            with self.subTest(changed=changed):
                self.paths = resolve_paths(self.root / str(changed))
                adapters = [FakeAdapter(name, dynamic_handler=answer) for name in ("one", "two")]
                work = self.make_service(providers=adapters)
                work.engine.config.max_retries = 1
                execute = work.engine._safe_execute_adapter

                def execute_and_change_copy(provider, request, **kwargs):
                    result = execute(provider, request, **kwargs)
                    if changed and request.working_dir.name == "watch" and request.attempt_number == 1:
                        os.link(outside, request.working_dir / "project" / "hard")
                    return result

                job = work.submit(None, self.data(mode="shadow", folder="source"))
                with patch.object(work.engine, "_safe_execute_adapter", side_effect=execute_and_change_copy):
                    work._run(work._claim())
                result = work.get(job["id"])
                stage = work_workspace(work.engine, job["id"], "watch")
                attempts = [call.attempt_number for adapter in adapters for call in adapter.calls
                            if call.working_dir == stage]
                if changed:
                    self.assertEqual(attempts, [1])
                    self.assertEqual(result["status"], "failed", result)
                    self.assertEqual(result["error"], translate("tr", "error.folder_context_changed"))
                    self.assertIsNone(result["result"])
                    self.assertIsNone(work.completed_stage(job["id"], "watch"))
                    self.assertEqual(result["metrics"], [])
                else:
                    self.assertCountEqual(attempts, [1, 2])
                    self.assertEqual(result["status"], "succeeded", result)

    def test_folder_catalog_requires_authentication_and_stays_inside_root(self):
        projects = self.root / "projects"
        (projects / "visible" / "nested").mkdir(parents=True)
        (projects / ".hidden").mkdir()
        (projects / "escape").symlink_to(self.root, target_is_directory=True)
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(projects)}))
        work = self.make_service()
        with web_fixture.WebConversationsTests.serve(self, work.engine) as server:
            request = web_fixture.WebConversationsTests.request
            self.assertEqual(request(server, "GET", "/api/work/folders", auth=False)[0], 401)
            payload = request(server, "GET", "/api/work/folders")[1]
            self.assertEqual(payload, {"parent": "", "folders": [{"name": "visible", "path": "visible"}]})
            payload = request(server, "GET", "/api/work/folders?parent=visible")[1]
            self.assertEqual(payload["folders"], [{"name": "nested", "path": "visible/nested"}])
            self.assertEqual(request(server, "GET", "/api/work/folders?parent=..")[0], 400)
            self.assertEqual(request(server, "GET", "/api/work/folders?parent=escape")[0], 400)

    def test_a_repeated_request_finds_its_job_before_its_folder_is_checked(self):
        projects = self.root / "projects"
        (projects / "source").mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(projects)}))
        work = self.make_service(providers=self.adapters[:1])
        data = self.data(folder="source")
        job = work.submit(None, data)
        (projects / "source").rename(projects / "moved")
        with self.assertRaises(ConversationError) as caught:
            work.submit(None, data)
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "work_request_unconfirmed"))
        self.assertIn("job list", translate_service_text("en", str(caught.exception)))
        self.assertIn("İş listesine", translate_service_text("tr", str(caught.exception)))
        # A request that never arrived is refused as before.
        with self.assertRaises(ConversationError) as caught:
            work.submit(None, {**data, "request_id": uuid4().hex})
        self.assertEqual((caught.exception.status, caught.exception.code), (400, None))
        (projects / "moved").rename(projects / "source")
        self.assertEqual(work.submit(None, data)["id"], job["id"])

    def test_only_a_changed_binding_at_the_same_path_keeps_the_request_id(self):
        projects = self.root / "projects"
        source = projects / "source"
        source.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(projects)}))
        work = self.make_service()
        future = datetime.now(timezone.utc) + timedelta(minutes=5)
        data = self.data(folder="source", mode="autopilot", run_at=future.isoformat())
        job = work.submit(None, data)
        source.rename(projects / "moved")
        source.mkdir()
        for changes in ({}, {"text": "Other"}, {"mode": "analysis", "run_at": None},
                        {"run_at": (future + timedelta(minutes=1)).isoformat()}, {"folder": "moved"},
                        {"attachment": {"name": "source.txt", "text": "Other"}}):
            with self.subTest(changes=changes):
                with self.assertRaises(ConversationError) as caught:
                    work.submit(None, {**data, **changes})
                self.assertEqual(caught.exception.status, 409)
                self.assertEqual(caught.exception.code, None if changes else "work_request_unconfirmed")
        self.assertEqual([item["id"] for item in work.list()], [job["id"]])

    def test_only_the_owner_can_close_a_settled_folder_job_after_clearing_the_chat(self):
        projects = self.root / "projects"
        (projects / "source").mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(projects)}))
        work = self.make_service()
        project = work.engine.init_project(projects / "source", allowed_providers=["one"])
        for status in ("blocked", "needs_review"):
            with self.subTest(status=status):
                job = work.submit(None, self.data(folder="source"), owner_scope="owner",
                                  owner_project_id=project.project_id)
                key = job["id"]
                copy = work_workspace(work.engine, key, "snapshot")
                for directory in (copy.parent.parent, copy.parent, copy):
                    _private_directory(directory)
                work.progress(key, "plan", status)
                with work.conversations._database() as db:
                    db.execute("UPDATE panel_work SET status = ?, result = 'Kept' WHERE id = ?", (status, key))
                work.conversations.clear_memory(None, job["chat_id"])
                with self.assertRaises(ConversationError):
                    work.cancel(key, owner_scope="other")
                self.assertTrue(copy.exists())
                before = work.get(key)
                self.assertTrue(before["cancelable"])
                self.assertTrue(before["deletes_folder_copy"])
                after = work.cancel(key, owner_scope="owner", delete_copy=True)
                self.assertEqual((after["status"], after["result"]), ("canceled", "Kept"))
                self.assertEqual(after["steps"], before["steps"])
                self.assertFalse(after["cancelable"])
                self.assertFalse(copy.parent.exists())

    def test_a_stale_cancel_button_cannot_delete_a_settled_folder_copy(self):
        panel = web_fixture.WebConversationsTests
        self.engine = self.make_service().engine
        server = panel.history_panel(self)
        work = server.work
        work.folders.root = self.root / "projects"
        (work.folders.root / "source").mkdir(parents=True)
        for status in ("blocked", "needs_review"):
            with self.subTest(status=status):
                job = work.submit(None, self.data(folder="source"))
                path = f"/api/work/{job['id']}/cancel"
                copy = work_workspace(work.engine, job["id"], "snapshot").parent
                copy.mkdir(parents=True)
                self.assertNotIn("deletes_folder_copy", job)
                with work.conversations._database() as db:
                    db.execute("UPDATE panel_work SET status = ? WHERE id = ?", (status, job["id"]))
                for body in ({"delete_copy": 1}, {"delete_copy": False}, {"delete_copy": True, "extra": True}):
                    self.assertEqual(panel.history_request(server, "POST", path, body)[0], 400)
                self.assertEqual(panel.history_request(server, "POST", path, {})[0], 409)
                latest = work.get(job["id"])
                self.assertEqual((latest["status"], latest["private_copy"]), (status, str(copy)))
                self.assertTrue(latest["deletes_folder_copy"])
                code, data = panel.history_request(server, "POST", path, {"delete_copy": True})
                self.assertEqual((code, data["job"]["status"], data["job"]["private_copy"]), (200, "canceled", None))
                self.assertFalse(copy.exists())

    def test_telegram_does_not_close_a_folder_job_that_settled_after_selection(self):
        projects = self.root / "projects"
        (projects / "source").mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(projects)}))
        work = self.make_service()
        job = work.submit(None, self.data(folder="source"))
        link = {"conversation_id": job["chat_id"], "owner_scope": None, "work_job_id": job["id"]}
        thread = dict(user_id=1, chat_id=1, message_id=1, update_id=None, bot_binding="fixture")
        with patch.object(work, "_thread_link", return_value=link):
            selection = work._thread_jobs(link)
            self.assertEqual(selection[1], [job["id"]])
            with work.conversations._database() as db:
                db.execute("UPDATE panel_work SET status = 'needs_review' WHERE id = ?", (job["id"],))
            self.assertEqual(work.telegram_status(**thread)["cancelable"], [])
            with patch.object(work, "_thread_jobs", return_value=selection):
                self.assertEqual(work.telegram_cancel(**thread)["canceled"], [])
            self.assertEqual(work.get(job["id"])["status"], "needs_review")

    def test_recovery_removes_only_ended_folder_copies_and_does_not_wait_for_a_locked_one(self):
        projects = self.root / "projects"
        (projects / "source").mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(projects)}))
        work = self.make_service()
        copies = {}
        for status in ("succeeded", "failed", "canceled", "paused_quota", "needs_review", "queued"):
            job = work.submit(None, self.data(folder="source"))
            with work.conversations._database() as connection:
                connection.execute("UPDATE panel_work SET status = ? WHERE id = ?", (status, job["id"]))
            directory = work_workspace(work.engine, job["id"], "snapshot")
            directory.mkdir(parents=True)
            record_private_workspace(work, job["id"], directory.parent)
            copies[status] = directory.parent

        remove = shutil.rmtree

        def locked(path, **options):
            if os.path.samestat(os.lstat(path, dir_fd=options.get("dir_fd")), copies["failed"].lstat()):
                raise PermissionError
            remove(path, **options)

        with patch("shutil.rmtree", locked):
            self.assertFalse(work._recover())
        self.assertFalse(copies["succeeded"].exists())
        self.assertFalse(copies["canceled"].exists())
        self.assertTrue(copies["failed"].exists())
        self.assertFalse(work._recover())
        self.assertFalse(copies["failed"].exists())
        for status in ("paused_quota", "needs_review", "queued"):
            self.assertTrue(copies[status].exists())

    def test_cancel_retries_a_leftover_copy_without_changing_the_result(self):
        work = self.make_service()
        work.folders.root = self.root / "projects"
        (work.folders.root / "source").mkdir(parents=True)
        reader = WorkService(ConversationService(work.engine, read_only=True))
        self.addCleanup(reader.close)
        for status in ("succeeded", "failed", "canceled"):
            with self.subTest(status=status):
                key = work.submit(None, self.data(folder="source"))["id"]
                copy = work_workspace(work.engine, key, "snapshot").parent
                copy.mkdir(parents=True)
                self.assertIsNone(reader.get(key)["private_copy"])
                with work.conversations._database() as db:
                    db.execute("UPDATE panel_work SET status = ?, result = 'Kept' WHERE id = ?", (status, key))
                self.assertFalse(work._recover())
                self.assertTrue(copy.exists())
                before = reader.get(key)
                self.assertEqual(before["private_copy"], str(copy))
                self.assertTrue(before["cancelable"])
                self.assertIn(str(copy), [job["private_copy"] for job in reader.list()])
                # A view that did not show the copy sends no confirmation for it.
                self.assertEqual(work.cancel(key, delete_copy=False), before)
                self.assertTrue(copy.exists())
                after = work.cancel(key, delete_copy=True)
                self.assertEqual(after, {**before, "private_copy": None, "cancelable": False})
                self.assertFalse(copy.exists())

    def test_repeating_cancel_does_not_confirm_removal_of_an_unrecorded_copy(self):
        work = self.make_service()
        work.folders.root = self.root / "projects"
        (work.folders.root / "source").mkdir(parents=True)
        key = work.submit(None, self.data(folder="source"))["id"]
        copy = work_workspace(work.engine, key, "snapshot").parent
        copy.mkdir(parents=True)
        (copy / "file").write_bytes(b"keep")
        with work.conversations._database() as db:
            db.execute("UPDATE panel_work SET status = 'paused_quota' WHERE id = ?", (key,))
        for _ in range(2):
            job = work.cancel(key)
            self.assertEqual((job["status"], job["private_copy"]), ("canceled", str(copy)))
            self.assertEqual((copy / "file").read_bytes(), b"keep")
        self.assertIsNone(work.cancel(key, delete_copy=True)["private_copy"])
        self.assertFalse(copy.exists())

    def test_cancel_removes_only_recorded_copies_of_blocked_jobs_by_default(self):
        work = self.make_service()
        work.folders.root = self.root / "projects"
        (work.folders.root / "source").mkdir(parents=True)
        for recorded in (False, True):
            with self.subTest(recorded=recorded):
                key = work.submit(None, self.data(folder="source"))["id"]
                copy = work_workspace(work.engine, key, "snapshot")
                copy.mkdir(parents=True)
                if recorded:
                    record_private_workspace(work, key, copy.parent)
                with work.conversations._database() as db:
                    db.execute("UPDATE panel_work SET status = 'blocked' WHERE id = ?", (key,))
                job = work.cancel(key)
                self.assertEqual(job["status"], "canceled")
                self.assertEqual(job["private_copy"], None if recorded else str(copy.parent))
                self.assertEqual(copy.parent.exists(), not recorded)

    def test_a_damaged_private_directory_record_does_not_block_other_cleanup(self):
        service = self.make_service()
        service.folders.root = self.root / "projects"
        (service.folders.root / "source").mkdir(parents=True)
        copies = {}
        for name in ("damaged", "deep", "valid"):
            key = service.submit(None, self.data(name, folder="source"))["id"]
            copy = work_workspace(service.engine, key, "snapshot").parent
            copy.mkdir(parents=True)
            record_private_workspace(service, key, copy)
            copies[name] = copy
            with service.conversations._database() as db:
                db.execute("UPDATE panel_work SET status = 'failed' WHERE id = ?", (key,))
                if name == "damaged":
                    db.execute("UPDATE panel_work_stages SET result = CAST(x'ff' AS TEXT) WHERE work_id = ?", (key,))
        remove = shutil.rmtree

        def nested(path, **options):
            if os.path.samestat(os.lstat(path, dir_fd=options.get("dir_fd")), copies["deep"].lstat()):
                raise RecursionError
            remove(path, **options)

        with patch("shutil.rmtree", nested):
            self.assertFalse(service._recover())
        self.assertTrue(copies["damaged"].exists())
        self.assertTrue(copies["deep"].exists())
        self.assertFalse(copies["valid"].exists())

    def test_resuming_older_jobs_records_their_private_directories_before_reusing_them(self):
        service = self.make_service(providers=self.adapters[:1])
        service.folders.root = self.root / "projects"
        (service.folders.root / "source").mkdir(parents=True)
        (service.folders.root / "source/context.txt").write_text("Context", encoding="utf-8")
        attachment = {
            "name": "sample.png", "media_type": "image/png", "data": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAAB",
        }
        for stage, fields, name, saved, registered in (
            ("watch", {"folder": "source"}, "file.txt", False, True),
            ("watch", {"folder": "source"}, "file.txt", True, True),
            ("image", {"attachment": attachment}, "attachment.png", False, True),
            ("watch", {"folder": "source"}, "file.txt", False, False),
        ):
            with self.subTest(stage=stage, saved=saved, registered=registered):
                job = service.submit(None, self.data(mode="shadow", **fields))
                key = job["id"]
                left = work_workspace(service.engine, key, stage) / name
                for directory in (left.parents[2], left.parents[1], left.parent):
                    _private_directory(directory)
                left.write_bytes(b"left")
                identity = _directory_identity(left.parent.parent.lstat())
                if registered:
                    service.engine.init_project(left.parent, allowed_providers=["one"], auto_resume=False,
                                                workspace_type=WorkspaceType.GENERAL_CHAT)
                if saved:
                    service.save_stage(key, stage, {
                        "director_provider": "one", "task_id": "saved", "output": "Saved answer",
                        "worker_results": [], "complete": True,
                    })
                with service.conversations._database() as db:
                    db.execute("UPDATE panel_work SET status = 'paused_quota' WHERE id = ?", (key,))
                service.resume(key)
                shown = self.execute(service, job)["private_copy"]
                if registered:
                    self.assertEqual(service.completed_stage(key, WORKSPACE_IDENTITY_STAGE), {"identity": identity})
                    self.assertFalse((left.parent.parent if stage == "watch" else left).exists())
                else:
                    # Nothing shows that this installation made the directory, for example after a restore.
                    self.assertEqual(service.completed_stage(key, WORKSPACE_IDENTITY_STAGE), {"identity": None})
                    self.assertEqual((left.read_bytes(), shown), (b"left", str(left.parent.parent)))

    def test_later_stages_cannot_claim_a_directory_that_held_a_foreign_file(self):
        service = self.make_service()
        service.folders.root = self.root / "projects"
        (service.folders.root / "source").mkdir(parents=True)
        (service.folders.root / "source/context.txt").write_bytes(b"Context")
        job = service.submit(None, self.data(folder="source"))
        directory = work_workspace(service.engine, job["id"], "plan").parent
        _private_directory(directory.parent)
        _private_directory(directory)
        (directory / "foreign").write_bytes(b"keep")
        result = self.execute(service, job)
        self.assertTrue({"plan", "team"} <= {step["phase"] for step in result["steps"]})
        self.assertEqual(result["private_copy"], str(directory))
        self.assertEqual((directory / "foreign").read_bytes(), b"keep")

    @unittest.skipIf(os.name == "nt", "Symbolic links need a privilege")
    def test_a_link_to_a_registered_stage_does_not_prove_the_directory_around_it(self):
        service = self.make_service()
        service.submit(None, self.data())
        job = service._claim()
        stage = work_workspace(service.engine, job["id"], "plan")
        for directory in (stage.parents[1], stage.parent, stage):
            _private_directory(directory)
        service.engine.init_project(stage, allowed_providers=["one"], auto_resume=False,
                                    workspace_type=WorkspaceType.GENERAL_CHAT)
        moved = stage.parent.rename(stage.parent.with_name("moved"))
        _private_directory(stage.parent)
        stage.symlink_to(moved / "plan")
        WorkExecution(service, job)._workspace("team")
        self.assertEqual(service.completed_stage(job["id"], WORKSPACE_IDENTITY_STAGE), {"identity": None})

    def test_a_job_stopped_before_its_directory_is_recorded_has_no_private_data(self):
        service = self.make_service()
        service.folders.root = self.root / "projects"
        (service.folders.root / "source").mkdir(parents=True)
        (service.folders.root / "source/context.txt").write_text("Context", encoding="utf-8")
        service.submit(None, self.data(folder="source"))
        execution = WorkExecution(service, service._claim())
        with patch.object(service, "save_stage", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            execution._workspace("watch", include_folder=True)
        job_dir = work_workspace(service.engine, execution.job_id, "watch").parent
        self.assertFalse((job_dir / "snapshot").exists())
        self.assertFalse((job_dir / "watch/project").exists())

    def test_a_folder_copy_that_cannot_be_checked_is_still_reported(self):
        work = self.make_service()
        work.folders.root = self.root / "projects"
        (work.folders.root / "source").mkdir(parents=True)
        key = work.submit(None, self.data(folder="source"))["id"]
        with work.conversations._database() as db:
            db.execute("UPDATE panel_work SET status = 'failed' WHERE id = ?", (key,))
        copy = work_workspace(work.engine, key, "snapshot").parent
        lstat = os.lstat
        for error, reported in ((PermissionError, True), (FileNotFoundError, False), (NotADirectoryError, False)):
            def check(path, *args, **options):
                if Path(path) == copy:
                    raise error("fixture")
                return lstat(path, *args, **options)

            with self.subTest(error=error), patch("os.lstat", check):
                self.assertEqual(work.get(key)["private_copy"], str(copy) if reported else None)

    def test_cancel_removes_the_copy_of_a_job_that_stopped_before_its_first_step(self):
        work = self.make_service()
        work.folders.root = self.root / "projects"
        (work.folders.root / "source").mkdir(parents=True)
        for phase, status in ((None, "interrupted"), ("plan", "canceled")):
            with self.subTest(phase=phase):
                key = work.submit(None, self.data(folder="source"))["id"]
                copy = work_workspace(work.engine, key, "snapshot").parent
                copy.mkdir(parents=True)
                if phase is not None:
                    record_private_workspace(work, key, copy)
                with work.conversations._database() as db:
                    db.execute("UPDATE panel_work SET status = 'interrupted', phase = ? WHERE id = ?", (phase, key))
                job = work.cancel(key, delete_copy=True) if phase is None else work.cancel(key)
                self.assertEqual((job["status"], job["private_copy"]), (status, None))
                self.assertFalse(copy.exists())

    def test_a_link_in_place_of_the_private_workspaces_keeps_the_folder_copy_behind_it(self):
        work = self.make_service()
        work.folders.root = self.root / "projects"
        (work.folders.root / "source").mkdir(parents=True)
        root = work.engine.paths.conversation_workspace_dir
        backup = self.root / "backup"
        for status in ("canceled", "failed"):
            with self.subTest(status=status):
                key = work.submit(None, self.data(folder="source"))["id"]
                copy = work_workspace(work.engine, key, "snapshot")
                copy.mkdir(parents=True)
                record_private_workspace(work, key, copy.parent)
                (copy / "file").write_bytes(b"keep")
                root.rename(backup)
                try:
                    root.symlink_to(backup, target_is_directory=True)
                except OSError as exc:
                    self.skipTest(str(exc))
                with work.conversations._database() as db:
                    db.execute("UPDATE panel_work SET status = ? WHERE id = ?", (status, key))
                work._cleanup_stopped_jobs()
                self.assertEqual(work.cancel(key)["private_copy"], str(copy.parent))
                self.assertEqual((backup / copy.parent.name / "snapshot/file").read_bytes(), b"keep")
                root.unlink()
                backup.rename(root)
                self.assertIsNone(work.cancel(key)["private_copy"])
                self.assertFalse(copy.parent.exists())

    def test_an_image_left_by_a_stopped_job_is_removed_in_every_state_that_does_not_use_it(self):
        work = self.make_service()
        image = (Path(__file__).parents[1] / "src/oksoko/assets/oksoko-symbol-transparent.png").read_bytes()
        attachment = {"name": "image.png", "data": base64.b64encode(image).decode(), "media_type": "image/png"}
        for status, error, used in (
            ("needs_review", None, False), ("blocked", None, False), ("interrupted", None, False),
            ("needs_review", _RECOVERY_RUNNING, True), ("needs_review", _RECOVERY_CANCELING, True),
            ("running", None, True), ("canceling", None, True), ("queued", None, True),
        ):
            with self.subTest(status=status, error=error):
                key = work.submit(None, self.data(attachment=attachment))["id"]
                left = work_workspace(work.engine, key, "image") / "attachment.png"
                left.parent.mkdir(parents=True)
                record_private_workspace(work, key, left.parent.parent)
                left.write_bytes(b"left")
                with work.conversations._database() as db:
                    db.execute("UPDATE panel_work SET status = ?, error = ?, phase = 'image' WHERE id = ?",
                               (status, error, key))
                work._cleanup_stopped_jobs()
                self.assertEqual(left.exists(), used)

    def test_a_job_names_the_checkouts_that_an_earlier_version_left_outside_its_copy(self):
        work = self.make_service()
        work.folders.root = self.root / "projects"
        (work.folders.root / "source").mkdir(parents=True)
        keys = [work.submit(None, self.data(name, folder="source"))["id"] for name in ("one", "two")]
        places = {}
        for key in keys:
            stage = work_workspace(work.engine, key, "plan")
            for directory in (stage.parent.parent, stage.parent, stage):
                _private_directory(directory)
            project = work.engine.init_project(stage, allowed_providers=["one"])
            older = places[key] = work.engine.paths.worktrees_dir / project.project_id
            for name, path in (("kept", older / f"{key}-kept"), ("gone", older / f"{key}-gone"),
                               ("inside", stage.with_name("plan-checkouts") / "task")):
                session = work.engine.store.create_director_session(project.project_id, "one", Mode.SOLO)
                task, _ = work.engine.store.create_task(
                    project_id=project.project_id, session_id=session.session_id, director_provider="one",
                    assigned_provider="one", role=Role.DIRECTOR, mode=Mode.SOLO, description=name,
                    working_dir=str(stage),
                )
                with closing(sqlite3.connect(work.engine.store.db_path)) as db, db:
                    db.execute("UPDATE tasks SET worktree_path = ? WHERE task_id = ?", (str(path), task.task_id))
                if name != "gone":
                    path.mkdir(parents=True)
                work.engine.store.release_session(session.session_id)
            with work.conversations._database() as db:
                db.execute("UPDATE panel_work SET status = 'needs_review' WHERE id = ?", (key,))
        for key in keys:
            kept = places[key] / f"{key}-kept"
            (kept / "sample").write_bytes(b"keep")
            self.assertEqual(work.get(key)["older_copy_bytes"], [4])
            (kept / "sample").unlink()
            self.assertEqual(work.get(key)["older_copies"], [str(kept)])
            self.assertEqual(work.cancel(key)["older_copies"], [str(kept)])
            self.assertTrue(kept.exists())
            kept.rmdir()
            self.assertEqual(work.get(key)["older_copies"], [])

    def test_runner_retries_a_locked_copy_after_the_next_job_even_if_history_was_busy(self):
        work = self.make_service()
        work.folders.root = self.root / "projects"
        (work.folders.root / "source").mkdir(parents=True)
        key = work.submit(None, self.data(folder="source"))["id"]
        copy = work_workspace(work.engine, key, "snapshot").parent
        copy.mkdir(parents=True)
        record_private_workspace(work, key, copy)
        work.submit(None, self.data())
        run, database = work._run, work.conversations._database
        busy = False

        def connect():
            nonlocal busy
            if busy:
                busy = False
                raise ConversationError(409, "Busy", code="chat_busy")
            return database()

        def finish(job):
            nonlocal busy
            if job["id"] == key:
                with patch("oksoko.work.remove_folder_copy"):
                    run(job)
                busy = True
            else:
                self.assertTrue(copy.exists())
                run(job)
                work._stop.set()

        with patch.object(work, "_run", finish), patch.object(work.conversations, "_database", connect), \
                patch.object(WorkExecution, "run", return_value=("Kept", [])):
            work._serve()
        self.assertFalse(copy.exists())
        self.assertEqual(work.get(key)["result"], "Kept")

    def test_a_job_that_stopped_before_its_first_step_and_a_left_image_are_removed(self):
        projects = self.root / "projects"
        (projects / "source").mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(projects)}))
        work = self.make_service(providers=self.adapters[:1])
        image = (Path(__file__).parents[1] / "src/oksoko/assets/oksoko-symbol-transparent.png").read_bytes()
        attachment = {"name": "image.png", "data": base64.b64encode(image).decode(), "media_type": "image/png"}
        jobs = {}
        for name, status, folder in (("copied", "running", "source"), ("ended", "failed", None),
                                     ("waiting", "paused_quota", None)):
            extra = {"folder": folder} if folder else {}
            jobs[name] = work.submit(None, self.data(name, attachment=attachment, **extra))
            with work.conversations._database() as connection:
                connection.execute("UPDATE panel_work SET status = ? WHERE id = ?", (status, jobs[name]["id"]))
            left = work_workspace(work.engine, jobs[name]["id"], "image") / "attachment.png"
            for directory in (left.parents[2], left.parents[1], left.parent):
                _private_directory(directory)
            record_private_workspace(work, jobs[name]["id"], left.parent.parent)
            left.write_bytes(b"left")
        # A kill after the folder was copied and before the first step leaves no phase.
        copy = work_workspace(work.engine, jobs["copied"]["id"], "snapshot")
        copy.mkdir(parents=True)
        self.assertFalse(work._recover())
        self.assertEqual(work.get(jobs["copied"]["id"])["status"], "interrupted")
        self.assertFalse(copy.parent.exists())
        self.assertFalse((work_workspace(work.engine, jobs["ended"]["id"], "image") / "attachment.png").exists())
        waiting = work_workspace(work.engine, jobs["waiting"]["id"], "image") / "attachment.png"
        self.assertFalse(waiting.exists())
        self.assertTrue(waiting.parent.exists())
        waiting.write_bytes(b"left")
        self.assertEqual(work.cancel(jobs["waiting"]["id"])["status"], "canceled")
        self.assertFalse(waiting.exists())
        waiting.write_bytes(b"left")
        # A saved image stage skips the request, but not the removal of the image.
        with work.conversations._database() as connection:
            connection.execute("UPDATE panel_work SET status = 'queued' WHERE id = ?", (jobs["waiting"]["id"],))
        execution = WorkExecution(work, work._claim())
        work.save_stage(jobs["waiting"]["id"], "image", {"output": "Saved description"})
        execution._read_image()
        self.assertFalse(waiting.exists())
        self.assertIn("Saved description", execution.source)

    def test_damaged_saved_values_of_one_job_stop_neither_its_readers_nor_the_other_jobs(self):
        work = self.make_service(providers=self.adapters[:1])
        damaged = ("not json", "[" * 100_000 + "]" * 100_000, "{}", "[1]", '[{"phase": "plan"}]')
        jobs = []
        for steps in damaged:
            jobs.append(work.submit(None, self.data(f"Damaged steps {len(jobs)}")))
            workspace = work_workspace(work.engine, jobs[-1]["id"], "plan")
            for directory in (workspace.parent.parent, workspace.parent, workspace):
                _private_directory(directory)
            with work.conversations._database() as connection:
                connection.execute("UPDATE panel_work SET status = 'running', phase = 'plan', steps = ? WHERE id = ?",
                                   (steps, jobs[-1]["id"]))
            self.assertEqual(work.get(jobs[-1]["id"])["steps"], [])
        broken, raising, queued = (work.submit(None, self.data(text)) for text in ("Phase", "Run", "Queued"))
        with work.conversations._database() as connection:
            # A phase that names no stage makes the recovery of this job fail.
            connection.execute("UPDATE panel_work SET status = 'running', phase = 7 WHERE id = ?", (broken["id"],))
        claim, run = WorkService._claim, WorkService._run

        def claim_or_stop(own):
            claimed = claim(own)
            if claimed is None:
                own._stop.set()
                own._wake.set()
            return claimed

        def damaged_run(own, job):
            if job["id"] == raising["id"]:
                raise KeyError("damaged")
            run(own, job)

        with patch.object(WorkService, "_claim", claim_or_stop), patch.object(WorkService, "_run", damaged_run):
            work._serve()
        for job in (*jobs, queued):
            self.assertEqual(work.get(job["id"])["status"], "succeeded", job["text"])
        for job in (broken, raising):
            self.assertEqual((work.get(job["id"])["status"], work.get(job["id"])["error"]),
                             ("needs_review", translate_service_text("tr", _RECOVERY_REVIEW)))

    def test_a_damaged_check_list_or_folder_hides_neither_the_job_nor_the_list(self):
        work = self.make_service(providers=self.adapters[:1])
        damaged = (("verification", "not json"), ("verification", "[1]"), ("verification", "{}"),
                   ("folder", "not json"), ("folder", "[]"), ("folder", '{"path": 7}'), ("folder", "null"))
        jobs = [work.submit(None, self.data(f"Compare option {index}")) for index in range(len(damaged))]
        intact = work.submit(None, self.data("Intact"))
        folderless = {intact["id"]} | {job["id"] for job, (column, _) in zip(jobs, damaged) if column != "folder"}
        with work.conversations._database() as connection:
            for job, (column, value) in zip(jobs, damaged):
                connection.execute(f"UPDATE panel_work SET {column} = ? WHERE id = ?", (value, job["id"]))
        listed = {job["id"]: job for job in work.list()}
        for job, (column, value) in zip(jobs, damaged):
            with self.subTest(column=column, value=value):
                self.assertEqual(work.get(job["id"])[column], [] if column == "verification" else None)
                self.assertEqual(listed[job["id"]][column], [] if column == "verification" else None)
        # A damaged folder cannot show which project the job belongs to.
        self.assertEqual({job["id"] for job in work.list(project_id="fixture-project")}, folderless)
        # Nor does such a job run without its folder.
        for job, (column, value) in zip(jobs, damaged):
            if column == "folder":
                with work.conversations._database() as connection:
                    row = dict(connection.execute("SELECT * FROM panel_work WHERE id = ?", (job["id"],)).fetchone())
                work._run(row)
                self.assertEqual(work.get(job["id"])["status"], "failed", value)
        self.assertEqual(self.adapters[0].calls, [])

    def test_the_panel_starts_shared_work_once_the_history_can_be_used(self):
        work = self.make_service(providers=self.adapters[:1])
        create, created = WorkService.__init__, []

        def busy_first(service, *args, then=None, **options):
            created.append(service)
            if len(created) == 1:
                raise ConversationError(503, "busy", retryable=True)
            create(service, *args, **options)
            if then is not None:
                then()

        with patch.object(WorkService, "__init__", busy_first), patch("oksoko.web.WORK_START_RETRY_SECONDS", 0):
            server = PanelServer(work.engine)
            try:
                server._work_starter.join(10)
                self.assertFalse(server._work_starter.is_alive())
                self.assertIs(server.work, created[1])
                self.assertIs(server.onboarding.folders, server.work.folders)
                self.assertTrue(server.work._thread.is_alive())
            finally:
                server.server_close()
        self.assertFalse(created[1]._thread.is_alive())

        # The end of the server stops a retry that waits, and closes a service that it created meanwhile.
        for closing_while_created in (False, True):
            with self.subTest(closing_while_created=closing_while_created):
                created.clear()
                started, servers = threading.Event(), []

                def busy_or_closing(service, *args, **options):
                    if created and closing_while_created:
                        self.assertTrue(started.wait(10))
                        busy_first(service, *args, then=servers[0].server_close, **options)
                    else:
                        created.append(service)
                        raise ConversationError(503, "busy", retryable=True)

                delay = 0 if closing_while_created else 3600
                with patch.object(WorkService, "__init__", busy_or_closing), \
                        patch("oksoko.web.WORK_START_RETRY_SECONDS", delay):
                    server = PanelServer(work.engine)
                    servers.append(server)
                    started.set()
                    if not closing_while_created:
                        server.server_close()
                    server._work_starter.join(10)
                self.assertFalse(server._work_starter.is_alive())
                self.assertIsNone(server.work)
                if closing_while_created:
                    self.assertTrue(created[1]._stop.is_set())
                    self.assertIsNone(created[1]._thread.ident)

    def test_clearing_a_chat_waits_for_work_that_continues_after_a_restart(self):
        work = self.make_service(providers=self.adapters[:1])

        def job(status, phase, error):
            item = work.submit(None, self.data())
            with work.conversations._database() as connection:
                connection.execute("UPDATE panel_work SET status = ?, phase = ?, error = ? WHERE id = ?",
                                   (status, phase, error, item["id"]))
            return work.get(item["id"])

        def clear(item):
            work.conversations.clear_memory(None, item["chat_id"])

        # These jobs end at the next start of the panel.
        for item in (job("interrupted", None, None), job("needs_review", "plan", _RECOVERY_REVIEW)):
            self.assertFalse(item["cancelable"])
            clear(item)
        running = job("running", "plan", None)
        self.assertTrue(running["cancelable"])
        self.assertFalse(work.cancel(running["id"])["cancelable"])
        for status, error in (("interrupted", None), ("needs_review", _RECOVERY_RUNNING)):
            with self.subTest(status=status):
                item = job(status, "plan", error)
                self.assertTrue(item["cancelable"])
                with self.assertRaises(ConversationError) as caught:
                    clear(item)
                self.assertEqual(caught.exception.status, 409)
                self.assertIn("Cancel the job", str(caught.exception))
                self.assertIn("iptal edin", translate_service_text("tr", str(caught.exception)))
                canceled = work.cancel(item["id"])
                self.assertFalse(canceled["cancelable"])
                if status == "interrupted":
                    self.assertEqual(canceled["status"], "canceled")
                    clear(item)
                else:
                    # Recovery ends the job as canceled when Core no longer runs its step.
                    self.assertEqual((canceled["status"], canceled["error"]), ("needs_review", _RECOVERY_CANCELING))
                    with self.assertRaises(ConversationError):
                        clear(item)
        self.assertEqual(self.adapters[0].calls, [])

    def test_a_job_whose_end_a_busy_history_did_not_take_ends_without_another_call(self):
        projects = self.root / "projects"
        (projects / "source").mkdir(parents=True)
        (projects / "source" / "README.md").write_text("Folder context.", encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(projects)}))
        work = self.make_service(providers=self.adapters[:1])
        connect = sqlite3.connect
        # Only the write of the end fails at once instead of waiting for the lock.
        at_once = patch("oksoko.conversation.sqlite3.connect",
                        lambda *args, **options: connect(*args, **{"timeout": 0, **options}))
        holder = self.enterContext(closing(connect(work.conversations._history_dir / "history.db",
                                                   isolation_level=None)))
        execute, run, claim = WorkExecution.run, WorkService._run, WorkService._claim
        runs, calls = [], []

        def execute_then_lock(execution):
            result = execute(execution)
            if len(runs) == 1:
                if canceling:
                    holder.execute("UPDATE panel_work SET status = 'canceling' WHERE id = ?", (execution.job_id,))
                at_once.start()
                holder.execute("BEGIN EXCLUSIVE")  # Another process takes the history before the end is written.
            return result

        def run_then_free(own, job):
            runs.append(job["id"])
            try:
                run(own, job)
            finally:
                if holder.in_transaction:
                    holder.execute("ROLLBACK")
                    at_once.stop()
                    calls.append(len(self.adapters[0].calls))
                    self.assertTrue(work_workspace(work.engine, job["id"], "snapshot").exists())
                own._wake.set()

        def claim_or_stop(own):
            claimed = claim(own)
            if claimed is None:
                own._stop.set()
                own._wake.set()
            return claimed

        self.enterContext(patch.object(WorkExecution, "run", execute_then_lock))
        self.enterContext(patch.object(WorkService, "_run", run_then_free))
        self.enterContext(patch.object(WorkService, "_claim", claim_or_stop))
        for canceling in (False, True):
            with self.subTest(canceling=canceling):
                runs.clear()
                work._stop.clear()
                job = work.submit(None, self.data(folder="source"))
                work._serve()
                latest = work.get(job["id"])
                self.assertEqual(latest["status"], "canceled" if canceling else "succeeded", latest)
                self.assertEqual(latest["result"], None if canceling else "fixture written answer")
                self.assertEqual(len(runs), 1 if canceling else 2)
                self.assertEqual(calls[-1], len(self.adapters[0].calls))
                self.assertFalse(work_workspace(work.engine, job["id"], "snapshot").parent.exists())

    def test_a_job_that_a_busy_history_stopped_during_a_step_continues_from_what_core_kept(self):
        work = self.make_service(providers=self.adapters[:1])
        self.execute(work, work.submit(None, self.data()))
        launches = len(self.adapters[0].calls)

        def metrics(job_id):
            with work.conversations._database() as connection:
                return connection.execute("SELECT COUNT(*) FROM panel_work_metrics WHERE work_id = ?",
                                          (job_id,)).fetchone()[0]

        claim = WorkService._claim

        def claim_or_stop(own):
            claimed = claim(own)
            if claimed is None:
                own._stop.set()
                own._wake.set()
            return claimed

        self.enterContext(patch.object(WorkService, "_claim", claim_or_stop))
        busy, locked = ConversationError(409, "busy", code="chat_busy"), sqlite3.OperationalError("database is locked")
        # Where the first step stops: before anything was written, after its running state, its metrics,
        # its finished state or its saved result.
        for method, written, error in (("bind_stage", False, busy), ("record_metrics", False, busy),
                                       ("record_metrics", True, locked), ("progress", True, busy),
                                       ("save_stage", True, busy)):
            original, failures = getattr(WorkService, method), []

            def once(own, *args, original=original, method=method, written=written, error=error, failures=failures,
                     **options):
                hit = not failures and (method != "progress" or args[2] != "running")
                hit = hit and (method != "save_stage" or not args[1].endswith(":frame"))
                value = original(own, *args, **options) if written or not hit else None
                if hit:
                    failures.append(method)
                    raise error
                return value

            with self.subTest(method=method, written=written), patch.object(WorkService, method, once):
                calls = len(self.adapters[0].calls)
                job = work.submit(None, self.data())
                work._stop.clear()
                work._serve()
                latest = work.get(job["id"])
                self.assertEqual(failures, [method])
                self.assertEqual((latest["status"], latest["result"]), ("succeeded", "fixture written answer"), latest)
                self.assertEqual(len(self.adapters[0].calls) - calls, launches)
                steps = [(step["phase"], step["label"]) for step in latest["steps"]]
                self.assertEqual(len(steps), len(set(steps)))
                self.assertLessEqual(metrics(job["id"]), launches)
