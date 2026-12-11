"""Offline coverage for v0.6.3 optional-CLI sign-in, account-scoped billing and Panel worker-only jobs.

Slice A: Grok/Kimi/Gemini CLI adapter fixes. Slice B: one-click device-code sign-in and billing
confirmation for Grok and Kimi, plus explicit single-turn read-only Panel jobs for worker-only adapters.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import quote

import test_v057_auth_flow_and_api as base
from oksoko import auth_flow, onboarding
from oksoko.adapters import AccountCLIAccess, GrokAccess, GrokAdapter, KimiCodeAdapter, RunRequest
from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.gemini_cli import GeminiCLIAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.auth_flow import AuthFlowError, AuthFlowService, create_clean_profile
from oksoko.billing import BillingEvidence
from oksoko.config import load_global_config, resolve_paths
from oksoko.core import OksokoEngine, SubtaskSpec, WorkerUnavailable
from oksoko.models import (
    Availability, CapabilitySupport, ErrorKind, Mode, PermissionScope, QuotaSnapshot, QuotaWindow, Role, TaskStatus,
)
from oksoko.web import PanelServer

GROK_BINARY = "/fixtures/bin/grok"
KIMI_BINARY = "/fixtures/bin/kimi"
ROOT = Path(__file__).resolve().parents[1]
AGENTS_JS = ROOT / "src/oksoko/ui/static/js/views/agents.js"
HEX64 = re.compile(r"[0-9a-f]{64}")
GROK_SECRET = "xai-access-key-fixture-0001"
GROK_REFRESH = "grok-refresh-fixture-0001"
KIMI_ACCESS = "kimi-access-fixture-0001"
KIMI_REFRESH = "kimi-refresh-fixture-0001"
ENV_CREDENTIAL = "kimi-code-env-0123456789abcdef.json"


class HomeCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "home"
        self.project = self.root / "project"
        self.worktree = self.root / "worktree"
        for path in (self.home, self.project, self.worktree):
            path.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home), "PATH": str(self.root),
        }, clear=True))
        self.request = RunRequest("Review the project", self.worktree, project_root=self.project)

    @staticmethod
    def private_file(path: Path, content: str, mode: int = 0o600) -> Path:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_text(content)
        path.chmod(mode)
        return path


@unittest.skipUnless(os.name == "posix", "POSIX private-file fixture")
class GrokDefaultProbeTests(HomeCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(GrokAdapter, "_find_binary", return_value=GROK_BINARY))
        self.probe = self.enterContext(patch(
            "oksoko.adapters.grok.run_probe_cmd", return_value=(0, "grok 1.0.106 (f5c6f2a85b5a)", ""),
        ))
        self.adapter = GrokAdapter()
        self.auth = self.home / ".grok" / "auth.json"

    def write_auth(self, **overrides):
        entry = {
            "key": GROK_SECRET, "auth_mode": "oauth", "user_id": "user-0001", "principal_id": "principal-0001",
            "team_id": "team-0001", "refresh_token": GROK_REFRESH, "expires_at": "2099-01-01T00:00:00Z",
            "oidc_issuer": "https://auth.x.ai",
        }
        entry.update(overrides)
        entry = {key: value for key, value in entry.items() if value is not None}
        return self.private_file(self.auth, json.dumps({"https://auth.x.ai::0a1b2c3d": entry}))

    def binding(self, discovery):
        return discovery.billing.binding(AdapterRegistry([self.adapter]).get_profile("grok"))

    def test_version_is_parsed_from_the_real_banner(self):
        self.write_auth()
        discovery = self.adapter.discover()
        self.assertEqual(discovery.version, "1.0.106")
        self.assertEqual(self.probe.call_args.args[0], [GROK_BINARY, "--version"])

    def test_missing_auth_json_means_signed_out(self):
        discovery = self.adapter.discover()
        self.assertTrue(discovery.installed)
        self.assertIs(discovery.authenticated, False)
        self.assertFalse(discovery.healthy)

    def test_real_schema_is_authenticated_with_stable_account_scoped_binding(self):
        self.write_auth()
        discovery = self.adapter.discover()
        self.assertIs(discovery.authenticated, True)
        self.assertTrue(discovery.healthy)
        self.assertEqual(discovery.billing.mode, "unknown")
        self.assertTrue(discovery.billing.profile_only)
        binding = self.binding(discovery)
        self.assertRegex(binding, HEX64)
        self.assertEqual(binding, self.binding(self.adapter.discover()))
        # Neither the access key, the refresh token nor the raw account id may leave the probe.
        text = repr(discovery)
        for secret in (GROK_SECRET, GROK_REFRESH, "user-0001"):
            self.assertNotIn(secret, text)
        self.write_auth(user_id="user-0002")
        self.assertNotEqual(binding, self.binding(self.adapter.discover()))

    def test_expired_access_key_is_renewable_only_through_a_refresh_token(self):
        self.write_auth(expires_at="2020-01-01T00:00:00Z")
        self.assertIs(self.adapter.discover().authenticated, True)
        self.write_auth(expires_at="2020-01-01T00:00:00Z", refresh_token=None)
        discovery = self.adapter.discover()
        self.assertIs(discovery.authenticated, False)
        self.assertFalse(discovery.healthy)

    def test_missing_tokens_or_unparseable_expiry_are_signed_out(self):
        for overrides in ({"refresh_token": None, "key": None}, {"expires_at": "tomorrow"}, {"expires_at": 12345}):
            with self.subTest(overrides=overrides):
                self.write_auth(**overrides)
                discovery = self.adapter.discover()
                self.assertIsNot(discovery.authenticated, True)
                self.assertFalse(discovery.healthy)

    def test_api_key_auth_mode_is_paid_api_and_never_healthy(self):
        for mode in ("api_key", "XAI-API"):
            with self.subTest(mode=mode):
                self.write_auth(auth_mode=mode)
                discovery = self.adapter.discover()
                self.assertEqual(discovery.billing.mode, "paid_api")
                self.assertFalse(discovery.healthy)

    def test_api_key_environment_is_paid_api_and_never_healthy(self):
        with patch.dict(os.environ, {"XAI_API_KEY": GROK_SECRET}):
            discovery = self.adapter.discover()
        self.assertEqual(discovery.billing.mode, "paid_api")
        self.assertFalse(discovery.healthy)

    def test_unprivate_corrupt_and_symlinked_files_are_rejected(self):
        self.write_auth()
        self.auth.chmod(0o644)
        discovery = self.adapter.discover()
        self.assertIsNot(discovery.authenticated, True)
        self.assertFalse(discovery.healthy)

        self.private_file(self.auth, "{not json")
        self.assertFalse(self.adapter.discover().healthy)

        self.auth.unlink()
        target = self.private_file(self.root / "elsewhere.json", "{}")
        self.auth.symlink_to(target)
        discovery = self.adapter.discover()
        self.assertIsNot(discovery.authenticated, True)
        self.assertFalse(discovery.healthy)

    def test_missing_account_identity_cannot_be_bound(self):
        self.write_auth(user_id=None, principal_id=None)
        discovery = self.adapter.discover()
        self.assertFalse(discovery.healthy)
        self.assertIsNone(self.binding(discovery))

    def test_execute_is_denied_fail_closed_without_a_billing_confirmation(self):
        self.write_auth()
        runner = Mock()
        result = self.adapter.execute(self.request, runner)
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, ErrorKind.AUTH_REQUIRED)
        runner.run.assert_not_called()
        self.assertNotIn(GROK_SECRET, repr(result))

    def test_explicit_probe_keeps_full_control(self):
        probe = Mock(return_value=GrokAccess(True, "subscription", False, "fixture-account", "0.1.42"))
        adapter = GrokAdapter(access_probe=probe)
        discovery = adapter.discover()
        probe.assert_called_once()
        self.assertTrue(discovery.healthy)
        self.assertEqual(discovery.billing.mode, "subscription")
        self.probe.assert_not_called()


@unittest.skipUnless(os.name == "posix", "POSIX private-file fixture")
class KimiDefaultProbeTests(HomeCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(KimiCodeAdapter, "_find_binary", return_value=KIMI_BINARY))
        self.enterContext(patch("oksoko.adapters.kimi.run_probe_cmd", return_value=(0, "kimi, version 2.9.1", "")))
        self.adapter = KimiCodeAdapter()
        self.native = self.home / ".kimi-code"
        self.credential = self.native / "credentials" / ENV_CREDENTIAL
        self.device = self.native / "device_id"

    def write_credentials(self, device="device-0123456789", **overrides):
        data = {"access_token": KIMI_ACCESS, "refresh_token": KIMI_REFRESH, "expires_at": 4_000_000_000}
        data.update(overrides)
        data = {key: value for key, value in data.items() if value is not None}
        self.native.mkdir(mode=0o700, exist_ok=True)
        (self.native / "credentials").mkdir(mode=0o700, exist_ok=True)
        self.private_file(self.credential, json.dumps(data))
        if device is not None:
            self.private_file(self.device, device + "\n")

    def binding(self, discovery):
        return discovery.billing.binding(AdapterRegistry([self.adapter]).get_profile("kimi"))

    def test_missing_credentials_mean_signed_out(self):
        discovery = self.adapter.discover()
        self.assertTrue(discovery.installed)
        self.assertIs(discovery.authenticated, False)
        self.assertFalse(discovery.healthy)
        self.native.mkdir(mode=0o700)
        (self.native / "credentials").mkdir(mode=0o700)
        self.assertIs(self.adapter.discover().authenticated, False)

    def test_identity_not_device_or_filename_binds_the_account(self):
        for identity in ("account-one", "account-two", None):
            with self.subTest(identity=identity):
                self.write_credentials(user_id=identity, expires_at=1_700_000_000)
                discovery = self.adapter.discover()
                self.assertIs(discovery.authenticated, True)
                self.assertEqual(discovery.version, "2.9.1")
                self.assertEqual(discovery.healthy, identity is not None)
                self.assertEqual(discovery.billing.mode, "unknown")
                self.assertEqual(discovery.billing.profile_only, identity is not None)
                for secret in (KIMI_ACCESS, KIMI_REFRESH, "device-0123456789"):
                    self.assertNotIn(secret, repr(discovery))
                binding = self.binding(discovery)
                if identity == "account-one":
                    self.assertRegex(binding, HEX64)
                    original_binding = binding
                    self.write_credentials(user_id=identity, device="different-fixture-device")
                    self.assertEqual(self.binding(self.adapter.discover()), binding)
                elif identity == "account-two":
                    self.assertRegex(binding, HEX64)
                    self.assertNotEqual(original_binding, binding)
                else:
                    self.assertIsNone(binding)

    def test_malformed_expiry_or_tokens_are_rejected(self):
        cases = (
            {"expires_at": 0}, {"expires_at": -5}, {"expires_at": None}, {"expires_at": float("inf")},
            {"expires_at": "soon"}, {"refresh_token": None}, {"refresh_token": "  "}, {"access_token": None},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                self.write_credentials(**overrides)
                discovery = self.adapter.discover()
                self.assertIsNot(discovery.authenticated, True)
                self.assertFalse(discovery.healthy)

    def test_unprivate_credential_is_rejected(self):
        self.write_credentials()
        self.credential.chmod(0o644)
        discovery = self.adapter.discover()
        self.assertIsNot(discovery.authenticated, True)
        self.assertFalse(discovery.healthy)

    def test_sandbox_bind_mounts_env_credentials_and_device_id(self):
        self.write_credentials()
        env = {"HOME": str(self.home)}
        with patch("oksoko.adapters.kimi.ProcessRunner.verify_readonly_sandbox", return_value="/usr/bin/bwrap"):
            argv = self.adapter._launch_command(
                replace(self.request, binary_path=KIMI_BINARY), self.adapter.discover(), env,
            )
        for source, target in (
            (self.credential, f"/dev/shm/.kimi-code/credentials/{ENV_CREDENTIAL}"),
            (self.device, "/dev/shm/.kimi-code/device_id"),
        ):
            index = argv.index(str(source))
            self.assertEqual((argv[index - 1], argv[index + 1]), ("--ro-bind", target))
        self.assertNotIn("--bind", argv)

    def test_execute_is_denied_fail_closed_without_a_billing_confirmation(self):
        self.write_credentials()
        runner = Mock()
        result = self.adapter.execute(self.request, runner)
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, ErrorKind.AUTH_REQUIRED)
        runner.run.assert_not_called()
        self.assertNotIn(KIMI_ACCESS, repr(result))


class GeminiTrustTests(unittest.TestCase):
    def test_launch_skips_trust_prompt_while_build_command_is_unchanged(self):
        adapter = GeminiCLIAdapter()
        request = RunRequest("Review", Path("/fixtures/project"), binary_path="/fixtures/bin/gemini")
        built = adapter.build_command(request)
        launched = adapter._launch_command(request, None, {})
        self.assertNotIn("--skip-trust", built)
        self.assertEqual(launched[:2], ["/fixtures/bin/gemini", "--skip-trust"])
        self.assertEqual([part for part in launched if part != "--skip-trust"], built)


class SignInTableTests(unittest.TestCase):
    def test_signin_tables_cover_grok_and_kimi_without_profile_support(self):
        self.assertEqual(auth_flow.SIGN_IN["grok"][:2], (("grok", "login", "--device-auth"), r"accounts\.x\.ai"))
        self.assertEqual(auth_flow.SIGN_IN["kimi"][0], ("kimi", "login", "--region", "global"))
        for provider in ("grok", "kimi"):
            self.assertIsNone(auth_flow.SIGN_IN[provider][2])
            self.assertNotIn(provider, auth_flow.PROFILE_PROVIDERS)
        self.assertEqual(auth_flow.PROFILE_PROVIDERS, frozenset({"claude", "codex", "agy"}))
        self.assertEqual(onboarding.SIGN_IN["grok"]["command"], "grok login --device-auth")
        self.assertEqual(onboarding.SIGN_IN["kimi"]["command"], "kimi login --region global")
        for provider in ("grok", "kimi"):
            self.assertEqual(onboarding.SIGN_IN[provider]["key"], f"onboarding.signin_{provider}")

    def test_agents_ui_adds_oauth_hosts_but_keeps_clean_accounts_native_only(self):
        ui = AGENTS_JS.read_text()
        hosts = ui.split("const oauthHosts = {", 1)[1].split("};", 1)[0]
        self.assertIn('grok: ["accounts.x.ai"]', hosts)
        self.assertIn('kimi: ["www.kimi.ai", "kimi.ai", "www.kimi.com", "kimi.com"]', hosts)
        self.assertRegex(ui, r'const accountKinds = \["codex", "claude", "agy"\];')
        dialog = ui.split("function addAccountDialog", 1)[1].split("const name", 1)[0]
        self.assertIn("accountKinds.map", dialog)
        self.assertNotIn("Object.keys(oauthHosts)", ui)
        self.assertIn('agent.reason === "settings_override" && accountKinds.includes(agent.kind)', ui)
        # Signed-out cards offer one-click sign-in and unconfirmed signed-in cards offer the confirmation.
        self.assertIn('status === "signInRequired" && oauthHosts[agent.kind]', ui)
        self.assertIn('status === "confirmSubscription"', ui)


class OptionalSignInCase(base.LocalStateCase):
    def setUp(self):
        super().setUp()
        self.grok = GrokAdapter(access_probe=Mock(return_value=GrokAccess(
            True, "unknown", None, "grok-account", "1.0.106")))
        self.kimi = KimiCodeAdapter(access_probe=Mock(return_value=AccountCLIAccess(
            True, "unknown", None, account_id="kimi-account", version="2.9.1")))
        self.engine = OksokoEngine(
            paths=resolve_paths(self.root / "state-optional"),
            registry=AdapterRegistry([self.worker, self.grok, self.kimi]),
        )

    def unknown(self, name):
        return BillingEvidence("unknown", "Account-scoped fixture", f"{name} fixture", account=f"{name}-account",
                               account_evidence=f"{name}-evidence", profile_only=True)


@unittest.skipUnless(os.name == "posix", "Requires POSIX PTYs and process groups")
class OptionalAuthFlowTests(OptionalSignInCase):
    def service(self, cli, **kwargs):
        service = AuthFlowService(self.engine, spawner=cli, **kwargs)
        self.addCleanup(service.shutdown)
        return service

    def test_device_code_flow_for_grok_and_kimi(self):
        cases = (
            ("grok", ["grok", "login", "--device-auth"], "https://accounts.x.ai/device", "NMVC-3TY3"),
            ("kimi", ["kimi", "login", "--region", "global"], "https://www.kimi.ai/device", "TGDX-DGKT"),
        )
        for provider, argv, url, code in cases:
            with self.subTest(provider=provider):
                cli = base.FakeCLI(f"Open {url} and enter {code}")
                service = self.service(cli)
                flow_id = service.start(provider)["flow_id"]
                try:
                    visible = self.wait_for_flow(lambda: service.status(flow_id), lambda flow: flow["code"])
                    self.assert_flow(visible, "pending", url=url, code=code)
                    (actual_argv, options), = cli.calls
                    self.assertEqual(actual_argv, argv)
                    self.assertIs(options["shell"], False)
                    self.assertIs(options["start_new_session"], True)
                finally:
                    service.shutdown()

    def test_untrusted_urls_are_never_surfaced(self):
        cases = {
            "grok": ["https://accounts.x.ai.evil.invalid/device", "http://accounts.x.ai/device",
                     "https://evil.invalid/accounts.x.ai/device", "https://accounts.x.ai@evil.invalid/device"],
            "kimi": ["https://kimi.ai.evil.invalid/device", "https://www.kimi.ai@evil.invalid/device",
                     "http://www.kimi.com/device", "https://evil.invalid/www.kimi.ai/device"],
        }
        for provider, rejected in cases.items():
            with self.subTest(provider=provider):
                service = self.service(base.FakeCLI("\n".join([*rejected, base.DEVICE_CODE])))
                flow_id = service.start(provider)["flow_id"]
                try:
                    visible = self.wait_for_flow(lambda: service.status(flow_id), lambda flow: flow["code"])
                    self.assert_flow(visible, "pending", code=base.DEVICE_CODE)
                finally:
                    service.shutdown()

    def test_named_and_clean_profiles_are_refused_for_grok_and_kimi(self):
        service = self.service(base.FakeCLI("unused"))
        for provider in ("grok", "kimi"):
            with self.subTest(provider=provider):
                self.assert_flow_error(400, service.start, provider, f"{provider}-work")
                self.assert_flow_error(400, create_clean_profile, self.engine, provider)
                self.assert_flow_error(400, create_clean_profile, self.engine, provider, name=f"{provider}-work")
                with self.assertRaisesRegex(AuthFlowError, "not supported"):
                    service._env(provider, f"{provider}-work")
        self.assertEqual(load_global_config(self.engine.paths).auth_profiles, {})
        self.assertEqual(service._flows, {})

    def test_native_verification_accepts_unknown_billing_awaiting_the_operator(self):
        service = self.service(base.FakeCLI("unused"))
        for provider in ("grok", "kimi"):
            with self.subTest(provider=provider):
                evidence = self.unknown(provider)
                with patch.object(self.engine, "discover_onboarding_billing",
                                  return_value=self.discovery(evidence)):
                    self.assertTrue(service._verify_native(provider, None))
                    self.assertTrue(self.server_onboarding().verify_signin(provider, None))
                with patch.object(self.engine, "discover_onboarding_billing",
                                  return_value=self.discovery(self.billing("paid_api"))):
                    self.assertFalse(service._verify_native(provider, None))

    def server_onboarding(self):
        return onboarding.OnboardingService(self.engine, None)


@unittest.skipUnless(os.name == "posix", "Requires POSIX PTYs and process groups")
class OptionalPanelAPITests(OptionalSignInCase):
    request = base.TestPanelControlAPI.request

    def setUp(self):
        super().setUp()
        self.server = self.run_server(PanelServer, remote_origin=base.REMOTE)

    def test_signin_routes_start_grok_and_kimi_and_refuse_profiles(self):
        cases = (
            ("grok", "https://accounts.x.ai/device", "NMVC-3TY3"),
            ("kimi", "https://www.kimi.ai/device", "TGDX-DGKT"),
        )
        for provider, url, code in cases:
            with self.subTest(provider=provider):
                cli = base.FakeCLI(f"https://evil.invalid/device\n{url}\n{code}")
                self.server.auth_flows = AuthFlowService(self.engine, spawner=cli)
                self.addCleanup(self.server.auth_flows.shutdown)
                start, _ = self.request("POST", base.SIGNIN, 202, data={"provider": provider})
                self.assert_flow(start, "pending", api=True)
                path = f"{base.SIGNIN}/{start['flow_id']}"
                visible = self.wait_for_flow(lambda: self.request("GET", path)[0], lambda flow: flow["code"])
                self.assert_flow(visible, "pending", url=url, code=code, api=True)
                self.assert_flow(self.request("DELETE", path)[0], "canceled", api=True)
                self.request("POST", base.SIGNIN, 400, data={"provider": provider, "profile": f"{provider}-work"})
                self.request("POST", base.CREATE_PROFILE, 400, data={"provider": provider})
                self.request("POST", base.CREATE_PROFILE, 400, data={"provider": provider, "name": f"{provider}-work"})

    def test_billing_ack_binds_and_acknowledges_grok_and_kimi(self):
        for provider in ("grok", "kimi"):
            with self.subTest(provider=provider):
                evidence = self.unknown(provider)
                binding = evidence.binding(self.engine.registry.get_profile(provider))
                self.assertRegex(binding, HEX64)
                ack = {"profile": provider, "binding": binding, "confirmed": True}
                with patch.object(self.engine, "discover_onboarding_billing", return_value=self.discovery(evidence)):
                    self.request("POST", base.BILLING_ACK, 400, data={**ack, "confirmed": False})
                    self.request("POST", base.BILLING_ACK, 409, data={**ack, "binding": "0" * 64})
                    self.assertNotIn(provider, load_global_config(self.engine.paths).billing_acks)
                    result, _ = self.request("POST", base.BILLING_ACK, data=ack)
                    self.assertEqual((result["profile"], result["billing_ack"], result["billing_mode"]),
                                     (provider, True, "unknown"))
                    self.assertEqual(load_global_config(self.engine.paths).billing_acks[provider]["binding"], binding)
                    # A changed (paid) account can no longer be acknowledged.
                with patch.object(self.engine, "discover_onboarding_billing",
                                  return_value=self.discovery(self.billing("paid_api"))):
                    self.request("POST", base.BILLING_ACK, 409, data=ack)

    def test_verified_grok_card_offers_the_billing_confirmation(self):
        evidence = self.unknown("grok")
        with patch.object(self.engine, "discover_onboarding_billing", return_value=self.discovery(evidence)):
            self.assertTrue(self.server.onboarding.verify_signin("grok", None))
            listing, _ = self.request("GET", base.AGENTS)
        card, = [item for item in listing["agents"] if item["id"] == "grok"]
        self.assertEqual((card["kind"], card["authenticated"], card["can_acknowledge_billing"]),
                         ("grok", True, True))
        self.assertEqual(card["billing_binding"], evidence.binding(self.engine.registry.get_profile("grok")))
        self.assertFalse(card["billing_acknowledged"])


def worker_only_capabilities():
    return replace(FakeAdapter("probe").capabilities(), director_capable=CapabilitySupport.UNSUPPORTED)


def fresh_quota(name):
    return QuotaSnapshot(name, Availability.AVAILABLE, confidence="high", source="fixture",
                         account_scope="fixture-account", windows=(QuotaWindow("fixture", remaining_pct=90),))


def init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "README.md").write_text("fixture\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=path, check=True)


class WorkerOnlySoloReadTests(unittest.TestCase):
    """Explicitly named worker-only adapters may run exactly one read-only SOLO turn."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = self.root / "project"
        init_git_repo(self.project)
        self.adapter = FakeAdapter("wonly", capabilities_override=worker_only_capabilities(),
                                   quota_snapshot=fresh_quota("wonly"))
        self.adapter.explicit_dispatch_only = True
        self.engine = OksokoEngine(paths=resolve_paths(self.root / "state"), registry=AdapterRegistry([self.adapter]))
        self.engine.init_project(self.project, allowed_providers=["wonly"])
        self.engine.set_quota_snapshot(fresh_quota("wonly"))

    def run_job(self, **kwargs):
        # Mirrors PanelJobs._dispatch for a read-only job.
        arguments = dict(
            project_path=self.project, prompt="Summarize the project", director_provider="wonly",
            mode=Mode.SOLO, permission_scope=PermissionScope.READ_ONLY, allow_paid_api_fallback=False,
            idempotency_key="web-" + "a" * 32,
        )
        arguments.update(kwargs)
        return self.engine.run_managed_task(**arguments)

    def test_explicit_read_only_solo_job_succeeds_through_the_managed_lifecycle(self):
        outcome = self.run_job()
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(outcome.director_provider, "wonly")
        self.assertEqual(outcome.task.mode, Mode.SOLO)
        self.assertEqual(len(self.adapter.calls), 1)
        self.assertEqual(self.adapter.calls[0].permission_scope, PermissionScope.READ_ONLY)
        # The admitted task is persisted with its idempotency key and replays from cache.
        self.assertEqual(self.run_job().task.task_id, outcome.task.task_id)
        self.assertEqual(len(self.adapter.calls), 1)

    def test_team_dispatch_still_requires_director_capable(self):
        with self.assertRaisesRegex(WorkerUnavailable, "director_capable"):
            self.run_job(mode=Mode.TEAM, idempotency_key=None, subtasks=[SubtaskSpec("Inspect", "wonly")])
        self.assertEqual(self.adapter.calls, [])

    def test_writes_chat_and_non_solo_scopes_never_relax_the_director_check(self):
        for scope in (PermissionScope.WORKSPACE_WRITE, PermissionScope.CHAT_ONLY):
            with self.subTest(scope=scope):
                with self.assertRaisesRegex(WorkerUnavailable, "director_capable"):
                    self.engine._verify_adapter_eligible(
                        "wonly", Role.DIRECTOR, scope, solo_read_worker_only=True,
                    )
        with self.assertRaisesRegex(WorkerUnavailable, "director_capable"):
            self.engine._verify_adapter_eligible("wonly", Role.DIRECTOR, PermissionScope.READ_ONLY)
        # The relaxation substitutes worker capability; it never skips the other requirements.
        self.engine._verify_adapter_eligible("wonly", Role.DIRECTOR, PermissionScope.READ_ONLY,
                                             solo_read_worker_only=True)
        self.assertEqual(self.adapter.calls, [])

    def test_write_jobs_with_a_worker_only_director_are_refused(self):
        with self.assertRaises(Exception):
            self.run_job(permission_scope=PermissionScope.WORKSPACE_WRITE, idempotency_key=None,
                         subtasks=[SubtaskSpec("Edit", "wonly", permission_scope=PermissionScope.WORKSPACE_WRITE)])
        self.assertEqual(self.adapter.calls, [])

    def test_automatic_routing_never_selects_a_worker_only_adapter(self):
        try:
            outcome = self.run_job(director_provider=None, idempotency_key=None)
        except Exception:
            outcome = None
        if outcome is not None:
            self.assertNotEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(self.adapter.calls, [])

    def test_adapters_that_are_not_explicit_dispatch_only_are_not_relaxed(self):
        self.adapter.explicit_dispatch_only = False
        with self.assertRaisesRegex(WorkerUnavailable, "director_capable"):
            self.run_job(idempotency_key=None)
        self.assertEqual(self.adapter.calls, [])

    def test_director_capable_adapters_are_unaffected(self):
        adapter = FakeAdapter("director", quota_snapshot=fresh_quota("director"))
        engine = OksokoEngine(paths=resolve_paths(self.root / "state-director"), registry=AdapterRegistry([adapter]))
        engine.init_project(self.project, allowed_providers=["director"])
        engine.run_managed_task(project_path=self.project, prompt="Summarize", director_provider="director")
        self.assertEqual(len(adapter.calls), 1)


class PanelWorkerOnlyJobTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        project_path = root / "project"
        init_git_repo(project_path)
        self.adapter = FakeAdapter("wonly", capabilities_override=worker_only_capabilities(),
                                   quota_snapshot=fresh_quota("wonly"))
        self.adapter.explicit_dispatch_only = True
        self.engine = OksokoEngine(paths=resolve_paths(root / "state"), registry=AdapterRegistry([self.adapter]))
        self.project = self.engine.init_project(project_path, allowed_providers=["wonly"])
        self.engine.set_quota_snapshot(fresh_quota("wonly"))
        self.server = self.enterContext(PanelServer(self.engine))
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.state_path = f"/api/projects/{quote(self.project.project_id)}"

    def call(self, method, path, body=None):
        headers = {"Authorization": f"Bearer {self.server.token}"}
        if method == "POST":
            headers.update({"Origin": self.server.origin, "Content-Type": "application/json"})
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=4)
        try:
            connection.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_post_jobs_runs_an_explicit_read_only_job_on_a_worker_only_adapter(self):
        status, queued = self.call("POST", "/api/jobs", {
            "project_id": self.project.project_id, "prompt": "Read the project", "provider": "wonly",
        })
        self.assertEqual(status, 202, queued)
        until = time.monotonic() + 8
        while time.monotonic() < until:
            state = self.call("GET", self.state_path)[1]
            if [job["status"] for job in state["jobs"]] == ["succeeded"]:
                break
            time.sleep(0.02)
        else:
            self.fail(f"The job did not finish: {state}")
        persisted = self.engine.store.find_task_by_idempotency_key(self.project.project_id, queued["id"])
        self.assertEqual((persisted.mode, persisted.permission_scope), (Mode.SOLO, PermissionScope.READ_ONLY))
        self.assertEqual(len(self.adapter.calls), 1)
        self.assertEqual(self.adapter.calls[0].permission_scope, PermissionScope.READ_ONLY)

    def test_post_jobs_writes_still_need_a_director_capable_adapter(self):
        status, queued = self.call("POST", "/api/jobs", {
            "project_id": self.project.project_id, "prompt": "Change a file", "provider": "wonly",
            "scope": "workspace_write",
        })
        self.assertEqual(status, 202, queued)
        until = time.monotonic() + 8
        while time.monotonic() < until:
            state = self.call("GET", self.state_path)[1]
            if any(job["status"] == "failed" for job in state["jobs"]):
                break
            time.sleep(0.02)
        else:
            self.fail(f"The write job was not refused: {state}")
        self.assertEqual(self.adapter.calls, [])


@unittest.skipUnless(os.name == "posix", "POSIX private-file fixture")
class PanelAuditRegressionTests(unittest.TestCase):
    UI = ROOT / "src/oksoko/ui/static/js"

    def test_account_scoped_billing_binding_survives_onboarding_restart(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for kind, evidence in (
            ("account", BillingEvidence(mode="unknown", provenance="grok_cli", account="a" * 64,
                                        account_evidence="b" * 64)),
            ("profile_only", BillingEvidence(mode="unknown", provenance="kimi_cli", account_evidence="c" * 64,
                                             profile_only=True)),
        ):
            with self.subTest(kind=kind):
                adapter = FakeAdapter("fixture", billing=evidence)
                engine = OksokoEngine(paths=resolve_paths(root / kind), registry=AdapterRegistry([adapter]))
                first = onboarding.OnboardingService(engine, None)
                profile = engine.registry.get_profile("fixture")
                expected = evidence.binding(profile)
                self.assertRegex(expected or "", HEX64)
                first._verified["fixture"] = onboarding.Verification(
                    checked_at=time.monotonic(), profile_digest=first._profile_digest(profile), reason=None,
                    evidence=evidence, binding=expected, authenticated=True, installed=True)
                first._save_verified_cache()
                saved = json.loads((engine.paths.state_dir / "panel_verified_agents.json").read_text())["fixture"]
                self.assertEqual(saved["account"], evidence.account)
                self.assertIs(saved["profile_only"], evidence.profile_only)

                restored = onboarding.OnboardingService(engine, None)._verified["fixture"].evidence
                self.assertEqual((restored.account, restored.profile_only), (evidence.account, evidence.profile_only))
                self.assertEqual(restored.binding(profile), expected)

    def test_settings_update_never_passes_null_or_false_to_replace_children(self):
        settings = (self.UI / "views/settings.js").read_text()
        self.assertNotIn("apply || null", settings)
        self.assertIn("apply, manual].filter(Boolean)", settings)
        self.assertIn("execute].filter(Boolean)", settings)
        self.assertIn("})].filter(Boolean));", (self.UI / "components/setup-modal.js").read_text())

    def test_unlock_keeps_access_key_details_closed(self):
        source = (self.UI / "app.js").read_text()
        self.assertIn('const advanced = h("details", null, h("summary", null, t("advancedKey")));', source)
        self.assertNotIn("advanced.open = true", source)

    def test_ollama_is_probed_only_on_request(self):
        card = AGENTS_JS.read_text().split("function ollamaCard(", 1)[1].split("\nfunction ", 1)[0]
        probe, before = card.index('get("/api/setup/ollama/models")'), card.index("async ")
        self.assertLess(before, probe)
        self.assertNotIn("void findModels(false)", card)

    def test_kimi_jwt_sub_scopes_binding_and_multiple_credentials_fail_closed(self):
        import base64

        def make_jwt(sub: str) -> str:
            hdr = base64.urlsafe_b64encode(b'{"alg":"none"}').decode("ascii").rstrip("=")
            body = base64.urlsafe_b64encode(json.dumps({"sub": sub}).encode("utf-8")).decode("ascii").rstrip("=")
            return f"{hdr}.{body}.sig"

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        kimi_dir = root / ".kimi-code"
        creds_dir = kimi_dir / "credentials"
        creds_dir.mkdir(parents=True, mode=0o700)
        kimi_dir.chmod(0o700)
        creds_dir.chmod(0o700)
        dev_id = kimi_dir / "device_id"
        dev_id.write_text("device-abc", encoding="utf-8")
        dev_id.chmod(0o600)
        cred_path = creds_dir / "kimi-code-env-0123456789abcdef.json"
        adapter = KimiCodeAdapter()
        with patch.object(KimiCodeAdapter, "_probe_version", return_value="2.9.1"):
            cred_path.write_text(json.dumps({
                "access_token": make_jwt("acct-one"),
                "refresh_token": "rt-one",
                "expires_at": time.time() + 900,
            }), encoding="utf-8")
            cred_path.chmod(0o600)
            a1 = adapter._default_access_probe("/usr/bin/kimi", root, {"HOME": str(root)})

            cred_path.write_text(json.dumps({
                "access_token": make_jwt("acct-two"),
                "refresh_token": "rt-two",
                "expires_at": time.time() + 900,
            }), encoding="utf-8")
            a2 = adapter._default_access_probe("/usr/bin/kimi", root, {"HOME": str(root)})

            self.assertTrue(a1.authenticated)
            self.assertTrue(a2.authenticated)
            self.assertIsNotNone(a1.account_id)
            self.assertIsNotNone(a2.account_id)
            self.assertNotEqual(a1.account_id, a2.account_id)

            # Second credential file makes state ambiguous -> fail closed.
            second = creds_dir / "kimi-code-env-fedcba9876543210.json"
            second.write_text(json.dumps({
                "access_token": make_jwt("acct-three"),
                "refresh_token": "rt-three",
                "expires_at": time.time() + 900,
            }), encoding="utf-8")
            second.chmod(0o600)
            ambiguous = adapter._default_access_probe("/usr/bin/kimi", root, {"HOME": str(root)})
            self.assertIsNone(ambiguous.authenticated)
            self.assertIsNone(ambiguous.account_id)

    def test_grok_rejects_symlink_or_world_writable_dir(self):
        if os.name == "nt":
            self.skipTest("POSIX mode/symlink check")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        grok_dir = root / ".grok"
        grok_dir.mkdir(mode=0o755)
        grok_dir.chmod(0o777)
        auth = grok_dir / "auth.json"
        auth.write_text(json.dumps({
            "https://auth.x.ai::u1": {
                "auth_mode": "oauth",
                "refresh_token": "rt",
                "expires_at": "2099-01-01T00:00:00Z",
                "user_id": "u1",
            }
        }), encoding="utf-8")
        auth.chmod(0o600)
        adapter = GrokAdapter()
        with patch.object(GrokAdapter, "_probe_version", return_value="1.0.106"):
            res = adapter._default_access_probe("/usr/bin/grok", root, {"HOME": str(root)})
        self.assertIsNone(res.authenticated)

    def test_verified_cache_rejects_poisoned_account_and_profile_only(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        adapter = FakeAdapter("fixture", billing=BillingEvidence(mode="subscription", provenance="test"))
        engine = OksokoEngine(paths=resolve_paths(root), registry=AdapterRegistry([adapter]))
        svc = onboarding.OnboardingService(engine, None)
        profile = engine.registry.get_profile("fixture")
        cache_path = engine.paths.state_dir / "panel_verified_agents.json"
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps({
            "fixture": {
                "authenticated": True,
                "installed": True,
                "checked_at_epoch": time.time(),
                "profile_digest": svc._profile_digest(profile),
                "mode": "subscription",
                "provenance": "cached",
                "account": "not-a-hex-digest",
                "account_evidence": "also-invalid",
                "profile_only": True,
            }
        }), encoding="utf-8")
        if os.name != "nt":
            cache_path.chmod(0o600)
        restored = onboarding.OnboardingService(engine, None)._verified["fixture"].evidence
        self.assertIsNone(restored.account)
        self.assertIsNone(restored.account_evidence)
        self.assertFalse(restored.profile_only)


if __name__ == "__main__":
    unittest.main()
