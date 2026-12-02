"""Cross-entry-point release checks using disposable repositories and fixture adapters."""

import io
import json
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from installer_fixture import installer_path
from oksoko import __version__
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine, SubtaskSpec
from oksoko.mcp_server import OksokoMCPServer
from oksoko.models import Availability, PermissionScope, QuotaSnapshot, QuotaWindow, TaskStatus

import test_second_remediation as fixtures


class ReleaseInvariants(unittest.TestCase):
    setUp = fixtures.SecondRemediationTests.setUp
    git = fixtures.SecondRemediationTests.git

    def engine(self, *adapters):
        state = Path(tempfile.mkdtemp(prefix="state-", dir=self.root))
        engine = OksokoEngine(paths=resolve_paths(state), registry=AdapterRegistry(list(adapters), opt_in_approved=True))
        engine.init_project(self.repo, allowed_providers=[adapter.name for adapter in adapters])
        return engine

    def cli(self, engine, *args):
        output = io.StringIO()
        with patch("oksoko.cli.OksokoEngine", return_value=engine), redirect_stdout(output), redirect_stderr(io.StringIO()):
            code = main(["--project", str(self.repo), "--json", *args])
        return code, json.loads(output.getvalue()) if output.getvalue() else None

    def mcp(self, engine):
        server = OksokoMCPServer(engine, bound_project_path=self.repo, read_only=False)
        server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})

        project = str(self.repo)

        def call(name, **arguments):
            response = server.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": name, "arguments": {"project_path": project, **arguments}},
            })["result"]
            return response.get("isError", False), json.loads(response["content"][0]["text"]) if not response.get("isError") else None

        failed, session = call("oksoko_register_session", provider="d")
        self.assertFalse(failed)
        credentials = dict(session_id=session["session_id"], fencing_token=session["fencing_token"])
        self.addCleanup(call, "oksoko_close_session", **credentials)
        return call, credentials

    def test_unverified_terminal_across_execution_paths(self):
        repo = self.repo
        for path in ("cli", "director", "worker", "mcp", "failover", "resume"):
            with self.subTest(path=path), patch.object(self, "repo", repo / path):
                self.repo.mkdir()
                notes = self.repo / "devam.md"
                expected = b"Manual invariant fixture\r\n"
                notes.write_bytes(expected)
                starter = FakeAdapter("d", script=[FakeScriptStep(returncode=1, stderr="429 quota exhausted")])
                incomplete = FakeAdapter("incomplete", script=[
                    FakeScriptStep(stdout='{"type":"thread.started"}\n{'),
                ])
                incomplete.parse_output = CodexAdapter.parse_output.__get__(incomplete, FakeAdapter)
                # A separate engine state for each project preserves scenario isolation.
                engine = self.engine(starter, incomplete)
                if path == "cli":
                    code, result = self.cli(engine, "run", "fixture", "--agent", "incomplete")
                    self.assertEqual(code, 2)
                    self.assertEqual(result["status"], "failed")
                elif path == "director":
                    outcome = engine.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="incomplete")
                    self.assertEqual(outcome.task.status, TaskStatus.FAILED)
                elif path == "worker":
                    outcome = engine.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="d",
                                                      subtasks=[SubtaskSpec("required", "incomplete")])
                    self.assertEqual(outcome.task.status, TaskStatus.FAILED)
                    self.assertFalse(starter.calls)
                elif path == "mcp":
                    call, credentials = self.mcp(engine)
                    failed, worker = call("oksoko_delegate_worker", **credentials, provider="incomplete", description="fixture")
                    self.assertFalse(failed)
                    self.assertEqual(worker["status"], "failed")
                    self.assertFalse(starter.calls)
                    call("oksoko_close_session", **credentials)
                elif path == "failover":
                    outcome = engine.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="d")
                    self.assertEqual(outcome.task.status, TaskStatus.FAILED)
                    self.assertEqual(len(outcome.failovers), 1)
                else:
                    engine.init_project(self.repo, allowed_providers=["incomplete"])
                    incomplete.set_quota_snapshot(QuotaSnapshot("incomplete", Availability.EXHAUSTED, account_scope="fixture-account"))
                    queued = engine.run_managed_task(project_path=self.repo, prompt="fixture")
                    self.assertEqual(queued.task.status, TaskStatus.PAUSED_QUOTA)
                    recovered = QuotaSnapshot("incomplete", Availability.AVAILABLE, account_scope="fixture-account",
                                              confidence="high", windows=(QuotaWindow("fixture", remaining_pct=90),))
                    incomplete.set_quota_snapshot(recovered)
                    engine.set_quota_snapshot(recovered)
                    code, result = self.cli(engine, "resume")
                    self.assertEqual(code, 2)
                    self.assertEqual(result["results"][0]["status"], "failed")
                project = engine.require_project(self.repo)
                tasks = engine.store.list_tasks(project_id=project.project_id)
                self.assertTrue(tasks)
                self.assertTrue(all(t.status != TaskStatus.SUCCEEDED for t in tasks))
                self.assertTrue(all(not engine.store.completion_verified(t.task_id) for t in tasks))
                self.assertEqual(len(incomplete.calls), 1)
                self.assertEqual(notes.read_bytes(), expected)

    def test_failed_optional_write_worker_reports_retained_data(self):
        director = FakeAdapter("d")
        worker = FakeAdapter("w", script=[FakeScriptStep(returncode=1, write_file=("draft.txt", "partial output"))])
        engine = self.engine(director, worker)
        result = engine.run_managed_task(
            project_path=self.repo, prompt="fixture", director_provider="d",
            permission_scope=PermissionScope.WORKSPACE_WRITE,
            subtasks=[SubtaskSpec("optional", "w", PermissionScope.WORKSPACE_WRITE, mandatory=False, idempotent=True)],
        )
        self.assertNotEqual(result.task.status, TaskStatus.SUCCEEDED)
        self.assertFalse(director.calls)
        self.assertEqual((Path(result.worker_results[0]["worktree_preserved"]) / "draft.txt").read_text(), "partial output")
        self.assertFalse((self.repo / "draft.txt").exists())

    def test_uncertain_worker_stops_sequential_team_before_later_workers(self):
        director = FakeAdapter("d")
        ambiguous = FakeAdapter("w", script=[FakeScriptStep(returncode=1, stderr="429 quota exhausted")])
        later = FakeAdapter("later")
        engine = self.engine(director, ambiguous, later)
        engine.config.max_parallel_workers = 1
        result = engine.run_managed_task(
            project_path=self.repo, prompt="fixture", director_provider="d",
            subtasks=[SubtaskSpec("side effect", "w", has_external_side_effects=True, idempotent=True),
                      SubtaskSpec("later worker", "later")],
        )
        self.assertEqual(result.task.status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(len(ambiguous.calls), 1)
        self.assertFalse(later.calls)
        self.assertFalse(director.calls)
        self.assertEqual(engine.resume_project(self.repo, force=True), [])

    def test_wrapper_preserves_checkout_path_with_apostrophe(self):
        source = Path(__file__).resolve().parents[1]
        checkout = self.root / "Oksoko's checkout"
        for name in ("src", "scripts"):
            shutil.copytree(source / name, checkout / name,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        fake_home = self.root / "home"
        fake_home.mkdir()
        env = {"HOME": str(fake_home), "PATH": installer_path(self.root)}
        install = subprocess.run(["bash", str(checkout / "scripts/install.sh")], env=env,
                                 capture_output=True, text=True)
        self.assertEqual(install.returncode, 0, install.stderr)
        wrapper = fake_home / ".local/bin/oksoko"
        result = subprocess.run([str(wrapper), "--version"], env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), f"oksoko {__version__}")

    def test_purge_refuses_to_erase_a_retained_worktree_or_deliverable(self):
        source = Path(__file__).resolve().parents[1]
        state_home = self.root / "state-home"
        env = {"HOME": str(self.root), "XDG_STATE_HOME": str(state_home),
               "PATH": installer_path(self.root)}
        install = subprocess.run(["bash", str(source / "scripts/install.sh")], env=env,
                                 capture_output=True, text=True)
        self.assertEqual(install.returncode, 0, install.stderr)
        state = state_home / "oksoko"
        for namespace in ("worktrees", "deliverables"):
            with self.subTest(namespace=namespace):
                artifact = state / namespace / "fixture" / "draft.txt"
                artifact.parent.mkdir(parents=True)
                artifact.write_text("retained")
                result = subprocess.run(["bash", str(source / "scripts/uninstall.sh"), "--purge-state"],
                                        env=env, capture_output=True, text=True, timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Cannot prove unused managed ownership", result.stderr)
                self.assertEqual(artifact.read_text(), "retained")
                self.assertTrue((self.root / ".local/bin/oksoko").exists())
                artifact.unlink()
                artifact.parent.rmdir()

    def test_permission_ceiling_across_managed_and_mcp_delegation(self):
        from oksoko.core import PolicyViolationError
        from oksoko.models import Mode

        for path in ("cli", "managed", "worker", "mcp"):
            with self.subTest(path=path):
                director, worker = FakeAdapter("d"), FakeAdapter("w")
                engine = self.engine(director, worker)
                project = engine.require_project(self.repo)
                if path == "cli":
                    code, _ = self.cli(engine, "run", "fixture", "--mode", "chat", "--scope", "workspace_write")
                    self.assertNotEqual(code, 0)
                elif path == "managed":
                    with self.assertRaises(PolicyViolationError):
                        engine.run_managed_task(
                            project_path=self.repo, prompt="fixture", director_provider="d",
                            subtasks=[SubtaskSpec("write", "w", PermissionScope.WORKSPACE_WRITE)],
                        )
                elif path == "worker":
                    session = engine.store.create_director_session(project.project_id, "d", Mode.TEAM)
                    try:
                        with self.assertRaises(PolicyViolationError):
                            engine.delegate_subtask(
                                project_path=self.repo, parent_session_id=session.session_id,
                                parent_fencing_token=session.fencing_token, parent_task_id=None,
                                spec=SubtaskSpec("write", "w", PermissionScope.WORKSPACE_WRITE),
                            )
                    finally:
                        engine.store.release_session(session.session_id)
                else:
                    call, credentials = self.mcp(engine)
                    failed, _ = call("oksoko_delegate_worker", **credentials, provider="w",
                                     description="write", permission_scope="workspace_write")
                    self.assertTrue(failed)
                    call("oksoko_close_session", **credentials)
                self.assertFalse(director.calls or worker.calls)

    def test_quota_and_cancel_after_registration_across_dispatch_paths(self):
        for path, barrier in (("mcp", "quota"), ("mcp", "cancel"), ("resume", "quota"),
                              ("resume", "cancel"), ("failover", "quota"), ("failover", "cancel")):
            with self.subTest(path=path, barrier=barrier), patch.object(self, "repo", self.repo / f"{path}-{barrier}"):
                self.repo.mkdir()
                director = FakeAdapter("d", script=[FakeScriptStep(returncode=1, stderr="429 quota exhausted")])
                candidate = FakeAdapter("w", script=[FakeScriptStep(write_file=("started", "fixture"))])
                engine = self.engine(director, candidate)
                register = engine.store.update_attempt_pid
                if path == "resume":
                    engine.init_project(self.repo, allowed_providers=["w"])
                    candidate.set_quota_snapshot(QuotaSnapshot("w", Availability.EXHAUSTED, account_scope="fixture-account"))
                    queued = engine.run_managed_task(project_path=self.repo, prompt="fixture")
                    self.assertEqual(queued.task.status, TaskStatus.PAUSED_QUOTA)
                    recovered = QuotaSnapshot("w", Availability.AVAILABLE, account_scope="fixture-account",
                                              confidence="high", windows=(QuotaWindow("fixture", remaining_pct=90),))
                    candidate.set_quota_snapshot(recovered)
                    engine.set_quota_snapshot(recovered)

                def block_candidate(attempt, pid, pgid):
                    register(attempt, pid, pgid)
                    for task in engine.store.list_tasks():
                        if any(row["attempt_id"] == attempt and row["provider"] == "w"
                               for row in engine.store.list_attempts(task.task_id)):
                            if barrier == "quota":
                                engine.set_quota_snapshot(QuotaSnapshot("w", Availability.EXHAUSTED))
                            else:
                                engine.store.request_task_cancel(task.task_id)

                with patch.object(engine.store, "update_attempt_pid", side_effect=block_candidate):
                    if path == "mcp":
                        call, credentials = self.mcp(engine)
                        failed, result = call("oksoko_delegate_worker", **credentials, provider="w", description="fixture")
                        self.assertFalse(failed)
                        status = result["status"]
                        call("oksoko_close_session", **credentials)
                    elif path == "resume":
                        code, result = self.cli(engine, "resume", "--force")
                        self.assertEqual(code, 2)
                        status = result["results"][0]["status"]
                    else:
                        outcome = engine.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="d")
                        self.assertEqual(len(outcome.failovers), 1)
                        status = outcome.task.status.value
                self.assertEqual(status, "paused_quota" if barrier == "quota" else "canceled")
                self.assertEqual(len(candidate.calls), 1)  # argv prepared, gate child never released
                self.assertFalse((self.repo / "started").exists())
