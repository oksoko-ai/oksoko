"""Regressions for project approval, launch fencing, and recovery races."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from oksoko import git_utils
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.opencode import OpenCodeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.billing import BillingEvidence
from oksoko.config import GlobalConfig, resolve_paths, save_global_config
from oksoko.conversation import ConversationError, ConversationService
from oksoko.core import OksokoEngine, PolicyViolationError, WorkerUnavailable
from oksoko.models import (
    AgentProfile, Availability, ErrorKind, Mode, PermissionScope, QuotaSnapshot, QuotaWindow, Role, TaskPriority,
    TaskStatus,
)
from oksoko.onboarding import OnboardingError, OnboardingService
from oksoko.quota import merge_quota_observation
from oksoko.runner import ProcessRunner
from oksoko.store import LeaseConflictError
from oksoko.web import PanelJobs
from oksoko.work_folders import WorkFolders


class ReleaseAuditTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "PATH": os.defpath, "OKSOKO_WEB_PROJECT_ROOT": str(self.root),
        }, clear=True))
        self.paths = resolve_paths(self.root / "state")
        self.adapter = FakeAdapter("fixture")
        self.second = FakeAdapter("second")
        self.engine = OksokoEngine(
            paths=self.paths, registry=AdapterRegistry([self.adapter, self.second]),
        )
        self.repo = self.root / "project"
        self.repo.mkdir()
        save_global_config(self.paths, GlobalConfig(allowed_providers=["fixture"], max_retries=0))
        self.project = self.engine.init_project(self.repo)

    def git(self, root, *args):
        result = git_utils._run_git(list(args), root, isolated_config=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def init_git(self):
        self.git(self.repo, "init", "--template=", "-b", "main")
        (self.repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
        (self.repo / "example.txt").write_text("original\n", encoding="utf-8")
        self.git(self.repo, "add", ".")
        self.commit(self.repo)

    def commit(self, root):
        self.git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "--allow-empty", "-m", "Fixture")

    def test_project_routing_approval_compares_in_write_transaction(self):
        service = OnboardingService(self.engine, WorkFolders([], self.engine._expected_state_roots()))
        verified = service.verify({"providers": ["fixture", "second"]})
        self.assertTrue(all(item["admitted"] for item in verified["providers"]))
        other = OksokoEngine(paths=self.paths, registry=self.engine.registry)
        for request in (
            {"project_id": self.project.project_id, "add_provider": "second"},
            {"providers": ["fixture", "second"], "workspace": {"folder": self.repo.name}},
        ):
            with self.subTest(request=request):
                self.engine.update_project_config(self.repo, allowed_providers=["fixture"])
                plan = service.plan(request)
                approved_plan = service._approved_plan
                checks = 0

                def revoke_after_last_check(data):
                    nonlocal checks
                    checked = approved_plan(data)
                    checks += 1
                    if checks == 2:
                        other.update_project_config(self.repo, allowed_providers=["second"])
                    return checked

                with patch.object(service, "_approved_plan", side_effect=revoke_after_last_check):
                    with self.assertRaises(OnboardingError) as refused:
                        service.complete({"plan": request, "digest": plan["digest"], "approved": True})
                self.assertEqual(refused.exception.status, 409)
                self.assertEqual(other.require_project(self.repo).allowed_providers, ["second"])

    def test_workspace_registration_declines_a_project_created_after_approval(self):
        service = OnboardingService(self.engine, WorkFolders([], self.engine._expected_state_roots()))
        service.verify({"providers": ["fixture"]})
        new_project = self.root / "new"
        new_project.mkdir()
        request = {"providers": ["fixture"], "workspace": {"folder": new_project.name}}
        plan = service.plan(request)
        register = self.engine.store.register_project

        def concurrent_registration(*args, **kwargs):
            register(new_project, allowed_providers=["second"])
            return register(*args, **kwargs)

        with patch.object(self.engine.store, "register_project", side_effect=concurrent_registration):
            with self.assertRaises(OnboardingError) as refused:
                service.complete({"plan": request, "digest": plan["digest"], "approved": True})
        self.assertEqual(refused.exception.status, 409)
        self.assertEqual(self.engine.require_project(new_project).allowed_providers, ["second"])

    def test_cleanup_retry_compares_tip_at_ref_deletion_after_scratch_checkout_is_gone(self):
        self.init_git()
        self.adapter.explicit_dispatch_only = True

        def run():
            return self.engine.run_managed_task(
                project_path=self.repo, director_provider="fixture", prompt="Inspect",
                permission_scope=PermissionScope.WORKSPACE_WRITE, idempotency_key="cleanup", allow_no_changes=True,
            )

        with patch("oksoko.core.remove_isolated_worktree", return_value=False):
            task = run().task
        branch = f"oksoko/{task.task_id}"
        ref = f"refs/heads/{branch}"
        tip = self.git(self.repo, "rev-parse", ref)
        self.git(self.repo, "worktree", "remove", "--force", task.worktree_path)
        self.commit(self.repo)
        advanced = self.git(self.repo, "rev-parse", "HEAD")
        run_git = git_utils._run_git

        def advance_at_deletion(args, *call_args, **kwargs):
            if args[:2] == ["branch", "-D"] or (args[0] == "update-ref" and "-d" in args):
                moved = run_git(["update-ref", ref, advanced, tip], self.repo)
                self.assertEqual(moved.returncode, 0, moved.stderr)
            return run_git(args, *call_args, **kwargs)

        with patch.object(git_utils, "_run_git", side_effect=advance_at_deletion):
            run()
        self.assertEqual(self.git(self.repo, "rev-parse", ref), advanced)
        cleanup = self.engine.store.inspect_project_queue(task.project_id)[0]
        self.assertTrue(cleanup["cleanup_pending"])
        event, = self.engine.store.list_events(task_id=task.task_id, event_type="worktree.cleanup_fingerprint")
        self.assertEqual(event["payload"]["branch_tip"], tip)
        pending, = self.engine.store.list_events(task_id=task.task_id, event_type="worktree.cleanup_pending")
        self.assertEqual(pending["payload"]["branch"], branch)

    def test_cleanup_leaves_branch_checked_out_elsewhere_at_the_recorded_tip(self):
        self.init_git()
        handle = git_utils.create_isolated_worktree(self.repo, self.root / "trees", "fixture")
        self.git(self.repo, "worktree", "remove", str(handle.worktree_path))
        reused = self.root / "operator"
        self.git(self.repo, "worktree", "add", str(reused), handle.branch_name)
        self.assertFalse(git_utils.remove_isolated_worktree(handle))
        self.assertEqual(self.git(reused, "symbolic-ref", "--short", "HEAD"), handle.branch_name)

    def test_named_profile_changes_at_durable_gate_and_reloads_registry(self):
        old_home = self.home / "old-profile"
        new_home = self.home / "new-profile"
        for home in (old_home, new_home):
            home.mkdir(mode=0o700)
        name = "codex-2"

        def config(root):
            profiles = {name: {"provider": "codex", "config_root": str(root), "label": ""}} if root else {}
            return GlobalConfig(auth_profiles=profiles)

        for replacement, explicit_config in ((None, False), (new_home, False), (new_home, True)):
            with self.subTest(replacement=replacement, explicit_config=explicit_config):
                save_global_config(self.paths, config(old_home))
                engine = OksokoEngine(paths=self.paths, config=GlobalConfig() if explicit_config else None)
                original = engine.registry.get(name)
                self.assertIsInstance(original, CodexAdapter)
                project = engine.init_project(self.repo, allowed_providers=[name])
                session = engine.store.create_director_session(
                    project.project_id, name, Mode.SOLO, permission_scope=PermissionScope.READ_ONLY,
                )
                task, _ = engine.store.create_task(
                    project_id=project.project_id, session_id=session.session_id,
                    director_provider=name, assigned_provider=name, role=Role.DIRECTOR, mode=Mode.SOLO,
                    description="Fixture", working_dir=project.canonical_path,
                )
                engine.store.transition_task(
                    task.task_id, TaskStatus.RUNNING, expected_session_id=session.session_id,
                    expected_fencing_token=session.fencing_token,
                )
                attempt = engine.store.record_attempt_start(task.task_id, session.session_id, name, 1, None)
                launch = Mock()
                authorize = engine.store.authorize_attempt_launch

                def replace_before_gate(*args, **kwargs):
                    # The preflight still holds the old adapter when the launch gate is reached.
                    save_global_config(self.paths, config(replacement))
                    return authorize(*args, **kwargs)

                with patch.object(engine.store, "authorize_attempt_launch", side_effect=replace_before_gate), \
                     patch.object(engine, "_require_billing"):
                    with self.assertRaises(WorkerUnavailable):
                        engine._authorize_launch(
                            attempt, launch, name, TaskPriority.NORMAL, adapter=original, in_process=True,
                        )
                self.assertFalse(engine.store.list_attempts(task.task_id)[0]["launch_authorized"])
                engine.store.release_session(session.session_id, status="failed")
                launch.assert_not_called()
                engine.refresh_config()
                current = engine.registry.get(name)
                if replacement is None:
                    self.assertIsNone(current)
                    self.assertFalse(engine.registry.is_enabled(name))
                else:
                    self.assertIsNot(current, original)
                    self.assertEqual(current.config_root, replacement)

    def test_expert_quota_status_does_not_refresh_stale_sibling_seats(self):
        save_global_config(self.paths, GlobalConfig(route_named_accounts=True))
        self.engine.refresh_config()
        now = datetime.now(timezone.utc)
        snapshots = []
        for number, percentage, age in ((3, 80, 0), (4, 0, 600)):
            name = f"codex-{number}"
            self.engine.registry.register(FakeAdapter(name), profile=AgentProfile(name, "codex", "openai", auth_profile=name))
            snapshot = QuotaSnapshot(
                name, Availability.AVAILABLE if percentage else Availability.EXHAUSTED,
                observed_at=(now - timedelta(seconds=age)).isoformat(), source="codex_app_server:fixture",
                confidence="high", quota_pool=self.engine.registry.quota_pool_for(name),
                account_scope="codex:fixture", auth_profile=name, seat_scope=f"{number:064x}",
                windows=(QuotaWindow("5h", remaining_pct=percentage, reset_at=(now + timedelta(hours=1)).isoformat()),),
            )
            self.engine.store.save_quota_snapshot(snapshot)
            snapshots.append(snapshot)
        fresh, stale = snapshots
        project = replace(self.project, allowed_providers=[fresh.provider])
        jobs = PanelJobs.__new__(PanelJobs)
        jobs.engine = self.engine
        jobs.quota_refresh = threading.Lock()
        with patch.object(self.engine.registry, "safe_probe_quota", return_value=replace(stale, observed_at=now.isoformat())) as probe:
            status = jobs.quota_state(project, expert=True, billing_evidence={fresh.provider: BillingEvidence("subscription")})
            self.assertIn("expert", status)
            probe.assert_not_called()
            self.assertEqual(self.engine.store.get_quota_snapshot(stale.provider), stale)
            self.assertEqual(status["expert"]["quota_candidates"][fresh.provider]["status"], "shared_pool_exhausted")

            self.engine._route(
                project=project, initial_selection=True, allowed_providers=project.allowed_providers,
                available_adapters={fresh.provider}, quota_pools=self.engine._quota_pools_map(), apply_billing=False,
            )
            probe.assert_called_once_with(stale.provider)

    def test_passive_explicit_model_explanation_does_not_start_provider_processes(self):
        codex, opencode = CodexAdapter(), OpenCodeAdapter()
        for adapter in (codex, opencode):
            self.engine.registry.register(adapter)
        self.engine.update_project_config(self.repo, allowed_providers=["codex", "opencode"])
        with patch.object(codex, "native_context", return_value=object()), \
             patch.object(codex, "discover_native") as codex_probe, \
             patch.object(codex, "live_model_catalog") as catalog, \
             patch.object(opencode, "discover_free_models", return_value=()) as opencode_probe, \
             patch("oksoko.core.git_checkout_root") as git_probe:
            self.engine.explain_route(self.repo, model="gpt-5.4", scope=PermissionScope.WORKSPACE_WRITE, probe=False)
            for probe in (codex_probe, catalog, opencode_probe, git_probe):
                probe.assert_not_called()

    def test_codex_auth_evidence_outranks_later_network_and_quota_errors(self):
        adapter = CodexAdapter()
        runner = ProcessRunner(self.root, max_output_bytes=8192)
        statements = ["authentication required", "oauth token refresh failed", "connection reset", "429 retry-after: 90"]
        records = "\n".join(json.dumps({"type": "error", "message": message}) for message in statements)
        proc = runner.run(
            [sys.executable, "-Ic", "import sys; print(sys.argv[1]); sys.exit(1)", records],
            cwd=self.root, stdout_observer=adapter.stdout_observer(),
        )
        result = adapter.parse_output(proc)
        self.assertEqual(result.error_kind, ErrorKind.AUTH_REQUIRED)
        self.assertIsNone(result.retry_after_seconds)
        self.assertEqual(result.error_message, "Native session refresh failed. Sign in again in the provider CLI.")

    def test_oversized_stderr_preserves_bounded_head_and_tail_diagnostics(self):
        runner = ProcessRunner(self.root, max_output_bytes=8192)
        kinds = []
        for diagnostic in ("401 authentication required\n" + "x" * 30000,
                           "x" * 30000 + "\nHTTP 402 payment required"):
            proc = runner.run(
                [sys.executable, "-Ic", "import sys; sys.stderr.write(sys.argv[1]); sys.exit(1)", diagnostic],
                cwd=self.root, retain_raw_output=False,
            )
            self.assertTrue(proc.stderr_truncated)
            self.assertEqual(proc.stderr, "")
            kinds.append(proc.stderr_error_kind)
        self.assertEqual(kinds, [ErrorKind.AUTH_REQUIRED, ErrorKind.QUOTA_EXHAUSTED])

    def test_core_persists_classified_session_refresh_reason(self):
        reason = "Native session refresh failed. Sign in again in the provider CLI."
        self.adapter.enqueue(FakeScriptStep(returncode=1, stderr="oauth token refresh failed"))
        parse = self.adapter.parse_output

        def classified(proc):
            return replace(parse(proc), error_kind=ErrorKind.AUTH_REQUIRED, error_message=reason)

        with patch.object(self.adapter, "parse_output", side_effect=classified):
            outcome = self.engine.run_managed_task(project_path=self.repo, prompt="Inspect", director_provider="fixture")
        attempt, = self.engine.store.list_attempts(outcome.task.task_id)
        self.assertEqual((outcome.task.error_message, attempt["error_message"]), (reason, reason))

    def test_chat_lease_race_releases_the_original_request_only_before_dispatch(self):
        chat = ConversationService(self.engine)
        chat_id = chat.create_chat()["id"]
        with patch.object(self.engine.store, "acquire_shared_read_session", side_effect=LeaseConflictError("fixture")), \
             patch.object(self.adapter, "execute") as execute:
            with self.assertRaises(ConversationError) as busy:
                chat.send(chat_id, "Question", "same-request")
            self.assertTrue(busy.exception.retryable)
            execute.assert_not_called()
        self.adapter.enqueue(FakeScriptStep(stdout="Answer"))
        reply = chat.send(chat_id, "Question", "same-request")
        self.assertEqual(reply["messages"][-1]["text"], "Answer")

    def test_chat_lease_failure_after_launch_leaves_the_request_reserved(self):
        chat = ConversationService(self.engine)
        chat_id = chat.create_chat()["id"]
        with patch.object(self.engine.store, "record_attempt_finish", side_effect=LeaseConflictError("fixture")), \
             patch.object(self.adapter, "execute", wraps=self.adapter.execute) as execute:
            with self.assertRaises(ConversationError) as failed:
                chat.send(chat_id, "Question", "uncertain-request")
            self.assertFalse(failed.exception.retryable)
            self.assertEqual(failed.exception.code, "chat_dispatch_uncertain")
            with self.assertRaises(ConversationError) as duplicate:
                chat.send(chat_id, "Question", "uncertain-request")
            self.assertEqual(duplicate.exception.code, "chat_dispatch_uncertain")
            execute.assert_called_once()
        task, = self.engine.store.list_tasks()
        attempt, = self.engine.store.list_attempts(task.task_id)
        self.assertTrue(attempt["launch_authorized"])

    def test_linked_restore_blocks_old_restore_after_the_original_is_moved(self):
        self.init_git()
        handle = git_utils.create_isolated_worktree(self.repo, self.root / "trees", "fixture")
        (handle.worktree_path / "example.txt").write_text("delivery\n", encoding="utf-8")
        bundle = git_utils.capture_worktree_deliverable(handle, self.root / "bundles", "fixture")
        linked = self.root / "linked"
        self.git(self.repo, "worktree", "add", "-b", "linked", str(linked))
        original = linked / "example.txt"
        marker = linked / ".oksoko-restore"
        crash_at_backup = """
import os
import sys
from pathlib import Path
from oksoko import git_utils

target = Path(sys.argv[2])
move = git_utils._restore_move

def crash(root, source, destination):
    move(root, source, destination)
    if source == target / "example.txt":
        os._exit(91)

git_utils._restore_move = crash
git_utils.restore_deliverable(Path(sys.argv[1]), target)
"""
        environment = {**os.environ, "PYTHONPATH": str(Path(git_utils.__file__).resolve().parents[1])}
        child = subprocess.run(
            [sys.executable, "-B", "-c", crash_at_backup, str(bundle.deliverable_dir), str(linked)],
            env=environment, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(child.returncode, 91, child.stderr)
        self.assertFalse(original.exists())
        backup = git_utils._restore_state_path(linked) / "active" / "old-0"
        self.assertEqual(backup.read_text(encoding="utf-8"), "original\n")
        # v0.6.5 attempts to create this directory before mutating the checkout.
        with self.assertRaises(FileExistsError):
            marker.mkdir(mode=0o700, exist_ok=True)
        git_utils.restore_deliverable(bundle.deliverable_dir, linked)
        self.assertEqual(original.read_text(encoding="utf-8"), "delivery\n")
        self.assertFalse(marker.exists())

    def test_task_status_exposes_only_verified_success_and_utc_retry(self):
        self.adapter.enqueue(FakeScriptStep(stdout="answer\nAuthorization: Bearer fixture-secret-value"))
        outcome = self.engine.run_managed_task(
            project_path=self.repo, prompt="Inspect", director_provider="fixture", idempotency_key="read-status",
        )
        status = self.engine.get_task_status(self.repo, "read-status")["task"]
        self.assertIn("answer", status["final_message"])
        self.assertNotIn("fixture-secret-value", status["final_message"])
        self.assertIsNone(status["next_retry_at"])
        with self.engine.store.transaction() as tx:
            tx.execute("UPDATE tasks SET status = 'paused_quota', next_retry_at = ? WHERE task_id = ?",
                       ("2026-12-11T14:50:00+03:00", outcome.task.task_id))
        status = self.engine.get_task_status(self.repo, "read-status")["task"]
        self.assertIsNone(status["final_message"])
        self.assertEqual(status["next_retry_at"], "2026-12-11T11:50:00Z")

    def test_delivery_inspection_and_patch_preview_expose_exclusion_refusal(self):
        self.init_git()
        handle = git_utils.create_isolated_worktree(self.repo, self.root / "trees", "fixture")
        (handle.worktree_path / "example.txt").write_text("delivery\n", encoding="utf-8")
        (handle.worktree_path / "ignored.txt").write_text("ignored\n", encoding="utf-8")
        bundle = git_utils.capture_worktree_deliverable(
            handle, self.paths.delivery_location(self.project.project_id), "fixture",
        )
        expected = {"code": "excluded_files", "count": 1, "paths": ["ignored.txt"]}
        self.assertEqual(self.engine.list_deliverables(self.repo)[0]["apply_blocker"], expected)
        self.assertEqual(self.engine.inspect_deliverable(self.repo, "fixture")["apply_blocker"], expected)
        self.assertEqual(self.engine.read_deliverable_patch(self.repo, "fixture", limit=1024)["apply_blocker"], expected)
        with self.assertRaisesRegex(PolicyViolationError, "excluded sensitive/ignored files"):
            self.engine.apply_deliverable(self.repo, "fixture", confirm=True,
                                          expected_manifest_sha256=bundle.manifest_sha256)
        self.assertEqual((self.repo / "example.txt").read_text(encoding="utf-8"), "original\n")

    def test_runtime_quota_holds_clear_only_after_all_windows_reset_for_the_same_identity(self):
        now = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)
        for provider, source in (("codex-2", "codex_app_server:account/rateLimits/read"),
                                 ("fixture", "fixture_telemetry"), ("agy", "agy /usage")):
            prefix = "codex" if provider == "codex-2" else provider
            with self.subTest(provider=provider):
                hold = QuotaSnapshot(
                    provider, Availability.EXHAUSTED, source="runtime_error_signal", confidence="high",
                    account_scope=f"{prefix}:fixture", auth_profile=provider,
                    observed_at=(now - timedelta(hours=3)).isoformat(),
                    windows=(QuotaWindow("5h", remaining_pct=0, reset_at=(now - timedelta(hours=2)).isoformat()),
                             QuotaWindow("7d", remaining_pct=0, reset_at=(now - timedelta(hours=1)).isoformat())),
                )
                probe = replace(hold, source=source, availability=Availability.AVAILABLE, observed_at=now.isoformat(),
                                windows=(QuotaWindow("5h", remaining_pct=100), QuotaWindow("7d", remaining_pct=15)),
                                subscription_plan="plus" if provider == "codex-2" else None)
                self.assertIs(merge_quota_observation(hold, probe, now), probe)
                if provider != "codex-2":
                    continue  # Only Codex app-server readings must wait for the hold to elapse.
                for blocked in (
                    replace(hold, windows=(*hold.windows, QuotaWindow("later", remaining_pct=0,
                                                                     reset_at=(now + timedelta(minutes=1)).isoformat()))),
                    replace(hold, windows=(*hold.windows, QuotaWindow("unknown", remaining_pct=0))),
                    replace(hold, provider_denied=True),
                ):
                    self.assertEqual(merge_quota_observation(blocked, probe, now), blocked)
                for unproven in (replace(probe, account_scope=f"{prefix}:other"),
                                 replace(probe, confidence="medium"),
                                 replace(probe, observed_at=(now - timedelta(hours=2)).isoformat())):
                    self.assertEqual(merge_quota_observation(hold, unproven, now), hold)
