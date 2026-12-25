"""Offline recovery, identity, and delivery contracts."""

import errno
import json
import os
import signal
import stat
import sys
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from oksoko import git_utils, runner
from oksoko.adapters.codex import CodexAdapter, parse_codex_rate_limits_response
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine, PolicyViolationError, SubtaskSpec
from oksoko.git_utils import GitError, restore_deliverable
from oksoko.mcp_server import MCPInvalidParamsError, OksokoMCPServer
from oksoko.models import AgentProfile, Availability, CapabilitySupport, Mode, PermissionScope, QuotaSnapshot
from oksoko.models import QuotaWindow, Role, TaskPriority, TaskStatus, team_worker_gate
from oksoko.platform import get_platform
from oksoko.store import StoreError

import test_second_remediation as fixtures


def quota(provider, remaining, *, identity="fixture-account", confidence="high"):
    return QuotaSnapshot(
        provider, Availability.AVAILABLE if remaining else Availability.EXHAUSTED,
        source="fixture", confidence=confidence, account_scope=identity,
        windows=(QuotaWindow("fixture", remaining_pct=remaining),),
    )


class RC5StabilizationTests(unittest.TestCase):
    setUp = fixtures.SecondRemediationTests.setUp
    git = fixtures.SecondRemediationTests.git
    worktree = fixtures.SecondRemediationTests.worktree
    capture = fixtures.SecondRemediationTests.capture

    def engine(self, *adapters, register=True, reserves=None):
        engine = OksokoEngine(paths=resolve_paths(self.root / "state"), registry=AdapterRegistry(list(adapters)))
        if register:
            engine.init_project(self.repo, allowed_providers=[adapter.name for adapter in adapters],
                                auto_failover=False, quota_reserves=reserves)
        return engine

    def run_task(self, engine, **kwargs):
        return engine.run_managed_task(project_path=self.repo, prompt="Inspect fixture", **kwargs)

    def cli(self, engine, *args):
        with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()):
            code = main(["--json", "--project", str(self.repo), *args], engine=engine)
        return code, json.loads(output.getvalue())

    def commit_fixture(self, **files):
        for name, data in files.items():
            path = self.repo / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(data)
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-qm", "fixture files")

    def wait_for(self, read, timeout=8):
        limit = time.monotonic() + timeout
        while time.monotonic() < limit:
            result = read()
            if result:
                return result
            time.sleep(0.01)
        self.fail("Timed out waiting for local fixture")

    def test_optional_unavailable_worker_is_skipped_but_required_worker_blocks(self):
        director, worker = FakeAdapter("d"), FakeAdapter("w")
        engine = self.engine(director, worker)
        engine.disable_adapter("w", persist=False)
        optional = self.run_task(engine, director_provider="d",
                                 subtasks=[SubtaskSpec("Optional", "w", mandatory=False)])
        self.assertEqual(optional.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(optional.worker_results[0]["status"], "blocked")
        self.assertEqual(engine.store.list_child_tasks(optional.task.task_id), [])
        with self.assertRaises(PolicyViolationError):
            self.run_task(engine, director_provider="d", subtasks=[SubtaskSpec("Required", "w")])
        with self.assertRaises(PolicyViolationError):
            self.run_task(engine, director_provider="d",
                          subtasks=[SubtaskSpec("Unknown", "other", mandatory=False)])
        self.assertEqual((len(director.calls), len(worker.calls)), (1, 0))

    def test_cli_recovers_blocked_task_only_when_it_is_eligible(self):
        engine = self.engine(FakeAdapter("d", installed=False))
        blocked = self.run_task(engine, idempotency_key="blocked").task
        self.assertEqual(blocked.status, TaskStatus.BLOCKED)
        self.assertEqual(self.cli(engine, "resume", "--force")[1]["resumed_count"], 0)
        detector = FakeAdapter("d")
        engine = self.engine(detector, register=False)
        code, result = self.cli(engine, "resume", "--force")
        self.assertEqual((code, result["resumed_count"]), (0, 1))
        self.assertEqual(engine.store.get_task(blocked.task_id).status, TaskStatus.SUCCEEDED)
        self.assertEqual(self.cli(engine, "resume", "--force")[1]["resumed_count"], 0)
        self.assertEqual(len(detector.calls), 1)

    def test_resume_uses_required_failure_before_later_quota_preflight(self):
        director = FakeAdapter("d")
        first = FakeAdapter("w", script=[FakeScriptStep(returncode=1, stderr="fixture failure")])
        later = FakeAdapter("later", quota_snapshot=quota("later", 0))
        engine = self.engine(director, first, later)
        project = engine.require_project(self.repo)
        pid = os.fork()
        if pid == 0:
            transition = engine.store.transition_task

            def stop_before_parent(task_id, status, **changes):
                if status == TaskStatus.FAILED and engine.store.get_task(task_id).role == Role.DIRECTOR:
                    os._exit(73)
                return transition(task_id, status, **changes)

            try:
                with patch.object(engine.store, "transition_task", side_effect=stop_before_parent):
                    self.run_task(engine, director_provider="d", idempotency_key="ordered",
                                  subtasks=[SubtaskSpec("Required first", "w"), SubtaskSpec("Required later", "later")])
            finally:
                os._exit(74)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 73)
        original = engine.store.find_task_by_idempotency_key(project.project_id, "ordered")
        self.assertEqual(original.status, TaskStatus.RUNNING)
        with patch.object(engine, "refresh_quotas", side_effect=AssertionError("A settled task does not need telemetry")):
            code, result = self.cli(engine, "resume", "--force")
        self.assertEqual((code, result["resumed_count"]), (2, 1))
        self.assertEqual(engine.store.get_task(original.task_id).status, TaskStatus.FAILED)
        self.assertEqual([c.status for c in engine.store.list_child_tasks(original.task_id)], [TaskStatus.FAILED])
        self.assertFalse(director.calls or first.calls or later.calls)

    def test_checkpoint_publication_recovers_once_with_no_provider_execution(self):
        director = FakeAdapter("d", script=[FakeScriptStep(stdout="Recorded result")])
        engine = self.engine(director)
        project = engine.require_project(self.repo)
        with patch.object(engine.store, "save_checkpoint", side_effect=OSError(errno.ENOSPC, "fixture disk")):
            with self.assertRaises(OSError):
                self.run_task(engine, idempotency_key="checkpoint")
        task = engine.store.find_task_by_idempotency_key(project.project_id, "checkpoint")
        self.assertEqual(task.status, TaskStatus.SUCCEEDED)
        self.assertTrue(engine.store.completion_verified(task.task_id))
        self.assertIsNone(engine.store.get_latest_checkpoint(project.project_id))
        fresh = FakeAdapter("d")
        restarted = self.engine(fresh, register=False)
        first = self.run_task(restarted, idempotency_key="checkpoint")
        self.assertEqual(first.final_output, "Recorded result")
        self.assertIsNotNone(first.checkpoint_id)
        self.assertEqual(first.checkpoint_id, self.run_task(restarted, idempotency_key="checkpoint").checkpoint_id)
        self.assertEqual(restarted.resume_project(self.repo), [])
        self.assertFalse(fresh.calls)
        self.assertEqual(len(restarted.store.list_events(event_type="checkpoint.recovered")), 1)

    def test_checkpoint_staging_error_cannot_replay_verified_execution(self):
        director = FakeAdapter("d")
        engine = self.engine(director)
        with patch.object(engine.store, "_insert_checkpoint_tx", side_effect=OSError(errno.ENOSPC, "fixture disk")):
            with self.assertRaises(OSError):
                self.run_task(engine, idempotency_key="staging")
        replay = self.run_task(engine, idempotency_key="staging")
        self.assertEqual(replay.task.status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(engine.resume_project(self.repo, force=True), [])
        self.assertEqual(len(director.calls), 1)

    def test_gateway_denial_is_diagnostic_and_clean_write_worker_can_resume(self):
        for scope in (PermissionScope.READ_ONLY, PermissionScope.WORKSPACE_WRITE):
            with self.subTest(scope=scope), patch.object(self, "root", self.root / scope.value):
                director = FakeAdapter("d")
                worker = FakeAdapter("w", quota_snapshot=quota("w", 80))
                engine = self.engine(director, worker)
                original = engine.store.update_attempt_pid

                def exhaust_after_registration(attempt_id, pid, pgid):
                    original(attempt_id, pid, pgid)
                    engine.set_quota_snapshot(quota("w", 0))

                steps = [SubtaskSpec("Required", "w", permission_scope=scope)]
                with patch.object(engine.store, "update_attempt_pid", side_effect=exhaust_after_registration):
                    first = self.run_task(engine, director_provider="d", permission_scope=scope, subtasks=steps)
                child = engine.store.list_child_tasks(first.task.task_id)[0]
                self.assertEqual((first.task.status, child.status), (TaskStatus.PAUSED_QUOTA,) * 2)
                self.assertIsNone(child.worktree_path)
                self.assertEqual(engine.store.count_attempts(child.task_id), 0)
                entry, = engine.store.list_attempts(child.task_id)
                self.assertEqual((entry["status"], entry["launch_authorized"]), ("not_started", 0))
                self.assertFalse(director.calls)
                worker.set_quota_snapshot(quota("w", 85))
                if scope == PermissionScope.WORKSPACE_WRITE:
                    worker.enqueue(FakeScriptStep(write_file=("result.txt", "resumed edit")))
                resumed, = engine.resume_project(self.repo, force=True)
                self.assertEqual(resumed.task.status, TaskStatus.SUCCEEDED)
                entries = engine.store.list_attempts(child.task_id)
                self.assertEqual([a["attempt_number"] for a in entries], [1, 2])
                self.assertEqual(engine.store.count_attempts(child.task_id), 1)

    def test_dirty_unstarted_worktree_remains_in_review(self):
        director, worker = FakeAdapter("d"), FakeAdapter("w", quota_snapshot=quota("w", 70))
        engine = self.engine(director, worker)
        original = engine.store.update_attempt_pid

        def deny_with_local_edit(attempt_id, pid, pgid):
            original(attempt_id, pid, pgid)
            child = next(t for t in engine.store.list_tasks() if t.role == Role.WORKER)
            (Path(child.worktree_path) / "local-edit").write_text("preserve")
            engine.set_quota_snapshot(quota("w", 0))

        scope = PermissionScope.WORKSPACE_WRITE
        with patch.object(engine.store, "update_attempt_pid", side_effect=deny_with_local_edit):
            outcome = self.run_task(engine, director_provider="d", permission_scope=scope,
                                    subtasks=[SubtaskSpec("Required", "w", permission_scope=scope)])
        child = engine.store.list_child_tasks(outcome.task.task_id)[0]
        self.assertEqual((outcome.task.status, child.status), (TaskStatus.NEEDS_REVIEW,) * 2)
        self.assertEqual((Path(child.worktree_path) / "local-edit").read_text(), "preserve")
        self.assertEqual(engine.store.count_attempts(child.task_id), 0)
        self.assertEqual(engine.resume_project(self.repo, force=True), [])

    def test_account_switch_same_subscription_preserves_provider_denial(self):
        adapter = FakeAdapter("codex")
        adapter.provider_name = "openai"
        engine = self.engine(adapter)

        def observe(account, allowed, **details):
            observation = parse_codex_rate_limits_response({
                "accountId": account, "ordinaryUsageAllowed": allowed, **details,
                "rateLimits": {"planType": "plus", "primary": {"usedPercent": 10}},
            })
            adapter.set_quota_snapshot(observation)
            return engine.refresh_quotas([adapter.name])[adapter.name]

        denied = observe("fixture-first", False)
        self.assertEqual(denied.subscription_plan, "plus")
        self.assertNotIn("fixture-first", json.dumps(denied.to_dict()))
        for account, extra in (("fixture-different", {}), (None, {}), ("fixture-first", {"modelId": "other"})):
            with self.subTest(account=account, extra=extra):
                self.assertEqual(observe(account, True, **extra), denied)
        with self.assertRaises(StoreError):
            engine.recover_quota("codex", confirmed=True)
        available = observe("fixture-first", True)
        self.assertNotEqual(available, denied)
        self.assertEqual(available.availability, Availability.AVAILABLE)
        self.assertFalse(adapter.calls)

    def test_runtime_recovery_requires_matching_registered_scope_and_confidence(self):
        registry = AdapterRegistry([FakeAdapter("w")])
        profile = AgentProfile("w", "w", "fixture", auth_profile="personal", model="model-a", quota_pool="pool-a")
        agent = registry.get("w")
        registry.register(agent, profile=profile)
        engine = OksokoEngine(paths=resolve_paths(self.root / "state"), registry=registry)
        engine.init_project(self.repo, allowed_providers=["w"], auto_failover=False)
        good = replace(quota("w", 70), auth_profile="personal", model_scope="model-a", quota_pool="pool-a")
        agent.set_quota_snapshot(good)
        agent.enqueue(FakeScriptStep(returncode=1, stderr="429 quota exceeded"))
        self.assertEqual(self.run_task(engine).task.status, TaskStatus.PAUSED_QUOTA)
        held = engine.store.get_quota_snapshot("w")
        # The first matching reading predates the 429 and cannot clear it.
        stale_at = datetime.fromisoformat(held.observed_at) - timedelta(seconds=1)
        agent.set_quota_snapshot(replace(good, observed_at=stale_at.isoformat()))
        self.assertEqual(engine.refresh_quotas(["w"])["w"], held)

        # All subsequent readings use the same timestamp so the identity and
        # confidence assertions are independent of crossing a wall-clock second.
        good = replace(good, observed_at=held.observed_at)
        for changes in ({"confidence": "low"}, {"account_scope": "unknown"}, {"account_scope": "other"},
                        {"auth_profile": "other"}, {"model_scope": "other"}, {"quota_pool": "pool-b"}):
            with self.subTest(changes=changes):
                agent.set_quota_snapshot(replace(good, **changes))
                self.assertEqual(engine.refresh_quotas(["w"])["w"], held)
                with self.assertRaises((PolicyViolationError, StoreError)):
                    engine.recover_quota("w", confirmed=True)
        agent.set_quota_snapshot(good)
        self.assertEqual(engine.refresh_quotas(["w"])["w"].availability, Availability.AVAILABLE)

    def test_old_quota_hold_survives_profile_pool_change(self):
        worker_only = replace(FakeAdapter("p").capabilities(), director_capable=CapabilitySupport.UNSUPPORTED)
        alias = FakeAdapter("alias", capabilities_override=worker_only)
        agent = FakeAdapter("d")
        engine = self.engine(agent, alias)
        engine.registry.register(agent, profile=AgentProfile("d", "d", "fixture", quota_pool="old"))
        engine.registry.register(alias, profile=AgentProfile("alias", "alias", "fixture", quota_pool="old"))
        engine.set_quota_snapshot(quota("d", 80))
        engine._mark_provider_exhausted("d", None, None)
        engine.registry.register(agent, profile=AgentProfile("d", "d", "fixture", quota_pool="new"))
        agent.set_quota_snapshot(quota("d", 90))
        self.assertEqual(engine.refresh_quotas(["d"])["d"].availability, Availability.EXHAUSTED)
        with self.assertRaises(StoreError):
            engine.recover_quota("d", confirmed=True)
        self.assertEqual(self.run_task(engine).task.status, TaskStatus.PAUSED_QUOTA)

    def test_queue_scan_reaches_ready_tasks_on_both_sides_of_unready_page(self):
        director = FakeAdapter("d", quota_snapshot=quota("d", 5))
        worker_only = replace(FakeAdapter("p").capabilities(), director_capable=CapabilitySupport.UNSUPPORTED)
        worker = FakeAdapter("w", capabilities_override=worker_only, quota_snapshot=quota("w", 0))
        engine = self.engine(director, worker, reserves={"d": 20})
        old = self.run_task(engine, idempotency_key="old").task
        for i in range(65):
            task = self.run_task(engine, idempotency_key=f"waiting-{i}", subtasks=[SubtaskSpec("Wait", "w")])
            self.assertEqual(task.task.status, TaskStatus.PAUSED_QUOTA)
        latest = self.run_task(engine, idempotency_key="new").task
        director.set_quota_snapshot(quota("d", 85))
        resumed = engine.resume_project(self.repo, force=True)
        self.assertEqual([result.task.task_id for result in resumed], [old.task_id, latest.task_id])
        self.assertEqual(engine.resume_project(self.repo, force=True), [])
        self.assertEqual(len(director.calls), 2)
        self.assertFalse(worker.calls)

    def test_canonical_git_diff_and_native_checkout_under_projected_rules(self):
        self.commit_fixture(**{".gitattributes": b"kept.txt text eol=crlf\nedit.txt text eol=lf\n",
                              "kept.txt": b"unchanged\n", "edit.txt": b"origin\n"})
        (self.repo / "kept.txt").unlink()
        self.git(self.repo, "checkout", "--", "kept.txt")
        handle = self.worktree()
        worktree = handle.worktree_path
        (worktree / ".gitattributes").write_bytes(b"kept.txt text eol=crlf\nedit.txt text eol=crlf\n")
        (worktree / "edit.txt").write_bytes(b"replacement\r\n")
        bundle = self.capture(handle)
        self.assertEqual([f["path"] for f in bundle.files], [".gitattributes", "edit.txt"])
        self.assertIn(b"+replacement\n", bundle.patch_path.read_bytes())
        self.assertNotIn(b"\r", bundle.patch_path.read_bytes())
        index = self.repo / ".git" / "index"
        old_index = index.read_bytes()
        restore_deliverable(bundle.deliverable_dir, self.repo)
        self.assertEqual((self.repo / "edit.txt").read_bytes(), b"replacement\r\n")
        self.assertEqual((self.repo / "kept.txt").read_bytes(), b"unchanged\r\n")
        self.assertEqual(index.read_bytes(), old_index)
        self.assertFalse((bundle.deliverable_dir / "objects").exists())

    def test_checkout_encoding_is_materialized_and_canonical_patch_is_utf8(self):
        self.commit_fixture(**{".gitattributes": b"text.dat text working-tree-encoding=UTF-16LE eol=lf\n",
                              "text.dat": "before\n".encode("utf-16-le")})
        handle = self.worktree()
        (handle.worktree_path / "text.dat").write_bytes("after \u00e7\n".encode("utf-16-le"))
        bundle = self.capture(handle)
        self.assertEqual([entry["path"] for entry in bundle.files], ["text.dat"])
        self.assertIn("+after \u00e7\n".encode(), bundle.patch_path.read_bytes())
        restore_deliverable(bundle.deliverable_dir, self.repo)
        self.assertEqual((self.repo / "text.dat").read_bytes(), "after \u00e7\n".encode("utf-16-le"))

    def test_checkout_conflict_and_external_filters_fail_closed(self):
        self.commit_fixture(**{".gitattributes": b"edit.txt text eol=crlf\n", "edit.txt": b"origin\n"})
        handle = self.worktree()
        (handle.worktree_path / "edit.txt").write_bytes(b"replacement\n")
        bundle = self.capture(handle)
        (self.repo / "edit.txt").write_bytes(b"local edit\r\n")
        with self.assertRaisesRegex(GitError, "Restore conflict"):
            restore_deliverable(bundle.deliverable_dir, self.repo)
        self.assertEqual((self.repo / "edit.txt").read_bytes(), b"local edit\r\n")
        (handle.worktree_path / ".gitattributes").write_text("edit.txt filter=fixture\n")
        with self.assertRaisesRegex(GitError, "External Git filter"):
            git_utils.capture_worktree_deliverable(handle, self.root / "bundles", "filter")

    def test_restore_preserves_modes_and_rolls_back_concurrent_chmod(self):
        self.commit_fixture(**{"edit": b"origin\n", "runner": b"old\n"})
        repo = self.repo.resolve()
        edit, script = repo / "edit", repo / "runner"
        edit.chmod(0o640)
        script.chmod(0o600)
        handle = self.worktree()
        wt = handle.worktree_path
        for name in ("edit", "runner", "new"):
            (wt / name).write_text("replacement\n")
        (wt / "runner").chmod(0o755)
        bundle = self.capture(handle)
        move = git_utils._restore_move

        def chmod_before_move(root, source, target, *directories):
            if source == edit and target.name.startswith("old-"):
                source.chmod(0o600)
            move(root, source, target, *directories)

        with patch.object(git_utils, "_restore_move", side_effect=chmod_before_move):
            with self.assertRaisesRegex(GitError, "Restore conflict"):
                restore_deliverable(bundle.deliverable_dir, self.repo)
        self.assertEqual(edit.read_bytes(), b"origin\n")
        self.assertEqual(stat.S_IMODE(edit.stat().st_mode), 0o600)
        self.assertFalse((self.repo / "new").exists())
        edit.chmod(0o640)
        restore_deliverable(bundle.deliverable_dir, self.repo)
        self.assertEqual([stat.S_IMODE(path.stat().st_mode) for path in (edit, script, self.repo / "new")],
                         [0o640, 0o700, 0o600])

    def test_cli_and_mcp_status_report_dirty_without_refreshing_index(self):
        self.commit_fixture(**{"tracked": b"unchanged\n"})
        tracked = self.repo / "tracked"
        index = self.repo / ".git" / "index"
        engine = self.engine(FakeAdapter("d"))
        server = OksokoMCPServer(engine, bound_project_path=self.repo)
        server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        original = index.read_bytes()
        for dirty in (False, True):
            with self.subTest(dirty=dirty):
                if dirty:
                    tracked.write_bytes(b"local edit\n")
                info = tracked.stat()
                os.utime(tracked, ns=(info.st_atime_ns, info.st_mtime_ns - 7_000_000_000))
                self.assertEqual(self.cli(engine, "status")[1]["git"]["is_dirty"], dirty)
                rpc = server.handle_message({
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "oksoko_status", "arguments": {"project_path": str(self.repo)}},
                })
                self.assertEqual(json.loads(rpc["result"]["content"][0]["text"])["git"]["is_dirty"], dirty)
                self.assertEqual(index.read_bytes(), original)

    def test_mcp_diagnostic_paths_share_redaction_and_keep_codes(self):
        server = OksokoMCPServer(self.engine(FakeAdapter("d")), bound_project_path=self.repo)
        server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        with patch("oksoko.mcp_server.redact_secrets", return_value="redacted diagnostic") as redact:
            unknown = server.handle_message({"jsonrpc": "2.0", "method": "fixture", "id": "a"})
            with patch("oksoko.mcp_server._validate_tool_args", side_effect=MCPInvalidParamsError("fixture detail")):
                malformed = server.handle_message({"jsonrpc": "2.0", "method": "tools/call", "id": "b",
                                                   "params": {"name": "fixture"}})
            with patch.object(server, "_call_tool", side_effect=RuntimeError("fixture detail")):
                internal = server.handle_message({
                    "jsonrpc": "2.0", "method": "tools/call", "id": "c",
                    "params": {"name": "oksoko_status", "arguments": {"project_path": str(self.repo)}},
                })
        self.assertEqual((unknown["id"], unknown["error"]["code"]), ("a", -32601))
        self.assertEqual((malformed["id"], malformed["error"]["code"]), ("b", -32602))
        self.assertIn("redacted diagnostic", json.dumps(unknown))
        self.assertIn("redacted diagnostic", json.dumps(malformed))
        self.assertIn("redacted diagnostic", json.dumps(internal))
        self.assertEqual(redact.call_count, 3)

    def test_store_checks_child_effect_and_other_immutable_recipe_fields(self):
        engine = self.engine(FakeAdapter("d"), FakeAdapter("w"))
        outcome = self.run_task(engine, director_provider="d", subtasks=[SubtaskSpec(
            "Required", "w", timeout_seconds=10, acceptance_criteria="Reviewed", has_external_side_effects=True,
        )])
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        parent = outcome.task.task_id
        child, = engine.store.list_child_tasks(parent)
        store = engine.store
        self.assertTrue(store.completion_verified(parent))
        for field, changed, saved in (("has_external_side_effects", 0, 1), ("idempotent", 1, 0),
                                      ("timeout_seconds", 11, 10), ("acceptance_criteria", "other", "Reviewed"),
                                      ("priority", TaskPriority.CRITICAL.value, TaskPriority.NORMAL.value),
                                      ("mandatory", 0, 1), ("working_dir", str(self.root.resolve()), child.working_dir)):
            with self.subTest(field=field):
                # Deliberately mutate trusted fixture storage to exercise the Store's final guard.
                with store.transaction() as tx:
                    tx.execute(f"UPDATE tasks SET {field} = ? WHERE task_id = ?", (changed, child.task_id))
                self.assertFalse(store.completion_verified(parent))
                with store.transaction() as tx:
                    tx.execute(f"UPDATE tasks SET {field} = ? WHERE task_id = ?", (saved, child.task_id))
                self.assertTrue(store.completion_verified(parent))
        for mandatory in (False, True):
            for status in (TaskStatus.FAILED, TaskStatus.CANCELED, TaskStatus.PAUSED_QUOTA, TaskStatus.BLOCKED):
                self.assertEqual(team_worker_gate(status, mandatory=mandatory), status if mandatory else None)
            self.assertEqual(team_worker_gate(TaskStatus.NEEDS_REVIEW, mandatory=mandatory), TaskStatus.NEEDS_REVIEW)

    def test_operator_disable_wins_after_group_registration(self):
        agent = FakeAdapter("d", script=[FakeScriptStep(write_file=("launched", "fixture"))])
        engine = self.engine(agent)
        operator = self.engine(FakeAdapter("d"), register=False)
        original = engine.store.update_attempt_pid

        def disable(attempt_id, pid, pgid):
            original(attempt_id, pid, pgid)
            operator.disable_adapter("d")

        with patch.object(engine.store, "update_attempt_pid", side_effect=disable):
            outcome = self.run_task(engine)
        self.assertEqual(outcome.task.status, TaskStatus.BLOCKED)
        self.assertEqual(engine.store.count_attempts(outcome.task.task_id), 0)
        self.assertFalse(engine.registry.is_enabled("d"))
        self.assertFalse((self.repo / "launched").exists())
        self.assertEqual(engine.resume_project(self.repo), [])
        operator.enable_adapter("d")
        self.assertTrue(engine.registry.is_enabled("d"))
        agent.enqueue(FakeScriptStep(stdout="Re-enabled"))
        resumed, = engine.resume_project(self.repo, force=True)
        self.assertEqual(resumed.task.status, TaskStatus.SUCCEEDED)

    def test_output_reader_failure_cannot_produce_terminal_success(self):
        adapter = CodexAdapter()
        executor = runner.ProcessRunner(self.root / "logs")
        records = '\n'.join(('{"type":"thread.started","thread_id":"fixture"}',
                             '{"type":"turn.completed","usage":{}}'))
        real_read = runner._read_bounded
        for stream in (None, "stdout", "stderr"):
            with self.subTest(stream=stream):
                def read(pipe, limit, sink, name, *args, **kwargs):
                    real_read(pipe, limit, sink, name, *args, **kwargs)
                    if name == stream:
                        raise OSError(errno.EIO, "fixture pipe completion")

                with patch.object(runner, "_read_bounded", side_effect=read):
                    result = executor.run([sys.executable, "-B", "-c", f"print({records!r})"], cwd=self.repo,
                                          stdout_observer=adapter.stdout_observer())
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.output_incomplete, stream is not None)
                self.assertEqual(adapter.parse_output(result).ok, stream is None)

    def test_resume_reclaims_dead_owner_before_launch(self):
        engine = self.engine(FakeAdapter("d"))
        project = engine.require_project(self.repo)
        pid = os.fork()
        if pid == 0:
            try:
                with patch.object(engine.store, "record_attempt_start", side_effect=lambda *a, **kw: os._exit(75)):
                    self.run_task(engine, idempotency_key="safe-orphan")
            finally:
                os._exit(76)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 75)
        row = engine.store.find_task_by_idempotency_key(project.project_id, "safe-orphan")
        self.assertEqual(row.status, TaskStatus.RUNNING)
        fresh = FakeAdapter("d")
        engine = self.engine(fresh, register=False)
        code, result = self.cli(engine, "resume", "--force")
        self.assertEqual((code, result["resumed_count"]), (0, 1))
        self.assertEqual(engine.store.get_task(row.task_id).status, TaskStatus.SUCCEEDED)
        self.assertFalse(engine.store.get_lease(project.project_id).active)
        self.assertEqual(len(fresh.calls), 1)

    def test_resume_leaves_live_owner_then_stops_abandoned_group_without_replay(self):
        director = FakeAdapter("d", script=[FakeScriptStep(sleep_seconds=15)])
        engine = self.engine(director)
        project = engine.require_project(self.repo)
        key = "uncertain-effect"
        pid = os.fork()
        if pid == 0:
            try:
                self.run_task(engine, idempotency_key=key, has_external_side_effects=True)
            finally:
                os._exit(76)
        waited = False
        try:
            inspector = self.engine(FakeAdapter("d"), register=False)

            def launched():
                row = inspector.store.find_task_by_idempotency_key(project.project_id, key)
                if row:
                    return next((a for a in inspector.store.list_attempts(row.task_id)
                                 if a["launch_authorized"] and a["status"] == "running"), None)

            attempt = self.wait_for(launched)
            pgid = attempt["pgid"]
            self.assertTrue(get_platform().is_process_group_alive(pgid))
            self.assertEqual(inspector.resume_project(self.repo, force=True), [])
            self.assertTrue(get_platform().is_process_group_alive(pgid))
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
            waited = True
            self.assertEqual(inspector.resume_project(self.repo, force=True), [])
            self.assertFalse(get_platform().is_process_group_alive(pgid))
            row = inspector.store.find_task_by_idempotency_key(project.project_id, key)
            self.assertEqual(row.status, TaskStatus.NEEDS_REVIEW)
            self.assertEqual(inspector.store.count_attempts(row.task_id), 1)
            self.assertFalse(inspector.registry.get("d").calls)
        finally:
            if not waited:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                engine.store.reconcile_stale_leases(project_id=project.project_id)
