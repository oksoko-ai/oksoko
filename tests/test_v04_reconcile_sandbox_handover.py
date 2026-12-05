"""Offline coverage for panel recovery, execution safety, and account-aware handover."""

from __future__ import annotations

import http.client
import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationService
from oksoko.core import OksokoEngine, SubtaskSpec
from oksoko.git_utils import capture_worktree_deliverable, create_isolated_worktree, remove_isolated_worktree
from oksoko.models import AgentProfile, Availability, Mode, PermissionScope, QuotaSnapshot, QuotaWindow, Role, TaskStatus
from oksoko.platform import LinuxPlatformAdapter, PlatformUnsupportedError
from oksoko.runner import ProcessRunner
from oksoko.web import LOOPBACK, _PanelHandler
from oksoko.work import WorkService
from oksoko.work_execution import WorkExecution, stage_key, work_workspace


class OfflineFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = resolve_paths(self.root / "state")
        self.enterContext(patch.dict(os.environ, {"OKSOKO_HOME": str(self.root / "state"), "OKSOKO_MANAGED_ROLE": ""}))

    def engine(self, registry, **config):
        return OksokoEngine(paths=self.paths, registry=registry, config=GlobalConfig(**config))

    def directory(self, name):
        path = self.root / name
        path.mkdir()
        return path


class PanelRecoveryTests(OfflineFixture):
    def setUp(self):
        super().setUp()
        self.adapter = FakeAdapter("fixture", script=[FakeScriptStep(stdout="Recovered answer")])
        self.core = self.engine(AdapterRegistry([self.adapter]), allowed_providers=["fixture"])
        self.history = ConversationService(self.core)
        self.work = WorkService(self.history, start=False)
        self.addCleanup(self.work.close)
        submitted = self.work.submit(None, {"text": "Summarize this.", "mode": "auto", "request_id": "fixture"})
        self.job_id = submitted["id"]
        self.job = self.work._claim()
        self.workspace = work_workspace(self.core, self.job_id, "author")
        self.key = stage_key(self.job_id, "author")

    def test_restart_rehydrates_completed_stage_before_continuing_workflow(self):
        class SimulatedCrash(BaseException):
            pass

        def crash_after_core(*_):
            raise SimulatedCrash

        original = self.core.run_managed_task

        def check_dispatch(**kwargs):
            project = self.core.store.get_project_by_path(self.workspace)
            with self.history._database() as connection:
                binding = connection.execute(
                    "SELECT project_id, idempotency_key FROM panel_work_dispatches WHERE work_id = ? AND stage = ?",
                    (self.job_id, "author"),
                ).fetchone()
            self.assertEqual(tuple(binding), (project.project_id, self.key))
            self.assertEqual(kwargs["expected_project_id"], project.project_id)
            self.assertEqual(kwargs["idempotency_key"], self.key)
            return original(**kwargs)

        with patch.object(self.core, "run_managed_task", side_effect=check_dispatch):
            with patch.object(self.work, "save_stage", side_effect=crash_after_core), self.assertRaises(SimulatedCrash):
                WorkExecution(self.work, self.job)._stage("author", "Summarize this.", pinned="fixture")
        project = self.core.store.get_project_by_path(self.workspace)
        task = self.core.store.find_task_by_idempotency_key(project.project_id, self.key)
        self.assertEqual(task.status, TaskStatus.SUCCEEDED)

        restarted = WorkService(ConversationService(self.core), start=False)
        self.addCleanup(restarted.close)
        for _ in range(3):
            restarted._recover()
        self.assertEqual(restarted.get(self.job_id)["status"], "queued")
        reconnected = WorkExecution(restarted, restarted._claim())
        with patch.object(self.core, "run_managed_task", side_effect=AssertionError("must not dispatch")):
            result, output = reconnected._stage("author", "Summarize this.", pinned="fixture")
        self.assertEqual(result.task_id, task.task_id)
        self.assertEqual(output, "Recovered answer")
        self.assertEqual(len(self.core.store.list_attempts(task.task_id)), 1)
        self.assertEqual(len(self.adapter.calls), 1)

    def test_live_lease_and_uncertain_authorized_attempt_never_relaunch(self):
        self.workspace.mkdir(parents=True)
        project = self.core.init_project(self.workspace)
        self.work.bind_stage(self.job_id, "author", project.project_id, self.key)
        self.work.progress(self.job_id, "author", "running")
        store = self.core.store
        session = store.create_director_session(project.project_id, "fixture", Mode.CHAT)
        task, _ = store.create_task(
            project_id=project.project_id, session_id=session.session_id, director_provider="fixture",
            assigned_provider="fixture", role=Role.DIRECTOR, mode=Mode.CHAT, description="Summary",
            working_dir=str(self.workspace), permission_scope=PermissionScope.CHAT_ONLY, idempotency_key=self.key,
        )
        fence = {"expected_session_id": session.session_id, "expected_fencing_token": session.fencing_token}
        store.transition_task(task.task_id, TaskStatus.LEASED, **fence)
        store.transition_task(task.task_id, TaskStatus.RUNNING, **fence)
        attempt = store.record_attempt_start(task.task_id, session.session_id, "fixture", 1, None)

        def lost_ack():
            raise RuntimeError("simulated crash after launch authorization")

        with self.assertRaisesRegex(RuntimeError, "simulated crash"):
            store.authorize_attempt_launch(attempt, lost_ack, lambda *_: None, in_process=True)
        self.assertTrue(self.work._recover())
        self.assertEqual(self.work.get(self.job_id)["status"], "needs_review")
        store.release_session(session.session_id, status="failed")
        for _ in range(3):
            self.assertFalse(self.work._recover())
            self.assertIsNone(self.work._claim())
        self.assertEqual(self.work.get(self.job_id)["status"], "needs_review")
        self.assertEqual(store.count_attempts(task.task_id), 1)
        self.assertEqual(self.adapter.calls, [])

    def test_team_recovery_preserves_structured_messages_and_worker_identity(self):
        worker = FakeAdapter("worker")
        self.core.registry.register(worker)
        self.core.config.allowed_providers.append("worker")

        def report(adapter, message):
            parse_output = adapter.parse_output
            return patch.object(adapter, "parse_output", side_effect=lambda proc: replace(
                parse_output(proc), raw_metadata={"final_message": message},
            ))

        class SimulatedCrash(BaseException):
            pass

        spec = SubtaskSpec("Review the source.", provider="worker", permission_scope=PermissionScope.CHAT_ONLY)
        with report(self.adapter, "Director answer"), report(worker, "Worker evidence"):
            with patch.object(self.work, "save_stage", side_effect=SimulatedCrash), self.assertRaises(SimulatedCrash):
                WorkExecution(self.work, self.job)._stage("team", "Synthesize findings.", pinned="fixture", workers=[spec])

        self.work._recover()
        result = self.work.completed_stage(self.job_id, "team")
        self.assertEqual(result["output"], "Director answer")
        self.assertEqual(len(result["worker_results"]), 1)
        child = result["worker_results"][0]
        self.assertEqual((child["provider"], child["final_message"]), ("worker", "Worker evidence"))
        self.assertEqual(self.core.store.count_attempts(child["task_id"]), 1)
        steps = self.work.get(self.job_id)["steps"]
        self.assertEqual([step["provider"] for step in steps], ["fixture", "worker"])

    def test_bound_stage_without_launch_can_be_queued(self):
        self.workspace.mkdir(parents=True)
        project = self.core.init_project(self.workspace)
        self.work.bind_stage(self.job_id, "author", project.project_id, self.key)
        self.work.progress(self.job_id, "author", "running")
        self.work._recover()
        self.assertEqual(self.work.get(self.job_id)["status"], "queued")
        self.assertIsNone(self.core.store.find_task_by_idempotency_key(project.project_id, self.key))


class PanelDeliveryTests(OfflineFixture):
    def git(self, *args):
        return subprocess.run(["git", "--no-optional-locks", *args], cwd=self.repo, check=True, capture_output=True)

    def request(self, project_id, data, *, auth=True):
        path = f"/api/projects/{project_id}/deliverables/{self.task_id}/apply"
        body = json.dumps(data).encode()
        headers = [
            f"POST {path} HTTP/1.1", f"Host: {self.server.host}", "Accept-Language: en",
            f"Origin: {self.server.origin}",
            "Content-Type: application/json", f"Content-Length: {len(body)}",
        ]
        if auth:
            headers.append(f"Authorization: Bearer {self.server.token}")
        handler = _PanelHandler.__new__(_PanelHandler)
        handler.server = self.server
        handler.client_address = (LOOPBACK, 12345)
        handler.rfile = io.BytesIO(("\r\n".join(headers) + "\r\n\r\n").encode() + body)
        handler.wfile = io.BytesIO()
        handler.handle_one_request()
        handler.wfile.seek(0)
        with http.client.HTTPResponse(SimpleNamespace(makefile=lambda *_: handler.wfile)) as response:
            response.begin()
            return response.status, json.loads(response.read())

    def test_apply_requires_auth_confirmation_project_digest_and_clean_target(self):
        self.repo = self.directory("project")
        self.git("init", "-b", "main")
        target = self.repo / "report.txt"
        target.write_text("Original\n", encoding="utf-8")
        self.git("add", "report.txt")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Fixture")
        core = self.engine(AdapterRegistry([]))
        project = core.init_project(self.repo)
        other = core.init_project(self.directory("other"))
        self.task_id = "delivery-fixture"
        worktree = create_isolated_worktree(self.repo, self.root / "worktrees", self.task_id)
        try:
            (worktree.worktree_path / "report.txt").write_text("Delivered\n", encoding="utf-8")
            bundle = capture_worktree_deliverable(
                worktree, core.paths.deliverables_dir / project.project_id, self.task_id,
            )
        finally:
            remove_isolated_worktree(worktree)
        host = f"{LOOPBACK}:3100"
        self.server = SimpleNamespace(host=host, origin=f"http://{host}", token="fixture-token",
                                      jobs=SimpleNamespace(engine=core))
        approved = {"confirm": True, "manifest_sha256": bundle.manifest_sha256}
        cases = [
            (project.project_id, approved, False, 401),
            (project.project_id, {"manifest_sha256": bundle.manifest_sha256}, True, 400),
            (project.project_id, {**approved, "confirm": 1}, True, 400),
            (project.project_id, {**approved, "manifest_sha256": "short"}, True, 400),
            (project.project_id, {**approved, "manifest_sha256": "0" * 64}, True, 409),
            (other.project_id, approved, True, 404),
        ]
        for project_id, body, auth, expected in cases:
            with self.subTest(project=project_id, body=body, auth=auth):
                self.assertEqual(self.request(project_id, body, auth=auth)[0], expected)
                self.assertEqual(target.read_text(), "Original\n")
        manifest = bundle.manifest_path.read_bytes()
        bundle.manifest_path.write_bytes(manifest + b"\n")
        self.assertEqual(self.request(project.project_id, approved)[0], 409)
        bundle.manifest_path.write_bytes(manifest)
        target.write_text("Local changes\n", encoding="utf-8")
        self.assertEqual(self.request(project.project_id, approved)[0], 409)
        self.assertEqual(target.read_text(), "Local changes\n")
        target.write_text("Original\n", encoding="utf-8")
        self.assertEqual(self.listed(project), [(self.task_id, False)])
        status, applied = self.request(project.project_id, approved)
        self.assertEqual(status, 200, applied)
        self.assertEqual(applied["applied_files"], ["report.txt"])
        self.assertEqual(target.read_text(), "Delivered\n")
        self.assertEqual(self.listed(project), [(self.task_id, True)])

    def listed(self, project):
        handler = _PanelHandler.__new__(_PanelHandler)
        handler.server = self.server
        items = handler._deliverables_api(project, None)["deliverables"]
        return [(item["task_id"], item["applied"]) for item in items]


class SandboxTests(OfflineFixture):
    def test_unavailable_wrapper_denies_both_readonly_scopes_before_dispatch(self):
        adapter = FakeAdapter("fixture")
        core = self.engine(AdapterRegistry([adapter]), allowed_providers=["fixture"], os_readonly_sandbox=True)
        project = self.directory("project")
        core.init_project(project)
        self.assertFalse(GlobalConfig.from_dict({}).os_readonly_sandbox)
        self.assertTrue(GlobalConfig.from_dict(core.config.to_dict()).os_readonly_sandbox)
        with patch.object(ProcessRunner, "verify_readonly_sandbox", side_effect=PlatformUnsupportedError("No Bubblewrap")):
            for scope in (PermissionScope.READ_ONLY, PermissionScope.CHAT_ONLY):
                with self.subTest(scope=scope):
                    result = core.run_managed_task(project_path=project, prompt=f"Read through {scope.value}",
                                                   permission_scope=scope, director_provider="fixture")
                    self.assertEqual(result.task.status, TaskStatus.BLOCKED)
                    self.assertIn("No Bubblewrap", result.task.error_message)
                    self.assertEqual(core.store.count_attempts(result.task.task_id), 0)
        self.assertEqual(adapter.calls, [])

    def test_runner_transmits_only_wrapped_command_and_never_retries_unwrapped(self):
        class LaunchStopped(Exception):
            pass

        runner = ProcessRunner(self.root / "logs", os_readonly_sandbox=True)
        agent = ["/usr/bin/agent", "read"]
        linux = LinuxPlatformAdapter()
        with patch("oksoko.runner.get_platform", return_value=linux):
            with patch.object(linux, "readonly_sandbox_binary", side_effect=PlatformUnsupportedError("No wrapper")):
                with patch("oksoko.runner.subprocess.Popen") as launch:
                    with self.assertRaises(PlatformUnsupportedError):
                        runner.run(agent, cwd=self.root)
                    launch.assert_not_called()
            with patch.object(linux, "readonly_sandbox_binary", return_value="/usr/bin/bwrap"):
                with patch("oksoko.runner.subprocess.Popen", side_effect=LaunchStopped) as launch:
                    with self.assertRaises(LaunchStopped):
                        runner.run(agent, cwd=self.root)
                    launch.assert_called_once()
                    argv = launch.call_args.args[0]
                    self.assertEqual(argv[0], "/usr/bin/bwrap")
                    self.assertEqual(argv[argv.index("--ro-bind"):][:3], ["--ro-bind", "/", "/"])
                    self.assertEqual(argv[-3:], ["--", *agent])
                    self.assertFalse(launch.call_args.kwargs["shell"])


class AccountHandoverTests(OfflineFixture):
    def test_plan_and_admission_use_account_scope_and_leave_state_unchanged(self):
        registry = AdapterRegistry([])
        accounts = {"source": "account-1", "duplicate": "account-1", "alternate": "account-2", "peer": "account-3"}
        for name in accounts:
            vendor = "vendor-two" if name == "peer" else "vendor-one"
            registry.register(FakeAdapter(name), profile=AgentProfile(name, vendor, vendor, auth_profile=name))
        core = self.engine(registry, allowed_providers=list(accounts), cross_account_failover=False)
        project = self.directory("project")
        registered = core.init_project(project)
        for name, account in accounts.items():
            core.set_quota_snapshot(QuotaSnapshot(
                name, Availability.EXHAUSTED if name == "source" else Availability.AVAILABLE,
                account_scope=account, windows=(QuotaWindow("5h", 0 if name == "source" else 90),),
            ))
        lease = core.store.create_director_session(registered.project_id, "source", Mode.SOLO)
        core.store.release_session(lease.session_id, status="completed")
        summary = core.quota_summary(project, refresh=False)["quota_pools"]
        shared = next(pool for pool in summary.values() if "source" in pool["members"])
        self.assertCountEqual(shared["members"], ["source", "duplicate"])
        self.assertEqual(shared["availability"], "exhausted")
        self.assertEqual(shared["independent_capacity_units"], 1)
        route = core.explain_route(project)
        duplicate = next(item for item in route["candidates"] if item["provider"] == "duplicate")
        self.assertEqual(duplicate["admission_status"], "shared_pool_exhausted")
        self.assertEqual(core.plan_handover(project)["eligible_targets"], ["peer"])
        core.config.cross_account_failover = True
        before_lease = core.store.get_lease(registered.project_id)
        output = io.StringIO()
        with patch("oksoko.cli.OksokoEngine", side_effect=lambda **options: OksokoEngine(
            paths=self.paths, registry=registry, config=core.config, **options,
        )) as engine_constructor:
            with redirect_stdout(output):
                self.assertEqual(main(["--project", str(project), "handover", "--plan", "--json"]), 0)
            self.assertTrue(engine_constructor.call_args.kwargs["read_only"])
        report = json.loads(output.getvalue())
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["from_provider"], "source")
        self.assertCountEqual(report["eligible_targets"], ["alternate", "peer"])
        self.assertEqual(core.store.get_lease(registered.project_id), before_lease)
        self.assertNotIn("account-1", output.getvalue())
