"""Offline orchestration tests through the managed engine and the loopback panel."""

from __future__ import annotations

import base64
import io
import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main as cli_main
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationError, ConversationService
from oksoko.core import OksokoEngine, QuotaAdmissionDenied
from oksoko.git_utils import _run_git
from oksoko.mcp_server import OksokoMCPServer
from oksoko.models import Availability, ErrorKind, Mode, PermissionScope, QuotaSnapshot, QuotaWindow, TaskStatus
from oksoko.work import WorkService
from oksoko.work_execution import MODES, WorkExecution, _observation_delta
from oksoko.web import PanelServer
import test_web_conversations as web_fixture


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

    def execute(self, work, job):
        claimed = work._claim()
        self.assertEqual(claimed["id"], job["id"])
        work._run(claimed)
        latest = work.get(job["id"])
        self.assertEqual(latest["status"], "succeeded", latest)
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
        with self.assertRaises(ConversationError) as denied:
            work.resume(job["id"])
        self.assertEqual(denied.exception.status, 409)
        self.assertIsNone(work._claim())
        self.assertEqual(work.cancel(job["id"])["status"], "needs_review")
        stream = io.StringIO()
        with redirect_stdout(stream):
            self.assertEqual(cli_main(["--json", "work", "status", job["id"]], engine=work.engine), 0)
        self.assertEqual(json.loads(stream.getvalue())["status"], "needs_review")
        self.assertEqual(len(launches), 1)
        self.assertEqual(len(self.adapters[0].calls), 1)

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
        self.assertIn("doğrulanmış", measured["selection"])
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
        result = self.execute(work, work.submit(None, self.data(mode="tournament")))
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
