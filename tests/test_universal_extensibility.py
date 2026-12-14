"""Acceptance tests for Universal Agent Extensibility (all 12 §11 criteria)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from oksoko.adapters.base import (
    AdapterCapabilities,
    AdapterDiscovery,
    AdapterManifest,
    AgentAdapter,
    RunRequest,
    RunResult,
)
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterContractError, AdapterRegistry
from oksoko.cli import main as cli_main
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine, PolicyViolationError, SubtaskSpec
from oksoko.models import (
    AgentProfile,
    Availability,
    CapabilitySupport,
    ErrorKind,
    Mode,
    PermissionScope,
    QuotaModelType,
    QuotaSnapshot,
    QuotaWindow,
    TaskPriority,
    TaskStatus,
    WorkspaceType,
    utc_now_iso,
)
from oksoko.runner import ProcessResult
from oksoko.security import SecurityError


class BrokenCrashingAdapter(AgentAdapter):
    """Simulates a buggy third-party adapter that raises exceptions on every method."""

    name = "broken-plugin"
    binary_name = "broken-plugin"

    def capabilities(self) -> AdapterCapabilities:
        raise RuntimeError("boom in capabilities")

    def discover(self) -> AdapterDiscovery:
        raise RuntimeError("boom in discover")

    def probe_quota(self) -> QuotaSnapshot:
        raise RuntimeError("boom in probe_quota")

    def build_command(self, request: RunRequest) -> list[str]:
        raise RuntimeError("boom in build_command")

    def parse_output(self, proc: ProcessResult) -> RunResult:
        raise RuntimeError("boom in parse_output")


class IncompatibleVersionAdapter(FakeAdapter):
    contract_version = "99.0"


class TestUniversalAgentExtensibility(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.proj = self.root / "ext_repo"
        self.proj.mkdir()
        self.paths = resolve_paths(self.root / "oksoko_home")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _snap(
        self,
        provider: str,
        pct: float,
        *,
        quota_pool: str | None = None,
        quota_model: QuotaModelType = QuotaModelType.SUBSCRIPTION,
    ) -> QuotaSnapshot:
        return QuotaSnapshot(
            provider=provider,
            availability=Availability.AVAILABLE,
            observed_at=utc_now_iso(),
            source="fake",
            confidence="high",
            quota_pool=quota_pool,
            quota_model=quota_model,
            windows=(QuotaWindow("5h", remaining_pct=pct),),
        )

    def test_01_to_05_fourth_adapter_registration_routing_director_failover_and_memory(self) -> None:
        """Criteria 1, 2, 3, 4, 5: 4th fake adapter registered with zero Core changes participates in routing,
        becomes DIRECTOR, takes over on quota failover, and accesses shared memory (`devam.md`) & task state."""
        claude = FakeAdapter(
            "claude",
            script=[FakeScriptStep(returncode=1, stderr="429 quota exceeded")],
            quota_snapshot=self._snap("claude", 40.0),
        )
        codex = FakeAdapter("codex", quota_snapshot=self._snap("codex", 35.0))
        agy = FakeAdapter("agy", quota_snapshot=self._snap("agy", 30.0))

        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([claude, codex, agy]))

        # Criterion 1: Dynamically register a 4th agent adapter ("kimi-fake") with zero Core edits
        kimi = FakeAdapter(
            "kimi-fake",
            script=[
                FakeScriptStep(returncode=0, stdout="Kimi took over as DIRECTOR and finished!"),
                FakeScriptStep(returncode=0, stdout="Kimi led TEAM session cleanly!"),
            ],
            quota_snapshot=self._snap("kimi-fake", 92.0),
        )
        prof = eng.register_adapter(
            kimi,
            profile=AgentProfile(
                profile_id="kimi-fake",
                agent="kimi-cli",
                provider="moonshot",
                model="kimi-k2",
                auth_profile="personal",
                quota_pool="moonshot:personal",
            ),
        )
        self.assertEqual(prof.provider, "moonshot")
        self.assertIn("kimi-fake", eng.registry.names())

        eng.init_project(
            self.proj,
            allowed_providers=["claude", "codex", "agy", "kimi-fake"],
            auto_failover=True,
        )

        # Criterion 4 & 5: Claude hits quota -> fails over to kimi-fake (92% highest capacity) -> updates devam.md
        failover_out = eng.run_managed_task(
            project_path=self.proj,
            prompt="Analyze architecture and record checkpoint",
            director_provider="claude",
        )
        self.assertEqual(failover_out.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(failover_out.director_provider, "kimi-fake")
        self.assertEqual(failover_out.failovers[0]["to"], "kimi-fake")
        devam_text, _ = eng.memory.read(self.proj)
        self.assertIn("kimi-fake", devam_text)
        self.assertIn("Analyze architecture and record checkpoint", devam_text)
        self.assertIn("Task completed successfully.", devam_text)
        self.assertIn("No rationale recorded", devam_text)
        # P-08 / A-07 privacy contract: raw provider replies are never copied into persistent memory.
        self.assertNotIn("Kimi took over as DIRECTOR", devam_text)

        # Criterion 2, 3, 5: kimi-fake acts directly as DIRECTOR, reads previous devam.md, and delegates worker
        direct_out = eng.run_managed_task(
            project_path=self.proj,
            prompt="TEAM: Continue work using prior memory",
            director_provider="kimi-fake",
            subtasks=[SubtaskSpec(description="Independent check by codex", provider="codex")],
        )
        self.assertEqual(direct_out.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(direct_out.director_provider, "kimi-fake")
        self.assertEqual(direct_out.worker_results[0]["provider"], "codex")
        # Verify structured checkpoint memory from previous task was delivered to kimi-fake without raw reply leakage
        self.assertIn("Analyze architecture and record checkpoint", kimi.calls[1].prompt)
        self.assertIn("kimi-fake", kimi.calls[1].prompt)
        self.assertNotIn("Kimi took over as DIRECTOR", kimi.calls[1].prompt)

    def test_06_unsupported_capabilities_safely_enforced(self) -> None:
        """Criterion 6: Text-only / non-director adapter cannot lead or write files; Core handles cleanly."""
        text_only = FakeAdapter(
            "text-only-llm",
            quota_snapshot=self._snap("text-only-llm", 99.0),
            capabilities_override=AdapterCapabilities(
                headless_exec=CapabilitySupport.SUPPORTED,
                readonly_sandbox=CapabilitySupport.SUPPORTED,
                file_editing=CapabilitySupport.UNSUPPORTED,
                tool_execution=CapabilitySupport.UNSUPPORTED,
                director_capable=CapabilitySupport.UNSUPPORTED,
                worker_capable=CapabilitySupport.SUPPORTED,
            ),
        )
        codex = FakeAdapter("codex", quota_snapshot=self._snap("codex", 50.0))
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([text_only, codex]))
        eng.init_project(self.proj, allowed_providers=["text-only-llm", "codex"])

        # Explicit DIRECTOR request on non-director-capable adapter is rejected safely
        with self.assertRaises(PolicyViolationError):
            eng.run_managed_task(
                project_path=self.proj,
                prompt="Lead project",
                director_provider="text-only-llm",
            )

        # Auto-routing skips text-only-llm (even with 99% quota!) and selects director-capable codex
        out = eng.run_managed_task(project_path=self.proj, prompt="Lead project automatically")
        self.assertEqual(out.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(out.director_provider, "codex")

        # Worker read-only succeeds on text-only-llm, while workspace_write is blocked cleanly
        out_ro = eng.run_managed_task(
            project_path=self.proj,
            prompt="TEAM: Summarize text",
            director_provider="codex",
            subtasks=[
                SubtaskSpec(
                    description="Read-only summary",
                    provider="text-only-llm",
                    permission_scope=PermissionScope.READ_ONLY,
                )
            ],
        )
        self.assertEqual(out_ro.worker_results[0]["status"], "succeeded")

        with self.assertRaises(PolicyViolationError):
            eng.run_managed_task(
                project_path=self.proj,
                prompt="TEAM: Edit file",
                permission_scope=PermissionScope.WORKSPACE_WRITE,
                director_provider="codex",
                subtasks=[
                    SubtaskSpec(
                        description="Edit file",
                        provider="text-only-llm",
                        permission_scope=PermissionScope.WORKSPACE_WRITE,
                    )
                ],
            )

    def test_07_unknown_quota_adapter_classified_honestly(self) -> None:
        """Criterion 7: Unknown quota adapter is classified UNKNOWN, never treated as unlimited or zero."""
        local_ollama = FakeAdapter("ollama-local", quota_snapshot=None)
        claude = FakeAdapter("claude", quota_snapshot=self._snap("claude", 25.0))
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([local_ollama, claude]))
        eng.init_project(self.proj, allowed_providers=["ollama-local", "claude"])

        summary = eng.quota_summary(self.proj)
        self.assertEqual(summary["quotas"]["ollama-local"]["availability"], "unknown")

        # Known 25% beats unknown (unknown is NOT treated as 100%)
        out = eng.run_managed_task(project_path=self.proj, prompt="Prefer known fresh quota")
        self.assertEqual(out.director_provider, "claude")

        # If claude is exhausted, unknown adapter IS still eligible (NOT treated as 0%)
        exhausted = QuotaSnapshot(
            provider="claude",
            availability=Availability.EXHAUSTED,
            observed_at=utc_now_iso(),
            source="test",
            confidence="high",
        )
        claude.set_quota_snapshot(exhausted)
        eng.set_quota_snapshot(exhausted)
        out2 = eng.run_managed_task(project_path=self.proj, prompt="Fallback to unknown cleanly")
        self.assertEqual(out2.director_provider, "ollama-local")
        self.assertEqual(out2.routing_decision.confidence, "unknown_fallback")

    def test_08_shared_quota_pool_profiles_not_double_counted_and_propagate_exhaustion(self) -> None:
        """Criterion 8: Two profiles sharing one Quota Pool (e.g. OpenCode DeepSeek + OpenCode Kimi on one
        subscription pool) deduplicate to 1 pool and do NOT failover to each other when that pool exhausts."""
        opencode_ds = FakeAdapter(
            "opencode-deepseek",
            script=[FakeScriptStep(returncode=1, stderr="429 rate limit exceeded on shared pool")],
            quota_snapshot=self._snap(
                "opencode-deepseek", 60.0, quota_pool="opencode:sub-1", quota_model=QuotaModelType.SHARED_POOL
            ),
        )
        opencode_kimi = FakeAdapter(
            "opencode-kimi",
            script=[FakeScriptStep(returncode=0, stdout="Should NEVER run when shared pool exhausted")],
            quota_snapshot=self._snap(
                "opencode-kimi", 60.0, quota_pool="opencode:sub-1", quota_model=QuotaModelType.SHARED_POOL
            ),
        )
        independent_codex = FakeAdapter(
            "codex",
            script=[FakeScriptStep(returncode=0, stdout="Independent pool took over")],
            quota_snapshot=self._snap("codex", 45.0, quota_pool="openai:default"),
        )

        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([independent_codex]))
        eng.register_adapter(
            opencode_ds,
            profile=AgentProfile(
                profile_id="opencode-deepseek",
                agent="opencode",
                provider="deepseek",
                model="deepseek-r1",
                auth_profile="sub-1",
                quota_pool="opencode:sub-1",
            ),
        )
        eng.register_adapter(
            opencode_kimi,
            profile=AgentProfile(
                profile_id="opencode-kimi",
                agent="opencode",
                provider="moonshot",
                model="kimi-k2",
                auth_profile="sub-1",
                quota_pool="opencode:sub-1",
            ),
        )
        eng.init_project(
            self.proj,
            allowed_providers=["opencode-deepseek", "opencode-kimi", "codex"],
            auto_failover=True,
        )

        # Deduplicated quota pool view counts opencode:sub-1 ONCE with 2 members
        summary = eng.quota_summary(self.proj)
        self.assertEqual(len(summary["quota_pools"]), 2)
        self.assertEqual(
            sorted(summary["quota_pools"]["opencode:sub-1"]["members"]),
            ["opencode-deepseek", "opencode-kimi"],
        )

        # When opencode-deepseek hits quota exhaustion, opencode-kimi (same pool!) MUST be skipped,
        # failing over directly to independent_codex!
        out = eng.run_managed_task(
            project_path=self.proj,
            prompt="Shared pool failover test",
            director_provider="opencode-deepseek",
        )
        self.assertEqual(out.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(out.director_provider, "codex")
        self.assertEqual(len(opencode_kimi.calls), 0)

    def test_09_disabled_adapter_excluded_from_routing_and_execution(self) -> None:
        """Criterion 9: Disabled adapter cannot participate in routing, direct run, or failover."""
        qwen = FakeAdapter("qwen-code", quota_snapshot=self._snap("qwen-code", 95.0))
        codex = FakeAdapter("codex", quota_snapshot=self._snap("codex", 40.0))
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([qwen, codex]))
        eng.init_project(self.proj, allowed_providers=["qwen-code", "codex"])

        eng.disable_adapter("qwen-code")
        self.assertFalse(eng.registry.is_enabled("qwen-code"))

        # Explicit call to disabled adapter rejected
        with self.assertRaises(PolicyViolationError):
            eng.run_managed_task(project_path=self.proj, prompt="Try disabled", director_provider="qwen-code")

        # Auto-routing ignores disabled qwen-code (95%) and selects codex (40%)
        out = eng.run_managed_task(project_path=self.proj, prompt="Route around disabled")
        self.assertEqual(out.director_provider, "codex")
        self.assertEqual(len(qwen.calls), 0)

        # Re-enabling restores participation
        eng.enable_adapter("qwen-code")
        out2 = eng.run_managed_task(project_path=self.proj, prompt="Route after re-enable")
        self.assertEqual(out2.director_provider, "qwen-code")

    def test_10_faulty_adapter_isolated_and_core_stays_operational(self) -> None:
        """Criterion 10: Crashing adapter does not crash doctor, quota, or healthy adapter execution."""
        broken = BrokenCrashingAdapter()
        healthy = FakeAdapter("codex", quota_snapshot=self._snap("codex", 70.0))
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([broken, healthy], opt_in_approved=True))
        eng.init_project(self.proj, allowed_providers=["broken-plugin", "codex"])

        # doctor() and quota_summary() must NOT crash
        doc = eng.doctor()
        self.assertTrue(doc["ok"])
        by_name = {a["provider"]: a for a in doc["adapters"]}
        self.assertFalse(by_name["broken-plugin"]["healthy"])
        self.assertTrue(by_name["codex"]["healthy"])

        qsum = eng.quota_summary(self.proj)
        self.assertEqual(qsum["quotas"]["broken-plugin"]["availability"], "offline")

        # Routing cleanly skips broken-plugin and completes on codex
        out = eng.run_managed_task(project_path=self.proj, prompt="Run despite broken plugin")
        self.assertEqual(out.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(out.director_provider, "codex")

    def test_11_quota_reserve_applies_to_newly_registered_adapters(self) -> None:
        """Criterion 11: Quota Reserve protects newly added adapters on normal tasks and unlocks for critical."""
        deepseek = FakeAdapter("deepseek-cli", quota_snapshot=self._snap("deepseek-cli", 25.0))
        codex = FakeAdapter("codex", quota_snapshot=self._snap("codex", 18.0))
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([codex]))
        eng.register_adapter(deepseek)
        eng.init_project(
            self.proj,
            allowed_providers=["deepseek-cli", "codex"],
            quota_reserves={"deepseek-cli": 20.0},
        )

        # Normal priority: deepseek usable=5%, codex usable=18% -> codex wins!
        out_normal = eng.run_managed_task(
            project_path=self.proj, prompt="Normal task", priority=TaskPriority.NORMAL
        )
        self.assertEqual(out_normal.director_provider, "codex")

        # Critical priority: deepseek reserve unlocked (25% > 18%) -> deepseek wins!
        out_crit = eng.run_managed_task(
            project_path=self.proj, prompt="Critical fix", priority=TaskPriority.CRITICAL
        )
        self.assertEqual(out_crit.director_provider, "deepseek-cli")

    def test_12_hermes_independent_plus_contract_and_optin_security(self) -> None:
        """Criterion 12 + SDK security: Full orchestration without Hermes, contract version check,
        untrusted opt-in gate, and new CLI agents/adapters/quota reserve subcommands."""
        self.assertFalse(any("hermes" in m.lower() for m in sys.modules))
        reg = AdapterRegistry([FakeAdapter("claude"), FakeAdapter("codex")])

        # Incompatible contract major version rejected
        with self.assertRaises(AdapterContractError):
            reg.register(IncompatibleVersionAdapter("bad-ver"), opt_in_approved=True)

        # Untrusted third-party adapter rejected without explicit opt-in approval (default-deny!)
        untrusted = FakeAdapter("third-party")
        untrusted_manifest = AdapterManifest(
            adapter_name="third-party",
            source="external",
            trusted=False,
            requires_process_isolation=False,
        )
        with self.assertRaises(SecurityError):
            reg.register(untrusted, manifest=untrusted_manifest)

        # Explicitly approved opt-in succeeds when process isolation is not required
        reg.register(untrusted, manifest=untrusted_manifest, opt_in_approved=True)

        eng = OksokoEngine(paths=self.paths, registry=reg)
        eng.init_project(self.proj, allowed_providers=["claude", "codex", "third-party"])

        # CLI subcommands work cleanly
        self.assertEqual(cli_main(["--json", "agents", "list"], engine=eng), 0)
        self.assertEqual(cli_main(["--json", "agents", "inspect", "third-party"], engine=eng), 0)
        self.assertEqual(cli_main(["--json", "agents", "capabilities", "third-party"], engine=eng), 0)
        self.assertEqual(cli_main(["--json", "agents", "disable", "third-party"], engine=eng), 0)
        self.assertFalse(eng.registry.is_enabled("third-party"))
        self.assertEqual(cli_main(["--json", "agents", "enable", "third-party"], engine=eng), 0)
        self.assertTrue(eng.registry.is_enabled("third-party"))
        self.assertEqual(cli_main(["--json", "adapters", "validate"], engine=eng), 0)
        self.assertEqual(
            cli_main(["--json", "--project", str(self.proj), "quota", "reserve", "third-party=25"], engine=eng),
            0,
        )
        self.assertEqual(eng.require_project(self.proj).quota_reserves["third-party"], 25.0)

    def test_13_non_development_workspace_and_chat_mode_are_git_independent(self) -> None:
        """Verify Core operates cleanly on non-Git General Chat / Research workspaces without creating devam.md
        or allowing workspace_write escalation in CHAT mode."""
        chat_dir = self.root / "general_chat_ws"
        chat_dir.mkdir()
        claude = FakeAdapter("claude", quota_snapshot=self._snap("claude", 80.0))
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([claude]))
        ws = eng.init_project(
            chat_dir,
            allowed_providers=["claude"],
            workspace_type=WorkspaceType.GENERAL_CHAT,
        )
        self.assertEqual(ws.workspace_type, WorkspaceType.GENERAL_CHAT)

        # CHAT mode strictly blocks workspace_write escalation
        with self.assertRaises(PolicyViolationError):
            eng.run_managed_task(
                project_path=chat_dir,
                prompt="Chat trying to write files",
                director_provider="claude",
                mode=Mode.CHAT,
                permission_scope=PermissionScope.WORKSPACE_WRITE,
            )

        out = eng.run_managed_task(
            project_path=chat_dir,
            prompt="Explain the myth of Öksökö briefly",
            director_provider="claude",
            mode=Mode.CHAT,
        )
        self.assertEqual(out.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(out.task.permission_scope, PermissionScope.CHAT_ONLY)
        # Non-development workspace does NOT require Git or pollute directory with devam.md
        self.assertFalse((chat_dir / "devam.md").exists())
        self.assertNotIn("Git Context:", claude.calls[0].prompt)


if __name__ == "__main__":
    unittest.main()
