"""Offline tests for guided panel onboarding, the private remote-gateway origin, and the Mac check script."""

from __future__ import annotations

import http.client
import http.server
import io
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.context import ProviderContextError
from oksoko.adapters.registry import AdapterRegistry
from oksoko.billing import BillingEvidence
from oksoko.cli import build_parser, main as cli_main
from oksoko.config import GlobalConfig, load_global_config, resolve_paths, save_global_config
from oksoko.core import OksokoEngine
from oksoko.models import WorkspaceType, utc_now_iso
from oksoko.observability import EVENT_CATALOG
from oksoko.onboarding import VERIFICATION_TTL
from oksoko.panel_i18n import check_catalogs, get_catalog, translate
from oksoko.web import LOOPBACK, PanelServer, _PanelHandler, validate_remote_origin
from oksoko.work import WorkService

ROOT = Path(__file__).resolve().parents[1]
STATUS, VERIFY, PLAN, COMPLETE = (f"/api/onboarding/{action}" for action in ("status", "verify", "plan", "complete"))
REMOTE = "https://oksoko-box.tail12345.ts.net"


def verification_timeout(name):
    return {"name": name, "authenticated": None, "admitted": False, "routing_allowed": False,
            "reason": "verification_timeout", "next_action": "verify",
            "message": translate("en", "signin.verification_timeout")}


class PanelHarness(unittest.TestCase):
    remote_origin: str | None = None

    def setUp(self):
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.projects = data / "projects"
        (self.projects / "first-site").mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(self.projects),
                                                  "OKSOKO_MANAGED_ROLE": ""}))
        self.adapter = FakeAdapter("fixture")
        self.unverified = FakeAdapter("unverified", billing=BillingEvidence())
        self.engine = OksokoEngine(
            paths=resolve_paths(data / "home"),
            config=GlobalConfig(allowed_providers=[self.adapter.name], max_retries=0),
            registry=AdapterRegistry([self.adapter, self.unverified]),
        )
        self.binds = []

        def bind(server, address, handler):
            self.binds.append(address)
            self.assertIs(handler, _PanelHandler)
            server.server_port = 3100

        self.enterContext(patch.object(http.server.ThreadingHTTPServer, "__init__", bind))
        self.enterContext(patch.object(http.server.ThreadingHTTPServer, "server_close"))
        self.enterContext(patch("oksoko.web.WorkService", side_effect=lambda service: WorkService(service, start=False)))
        self.server = self.enterContext(PanelServer(self.engine, remote_origin=self.remote_origin))

    def request(self, method, path, body=None, *, auth=True, origin=True, host=None, client=LOOPBACK):
        server = self.server
        headers = [f"{method} {path} HTTP/1.1", f"Host: {host or server.host}", "Accept-Language: en",
                   "X-Oksoko-UI-Mode: simple"]
        if auth:
            headers.append(f"Authorization: Bearer {server.token if auth is True else auth}")
        if origin is not False and method == "POST":
            headers.append(f"Origin: {server.origin if origin is True else origin}")
        data = b""
        if body is not None:
            data = json.dumps(body).encode()
            headers.extend(["Content-Type: application/json", f"Content-Length: {len(data)}"])
        handler = _PanelHandler.__new__(_PanelHandler)
        handler.server = server
        handler.client_address = (client, 12345)
        handler.rfile = io.BytesIO("\r\n".join(headers).encode() + b"\r\n\r\n" + data)
        handler.wfile = io.BytesIO()
        handler.handle_one_request()
        handler.wfile.seek(0)
        with http.client.HTTPResponse(SimpleNamespace(makefile=lambda *args: handler.wfile)) as response:
            response.begin()
            payload = response.read()
            if response.headers["Content-Type"].startswith("application/json"):
                payload = json.loads(payload)
            return response.status, payload, response.headers

    def snapshot(self):
        config = self.engine.paths.config_file
        return {
            "config": config.read_bytes() if config.exists() else None,
            "projects": [(p.project_id, p.allowed_providers, p.routing_policy) for p in self.engine.store.list_projects()],
            "events": [event["event_id"] for event in self.engine.store.list_events(limit=500)],
            "folder": sorted(str(item.relative_to(self.projects)) for item in self.projects.rglob("*")),
            "engine_config": (list(self.engine.config.allowed_providers), self.engine.config.routing_policy),
        }

    def browser_script(self, path):
        status, body, headers = self.request("GET", path, auth=False)
        self.assertEqual(status, 200, path)
        self.assertEqual(headers["Content-Type"], "text/javascript; charset=utf-8")
        return body.decode()


class OnboardingTests(PanelHarness):
    def verify(self, *providers):
        code, payload, _ = self.request("POST", VERIFY, {"providers": list(providers)})
        self.assertEqual(code, 200, payload)
        return payload["providers"]

    def plan(self, body, expected=200):
        code, payload, _ = self.request("POST", PLAN, body)
        self.assertEqual(code, expected, payload)
        return payload.get("plan", payload)

    def test_status_reports_preflight_providers_and_sign_in_without_writes(self):
        before = self.snapshot()
        code, status, headers = self.request("GET", STATUS)
        self.assertEqual(code, 200, status)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(set(status["setup_check"]), {"platform", "tools", "provider_checks", "provider_options"})
        self.assertEqual(set(status["setup_check"]["provider_options"]), {"claude", "codex", "agy"})
        self.assertEqual(status["setup_check"]["provider_checks"]["authentication"], "unchecked")
        providers = {item["name"]: item for item in status["providers"]}
        self.assertEqual(providers["fixture"]["reason"], "billing_unverified")
        self.assertEqual(providers["unverified"]["reason"], "billing_unverified")
        # The default allowlist names providers that are not registered here.
        self.assertEqual(providers["claude"]["reason"], "unknown_profile")
        for item in status["providers"]:
            self.assertIn(item["sign_in"]["key"], get_catalog("en"))
        self.assertEqual(status["credentials"], "native_sign_in_only")
        self.assertFalse(status["workspace_ready"])
        self.assertIn("MAX_QUOTA", status["routing_policies"])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.adapter.calls, [])

    def test_plan_is_a_deterministic_dry_run_with_zero_writes(self):
        self.verify("fixture")
        before = self.snapshot()
        body = {"providers": ["fixture"], "routing_policy": "SUBSCRIPTION_ONLY",
                "workspace": {"folder": "first-site", "workspace_type": "research"}, "integration_preview": True}
        plan = self.plan(body)
        self.assertRegex(plan["digest"], r"^[0-9a-f]{64}$")
        self.assertEqual(plan["writes"], "none")
        self.assertEqual(plan["blockers"], [])
        self.assertEqual(plan["workspace"]["action"], "register")
        self.assertEqual(plan["changes"]["allowed_providers"]["after"], ["fixture"])
        self.assertEqual(plan["changes"]["routing_policy"], {"before": "SMART_ROUTING", "after": "SUBSCRIPTION_ONLY"})
        self.assertEqual(plan["changes"]["native_provider_configs"], "unchanged")
        preview = plan["integration_preview"]
        self.assertTrue(preview["dry_run"])
        self.assertIn(str((self.projects / "first-site").resolve()), json.dumps(preview))
        self.assertEqual(self.plan(body)["digest"], plan["digest"])
        self.assertNotEqual(self.plan({**body, "routing_policy": "MAX_QUOTA"})["digest"], plan["digest"])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.adapter.calls, [])

    def test_invalid_requests_billing_denial_and_digest_mismatch_are_rejected_without_writes(self):
        self.verify("fixture")
        before = self.snapshot()
        for body in (
            {}, {"providers": []}, {"providers": "fixture"}, {"providers": ["fixture", "fixture"]},
            {"providers": ["fixture"], "extra": True}, {"providers": ["../x"]},
            {"providers": ["fixture"], "integration_preview": "yes"},
            {"providers": ["fixture"], "workspace": {"folder": "first-site", "workspace_type": "unknown"}},
            {"providers": ["fixture"], "workspace": {"folder": "first-site", "native_config": True}},
        ):
            with self.subTest(body=body):
                self.plan(body, 400)
        self.assertEqual(self.plan({"providers": ["missing-profile"]}, 400)["error"],
                         get_catalog("en")["error.onboarding_provider"])
        self.assertEqual(self.plan({"providers": ["fixture"], "routing_policy": "ANYTHING"}, 400)["error"],
                         get_catalog("en")["error.onboarding_policy"])
        for folder in ("../outside", "missing", ".hidden", "/etc"):
            self.plan({"providers": ["fixture"], "workspace": {"folder": folder}}, 400)

        good = {"providers": ["fixture"], "workspace": {"folder": "first-site"}}
        digest = self.plan(good)["digest"]
        for body in (
            {"plan": good, "digest": digest},
            {"plan": good, "digest": digest, "approved": False},
            {"plan": good, "digest": digest, "approved": True, "native_configs": True},
            {"plan": good, "digest": "z" * 64, "approved": True},
        ):
            with self.subTest(body=body):
                code, payload, _ = self.request("POST", COMPLETE, body)
                self.assertEqual(code, 400, payload)
        code, payload, _ = self.request("POST", COMPLETE, {"plan": good, "digest": "0" * 64, "approved": True})
        self.assertEqual((code, payload["error"]), (409, get_catalog("en")["error.onboarding_stale"]))

        denied = {"providers": ["fixture", "unverified"]}
        plan = self.plan(denied)
        self.assertEqual(plan["blockers"], [{"provider": "unverified", "reason": "billing_unverified"}])
        code, payload, _ = self.request("POST", COMPLETE, {"plan": denied, "digest": plan["digest"], "approved": True})
        self.assertEqual((code, payload["error"]), (409, get_catalog("en")["error.onboarding_blocked"]))

        # A policy that excludes the provider's billing class is an admission denial too.
        strict = {"providers": ["fixture"], "routing_policy": "LOCAL_ONLY"}
        self.assertEqual(self.plan(strict)["blockers"], [{"provider": "fixture", "reason": "routing_policy"}])

        # A paid session discovered on approval blocks the approved plan.
        plan = self.plan(good)
        with patch.object(self.adapter, "_billing", BillingEvidence("paid_api", "Console billing", "fixture")):
            code, payload, _ = self.request("POST", COMPLETE, {"plan": good, "digest": plan["digest"], "approved": True})
        self.assertEqual(code, 409, payload)
        self.assertEqual(self.snapshot(), before)

        # Settings that change after planning make the approval stale.
        self.verify("fixture")
        plan = self.plan(good)
        save_global_config(self.engine.paths, GlobalConfig(allowed_providers=["fixture"], routing_policy="AUTO"))
        code, payload, _ = self.request("POST", COMPLETE, {"plan": good, "digest": plan["digest"], "approved": True})
        self.assertEqual((code, payload["error"]), (409, get_catalog("en")["error.onboarding_stale"]))
        self.assertEqual(self.engine.store.list_projects(), [])

    def test_approved_plan_registers_first_workspace_once(self):
        self.verify("fixture")
        body = {"providers": ["fixture"], "routing_policy": "SUBSCRIPTION_ONLY",
                "workspace": {"folder": "first-site", "workspace_type": "research"}}
        plan = self.plan(body)
        code, payload, _ = self.request("POST", COMPLETE, {"plan": body, "digest": plan["digest"], "approved": True})
        self.assertEqual(code, 200, payload)
        result = payload["result"]
        self.assertEqual(result["native_provider_configs"], "unchanged")
        project = self.engine.store.get_project(result["workspace"]["project_id"])
        self.assertEqual(Path(project.canonical_path), (self.projects / "first-site").resolve())
        self.assertEqual(project.allowed_providers, ["fixture"])
        self.assertEqual(project.routing_policy, "SUBSCRIPTION_ONLY")
        self.assertEqual(project.workspace_type, WorkspaceType.RESEARCH)
        events = self.engine.store.list_events(event_type="onboarding.completed")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["project_id"], project.project_id)
        self.assertFalse(self.engine.paths.config_file.exists())
        code, payload, _ = self.request("POST", COMPLETE, {"plan": body, "digest": plan["digest"], "approved": True})
        self.assertEqual(code, 409, payload)
        status = self.request("GET", STATUS)[1]
        self.assertTrue(status["workspace_ready"])
        self.assertEqual(status["workspaces"][0]["id"], project.project_id)
        self.assertEqual(self.plan(body)["workspace"]["action"], "update")
        self.assertEqual(self.adapter.calls, [])

    def test_global_completion_updates_only_oksoko_settings(self):
        self.verify("fixture")
        body = {"providers": ["fixture"], "routing_policy": "AUTO"}
        plan = self.plan(body)
        self.assertEqual(plan["changes"]["target"], "global")
        code, payload, _ = self.request("POST", COMPLETE, {"plan": body, "digest": plan["digest"], "approved": True})
        self.assertEqual(code, 200, payload)
        saved = load_global_config(self.engine.paths)
        self.assertEqual((saved.allowed_providers, saved.routing_policy), (["fixture"], "AUTO"))
        self.assertEqual((self.engine.config.allowed_providers, self.engine.config.routing_policy), (["fixture"], "AUTO"))
        self.assertEqual(self.engine.store.list_projects(), [])

    def test_onboarding_requires_access_key_origin_and_methods(self):
        body = {"providers": ["fixture"]}
        for method, path, payload in (("GET", STATUS, None), ("POST", VERIFY, body),
                                      ("POST", PLAN, body), ("POST", COMPLETE, body)):
            with self.subTest(path=path):
                self.assertEqual(self.request(method, path, payload, auth=False)[0], 401)
                self.assertEqual(self.request(method, path, payload, auth="0" * 64)[0], 401)
                self.assertEqual(self.request(method, path, payload, client="192.0.2.1")[0], 403)
        self.assertEqual(self.request("POST", PLAN, body, origin="https://example.invalid")[0], 403)
        self.assertEqual(self.request("POST", PLAN, body, origin=False)[0], 403)
        self.assertEqual(self.request("GET", PLAN)[0], 405)
        self.assertEqual(self.request("GET", STATUS + "?x=1")[0], 400)
        code, payload, _ = self.request("POST", COMPLETE, {"plan": body, "digest": self.server.token, "approved": True})
        self.assertEqual(code, 400)
        self.assertNotIn(self.server.token, json.dumps(payload))

    def test_selected_pending_profile_can_be_verified_and_applied_after_restart(self):
        pending = FakeAdapter("pending")
        registry = AdapterRegistry([self.adapter, pending])
        config = GlobalConfig(allowed_providers=["fixture"], routing_policy="SUBSCRIPTION_ONLY")
        save_global_config(self.engine.paths, config)
        self.engine = OksokoEngine(paths=self.engine.paths, registry=registry)
        self.server = self.enterContext(PanelServer(self.engine))
        before = self.snapshot()
        body = {"providers": ["pending"]}
        with (patch.object(pending, "discover", wraps=pending.discover) as discovery,
              patch.object(self.adapter, "discover", side_effect=AssertionError("unselected provider")),
              patch.object(pending, "probe_quota", side_effect=AssertionError("quota probe"))):
            self.assertEqual(self.request("GET", STATUS)[0], 200)
            self.assertEqual(self.plan(body)["blockers"], [{"provider": "pending", "reason": "billing_unverified"}])
            discovery.assert_not_called()
            self.assertEqual(self.verify("pending"), [{
                "name": "pending", "agent": "fake-pending", "installed": True, "authenticated": True,
                "admitted": True, "routing_allowed": False, "reason": None, "next_action": "allow_routing",
                "message": translate("en", "signin.not_allowed"),
            }])
            discovery.assert_called_once_with()
            plan = self.plan(body)
            self.assertEqual(plan["blockers"], [])
            discovery.assert_called_once_with()
            self.assertEqual(self.snapshot(), before)
            self.assertEqual(self.engine._billing_observations, {})
            code, payload, _ = self.request("POST", COMPLETE, {"plan": body, "digest": plan["digest"], "approved": True})
            self.assertEqual(code, 200, payload)
            self.assertEqual(discovery.call_count, 2)
        self.assertEqual(load_global_config(self.engine.paths).allowed_providers, ["pending"])
        self.assertEqual(load_global_config(self.engine.paths).billing_acks, {})
        self.assertEqual(pending.calls, [])

    def test_verification_rejects_paid_unknown_disabled_and_invalid_requests(self):
        paid = FakeAdapter("paid", billing=BillingEvidence("paid_api", "Paid", "fixture"))
        self.engine.registry.register(paid)
        self.engine.registry.disable("fixture")
        before = self.snapshot()
        with patch.object(paid, "discover", wraps=paid.discover) as discovery:
            for body in ({}, {"providers": ["paid", "paid"]}, {"providers": ["paid", "missing"]},
                         {"providers": ["paid", "../bad"]}, {"providers": ["paid"], "ack": True}):
                self.assertEqual(self.request("POST", VERIFY, body)[0], 400)
            self.assertEqual(self.request("POST", VERIFY, {"providers": ["paid"]}, origin=False)[0], 403)
            self.assertEqual(self.request("GET", VERIFY)[0], 405)
            discovery.assert_not_called()
            with patch.object(self.adapter, "discover") as disabled:
                results = self.verify("paid", "unverified", "fixture")
                disabled.assert_not_called()
            self.assertEqual([item["reason"] for item in results], ["paid_session", "billing_unverified", "disabled"])
            discovery.assert_called_once_with()
        self.assertEqual(len(self.plan({"providers": ["paid", "unverified", "fixture"]})["blockers"]), 3)
        self.assertEqual(self.snapshot(), before)

    def test_cli_verification_refreshes_only_the_selected_pending_profile(self):
        before = self.snapshot()
        with (redirect_stdout(io.StringIO()) as output,
              patch.object(self.engine, "discover_onboarding_billing",
                           wraps=self.engine.discover_onboarding_billing) as discover):
            code = cli_main(["--json", "setup", "verify", "unverified",
                             "--request-id", "cli.fixture"], engine=self.engine)
        self.assertEqual(code, 1)
        discover.assert_called_once_with("unverified")
        report = json.loads(output.getvalue())
        self.assertEqual(report["request_id"], "cli.fixture")
        self.assertEqual(report["stage"], "admission")
        self.assertEqual(report["status"], "refused")
        self.assertGreaterEqual(report["elapsed_ms"], 0)
        self.assertEqual(report["providers"], [
            {"name": "unverified", "agent": "fake-unverified", "installed": True, "authenticated": True,
             "admitted": False, "routing_allowed": False, "reason": "billing_unverified"},
        ])
        self.assertEqual(self.snapshot(), before)

    def test_verification_reports_consistent_admission_with_and_without_request_id(self):
        body = {"providers": ["fixture", "unverified"]}
        before = self.snapshot()
        with (patch.object(self.engine, "discover_onboarding_billing",
                           wraps=self.engine.discover_onboarding_billing) as discover,
              patch("oksoko.onboarding.time.monotonic", return_value=42)):
            for invalid_id in (None, 7, "", " preflight", "preflight\n", "réf", "../ref", "a" * 129,
                               self.server.token):
                code, payload, _ = self.request("POST", VERIFY, {**body, "request_id": invalid_id})
                self.assertEqual((code, payload), (400, {"error": get_catalog("en")["error.onboarding_request"]}))
            discover.assert_not_called()

            results = {"providers": [
                {"name": "fixture", "agent": "fake-fixture", "installed": True, "authenticated": True,
                 "admitted": True, "routing_allowed": False, "reason": None, "next_action": "allow_routing",
                 "message": translate("en", "signin.not_allowed")},
                {"name": "unverified", "agent": "fake-unverified", "installed": True, "authenticated": True,
                 "admitted": False, "routing_allowed": False, "reason": "billing_unverified",
                 "next_action": "confirm_billing", "message": translate("en", "signin.billing_unverified")},
            ]}
            code, payload, _ = self.request("POST", VERIFY, body)
            self.assertEqual((code, payload), (200, results))
            plan = self.plan(body)

            correlated = {**body, "request_id": "Panel:verify-01_test.v1"}
            code, payload, _ = self.request("POST", VERIFY, correlated)
            self.assertEqual((code, payload), (200, {
                **results, "request_id": correlated["request_id"], "stage": "admission",
                "status": "refused", "elapsed_ms": 0,
            }))
            self.assertEqual(self.plan(body), plan)
            self.plan(correlated, 400)
            code, payload, _ = self.request("POST", VERIFY, {"providers": ["fixture"], "request_id": "ok"})
            self.assertEqual((code, payload), (200, {
                "providers": results["providers"][:1], "request_id": "ok", "stage": "admission",
                "status": "verified", "elapsed_ms": 0,
            }))
        self.assertEqual([call.args for call in discover.call_args_list],
                         [(name,) for name in [*body["providers"] * 2, "fixture"]])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.adapter.calls, [])

    def test_verification_deadline_is_shared_across_profiles(self):
        self.engine.registry.register(FakeAdapter("third"))
        names = ["fixture", "unverified", "third"]
        clock = 42.0
        discover = self.engine.discover_onboarding_billing

        def probe(name):
            nonlocal clock
            clock += 0.75
            return discover(name)

        with (patch("oksoko.onboarding.VERIFICATION_TIMEOUT", 1),
              patch("oksoko.onboarding.time.monotonic", side_effect=lambda: clock),
              patch.object(self.engine, "discover_onboarding_billing", side_effect=probe) as discovery):
            code, payload, _ = self.request("POST", VERIFY, {"providers": names, "request_id": "batch"})
        self.assertEqual((code, payload), (200, {
            "request_id": "batch", "status": "timed_out", "stage": "discovery", "elapsed_ms": 1500,
            "providers": [verification_timeout(name) for name in names],
        }))
        self.assertEqual([call.args for call in discovery.call_args_list], [(name,) for name in names[:2]])
        self.assertEqual(self.server.onboarding._verified, {})

    def test_slow_probe_and_contended_retry_return_before_probe_finishes(self):
        self.verify("fixture")
        self.engine.registry.register(FakeAdapter("pending"))
        service = self.server.onboarding
        trusted = service._verified
        entered = threading.Event()
        release = threading.Event()
        discover = self.engine.discover_onboarding_billing

        def probe(name):
            if name == "pending":
                entered.set()
                release.wait(5)
            return discover(name)

        names = ["fixture", "pending"]
        results = [verification_timeout(name) for name in names]
        before = self.snapshot()
        with (patch("oksoko.onboarding.VERIFICATION_TIMEOUT", 0.25),
              patch.object(self.engine, "discover_onboarding_billing", side_effect=probe) as discovery):
            started = time.monotonic()
            try:
                for request_id, stage in (("slow", "discovery"), ("retry", "waiting")):
                    code, payload, headers = self.request("POST", VERIFY, {"providers": names, "request_id": request_id})
                    self.assertTrue(entered.is_set())
                    elapsed_ms = payload.pop("elapsed_ms")
                    self.assertIs(type(elapsed_ms), int)
                    self.assertGreaterEqual(elapsed_ms, 200)
                    self.assertLess(elapsed_ms, 2000)
                    self.assertEqual((code, payload), (200, {
                        "request_id": request_id, "status": "timed_out", "stage": stage, "providers": results,
                    }))
                    self.assertEqual(headers["Cache-Control"], "no-store")
                code, payload, _ = self.request("POST", VERIFY, {"providers": names})
                self.assertEqual((code, payload), (200, {"providers": results}))
                self.assertLess(time.monotonic() - started, 4)
                self.assertIs(service._verified, trusted)
            finally:
                release.set()
                self.assertTrue(service._verification_lock.acquire(timeout=5))
                service._verification_lock.release()
        self.assertEqual([call.args for call in discovery.call_args_list], [(name,) for name in names])
        self.assertIs(service._verified, trusted)
        self.assertEqual(self.plan({"providers": names})["blockers"], [
            {"provider": "pending", "reason": "billing_unverified"},
        ])
        self.assertEqual(self.engine._billing_observations, {})
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(self.verify("pending")[0]["admitted"])

    def test_admission_finishing_after_deadline_cannot_publish_evidence(self):
        body = {"providers": ["fixture"], "request_id": "eligibility"}
        clock = 42.0
        service = self.server.onboarding
        reason = service._verification_reason

        def late_reason(*args):
            nonlocal clock
            result = reason(*args)
            clock += 1.0
            return result

        with (patch("oksoko.onboarding.VERIFICATION_TIMEOUT", 1),
              patch("oksoko.onboarding.time.monotonic", side_effect=lambda: clock),
              patch.object(service, "_verification_reason", side_effect=late_reason)):
            code, payload, _ = self.request("POST", VERIFY, body)
        self.assertEqual((code, payload), (200, {
            "request_id": body["request_id"], "status": "timed_out", "stage": "admission", "elapsed_ms": 1000,
            "providers": [verification_timeout("fixture")],
        }))
        self.assertEqual(service._verified, {})

    def test_existing_profile_acknowledgement_is_used_and_revocation_blocks_plan(self):
        provider = FakeAdapter("pending", billing=BillingEvidence(
            summary="Profile acknowledgement required", account_evidence="fixture-profile", profile_only=True,
        ))
        registry = self.engine.registry
        registry.register(provider)
        evidence = registry.billing_evidence(provider.name, provider.discover())
        binding = evidence.binding(registry.get_profile(provider.name))
        self.assertIsNotNone(binding)
        config = load_global_config(self.engine.paths)
        config.billing_acks[provider.name] = {"binding": binding, "confirmed_at": utc_now_iso()}
        save_global_config(self.engine.paths, config)

        self.assertTrue(self.verify(provider.name)[0]["admitted"])
        plan = self.plan({"providers": [provider.name]})
        self.assertEqual(plan["blockers"], [])
        config.billing_acks.clear()
        save_global_config(self.engine.paths, config)
        self.assertEqual(self.plan(plan["request"])["blockers"], [
            {"provider": provider.name, "reason": "billing_unverified"},
        ])
        code, _, _ = self.request("POST", COMPLETE, {
            "plan": plan["request"], "digest": plan["digest"], "approved": True,
        })
        self.assertEqual(code, 409)
        self.assertEqual(provider.calls, [])

    def test_expired_verification_and_changed_account_block_approval(self):
        body = {"providers": ["fixture"]}
        account = BillingEvidence("subscription", "Fixture", "fixture", account="first", account_evidence="identity")
        with patch.object(self.adapter, "_billing", account), patch("oksoko.onboarding.time.monotonic", return_value=0):
            self.verify("fixture")
            plan = self.plan(body)
        approval = {"plan": body, "digest": plan["digest"], "approved": True}
        with (patch("oksoko.onboarding.time.monotonic", return_value=VERIFICATION_TTL + 1),
              patch.object(self.adapter, "discover") as discovery):
            self.assertEqual(self.plan(body)["blockers"][0]["reason"], "verification_stale")
            self.assertEqual(self.request("POST", COMPLETE, approval)[0], 409)
            discovery.assert_not_called()
        with (patch("oksoko.onboarding.time.monotonic", return_value=1),
              patch.object(self.adapter, "_billing", BillingEvidence("subscription", "Fixture", "fixture",
                                                                    account="second", account_evidence="identity"))):
            self.assertEqual(self.request("POST", COMPLETE, approval)[0], 409)
            self.assertEqual(self.plan(body)["blockers"][0]["reason"], "billing_unverified")
        self.assertFalse(self.engine.paths.config_file.exists())

    def test_native_context_drift_and_metadata_failure_discard_verification(self):
        native = CodexAdapter()
        context = SimpleNamespace(account_context="test-account", verify=lambda: None)
        self.engine.registry.register(native)
        body = {"providers": [native.name]}
        with (patch.object(native, "native_context", return_value=context) as capture,
              patch.object(native, "discover_native", return_value=self.adapter.discover()) as discovery):
            self.assertTrue(self.verify(native.name)[0]["admitted"])
            capture.assert_called_once_with(Path("/"), expected_state_roots=self.engine._expected_state_roots())
            discovery.assert_called_once_with(context)
            with patch.object(context, "verify", side_effect=ProviderContextError("settings changed")):
                self.assertEqual(self.plan(body)["blockers"][0]["reason"], "verification_stale")
            discovery.assert_called_once_with(context)
            discovery.side_effect = RuntimeError("metadata unavailable")
            self.assertEqual(self.verify(native.name)[0]["reason"], "verification_failed")
            self.assertEqual(self.plan(body)["blockers"][0]["reason"], "verification_failed")


class RemoteOriginTests(PanelHarness):
    remote_origin = REMOTE

    def test_validation_accepts_only_exact_private_https_origins(self):
        for value, expected in (
            (REMOTE, (REMOTE, REMOTE.removeprefix("https://"))),
            ("https://panel.home.arpa:8443", ("https://panel.home.arpa:8443", "panel.home.arpa:8443")),
            ("https://nas.lan:443", ("https://nas.lan", "nas.lan")),
            ("https://10.0.0.5:8443", ("https://10.0.0.5:8443", "10.0.0.5:8443")),
            ("https://100.101.102.103", ("https://100.101.102.103", "100.101.102.103")),
            ("https://192.168.1.20", ("https://192.168.1.20", "192.168.1.20")),
            ("https://[fd7a:115c:a1e0::1]", ("https://[fd7a:115c:a1e0::1]", "[fd7a:115c:a1e0::1]")),
        ):
            with self.subTest(value=value):
                self.assertEqual(validate_remote_origin(value), expected)
        for value in (
            "http://oksoko-box.tail12345.ts.net", "*", "https://*", "https://*.ts.net", "https://example.com",
            "https://8.8.8.8", "https://127.0.0.1", "https://[::1]", "https://0.0.0.0", "https://169.254.1.1",
            REMOTE + "/", REMOTE + "/panel", REMOTE + "?x=1", REMOTE + "#x", "https://user@" + REMOTE[8:],
            "https://OKSOKO-box.tail12345.ts.net", REMOTE + ":0", REMOTE + ":99999", REMOTE + ":08443",
            "https://ts.net", "https://localhost", "https://box", "https://-bad.ts.net", "https://a..ts.net",
            "https://[zz::1]", " " + REMOTE, REMOTE + "\n", "", None, 42, "HTTPS://" + REMOTE[8:],
        ):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    validate_remote_origin(value)
        with self.assertRaises(ValueError):
            PanelServer(self.engine, remote_origin="http://nas.lan")

    def test_remote_origin_keeps_loopback_bind_bearer_host_and_csp(self):
        self.assertEqual(self.binds, [(LOOPBACK, 0)])
        self.assertEqual(self.server.origin, f"http://{LOOPBACK}:3100")
        self.assertEqual(self.server.remote_origin, REMOTE)
        remote_host = REMOTE.removeprefix("https://")
        code, payload, headers = self.request("GET", STATUS, host=remote_host)
        self.assertEqual(code, 200, payload)
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertIn("connect-src 'self'", headers["Content-Security-Policy"])
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        self.assertEqual(self.request("GET", "/", host=remote_host, auth=False)[0], 200)
        body = {"providers": ["fixture"]}
        self.assertEqual(self.request("POST", PLAN, body, host=remote_host, origin=REMOTE)[0], 200)
        self.assertEqual(self.request("POST", PLAN, body, origin=REMOTE)[0], 200)
        self.assertEqual(self.request("GET", STATUS, host=remote_host, auth=False)[0], 401)
        self.assertEqual(self.request("POST", PLAN, body, host=remote_host, origin=REMOTE, auth="0" * 64)[0], 401)
        # The gateway must run on this host: other clients and names stay rejected.
        self.assertEqual(self.request("GET", STATUS, host=remote_host, client="100.101.102.103")[0], 403)
        for host in ("evil.ts.net", remote_host + ":8443", "localhost:3100", remote_host.upper()):
            with self.subTest(host=host):
                self.assertEqual(self.request("GET", STATUS, host=host)[0], 403)
        for origin in ("http://" + remote_host, REMOTE + ":443", "https://evil.ts.net", "null", "*"):
            with self.subTest(origin=origin):
                self.assertEqual(self.request("POST", PLAN, body, host=remote_host, origin=origin)[0], 403)

    def test_cli_exposes_opt_in_flag_without_changing_default(self):
        parser = build_parser()
        self.assertIsNone(parser.parse_args(["web"]).remote_origin)
        self.assertEqual(parser.parse_args(["web", "--remote-origin", REMOTE]).remote_origin, REMOTE)


class DefaultOriginTests(PanelHarness):
    def test_remote_host_is_rejected_unless_opted_in(self):
        self.assertIsNone(self.server.remote_origin)
        self.assertEqual(self.request("GET", STATUS, host=REMOTE.removeprefix("https://"))[0], 403)
        self.assertEqual(self.request("POST", PLAN, {"providers": ["fixture"]}, origin=REMOTE)[0], 403)


class CatalogParityTests(PanelHarness):
    def test_turkish_and_english_catalogs_cover_onboarding(self):
        tr, en = get_catalog("tr"), get_catalog("en")
        self.assertTrue(check_catalogs())
        self.assertEqual(tr.keys(), en.keys())
        onboarding = {key for key in tr if key.startswith(("onboarding.", "error.onboarding_"))}
        self.assertGreater(len(onboarding), 20)
        source = (ROOT / "src" / "oksoko" / "onboarding.py").read_text(encoding="utf-8")
        used = set(re.findall(r'"((?:error\.onboarding_|onboarding\.signin_)[a-z_]+)"', source))
        self.assertTrue(used)
        self.assertLessEqual(used, onboarding)
        for reason in ("unknown_profile", "disabled", "discovery_only", "paid_session", "billing_unverified",
                       "routing_policy", "protected_source"):
            self.assertIn("onboarding.reason." + reason, tr)
        self.assertIn("onboarding.completed", EVENT_CATALOG)

    def test_served_first_run_dialog_uses_localized_setup_steps(self):
        app = self.browser_script("/app/js/app.js")
        self.assertIn('from "./components/setup-modal.js"', app)
        self.assertIn('get("/api/setup/status")', app)
        self.assertIn("showSetup({refresh, toast}, setup)", app)
        dialog = self.browser_script("/app/js/components/setup-modal.js")
        self.assertIn('showDialog(t("setup"), content)', dialog)
        self.assertIn("t(steps[step])", dialog)
        catalog = self.browser_script("/app/js/i18n.js")
        for key in ("setup", "setupSystem", "setupProviders", "setupWorkspace", "setupOptionalProviders"):
            with self.subTest(key=key):
                self.assertIn(f'"{key}"', dialog)
                self.assertRegex(catalog, rf'(?m)^  {key}: \["[^"]+", "[^"]+"\]')


class MacCheckScriptTests(unittest.TestCase):
    script = ROOT / "scripts" / "mac_live_check.sh"

    def run_script(self, *args):
        with tempfile.TemporaryDirectory() as home:
            env = {"HOME": home, "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                   "OKSOKO_MAC_REPORT": str(Path(home) / "report.txt")}
            result = subprocess.run(["bash", str(self.script), *args], env=env, capture_output=True,
                                    text=True, timeout=30, check=False)
            self.assertFalse((Path(home) / "report.txt").exists())
            return result

    def test_script_has_no_stale_pins_and_takes_a_local_artifact(self):
        text = self.script.read_text(encoding="utf-8")
        for stale in ("release/0.1", "BUNDLE_SHA=", "BASE_COMMIT=", "git clone", "pip install -q build"):
            self.assertNotIn(stale, text)
        self.assertIn("--no-index --no-deps", text)
        self.assertIn("--remote-origin", text)
        self.assertEqual(subprocess.run(["bash", "-n", str(self.script)], check=False).returncode, 0)

    def test_invalid_arguments_fail_before_any_work(self):
        with tempfile.TemporaryDirectory() as folder:
            not_wheel = Path(folder) / "artifact.tar.gz"
            not_wheel.write_bytes(b"x")
            wheel = Path(folder) / "oksoko-0-py3-none-any.whl"
            wheel.write_bytes(b"x")
            for args in ((), ("https://example.invalid/oksoko.whl",), (str(Path(folder) / "missing.whl"),),
                         (str(not_wheel),), (folder,), ("--sha256", "XYZ", str(wheel)), ("a", "b")):
                with self.subTest(args=args):
                    self.assertEqual(self.run_script(*args).returncode, 2)


if __name__ == "__main__":
    unittest.main()
