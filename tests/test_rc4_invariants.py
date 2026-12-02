"""Deterministic witnesses for the shared RC4 policy boundaries."""

from __future__ import annotations

import hashlib
import io
import itertools
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.base import AdapterManifest, RunRequest
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import CodexAdapter, parse_codex_rate_limits_response
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main as cli_main
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine, SubtaskSpec
from oksoko.git_utils import GitError, capture_worktree_deliverable, create_isolated_worktree, restore_deliverable
from oksoko.mcp_server import OksokoMCPServer, render_integration_dry_run
from oksoko.memory import read_project_instructions
from oksoko.models import Availability, ErrorKind, Mode, QuotaSnapshot, Role, TaskStatus, team_worker_gate
from oksoko.quota import merge_quota_observation
from oksoko.runner import ProcessResult, ProcessRunner, build_sanitized_env
from oksoko.security import SecurityError, contains_private_key_content
from oksoko.store import InvalidTransitionError, LeaseConflictError, StoreError, _validate_task_transition


class RC4InvariantTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def engine(self, *adapters, project=None):
        project = project or self.root / "project"
        project.mkdir(exist_ok=True)
        engine = OksokoEngine(
            paths=resolve_paths(self.root / "state"), registry=AdapterRegistry(list(adapters)),
        )
        engine.init_project(project, allowed_providers=[adapter.name for adapter in adapters], auto_failover=False)
        return engine, project

    def git(self, root, *args):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)

    def repo(self, files):
        repo = self.root / "repo"
        repo.mkdir()
        self.git(repo, "init", "-b", "main")
        self.git(repo, "config", "user.name", "Fixture")
        self.git(repo, "config", "user.email", "fixture@example.invalid")
        for name, body in files.items():
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
        self.git(repo, "add", ".")
        self.git(repo, "commit", "-m", "Fixture")
        return repo

    def worktree(self, repo):
        return create_isolated_worktree(repo, self.root / "worktrees", "fixture")

    def capture(self, worktree):
        return capture_worktree_deliverable(worktree, self.root / "deliverables", "fixture")

    def request(self, server, method, **params):
        return server.handle_message({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})

    def test_private_key_armor_formats_and_old_base_deletions_are_excluded(self):
        for label, whitespace, ending in itertools.product(
            (b"PRIVATE KEY", b"RSA PRIVATE KEY", b"PGP PRIVATE KEY BLOCK"), (b"", b"  "), (b"\n", b"\r\n"),
        ):
            with self.subTest(label=label, indentation=whitespace, eol=ending):
                block = ending.join(whitespace + line for line in (
                    b"-----BEGIN " + label + b"-----", b"Version: fixture", b"", b"A" * 64, b"AQ==",
                    b"-----END " + label + b"-----",
                ))
                self.assertTrue(contains_private_key_content(block))
        self.assertFalse(contains_private_key_content(b"Text about -----BEGIN PRIVATE KEY-----\n"))
        repo = self.repo({"old.key": block, "README.md": b"base\n"})
        worktree = self.worktree(repo)
        (worktree.worktree_path / "old.key").unlink()
        (worktree.worktree_path / "new.key").write_bytes(block)
        (worktree.worktree_path / "locale.key").write_bytes(b"greeting=hello")
        bundle = self.capture(worktree)
        self.assertEqual(set(bundle.skipped_sensitive_files), {"old.key", "new.key"})
        self.assertEqual([entry["path"] for entry in bundle.files], ["locale.key"])
        self.assertNotIn(block, bundle.patch_path.read_bytes())

    def test_cli_and_mcp_share_structure_preserving_redaction(self):
        secret = "marker-for-fixture"
        engine, project = self.engine(FakeAdapter("director"), project=self.root / f"MY_TOKEN={secret}")
        server = OksokoMCPServer(engine, bound_project_path=project, read_only=True)
        self.request(server, "initialize")
        actual = engine.get_status(project)
        actual["extra"] = {"api_key": secret, "notes": [f"token: '{secret} spaced'"]}
        with patch.object(engine, "get_status", return_value=actual):
            response = self.request(server, "tools/call", name="oksoko_status",
                                    arguments={"project_path": str(project)})["result"]
            self.assertFalse(response["isError"])
            raw = response["content"][0]["text"]
            with redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(cli_main(["--json", "--project", str(project), "status"], engine=engine), 0)
            self.assertEqual(json.loads(raw), json.loads(stdout.getvalue()))
            self.assertNotIn(secret, raw)
        self.assertIn(secret, actual["project"]["canonical_path"])
        with patch.object(engine, "get_status", side_effect=StoreError(f"MY_TOKEN='{secret} spaced'")):
            with redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(cli_main(["--project", str(project), "status"], engine=engine), 1)
            self.assertNotIn(secret, stderr.getvalue())
        with redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit):
            cli_main(["status", f"--MY_TOKEN={secret}"], engine=engine)
        self.assertNotIn(secret, stderr.getvalue())
        with self.assertRaisesRegex(ValueError, "sensitive_exclude"):
            GlobalConfig.from_dict({"sensitive_exclude": []})
        self.assertEqual(GlobalConfig.from_dict(GlobalConfig().to_dict()).to_dict(), GlobalConfig().to_dict())

    def test_only_exact_shipped_adapter_types_receive_builtin_trust(self):
        class External(FakeAdapter):
            manifest_calls = 0

            def manifest(self):
                self.manifest_calls += 1
                return AdapterManifest(self.name, source="builtin", trusted=True)

        registry = AdapterRegistry([CodexAdapter(), FakeAdapter("fixture")])
        self.assertTrue(registry.get_manifest("codex").trusted)
        external = External("external")
        with self.assertRaises(SecurityError):
            registry.register(external)
        with self.assertRaises(SecurityError):
            AdapterRegistry([external])
        self.assertEqual(external.manifest_calls, 0)

        class EqualToShippedClass(type(FakeAdapter)):
            def __eq__(self, other):
                return True

        class EqualByClaim(FakeAdapter, metaclass=EqualToShippedClass):
            pass

        with self.assertRaises(SecurityError):
            registry.register(EqualByClaim("equal-by-claim"))
        registry.register(external, opt_in_approved=True)
        self.assertEqual(registry.get_manifest("external").source, "external")
        self.assertFalse(registry.get_manifest("external").trusted)
        with self.assertRaises(SecurityError):
            registry.register(
                External("isolated"), opt_in_approved=True,
                manifest=AdapterManifest("isolated", trusted=True, source="builtin", requires_process_isolation=True),
            )

    def test_provider_operands_are_validated_before_argv_across_adapters(self):
        for adapter, field, value in itertools.product(
            (CodexAdapter(), ClaudeAdapter(), AgyAdapter()),
            ("model", "resume_session_id"), ("-flag", "with space", "bad\nvalue", "bad\x00value", "\u202ehidden", ""),
        ):
            with self.subTest(adapter=adapter.name, field=field, value=repr(value)):
                with self.assertRaises(SecurityError):
                    adapter.build_command(RunRequest(prompt="fixture", working_dir=self.root, **{field: value}))
        for adapter in (CodexAdapter(), ClaudeAdapter(), AgyAdapter()):
            session = None if isinstance(adapter, AgyAdapter) else "thread_123"
            command = adapter.build_command(RunRequest(prompt="-literal prompt", working_dir=self.root,
                                                       model="vendor/model:stable", resume_session_id=session,
                                                       binary_path=str(self.root / adapter.name)))
            self.assertIn("vendor/model:stable", command)
            if session:
                self.assertIn(session, command)
            self.assertTrue("-literal prompt" in command or "-p=-literal prompt" in command)
        engine, project = self.engine(FakeAdapter("director"))
        with self.assertRaises(SecurityError):
            engine.run_managed_task(project_path=project, prompt="checked before dispatch", model="-flag")
        self.assertEqual(engine.store.list_tasks(), [])

    def test_codex_window_recovery_preserves_explicit_denial_and_runtime_holds(self):
        now = datetime.now(timezone.utc)

        def snapshot(used, ordinary=None, **limit):
            payload = {"accountId": "fixture-account", "rateLimits": {"primary": {"usedPercent": used}, **limit}}
            if ordinary is not None:
                payload["ordinaryUsageAllowed"] = ordinary
            return replace(parse_codex_rate_limits_response(payload), auth_profile="default")

        numeric = snapshot(100)
        fresh = snapshot(10)
        runtime = replace(numeric, source="runtime_error_signal")
        for old, probe, recovers in (
            (numeric, fresh, True),
            (replace(numeric, provider_denied=None), fresh, True),
            (snapshot(100, False), fresh, False),
            (snapshot(100, spendControlReached=True), fresh, False),
            (snapshot(100, rateLimitReachedType="provider-limit"), fresh, False),
            (runtime, fresh, False),
            (numeric, replace(fresh, account_scope="another-account"), False),
            (numeric, replace(fresh, observed_at=(now - timedelta(hours=1)).isoformat()), False),
            (snapshot(100, False), snapshot(10, True), True),
        ):
            with self.subTest(old=old, probe=probe):
                result = merge_quota_observation(old, probe, datetime.now(timezone.utc))
                self.assertIs(result, probe if recovers else old)
        denied = parse_codex_rate_limits_response({
            "ordinaryUsageAllowed": None,
            "rateLimits": {"ordinaryUsageAllowed": False, "primary": {"usedPercent": 10}},
        })
        self.assertTrue(denied.has_provider_denial)
        self.assertTrue(parse_codex_rate_limits_response({
            "spendControlReached": True, "rateLimits": {"primary": {"usedPercent": 10}},
        }).has_provider_denial)
        fake = FakeAdapter("codex", quota_snapshot=fresh)
        fake.provider_name = "openai"
        engine, _ = self.engine(fake)
        engine.store.save_quota_snapshot(numeric)
        self.assertEqual(engine.refresh_quotas(["codex"])["codex"].availability, Availability.AVAILABLE)
        engine.store.save_quota_snapshot(snapshot(100, spendControlReached=True))
        engine.disable_adapter("codex", persist=False)
        self.assertEqual(engine.refresh_quotas(["codex"])["codex"].availability, Availability.OFFLINE)
        self.assertTrue(engine.store.get_quota_snapshot("codex").has_provider_denial)
        engine.enable_adapter("codex", persist=False)
        with self.assertRaises(StoreError):
            engine.recover_quota("codex", confirmed=True)
        self.assertTrue(engine.store.get_quota_snapshot("codex").has_provider_denial)
        administrative = replace(fresh, source="registry", availability=Availability.OFFLINE,
                                 observed_at=datetime.now(timezone.utc).isoformat())
        self.assertIs(merge_quota_observation(administrative, fresh, datetime.now(timezone.utc)), fresh)

    def test_team_quota_denial_is_an_outcome_without_a_worker_attempt(self):
        director, worker = FakeAdapter("director"), FakeAdapter("worker")
        engine, project = self.engine(director, worker)
        engine.set_quota_snapshot(QuotaSnapshot("worker", Availability.EXHAUSTED, source="runtime_error_signal"))
        for mandatory, expected in ((False, TaskStatus.SUCCEEDED), (True, TaskStatus.PAUSED_QUOTA)):
            with self.subTest(mandatory=mandatory):
                outcome = engine.run_managed_task(
                    project_path=project, prompt="team quota fixture", director_provider="director",
                    subtasks=[SubtaskSpec("fixture", "worker", mandatory=mandatory)],
                )
                self.assertEqual(outcome.task.status, expected)
                self.assertEqual(outcome.worker_results[0]["status"], TaskStatus.PAUSED_QUOTA.value)
                self.assertIsNone(outcome.worker_results[0]["task_id"])
                self.assertEqual(engine.store.list_child_tasks(outcome.task.task_id), [])
        self.assertEqual(worker.calls, [])
        self.assertEqual(len(director.calls), 1)

    def test_sequential_team_stops_before_later_work_at_failed_mandatory_child(self):
        director = FakeAdapter("director")
        first = FakeAdapter("first", script=[FakeScriptStep(returncode=1, stderr="fixture process failure")])
        later = FakeAdapter("later", script=[FakeScriptStep(returncode=1, stderr="429 quota exhausted")])
        engine, project = self.engine(director, first, later)
        engine.config.max_parallel_workers = 1
        result = engine.run_managed_task(
            project_path=project, prompt="team failure", director_provider="director",
            subtasks=[SubtaskSpec("first", "first"), SubtaskSpec("later", "later")],
        )
        self.assertEqual(result.task.status, TaskStatus.FAILED)
        self.assertEqual(len(result.worker_results), 1)
        self.assertEqual(later.calls + director.calls, [])
        self.assertEqual(engine.resume_project(project, force=True), [])

    def test_team_resume_and_replay_reuse_verified_workers_before_live_eligibility(self):
        director, done, waiting = (FakeAdapter(name) for name in ("director", "done", "waiting"))
        engine, project = self.engine(director, done, waiting)
        engine.set_quota_snapshot(QuotaSnapshot("waiting", Availability.EXHAUSTED, source="runtime_error_signal"))
        args = dict(project_path=project, prompt="TEAM: SOLO: literal goal", director_provider="director",
                    idempotency_key="team-key",
                    subtasks=[SubtaskSpec("done", "done"), SubtaskSpec("waiting", "waiting")])
        initial = engine.run_managed_task(**args)
        self.assertEqual(initial.task.status, TaskStatus.PAUSED_QUOTA)
        self.assertEqual(len(done.calls), 1)
        engine.disable_adapter("done", persist=False)
        engine.update_project_config(project, allowed_providers=["director", "waiting"])
        engine.recover_quota("waiting", confirmed=True)
        outcomes = engine.resume_project(project, preferred_provider="director", force=True)
        self.assertEqual([item.task.status for item in outcomes], [TaskStatus.SUCCEEDED])
        self.assertTrue(outcomes[0].worker_results[0]["reused_cached"])
        engine.disable_adapter("waiting", persist=False)
        replay = engine.run_managed_task(**args)
        self.assertEqual(replay.task.task_id, initial.task.task_id)
        self.assertEqual(replay.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual([len(adapter.calls) for adapter in (director, done, waiting)], [1, 1, 1])

    def test_ignore_policy_uses_index_independent_checks_and_committed_rules(self):
        repo = self.repo({".gitignore": b"*.ignored\n"})
        (repo / "already.ignored").write_text("tracked fixture")
        self.git(repo, "add", "-f", "already.ignored")
        self.git(repo, "commit", "-m", "Track the existing fixture")
        worktree = self.worktree(repo)
        wt = worktree.worktree_path
        (wt / "staged.ignored").write_text("fixture")
        self.git(wt, "add", "-f", "staged.ignored")
        (wt / ".gitignore").write_text("# updated rules\n")
        (wt / "untracked.ignored").write_text("fixture")
        (wt / "already.ignored").write_text("tracked change")
        self.git(wt, "commit", "-m", "Commit forced addition")
        bundle = self.capture(worktree)
        self.assertEqual(set(bundle.ignored_files), {"staged.ignored", "untracked.ignored"})
        self.assertEqual({entry["path"] for entry in bundle.files}, {".gitignore", "already.ignored"})
        self.assertNotIn(b"staged.ignored", bundle.patch_path.read_bytes())

    def test_capture_rejects_reserved_symlink_targets_and_keeps_safe_links(self):
        repo = self.repo({"README.md": b"base\n"})
        worktree = self.worktree(repo)
        link = worktree.worktree_path / "link"
        for target in (".git/config", ".git/../README.md", ".oksoko-restore/active", ".env"):
            with self.subTest(target=target):
                link.symlink_to(target)
                with self.assertRaises(GitError):
                    self.capture(worktree)
                link.unlink()
        link.symlink_to("README.md")
        bundle = self.capture(worktree)
        self.assertEqual(restore_deliverable(bundle.deliverable_dir, repo), ["link"])
        self.assertEqual((repo / "link").read_bytes(), b"base\n")

    def test_restore_validates_proposed_symlinks_as_one_graph(self):
        repo = self.repo({"README.md": b"base\n"})
        worktree = self.worktree(repo)
        wt = worktree.worktree_path
        (wt / "a/b").mkdir(parents=True)
        (wt / "a/b/root-link").symlink_to("../..")
        (wt / "alias").symlink_to("a/b/root-link/README.md")
        bundle = self.capture(worktree)
        manifest = json.loads(bundle.manifest_path.read_text())
        item = next(entry for entry in manifest["files"] if entry["path"] == "alias")
        source = bundle.deliverable_dir / "files/alias"
        payload = b"a/b/root-link/.."
        source.write_bytes(payload)
        item.update(size_bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest())
        raw = json.dumps(manifest).encode()
        bundle.manifest_path.write_bytes(raw)
        (bundle.deliverable_dir / "manifest.sha256").write_text(hashlib.sha256(raw).hexdigest())
        with self.assertRaisesRegex(GitError, "escapes the checkout"):
            restore_deliverable(bundle.deliverable_dir, repo)
        self.assertFalse((repo / "a").exists())
        self.assertFalse((repo / "alias").is_symlink())

    def test_transition_table_and_worker_gate_matrices(self):
        S = TaskStatus
        allowed = {
            S.PENDING: {S.LEASED, S.RUNNING, S.PAUSED_QUOTA, S.BLOCKED, S.CANCELED, S.FAILED},
            S.LEASED: {S.RUNNING, S.PAUSED_QUOTA, S.BLOCKED, S.CANCELED, S.FAILED, S.PENDING},
            S.RUNNING: set(S) - {S.LEASED},
            S.PAUSED_QUOTA: {S.PENDING, S.LEASED, S.RUNNING, S.CANCELED, S.BLOCKED},
            S.BLOCKED: {S.PENDING, S.PAUSED_QUOTA, S.CANCELED, S.FAILED},
            S.NEEDS_REVIEW: {S.FAILED, S.CANCELED},
            S.SUCCEEDED: set(), S.CANCELED: set(), S.FAILED: set(),
        }
        for old, new in itertools.product(S, repeat=2):
            row = {"task_id": "fixture", "status": old.value}
            with self.subTest(old=old, new=new):
                if old == new or new in allowed[old]:
                    self.assertEqual(_validate_task_transition(row, new), old)
                else:
                    with self.assertRaises(InvalidTransitionError):
                        _validate_task_transition(row, new)
        gates = {S.PAUSED_QUOTA, S.CANCELED, S.FAILED, S.BLOCKED}
        for state, mandatory in itertools.product(S, (False, True)):
            expected = (state if mandatory else None) if state in gates else (
                None if state == S.SUCCEEDED else S.NEEDS_REVIEW)
            self.assertEqual(team_worker_gate(state, mandatory=mandatory), expected)
        self.assertEqual(team_worker_gate(S.FAILED, mandatory=False, retained=True), S.FAILED)

    def test_store_never_rebinds_terminal_tasks_or_finalizes_live_groups(self):
        engine, project = self.engine(FakeAdapter("director"))
        store = engine.store
        record = engine.require_project(project)
        session = store.create_director_session(record.project_id, "director", Mode.SOLO)
        task, _ = store.create_task(
            project_id=record.project_id, session_id=session.session_id, director_provider="director",
            assigned_provider="director", role=Role.DIRECTOR, mode=Mode.SOLO, description="fixture", working_dir=str(project),
        )
        fence = dict(expected_session_id=session.session_id, expected_fencing_token=session.fencing_token)
        store.transition_task(task.task_id, TaskStatus.RUNNING, **fence)
        attempt = store.record_attempt_start(task.task_id, session.session_id, "director", 1, None)
        with subprocess.Popen([sys.executable, "-B", "-c", "import time; time.sleep(10)"], start_new_session=True) as child:
            try:
                store.update_attempt_pid(attempt, child.pid)
                with self.assertRaises(LeaseConflictError):
                    store.transition_task(task.task_id, TaskStatus.FAILED, **fence)
                store.request_task_cancel(task.task_id, project_id=record.project_id)
                with self.assertRaises(LeaseConflictError):
                    store.finalize_task_cancel(task.task_id)
                self.assertEqual(store.list_attempts(task.task_id)[0]["status"], "running")
                self.assertEqual(engine.cancel_task(task.task_id, project_path=project).status, TaskStatus.CANCELED)
                store.record_attempt_finish(attempt, status="succeeded", completion_verified=True)
                self.assertEqual(store.list_attempts(task.task_id)[0]["status"], "canceled")
            finally:
                if child.poll() is None:
                    child.terminate()

        terminal, _ = store.create_task(
            project_id=record.project_id, session_id=session.session_id, director_provider="director",
            assigned_provider="director", role=Role.DIRECTOR, mode=Mode.SOLO, description="terminal", working_dir=str(project),
        )
        store.transition_task(terminal.task_id, TaskStatus.FAILED, **fence)
        with self.assertRaises(InvalidTransitionError):
            store.transfer_director_lease(record.project_id, session.session_id, "other", "fixture",
                                          rebind_task_id=terminal.task_id)
        self.assertEqual(store.get_lease(record.project_id).session_id, session.session_id)
        self.assertEqual(store.get_task(terminal.task_id).status, TaskStatus.FAILED)

    def test_handover_releases_its_lease_when_checkpoint_fails(self):
        engine, project = self.engine(FakeAdapter("director"))
        record = engine.require_project(project)
        with patch.object(engine, "_save_checkpoint_and_memory", side_effect=OSError("fixture checkpoint")):
            with self.assertRaisesRegex(OSError, "fixture checkpoint"):
                engine.handover(project, "director")
        self.assertFalse(engine.store.get_lease(record.project_id).active)

    def test_queue_can_move_from_unavailable_to_quota_paused_without_attempts(self):
        director = FakeAdapter("director", installed=False)
        engine, project = self.engine(director)
        args = dict(project_path=project, prompt="queued goal", idempotency_key="queued-fixture")
        first = engine.run_managed_task(**args)
        self.assertEqual(first.task.status, TaskStatus.BLOCKED)
        director._installed = True
        director.set_quota_snapshot(QuotaSnapshot("director", Availability.EXHAUSTED))
        second = engine.run_managed_task(**args)
        self.assertEqual(second.task.status, TaskStatus.PAUSED_QUOTA)
        self.assertEqual(first.task.task_id, second.task.task_id)
        self.assertEqual(engine.store.list_attempts(second.task.task_id), [])

    def test_mcp_rejects_unbounded_or_ambiguous_frames_without_dispatch(self):
        engine, project = self.engine(FakeAdapter("director"))
        body = b'{"jsonrpc":"2.0","id":7,"method":"initialize"}\n'
        for header in (b"Content-Type: application/json\r\n\r\n",
                       b"Content-Length: +9\r\n\r\n",
                       b"Content-Length: 9\r\nContent-Length: 12\r\n\r\n"):
            with self.subTest(header=header):
                server = OksokoMCPServer(engine, bound_project_path=project)
                out = io.BytesIO()
                server.serve_stdio(io.BytesIO(header + body), out)
                frame = out.getvalue().split(b"\r\n\r\n", 1)[1]
                self.assertIn("error", json.loads(frame))
                self.assertFalse(server._initialized)
        server = OksokoMCPServer(engine, bound_project_path=project)
        self.assertEqual(server.handle_message({"jsonrpc": "2.0", "id": True, "method": "initialize"})
                         ["error"]["code"], -32600)
        self.assertFalse(server._initialized)

    def test_runner_drains_failed_observers_and_enforces_deadline_for_stdin(self):
        runner = ProcessRunner(self.root / "logs")
        proc = runner.run([sys.executable, "-B", "-c", "import time; time.sleep(6)"],
                          cwd=self.root, stdin_text="x" * 200_000, timeout_seconds=1)
        self.assertTrue(proc.timed_out)
        self.assertLess(proc.duration_seconds, 5)

        class BrokenObserver:
            def feed(self, record):
                raise ValueError("fixture observation")

            def result(self):
                return True, None

        proc = runner.run(
            [sys.executable, "-B", "-c", "import sys; sys.stdout.write('x' * 300000)"], cwd=self.root,
            stdout_observer=BrokenObserver(), timeout_seconds=5,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout_bytes, 300_000)
        self.assertEqual(proc.stdout_validation, (False, None))

    def test_provider_terminal_error_beats_stderr_and_codex_keeps_final_message(self):
        for adapter, payload in (
            (ClaudeAdapter(), '{"type":"result","is_error":true,"result":"429 retry-after: 30"}'),
            (AgyAdapter(), '{"status":"error","is_error":true,"result":"429 retry-after: 30"}'),
            (CodexAdapter(), '{"type":"turn.failed","error":{"message":"429 retry-after: 30"}}'),
        ):
            result = adapter.parse_output(ProcessResult(1, payload, "warning: fixture 401", False, False, 0, 1))
            self.assertEqual(result.error_kind, ErrorKind.QUOTA_EXHAUSTED)
        adapter = CodexAdapter()
        runner = ProcessRunner(self.root / "logs")
        script = """
import json
print(json.dumps({'type': 'thread.started', 'thread_id': 'fixture-thread'}))
print(json.dumps({'type': 'item.completed', 'item': {'type': 'command_execution', 'output': 'x' * 300000}}))
print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'fixture final'}}))
print(json.dumps({'type': 'turn.completed', 'usage': {}}))
"""
        proc = runner.run([sys.executable, "-B", "-c", script], cwd=self.root, stdout_observer=adapter.stdout_observer())
        result = adapter.parse_output(proc)
        self.assertTrue(proc.stdout_truncated)
        self.assertTrue(result.ok)
        self.assertEqual(result.output_text, "fixture final")
        self.assertEqual(result.provider_session_id, "fixture-thread")

    def test_project_instruction_aliases_and_sensitive_environment_overrides_are_rejected(self):
        project = self.root / "project"
        project.mkdir()
        original = self.root / "unrelated"
        original.write_text("must stay outside project instructions")
        os.link(original, project / "AGENTS.md")
        (project / "CLAUDE.md").symlink_to(original)
        (project / "GEMINI.md").write_text("project fixture")
        self.assertEqual(read_project_instructions(project), {"GEMINI.md": "project fixture"})
        env = build_sanitized_env(env_overrides={"SSH_AUTH_SOCK": "/fixture.sock", "OPENAI_API_KEY": "fixture"})
        self.assertNotIn("SSH_AUTH_SOCK", env)
        self.assertNotIn("OPENAI_API_KEY", env)
        project_argument = "/tmp/fixture\nsecond line"
        integration = render_integration_dry_run(project_path=project_argument)
        command = shlex.split(integration["antigravity_cli (command)"])
        entry = integration["claude_code (~/.claude.json or .mcp.json)"]["mcpServers"]["oksoko"]
        self.assertTrue(Path(entry["command"]).is_absolute())
        self.assertEqual(command[-(1 + len(entry["args"])):], [entry["command"], *entry["args"]])
        self.assertEqual(entry["args"][-4:], ["--project", str(Path(project_argument).resolve()), "mcp-serve", "--read-only"])
