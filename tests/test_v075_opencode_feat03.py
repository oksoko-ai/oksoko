"""Offline FEAT-03 regressions for OpenCode free models, routing, and panel pins."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from http.cookies import SimpleCookie
from pathlib import Path
from unittest.mock import Mock, patch

from oksoko.adapters import OpenCodeAdapter, RunRequest
from oksoko.adapters.opencode import OpenCodeModelSelection, OpenCodeRunCapabilities
from oksoko.config import GlobalConfig, load_global_config, update_global_config
from oksoko.core import PolicyViolationError, SubtaskSpec
from oksoko.council import Council
from oksoko.git_utils import GitTimeoutError, worktree_contents
from oksoko.models import Availability, Mode, PermissionScope, RoutingPolicy, TaskStatus
from oksoko.opencode_models import OpenCodeModelHistory, rank_free_models
from oksoko.panel_i18n import translate
from oksoko.provider_install import install_plan
from oksoko.runner import ProcessResult
from oksoko.web import PanelServer

if __package__:
    from .test_v057_auth_flow_and_api import LocalStateCase, SESSION
else:
    from test_v057_auth_flow_and_api import LocalStateCase, SESSION

A = "opencode/alpha-free"
B = "opencode/beta-free"
C = "opencode/charlie-free"
PAID = "opencode/premium"
PROBE = "oksoko.adapters.opencode.run_probe_cmd"
API = "/api/agents/opencode/models"
CATEGORY = "analysis:comparison"
SUCCESS = '{"type":"result","result":"Done"}'
QUOTA = '{"type":"error","error":{"data":{"statusCode":429,"message":"rate limit exceeded"}}}'
UNAVAILABLE = '{"type":"error","error":{"name":"ProviderModelNotFoundError"}}'


class OpenCodeFixture(LocalStateCase):
    def setUp(self):
        super().setUp()
        self.binary = self.root / ("opencode.exe" if os.name == "nt" else "opencode")
        self.binary.write_text("#!/bin/sh\nexit 1\n")
        self.binary.chmod(0o700)
        self.adapter = OpenCodeAdapter()
        self.engine.registry.register(self.adapter)
        self.enterContext(patch.object(self.engine.registry, "discover_optional_clis"))
        self.enterContext(patch.object(self.adapter, "_find_binary", return_value=str(self.binary)))
        # The fixture models a 1.x CLI whose `run --help` lists --pure (v0.7.6 isolation preflight).
        self.enterContext(patch("oksoko.adapters.opencode.probe_run_capabilities",
                                return_value=OpenCodeRunCapabilities("compatible", "1.19.6")))
        self.catalog = self.enterContext(patch(PROBE, return_value=(0, "\n".join((B, A, PAID, "other/x-free")), "")))
        self.history = OpenCodeModelHistory(self.engine.paths.state_dir)

    def pin(self, model):
        return update_global_config(self.engine.paths, lambda config: replace(config, opencode_model=model))


class OpenCodeModelTests(OpenCodeFixture):
    def test_history_is_private_validated_and_ranked_by_role_and_category(self):
        for model, category, role, ok in (
            (A, CATEGORY, "director", False),
            (A, CATEGORY, "director", True),
            (B, CATEGORY, "director", True),
            (C, CATEGORY, "worker", True),
        ):
            self.history.record(model, category, role, ok=ok, duration_seconds=0.01)
        rows = self.history.read()
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0]["duration_ms"], 10)
        self.assertEqual(rank_free_models([C, B, A, PAID], rows, CATEGORY, "director"), (B, A, C))
        self.assertEqual(rank_free_models([B, A, C], rows, CATEGORY, "worker"), (C, A, B))
        self.assertEqual(rank_free_models([B, A, C], rows, "analysis:review", "director"), (A, B, C))
        self.assertEqual(rank_free_models([B, C, A], rows[:1], CATEGORY, "director"), (B, C, A))
        if os.name == "posix":
            self.assertEqual(self.history.path.stat().st_mode & 0o777, 0o600)
        self.history.path.write_text(json.dumps([{**rows[0], "prompt": "discarded"}]))
        self.assertEqual(self.history.read(), [])
        self.history.record(B, CATEGORY, "director", ok=True, duration_seconds=1)
        self.assertEqual([row["model"] for row in self.history.read()], [B])
        self.history.path.write_bytes(b"{broken")
        self.assertEqual(self.history.read(), [])

    def test_concurrent_records_merge_and_unsafe_files_are_ignored(self):
        def write(index):
            self.history.record(A, CATEGORY, "director", ok=bool(index % 2), duration_seconds=0)

        self.history.lock_seconds = 60  # A slow file system must not lose a record here.
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(write, range(32)))
        self.assertEqual(len(self.history.read()), 32)
        if os.name == "posix":
            self.history.path.unlink()
            target = self.root / "outside.json"
            target.write_text("sentinel")
            self.history.path.symlink_to(target)
            self.assertEqual(self.history.read(), [])
            with self.assertRaises(OSError):
                write(0)
            self.assertEqual(target.read_text(), "sentinel")

    def test_pin_config_round_trips_and_rejects_invalid_values(self):
        self.assertEqual(GlobalConfig.from_dict({}).opencode_model, "default")
        self.assertEqual(self.pin(B).to_dict()["opencode_model"], B)
        self.assertEqual(load_global_config(self.engine.paths).opencode_model, B)
        for value in (None, 5, PAID, "other/model-free", "opencode/bad/nested-free", "opencode/-free"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                GlobalConfig.from_dict({"opencode_model": value})

    def test_adapter_rechecks_pin_and_ranks_only_live_free_models(self):
        def run_cli(argv, *, launch_check, **kwargs):
            launch_check()
            return ProcessResult(0, SUCCESS, "", False, False, 0, 1)

        runner = Mock()
        runner.run.side_effect = run_cli
        self.history.record(B, CATEGORY, "worker", ok=True, duration_seconds=1)
        selection = OpenCodeModelSelection(history=tuple(self.history.read()), category=CATEGORY, role="worker")
        request = RunRequest("Compare", self.root)

        def chosen(req=request, options=selection):
            result = self.adapter.execute(req, runner, model_selection=options)
            self.assertTrue(result.ok, result.error_message)
            command = runner.run.call_args.args[0]
            self.assertEqual(command[command.index("--model") + 1], result.raw_metadata["opencode_model"])
            return result.raw_metadata

        self.assertEqual(self.adapter.discover_free_models(), (A, B))
        self.assertEqual(chosen()["opencode_model"], B)
        self.assertEqual(chosen(options=replace(selection, pin=A))["opencode_model"], A)
        self.assertEqual(chosen(replace(request, model=B), replace(selection, pin=A))["opencode_model"], B)
        self.catalog.return_value = (0, PAID + "\n" + B, "")
        self.assertEqual(chosen(options=replace(selection, pin=A))["opencode_fallback_from"], A)
        with patch.dict(os.environ, {"OPENCODE_API_KEY": "blocked"}):
            self.catalog.reset_mock()
            self.assertEqual(self.adapter.discover_free_models(), ())
            self.assertFalse(self.adapter.execute(request, runner).ok)
            self.catalog.assert_not_called()
        write = replace(request, permission_scope=PermissionScope.WORKSPACE_WRITE, isolated_worktree=self.root)
        with self.assertRaisesRegex(ValueError, "explicitly free"):
            self.adapter.build_command(write)
        self.assertFalse(self.adapter.execute(replace(write, isolated_worktree=None), runner).ok)
        self.assertEqual(chosen(write)["opencode_model"], B)

    def test_only_early_structured_model_failures_allow_replay(self):
        for error in (
            QUOTA, UNAVAILABLE,
            '{"type":"error","error":{"name":"ProviderAuthError"}}',
            '{"type":"error","error":{"data":{"statusCode":402,"message":"Payment required"}}}',
        ):
            with self.subTest(error=error):
                result = self.adapter.parse_output(ProcessResult(1, error, "", False, False, 0, 1))
                self.assertTrue(result.raw_metadata["opencode_retryable_model_error"])
                tool = '{"type":"tool_use","part":{"type":"tool"}}'
                output = error + "\n" + tool
                result = self.adapter.parse_output(ProcessResult(1, output, "", False, False, 0, 1))
                self.assertNotIn("opencode_retryable_model_error", result.raw_metadata)

    def test_stderr_is_not_structured_replay_evidence(self):
        for stderr in ("HTTP 429: rate limit exceeded", "HTTP 401: unauthorized"):
            with self.subTest(stderr=stderr):
                proc = ProcessResult(1, '{"type":"error","error":{}}', stderr, False, False, 0, 1)
                result = self.adapter.parse_output(proc)
                self.assertIn(result.error_kind.value, {"quota_exhausted", "auth_required"})
                self.assertNotIn("opencode_retryable_model_error", result.raw_metadata)

    def test_linux_install_plan_uses_official_npm_package(self):
        plan = install_plan("opencode", platform="linux", npm_available=True)
        self.assertEqual((plan["method"], plan["package"], plan["publisher"]), ("npm", "opencode-ai", "Anomaly"))
        self.assertEqual(plan["command"], "npm install -g opencode-ai")

    def test_install_plan_is_platform_specific_and_fails_back_to_manual(self):
        windows = install_plan("opencode", platform="win32", winget_available=True)
        self.assertEqual((windows["method"], windows["package"], windows["publisher"]),
                         ("winget", "Anomaly.OpenCode", "Anomaly"))
        self.assertIn("winget install --id Anomaly.OpenCode --exact", windows["command"])
        macos = install_plan("opencode", platform="darwin", brew_available=True)
        self.assertEqual((macos["method"], macos["package"], macos["publisher"]),
                         ("homebrew", "opencode", "Anomaly"))
        self.assertEqual(macos["command"], "brew install opencode")
        for platform, options in (("win32", {"winget_available": False}),
                                  ("darwin", {"brew_available": False}),
                                  ("linux", {"npm_available": False})):
            with self.subTest(platform=platform):
                manual = install_plan("opencode", platform=platform, **options)
                self.assertEqual(manual["method"], "manual")
                self.assertEqual(manual["url"], "https://opencode.ai/download")


@unittest.skipUnless(os.name == "posix", "Managed process fixture uses POSIX executable scripts")
class OpenCodeManagedTests(OpenCodeFixture):
    def setUp(self):
        super().setUp()
        self.project = self.root / "project"
        self.project.mkdir()
        for argv in (["init", "-q"], ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                    "commit", "-qm", "Base", "--allow-empty"]):
            subprocess.run(["git", *argv], cwd=self.project, check=True, capture_output=True)
        self.engine.init_project(self.project, allowed_providers=["opencode"], routing_policy=RoutingPolicy.AUTO)

    def fake_cli(self, failure, *, prefix="", write=False, write_before_error=False, stderr=""):
        self.binary.write_text(
            "#!/bin/sh\n"
            'while [ "$1" != "--model" ]; do [ "$#" -gt 0 ] || exit 2; shift; done\n'
            f'if [ "$2" = "{A}" ]; then\n'
            + (f"printf '%s\\n' '{prefix}'\n" if prefix else "")
            + ("printf 'partial\\n' > partial.txt\n" if write_before_error else "")
            + (f"printf '%s\\n' '{stderr}' >&2\n" if stderr else "")
            + f"printf '%s\\n' '{failure}'\nexit 1\nfi\n"
            + ("printf 'written\\n' > output.txt\n" if write else "")
            + f"printf '%s\\n' '{SUCCESS}'\n"
        )

    def run_task(self, **kwargs):
        return self.engine.run_managed_task(project_path=self.project, prompt="Compare and choose", timeout_seconds=10, **kwargs)

    def test_auto_routing_and_quota_fallback_use_distinct_verified_attempts(self):
        self.pin(A)
        self.fake_cli(QUOTA)
        outcome = self.run_task()
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED, outcome.task.error_message)
        self.assertEqual(outcome.director_provider, "opencode")
        attempts = self.engine.store.list_attempts(outcome.task.task_id)
        self.assertEqual([row["status"] for row in attempts], ["failed", "succeeded"])
        self.assertTrue(all(row["launch_acknowledged"] for row in attempts))
        self.assertTrue(self.engine.store.completion_verified(outcome.task.task_id))
        self.assertEqual([(row["model"], row["role"], row["ok"]) for row in self.history.read()],
                         [(A, "director", False), (B, "director", True)])
        events = self.engine.store.list_events(task_id=outcome.task.task_id, event_type="opencode.model_attempt")
        self.assertEqual(len(events), 2)
        self.assertIn("fallback_from", str(events[0]))
        self.assertEqual(load_global_config(self.engine.paths).opencode_model, A)

    def test_explicit_and_started_work_do_not_get_a_model_retry(self):
        self.pin(A)
        self.fake_cli(UNAVAILABLE)
        explicit = self.run_task(model=A)
        self.assertEqual(len(self.engine.store.list_attempts(explicit.task.task_id)), 1)
        self.assertNotEqual(explicit.task.status, TaskStatus.SUCCEEDED)
        self.fake_cli(QUOTA, prefix='{"type":"tool_use","part":{"type":"tool"}}')
        started = self.run_task()
        self.assertEqual(len(self.engine.store.list_attempts(started.task.task_id)), 1)
        self.assertNotEqual(started.task.status, TaskStatus.SUCCEEDED)

    def test_empty_error_with_quota_stderr_does_not_replay_a_model(self):
        self.pin(A)
        self.fake_cli('{"type":"error","error":{}}', stderr="HTTP 429: rate limit exceeded")
        result = self.run_task()
        self.assertEqual(result.task.error_kind.value, "quota_exhausted")
        self.assertEqual(len(self.engine.store.list_attempts(result.task.task_id)), 1)
        self.assertEqual([row["model"] for row in self.history.read()], [A])

    def test_team_worker_retries_model_unavailability_in_isolated_checkout(self):
        self.pin(A)
        self.fake_cli(UNAVAILABLE, write=True)
        self.engine.init_project(self.project, allowed_providers=["fixture", "opencode"], routing_policy=RoutingPolicy.AUTO)
        self.worker.set_quota_snapshot(self.quota(90))
        outcome = self.run_task(
            director_provider="fixture", mode=Mode.TEAM, permission_scope=PermissionScope.WORKSPACE_WRITE,
            subtasks=[SubtaskSpec("Compare and edit", "opencode", PermissionScope.WORKSPACE_WRITE)],
        )
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED, outcome.task.error_message)
        self.assertFalse((self.project / "output.txt").exists())
        worker = outcome.worker_results[0]
        self.assertEqual(worker["provider"], "opencode")
        self.assertEqual([(row["model"], row["role"], row["ok"]) for row in self.history.read()],
                         [(A, "worker", False), (B, "worker", True)])

    def _cancel_retained(self, worker, finalize_first, *, success=False):
        self.worker.set_quota_snapshot(self.quota(90))
        self.pin(A)
        if success:
            self.binary.write_text(f"#!/bin/sh\necho partial > partial.txt\necho '{SUCCESS}'\n")
        else:
            self.fake_cli(QUOTA, write_before_error=True)
        self.engine.init_project(self.project, allowed_providers=["fixture", "opencode"], routing_policy=RoutingPolicy.AUTO)
        store = self.engine.store
        execute = self.engine._safe_execute_adapter
        canceled = []

        def intercept(provider, *args, **kwargs):
            result = execute(provider, *args, **kwargs)
            if provider == "opencode":
                self.assertEqual(result.ok, success)
                task = store.get_attempt_task_id(kwargs["attempt_id"])
                canceled.append(task)
                code = ("import sys; from pathlib import Path; from oksoko.store import StateStore; "
                        "db = StateStore(Path(sys.argv[1]), create=False); db.request_task_cancel(sys.argv[2])")
                if finalize_first:
                    code += "; db.finalize_task_cancel(sys.argv[2])"
                subprocess.run([sys.executable, "-B", "-c", code, str(store.db_path), task], check=True)
            return result

        options = dict(director_provider="opencode", idempotent=True)
        if worker:
            options = dict(director_provider="fixture", mode=Mode.TEAM, subtasks=[
                SubtaskSpec("Edit files", "opencode", PermissionScope.WORKSPACE_WRITE, idempotent=True)])
        with patch.object(self.engine, "_safe_execute_adapter", side_effect=intercept):
            self.run_task(permission_scope=PermissionScope.WORKSPACE_WRITE, **options)
        (task_id,) = canceled
        task = store.finalize_task_cancel(task_id)
        self.assertTrue(task.cancel_requested)
        self.assertEqual(task.status, TaskStatus.NEEDS_REVIEW)
        self.assertTrue((Path(task.worktree_path) / "partial.txt").is_file())
        (attempt,) = store.list_attempts(task_id)
        self.assertEqual(store.get_session(attempt["session_id"]).status, "needs_review")

    def test_worker_cancel_after_successful_write(self):
        self._cancel_retained(worker=True, finalize_first=True, success=True)

    def test_director_cancel_after_successful_write(self):
        self._cancel_retained(worker=False, finalize_first=False, success=True)

    def test_worker_cancel_before_retained_review(self):
        self._cancel_retained(worker=True, finalize_first=True)

    def test_director_cancel_after_retained_review(self):
        self._cancel_retained(worker=False, finalize_first=False)

    def test_worker_cancel_after_retained_review(self):
        self._cancel_retained(worker=True, finalize_first=False)

    def test_director_cancel_before_retained_review(self):
        self._cancel_retained(worker=False, finalize_first=True)

    def test_changed_idempotent_worker_checkout_stops_all_replay(self):
        self.pin(A)
        self.fake_cli(QUOTA, write_before_error=True)
        self.worker.set_quota_snapshot(self.quota(90))
        self.engine.init_project(self.project, allowed_providers=["fixture", "opencode"], routing_policy=RoutingPolicy.AUTO)
        result = self.run_task(
            director_provider="fixture", mode=Mode.TEAM, permission_scope=PermissionScope.WORKSPACE_WRITE,
            subtasks=[SubtaskSpec("Edit files", "opencode", PermissionScope.WORKSPACE_WRITE, idempotent=True)],
        )
        (worker,) = result.worker_results
        self.assertEqual(worker["status"], "needs_review")
        self.assertEqual(worker["failovers"], [])
        self.assertEqual(self.worker.calls, [])
        self.assertEqual([(row["role"], row["model"]) for row in self.history.read()], [("worker", A)])
        saved = self.engine.store.get_task(worker["task_id"])
        self.assertEqual(saved.status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(worker["worktree_preserved"], saved.worktree_path)
        self.assertEqual((Path(saved.worktree_path) / "partial.txt").read_text(), "partial\n")
        (attempt,) = self.engine.store.list_attempts(saved.task_id)
        self.assertEqual(self.engine.store.get_session(attempt["session_id"]).status, "needs_review")

    def test_changed_idempotent_director_checkout_stops_all_replay(self):
        self.pin(A)
        self.fake_cli(QUOTA, write_before_error=True)
        self.worker.set_quota_snapshot(self.quota(90))
        self.engine.init_project(self.project, allowed_providers=["fixture", "opencode"], routing_policy=RoutingPolicy.AUTO)
        result = self.run_task(
            director_provider="opencode", permission_scope=PermissionScope.WORKSPACE_WRITE, idempotent=True,
        )
        self.assertEqual(result.task.status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(result.failovers, [])
        self.assertEqual(self.worker.calls, [])
        self.assertEqual([(row["role"], row["model"]) for row in self.history.read()], [("director", A)])
        self.assertEqual((Path(result.task.worktree_path) / "partial.txt").read_text(), "partial\n")
        self.assertIn("retained for review", result.needs_human_action)
        self.assertEqual(self.engine.store.get_session(result.session.session_id).status, "needs_review")

    def test_changed_worker_checkout_stops_provider_failover_on_stderr_quota(self):
        self.pin(A)
        self.fake_cli('{"type":"error","error":{}}', write_before_error=True,
                      stderr="HTTP 429: rate limit exceeded")
        self.worker.set_quota_snapshot(self.quota(90))
        self.engine.init_project(self.project, allowed_providers=["fixture", "opencode"], routing_policy=RoutingPolicy.AUTO)
        result = self.run_task(
            director_provider="fixture", mode=Mode.TEAM, permission_scope=PermissionScope.WORKSPACE_WRITE,
            subtasks=[SubtaskSpec("Edit files", "opencode", PermissionScope.WORKSPACE_WRITE, idempotent=True)],
        )
        (worker,) = result.worker_results
        self.assertEqual((worker["provider"], worker["status"], worker["error_kind"]),
                         ("opencode", "needs_review", "quota_exhausted"))
        self.assertEqual(worker["failovers"], [])
        self.assertEqual(self.worker.calls, [])
        saved = self.engine.store.get_task(worker["task_id"])
        self.assertEqual(saved.status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(worker["worktree_preserved"], saved.worktree_path)
        self.assertEqual((Path(saved.worktree_path) / "partial.txt").read_text(), "partial\n")
        (attempt,) = self.engine.store.list_attempts(saved.task_id)
        self.assertEqual(self.engine.store.get_session(attempt["session_id"]).status, "needs_review")

    def test_worker_verification_timeout_preserves_quota_after_result(self):
        self.pin(A)
        self.fake_cli(QUOTA, prefix=SUCCESS, write_before_error=True)
        self.worker.set_quota_snapshot(self.quota(90))
        self.engine.init_project(self.project, allowed_providers=["fixture", "opencode"], routing_policy=RoutingPolicy.AUTO)

        def fingerprint(worktree):
            if (worktree.worktree_path / "partial.txt").exists():
                raise GitTimeoutError("Git timed out")
            return worktree_contents(worktree)

        with patch("oksoko.core.worktree_contents", side_effect=fingerprint) as comparison:
            result = self.run_task(
                director_provider="fixture", mode=Mode.TEAM, permission_scope=PermissionScope.WORKSPACE_WRITE,
                subtasks=[SubtaskSpec("Edit files", "opencode", PermissionScope.WORKSPACE_WRITE, idempotent=True)],
            )
        self.assertEqual(comparison.call_count, 2)
        (worker,) = result.worker_results
        self.assertEqual(worker["status"], "needs_review")
        self.assertEqual(worker["error_kind"], "quota_exhausted")
        self.assertEqual(worker["replay_blocked_reason"], "quota_after_result")
        self.assertEqual(worker["error_message"], translate("en", "error.quota_after_result"))
        self.assertTrue((Path(worker["worktree_preserved"]) / "partial.txt").is_file())
        self.assertEqual(self.worker.calls, [])

    def test_explicit_council_member_uses_free_models_and_records_council_outcome(self):
        self.pin(B)
        self.fake_cli(UNAVAILABLE)
        self.worker.set_quota_snapshot(self.quota(90))
        self.engine.init_project(self.project, allowed_providers=["fixture", "opencode"], routing_policy=RoutingPolicy.AUTO)
        council = Council(self.engine, self.project)
        result = council.run("Compare options", members=["opencode", "fixture"], chair="fixture", timeout=10)
        self.assertIn("opencode", {member["provider"] for member in result["reviewers"]})
        self.assertTrue(any(row["role"] == "council" and row["model"] == B and row["ok"]
                            and row["category"] == CATEGORY
                            for row in self.history.read()))

    def test_default_council_runs_opencode_with_verified_catalog_and_unknown_quota(self):
        self.pin(B)
        self.fake_cli(UNAVAILABLE)
        self.worker.set_quota_snapshot(self.quota(90))
        self.engine.init_project(self.project, allowed_providers=["fixture", "opencode"], routing_policy=RoutingPolicy.AUTO)
        self.assertEqual(self.adapter.probe_quota().availability, Availability.UNKNOWN)
        result = Council(self.engine, self.project).run("Compare options", chair="fixture", timeout=10)
        self.assertIn("opencode", {member["provider"] for member in result["reviewers"]})
        self.assertTrue(any(row["role"] == "council" and row["model"] == B and row["ok"]
                            and row["category"] == CATEGORY
                            for row in self.history.read()))

    def test_default_council_excludes_opencode_with_quota_hold_or_no_free_models(self):
        self.worker.set_quota_snapshot(self.quota(90))
        self.engine.init_project(self.project, allowed_providers=["fixture", "opencode"], routing_policy=RoutingPolicy.AUTO)
        council = Council(self.engine, self.project)
        exhausted = replace(self.adapter.probe_quota(), availability=Availability.EXHAUSTED,
                            confidence="high", retry_after_seconds=300)
        with patch.object(self.adapter, "probe_quota", return_value=exhausted):
            eligible, skipped = council._eligible(["fixture", "opencode"], explicit=False)
        self.assertEqual(eligible, ["fixture"])
        self.assertEqual(skipped["opencode"][0], "quota_wait")
        self.catalog.return_value = (0, PAID, "")
        eligible, skipped = Council(self.engine, self.project)._eligible(["fixture", "opencode"], explicit=False)
        self.assertEqual(eligible, ["fixture"])
        self.assertEqual(skipped["opencode"][0], "eligibility_denied")

    def test_routing_excludes_missing_unverified_paid_and_disallowed(self):
        for policy in (RoutingPolicy.AUTO, RoutingPolicy.MAX_QUOTA):
            self.engine.init_project(self.project, allowed_providers=["opencode"], routing_policy=policy)
            decision = self.engine.explain_route(self.project, probe=True)
            self.assertTrue(next(row for row in decision["candidates"] if row["provider"] == "opencode")["eligible"])
        with patch.object(self.adapter, "_find_binary", return_value=None):
            denied = self.engine.explain_route(self.project, probe=True)["candidates"][0]
            self.assertFalse(denied["eligible"])
        with patch.dict(os.environ, {"OPENCODE_API_KEY": "blocked"}):
            denied = self.engine.explain_route(self.project, probe=True)["candidates"][0]
            self.assertFalse(denied["eligible"])
        self.catalog.return_value = (0, PAID, "")
        self.assertFalse(self.engine.explain_route(self.project, probe=True)["candidates"][0]["eligible"])
        self.engine.init_project(self.project, allowed_providers=["fixture"])
        self.assertNotIn("opencode", [row["provider"] for row in self.engine.explain_route(self.project, probe=True)["candidates"]])


class OpenCodePanelTests(OpenCodeFixture):
    def setUp(self):
        super().setUp()
        self.server = self.run_server(PanelServer)

    def request(self, method, path=API, expected=200, *, model=None, bearer=True, headers=None):
        outgoing = {"Origin": self.server.origin}
        if bearer:
            outgoing["Authorization"] = f"Bearer {self.server.token}"
        body = None
        if model is not None:
            outgoing["Content-Type"] = "application/json"
            body = json.dumps({"model": model})
        outgoing.update(headers or {})
        with closing(self.connection(*self.server.server_address, timeout=5)) as connection:
            connection.request(method, path, body, outgoing)
            response = connection.getresponse()
            raw = response.read()
            self.assertNotIn(self.server.token.encode(), raw)
            self.assertEqual(response.status, expected, raw)
            return json.loads(raw), response.headers

    def test_model_status_and_pin_save_reset(self):
        self.history.record(B, CATEGORY, "director", ok=True, duration_seconds=0.01)
        status, _ = self.request("GET")
        self.assertEqual(status["free_models"], [A, B])
        self.assertEqual(status["pin"], "default")
        self.assertEqual(status["history"][0]["model"], B)
        for invalid in (PAID, C, "other/model-free"):
            self.request("POST", expected=400, model=invalid)
        status, _ = self.request("POST", model=B)
        self.assertTrue(status["pin_available"])
        self.assertEqual(load_global_config(self.engine.paths).opencode_model, B)
        payload, _ = self.request("GET", "/api/agents/status")
        card = next(row for row in payload["agents"] if row["id"] == "opencode")
        self.assertEqual(card["opencode_models"]["pin"], B)
        self.assertEqual(card["opencode_models"]["free_models"], [A, B])
        self.catalog.return_value = (0, PAID, "")
        status, _ = self.request("GET")
        self.assertFalse(status["free_available"])
        self.assertEqual(status["pin"], B)
        self.request("POST", model="default")
        self.assertEqual(load_global_config(self.engine.paths).opencode_model, "default")

    def test_disabled_opencode_does_not_probe_or_dispatch(self):
        project = self.root / "project"
        project.mkdir()
        self.engine.init_project(project, allowed_providers=["opencode"])
        self.request("POST", model=B)
        update_global_config(self.engine.paths, lambda config: replace(config, disabled_adapters=["opencode"]))
        self.catalog.reset_mock()
        status, _ = self.request("GET")
        self.assertEqual(status["pin"], B)
        self.assertEqual(status["free_models"], [])
        self.assertFalse(status["pin_available"])
        with self.assertRaisesRegex(PolicyViolationError, "opencode.*disabled"):
            self.engine.run_managed_task(project_path=project, prompt="Compare options", director_provider="opencode")
        self.catalog.assert_not_called()

        update_global_config(self.engine.paths, lambda config: replace(config, disabled_adapters=[]))
        self.catalog.return_value = (0, PAID + "\n" + A, "")
        status, _ = self.request("GET")
        self.assertEqual(status["free_models"], [A])
        self.assertEqual(status["pin"], B)
        self.assertFalse(status["pin_available"])

    def test_post_revalidates_the_catalog_even_when_get_cached_an_older_list(self):
        status, _ = self.request("GET")
        self.assertEqual(status["free_models"], [A, B])
        self.catalog.return_value = (0, "\n".join(("opencode/alpha", C)), "")
        self.request("POST", expected=400, model=A)
        self.assertEqual(load_global_config(self.engine.paths).opencode_model, "default")
        payload, _ = self.request("GET", "/api/agents/status")
        card = next(row for row in payload["agents"] if row["id"] == "opencode")
        self.assertEqual(card["opencode_models"]["free_models"], [C])
        status, _ = self.request("POST", model=C)
        self.assertTrue(status["pin_available"])
        self.assertEqual(load_global_config(self.engine.paths).opencode_model, C)

    def test_agent_card_has_labeled_live_catalog_refresh(self):
        static = Path(__file__).resolve().parents[1] / "src/oksoko/ui/static/js"
        control = (static / "views/agents.js").read_text(encoding="utf-8").split(
            "function opencodeModelControl", 1)[1].split("function agentCard", 1)[0]
        self.assertIn('button(t("opencodeRefreshModels")', control)
        self.assertIn("run(refresh, error", control)
        self.assertIn('await get("/api/agents/opencode/models");\n    await ctx.refresh();', control)
        self.assertIn("select), save, refresh)", control)
        self.assertIn('opencodeRefreshModels: ["Refresh models", "Modelleri yenile"]',
                      (static / "i18n.js").read_text(encoding="utf-8"))

    def test_model_pin_requires_auth_csrf_control_context_and_writable_store(self):
        self.request("GET", expected=401, bearer=False)
        self.request("POST", expected=401, model=A, bearer=False)
        session, headers = self.request("POST", SESSION)
        cookie = SimpleCookie(headers["Set-Cookie"])["oksoko_session"]
        browser = {"Cookie": f"{cookie.key}={cookie.value}"}
        self.request("POST", expected=403, model=A, bearer=False, headers=browser)
        browser["X-Oksoko-CSRF"] = session["csrf_token"]
        self.request("POST", model=A, bearer=False, headers=browser)
        with patch.object(self.engine.store, "_read_only", True):
            self.request("GET")
            self.request("POST", expected=403, model=B)
        with patch.object(self.engine, "require_control_context", side_effect=PolicyViolationError("denied")):
            self.request("POST", expected=403, model=B)
        self.assertEqual(load_global_config(self.engine.paths).opencode_model, A)
