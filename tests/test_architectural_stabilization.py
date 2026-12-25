"""Offline witnesses for the third audit's release findings."""

import errno
import json
import os
import sys
import time
import unittest
from unittest.mock import patch

from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import CodexAdapter, parse_codex_rate_limits_response
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig
from oksoko.core import PolicyViolationError, SubtaskSpec
from oksoko.git_utils import GitError, restore_deliverable
from oksoko.mcp_server import OksokoMCPServer
from oksoko.models import AgentProfile, Availability, Mode, QuotaSnapshot, QuotaWindow, Role, TaskPriority, TaskStatus
from oksoko.quota import QuotaRouter
from oksoko.runner import ProcessResult
from oksoko.security import SecurityError
from oksoko.store import StateStore
import test_second_remediation as fixtures


class StabilizationTests(unittest.TestCase):
    setUp = fixtures.SecondRemediationTests.setUp
    git = fixtures.SecondRemediationTests.git
    worktree = fixtures.SecondRemediationTests.worktree
    capture = fixtures.SecondRemediationTests.capture
    engine = fixtures.SecondRemediationTests.engine

    def changed_bundle(self):
        for name in ("a", "b"):
            (self.repo / name).write_text("base")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-qm", "base")
        worktree = self.worktree()
        for name in ("a", "b"):
            (worktree.worktree_path / name).write_text("worker")
        return self.capture(worktree).deliverable_dir

    def test_f01_restore_rejects_conflict_before_touching_other_files(self):
        bundle = self.changed_bundle()
        (self.repo / "b").write_text("manual")
        with self.assertRaises(GitError):
            restore_deliverable(bundle, self.repo)
        self.assertEqual((self.repo / "a").read_text(), "base")
        self.assertEqual((self.repo / "b").read_text(), "manual")

    def test_f01_restore_disk_failure_preserves_existing_files(self):
        from oksoko import git_utils

        bundle = self.changed_bundle()
        write = git_utils._write_durable

        def full_disk(path, data):
            if path.name == "new-1":
                self.assertEqual(data, b"worker")
                raise OSError(errno.ENOSPC, "fixture")
            write(path, data)

        with patch.object(git_utils, "_write_durable", full_disk):
            with self.assertRaises(OSError) as caught:
                restore_deliverable(bundle, self.repo)
        self.assertEqual(caught.exception.errno, errno.ENOSPC)
        self.assertEqual([(self.repo / name).read_text() for name in ("a", "b")], ["base", "base"])

    def test_f02_terminal_result_required_for_each_builtin(self):
        for adapter, partial in (
            (CodexAdapter(), '{"type":"thread.started"}\n{'),
            (ClaudeAdapter(), '{"type":"system","subtype":"init"}'),
            (AgyAdapter(), '{"session_id":"started"}'),
        ):
            for output in ("", partial):
                with self.subTest(provider=adapter.name, output=output):
                    result = adapter.parse_output(ProcessResult(0, output, "", False, False, 0, 1))
                    self.assertFalse(result.ok)

    def test_f02_incomplete_mandatory_worker_blocks_director(self):
        director = FakeAdapter("d")
        worker = FakeAdapter("w", script=[FakeScriptStep(stdout='{"type":"thread.started"}\n{')])
        worker.parse_output = CodexAdapter.parse_output.__get__(worker, FakeAdapter)
        engine = self.engine(director, worker)
        outcome = engine.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="d",
                                          subtasks=[SubtaskSpec("required", "w")])
        self.assertNotEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(director.calls, [])

    def test_f03_resume_legacy_team_with_mandatory_child_requires_review(self):
        director = FakeAdapter("d")
        engine = self.engine(director)
        project = engine.require_project(self.repo)
        store = engine.store
        session = store.create_director_session(project.project_id, "d", Mode.TEAM)
        args = dict(project_id=project.project_id, director_provider="d", assigned_provider="d",
                    mode=Mode.TEAM, description="fixture", working_dir=str(self.repo))
        parent, _ = store.create_task(**args, session_id=session.session_id, role=Role.DIRECTOR)
        child_session = store.create_worker_session(project.project_id, session.session_id,
                                                    session.fencing_token, "d", parent_task_id=parent.task_id)
        store.create_task(**args, session_id=child_session.session_id, role=Role.WORKER,
                          parent_task_id=parent.task_id)
        store.release_session(session.session_id)
        engine.resume_project(self.repo)
        self.assertEqual(store.get_task(parent.task_id).status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(director.calls, [])

    def test_f04_optional_worker_denial_blocks_same_pool_director(self):
        adapter = FakeAdapter("d", script=[FakeScriptStep(returncode=1, stderr="429 quota exceeded"),
                                           FakeScriptStep(stdout="director")])
        engine = self.engine(adapter)
        engine.init_project(self.repo, allowed_providers=["d"], auto_failover=False)
        outcome = engine.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="d",
                                          subtasks=[SubtaskSpec("optional", "d", mandatory=False)])
        self.assertEqual(outcome.task.status, TaskStatus.PAUSED_QUOTA)
        self.assertEqual(len(adapter.calls), 1)

    def test_f04_automatic_and_explicit_admission_include_outside_pool_member(self):
        adapter = FakeAdapter("a")
        engine = self.engine(adapter)
        for name, item in (("a", adapter), ("shadow", FakeAdapter("shadow"))):
            engine.registry.register(item, profile=AgentProfile(name, name, "fixture", quota_pool="shared"))
        engine.store.save_quota_snapshot(QuotaSnapshot("shadow", Availability.EXHAUSTED))
        outcome = engine.run_managed_task(project_path=self.repo, prompt="automatic")
        self.assertEqual(outcome.task.status, TaskStatus.PAUSED_QUOTA)
        with self.assertRaises(PolicyViolationError):
            engine.run_managed_task(project_path=self.repo, prompt="explicit", director_provider="a")
        self.assertEqual(adapter.calls, [])

    def test_f05_mixed_resets_and_null_permission_do_not_admit(self):
        now = int(time.time())
        data = dict(primary=dict(usedPercent=40, resetsAt=now - 60),
                    secondary=dict(usedPercent=100, resetsAt=now + 86400))
        denied = parse_codex_rate_limits_response(dict(rateLimits=data, ordinaryUsageAllowed=False))
        allowed_window = dict(primary=data["primary"])
        unknown = parse_codex_rate_limits_response(dict(rateLimits=allowed_window, ordinaryUsageAllowed=None))
        self.assertEqual(unknown.availability, Availability.UNKNOWN)
        for priority in (TaskPriority.NORMAL, TaskPriority.CRITICAL):
            decision = QuotaRouter(GlobalConfig()).select_provider(
                allowed_providers=["codex"], available_adapters={"codex"}, snapshots={"codex": denied},
                priority=priority)
            self.assertIsNone(decision.selected_provider)

    def test_f06_editor_after_checkpoint_preflight_keeps_its_file(self):
        path = self.repo / "devam.md"
        path.write_text("manual before")
        engine = self.engine(FakeAdapter("d"))
        replace = os.replace

        def edit_before_replace(src, dst, *args, **kwargs):
            path.write_text("manual after")
            return replace(src, dst, *args, **kwargs)

        with patch("oksoko.memory.os.replace", side_effect=edit_before_replace):
            engine.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="d")
        self.assertIn(path.read_text(), ("manual before", "manual after"))

    def test_f07_unknown_alias_inherits_known_reserve(self):
        for local in ({}, {"a": QuotaSnapshot("a", Availability.UNKNOWN)}):
            snapshots = {**local, "b": QuotaSnapshot("b", Availability.AVAILABLE,
                                                    windows=(QuotaWindow("5h", remaining_pct=4),))}
            result = QuotaRouter(GlobalConfig()).select_provider(
                allowed_providers=["a"], available_adapters={"a"}, snapshots=snapshots,
                quota_pools={"a": "shared", "b": "shared"}, project_reserves={"a": 10})
            self.assertIsNone(result.selected_provider)

    def test_f08_bad_stored_window_is_quarantined(self):
        payload = dict(provider="d", availability="available", windows=[dict(name="5h", remaining_pct="bad")])
        self.assertEqual(StateStore._decode_quota_snapshot("d", json.dumps(payload)).availability,
                         Availability.UNKNOWN)

    def test_f09_bound_mcp_quota_reports_only_allowed_profiles(self):
        engine = self.engine(FakeAdapter("d"), FakeAdapter("other"))
        engine.init_project(self.repo, allowed_providers=["d"], quota_reserves={"d": 10, "other": 20})
        server = OksokoMCPServer(engine, bound_project_path=self.repo, read_only=True)
        response = server._call_tool("oksoko_quota", {})
        self.assertEqual(set(response["quotas"]), {"d"})
        self.assertEqual(response["reserves"], {"d": 10})
        # MCP resolves the original binding by project ID, without a global fallback.
        with patch.object(engine.store, "get_project_by_path", return_value=None):
            self.assertEqual(set(server._call_tool("oksoko_quota", {})["quotas"]), {"d"})

    def test_f10_invalid_boolean_diagnostic_omits_value(self):
        with self.assertRaises(ValueError) as failure:
            GlobalConfig.from_dict({"allow_paid_api_fallback": "private-canary"})
        self.assertNotIn("private-canary", str(failure.exception))

    def test_f11_memory_refuses_in_project_alias(self):
        engine = self.engine(FakeAdapter("d"))
        canary = self.repo / "canary"
        canary.write_text("private-canary")
        (self.repo / "devam.md").symlink_to(canary.name)
        with self.assertRaises(SecurityError):
            engine.memory.read(self.repo)
        self.assertEqual(canary.read_text(), "private-canary")
        (self.repo / "devam.md").unlink()
        sidecar = self.repo / "devam.oksoko-checkpoint.md"
        sidecar.symlink_to(canary.name)
        engine.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="d")
        self.assertTrue(sidecar.is_symlink())
        self.assertEqual(canary.read_text(), "private-canary")
        self.assertNotIn("private-canary", engine.memory.read(self.repo)[0])

    def test_f01_publish_failure_rolls_back_prior_replacement(self):
        from oksoko import git_utils

        bundle = self.changed_bundle()
        move = git_utils._restore_move

        def fail_second_publish(root, source, target, *directories):
            if source.name == "new-1" and target.name == "b":
                raise OSError(errno.ENOSPC, "fixture")
            move(root, source, target, *directories)

        with patch.object(git_utils, "_restore_move", side_effect=fail_second_publish):
            with self.assertRaises(OSError):
                restore_deliverable(bundle, self.repo)
        self.assertEqual([(self.repo / name).read_text() for name in ("a", "b")], ["base", "base"])

    def test_f01_process_exit_recovers_before_next_restore(self):
        import subprocess

        bundle = self.changed_bundle()
        program = """
import os, sys
from pathlib import Path
from oksoko import git_utils
move = git_utils._restore_move
def interrupted(root, source, target, *directories):
    move(root, source, target, *directories)
    if source.name == 'new-0':
        os._exit(73)
git_utils._restore_move = interrupted
git_utils.restore_deliverable(Path(sys.argv[1]), Path(sys.argv[2]))
"""
        result = subprocess.run([sys.executable, "-B", "-c", program, str(bundle), str(self.repo)],
                                timeout=10, check=False)
        self.assertEqual(result.returncode, 73)
        self.assertEqual((self.repo / "a").read_text(), "worker")
        # Recovery precedes bundle validation, so a missing next bundle leaves the rolled-back base visible.
        with self.assertRaises(GitError):
            restore_deliverable(self.root / "absent", self.repo)
        self.assertEqual([(self.repo / name).read_text() for name in ("a", "b")], ["base", "base"])
        self.assertEqual(restore_deliverable(bundle, self.repo), ["a", "b"])

    def test_f02_codex_terminal_validation_survives_display_truncation(self):
        from oksoko.runner import ProcessRunner

        adapter = CodexAdapter()
        runner = ProcessRunner(self.root / "logs", max_output_bytes=32)
        completion = '{"type":"turn.completed","usage":{}}'
        output = ['{"type":"thread.started"}', '{"type":"item.updated","text":"' + "x" * 256 + '"}', completion]
        for broken in (False, True):
            text = "\n".join(output + (["{"] if broken else []))
            process = runner.run([sys.executable, "-B", "-c", f"print({text!r})"],
                                 cwd=self.repo, stdout_observer=adapter.stdout_observer())
            self.assertNotIn("turn.completed", process.stdout)
            self.assertEqual(adapter.parse_output(process).ok, not broken)

    def test_f04_dispatch_gate_rechecks_after_process_registration(self):
        adapter = FakeAdapter("d", script=[FakeScriptStep(write_file=("started", "fixture"))])
        engine = self.engine(adapter)
        register = engine.store.update_attempt_pid

        def exhaust(attempt, pid, pgid):
            register(attempt, pid, pgid)
            engine.store.save_quota_snapshot(QuotaSnapshot("d", Availability.EXHAUSTED))

        with patch.object(engine.store, "update_attempt_pid", side_effect=exhaust):
            result = engine.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="d")
        self.assertEqual(result.task.status, TaskStatus.PAUSED_QUOTA)
        self.assertFalse((self.repo / "started").exists())

    def test_f04_cli_and_mcp_apply_same_explicit_admission(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from oksoko.cli import main

        adapter = FakeAdapter("d", quota_snapshot=QuotaSnapshot("d", Availability.EXHAUSTED))
        engine = self.engine(adapter)
        with patch("oksoko.cli.OksokoEngine", return_value=engine):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                status = main(["--project", str(self.repo), "run", "--agent", "d", "fixture"])
        self.assertNotEqual(status, 0)
        server = OksokoMCPServer(engine, bound_project_path=self.repo, read_only=False)
        server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        reply = server.handle_message({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "oksoko_register_session",
                       "arguments": {"project_path": str(self.repo), "provider": "d"}},
        })
        self.assertTrue(reply["result"]["isError"])
        self.assertEqual(adapter.calls, [])

    def test_f05_denial_survives_unknown_refresh_until_affirmative_recovery(self):
        probe = FakeAdapter("codex")
        probe.provider_name = "openai"
        engine = self.engine(probe)
        result = {"accountId": "fixture-account",
                  "rateLimits": {"primary": {"usedPercent": 5, "resetsAt": int(time.time()) - 60}}}
        for permission, expected in ((False, Availability.EXHAUSTED), (None, Availability.EXHAUSTED),
                                     (True, Availability.AVAILABLE)):
            probe.set_quota_snapshot(parse_codex_rate_limits_response({**result, "ordinaryUsageAllowed": permission}))
            self.assertEqual(engine.refresh_quotas(["codex"])["codex"].availability, expected)

    def test_f06_checkpoint_rollback_and_restart_use_only_committed_state(self):
        notes = self.repo / "devam.md"
        notes.write_text("before")
        director = FakeAdapter("d")
        engine = self.engine(director)
        engine.run_managed_task(project_path=self.repo, prompt="initial", director_provider="d")
        before, _ = engine.memory.read(self.repo)
        append = engine.store.append_event

        def fail_checkpoint(kind, *args, **kwargs):
            if kind == "checkpoint.saved":
                notes.write_text("manual edit during transaction")
                raise OSError(errno.ENOSPC, "fixture")
            return append(kind, *args, **kwargs)

        with patch.object(engine.store, "append_event", side_effect=fail_checkpoint):
            with self.assertRaises(OSError):
                engine.run_managed_task(project_path=self.repo, prompt="interrupted", director_provider="d")
        restarted = self.engine(director)
        view, _ = restarted.memory.read(self.repo)
        self.assertIn("initial", before)
        self.assertIn("initial", view)
        self.assertNotIn("interrupted", view)
        self.assertEqual(notes.read_text(), "manual edit during transaction")

    def test_f01_editor_after_preflight_is_restored_on_conflict(self):
        from oksoko import git_utils

        bundle = self.changed_bundle()
        move = git_utils._restore_move

        edited = self.repo.resolve() / "b"

        def edit_before_move(root, source, target, *directories):
            if source == edited and target.name == "old-1":
                source.write_text("manual during publish")
            move(root, source, target, *directories)

        with patch.object(git_utils, "_restore_move", side_effect=edit_before_move):
            with self.assertRaises(GitError):
                restore_deliverable(bundle, self.repo)
        self.assertEqual((self.repo / "a").read_text(), "base")
        self.assertEqual((self.repo / "b").read_text(), "manual during publish")

    def test_f02_accepts_well_formed_success_in_each_supported_shape(self):
        for adapter, output in (
            (CodexAdapter(), '{"type":"thread.started"}\n{"type":"turn.completed","usage":{}}'),
            (ClaudeAdapter(), '{"type":"result","subtype":"success","is_error":false,"result":"done"}'),
            (AgyAdapter(), '{"session_id":"fixture","status":"completed","response":"done"}'),
        ):
            with self.subTest(provider=adapter.name):
                self.assertTrue(adapter.parse_output(ProcessResult(0, output, "", False, False, 0, 1)).ok)

    def test_cancel_waits_for_actual_spawn_when_launch_has_won(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from oksoko.runner import _START_GATE

        engine = self.engine(FakeAdapter("d", script=[FakeScriptStep(sleep_seconds=10)]))
        ready = self.root / "ready"
        release = self.root / "release"
        gate = _START_GATE.replace(
            "agent = subprocess.Popen(sys.argv[5:], pass_fds=pass_fds, env=env)",
            f"from pathlib import Path\n"
            f"    Path({str(ready)!r}).touch()\n"
            f"    while not Path({str(release)!r}).exists(): time.sleep(0.01)\n"
            f"    agent = subprocess.Popen(sys.argv[5:], pass_fds=pass_fds, env=env)",
        )
        cancel_entered = threading.Event()
        cancel = engine.store.request_task_cancel

        def request(*args, **kwargs):
            cancel_entered.set()
            return cancel(*args, **kwargs)

        with patch("oksoko.runner._START_GATE", gate), patch.object(engine.store, "request_task_cancel", request):
            with ThreadPoolExecutor(max_workers=2) as pool:
                running = pool.submit(engine.run_managed_task, project_path=self.repo, director_provider="d",
                                      prompt="fixture")
                try:
                    deadline = time.monotonic() + 5
                    while not ready.exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(ready.exists())
                    task = engine.store.list_tasks()[0]
                    canceled = pool.submit(engine.cancel_task, task.task_id, project_path=self.repo)
                    self.assertTrue(cancel_entered.wait(1))
                    self.assertFalse(engine.store.is_task_cancel_requested(task.task_id))
                finally:
                    release.touch()
                self.assertEqual(canceled.result(timeout=6).status, TaskStatus.CANCELED)
                self.assertEqual(running.result(timeout=6).task.status, TaskStatus.CANCELED)
