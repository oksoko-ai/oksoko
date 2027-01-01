"""Regression tests for v0.8.12 shared work tracking."""

from __future__ import annotations

import io
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from oksoko.adapters.base import AdapterDiscovery
from oksoko.adapters.claude import (
    CLAUDE_AUTH_MESSAGE,
    ClaudeAdapter,
    claude_quota_diagnostic,
)
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.cli import main as cli_main
from oksoko.config import GlobalConfig, OksokoPaths, save_global_config
from oksoko.conversation import ConversationService
from oksoko.core import OksokoEngine
from oksoko.mcp_attribution import workflow_evidence
from oksoko.mcp_server import OksokoMCPServer
from oksoko.models import (
    AgentProfile,
    Availability,
    ErrorKind,
    Mode,
    PermissionScope,
    QuotaSnapshot,
    QuotaWindow,
    RoutingPolicy,
    TaskStatus,
)
from oksoko.panel_i18n import check_catalogs, english_job, get_catalog, translate
from oksoko.adapters.registry import AdapterRegistry
from oksoko.runner import OUTPUT_TRUNCATION_MARKER
from oksoko.store import default_pid_alive
from oksoko.work import WorkService
from oksoko.work_execution import stage_key, work_workspace


def _make_engine(root: Path, providers: list[FakeAdapter]) -> OksokoEngine:
    paths = OksokoPaths(root / "cfg", root / "data", root / "state")
    save_global_config(
        paths,
        GlobalConfig(
            allowed_providers=[adapter.name for adapter in providers],
            routing_policy=RoutingPolicy.MAX_QUOTA,
            os_readonly_sandbox=False,
        ),
    )
    registry = AdapterRegistry(providers)
    return OksokoEngine(paths=paths, registry=registry)


def _verified_checks(evidence: str) -> str:
    return json.dumps({
        "checks": [
            {"passed": True, "evidence": evidence, "reason": "Grounded."},
            {"passed": True, "evidence": evidence, "reason": "Grounded."},
            {"passed": True, "evidence": evidence, "reason": "Grounded."},
        ]
    })


class ClaudeSignInProbeTests(unittest.TestCase):
    def _context(self, root: Path) -> SimpleNamespace:
        return SimpleNamespace(
            binary="/usr/bin/claude",
            cwd=root,
            env={},
            account_context="default",
            verify=lambda: None,
        )

    def test_unclear_probe_retries_once_and_recovers_on_transient_glitch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapter = ClaudeAdapter()
            ok_payload = json.dumps({
                "loggedIn": True,
                "authMethod": "claude.ai",
                "subscriptionType": "pro",
                "email": "user@example.com",
            })
            with (
                patch.object(adapter, "native_version", return_value="2.1.42"),
                patch(
                    "oksoko.adapters.claude.run_probe_cmd",
                    side_effect=[(-1, "", "Probe command timed out after 10s"), (0, ok_payload, "")],
                ) as probe,
            ):
                discovery = adapter.discover_native(self._context(root))
            self.assertEqual(probe.call_count, 2)
            self.assertIs(discovery.authenticated, True)
            self.assertEqual(discovery.billing.mode, "subscription")

    def test_persistent_probe_failure_is_unclear_not_signed_out_and_stays_safe(self) -> None:
        cases = (
            ("timeout", (-1, "", "Probe command timed out after 10s")),
            ("crash", (1, "", "segmentation fault")),
            ("empty", (0, "", "")),
            ("unparsable", (0, "{broken", "")),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapter = ClaudeAdapter()
            for name, response in cases:
                with self.subTest(case=name):
                    with (
                        patch.object(adapter, "native_version", return_value="2.1.42"),
                        patch(
                            "oksoko.adapters.claude.run_probe_cmd",
                            side_effect=[response, response],
                        ) as probe,
                    ):
                        discovery = adapter.discover_native(self._context(root))
                    self.assertEqual(probe.call_count, 2)
                    self.assertIsNone(discovery.authenticated)
                    self.assertNotIn("Not logged in", discovery.notes)
                    self.assertIn("could not be checked", discovery.notes.lower())

                    with patch.object(adapter, "discover_for", return_value=discovery):
                        snapshot = adapter.probe_quota_for(
                            expected_state_roots=(root, root, root),
                            profile=AgentProfile("claude", "claude", "claude"),
                        )
                    # Admission must stay safe (never available/unknown-admissible).
                    self.assertEqual(snapshot.availability, Availability.AUTH_REQUIRED)
                    self.assertNotEqual(snapshot.error_message, CLAUDE_AUTH_MESSAGE)
                    self.assertIn("could not be checked", (snapshot.error_message or "").lower())
                    self.assertEqual(claude_quota_diagnostic(snapshot)["state"], "probe_unclear")

    def test_clear_signed_out_report_stays_signed_out_without_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapter = ClaudeAdapter()
            logged_out = json.dumps({"loggedIn": False})
            for rc in (0, 1):
                with self.subTest(rc=rc):
                    with (
                        patch.object(adapter, "native_version", return_value="2.1.42"),
                        patch("oksoko.adapters.claude.run_probe_cmd", return_value=(rc, logged_out, "")) as probe,
                    ):
                        discovery = adapter.discover_native(self._context(root))
                    self.assertEqual(probe.call_count, 1)
                    self.assertIs(discovery.authenticated, False)
                    self.assertIn("Not logged in", discovery.notes)


class HonestReviewStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.enterContext(patch.dict(os.environ, {"OKSOKO_MANAGED": "", "OKSOKO_MANAGED_ROLE": ""}))

    def _service(self, providers: list[FakeAdapter]) -> WorkService:
        engine = _make_engine(self.root, providers)
        service = WorkService(ConversationService(engine), start=False)
        self.addCleanup(service.close)
        return service

    def test_council_missing_optional_reviews_carry_real_reason_and_stay_visible(self) -> None:
        def handler(request, _count):
            stage = request.working_dir.name
            if stage == "team":
                return FakeScriptStep(stdout="Synthesized grounded council answer.")
            return FakeScriptStep(stdout="Grounded perspective finding.")

        codex = FakeAdapter("codex", dynamic_handler=handler)
        gemini = FakeAdapter("gemini", dynamic_handler=handler)
        # Third profile exists but its sign-in probe could not be checked / auth_required.
        claude = FakeAdapter(
            "claude",
            dynamic_handler=handler,
            quota_snapshot=QuotaSnapshot(
                "claude",
                Availability.AUTH_REQUIRED,
                source="discovery",
                error_message="Claude sign-in status could not be checked; quota stays unknown.",
            ),
        )
        service = self._service([codex, gemini, claude])
        service.engine.store.save_quota_snapshot(claude.probe_quota())
        job = service.submit(None, {"text": "Compare two options.", "mode": "council", "request_id": "c1"})
        claimed = service._claim()
        service._run(claimed)
        done = service.get(job["id"])

        self.assertEqual(done["status"], "succeeded", done)
        self.assertIn("Synthesized grounded council answer.", done["result"])
        summary = done.get("review_summary")
        self.assertIsNotNone(summary)
        self.assertEqual(summary["answer_status"], "succeeded")
        self.assertFalse(summary["complete"])
        self.assertGreaterEqual(summary["missing_optional"], 1)
        self.assertEqual(summary["missing_required"], 0)
        self.assertTrue(summary["notice"])

        by_subject = {item["subject"]: item for item in summary["subjects"]}
        self.assertIn("final_answer", by_subject)
        self.assertEqual(by_subject["final_answer"]["state"], "optional_missing")
        self.assertFalse(by_subject["final_answer"]["required"])
        # Must report probe_unclear (NOT "no other eligible profile" and NOT "signed out").
        self.assertEqual(by_subject["final_answer"]["reason_code"], "probe_unclear")
        self.assertNotIn("signed out", (by_subject["final_answer"]["reason"] or "").lower())
        self.assertNotIn("requires another eligible agent", (summary["notice"] or "").lower())

        # Worker checks are tracked separately from the final answer review.
        self.assertIn("worker-1", by_subject)
        self.assertEqual(by_subject["worker-1"]["state"], "optional_missing")
        self.assertFalse(by_subject["worker-1"]["required"])

        # Visible in CLI work status (English) and MCP.
        stream = io.StringIO()
        with redirect_stdout(stream):
            rc = cli_main(["--json", "work", "status", job["id"]], engine=service.engine)
        self.assertEqual(rc, 0)
        cli_job = json.loads(stream.getvalue())
        codes = {item["subject"]: item["reason_code"] for item in cli_job["review_summary"]["subjects"]}
        self.assertEqual(codes["final_answer"], "probe_unclear")
        self.assertTrue(cli_job["review_summary"]["notice"])

    def test_auth_required_without_signed_out_proof_does_not_claim_signed_out(self) -> None:
        def handler(request, _count):
            return FakeScriptStep(stdout="Complete analysis answer.")

        one = FakeAdapter("one", dynamic_handler=handler)
        two = FakeAdapter(
            "two",
            dynamic_handler=handler,
            quota_snapshot=QuotaSnapshot(
                "two", Availability.AUTH_REQUIRED, source="discovery", error_message="auth_required",
            ),
        )
        service = self._service([one, two])
        job = service.submit(None, {"text": "Check risks.", "mode": "shadow", "request_id": "s1"})
        service._run(service._claim())
        done = service.get(job["id"])
        self.assertEqual(done["status"], "succeeded")
        final = next(item for item in done["review_summary"]["subjects"] if item["subject"] == "final_answer")
        self.assertEqual(final["state"], "optional_missing")
        self.assertEqual(final["reason_code"], "no_verified_sign_in")
        self.assertNotIn("signed out", (final["reason"] or "").lower())

    def test_unavailable_reviewer_is_not_reported_as_a_quota_limit(self) -> None:
        for availability, message, expected in (
            (Availability.OFFLINE, "Adapter quota probe error: entry cannot be verified", "profile_unavailable"),
            (Availability.EXHAUSTED, "Waiting", "quota"),
        ):
            with self.subTest(availability=availability):
                one = FakeAdapter("one", dynamic_handler=lambda *_: FakeScriptStep(stdout="Complete analysis answer."))
                two = FakeAdapter("two", installed=availability != Availability.OFFLINE,
                                  quota_snapshot=QuotaSnapshot("two", availability, error_message=message))
                service = self._service([one, two])
                service.engine.store.save_quota_snapshot(two.probe_quota())
                job = service.submit(None, {"text": "Check risks.", "mode": "shadow", "request_id": availability.value})
                service._run(service._claim())
                done = service.get(job["id"])
                self.assertEqual(done["status"], "succeeded", done)
                final = next(item for item in done["review_summary"]["subjects"] if item["subject"] == "final_answer")
                self.assertEqual(final["reason_code"], expected)

    def test_mandatory_court_review_unverified_becomes_needs_review(self) -> None:
        def handler(request, _count):
            stage = request.working_dir.name
            if stage == "author":
                return FakeScriptStep(stdout="Substantive court proposal.")
            if stage == "critic":
                return FakeScriptStep(stdout="Substantive court critique.")
            # Judge returns invalid JSON so mandatory review cannot be verified.
            return FakeScriptStep(stdout="not-json-at-all")

        adapters = [FakeAdapter(name, dynamic_handler=handler) for name in ("one", "two", "three")]
        service = self._service(adapters)
        job = service.submit(None, {"text": "Evaluate proposal.", "mode": "court", "request_id": "court-1"})
        service._run(service._claim())
        done = service.get(job["id"])
        self.assertEqual(done["status"], "needs_review")
        summary = done["review_summary"]
        self.assertEqual(summary["missing_required"], 1)
        final = next(item for item in summary["subjects"] if item["subject"] == "final_answer")
        self.assertTrue(final["required"])
        self.assertEqual(final["state"], "required_missing")
        self.assertIn("Substantive court proposal.", done["result"])

    def test_tournament_without_a_valid_judgement_needs_review_and_keeps_the_answers(self) -> None:
        def handler(request, _count):
            judging = request.working_dir.name.startswith("judge")
            return FakeScriptStep(stdout="not-json" if judging else f"Answer from {request.working_dir.name}.")

        service = self._service([FakeAdapter(name, dynamic_handler=handler) for name in ("one", "two", "three")])
        job = service.submit(None, {"text": "Compare plans.", "mode": "tournament", "request_id": "t-1"})
        service._run(service._claim())
        done = service.get(job["id"])
        self.assertEqual(done["status"], "needs_review", done)
        self.assertEqual(done["review_summary"]["missing_required"], 2)
        self.assertIn("Answer from candidate-a.", done["result"])


_KILLED_RUNNER = """
import json, os, signal, sys, threading, time
from pathlib import Path
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.conversation import ConversationService
from oksoko.work import WorkService
from oksoko.work_execution import work_workspace
from test_v0812_work_tracking import _make_engine

root, job_id, phase = Path(sys.argv[1]), sys.argv[2], sys.argv[3]

def handler(request, _count):
    return FakeScriptStep(stdout=json.dumps({"steps": ["Analyze A", "Analyze B"]}),
                          sleep_seconds=3 if request.working_dir.name == phase else 0)

engine = _make_engine(root, [FakeAdapter("one", dynamic_handler=handler)])
service = WorkService(ConversationService(engine), start=False)

def kill_with_a_running_agent():
    while True:
        workspace = work_workspace(engine, job_id, phase)
        project = engine.store.get_project_by_path(workspace) if workspace.is_dir() else None
        for task in engine.store.list_tasks(project_id=project.project_id) if project else ():
            if any(row["launch_acknowledged"] and row["status"] == "running"
                   for row in engine.store.list_attempts(task.task_id)):
                os.kill(os.getpid(), signal.SIGKILL)
        time.sleep(.02)

job = service._claim()
while job["id"] != job_id:
    job = service._claim()
threading.Thread(target=kill_with_a_running_agent, daemon=True).start()
service._run(job)
"""


@unittest.skipUnless(hasattr(signal, "SIGKILL"), "requires SIGKILL")
class NeedsReviewRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.enterContext(patch.dict(os.environ, {"OKSOKO_MANAGED": "", "OKSOKO_MANAGED_ROLE": ""}))

    def _service(self, providers: list[FakeAdapter]) -> WorkService:
        engine = _make_engine(self.root, providers)
        service = WorkService(ConversationService(engine), start=False)
        self.addCleanup(service.close)
        return service

    def _simulate_killed_stage(
        self, service: WorkService, job_id: str, phase: str, *,
        permission_scope: PermissionScope = PermissionScope.CHAT_ONLY, active_lease: bool = False,
    ) -> tuple[str, str]:
        """Kill a separate runner process in the named stage, then recover the job here as a new runner does."""
        store = service.engine.store
        result = subprocess.run(
            [sys.executable, "-B", "-c", _KILLED_RUNNER, str(self.root), job_id, phase],
            capture_output=True, text=True, timeout=120, check=False,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)},
        )
        self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr)
        project = store.get_project_by_path(work_workspace(service.engine, job_id, phase))
        task = store.find_task_by_idempotency_key(project.project_id, stage_key(job_id, phase))
        if permission_scope != PermissionScope.CHAT_ONLY:
            with closing(sqlite3.connect(store.db_path)) as db, db:
                db.execute("UPDATE tasks SET permission_scope = ? WHERE task_id = ?", (permission_scope.value, task.task_id))
        if active_lease:
            store.reconcile_stale_leases(project_id=project.project_id)
            session = store.create_director_session(project.project_id, "one", Mode.CHAT)
            self.addCleanup(store.release_session, session.session_id)
        service._recover()
        attempts = [attempt for item in (task, *store.list_child_tasks(task.task_id))
                    for attempt in store.list_attempts(item.task_id)]
        deadline = time.monotonic() + 20  # The agent outlives its runner for a moment.
        while any(default_pid_alive(attempt["pid"]) for attempt in attempts if attempt["pid"]):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.05)
        return task.task_id, attempts[-1]["attempt_id"]

    def test_killed_plan_step_guidance_preview_confirm_and_concurrency(self) -> None:
        calls: list[str] = []

        def handler(request, _count):
            stage = request.working_dir.name
            calls.append(stage)
            if stage == "plan":
                return FakeScriptStep(stdout=json.dumps({"steps": ["Analyze A", "Analyze B"]}))
            if stage == "team":
                return FakeScriptStep(stdout="Final synthesized analysis result.")
            return FakeScriptStep(stdout="Worker finding.")

        service = self._service([FakeAdapter("one", dynamic_handler=handler)])
        job = service.submit(None, {"text": "Analyze architecture.", "mode": "analysis", "request_id": "req-b7"})
        old_task_id, old_attempt_id = self._simulate_killed_stage(service, job["id"], "plan")

        recovered = service.get(job["id"])
        self.assertEqual(recovered["status"], "needs_review")
        # Must NOT restart automatically after crash.
        self.assertEqual(calls, [])
        # Guidance explains what happened and names the next safe command.
        guidance = recovered.get("recovery")
        self.assertIsNotNone(guidance)
        self.assertEqual(guidance["interrupted_step"], "plan")
        self.assertFalse(guidance["could_write"])
        self.assertTrue(guidance["may_incur_cost"])
        self.assertTrue(guidance["can_resume"])
        self.assertIn(f"oksoko work resume {job['id']}", guidance["next_command"])
        self.assertIn("plan", english_job(dict(recovered))["error"].lower())

        # CLI `work resume ID` without --confirm returns preview only.
        stream = io.StringIO()
        with redirect_stdout(stream):
            rc = cli_main(["--json", "work", "resume", job["id"]], engine=service.engine)
        self.assertEqual(rc, 0)
        preview = json.loads(stream.getvalue())
        self.assertTrue(preview["preview"])
        self.assertTrue(preview["confirm_required"])
        self.assertTrue(preview["can_resume"])
        self.assertEqual(service.get(job["id"])["status"], "needs_review")

        # Two concurrent confirmations: at most one succeeds.
        results: list[tuple[str, object]] = []
        barrier = threading.Barrier(2)

        def confirm_once() -> None:
            barrier.wait()
            try:
                results.append(("ok", service.resume(job["id"], confirm=True)))
            except Exception as exc:
                results.append(("err", exc))

        t1 = threading.Thread(target=confirm_once)
        t2 = threading.Thread(target=confirm_once)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        oks = [item for kind, item in results if kind == "ok"]
        errs = [item for kind, item in results if kind == "err"]
        self.assertEqual(len(oks), 1)
        self.assertEqual(len(errs), 1)
        self.assertEqual(service.get(job["id"])["status"], "queued")

        # Run the resumed job: finishes with same job ID and keeps old attempt in Core record.
        service._run(service._claim())
        finished = service.get(job["id"])
        self.assertEqual(finished["status"], "succeeded")
        self.assertEqual(finished["id"], job["id"])
        old_attempts = service.engine.store.list_attempts(old_task_id)
        self.assertTrue(any(a["attempt_id"] == old_attempt_id for a in old_attempts))

    def test_completed_steps_are_not_rerun_on_confirmed_resume(self) -> None:
        calls: list[str] = []

        def handler(request, _count):
            stage = request.working_dir.name
            calls.append(stage)
            return FakeScriptStep(stdout="Completed team output.")

        service = self._service([FakeAdapter("one", dynamic_handler=handler)])
        job = service.submit(None, {"text": "Analyze modules.", "mode": "analysis", "request_id": "req-b7-team"})
        old_task, _ = self._simulate_killed_stage(service, job["id"], "team")

        recovered = service.get(job["id"])
        self.assertIn("plan", recovered["recovery"]["completed_steps"])
        service.resume(job["id"], confirm=True)
        service._run(service._claim())
        self.assertEqual(service.get(job["id"])["status"], "succeeded")
        self.assertNotIn("plan", calls)
        # The killed attempt was never measured, so the job has no complete usage, and its receipt stays.
        self.assertIsNone(service.work_usage(job["id"])["tokens"])
        receipts = [row["task_id"] for row in workflow_evidence(service, job["id"], None, None)]
        self.assertIn(old_task, receipts)
        self.assertIn("team", calls)

    def test_interrupted_job_with_a_registered_folder_can_resume(self) -> None:
        projects_root = self.root / "projects"
        project = projects_root / "repo"
        project.mkdir(parents=True)
        (project / "README.md").write_text("# Usage\n", encoding="utf-8")
        with patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(projects_root)}):
            service = self._service([FakeAdapter("one", dynamic_handler=lambda request, _: FakeScriptStep(
                stdout=json.dumps({"steps": ["Read A", "Read B"]}) if request.working_dir.name == "plan"
                else "The first heading is Usage."))])
            service.engine.init_project(project, allowed_providers=["one"])
            # Sent without naming the project: a run finds it from the folder, and the recovery has to as well.
            job = service.submit(None, {
                "text": "Report the heading.", "mode": "analysis", "request_id": "folder-1", "folder": "repo",
            })
            self._simulate_killed_stage(service, job["id"], "team")
            preview = service.resume(job["id"])
            self.assertTrue(preview["can_resume"], preview)
            service.resume(job["id"], confirm=True, digest=preview["digest"])
            service._run(service._claim())
            self.assertEqual(service.get(job["id"])["status"], "succeeded")

    def test_cut_answer_write_scope_and_active_lease_refuse_resume(self) -> None:
        def cut_plan(_request, _count):
            return FakeScriptStep(stdout=json.dumps({"steps": ["One", "Two"]}) + OUTPUT_TRUNCATION_MARKER)

        # 1. Cut answer: the run itself ends in review.
        service = self._service([FakeAdapter("one", dynamic_handler=cut_plan)])
        j_cut = service.submit(None, {"text": "Cut test.", "mode": "analysis", "request_id": "cut-1"})
        service._run(service._claim())
        self.assertEqual(service.get(j_cut["id"])["status"], "needs_review")
        preview_cut = service.resume(j_cut["id"], confirm=False)
        self.assertFalse(preview_cut["can_resume"])
        with self.assertRaises(Exception):
            service.resume(j_cut["id"], confirm=True)
        self.assertEqual(service.get(j_cut["id"])["status"], "needs_review")

        # 2. Write scope (e.g. Autopilot with writes)
        j_write = service.submit(None, {"text": "Write test.", "mode": "analysis", "request_id": "write-1"})
        self._simulate_killed_stage(
            service, j_write["id"], "plan", permission_scope=PermissionScope.WORKSPACE_WRITE,
        )
        preview_write = service.resume(j_write["id"], confirm=False)
        self.assertFalse(preview_write["can_resume"])
        self.assertTrue(preview_write["could_write"])
        with self.assertRaises(Exception):
            service.resume(j_write["id"], confirm=True)

        # 3. Active lease (old attempt not proven ended)
        j_live = service.submit(None, {"text": "Live test.", "mode": "analysis", "request_id": "live-1"})
        self._simulate_killed_stage(service, j_live["id"], "plan", active_lease=True)
        preview_live = service.resume(j_live["id"], confirm=False)
        self.assertFalse(preview_live["can_resume"])
        self.assertFalse(preview_live["old_attempt_ended"])
        with self.assertRaises(Exception):
            service.resume(j_live["id"], confirm=True)

    def test_mcp_work_resume_requires_confirm_and_respects_owner_scope(self) -> None:
        projects_root = self.root / "projects"
        project = projects_root / "repo"
        project.mkdir(parents=True)
        (project / "README.md").write_text("Fixture", encoding="utf-8")
        with patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(projects_root)}):
            service = self._service([FakeAdapter("one")])
            service.engine.init_project(project, allowed_providers=["one"])
            owner = OksokoMCPServer(
                service.engine, bound_project_path=project, external_workflows=True,
                external_owner_fingerprint="a" * 64,
            )
            stranger = OksokoMCPServer(
                service.engine, bound_project_path=project, external_workflows=True,
                external_owner_fingerprint="b" * 64,
            )
            for srv in (owner, stranger):
                srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
                srv._work_service = service

            def call(srv, name, **arguments):
                return srv.handle_message({
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                })["result"]

            submitted = json.loads(call(
                owner, "oksoko_work_submit", text="Analyze repo.", mode="analysis", request_id="mcp-b7",
            )["content"][0]["text"])
            self._simulate_killed_stage(service, submitted["id"], "plan")

            # Without confirm=True -> preview only, does not resume.
            res_preview = call(owner, "oksoko_work_resume", job_id=submitted["id"])
            self.assertFalse(res_preview["isError"])
            preview_data = json.loads(res_preview["content"][0]["text"])
            self.assertTrue(preview_data["preview"])
            self.assertTrue(preview_data["confirm_required"])
            self.assertEqual(service.get(submitted["id"])["status"], "needs_review")

            # Stranger cannot preview or confirm.
            res_stranger = call(stranger, "oksoko_work_resume", job_id=submitted["id"], confirm=True)
            self.assertTrue(res_stranger["isError"])

            # A confirmation without the digest of the preview does not resume.
            self.assertTrue(call(owner, "oksoko_work_resume", job_id=submitted["id"], confirm=True)["isError"])
            self.assertEqual(service.get(submitted["id"])["status"], "needs_review")

            # Owner with the confirmed preview -> resumes.
            res_confirm = call(owner, "oksoko_work_resume", job_id=submitted["id"], confirm=True,
                               digest=preview_data["digest"])
            self.assertFalse(res_confirm["isError"])
            confirmed = json.loads(res_confirm["content"][0]["text"])
            self.assertEqual(confirmed["status"], "queued")

    def test_direct_run_needs_review_names_oksoko_rerun(self) -> None:
        project = self.root / "direct_repo"
        project.mkdir()
        adapter = FakeAdapter(
            "one",
            dynamic_handler=lambda _req, _c: FakeScriptStep(stdout="Partial" + OUTPUT_TRUNCATION_MARKER),
        )
        engine = _make_engine(self.root, [adapter])
        engine.init_project(project, allowed_providers=["one"])
        stream = io.StringIO()
        with redirect_stdout(stream):
            rc = cli_main(
                ["--project", str(project), "--json", "run", "--scope", "chat_only", "Check repo"],
                engine=engine,
            )
        self.assertEqual(rc, 2)
        payload = json.loads(stream.getvalue())
        self.assertEqual(payload["status"], "needs_review")
        self.assertIn(f"oksoko rerun {payload['task_id']}", payload["needs_human_action"] or "")


class WaitingReasonsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.enterContext(patch.dict(os.environ, {"OKSOKO_MANAGED": "", "OKSOKO_MANAGED_ROLE": ""}))

    def _service(self, providers: list[FakeAdapter]) -> WorkService:
        engine = _make_engine(self.root, providers)
        service = WorkService(ConversationService(engine), start=False)
        self.addCleanup(service.close)
        return service

    def test_queued_behind_running_job_hides_foreign_owner_details(self) -> None:
        projects_root = self.root / "projects"
        p_secret = projects_root / "secret_proj"
        p_other = projects_root / "other_proj"
        p_secret.mkdir(parents=True)
        p_other.mkdir(parents=True)
        (p_secret / "README.md").write_text("Secret", encoding="utf-8")
        (p_other / "README.md").write_text("Other", encoding="utf-8")

        with patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(projects_root)}):
            service = self._service([FakeAdapter("one")])
            proj_a = service.engine.init_project(p_secret, allowed_providers=["one"])
            proj_b = service.engine.init_project(p_other, allowed_providers=["one"])

            secret_job = service.submit(
                None,
                {"text": "TOP_SECRET_TITLE_XYZ", "mode": "analysis", "request_id": "sec-1", "folder": "secret_proj"},
                owner_scope="owner-a", owner_project_id=proj_a.project_id,
            )
            with service.conversations._database() as conn:
                conn.execute("UPDATE panel_work SET status = 'running' WHERE id = ?", (secret_job["id"],))

            waiting_job = service.submit(
                None,
                {"text": "Other owner work", "mode": "analysis", "request_id": "oth-1", "folder": "other_proj"},
                owner_scope="owner-b", owner_project_id=proj_b.project_id,
            )

            fetched = service.get(waiting_job["id"], owner_scope="owner-b", project_id=proj_b.project_id)
            reason = fetched.get("wait_reason")
            self.assertIsNotNone(reason)
            self.assertEqual(reason["code"], "another_job_running")
            self.assertEqual(reason["queue_position"], 1)
            self.assertIsNone(reason["estimated_wait_seconds"])
            serialized = json.dumps(reason)
            self.assertNotIn("TOP_SECRET_TITLE_XYZ", serialized)
            self.assertNotIn(secret_job["id"], serialized)
            self.assertNotIn("secret_proj", serialized)
            self.assertNotIn(proj_a.project_id, serialized)

    def test_no_runner_active_scheduled_approval_and_quota(self) -> None:
        service = self._service([FakeAdapter("one")])

        # 1. No runner active (start=False)
        j_queued = service.submit(None, {"text": "Queued job", "mode": "analysis", "request_id": "q1"})
        queued = service.get(j_queued["id"])
        self.assertEqual(queued["wait_reason"]["code"], "no_runner_active")
        self.assertEqual(queued["wait_reason"]["queue_position"], 1)
        self.assertIsNone(queued["wait_reason"]["estimated_wait_seconds"])

        # 2. Awaiting approval and scheduled with real estimated_wait_seconds
        run_at = datetime.now(timezone.utc) + timedelta(minutes=10)
        j_auto = service.submit(None, {
            "text": "Scheduled job", "mode": "autopilot", "request_id": "a1", "run_at": run_at.isoformat(),
        })
        self.assertEqual(j_auto["wait_reason"]["code"], "awaiting_approval")
        approved = service.approve(j_auto["id"], j_auto["approval"]["digest"])
        self.assertEqual(approved["wait_reason"]["code"], "scheduled")
        self.assertIsInstance(approved["wait_reason"]["estimated_wait_seconds"], int)
        self.assertGreater(approved["wait_reason"]["estimated_wait_seconds"], 0)

        # 3. Quota paused with known reset_at
        reset_at = (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat()
        service.engine.store.save_quota_snapshot(QuotaSnapshot(
            "one", Availability.EXHAUSTED,
            windows=[QuotaWindow("5h", remaining_pct=0.0, reset_at=reset_at)],
        ))
        with service.conversations._database() as conn:
            conn.execute("UPDATE panel_work SET status = 'paused_quota' WHERE id = ?", (j_queued["id"],))
        paused = service.get(j_queued["id"])
        self.assertEqual(paused["wait_reason"]["code"], "quota")
        self.assertEqual(paused["wait_reason"]["reset_at"], reset_at)
        self.assertIsInstance(paused["wait_reason"]["estimated_wait_seconds"], int)

    def test_i18n_catalogs_cover_en_and_tr(self) -> None:
        self.assertTrue(check_catalogs())
        en = get_catalog("en")
        tr = get_catalog("tr")
        self.assertEqual(set(en), set(tr))
        for key in (
            "wait.another_job_running",
            "wait.no_runner_active",
            "wait.quota",
            "wait.scheduled",
            "wait.awaiting_approval",
            "review.optional_missing",
            "review.required_missing",
        ):
            self.assertIn(key, en)
            self.assertIn(key, tr)


if __name__ == "__main__":
    unittest.main()
