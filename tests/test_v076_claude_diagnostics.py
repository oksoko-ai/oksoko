"""Offline tests for Claude quota reporting: settings refusal, offline CLI and missing status line."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from oksoko import claude_statusline
from oksoko.adapters.base import AdapterDiscovery
from oksoko.adapters.claude import (
    CLAUDE_AUTH_MESSAGE,
    CLAUDE_DEFAULT_SETTINGS_REFUSAL_MESSAGE,
    CLAUDE_ISOLATED_SETTINGS_REFUSAL_MESSAGE,
    CLAUDE_OFFLINE_MESSAGE,
    CLAUDE_PAID_API_MESSAGE,
    CLAUDE_SETTINGS_REFUSAL_PREFIX,
    ClaudeAdapter,
    claude_quota_diagnostic,
)
from oksoko.adapters.context import NativeContext, ProviderContextError, ProviderSettingsOverrideError
from oksoko.adapters.registry import AdapterRegistry
from oksoko.billing import BillingEvidence
from oksoko.cli import main
from oksoko.config import SHARED_DEFAULT_STATUSLINE_STATE_ENV, resolve_paths
from oksoko.core import OksokoEngine
from oksoko.models import AgentProfile, Availability, QuotaSnapshot, QuotaWindow
from oksoko.quota import merge_quota_observation

NOW = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
SENTINEL = "oksoko-v076-sentinel-hook-value"


def _discovery(adapter: ClaudeAdapter, **fields) -> AdapterDiscovery:
    values = dict(provider="claude", installed=True, binary_path="/fixture/claude", version="2.1.42",
                  authenticated=True, auth_method="claude.ai", capabilities=adapter.capabilities())
    values.update(fields)
    return AdapterDiscovery(**values)


class _Env(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {
            "OKSOKO_HOME": str(self.root / "oksoko"), "OKSOKO_MANAGED_ROLE": "",
            SHARED_DEFAULT_STATUSLINE_STATE_ENV: str(self.root / "no-shared-state"),
        }))
        self.state_dir = resolve_paths().state_dir


class TestSettingsRefusalReporting(_Env):
    def _hook_home(self) -> tuple[Path, Path, bytes]:
        home = self.root / "home"
        settings = home / ".claude" / "settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"hooks": {"PreToolUse": [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": f"/bin/echo {SENTINEL}"}]},
        ]}}), encoding="utf-8")
        return home, settings, settings.read_bytes()

    def _refusing_registry(self, adapter: ClaudeAdapter, home: Path) -> AdapterRegistry:
        def capture(cwd, **_kwargs):
            return NativeContext.capture("claude", Path("/"), sys.executable, {"HOME": str(home)})

        self.enterContext(patch.object(adapter, "native_context", side_effect=capture))
        return AdapterRegistry([adapter])

    def test_real_hook_policy_raises_settings_override(self) -> None:
        home, _, _ = self._hook_home()
        with self.assertRaises(ProviderSettingsOverrideError):
            NativeContext.capture("claude", Path("/"), sys.executable, {"HOME": str(home)})

    def test_default_hook_refusal_is_reported_as_refusal_not_outage(self) -> None:
        home, settings, original = self._hook_home()
        adapter = ClaudeAdapter()
        registry = self._refusing_registry(adapter, home)

        snapshot = registry.safe_probe_quota("claude")

        # Safe refusal is preserved: offline for admission, fault source, no quota windows.
        self.assertEqual(snapshot.availability, Availability.OFFLINE)
        self.assertEqual(snapshot.source, "adapter_fault_isolated")
        self.assertEqual(snapshot.windows, ())
        self.assertEqual(snapshot.error_message, CLAUDE_DEFAULT_SETTINGS_REFUSAL_MESSAGE)
        self.assertTrue(snapshot.error_message.startswith(CLAUDE_SETTINGS_REFUSAL_PREFIX))
        self.assertIn("not an outage", snapshot.error_message)
        self.assertIn("Quota stays unknown", snapshot.error_message)
        self.assertNotIn(SENTINEL, snapshot.error_message)
        self.assertNotIn(str(home), snapshot.error_message)
        self.assertEqual(settings.read_bytes(), original)

        diagnostic = claude_quota_diagnostic(snapshot)
        self.assertEqual(diagnostic["state"], "settings_refused")
        self.assertFalse(diagnostic["isolated_profile"])
        self.assertFalse(diagnostic["quota_known"])

        discovery = registry.safe_discover("claude")
        self.assertTrue(discovery.settings_override_blocked)
        self.assertNotIn(SENTINEL, discovery.notes)
        self.assertEqual(settings.read_bytes(), original)

    def test_isolated_profile_refusal_names_the_isolated_profile(self) -> None:
        adapter = ClaudeAdapter(config_root=self.root / "isolated")
        registry = AdapterRegistry()
        self.enterContext(patch.object(adapter, "native_context", side_effect=ProviderSettingsOverrideError("x")))
        registry.register(adapter, profile=AgentProfile(
            profile_id="work", agent="claude", provider="claude", auth_profile="work"))

        snapshot = registry.safe_probe_quota("work")
        self.assertEqual(snapshot.availability, Availability.OFFLINE)
        self.assertEqual(snapshot.error_message, CLAUDE_ISOLATED_SETTINGS_REFUSAL_MESSAGE)
        diagnostic = claude_quota_diagnostic(snapshot)
        self.assertEqual(diagnostic["state"], "settings_refused")
        self.assertTrue(diagnostic["isolated_profile"])

    def test_other_context_errors_keep_generic_fault_report(self) -> None:
        adapter = ClaudeAdapter()
        self.enterContext(patch.object(adapter, "native_context",
                                       side_effect=ProviderContextError("Provider MCP configuration is invalid")))
        snapshot = AdapterRegistry([adapter]).safe_probe_quota("claude")
        self.assertEqual(snapshot.source, "adapter_fault_isolated")
        self.assertTrue(snapshot.error_message.startswith("Adapter quota probe error (isolated):"))
        self.assertEqual(claude_quota_diagnostic(snapshot)["state"], "probe_fault")

    def test_refusal_hold_is_replaced_by_next_working_probe(self) -> None:
        adapter = ClaudeAdapter()
        self.enterContext(patch.object(adapter, "native_context", side_effect=ProviderSettingsOverrideError("x")))
        refused = AdapterRegistry([adapter]).safe_probe_quota("claude")
        missing = QuotaSnapshot("claude", Availability.UNKNOWN, observed_at=NOW.isoformat(),
                                source="claude_statusline:missing", confidence="unknown")
        merged = merge_quota_observation(refused, missing, NOW)
        self.assertEqual(merged.source, "claude_statusline:missing")


class TestDiscoveryReporting(_Env):
    def _probe(self, adapter: ClaudeAdapter, discovery: AdapterDiscovery) -> QuotaSnapshot:
        with patch.object(adapter, "discover_for", return_value=discovery):
            return adapter.probe_quota_for(expected_state_roots=(self.root, self.root, self.state_dir))

    def test_missing_cli_is_offline_not_refused(self) -> None:
        adapter = ClaudeAdapter()
        snapshot = self._probe(adapter, _discovery(adapter, installed=False, binary_path=None, version=None,
                                                   authenticated=False))
        self.assertEqual((snapshot.availability, snapshot.source), (Availability.OFFLINE, "discovery"))
        self.assertEqual(snapshot.error_message, CLAUDE_OFFLINE_MESSAGE)
        self.assertEqual(claude_quota_diagnostic(snapshot)["state"], "offline")

    def test_unauthenticated_and_paid_api_are_distinct(self) -> None:
        adapter = ClaudeAdapter()
        unauth = self._probe(adapter, _discovery(adapter, authenticated=False))
        self.assertEqual(unauth.availability, Availability.AUTH_REQUIRED)
        self.assertEqual(unauth.error_message, CLAUDE_AUTH_MESSAGE)
        self.assertEqual(claude_quota_diagnostic(unauth)["state"], "auth_required")

        paid = self._probe(adapter, _discovery(adapter, billing=BillingEvidence(mode="paid_api")))
        self.assertEqual(paid.availability, Availability.AUTH_REQUIRED)
        self.assertEqual(paid.error_message, CLAUDE_PAID_API_MESSAGE)
        self.assertEqual(claude_quota_diagnostic(paid)["state"], "paid_api")

    def test_disabled_adapter_is_reported_as_disabled(self) -> None:
        registry = AdapterRegistry([ClaudeAdapter()], disabled_names={"claude"})
        self.assertEqual(claude_quota_diagnostic(registry.safe_probe_quota("claude"))["state"], "disabled")


@unittest.skipUnless(claude_statusline.statusline_supported(), "status line is POSIX only")
class TestMissingStatuslineReporting(_Env):
    def _read(self, profile_id: str, auth_profile: str) -> QuotaSnapshot:
        profile = AgentProfile(profile_id=profile_id, agent="claude", provider="claude", auth_profile=auth_profile)
        return claude_statusline.read_quota(self.state_dir, profile, now=NOW)

    def test_default_profile_missing_reading(self) -> None:
        snapshot = self._read("claude", "default")
        self.assertEqual(snapshot.availability, Availability.UNKNOWN)
        self.assertEqual(snapshot.source, "claude_statusline:missing")
        self.assertEqual(snapshot.windows, ())
        self.assertEqual(snapshot.error_message, claude_statusline.MISSING_DEFAULT)
        self.assertIn("yourself", snapshot.error_message)
        diagnostic = claude_quota_diagnostic(snapshot)
        self.assertEqual(diagnostic["state"], "statusline_missing")
        self.assertFalse(diagnostic["isolated_profile"])
        self.assertFalse(diagnostic["quota_known"])

    def test_isolated_profile_missing_reading_ignores_default_reading(self) -> None:
        directory = self.state_dir / "telemetry" / "claude"
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.state_dir.chmod(0o700)
        for path in (directory.parent, directory):
            path.mkdir(exist_ok=True, mode=0o700)
        epoch = int(NOW.timestamp())
        (directory / "default.json").write_text(json.dumps({
            "schema": 1, "source": "claude_statusline", "auth_profile": "default",
            "written_at": NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "windows": {"five_hour": {"used_percentage": 10, "resets_at": epoch + 600}},
        }), encoding="utf-8")
        (directory / "default.json").chmod(0o600)

        default = self._read("claude", "default")
        isolated = self._read("work", "work")

        self.assertEqual(claude_quota_diagnostic(default)["state"], "measured")
        self.assertTrue(claude_quota_diagnostic(default)["quota_known"])
        self.assertEqual(isolated.source, "claude_statusline:missing")
        self.assertEqual(isolated.error_message, claude_statusline.MISSING_ISOLATED)
        self.assertNotIn("work", isolated.error_message)
        diagnostic = claude_quota_diagnostic(isolated)
        self.assertEqual(diagnostic["state"], "statusline_missing")
        self.assertTrue(diagnostic["isolated_profile"])
        self.assertFalse(diagnostic["quota_known"])

    def test_missing_message_never_names_paths(self) -> None:
        for auth in ("default", "work"):
            message = self._read("claude" if auth == "default" else auth, auth).error_message
            self.assertNotIn(str(self.root), message)
            self.assertNotIn(".json", message)


class TestUnsupportedPlatformReporting(_Env):
    def test_windows_missing_reading_is_unsupported(self) -> None:
        with patch.object(claude_statusline, "statusline_supported", return_value=False):
            self.assertEqual(claude_statusline.missing_statusline_message("default"),
                             claude_statusline.MISSING_UNSUPPORTED)
            self.assertEqual(claude_statusline.missing_statusline_message("work"),
                             claude_statusline.MISSING_UNSUPPORTED)
            snapshot = QuotaSnapshot("claude", Availability.UNKNOWN, source="claude_statusline:missing",
                                     error_message=claude_statusline.MISSING_UNSUPPORTED)
            self.assertEqual(claude_quota_diagnostic(snapshot)["state"], "statusline_unsupported")


class TestQuotaReportCarriesProbeDiagnostic(_Env):
    """P2: `oksoko quota` shows the latest refusal in text and JSON, even under a runtime hold."""

    def setUp(self) -> None:
        super().setUp()
        adapter = ClaudeAdapter()
        refusing = ClaudeAdapter()
        self.enterContext(patch.object(refusing, "native_context", side_effect=ProviderSettingsOverrideError("x")))
        self.refusal = AdapterRegistry([refusing]).safe_probe_quota("claude")
        self.assertEqual(self.refusal.error_message, CLAUDE_DEFAULT_SETTINGS_REFUSAL_MESSAGE)
        self.engine = OksokoEngine(paths=resolve_paths(), registry=AdapterRegistry([adapter]))
        # The refusal is the probe result; the registry behaviour itself is covered above.
        self.enterContext(patch.object(self.engine.registry, "safe_probe_quota", return_value=self.refusal))
        self.project = self.root / "project"
        self.project.mkdir()

    def _save_runtime_hold(self) -> None:
        now = datetime.now(timezone.utc)
        self.engine.store.save_quota_snapshot(QuotaSnapshot(
            "claude", Availability.EXHAUSTED, observed_at=(now - timedelta(minutes=5)).isoformat(),
            source="runtime_error_signal", confidence="high",
            windows=(QuotaWindow("runtime_limit", remaining_pct=0.0,
                                 reset_at=(now + timedelta(hours=2)).isoformat()),),
        ))

    def _cli(self, *flags: str) -> str:
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["--project", str(self.project), "quota", *flags], engine=self.engine), 0)
        return output.getvalue()

    def _assert_refusal(self, diagnostic: dict) -> None:
        self.assertEqual(diagnostic["state"], "settings_refused")
        self.assertEqual(diagnostic["message"], CLAUDE_DEFAULT_SETTINGS_REFUSAL_MESSAGE)
        self.assertEqual((diagnostic["source"], diagnostic["availability"]), ("adapter_fault_isolated", "offline"))
        self.assertFalse(diagnostic["quota_known"])
        self.assertFalse(diagnostic["isolated_profile"])

    def test_json_keeps_runtime_hold_for_admission_and_reports_the_new_refusal(self) -> None:
        self._save_runtime_hold()
        data = self.engine.quota_summary(include_probe_diagnostics=True)
        quota = data["quotas"]["claude"]
        # Admission evidence is unchanged: the stored hold still wins the merge.
        self.assertEqual((quota["availability"], quota["source"]), ("exhausted", "runtime_error_signal"))
        self.assertEqual(self.engine.store.get_quota_snapshot("claude").source, "runtime_error_signal")
        self._assert_refusal(quota["probe_diagnostic"])

        payload = json.loads(self._cli("--json"))
        self._assert_refusal(payload["quotas"]["claude"]["probe_diagnostic"])
        self.assertEqual(payload["quotas"]["claude"]["availability"], "exhausted")

    def test_text_report_names_the_refusal_instead_of_a_bare_offline(self) -> None:
        for hold in (False, True):
            with self.subTest(hold=hold):
                if hold:
                    self._save_runtime_hold()
                text = self._cli()
                self.assertIn(f"probe: settings_refused - {CLAUDE_DEFAULT_SETTINGS_REFUSAL_MESSAGE}", text)
                self.assertIn("not an outage", text)
                self.assertIn("availability=exhausted" if hold else "availability=offline", text)
                self.assertNotIn(SENTINEL, text)
                self.assertNotIn(str(self.root), text.split("probe:", 1)[1])

    def test_probe_diagnostic_is_opt_in_and_needs_a_probe(self) -> None:
        self.assertNotIn("probe_diagnostic", self.engine.quota_summary()["quotas"]["claude"])
        stored = self.engine.quota_summary(refresh=False, include_probe_diagnostics=True)
        self.assertTrue(all("probe_diagnostic" not in quota for quota in stored["quotas"].values()))

    def test_diagnostic_message_is_sanitized_and_bounded(self) -> None:
        secret = "sk-ant-api03-" + "A" * 40
        noisy = replace(self.refusal, error_message=f"Adapter quota probe error (isolated): token {secret}\n" + "x" * 5000)
        with patch.object(self.engine.registry, "safe_probe_quota", return_value=noisy):
            diagnostic = self.engine.quota_summary(include_probe_diagnostics=True)["quotas"]["claude"]["probe_diagnostic"]
        self.assertEqual(diagnostic["state"], "probe_fault")
        self.assertNotIn(secret, diagnostic["message"])
        self.assertNotIn("\n", diagnostic["message"])
        self.assertLessEqual(len(diagnostic["message"]), 600)


class TestDiagnosticStates(unittest.TestCase):
    def test_statusline_states_and_stale_is_not_known(self) -> None:
        window = QuotaWindow("5h", remaining_pct=50, used=50, reset_at="2026-12-17T13:00:00Z")
        for source, state in (
            ("claude_statusline:stale", "statusline_stale"),
            ("claude_statusline:invalid", "statusline_invalid"),
            ("claude_statusline:clock_skew", "statusline_invalid"),
            ("scope_mismatch", "scope_mismatch"),
            ("something_else", "other"),
        ):
            snapshot = QuotaSnapshot("claude", Availability.UNKNOWN, source=source, windows=(window,))
            result = claude_quota_diagnostic(snapshot)
            self.assertEqual(result["state"], state, source)
            self.assertFalse(result["quota_known"], source)

    def test_measured_without_percent_is_not_known(self) -> None:
        window = QuotaWindow("5h", reset_at="2026-12-17T13:00:00Z")
        snapshot = replace(QuotaSnapshot("claude", Availability.UNKNOWN, source="claude_statusline"),
                           windows=(window,))
        self.assertFalse(claude_quota_diagnostic(snapshot)["quota_known"])


if __name__ == "__main__":
    unittest.main()
