"""Offline RC7 regression checks."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from oksoko.models import Mode
from oksoko.store import LeaseConflictError, StateStore


class ProjectIdentityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = StateStore(self.root / "state.db")
        self.first = self.root / "Project"
        self.first.mkdir()

    def register(self, path):
        return self.store.register_project(path, allowed_providers=["fixture"])

    def test_case_preserving_alias_reuses_project_and_lease(self):
        alias = self.root.resolve() / "project"
        # On a case-insensitive filesystem the alternate spelling already works.
        if not alias.exists():
            alias.symlink_to(self.first, target_is_directory=True)
        real_resolve = Path.resolve

        def preserve(path, *args, **kwargs):
            if path == alias:
                return alias
            return real_resolve(path, *args, **kwargs)

        with patch.object(Path, "resolve", preserve):
            project = self.register(self.first)
            other = self.register(alias)
            self.assertEqual(project.project_id, other.project_id)
            self.assertEqual(self.store.get_project_by_path(alias).project_id, project.project_id)
            self.store.create_director_session(project.project_id, "fixture", Mode.SOLO)
            with self.assertRaises(LeaseConflictError):
                self.store.create_director_session(other.project_id, "fixture", Mode.SOLO)

    def test_distinct_case_sensitive_directories_keep_distinct_leases(self):
        other = self.root / "project"
        try:
            other.mkdir()
        except FileExistsError:
            self.skipTest("This fixture needs a case-sensitive directory")
        a, b = (self.register(path) for path in (self.first, other))
        self.assertNotEqual(a.project_id, b.project_id)
        for row in (a, b):
            self.store.create_director_session(row.project_id, "fixture", Mode.SOLO)
            self.assertTrue(self.store.get_lease(row.project_id).active)

    def test_legacy_duplicates_are_blocked_without_discarding_history(self):
        other = self.root / "legacy"
        other.mkdir()
        a, b = (self.register(path) for path in (self.first, other))
        current = self.store.create_director_session(a.project_id, "fixture", Mode.SOLO)
        other.rename(self.root / "old-files")
        other.symlink_to(self.first, target_is_directory=True)
        restarted = StateStore(self.store.db_path)
        with self.assertRaises(LeaseConflictError):
            restarted.create_director_session(b.project_id, "fixture", Mode.SOLO)
        with self.assertRaises(LeaseConflictError):
            restarted.register_project(self.first, allowed_providers=["other"])
        self.assertEqual(len(restarted.list_projects()), 2)
        self.assertTrue(restarted.get_lease(a.project_id).active)
        self.assertEqual(restarted.get_session(current.session_id).project_id, a.project_id)


class LaunchProtocolTests(unittest.TestCase):
    def setUp(self):
        import test_rc5_stabilization as fixtures

        fixtures.RC5StabilizationTests.setUp(self)
        self.paths = fixtures.resolve_paths(self.root / "state")

    def test_commit_failure_leaves_gate_closed(self):
        from contextlib import contextmanager

        from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
        from oksoko.adapters.registry import AdapterRegistry
        from oksoko.core import OksokoEngine

        fake = FakeAdapter("d", script=[FakeScriptStep(write_file=("effect", "fixture"))])
        engine = OksokoEngine(paths=self.paths, registry=AdapterRegistry([fake]))
        engine.init_project(self.repo, allowed_providers=["d"])
        original = engine.store.transaction

        @contextmanager
        def fail_commit():
            with original() as tx:
                yield tx
                if tx.execute("SELECT 1 FROM attempts WHERE launch_authorized = 1").fetchone():
                    raise OSError("injected storage error immediately before COMMIT")

        authenticate = engine.store.authorize_attempt_launch

        def inject(*args, **kwargs):
            with patch.object(engine.store, "transaction", fail_commit):
                return authenticate(*args, **kwargs)

        with patch.object(engine.store, "authorize_attempt_launch", side_effect=inject):
            result = engine.run_managed_task(project_path=self.repo, prompt="local fixture")
        self.assertFalse((self.repo / "effect").exists())
        self.assertEqual(engine.store.count_attempts(result.task.task_id), 0)

    def git(self, cwd, *args):
        import test_rc5_stabilization as fixtures
        return fixtures.RC5StabilizationTests.git(self, cwd, *args)

    def test_lost_ack_keeps_attempt_charged_and_blocks_replay(self):
        from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
        from oksoko.adapters.registry import AdapterRegistry
        from oksoko.core import OksokoEngine
        from oksoko.models import TaskStatus

        fake = FakeAdapter("d", script=[FakeScriptStep(write_file=("effect", "fixture"))])
        engine = OksokoEngine(paths=self.paths, registry=AdapterRegistry([fake]))
        engine.init_project(self.repo, allowed_providers=["d"])
        authenticate = engine.store.authorize_attempt_launch
        checked = []

        def lose_ack(attempt, launch, *args, **kwargs):
            def lose_after_spawn():
                task = engine.store.list_tasks()[0]
                row, = engine.store.list_attempts(task.task_id)
                checked.append((row["launch_authorized"], row["launch_acknowledged"]))
                engine.store.append_event("fixture.concurrent_writer", "test", {})
                launch()
                raise TimeoutError("injected missing acknowledgement")

            return authenticate(attempt, lose_after_spawn, *args, **kwargs)

        request = dict(project_path=self.repo, prompt="fixture", idempotency_key="unchanged")
        with patch.object(engine.store, "authorize_attempt_launch", side_effect=lose_ack):
            result = engine.run_managed_task(**request)
        self.assertEqual(checked, [(1, 0)])
        row, = engine.store.list_attempts(result.task.task_id)
        self.assertEqual((row["status"], row["launch_authorized"]), ("launch_uncertain", 1))
        self.assertEqual(engine.store.count_attempts(result.task.task_id), 1)
        self.assertEqual(result.task.status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(engine.run_managed_task(**request).task.status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(len(fake.calls), 1)

    def test_gate_exits_on_sigterm_while_waiting_for_authorization(self):
        import os
        import select
        import subprocess
        import sys

        from oksoko.runner import _START_GATE

        gate, grant = os.pipe()
        ready, signal_ready = os.pipe()
        source = _START_GATE.replace("authorized = os.read", "os.write(ack, b'R')\nauthorized = os.read")
        proc = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", source, str(gate), str(signal_ready),
             sys.executable, "-B", "-c", "raise SystemExit(99)"],
            start_new_session=True, pass_fds=(gate, signal_ready),
        )
        os.close(gate)
        os.close(signal_ready)
        try:
            self.assertTrue(select.select([ready], [], [], 3)[0])
            self.assertEqual(os.read(ready, 1), b"R")
            proc.terminate()
            self.assertEqual(proc.wait(timeout=2), 125)
        finally:
            os.close(grant)
            os.close(ready)
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)

    def test_macos_ps_malformed_row_requires_independent_confirmation(self):
        import subprocess
        from oksoko.platform import MacOSPlatformAdapter

        problem = subprocess.CompletedProcess([], 0, "malformed S\n123 S\n", "")
        adapter = MacOSPlatformAdapter()
        with patch("subprocess.run", return_value=problem):
            with patch("os.killpg", side_effect=[None, ProcessLookupError()]):
                self.assertFalse(adapter.is_process_group_alive(456))
            with patch("os.killpg", return_value=None):
                self.assertTrue(adapter.is_process_group_alive(456))
                self.assertTrue(adapter.is_process_group_alive(123))

    def test_supervisor_exit_after_grant_requires_review(self):
        import os
        from oksoko.adapters.fake import FakeAdapter
        from oksoko.adapters.registry import AdapterRegistry
        from oksoko.core import OksokoEngine
        from oksoko.models import TaskStatus

        fake = FakeAdapter("d")
        engine = OksokoEngine(paths=self.paths, registry=AdapterRegistry([fake]))
        engine.init_project(self.repo, allowed_providers=["d"])
        pid = os.fork()
        if pid == 0:
            authenticate = engine.store.authorize_attempt_launch

            def exit_after_commit(attempt, launch, *args, **kwargs):
                return authenticate(attempt, lambda: os._exit(73), *args, **kwargs)

            try:
                with patch.object(engine.store, "authorize_attempt_launch", side_effect=exit_after_commit):
                    engine.run_managed_task(project_path=self.repo, prompt="fixture")
            finally:
                os._exit(74)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 73)
        self.assertEqual(engine.resume_project(self.repo, force=True), [])
        task, = engine.store.list_tasks()
        self.assertEqual(task.status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(engine.store.count_attempts(task.task_id), 1)
        self.assertFalse(fake.calls)


class AdmissionAndDeliveryTests(unittest.TestCase):
    def setUp(self):
        import test_rc5_stabilization as fixtures

        self.fixture = fixtures.RC5StabilizationTests("runTest")
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.repo = self.fixture.repo

    def test_failover_rechecks_disabled_and_removed_adapters(self):
        from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
        from oksoko.models import TaskStatus

        def change_policy(_request, _attempt):
            engine.disable_adapter("second")
            engine.update_project_config(self.repo, allowed_providers=["first", "third"])
            return FakeScriptStep(returncode=1, stderr="429 quota exceeded")

        first = FakeAdapter("first", dynamic_handler=change_policy)
        second, third = FakeAdapter("second"), FakeAdapter("third")
        engine = self.fixture.engine(first, second, third)
        engine.update_project_config(self.repo, auto_failover=True)
        result = self.fixture.run_task(engine, director_provider="first")
        self.assertEqual((result.task.status, result.director_provider), (TaskStatus.SUCCEEDED, "third"))
        self.assertFalse(second.calls)

    def test_timeout_validation_has_no_task_side_effect(self):
        from oksoko.adapters.fake import FakeAdapter
        from oksoko.core import SubtaskSpec

        director, worker = FakeAdapter("d"), FakeAdapter("w")
        engine = self.fixture.engine(director, worker)
        for value in (0, -1, True, 1.5, 2**63):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    self.fixture.run_task(engine, timeout_seconds=value, idempotency_key="timeout")
                with self.assertRaises(ValueError):
                    self.fixture.run_task(engine, subtasks=[SubtaskSpec("fixture", "w", timeout_seconds=value)])
        self.assertEqual(engine.store.list_tasks(), [])
        self.assertFalse(director.calls or worker.calls)

    def test_restore_creates_each_new_directory_with_private_mode(self):
        import stat
        from oksoko.git_utils import restore_deliverable

        self.fixture.commit_fixture(**{"existing/kept": b"keep"})
        (self.repo / "existing").chmod(0o750)
        handle = self.fixture.worktree()
        path = handle.worktree_path / "existing/new/second/third/output"
        path.parent.mkdir(parents=True)
        path.write_text("fixture")
        bundle = self.fixture.capture(handle)
        restore_deliverable(bundle.deliverable_dir, self.repo)
        for relative in ("new", "new/second", "new/second/third"):
            self.assertEqual(stat.S_IMODE((self.repo / "existing" / relative).stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.repo / "existing").stat().st_mode), 0o750)

    def test_mcp_dry_run_command_round_trips_special_paths_and_state(self):
        import tomllib
        from oksoko.mcp_server import render_integration_dry_run

        location = self.fixture.root / "client 'ç' with spaces"
        location.mkdir()
        entrypoint = location / "oksoko"
        entrypoint.touch(mode=0o700)
        state = location / "state 'ç'"
        with patch.dict("os.environ", {"OKSOKO_HOME": str(state)}):
            config = render_integration_dry_run(str(entrypoint), str(self.repo))
        claude = config["claude_code (~/.claude.json or .mcp.json)"]["mcpServers"]["oksoko"]
        codex = tomllib.loads(config["codex_cli (~/.codex/config.toml)"])["mcp_servers"]["oksoko"]
        self.assertEqual(claude, codex)
        self.assertEqual(codex["command"], sys.executable)
        self.assertEqual(codex["args"][-4:], ["--project", str(self.repo.resolve()), "mcp-serve", "--read-only"])
        expected = {"OKSOKO_HOME": str(state.resolve())}
        if sys.platform == "darwin":
            from oksoko.config import MCP_ROOTS_ENV, mcp_roots_fingerprint
            root = state.resolve()
            expected[MCP_ROOTS_ENV] = mcp_roots_fingerprint((root / "config", root / "data", root / "state"))
        self.assertEqual(codex["env"], expected)

    def test_quota_merge_and_summary_keep_authoritative_denials(self):
        from dataclasses import replace
        from datetime import datetime, timezone
        from oksoko.config import GlobalConfig
        from oksoko.models import Availability, QuotaSnapshot, QuotaWindow
        from oksoko.quota import QuotaRouter, merge_quota_observation

        now = datetime.now(timezone.utc)
        exhausted = QuotaSnapshot(
            "codex", Availability.EXHAUSTED, source="codex_app_server:account/rateLimits/read",
            confidence="high", auth_profile="default", account_scope="codex:fixture",
            windows=(QuotaWindow("fixture", remaining_pct=0),),
        )
        runtime = replace(exhausted, source="runtime_error_signal")
        merged = merge_quota_observation(exhausted, runtime, now)
        self.assertEqual(merged.source, exhausted.source)
        positive = replace(exhausted, availability=Availability.AVAILABLE,
                           windows=(QuotaWindow("fixture", remaining_pct=80),))
        self.assertEqual(merge_quota_observation(merged, positive, now).availability, Availability.AVAILABLE)
        denied = replace(positive, provider_denied=True)
        pool, = QuotaRouter(GlobalConfig()).summarize_quota_pools(
            providers=["codex"], snapshots={"codex": denied}, now=now,
        ).values()
        self.assertEqual((pool["availability"], pool["bottleneck_remaining_pct"]), ("exhausted", 0))

    def test_terminal_envelopes_outrank_stderr_retry_hint(self):
        import json
        from oksoko.adapters.base import parse_json_terminal
        from oksoko.adapters.codex import CodexAdapter
        from oksoko.models import ErrorKind
        from oksoko.runner import ProcessResult

        message = "429 quota exceeded, retry after 300s"
        for provider, payload in (
            ("codex", {"type": "turn.failed", "error": {"message": message}}),
            ("claude", {"type": "result", "subtype": "error_during_execution", "errors": [{"message": message}]}),
            ("agy", {"status": "error", "error": message}),
        ):
            with self.subTest(provider=provider):
                process = ProcessResult(1, json.dumps(payload), "warning retry after 5s", False, False, 0, 1)
                result = (CodexAdapter().parse_output(process) if provider == "codex"
                          else parse_json_terminal(process, provider))
                self.assertEqual((result.error_kind, result.retry_after_seconds), (ErrorKind.QUOTA_EXHAUSTED, 300))
                self.assertEqual(result.error_message, message)

    def test_read_only_default_and_fence_preserving_redaction(self):
        from oksoko.adapters.fake import FakeAdapter
        from oksoko.mcp_server import OksokoMCPServer
        from oksoko.security import redact_data

        engine = self.fixture.engine(FakeAdapter("d"))
        server = OksokoMCPServer(engine, bound_project_path=self.repo)
        self.assertEqual(len(server._visible_tools()), 5)
        sample = {"api_token": "fixture", "githubToken": ["fixture"], "fencing_token": 1, "token_count": 3}
        masked = redact_data(sample)
        self.assertEqual(masked, {**sample, "api_token": "[REDACTED]", "githubToken": "[REDACTED]"})
        self.assertEqual(redact_data({"fencing_token": "fixture"})["fencing_token"], "[REDACTED]")

    def test_unsafe_root_alias_reports_security_error(self):
        from oksoko.memory import DevamMemoryManager
        from oksoko.security import SecurityError

        alias = self.fixture.root / "alias"
        alias.symlink_to(self.repo, target_is_directory=True)
        with self.assertRaises(SecurityError):
            DevamMemoryManager(self.fixture.root).read(alias)

    def test_bundle_verifier_rejects_unsafe_link_before_restore(self):
        import hashlib
        import json
        from oksoko.git_utils import GitError, verify_deliverable

        handle = self.fixture.worktree()
        (handle.worktree_path / "link").symlink_to(".gitignore")
        bundle = self.fixture.capture(handle)
        manifest = verify_deliverable(bundle.deliverable_dir)
        raw = str(self.fixture.root / "outside").encode()
        (bundle.deliverable_dir / "files/link").write_bytes(raw)
        manifest["files"][0].update(size_bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        manifest_bytes = json.dumps(manifest).encode()
        bundle.manifest_path.write_bytes(manifest_bytes)
        (bundle.deliverable_dir / "manifest.sha256").write_text(hashlib.sha256(manifest_bytes).hexdigest())
        with self.assertRaises(GitError):
            verify_deliverable(bundle.deliverable_dir)

    def test_direct_team_replay_reports_unverified_child_without_new_execution(self):
        from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
        from oksoko.core import SubtaskSpec
        from oksoko.models import TaskStatus
        from test_rc5_stabilization import quota

        director = FakeAdapter("d", script=[FakeScriptStep(returncode=1, stderr="429 quota exceeded")],
                               quota_snapshot=quota("d", 80))
        worker = FakeAdapter("w")
        engine = self.fixture.engine(director, worker)
        options = dict(director_provider="d", subtasks=[SubtaskSpec("fixture", "w")], idempotency_key="team")
        first = self.fixture.run_task(engine, **options)
        self.assertEqual(first.task.status, TaskStatus.PAUSED_QUOTA)
        child, = engine.store.list_child_tasks(first.task.task_id)
        with engine.store.transaction() as tx:
            tx.execute("UPDATE attempts SET completion_verified = 0 WHERE task_id = ?", (child.task_id,))
        director.set_quota_snapshot(quota("d", 90))
        repeated = self.fixture.run_task(engine, **options)
        self.assertEqual(repeated.task.status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual((len(director.calls), len(worker.calls)), (1, 1))
