"""Offline regression coverage for v0.7.1 council :highest effort resolution (BUG-V070-01/02)."""

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from oksoko.adapters import AgyAdapter, ClaudeAdapter, CodexAdapter, ModelOption
from oksoko.adapters.agy import AgyDiscovery
from oksoko.adapters.base import AdapterDiscovery
from oksoko.adapters.registry import AdapterRegistry
from oksoko.billing import BillingEvidence
from oksoko.config import GlobalConfig, load_global_config, resolve_paths, save_global_config
from oksoko.core import OksokoEngine
from oksoko.council import Council
from oksoko.fleets import parse_fleet_member
from oksoko.models import Availability, QuotaSnapshot, QuotaWindow
from oksoko.runner import ProcessRunner


def _forbid_live_probe(*args, **kwargs):
    raise AssertionError(f"Offline test attempted a live provider probe: {args!r}")


def _install_probe_guards(test: unittest.TestCase) -> None:
    for target in (
        "oksoko.adapters.base.run_probe_cmd",
        "oksoko.adapters.agy.run_probe_cmd",
        "oksoko.adapters.codex.run_probe_cmd",
        "oksoko.adapters.codex._query_codex_app_server",
    ):
        test.enterContext(patch(target, side_effect=_forbid_live_probe))


def _make_git_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    (repo / "app.txt").write_text("baseline\n", encoding="utf-8")
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    git_cmd = [
        "git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org",
        "-c", "core.hooksPath=" + os.devnull,
    ]
    subprocess.run([*git_cmd, "init", "-q"], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run([*git_cmd, "add", "app.txt"], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run([*git_cmd, "commit", "-qm", "Fixture commit"], cwd=repo, check=True, capture_output=True, env=env)
    return repo


def _write_cli_stub(path: Path, ledger: Path, stdout_file: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    script = (
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        f"ledger = pathlib.Path({str(ledger)!r})\n"
        f"payload = pathlib.Path({str(stdout_file)!r}).read_text(encoding='utf-8')\n"
        "with ledger.open('a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps(sys.argv) + '\\n')\n"
        "sys.stdout.write(payload)\n"
        "sys.stdout.flush()\n"
    )
    path.write_text(script, encoding="utf-8")
    path.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    return path


class CouncilHighestEffortUnitTests(unittest.TestCase):
    def setUp(self):
        _install_probe_guards(self)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = _make_git_repo(root)
        self.codex = CodexAdapter()
        self.agy = AgyAdapter()
        self.claude = ClaudeAdapter()
        self.codex_work = CodexAdapter(config_root=root / "codex-work")
        self.agy_team = AgyAdapter(config_root=root / "agy-team", auth_profile="agy-team")
        registry = AdapterRegistry([self.codex, self.agy, self.claude])
        registry.register(
            self.codex_work,
            profile=replace(self.codex.default_profile(), profile_id="codex-work", auth_profile="codex-work"),
        )
        registry.register(self.agy_team, profile=self.agy_team.default_profile())
        providers = ["codex", "agy", "claude", "codex-work", "agy-team"]
        self.engine = OksokoEngine(
            paths=resolve_paths(root / "state"),
            registry=registry,
            config=GlobalConfig(allowed_providers=providers, provider_priority=providers,
                                agy_model="gemini-4-carbon", os_readonly_sandbox=True),
        )
        save_global_config(self.engine.paths, self.engine.config)
        self.engine.init_project(self.repo, allowed_providers=providers)
        self.council = Council(self.engine, self.repo)
        self.context = Mock(binary="/fixture/provider")

    def _plan(self, spec: str):
        member = self.council._member(parse_fleet_member(spec))
        self.council._plan_selection(member)
        return member

    def test_codex_live_catalog_ultra_resolves_highest_by_provider_order(self):
        live = (
            ModelOption("gpt-5.4", ("ultra", "max", "low", "xhigh", "medium", "high")),
            ModelOption("default", ("low", "medium", "ultra")),
            ModelOption("gpt-5.4-lite", ("low", "medium", "high", "xhigh")),
        )
        for adapter, profile in ((self.codex, "codex"), (self.codex_work, "codex-work")):
            with (
                self.subTest(profile=profile),
                patch.object(adapter, "native_context", return_value=self.context),
                patch.object(adapter, "discover_native", return_value=Mock()),
                patch.object(adapter, "live_model_catalog", return_value=live),
            ):
                planned = self._plan(f"{profile}@gpt-5.4:highest")
                self.assertEqual(planned["model"], {
                    "requested": "gpt-5.4", "planned": "gpt-5.4", "sent": None, "verified": "UNKNOWN",
                })
                self.assertEqual(planned["effort"], {
                    "requested": "highest", "mode": "highest", "planned": "ultra", "sent": None, "verified": "UNKNOWN",
                })

                default_plan = self._plan(f"{profile}@default:highest")
                self.assertEqual((default_plan["model"]["planned"], default_plan["effort"]["planned"]), ("default", "ultra"))

                # Same-model isolation: gpt-5.4-lite must not borrow ultra from gpt-5.4.
                lite_plan = self._plan(f"{profile}@gpt-5.4-lite:highest")
                self.assertEqual((lite_plan["model"]["planned"], lite_plan["effort"]["planned"]), ("gpt-5.4-lite", "xhigh"))

                # Retry re-validates the planned effort against the current live catalog.
                self.council._plan_selection(planned, retry=True)
                with patch.object(adapter, "live_model_catalog",
                                  return_value=(ModelOption("gpt-5.4", ("low", "medium", "high", "xhigh")),)):
                    with self.assertRaisesRegex(ValueError, "requested effort"):
                        self.council._plan_selection(planned, retry=True)

    def test_agy_suffixed_live_catalog_resolves_highest_within_same_family(self):
        live = (
            ModelOption("gemini-4-neon-xhigh"),
            ModelOption("gemini-4-neon-low"),
            ModelOption("gemini-4-neon-high"),
            ModelOption("gemini-4-neon-medium"),
            ModelOption("gemini-4-carbon-max"),
            ModelOption("gemini-4-neon-pro-max"),
            ModelOption("gemini-4-neonx-max"),
            ModelOption("gemini-4-neon-preview"),
            ModelOption("gpt-5.4", quota_scope="Claude and GPT models"),
        )
        for adapter, profile in ((self.agy, "agy"), (self.agy_team, "agy-team")):
            with (
                self.subTest(profile=profile),
                patch.object(adapter, "native_context", return_value=self.context),
                patch.object(adapter, "discover_native", return_value=Mock()),
                patch.object(adapter, "live_model_catalog", return_value=live),
            ):
                for requested in ("gemini-4-neon", "gemini-4-neon-xhigh", "gemini-4-neon-medium", "gemini-4-neon-low"):
                    with self.subTest(requested=requested):
                        planned = self._plan(f"{profile}@{requested}:highest")
                        self.assertEqual(planned["model"], {
                            "requested": requested, "planned": "gemini-4-neon", "sent": None, "verified": "UNKNOWN",
                        })
                        self.assertEqual(planned["effort"], {
                            "requested": "highest", "mode": "highest", "planned": "xhigh",
                            "sent": None, "verified": "UNKNOWN",
                        })

                # Distinct sibling families resolve only their own suffix variants.
                pro = self._plan(f"{profile}@gemini-4-neon-pro:highest")
                self.assertEqual((pro["model"]["planned"], pro["effort"]["planned"]), ("gemini-4-neon-pro", "max"))
                carbon = self._plan(f"{profile}@gemini-4-carbon-max:highest")
                self.assertEqual((carbon["model"]["planned"], carbon["effort"]["planned"]), ("gemini-4-carbon", "max"))

                # Retry keeps the planned (base, effort) pair and fails closed if the variant disappears.
                self.council._plan_selection(planned, retry=True)
                with patch.object(adapter, "live_model_catalog", return_value=(ModelOption("gemini-4-neon-high"),)):
                    with self.assertRaisesRegex(ValueError, "requested effort"):
                        self.council._plan_selection(planned, retry=True)

    def test_agy_passive_catalog_resolves_suffixed_and_rejects_unlisted_variants(self):
        with patch.object(self.agy, "native_context", return_value=None):
            base = self._plan("agy@gemini-4-neon:highest")
            self.assertEqual((base["model"]["planned"], base["effort"]["planned"]), ("gemini-4-neon", "high"))
            suffixed = self._plan("agy@gemini-4-neon-medium:highest")
            self.assertEqual((suffixed["model"]["planned"], suffixed["effort"]["planned"]), ("gemini-4-neon", "high"))
            carbon = self._plan("agy@gemini-4-carbon-xhigh:highest")
            self.assertEqual((carbon["model"]["planned"], carbon["effort"]["planned"]), ("gemini-4-carbon", "xhigh"))
            # Passive static catalog does not list gemini-4-neon-xhigh; must not silently downgrade to high.
            with self.assertRaisesRegex(ValueError, "highest supported effort"):
                self._plan("agy@gemini-4-neon-xhigh:highest")

    def test_provider_specific_ordering_and_no_silent_fallback_on_empty_unknown_or_unsupported(self):
        # Claude uses low/medium/high/max and rejects Codex's ultra or empty haiku efforts.
        self.assertEqual(self._plan("claude@opus:highest")["effort"]["planned"], "max")
        self.assertEqual(self._plan("claude@sonnet:highest")["effort"]["planned"], "high")
        with self.assertRaisesRegex(ValueError, "highest supported effort"):
            self._plan("claude@haiku:highest")
        with patch.object(self.claude, "model_catalog", return_value=(ModelOption("opus", ("low", "ultra")),)):
            with self.assertRaisesRegex(ValueError, "highest supported effort"):
                self._plan("claude@opus:highest")

        # Codex rejects empty efforts, unknown levels (single or mixed), and unsupported labels.
        for bad_levels in ((), ("mystery",), ("low", "mystery"), ("low", "unknown-future")):
            with (
                self.subTest(codex_levels=bad_levels),
                patch.object(self.codex, "native_context", return_value=self.context),
                patch.object(self.codex, "discover_native", return_value=Mock()),
                patch.object(self.codex, "live_model_catalog", return_value=(ModelOption("gpt-5.4", bad_levels),)),
            ):
                with self.assertRaisesRegex(ValueError, "highest supported effort"):
                    self._plan("codex@gpt-5.4:highest")

        # Codex rejects unsupported explicit effort and missing models without silent fallback.
        with (
            patch.object(self.codex, "native_context", return_value=self.context),
            patch.object(self.codex, "discover_native", return_value=Mock()),
            patch.object(self.codex, "live_model_catalog",
                         return_value=(ModelOption("gpt-5.4", ("low", "medium", "high", "xhigh")),)),
        ):
            for spec in ("codex@gpt-5.4:ultra", "codex@gpt-5.4:max", "codex@missing-model:highest"):
                with self.subTest(spec=spec), self.assertRaises(ValueError):
                    self._plan(spec)

        # Agy rejects empty/unknown catalogs, models without suffix variants, missing suffixed models, and fake efforts.
        agy_live = (
            ModelOption("gemini-4-neon-low"),
            ModelOption("gemini-4-neon-medium"),
            ModelOption("gemini-4-neon-pro"),
            ModelOption("gemini-4-neon-ultra"),
            ModelOption("gemini-pro-orchestrator-neon"),
            ModelOption("gpt-5.4", quota_scope="Claude and GPT models"),
        )
        with (
            patch.object(self.agy, "native_context", return_value=self.context),
            patch.object(self.agy, "discover_native", return_value=Mock()),
            patch.object(self.agy, "live_model_catalog", return_value=agy_live),
        ):
            for spec in (
                "agy@gpt-5.4:highest",
                "agy@gemini-pro-orchestrator-neon:highest",
                "agy@gemini-4-neon-xhigh:highest",
                "agy@gemini-4-neon-ultra:highest",
                "agy@gemini-4-neon:xhigh",
                "agy@gemini-4-neon:max",
                "agy@gemini-4-neon:pro",
                "agy@gemini-4-neon:ultra",
                "agy@gemini:4-neon-low",
                "agy@gemini-4-neon-medium:low",
                "agy@gemini-4-neon-medium:medium",
                "agy@default:highest",
                "agy@unknown-model:highest",
            ):
                with self.subTest(spec=spec), self.assertRaises(ValueError):
                    self._plan(spec)

            # Empty live catalog (non-None empty tuple) must also reject without static fallback.
            with patch.object(self.agy, "live_model_catalog", return_value=()):
                with self.assertRaises(ValueError):
                    self._plan("agy@gemini-4-neon:highest")

    def test_agy_adapter_model_validation_enforces_valid_effort_suffixes(self):
        live = (
            ModelOption("gemini-4-neon-xhigh"),
            ModelOption("gemini-4-neon-pro"),
            ModelOption("gemini-4-neon-ultra"),
        )
        self.agy._validate_model_catalog_selection("gemini-4-neon", "xhigh", live)
        self.agy._validate_model_catalog_selection("gemini-4-neon", None, live)
        self.agy._validate_model_catalog_selection("gemini-4-neon-xhigh", None, live)
        for model, effort in (
            ("gemini-4-neon", "pro"),
            ("gemini-4-neon", "ultra"),
            ("gemini", "4-neon-xhigh"),
            ("gemini-4-neon-xhigh", "xhigh"),
            ("gemini-4-neon", "max"),
        ):
            with self.subTest(model=model, effort=effort), self.assertRaisesRegex(ValueError, "requested effort"):
                self.agy._validate_model_catalog_selection(model, effort, live)


@unittest.skipIf(os.name == "nt", "POSIX executable stub fixture")
class CouncilHighestEffortEndToEndTests(unittest.TestCase):
    def setUp(self):
        _install_probe_guards(self)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = _make_git_repo(self.root)
        self.codex = CodexAdapter()
        self.agy = AgyAdapter()
        registry = AdapterRegistry([self.codex, self.agy])
        self.engine = OksokoEngine(
            paths=resolve_paths(self.root / "state"),
            registry=registry,
            config=GlobalConfig(
                allowed_providers=["codex", "agy"],
                provider_priority=["codex", "agy"],
                agy_model="gemini-4-carbon-xhigh", os_readonly_sandbox=True,
            ),
        )
        save_global_config(self.engine.paths, self.engine.config)
        self.engine.init_project(self.repo, allowed_providers=["codex", "agy"])
        wrapper = self.root / "sandbox"
        wrapper.write_text("#!/bin/sh\nwhile [ \"$1\" != -- ]; do shift; done\nshift\nexec \"$@\"\n")
        wrapper.chmod(0o700)
        self.enterContext(patch.object(ProcessRunner, "verify_readonly_sandbox", return_value=str(wrapper)))
        self.ledger = self.root / "argv.jsonl"
        self.codex_out = self.root / "codex_stdout.txt"
        self.agy_out = self.root / "agy_stdout.txt"
        self.codex_bin = _write_cli_stub(self.root / "bin" / "codex", self.ledger, self.codex_out)
        self.agy_bin = _write_cli_stub(self.root / "bin" / "agy", self.ledger, self.agy_out)

    @staticmethod
    def _mock_context(cwd: Path, binary: Path) -> Mock:
        ctx = Mock()
        ctx.cwd = cwd
        ctx.binary = str(binary)
        ctx.env = {"PATH": os.environ.get("PATH", "")}
        ctx.account_context = f"{binary.name}-account"
        ctx.codex_quota_account = ("codex:fixture", None)
        ctx.verify = Mock()
        return ctx

    def _run_council(self, members: list[str], *, codex_stdout: str, agy_stdout: str, chair: str = "codex"):
        if self.ledger.exists():
            self.ledger.unlink()
        self.codex_out.write_text(codex_stdout, encoding="utf-8")
        self.agy_out.write_text(agy_stdout, encoding="utf-8")
        codex_disc = AdapterDiscovery(
            provider="codex", installed=True, binary_path=str(self.codex_bin), version="codex-cli 0.99.0",
            authenticated=True, auth_method="Logged in using ChatGPT", capabilities=self.codex.capabilities(),
            billing=BillingEvidence("subscription", "ChatGPT subscription", "codex login status"), healthy=True,
        )
        agy_groups = self.agy._groups({
            "groups": [{
                "name": "Gemini Models",
                "description": "Models within this group: Gemini 4 Neon, Gemini 4 Carbon",
                "buckets": [{"window": "5h", "remaining_fraction": 0.9}],
            }],
        })
        agy_disc = AgyDiscovery(
            provider="agy", installed=True, binary_path=str(self.agy_bin), version="agy 1.9.0",
            authenticated=True, auth_method="Antigravity subscription", capabilities=self.agy.capabilities(),
            billing=BillingEvidence("subscription", "Antigravity reports zero credits", "agy /usage and /credits"),
            healthy=True, groups=agy_groups, quota_account=("agy:account:fixture", None),
        )
        codex_live = (
            ModelOption("gpt-5.4", ("low", "medium", "high", "xhigh", "ultra")),
            ModelOption("default", ("low", "medium", "high", "xhigh", "ultra")),
        )
        agy_live = (
            ModelOption("gemini-4-neon-low"),
            ModelOption("gemini-4-neon-medium"),
            ModelOption("gemini-4-neon-high"),
            ModelOption("gemini-4-neon-xhigh"),
            ModelOption("gemini-4-carbon-xhigh"),
        )
        codex_quota = QuotaSnapshot(
            "codex", Availability.AVAILABLE, source="codex_app_server:account/rateLimits/read",
            confidence="high", quota_pool="openai:default",
            windows=(QuotaWindow("5h", remaining_pct=90.0),),
        )
        agy_quota = self.agy._snapshot(agy_groups, "gemini-4-neon", self.agy.default_profile())

        with (
            patch.object(self.codex, "native_context", side_effect=lambda cwd, **_: self._mock_context(cwd, self.codex_bin)),
            patch.object(self.agy, "native_context", side_effect=lambda cwd, **_: self._mock_context(cwd, self.agy_bin)),
            patch.object(self.codex, "discover_native", return_value=codex_disc),
            patch.object(self.agy, "discover_native", return_value=agy_disc),
            patch.object(self.codex, "live_model_catalog", return_value=codex_live),
            patch.object(self.agy, "live_model_catalog", return_value=agy_live),
            patch.object(self.codex, "probe_quota_for", return_value=codex_quota),
            patch.object(self.agy, "probe_quota_for", return_value=agy_quota),
            patch.object(self.agy, "_catalog", return_value=(
                ("gemini-4-neon-xhigh", "Gemini 4 Neon (XHigh)"),
                ("gemini-4-neon-high", "Gemini 4 Neon (High)"),
            )),
        ):
            summary = Council(self.engine, self.repo).run("Review highest effort", members=members, chair=chair)
        argvs = (
            [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
            if self.ledger.exists() else []
        )
        return summary, argvs

    def test_end_to_end_provenance_unknown_distinction_and_immutable_profiles(self):
        codex_profile = self.engine.registry.get_profile("codex")
        agy_profile = self.engine.registry.get_profile("agy")
        config_bytes = self.engine.paths.config_file.read_bytes()

        # Case 1: Runtime emits no model/effort metadata -> verified stays UNKNOWN while planned/sent are populated.
        codex_plain = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "t-1"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Codex finding"}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}),
        ]) + "\n"
        agy_plain = json.dumps({"status": "SUCCESS", "conversation_id": "conv-1", "response": "Agy finding"})
        summary, argvs = self._run_council(
            ["codex@gpt-5.4:highest", "agy@gemini-4-neon-xhigh:highest"],
            codex_stdout=codex_plain,
            agy_stdout=agy_plain,
        )
        self.assertEqual(summary["status"], "completed")
        by_provider = {m["provider"]: m for m in summary["members"]}
        self.assertEqual(by_provider["codex"]["model"], {
            "requested": "gpt-5.4", "planned": "gpt-5.4", "sent": "gpt-5.4", "verified": "UNKNOWN",
        })
        self.assertEqual(by_provider["codex"]["effort"], {
            "requested": "highest", "mode": "highest", "planned": "ultra", "sent": "ultra", "verified": "UNKNOWN",
        })
        self.assertEqual(by_provider["agy"]["model"], {
            "requested": "gemini-4-neon-xhigh", "planned": "gemini-4-neon", "sent": "gemini-4-neon", "verified": "UNKNOWN",
        })
        self.assertEqual(by_provider["agy"]["effort"], {
            "requested": "highest", "mode": "highest", "planned": "xhigh", "sent": "xhigh", "verified": "UNKNOWN",
        })
        self.assertEqual(summary["roles"]["chair"]["effort"], {
            "requested": "highest", "mode": "highest", "planned": "ultra", "sent": "ultra", "verified": "UNKNOWN",
        })
        codex_argv = next(argv for argv in argvs if argv[0] == str(self.codex_bin))
        agy_argv = next(argv for argv in argvs if argv[0] == str(self.agy_bin))
        self.assertIn("-m", codex_argv)
        self.assertEqual(codex_argv[codex_argv.index("-m") + 1], "gpt-5.4")
        self.assertIn('model_reasoning_effort="ultra"', codex_argv)
        self.assertIn("--model", agy_argv)
        self.assertEqual(agy_argv[agy_argv.index("--model") + 1], "gemini-4-neon-xhigh")

        # Persistent profiles and config.json (including agy_model) must not change.
        self.assertEqual(self.engine.registry.get_profile("codex"), codex_profile)
        self.assertEqual(self.engine.registry.get_profile("agy"), agy_profile)
        self.assertEqual(self.engine.paths.config_file.read_bytes(), config_bytes)
        self.assertEqual(load_global_config(self.engine.paths).agy_model, "gemini-4-carbon-xhigh")

        # Case 2: Runtime verifies Codex model+effort, and Agy model only (effort remains UNKNOWN).
        codex_verified = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "t-2", "model": "gpt-5.4", "reasoning_effort": "ultra"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Codex finding"}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 6}}),
        ]) + "\n"
        agy_model_only = json.dumps({
            "status": "SUCCESS", "conversation_id": "conv-2", "response": "Agy finding",
            "model": "gemini-4-neon-xhigh",
        })
        summary2, _ = self._run_council(
            ["codex@gpt-5.4:highest", "agy@gemini-4-neon:highest"],
            codex_stdout=codex_verified,
            agy_stdout=agy_model_only,
        )
        self.assertEqual(summary2["status"], "completed")
        by_provider2 = {m["provider"]: m for m in summary2["members"]}
        self.assertEqual(by_provider2["codex"]["model"]["verified"], "gpt-5.4")
        self.assertEqual(by_provider2["codex"]["effort"]["verified"], "ultra")
        self.assertEqual(by_provider2["agy"]["model"], {
            "requested": "gemini-4-neon", "planned": "gemini-4-neon", "sent": "gemini-4-neon",
            "verified": "gemini-4-neon-xhigh",
        })
        self.assertEqual(by_provider2["agy"]["effort"], {
            "requested": "highest", "mode": "highest", "planned": "xhigh", "sent": "xhigh",
            "verified": "UNKNOWN",
        })

    def test_unsupported_explicit_selection_rejects_run_prelaunch_without_profile_changes(self):
        codex_profile = self.engine.registry.get_profile("codex")
        agy_profile = self.engine.registry.get_profile("agy")
        config_bytes = self.engine.paths.config_file.read_bytes()
        for bad_members in (
            ["codex@gpt-5.4:max", "agy@gemini-4-neon:highest"],
            ["codex@gpt-5.4:highest", "agy@gemini-4-neon:max"],
            ["codex@gpt-5.4:highest", "agy@gemini-4-neon-xhigh:xhigh"],
        ):
            with self.subTest(members=bad_members):
                summary, argvs = self._run_council(bad_members, codex_stdout="", agy_stdout="")
                self.assertEqual(summary["status"], "stopped")
                self.assertEqual(summary["stop_code"], "eligibility_denied")
                self.assertEqual(argvs, [])
                self.assertEqual(self.engine.registry.get_profile("codex"), codex_profile)
                self.assertEqual(self.engine.registry.get_profile("agy"), agy_profile)
                self.assertEqual(self.engine.paths.config_file.read_bytes(), config_bytes)


if __name__ == "__main__":
    unittest.main()
