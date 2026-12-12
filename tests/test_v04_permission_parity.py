"""Execution permission and admission conformance through offline entry points."""

from __future__ import annotations

import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.billing import BillingEvidence
from oksoko.cli import main as cli_main
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationError, ConversationService
from oksoko.core import OksokoEngine
from oksoko.git_utils import _run_git
from oksoko.mcp_server import OksokoMCPServer
from oksoko.models import Availability, CapabilitySupport, Mode, PermissionScope, QuotaSnapshot, QuotaWindow
from oksoko.store import FencingTokenError
from oksoko.telegram_bot import Bot, BotConfig, BotStore, registered_projects
from oksoko.web import PanelJobs, Submission, _PanelHandler
from oksoko.work import WorkService
from oksoko.work_execution import WorkExecution, WorkFailed

CHAT = PermissionScope.CHAT_ONLY
READ = PermissionScope.READ_ONLY
WRITE = PermissionScope.WORKSPACE_WRITE
LIMIT = FakeScriptStep(returncode=1, stderr="429 usage limit reached, retry-after: 600")


def quota(name: str, remaining: float) -> QuotaSnapshot:
    return QuotaSnapshot(provider=name, availability=Availability.AVAILABLE, source="fake", confidence="high",
                         account_scope=f"fixture-{name}", windows=(QuotaWindow("5h", remaining_pct=remaining),))


class PermissionParityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(self.root)}))

    def fixture(self, *adapters, blocked=None, worker=False, git=False):
        folder = self.root / uuid4().hex
        folder.mkdir()
        (folder / "README.md").write_text("Offline permission fixture.\n")
        if git:
            for args in (["init", "--template=", "--initial-branch=main"],
                         ["add", "README.md"],
                         ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                          "-c", "commit.gpgSign=false", "commit", "--allow-empty", "-m", "Fixture"]):
                result = _run_git(args, folder)
                self.assertEqual(result.returncode, 0, result.stderr)
        adapter = adapters[0] if adapters else FakeAdapter("primary", quota_snapshot=quota("primary", 40))
        if blocked == "capability":
            adapter._caps = replace(adapter.capabilities(), readonly_sandbox=CapabilitySupport.UNSUPPORTED)
        if blocked == "billing":
            adapter._billing = BillingEvidence("unknown")
        peers = list(adapters[1:])
        if worker:
            peers.append(FakeAdapter("director", quota_snapshot=quota("director", 90)))
        names = [a.name for a in (adapter, *peers)]
        engine = OksokoEngine(paths=resolve_paths(self.root / f"state-{folder.name}"),
                              config=GlobalConfig(allowed_providers=names, max_retries=1),
                              registry=AdapterRegistry([adapter, *peers]))
        project = engine.init_project(folder, allowed_providers=names[:-1] if worker else names, auto_failover=True,
                                      quota_reserves={adapter.name: 50} if blocked == "reserve" else None)
        if blocked == "disabled":
            engine.disable_adapter(adapter.name)
        if blocked == "hold":
            engine._mark_provider_exhausted(adapter.name, 600, "Fixture runtime quota hold")
            # Unlike fresh compatible telemetry, this observation cannot clear a durable hold.
            adapter.set_quota_snapshot(replace(quota(adapter.name, 90), confidence="low"))
        return engine, project, adapter

    @staticmethod
    def rpc(server, method, **params):
        reply = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        return reply["result"]

    def tool(self, server, name, **arguments):
        result = self.rpc(server, "tools/call", name=f"oksoko_{name}", arguments=arguments)
        payload = result["content"][0]["text"]
        return (False, payload) if result["isError"] else (True, json.loads(payload))

    def mcp(self, engine, project, *flags):
        # Let the CLI construct the server so flag parsing and defaults are part of the matrix.
        started = []
        with patch.object(OksokoMCPServer, "serve_stdio", autospec=True, side_effect=started.append):
            code, _, err = self.cli(engine, project, "mcp-serve", *flags)
        self.assertEqual(code, 0, err)
        server, = started
        self.rpc(server, "initialize")
        return server

    def register(self, server, provider, scope=READ, mode=Mode.TEAM, *, path=None):
        return self.tool(server, "register_session", project_path=str(path or server.bound_project_path),
                         provider=provider, mode=mode.value, permission_scope=scope.value)

    def delegate(self, server, session, provider, scope=READ, **overrides):
        return self.tool(server, "delegate_worker", **{
            "project_path": str(server.bound_project_path), "session_id": session["session_id"],
            "fencing_token": session["fencing_token"], "provider": provider, "description": "Read fixture",
            "permission_scope": scope.value, **overrides,
        })

    @staticmethod
    def cli(engine, project, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli_main(["--project", project.canonical_path, "--json", *args], engine=engine)
        return code, json.loads(out.getvalue()) if out.getvalue() else {}, err.getvalue()

    def telegram(self, engine, project, text, provider=None, *, scope=READ):
        directory = self.root / f"bot-{uuid4().hex}"
        store = BotStore(directory / "bot.db")
        self.addCleanup(store.close)
        dispatched = []

        def launch(argv, out, err):
            stdout, stderr = io.StringIO(), io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = cli_main(argv[6:], engine=engine)
            out.write_text(stdout.getvalue())
            err.write_text(stderr.getvalue())
            dispatched.append(code)
            return SimpleNamespace(pid=os.getpid(), poll=lambda: code)

        api = Mock()
        api.call.return_value = {"message_id": 1}
        bot = Bot(api, BotConfig("offline-fixture", 1), store, directory / "jobs",
                  projects=lambda: registered_projects(engine.paths), launcher=launch)
        job_id = store.add_job(1, project.canonical_path, project.name, text, time.time(),
                               agent=provider, scope=scope.value)
        bot.tick()
        return store.job(job_id), dispatched

    @staticmethod
    def panel_project(engine, project, text, provider, scope=READ):
        # Dispatch the same queued submission as the panel worker without a socket or a scheduler.
        jobs = SimpleNamespace(engine=engine)
        return PanelJobs._dispatch(jobs, Submission(f"panel-{uuid4().hex}", project.project_id, text, provider,
                                                    scope.value))

    def panel_work(self, engine, project, text, **extra):
        service = WorkService(ConversationService(engine), start=False)
        self.addCleanup(service.close)
        handler = object.__new__(_PanelHandler)
        handler.server = SimpleNamespace(work=service, token="fixture-panel-token")
        handler._read_json = lambda *_: {
            "text": text, "mode": "analysis", "request_id": uuid4().hex, "folder": project.name, **extra,
        }
        code, payload = handler._submit_work(None)
        self.assertEqual(code, 202)
        claimed = service._claim()
        self.assertEqual(claimed["id"], payload["job"]["id"])
        service._run(claimed)
        return service.get(claimed["id"])

    def test_read_only_and_chat_entry_points(self):
        for surface in ("CLI", "MCP", "Telegram", "Panel project", "Panel work"):
            with self.subTest(surface=surface):
                adapter = FakeAdapter("primary", dynamic_handler=lambda req, _: FakeScriptStep(
                    stdout='{"steps":["First view","Second view"]}' if req.working_dir.name == "plan" else "Answer"
                ))
                engine, project, _ = self.fixture(adapter)
                if surface == "CLI":
                    code, result, err = self.cli(engine, project, "run", "--mode", "chat", "TEAM: inspect")
                    self.assertEqual(code, 0, err)
                    self.assertEqual(engine.store.get_task(result["task_id"]).mode, Mode.CHAT)
                    expected_scope = CHAT
                elif surface == "MCP":
                    server = self.mcp(engine, project, "--allow-write", "--allow-workspace-write")
                    ok, chat = self.register(server, adapter.name, mode=Mode.CHAT)
                    self.assertTrue(ok, chat)
                    self.assertEqual(engine.store.get_session(chat["session_id"]).permission_scope, CHAT)
                    denied, reason = self.delegate(server, chat, adapter.name, CHAT)
                    self.assertFalse(denied, reason)
                    self.assertIn("cannot delegate", reason)
                    engine.store.release_session(chat["session_id"])
                    ok, session = self.register(server, adapter.name)
                    self.assertTrue(ok, session)
                    denied, reason = self.delegate(server, session, adapter.name, WRITE)
                    self.assertFalse(denied, reason)
                    self.assertIn("exceeds", reason)
                    ok, result = self.delegate(server, session, adapter.name)
                    self.assertTrue(ok, result)
                    self.assertEqual(result["status"], "succeeded")
                    expected_scope = READ
                elif surface == "Telegram":
                    _, codes = self.telegram(engine, project, "TEAM: inspect", adapter.name)
                    self.assertEqual(codes, [0])
                    expected_scope = READ
                elif surface == "Panel project":
                    self.assertIsNone(self.panel_project(engine, project, "TEAM: inspect", adapter.name))
                    expected_scope = READ
                else:
                    job = self.panel_work(engine, project, "TEAM: inspect")
                    self.assertEqual(job["status"], "succeeded", job)
                    self.assertTrue(any(call.env_overrides for call in adapter.calls))
                    expected_scope = CHAT
                self.assertTrue(adapter.calls)
                self.assertEqual({call.permission_scope for call in adapter.calls}, {expected_scope})

    def test_cli_chat_refuses_write_and_delegation(self):
        engine, project, adapter = self.fixture()
        for args in (["--scope", WRITE.value], ["--delegate", "A worker task"]):
            with self.subTest(args=args):
                code, _, err = self.cli(engine, project, "run", "--mode", "chat", *args, "TEAM: inspect")
                self.assertEqual(code, 1)
                self.assertIn("CHAT mode", err)
        self.assertEqual(adapter.calls, [])
        self.assertIsNone(engine.store.get_lease(project.project_id))

    def test_write_team_director_is_read_only_and_worker_writes_only_in_worktree(self):
        for surface in ("CLI", "Telegram", "Panel project", "MCP"):
            with self.subTest(surface=surface):
                director = FakeAdapter("primary")
                director._caps = replace(director.capabilities(), file_editing=CapabilitySupport.UNSUPPORTED)
                worker = FakeAdapter("worker", script=[FakeScriptStep(
                    stdout="OKSOKO_TEST_RESULT=not_run", write_file=("worker.txt", "isolated")
                )])
                engine, project, _ = self.fixture(director, worker, git=True)
                if surface == "CLI":
                    code, result, err = self.cli(engine, project, "run", "--agent", director.name,
                                                 "--scope", WRITE.value, "--delegate", "worker:Write fixture",
                                                 "TEAM: summarize")
                    self.assertEqual(code, 0, (result, err))
                elif surface == "Telegram":
                    _, codes = self.telegram(engine, project, "SOLO: Write fixture", director.name, scope=WRITE)
                    self.assertEqual(codes, [0])
                elif surface == "Panel project":
                    self.assertIsNone(self.panel_project(engine, project, "Write fixture", director.name, WRITE))
                else:
                    server = self.mcp(engine, project, "--allow-write", "--allow-workspace-write")
                    ok, session = self.register(server, director.name, WRITE)
                    self.assertTrue(ok, session)
                    self.assertEqual(engine.store.get_session(session["session_id"]).permission_scope, WRITE)
                    ok, result = self.delegate(server, session, worker.name, WRITE)
                    self.assertTrue(ok, result)
                    self.assertEqual(result["status"], "succeeded")
                if surface != "MCP":
                    call, = director.calls
                    self.assertEqual(call.permission_scope, READ)
                    self.assertEqual(call.working_dir, Path(project.canonical_path))
                call, = worker.calls
                self.assertEqual(call.permission_scope, WRITE)
                self.assertEqual(call.env_overrides["OKSOKO_MANAGED_ROLE"], "worker")
                self.assertTrue(call.working_dir.is_relative_to(engine.paths.worktrees_dir))
                self.assertNotEqual(call.working_dir, Path(project.canonical_path))
                self.assertFalse((Path(project.canonical_path) / "worker.txt").exists())
                worker_task, = [task for task in engine.store.list_tasks(project_id=project.project_id)
                                if task.role.value == "worker"]
                self.assertTrue(worker_task.deliverable_path)

    def test_write_team_without_workers_still_has_read_only_director(self):
        engine, project, adapter = self.fixture()
        code, result, err = self.cli(engine, project, "run", "--scope", WRITE.value, "TEAM: summarize")
        self.assertEqual(code, 2, (result, err))
        self.assertEqual((result["status"], result["error_kind"]), ("needs_review", "no_changes"))
        self.assertEqual(adapter.calls[0].permission_scope, READ)
        self.assertEqual(engine.store.get_task(result["task_id"]).permission_scope, WRITE)

    def test_mcp_flags_bound_registration_and_delegation(self):
        engine, project, adapter = self.fixture()
        for flags in ((), ("--read-only",), ("--allow-write",)):
            with self.subTest(flags=flags):
                server = self.mcp(engine, project, *flags)
                visible = {tool["name"] for tool in self.rpc(server, "tools/list")["tools"]}
                self.assertEqual("oksoko_register_session" in visible, flags == ("--allow-write",))
                self.assertEqual("oksoko_delegate_worker" in visible, flags == ("--allow-write",))
                ok, reason = self.register(server, adapter.name, WRITE)
                self.assertFalse(ok, reason)
                self.assertIn("read-only" if server.read_only else "--allow-workspace-write", reason)
        for flags in (("--allow-workspace-write",), ("--read-only", "--allow-write")):
            self.assertEqual(self.cli(engine, project, "mcp-serve", *flags)[0], 1)
        server = self.mcp(engine, project, "--allow-write", "--allow-workspace-write")
        ok, reason = self.register(server, adapter.name, WRITE, Mode.CHAT)
        self.assertFalse(ok, reason)
        self.assertIn("CHAT mode", reason)
        ok, session = self.register(server, adapter.name, WRITE)
        self.assertTrue(ok, session)
        server.allow_workspace_write = False
        ok, reason = self.delegate(server, session, adapter.name, WRITE)
        self.assertFalse(ok, reason)
        self.assertIn("--allow-workspace-write", reason)
        server.read_only = True
        ok, reason = self.delegate(server, session, adapter.name)
        self.assertFalse(ok, reason)
        self.assertIn("read-only", reason)
        self.assertEqual(adapter.calls, [])

    def test_admission_matrix(self):
        for reason in ("disabled", "capability", "billing", "hold", "reserve"):
            engine, project, adapter = self.fixture(blocked=reason, worker=True)
            for surface in ("CLI", "MCP registration", "Telegram", "Panel project", "Panel work", "MCP delegation"):
                with self.subTest(surface=surface, blocked_by=reason):
                    if surface == "CLI":
                        code, _, err = self.cli(engine, project, "run", "--agent", adapter.name, "Read fixture")
                        self.assertEqual(code, 1)
                        self.assertTrue(err)
                    elif surface.startswith("MCP"):
                        server = self.mcp(engine, project, "--allow-write")
                        if surface == "MCP registration":
                            ok, result = self.register(server, adapter.name)
                        else:
                            engine.update_project_config(Path(project.canonical_path),
                                                         allowed_providers=[adapter.name, "director"])
                            ok, session = self.register(server, "director")
                            self.assertTrue(ok, session)
                            ok, result = self.delegate(server, session, adapter.name)
                        self.assertFalse(ok, result)
                    elif surface == "Telegram":
                        _, codes = self.telegram(engine, project, "Read fixture", adapter.name)
                        self.assertEqual(codes, [1])
                    elif surface == "Panel project":
                        self.assertIsNotNone(self.panel_project(engine, project, "Read fixture", adapter.name))
                    else:
                        job = self.panel_work(engine, project, "Read fixture")
                        expected = "paused_quota" if reason in ("hold", "reserve") else "blocked"
                        self.assertEqual(job["status"], expected, job)
                    self.assertFalse(any(a.calls for a in (
                        engine.registry.get(name) for name in engine.registry.names()
                    )))

    def test_wrong_project_and_mcp_stale_fence(self):
        engine, project, adapter = self.fixture()
        path = Path(project.canonical_path)
        other_path = self.root / "other"
        other_path.mkdir()
        other = engine.init_project(other_path, allowed_providers=[adapter.name])
        server = self.mcp(engine, project, "--allow-write")
        ok, detail = self.register(server, adapter.name, path=other_path)
        self.assertFalse(ok, detail)
        self.assertIn("bound to project", detail)
        ok, first = self.register(server, adapter.name)
        self.assertTrue(ok, first)
        ok, detail = self.delegate(server, first, adapter.name, project_path=other.canonical_path)
        self.assertFalse(ok, detail)
        self.assertIn("bound to project", detail)
        engine.store.release_session(first["session_id"])
        ok, current = self.register(server, adapter.name)
        self.assertTrue(ok, current)
        ok, detail = self.delegate(server, current, adapter.name, fencing_token=first["fencing_token"])
        self.assertFalse(ok, detail)
        self.assertIn("Stale fencing token", detail)
        engine.store.release_session(current["session_id"])

        # A directory replacement and a redirection to another registered project are distinct failures.
        path.rename(self.root / "original")
        path.mkdir()
        code, _, err = self.cli(engine, project, "run", "Read fixture")
        self.assertEqual(code, 1)
        self.assertIn("directory identity", err)
        path.rmdir()
        path.symlink_to(other_path, target_is_directory=True)
        job, codes = self.telegram(engine, project, "Read fixture")
        self.assertEqual(codes, [])
        self.assertEqual(job["status"], "failed")
        self.assertIsNotNone(self.panel_project(engine, project, "Read fixture", adapter.name))
        self.assertEqual(engine.store.list_tasks(project_id=other.project_id), [])
        self.assertEqual(adapter.calls, [])

    def test_managed_marker_denies_all_entry_points(self):
        engine, project, adapter = self.fixture()
        server = self.mcp(engine, project, "--allow-write")
        ok, session = self.register(server, adapter.name)
        self.assertTrue(ok, session)
        service = WorkService(ConversationService(engine), start=False)
        self.addCleanup(service.close)
        job = service.submit(None, {"text": "Read fixture", "mode": "analysis", "request_id": "managed"})
        with patch.dict(os.environ, {"OKSOKO_MANAGED": "1"}):
            code, _, err = self.cli(engine, project, "run", "Read fixture")
            self.assertEqual(code, 1)
            self.assertIn("Managed workers", err)
            self.assertEqual(self.rpc(server, "tools/list")["tools"], [])
            ok, detail = self.delegate(server, session, adapter.name)
            self.assertFalse(ok, detail)
            self.assertIn("Managed workers", detail)
            _, codes = self.telegram(engine, project, "Read fixture")
            self.assertEqual(codes, [1])
            self.assertIsNotNone(self.panel_project(engine, project, "Read fixture", adapter.name))
            service._run(service._claim())
            self.assertEqual(service.get(job["id"])["status"], "failed")
        self.assertEqual(adapter.calls, [])

    def test_stale_execution_fence_denies_the_shared_launch_gate(self):
        for surface in ("CLI", "MCP", "Telegram", "Panel project", "Panel work"):
            with self.subTest(surface=surface):
                # A file would appear only if the gate allowed the fake child to execute.
                adapter = FakeAdapter("primary", script=[FakeScriptStep(write_file=("launched", "unexpected"))])
                engine, project, _ = self.fixture(adapter)
                store = engine.store
                authorize = store.authorize_attempt_launch
                rejected = []

                def authorize_with_stale_fence(attempt_id, *args, **kwargs):
                    with store.transaction() as connection:
                        session_id, token = connection.execute(
                            "SELECT s.session_id, s.fencing_token FROM sessions s JOIN attempts a "
                            "ON a.session_id = s.session_id WHERE a.attempt_id = ?", (attempt_id,),
                        ).fetchone()
                        connection.execute("UPDATE sessions SET fencing_token = ? WHERE session_id = ?",
                                           (token - 1, session_id))
                    try:
                        return authorize(attempt_id, *args, **kwargs)
                    except FencingTokenError as exc:
                        rejected.append(str(exc))
                        raise
                    finally:
                        with store.transaction() as connection:
                            connection.execute("UPDATE sessions SET fencing_token = ? WHERE session_id = ?",
                                               (token, session_id))

                with patch.object(store, "authorize_attempt_launch", side_effect=authorize_with_stale_fence):
                    if surface == "CLI":
                        self.assertNotEqual(self.cli(engine, project, "run", "Inspect")[0], 0)
                    elif surface == "MCP":
                        server = self.mcp(engine, project, "--allow-write")
                        ok, session = self.register(server, adapter.name)
                        self.assertTrue(ok, session)
                        ok, result = self.delegate(server, session, adapter.name)
                        self.assertTrue(not ok or result["status"] != "succeeded", result)
                    elif surface == "Telegram":
                        _, codes = self.telegram(engine, project, "Inspect")
                        self.assertEqual(len(codes), 1)
                        self.assertNotEqual(codes[0], 0)
                    elif surface == "Panel project":
                        self.panel_project(engine, project, "Inspect", adapter.name)
                    else:
                        self.assertEqual(self.panel_work(engine, project, "Inspect")["status"], "failed")
                self.assertEqual(len(rejected), 1)
                self.assertIn("Stale fencing token", rejected[0])
                self.assertFalse((adapter.calls[0].working_dir / "launched").exists())

    def test_read_only_failover_across_run_entry_points(self):
        for surface in ("CLI", "MCP", "Telegram", "Panel project"):
            with self.subTest(surface=surface):
                primary = FakeAdapter("primary", script=[LIMIT], quota_snapshot=quota("primary", 75))
                peer = FakeAdapter("peer", quota_snapshot=quota("peer", 50))
                engine, project, _ = self.fixture(primary, peer)
                if surface == "CLI":
                    code, result, err = self.cli(engine, project, "run", "--agent", primary.name, "TEAM: inspect")
                    self.assertEqual(code, 0, (result, err))
                    self.assertEqual(result["director"], peer.name)
                elif surface == "MCP":
                    server = self.mcp(engine, project, "--allow-write")
                    # Use the peer as the director too so it remains the sole eligible worker after the hold.
                    ok, session = self.register(server, peer.name)
                    self.assertTrue(ok, session)
                    ok, result = self.delegate(server, session, primary.name)
                    self.assertTrue(ok, result)
                    self.assertEqual(result["status"], "succeeded")
                    self.assertEqual(result["provider"], peer.name)
                elif surface == "Telegram":
                    _, codes = self.telegram(engine, project, "TEAM: inspect", primary.name)
                    self.assertEqual(codes, [0])
                else:
                    self.assertIsNone(self.panel_project(engine, project, "TEAM: inspect", primary.name))
                self.assertEqual(len(primary.calls), 1)
                self.assertEqual(len(peer.calls), 1)
                self.assertEqual({r.permission_scope for r in primary.calls + peer.calls}, {READ})

    def test_resume_and_replay_keep_persisted_read_only_scope(self):
        primary = FakeAdapter("primary", script=[LIMIT], quota_snapshot=quota("primary", 80))
        peer = FakeAdapter("peer", quota_snapshot=quota("peer", 50))
        engine, project, _ = self.fixture(primary, peer)
        engine.disable_adapter(peer.name)
        key = ["--idempotency-key", "read-only"]
        code, paused, err = self.cli(engine, project, "run", *key, "--agent", primary.name, "TEAM: SOLO: inspect")
        self.assertEqual(code, 2, err)
        self.assertEqual(paused["status"], "paused_quota")
        code, _, err = self.cli(engine, project, "run", *key, "--scope", WRITE.value, "TEAM: SOLO: inspect")
        self.assertEqual(code, 1)
        self.assertIn("different task policy", err)
        engine.enable_adapter(peer.name)
        code, resumed, err = self.cli(engine, project, "resume", "--agent", peer.name)
        self.assertEqual(code, 0, err)
        self.assertEqual(resumed["resumed_count"], 1, resumed)
        self.assertEqual(resumed["results"][0]["task_id"], paused["task_id"])
        self.assertEqual(resumed["results"][0]["status"], "succeeded")
        self.assertEqual(engine.store.get_task(paused["task_id"]).permission_scope, READ)
        self.assertEqual(len(peer.calls), 1)
        self.assertEqual(peer.calls[0].permission_scope, READ)
        self.assertIn("SOLO: inspect", peer.calls[0].prompt)

    def test_panel_work_rechecks_project_limits_after_claim(self):
        engine, project, adapter = self.fixture()
        service = WorkService(ConversationService(engine), start=False)
        self.addCleanup(service.close)
        service.submit(None, {"text": "Inspect", "mode": "analysis", "request_id": "pending",
                              "folder": project.name})
        execution = WorkExecution(service, service._claim())
        engine.update_project_config(Path(project.canonical_path), quota_reserves={adapter.name: 50})
        with self.assertRaises(WorkFailed) as denied:
            execution.run()
        self.assertEqual(denied.exception.status, "paused_quota")
        self.assertEqual(adapter.calls, [])

    def test_panel_work_api_rejects_permission_overrides(self):
        engine, project, adapter = self.fixture()
        with self.assertRaises(ConversationError) as denied:
            self.panel_work(engine, project, "Inspect", permission_scope=WRITE.value)
        self.assertEqual(denied.exception.status, 400)
        self.assertEqual(adapter.calls, [])
