"""Offline coverage for named CLI auth profile registration, binding, and routing."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from textwrap import dedent
from unittest.mock import Mock, patch

from oksoko.adapters.base import RunRequest
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.context import NativeContext
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main as cli_main
from oksoko.config import GlobalConfig, load_global_config, resolve_paths, save_global_config
from oksoko.core import OksokoEngine, PolicyViolationError, QuotaAdmissionDenied, SubtaskSpec
from oksoko.models import AgentProfile, Availability, ErrorKind, PermissionScope, QuotaSnapshot, QuotaWindow, TaskStatus
from oksoko.runner import ProcessRunner


class AuthProfileBindingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.base / "home"
        self.bin_dir = self.base / "bin"
        self.project = self.base / "project"
        for directory in (self.home, self.bin_dir, self.project):
            directory.mkdir(mode=0o700)
        self.default_codex_root = self.profile_root("codex")
        self.codex_root = self.profile_root("codex-2")
        self.foreign_codex_root = self.profile_root("codex-3")
        self.claude_root = self.profile_root("claude-2")
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home),
            "CODEX_HOME": str(self.foreign_codex_root),
            "OKSOKO_HOME": str(self.base / "oksoko"),
            "PATH": str(self.bin_dir),
        }, clear=True))

    def profile_root(self, name: str) -> Path:
        root = self.home / f".{name}"
        root.mkdir(mode=0o700)
        return root

    def fake_cli(self, name: str, body: str) -> None:
        binary = self.bin_dir / name
        binary.write_text(f"#!{sys.executable}\n" + dedent(body), encoding="utf-8")
        binary.chmod(0o700)

    def fake_codex(self) -> None:
        self.fake_cli("codex", """
            import json
            import os
            import sys
            from pathlib import Path

            args = sys.argv[1:]
            root = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
            account, used = {
                ".codex": ("fixture-default", 17),
                ".codex-2": ("fixture-second", 10),
                ".codex-3": ("fixture-foreign", 98),
            }[root.name]
            if args == ["--version"]:
                print("codex fixture")
            elif args == ["login", "status"]:
                print("Logged in using ChatGPT: " + account)
            elif args == ["-c", "mcp_servers={}", "app-server"]:
                for line in sys.stdin:
                    request = json.loads(line)
                    if request["method"] == "initialize":
                        result = {}
                    elif request["method"] == "account/rateLimits/read":
                        result = {
                            "accountId": account,
                            "ordinaryUsageAllowed": True,
                            "rateLimits": {
                                "secondary": {"usedPercent": used, "windowDurationMins": 10080},
                            },
                        }
                    else:
                        continue
                    print(json.dumps({"id": request["id"], "result": result}), flush=True)
            elif args[0] == "exec":
                print(json.dumps({
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": str(root)},
                }))
                print(json.dumps({"type": "turn.completed", "usage": {}}))
            else:
                sys.exit(2)
        """)

    def fake_claude(self, *, reported_root: Path | None = None) -> None:
        directory = str(reported_root) if reported_root is not None else None
        self.fake_cli("claude", f"""
            import json
            import os
            import sys

            args = sys.argv[1:]
            root = os.environ.get("CLAUDE_CONFIG_DIR")
            if args == ["--version"]:
                print("claude fixture")
            elif args == ["auth", "status"]:
                print(json.dumps({{
                    "loggedIn": True,
                    "authMethod": "claude.ai",
                    "configDirectory": {directory!r} or root,
                    "email": "fixture@example.invalid",
                }}))
            elif args[0] == "-p":
                print(json.dumps({{
                    "type": "result", "subtype": "success", "is_error": False, "result": root,
                }}))
            else:
                sys.exit(2)
        """)

    def test_bound_roots_reach_capture_and_change_account_context(self) -> None:
        self.fake_codex()
        self.fake_claude()
        for adapter_type, key, root in (
            (CodexAdapter, "CODEX_HOME", self.codex_root),
            (ClaudeAdapter, "CLAUDE_CONFIG_DIR", self.claude_root),
        ):
            with self.subTest(provider=adapter_type.name):
                with patch.object(NativeContext, "capture", wraps=NativeContext.capture) as capture:
                    default = adapter_type().native_context(Path("/"))
                    self.assertNotIn(key, capture.call_args.args[3])
                    bound = adapter_type(config_root=root).native_context(Path("/"))
                    self.assertEqual(capture.call_args.args[3][key], str(root))
                self.assertIsNotNone(default)
                self.assertIsNotNone(bound)
                self.assertNotIn(key, default.env)
                self.assertEqual(bound.env[key], str(root))
                self.assertNotEqual(bound.account_context, default.account_context)
        self.assertEqual(os.environ["CODEX_HOME"], str(self.foreign_codex_root))
        self.assertEqual(ClaudeAdapter().native_context(Path("/")).env["CODEX_HOME"], str(self.foreign_codex_root))

    def test_default_account_binding_is_independent_of_inherited_codex_home(self) -> None:
        self.fake_codex()
        inherited = CodexAdapter().native_context(self.project)
        with patch.dict(os.environ):
            os.environ.pop("CODEX_HOME")
            clean = CodexAdapter().native_context(self.project)
        self.assertEqual(inherited.account_context, clean.account_context)

    def test_codex_uses_standard_home_resolution_without_home_env(self) -> None:
        self.fake_codex()
        os.environ.pop("HOME")
        with patch.object(Path, "home", return_value=self.home):
            context = CodexAdapter().native_context(self.project)
        self.assertEqual(Path(context.env["HOME"]) / ".codex", self.default_codex_root)
        self.assertNotIn("CODEX_HOME", context.env)

    def test_bound_roots_reach_discovery_and_execution(self) -> None:
        self.fake_codex()
        self.fake_claude()
        runner = ProcessRunner(self.base / "logs")
        for adapter, root, auth_method in (
            (CodexAdapter(), self.default_codex_root, "Logged in using ChatGPT: fixture-default"),
            (CodexAdapter(config_root=self.codex_root), self.codex_root, "Logged in using ChatGPT: fixture-second"),
            (ClaudeAdapter(config_root=self.claude_root), self.claude_root, "claude.ai"),
        ):
            with self.subTest(root=root):
                discovery = adapter.discover()
                self.assertIs(discovery.authenticated, True)
                self.assertEqual(discovery.auth_method, auth_method)
                self.assertEqual(discovery.billing.mode, "subscription")
                billing_check = Mock(return_value=None)
                result = adapter.execute(
                    RunRequest("Report the fixture config root", self.project, billing_check=billing_check), runner,
                )
                self.assertTrue(result.ok, result.error_message)
                self.assertEqual(result.output_text, str(root))
                billing_check.assert_called_with(discovery)

    def test_two_named_claude_profiles_verify_and_execute_with_distinct_roots(self) -> None:
        self.fake_claude()
        runner = ProcessRunner(self.base / "logs")
        observed = []
        for name, root in (("claude-2", self.claude_root), ("claude-3", self.profile_root("claude-3"))):
            adapter = ClaudeAdapter(config_root=root)
            discovery = adapter.discover()
            self.assertIs(discovery.authenticated, True)
            result = adapter.execute(
                RunRequest("Report the fixture config root", self.project,
                           profile_id=name,
                           billing_check=Mock(return_value=None)), runner,
            )
            self.assertTrue(result.ok, result.error_message)
            self.assertEqual(result.output_text, str(root))
            observed.append(adapter.native_context(self.project).account_context)
        self.assertNotEqual(*observed)

    def test_request_cannot_override_bound_identity(self) -> None:
        for adapter, key in (
            (CodexAdapter(), "CODEX_HOME"),
            (CodexAdapter(config_root=self.codex_root), "CODEX_HOME"),
            (ClaudeAdapter(config_root=self.claude_root), "CLAUDE_CONFIG_DIR"),
        ):
            with self.subTest(provider=adapter.name):
                runner = Mock(spec=ProcessRunner)
                request = RunRequest("Fixture", self.project, env_overrides={key: str(self.home)})
                result = adapter.execute(request, runner)
                self.assertEqual(result.error_kind, ErrorKind.AUTH_REQUIRED)
                self.assertIn("cannot override the observed provider identity", result.error_message)
                runner.run.assert_not_called()

    def test_registration_revalidates_roots_and_honors_disabled_profile_names(self) -> None:
        missing = self.profile_root("codex-missing")
        alias = self.home / "codex-link"
        alias.symlink_to(self.codex_root, target_is_directory=True)
        save_global_config(resolve_paths(), GlobalConfig(
            auth_profiles={
                "codex-missing": {"provider": "codex", "config_root": str(missing)},
                "codex-2": {"provider": "codex", "config_root": str(alias)},
                "claude-2": {"provider": "claude", "config_root": str(self.claude_root)},
            },
            disabled_adapters=["claude-2"],
        ))
        missing.rmdir()

        engine = OksokoEngine()
        self.assertEqual(engine.registry.names(), ["claude", "codex", "agy", "claude-2", "codex-2"])
        for provider, adapter_type, root in (
            ("codex", CodexAdapter, self.codex_root),
            ("claude", ClaudeAdapter, self.claude_root),
        ):
            with self.subTest(provider=provider):
                name = f"{provider}-2"
                adapter = engine.registry.get(name)
                self.assertIs(type(adapter), adapter_type)
                self.assertEqual(adapter.name, provider)
                self.assertEqual(adapter.config_root, root)
                self.assertEqual(
                    engine.registry.get_profile(name),
                    AgentProfile(name, provider, provider, auth_profile=name, enabled=provider == "codex"),
                )
                self.assertEqual(engine.registry.get_profile(provider), adapter_type().default_profile())
        self.assertEqual(engine.registry.safe_probe_quota("claude-2").availability, Availability.OFFLINE)
        event, = engine.store.list_events(event_type="auth_profile.invalid")
        self.assertEqual(event["payload"], {
            "name": "codex-missing",
            "message": "Auth profile 'codex-missing' config_root does not exist",
        })
        read_only = OksokoEngine(read_only=True)
        self.assertEqual(read_only.registry.names(), engine.registry.names())
        self.assertEqual(read_only.store.list_events(event_type="auth_profile.invalid"), [event])

    def test_quota_probe_stores_independent_profile_snapshots(self) -> None:
        self.fake_codex()
        save_global_config(resolve_paths(), GlobalConfig(auth_profiles={
            "codex-2": {"provider": "codex", "config_root": str(self.codex_root)},
            "codex-3": {"provider": "codex", "config_root": str(self.foreign_codex_root)},
        }))
        engine = OksokoEngine()
        snapshots = engine.refresh_quotas(["codex", "codex-2", "codex-3"])
        default, second, foreign = (snapshots[name] for name in ("codex", "codex-2", "codex-3"))

        self.assertEqual(default.availability, Availability.AVAILABLE)
        self.assertEqual(second.availability, Availability.AVAILABLE)
        self.assertEqual(second.auth_profile, "codex-2")
        self.assertEqual(default.auth_profile, "default")
        self.assertEqual(foreign.auth_profile, "codex-3")
        self.assertEqual(
            [(snap.windows[0].name, snap.windows[0].remaining_pct) for snap in (default, second, foreign)],
            [("7d", 83), ("7d", 90), ("7d", 2)],
        )
        self.assertEqual(len({snap.account_scope for snap in snapshots.values()}), 3)
        self.assertEqual(engine.store.list_quota_snapshots(), snapshots)

    def test_automatic_codex_selection_under_foreign_home_respects_policy(self) -> None:
        self.fake_codex()
        for route_named, allowed, reserves, expected in (
            (False, ["codex", "codex-2"], {}, "codex"),
            (True, ["codex"], {}, "codex"),
            (True, ["codex", "codex-2"], {"codex-2": 95}, "codex"),
            (True, ["codex", "codex-2"], {}, "codex-2"),
        ):
            with self.subTest(route_named=route_named, allowed=allowed, reserves=reserves):
                save_global_config(resolve_paths(), GlobalConfig(route_named_accounts=route_named, auth_profiles={
                    "codex-2": {"provider": "codex", "config_root": str(self.codex_root)},
                }))
                engine = OksokoEngine()
                engine.init_project(self.project, allowed_providers=allowed, quota_reserves=reserves)
                outcome = engine.run_managed_task(project_path=self.project, prompt="Automatic Codex director")
                self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
                self.assertEqual(outcome.director_provider, expected)

    def test_claude_directory_mismatch_fails_closed_without_exposing_email(self) -> None:
        self.fake_claude(reported_root=self.codex_root)
        adapter = ClaudeAdapter(config_root=self.claude_root)
        discovery = adapter.discover()
        self.assertIs(discovery.authenticated, False)
        self.assertEqual(discovery.notes, "Claude config directory does not match the bound auth profile")
        self.assertNotIn("fixture@example.invalid", str(discovery.to_dict()))
        self.assertEqual(adapter.probe_quota().availability, Availability.AUTH_REQUIRED)
        runner = Mock(spec=ProcessRunner)
        result = adapter.execute(RunRequest("Fixture", Path("/"), billing_check=lambda _: None), runner)
        self.assertEqual(result.error_kind, ErrorKind.AUTH_REQUIRED)
        runner.run.assert_not_called()

    def test_claude_resolves_reported_directory_before_comparing(self) -> None:
        alias = self.home / "claude-link"
        alias.symlink_to(self.claude_root, target_is_directory=True)
        self.fake_claude(reported_root=alias)
        discovery = ClaudeAdapter(config_root=self.claude_root).discover()
        self.assertIs(discovery.authenticated, True)
        self.assertNotIn("fixture@example.invalid", str(discovery.to_dict()))

    def routing_engine(
        self, *, cross_account_failover: bool = False, route_named_accounts: bool = False,
        default_exhausted: bool = False, exhausted_on_launch: str | None = None,
        vendor_provider: str = "openai", claude_available: bool = False,
        second_weekly: float = 80, shared_pool: bool = False,
    ) -> tuple[OksokoEngine, FakeAdapter]:
        failure = FakeScriptStep(returncode=1, stderr="429 quota exceeded")
        default = FakeAdapter(
            "codex",
            script=[failure] if exhausted_on_launch == "codex" else None,
            quota_snapshot=QuotaSnapshot(
                "codex", Availability.EXHAUSTED if default_exhausted else Availability.AVAILABLE,
                source="fixture", confidence="high",
                windows=(
                    QuotaWindow("5h", remaining_pct=0 if default_exhausted else 50),
                    QuotaWindow("7d", remaining_pct=50),
                ),
            ),
        )
        second = FakeAdapter(
            "codex", script=[failure] if exhausted_on_launch == "codex-2" else None,
            quota_snapshot=QuotaSnapshot(
                "codex", Availability.EXHAUSTED if second_weekly == 0 else Availability.AVAILABLE,
                source="fixture", confidence="high",
                windows=(QuotaWindow("5h", remaining_pct=80), QuotaWindow("7d", remaining_pct=second_weekly)),
            ),
        )
        registry = AdapterRegistry([])
        registry.register(default, profile=AgentProfile("codex", "codex", vendor_provider))
        registry.register(second, profile=AgentProfile(
            "codex-2", "codex", "codex", auth_profile="codex-2",
            quota_pool=registry.quota_pool_for("codex") if shared_pool else None,
        ))
        if claude_available:
            registry.register(FakeAdapter("claude", quota_snapshot=QuotaSnapshot(
                "claude", Availability.AVAILABLE, source="fixture", confidence="high",
                windows=(QuotaWindow("5h", remaining_pct=90), QuotaWindow("7d", remaining_pct=90)),
            )))
        save_global_config(resolve_paths(), GlobalConfig(
            cross_account_failover=cross_account_failover, route_named_accounts=route_named_accounts,
        ))
        engine = OksokoEngine(registry=registry)
        engine.init_project(self.project, allowed_providers=registry.names(), auto_failover=True)
        return engine, second

    def test_automatic_director_and_resume_skip_named_profile(self) -> None:
        engine, second = self.routing_engine(default_exhausted=True)
        outcome = engine.run_managed_task(project_path=self.project, prompt="Automatic director")
        self.assertEqual(outcome.task.status, TaskStatus.PAUSED_QUOTA)
        self.assertEqual(outcome.director_provider, "codex")
        self.assertEqual([item["provider"] for item in outcome.routing_decision.candidates], ["codex"])
        self.assertEqual(engine.resume_project(self.project), [])
        self.assertEqual(second.calls, [])

        explicit = engine.run_managed_task(
            project_path=self.project, prompt="Explicit director", director_provider="codex-2",
        )
        self.assertEqual(explicit.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(explicit.director_provider, "codex-2")
        self.assertEqual(len(second.calls), 1)

    def test_reactive_director_failover_obeys_cross_account_setting(self) -> None:
        for allowed in (False, True):
            with self.subTest(cross_account_failover=allowed), patch.dict(
                os.environ, {"OKSOKO_HOME": str(self.base / f"failover-{allowed}")},
            ):
                engine, second = self.routing_engine(
                    cross_account_failover=allowed, route_named_accounts=True, exhausted_on_launch="codex",
                    claude_available=True,
                )
                outcome = engine.run_managed_task(
                    project_path=self.project, prompt="React to exhausted quota", director_provider="codex",
                )
                target = "codex-2" if allowed else "claude"
                self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
                self.assertEqual(outcome.director_provider, target)
                failover, = outcome.failovers
                self.assertEqual((failover["from"], failover["to"]), ("codex", target))
                self.assertEqual(len(second.calls), int(allowed))
                self.assertEqual(len(engine.registry.get("claude").calls), int(not allowed))
                switch = {"from": "codex", "to": "codex-2"} if allowed else None
                self.assertEqual(outcome.task.account_switch, switch)
                self.assertEqual(engine.get_status(self.project)["tasks"][0]["account_switch"], switch)
                events = engine.store.list_events(event_type="task.account_switched")
                self.assertEqual([event["payload"] for event in events], [switch] if allowed else [])
                if allowed:
                    self.assertEqual(events[0]["task_id"], outcome.task.task_id)
                    self.assertIn("HANDOVER NOTICE", second.calls[0].prompt)

    def test_ineligible_account_falls_back_to_another_agent(self) -> None:
        for case, weekly, reserve, shared in (
            ("weekly reserve", 10, 20, False),
            ("weekly exhausted", 0, 0, False),
            ("shared exhausted pool", 80, 0, True),
        ):
            with self.subTest(case=case), patch.dict(
                os.environ, {"OKSOKO_HOME": str(self.base / case)},
            ):
                engine, second = self.routing_engine(
                    cross_account_failover=True, exhausted_on_launch="codex",
                    claude_available=True, second_weekly=weekly, shared_pool=shared,
                )
                engine.update_project_config(self.project, quota_reserves={"codex-2": reserve})
                outcome = engine.run_managed_task(
                    project_path=self.project, prompt="Find another eligible account", director_provider="codex",
                )
                self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
                self.assertEqual(outcome.director_provider, "claude")
                self.assertIsNone(outcome.task.account_switch)
                self.assertEqual(second.calls, [])

    def test_prelaunch_quota_denial_switches_without_replaying_or_using_shared_pool(self) -> None:
        for shared in (False, True):
            with self.subTest(shared_pool=shared), patch.dict(
                os.environ, {"OKSOKO_HOME": str(self.base / f"prelaunch-{shared}")},
            ):
                engine, second = self.routing_engine(
                    cross_account_failover=True, claude_available=True, shared_pool=shared,
                )
                admit = engine._admit_launch

                def deny_codex(provider, *args, **kwargs):
                    if provider == "codex":
                        raise QuotaAdmissionDenied("Quota changed after routing")
                    admit(provider, *args, **kwargs)

                with patch.object(engine, "_admit_launch", side_effect=deny_codex):
                    outcome = engine.run_managed_task(
                        project_path=self.project, prompt="Pre-launch quota denial", director_provider="codex",
                    )
                self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
                self.assertEqual(outcome.director_provider, "claude" if shared else "codex-2")
                self.assertEqual(engine.registry.get("codex").calls, [])
                self.assertEqual(len(second.calls), int(not shared))
                self.assertEqual(outcome.task.retry_count, 0)

    def test_side_effecting_write_still_requires_review(self) -> None:
        engine, second = self.routing_engine(
            cross_account_failover=True, exhausted_on_launch="codex", claude_available=True,
        )
        outcome = engine.run_managed_task(
            project_path=self.project, prompt="Publish a release", director_provider="codex",
            permission_scope=PermissionScope.WORKSPACE_WRITE, has_external_side_effects=True,
        )
        self.assertEqual(outcome.task.status, TaskStatus.NEEDS_REVIEW)
        self.assertIsNone(outcome.task.account_switch)
        self.assertEqual(second.calls, [])
        self.assertEqual(engine.registry.get("claude").calls, [])

    def test_quota_resume_prefers_same_agent_and_records_rebind(self) -> None:
        engine, _ = self.routing_engine(
            cross_account_failover=True, exhausted_on_launch="codex", claude_available=True,
        )
        engine.update_project_config(self.project, auto_failover=False)
        paused = engine.run_managed_task(
            project_path=self.project, prompt="Resume queued work", director_provider="codex",
        )
        self.assertEqual(paused.task.status, TaskStatus.PAUSED_QUOTA)
        engine.update_project_config(self.project, auto_failover=True)
        resumed, = engine.resume_project(self.project)
        self.assertEqual(resumed.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(resumed.task.task_id, paused.task.task_id)
        self.assertEqual(resumed.task.account_switch, {"from": "codex", "to": "codex-2"})

    def test_worker_failover_prefers_same_agent_even_if_it_is_the_director(self) -> None:
        engine, second = self.routing_engine(
            cross_account_failover=True, exhausted_on_launch="codex", claude_available=True,
        )
        outcome = engine.run_managed_task(
            project_path=self.project, prompt="TEAM task", director_provider="codex-2",
            subtasks=[SubtaskSpec("Pinned worker", provider="codex")],
        )
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        worker, = outcome.worker_results
        self.assertEqual(worker["provider"], "codex-2")
        self.assertEqual(len(second.calls), 2)
        task = engine.store.get_task(worker["task_id"])
        self.assertEqual(task.account_switch, {"from": "codex", "to": "codex-2"})
        self.assertEqual(engine.registry.get("claude").calls, [])

    def test_initial_director_named_account_routing_is_opt_in(self) -> None:
        for enabled, expected in ((False, "codex"), (True, "codex-2")):
            with self.subTest(enabled=enabled), patch.dict(
                os.environ, {"OKSOKO_HOME": str(self.base / f"initial-{enabled}")},
            ):
                engine, _ = self.routing_engine(route_named_accounts=enabled)
                outcome = engine.run_managed_task(project_path=self.project, prompt="Automatic director")
                self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
                self.assertEqual(outcome.director_provider, expected)

    def test_named_director_exhaustion_does_not_switch_on_failover_retry_or_resume(self) -> None:
        engine, second = self.routing_engine(route_named_accounts=True, exhausted_on_launch="codex-2")
        request = {"project_path": self.project, "prompt": "Automatic director", "idempotency_key": "retry"}
        outcome = engine.run_managed_task(**request)
        self.assertEqual(outcome.task.status, TaskStatus.PAUSED_QUOTA)
        self.assertEqual(outcome.director_provider, "codex-2")
        self.assertEqual(outcome.failovers, [])
        self.assertEqual(engine.resume_project(self.project), [])
        retried = engine.run_managed_task(**request)
        self.assertEqual(retried.task.task_id, outcome.task.task_id)
        self.assertEqual(retried.director_provider, "codex-2")
        self.assertEqual(len(second.calls), 1)
        self.assertEqual(engine.registry.get("codex").calls, [])

    def test_named_director_does_not_fail_over_to_vendor_named_default_account(self) -> None:
        engine, second = self.routing_engine(
            route_named_accounts=True, exhausted_on_launch="codex-2", vendor_provider="openai",
        )
        outcome = engine.run_managed_task(project_path=self.project, prompt="Automatic director")
        self.assertEqual(outcome.director_provider, "codex-2")
        self.assertEqual(outcome.task.status, TaskStatus.PAUSED_QUOTA)
        self.assertEqual(outcome.failovers, [])
        self.assertEqual(engine.resume_project(self.project), [])
        self.assertEqual(len(second.calls), 1)
        self.assertEqual(engine.registry.get("codex").calls, [])

    def test_proactive_handover_cannot_switch_accounts(self) -> None:
        for current in ("codex", "codex-2"):
            with self.subTest(current=current), patch.dict(
                os.environ, {"OKSOKO_HOME": str(self.base / f"handover-{current}")},
            ):
                engine, _ = self.routing_engine(route_named_accounts=True)
                engine.config.proactive_handover_pct = 80
                outcome = engine.run_managed_task(
                    project_path=self.project, prompt="Proactive handover check", director_provider=current,
                )
                self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
                self.assertEqual(outcome.director_provider, current)
                self.assertEqual(outcome.failovers, [])

    def test_proactive_quota_handover_prefers_same_agent(self) -> None:
        engine, _ = self.routing_engine(cross_account_failover=True, claude_available=True)
        engine.config.proactive_handover_pct = 55
        outcome = engine.run_managed_task(
            project_path=self.project, prompt="Prepare quota handover", director_provider="codex",
        )
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(engine.registry.get("codex").calls, [])
        failover, = outcome.failovers
        self.assertEqual(failover["scope"], "proactive_director")
        self.assertEqual(outcome.task.account_switch, {"from": "codex", "to": "codex-2"})

    def test_unpinned_worker_can_start_on_named_account_without_switching_accounts(self) -> None:
        engine, second = self.routing_engine(route_named_accounts=True, exhausted_on_launch="codex-2")
        engine.registry.register(FakeAdapter("claude"))
        engine.init_project(self.project, allowed_providers=["claude", "codex", "codex-2"], auto_failover=True)
        outcome = engine.run_managed_task(
            project_path=self.project, prompt="TEAM task", director_provider="claude",
            subtasks=[SubtaskSpec("Unpinned worker")],
        )
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        failover, = outcome.worker_results[0]["failovers"]
        self.assertEqual((failover["from"], failover["to"]), ("codex-2", "claude"))
        self.assertEqual(len(second.calls), 1)
        self.assertEqual(engine.registry.get("codex").calls, [])

    def test_global_named_account_routing_cli_round_trip(self) -> None:
        paths = resolve_paths()
        self.assertIs(load_global_config(paths).route_named_accounts, False)
        with self.assertRaisesRegex(ValueError, "route_named_accounts"):
            GlobalConfig.from_dict({"route_named_accounts": "on"})
        config = GlobalConfig(cross_account_failover=True, disabled_adapters=["agy"])
        save_global_config(paths, config)
        for value, enabled in (("on", True), ("off", False)):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(cli_main(["--json", "config", "--route-named-accounts", value]), 0)
            self.assertEqual(json.loads(output.getvalue()), {"route_named_accounts": enabled})
            config.route_named_accounts = enabled
            self.assertEqual(load_global_config(paths), config)

    def test_global_cross_account_failover_cli_round_trip(self) -> None:
        paths = resolve_paths()
        self.assertIs(load_global_config(paths).cross_account_failover, False)
        config = GlobalConfig(route_named_accounts=True, disabled_adapters=["agy"])
        save_global_config(paths, config)
        for value, enabled in (("on", True), ("off", False)):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(cli_main(["--json", "config", "--cross-account-failover", value]), 0)
            self.assertEqual(json.loads(output.getvalue()), {"cross_account_failover": enabled})
            config.cross_account_failover = enabled
            self.assertEqual(load_global_config(paths), config)

    def test_explicit_worker_requires_project_allowlist(self) -> None:
        engine, second = self.routing_engine()
        task = SubtaskSpec("Explicit worker task", provider="codex-2")
        engine.init_project(self.project, allowed_providers=["codex"])
        with self.assertRaisesRegex(PolicyViolationError, "not in project allowlist"):
            engine.run_managed_task(
                project_path=self.project, prompt="Blocked TEAM task", director_provider="codex", subtasks=[task],
            )
        self.assertEqual(second.calls, [])

        engine.init_project(self.project, allowed_providers=["codex", "codex-2"])
        outcome = engine.run_managed_task(
            project_path=self.project, prompt="Allowed TEAM task", director_provider="codex", subtasks=[task],
        )
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(outcome.worker_results[0]["provider"], "codex-2")
        self.assertEqual(len(second.calls), 1)


if __name__ == "__main__":
    unittest.main()
