"""Offline regressions for quota, configuration, cleanup, and adapter admission."""

import os
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.base import RunRequest, run_bounded_json
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.context import ProviderContextError, inspect_provider_project_paths
from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.grok import GrokAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, load_global_config, resolve_paths, save_global_config
from oksoko.conversation import ConversationError, ConversationService
from oksoko.core import OksokoEngine, QuotaAdmissionDenied, WorkerUnavailable
from oksoko.git_utils import _run_git
from oksoko.models import (
    AgentProfile, Availability, ErrorKind, PermissionScope, QuotaSnapshot, QuotaWindow, TaskPriority, TaskStatus,
)
from oksoko.panel_i18n import translate, translate_service_text
from oksoko.runner import ProcessRunner, ProcessResult
from oksoko.store import FencingTokenError


class R2RegressionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = self.root / "home"
        home.mkdir()
        self.enterContext(patch.dict(os.environ, {"HOME": str(home), "PATH": os.defpath}, clear=True))
        self.paths = resolve_paths(self.root / "state")
        save_global_config(self.paths, GlobalConfig(allowed_providers=["fixture"]))
        self.fixture = FakeAdapter("fixture")
        self.engine = OksokoEngine(paths=self.paths, registry=AdapterRegistry([self.fixture]))
        self.repo = self.root / "project"
        self.repo.mkdir()
        self.project = self.engine.init_project(self.repo, allowed_providers=["fixture"])

    def test_agy_context_accepts_inert_ancestor_dirs_and_names_blocked_paths(self):
        for name in (".agents", ".gemini", ".agy", ".mcp.json"):
            path = self.repo / name
            if name == ".mcp.json":
                path.write_text("{}")
                entry = path
            else:
                path.mkdir(mode=0o700)
                with self.assertRaises(ProviderContextError):
                    inspect_provider_project_paths("agy", self.repo, home=Path.home())
                path.rmdir()
                path = self.repo.parent / name
                path.mkdir(mode=0o700)
                inspect_provider_project_paths("agy", self.repo, home=Path.home())
                entry = path / "settings.json"
                entry.write_text("{}")
            with self.assertRaises(ProviderContextError) as blocked:
                inspect_provider_project_paths("agy", self.repo, home=Path.home())
            self.assertIn(str(path), str(blocked.exception))
            entry.unlink()

    def test_config_retries_when_replaced_during_load_and_repairs_old_publication(self):
        old = GlobalConfig(max_output_bytes=2048)
        new = GlobalConfig(max_output_bytes=4096, os_readonly_sandbox=True)
        save_global_config(self.paths, old)

        def load(paths):
            config = load_global_config(paths)
            if config.max_output_bytes == 2048:
                save_global_config(paths, new)
            return config

        with patch("oksoko.core.load_global_config", side_effect=load) as read:
            loaded = self.engine.refresh_config()
            self.assertEqual(read.call_count, 2)
            self.assertEqual(loaded, new)
            self.engine.config = self.engine.router.config = old
            self.assertIs(self.engine.refresh_config(), loaded)
            self.assertEqual(read.call_count, 2)
        self.assertIs(self.engine.router.config, loaded)
        self.assertEqual(self.engine.runner.max_output_bytes, 4096)

    def test_config_refresh_updates_registry_and_keeps_local_capacity(self):
        settings = {"enabled": True, "base_url": "http://127.0.0.1:11434/v1", "model": "fixture"}
        free = {"enabled": True, "base_url": "https://fixture.invalid/v1", "model": "fixture",
                "credential_env": "FIXTURE_FREE_KEY"}
        save_global_config(self.paths, GlobalConfig(adapter_configs={"local-fixture": settings, "free-fixture": free}))
        self.engine.refresh_config()
        adapter = self.engine.registry.get("local-fixture")
        self.assertEqual(adapter.default_model, "fixture")
        self.engine.registry.get("free-fixture")._hold()
        save_global_config(self.paths, GlobalConfig(adapter_configs={
            "local-fixture": {**settings, "model": "updated"},
            "free-fixture": {**free, "model": "updated"},
            "openrouter": {"model": "fixture/free", "api_key_env": "FIXTURE_KEY"},
        }))
        self.engine.refresh_config()
        changed = self.engine.registry.get("local-fixture")
        self.assertEqual(changed.default_model, "updated")
        self.assertIs(changed._capacity, adapter._capacity)
        self.assertTrue(self.engine.registry.get("free-fixture")._held())
        self.assertEqual(self.engine.registry.get("openrouter").credential_env, "FIXTURE_KEY")
        save_global_config(self.paths, GlobalConfig())
        self.engine.refresh_config()
        self.assertIsNone(self.engine.registry.get("local-fixture"))
        self.assertNotEqual(self.engine.registry.get("openrouter").credential_env, "FIXTURE_KEY")

    def seat(self, number, pct, age):
        name = f"codex-{number}"
        now = datetime.now(timezone.utc)
        self.engine.registry.register(
            FakeAdapter(name), profile=AgentProfile(name, "codex", "openai", auth_profile=name),
        )
        return QuotaSnapshot(
            name, Availability.AVAILABLE if pct else Availability.EXHAUSTED,
            observed_at=(now - timedelta(seconds=age)).isoformat(), source="codex_app_server:fixture",
            confidence="high", quota_pool=self.engine.registry.quota_pool_for(name),
            account_scope="codex:fixture", auth_profile=name, seat_scope=f"{number:064x}",
            windows=(QuotaWindow("5h", remaining_pct=pct, reset_at=(now + timedelta(hours=number)).isoformat()),),
        )

    def test_route_refreshes_stale_siblings_outside_project_allowlist(self):
        fresh = self.seat(3, 80, 0)
        peers = [self.seat(4, 0, 301), self.seat(5, 55, 301)]
        project = replace(self.project, allowed_providers=[fresh.provider])
        for reading in (fresh, *peers):
            self.engine.store.save_quota_snapshot(reading)
        probes = {peer.provider: replace(peer, observed_at=fresh.observed_at) for peer in peers}
        with patch.object(self.engine.registry, "safe_probe_quota", side_effect=probes.__getitem__) as probe:
            decision = self.engine._route(
                project=project, allowed_providers=project.allowed_providers, available_adapters={fresh.provider},
                quota_pools=self.engine._quota_pools_map(), apply_billing=False,
            )
        self.assertEqual(decision.selected_provider, fresh.provider)
        self.assertEqual([call.args[0] for call in probe.call_args_list], [peer.provider for peer in peers])
        self.assertEqual(self.engine.store.get_quota_snapshot(peers[0].provider), probes[peers[0].provider])

    def test_director_shared_refresh_skips_unlisted_peers_and_fences_writes(self):
        fresh, stale = self.seat(3, 80, 0), self.seat(4, 0, 301)
        for reading in (fresh, stale):
            self.engine.store.save_quota_snapshot(reading)
        allowed = ["fixture", fresh.provider]
        self.engine.update_project_config(self.repo, allowed_providers=allowed)

        def admit():
            project = self.engine.require_project(self.repo)
            director = self.engine.director_admission(project, "fixture")
            self.engine._enforce_explicit_reserve_admission(
                fresh.provider, project, self.engine.store.list_quota_snapshots(), TaskPriority.NORMAL,
                director=director,
            )

        with patch.object(self.engine.registry, "safe_probe_quota") as probe:
            with self.assertRaises(QuotaAdmissionDenied):
                admit()
            probe.assert_not_called()
        self.engine.update_project_config(self.repo, allowed_providers=[*allowed, stale.provider])
        save = self.engine.store.save_quota_snapshot

        def remove_before_save(*args, **kwargs):
            self.engine.update_project_config(self.repo, allowed_providers=allowed)
            return save(*args, **kwargs)

        updated = replace(stale, observed_at=fresh.observed_at)
        with patch.object(self.engine.registry, "safe_probe_quota", return_value=updated) as probe, \
                patch.object(self.engine.store, "save_quota_snapshot", side_effect=remove_before_save) as write:
            with self.assertRaises(FencingTokenError):
                admit()
            probe.assert_called_once_with(stale.provider)
            write.assert_called_once()
        self.assertEqual(self.engine.store.get_quota_snapshot(stale.provider), stale)

    def test_failed_sibling_refresh_keeps_shared_pool_denial(self):
        fresh, stale = self.seat(3, 80, 0), self.seat(4, 0, 301)
        for reading in (fresh, stale):
            self.engine.store.save_quota_snapshot(reading)
        project = replace(self.project, allowed_providers=[fresh.provider])
        with patch.object(self.engine.registry, "safe_probe_quota",
                          return_value=QuotaSnapshot(stale.provider, Availability.UNKNOWN)) as probe:
            with self.assertRaisesRegex(QuotaAdmissionDenied, "shared quota pool"):
                self.engine._enforce_explicit_reserve_admission(
                    fresh.provider, project, self.engine.store.list_quota_snapshots(), TaskPriority.NORMAL,
                )
            probe.assert_called_once_with(stale.provider)
        self.assertEqual(self.engine.store.get_quota_snapshot(stale.provider), stale)

    def test_shared_refresh_rejects_replaced_seat_at_probe_and_write(self):
        fresh, stale = self.seat(3, 80, 0), self.seat(4, 0, 301)
        store = self.engine.store
        for reading in (fresh, stale):
            store.save_quota_snapshot(reading)
        allowed = ["fixture", fresh.provider, stale.provider]
        project = self.engine.update_project_config(self.repo, allowed_providers=allowed)
        director = self.engine.director_admission(project, "fixture")
        save = store.save_quota_snapshot
        profile = self.engine.registry.get_profile(stale.provider)
        updated = replace(stale, observed_at=fresh.observed_at)

        def replace_seat():
            self.engine.registry.unregister(stale.provider)
            self.engine.registry.register(FakeAdapter(stale.provider), profile=profile)

        def admit():
            self.engine._enforce_explicit_reserve_admission(
                fresh.provider, project, store.list_quota_snapshots(), TaskPriority.NORMAL, director=director,
            )

        for boundary in ("probe", "write"):
            with self.subTest(boundary=boundary):
                def observe(name):
                    if boundary == "probe":
                        replace_seat()
                    return updated

                def persist(*args, **kwargs):
                    if boundary == "write":
                        replace_seat()
                    return save(*args, **kwargs)

                with patch.object(self.engine.registry, "safe_probe_quota", side_effect=observe) as probe, \
                        patch.object(store, "save_quota_snapshot", side_effect=persist) as write:
                    with self.assertRaises(FencingTokenError):
                        admit()
                    probe.assert_called_once_with(stale.provider)
                    self.assertEqual(write.call_count, int(boundary == "write"))
                self.assertEqual(store.get_quota_snapshot(stale.provider), stale)
        with patch.object(self.engine.registry, "safe_probe_quota", return_value=updated):
            admit()
        self.assertEqual(store.get_quota_snapshot(stale.provider), updated)

    def test_normal_failed_refresh_cannot_drop_a_stale_seats_workspace(self):
        stale, exhausted = self.seat(3, 80, 301), self.seat(4, 0, 0)
        for reading in (stale, exhausted):
            self.engine.store.save_quota_snapshot(reading)
        failed = QuotaSnapshot(stale.provider, Availability.UNKNOWN, source="codex_app_server:unavailable")
        project = replace(self.project, allowed_providers=[stale.provider])
        with patch.object(self.engine.registry, "safe_probe_quota", return_value=failed):
            self.engine.refresh_quotas(project.allowed_providers)
            with self.assertRaisesRegex(QuotaAdmissionDenied, "shared quota pool"):
                self.engine._enforce_explicit_reserve_admission(
                    stale.provider, project, self.engine.store.list_quota_snapshots(), TaskPriority.NORMAL,
                )

    def test_legacy_cleanup_events_survive_pruning_until_completed(self):
        for args in (["init", "--template="], ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                             "commit", "--allow-empty", "-m", "Fixture"]):
            result = _run_git(args, self.repo, isolated_config=True)
            self.assertEqual(result.returncode, 0, result.stderr)

        def run():
            return self.engine.run_managed_task(
                project_path=self.repo, director_provider="fixture", prompt="Fixture",
                permission_scope=PermissionScope.WORKSPACE_WRITE, idempotency_key="cleanup", allow_no_changes=True,
            )

        self.fixture.explicit_dispatch_only = True
        task = run().task
        for kind in ("fingerprint", "pending"):
            self.engine.store.append_event(f"worktree.cleanup_{kind}", "oksoko.core", {}, project_id=task.project_id,
                                           task_id=task.task_id)
        self.assertEqual(task.status, TaskStatus.SUCCEEDED)
        worktree = Path(task.worktree_path)
        before = datetime.now(timezone.utc) + timedelta(days=1)
        scope = {"task_id": task.task_id, "event_type": "worktree.cleanup_fingerprint"}
        self.engine.store.prune_events(before, project_id=task.project_id, confirm=True)
        self.assertEqual(len(self.engine.store.list_events(**scope)), 1)
        self.assertEqual(run().kept_checkout, str(worktree))
        self.assertTrue(worktree.is_dir())
        self.engine.store.append_event("worktree.cleanup_completed", "oksoko.core", {}, project_id=task.project_id,
                                       task_id=task.task_id)
        self.engine.store.prune_events(before, project_id=task.project_id, confirm=True)
        self.assertEqual(self.engine.store.list_events(**scope), [])

    def test_guardian_reports_blocked_task_without_artifacts_and_keeps_safe_cause(self):
        self.engine.update_project_config(self.repo, guardian_enabled=True)
        cause = "Provider is no longer authorized for dispatch"
        with patch.object(self.engine, "_admit_launch", side_effect=WorkerUnavailable(cause)):
            task = self.engine.run_managed_task(
                project_path=self.repo, director_provider="fixture", prompt="Fixture",
            ).task
        attempt, = self.engine.store.list_attempts(task.task_id)
        self.assertEqual((task.status, task.error_message, attempt["error_message"]), (TaskStatus.BLOCKED, cause, cause))
        self.assertIsNone(task.worktree_path)
        self.assertIsNone(task.deliverable_path)
        finding, = [item for item in self.engine.guardian_check(self.repo)["findings"] if item["kind"] == "blocked"]
        self.assertEqual((finding["task_id"], finding["error_detail"]), (task.task_id, cause))

    def test_generic_chat_failure_is_localized_and_uncertain_id_is_not_replayed(self):
        service = ConversationService(self.engine)
        chat_id = service.create_chat()["id"]
        with patch.object(self.engine, "run_managed_task", side_effect=RuntimeError("private diagnostic")) as run:
            with self.assertRaises(ConversationError) as first:
                service.send(chat_id, "Fixture", "one")
            self.assertEqual(first.exception.code, "chat_dispatch_uncertain")
            self.assertFalse(first.exception.retryable)
            self.assertEqual(translate_service_text("tr", str(first.exception)), translate("tr", "error.project_failed"))
            with self.assertRaises(ConversationError) as repeated:
                service.send(chat_id, "Fixture", "one")
            self.assertEqual(repeated.exception.code, "chat_dispatch_uncertain")
            run.assert_called_once()

    def test_grok_402_is_classified_even_when_raw_stderr_is_discarded(self):
        adapter = GrokAdapter()
        runner = ProcessRunner(self.paths.logs_dir)
        proc, diagnostic = run_bounded_json(
            runner, [sys.executable, "-IBc", "import sys; sys.exit('HTTP 402')"], cwd=self.repo,
            timeout_seconds=10, stdout_observer=adapter.stdout_observer(),
        )
        self.assertEqual(proc.stderr, "")
        self.assertEqual(adapter.parse_output(proc, stderr_diagnostic=diagnostic).error_kind, ErrorKind.QUOTA_EXHAUSTED)
        proc = ProcessResult(1, "", "tool exited at line 402", False, False, 0.1, 1)
        self.assertEqual(adapter.parse_output(proc).error_kind, ErrorKind.PROCESS_ERROR)

    def test_grok_chat_is_refused_and_codex_fallback_lists_sol(self):
        adapter = GrokAdapter()
        request = RunRequest("Fixture", self.repo, binary_path="/fixture/grok")
        read = adapter.build_command(replace(request, permission_scope=PermissionScope.READ_ONLY))
        with self.assertRaisesRegex(ValueError, "global rules"):
            adapter.build_command(replace(request, permission_scope=PermissionScope.CHAT_ONLY))
        self.assertEqual(read[read.index("--disallowed-tools") + 1], "Agent")
        self.assertEqual(read[read.index("--deny") + 1], "MCPTool")
        CodexAdapter()._validate_model_catalog_selection("gpt-6.2-sol", "medium")
