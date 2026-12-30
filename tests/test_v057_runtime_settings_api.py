"""Live loopback tests for runtime settings API, agent toggle API, and Claude statusLine 30m TTL."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from oksoko import claude_statusline
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.config import load_global_config, resolve_paths, save_global_config
from oksoko.core import PolicyViolationError
from oksoko.models import Availability
from oksoko.web import PanelServer

if __package__:
    from .test_v057_auth_flow_and_api import LocalStateCase
else:
    from test_v057_auth_flow_and_api import LocalStateCase


RUNTIME_API = "/api/settings/runtime"
AGENTS_STATUS = "/api/agents/status"
EXPECTED_RUNTIME_KEYS = {
    "auto_failover",
    "auto_resume_default",
    "cross_account_failover",
    "route_named_accounts",
    "hard_quota_threshold_pct",
    "disabled_adapters",
    "quota_reserves",
    "default_timeout_seconds",
    "max_parallel_workers",
    "max_parallel_workers_per_pool",
    "max_retries",
    "agy_model",
    "proactive_warn_pct",
    "proactive_handover_pct",
    "routing_policy",
}
SENSITIVE_KEYS = {
    "allow_paid_api_fallback",
    "billing_acks",
    "auth_profiles",
    "adapter_configs",
    "registered_plugins",
    "sensitive_excludes",
}


class RuntimeSettingsAndToggleApiTests(LocalStateCase):
    def setUp(self) -> None:
        super().setUp()
        self.paths = self.engine.paths
        self.server = self.run_server(PanelServer)

    def request(self, method, path, expected=200, *, body=None, raw=None, bearer=True, headers=None):
        outgoing = {}
        if bearer:
            outgoing["Authorization"] = f"Bearer {self.server.token}"
        if method in {"POST", "DELETE"}:
            outgoing["Origin"] = self.server.origin
        if body is not None or raw is not None:
            outgoing["Content-Type"] = "application/json"
        outgoing.update(headers or {})
        with closing(self.connection(*self.server.server_address, timeout=5)) as connection:
            connection.request(method, path, raw if body is None else json.dumps(body), outgoing)
            response = connection.getresponse()
            content = response.read()
            self.assertNotIn(self.server.token.encode(), content)
            self.assertEqual(response.status, expected, content)
            if response.headers["Content-Type"].startswith("application/json"):
                content = json.loads(content)
            return content, response.headers

    def test_get_runtime_settings_returns_exact_fields_and_omits_sensitive_fields(self) -> None:
        self.engine.config.billing_acks["fixture"] = {
            "binding": "fixture-binding",
            "confirmed_at": "2026-12-07T00:00:00+00:00",
        }
        self.engine.config.auth_profiles["claude-2"] = {
            "provider": "claude",
            "config_root": str(self.root / "secret-profile-root"),
            "label": "Work",
        }
        payload, _ = self.request("GET", RUNTIME_API)
        self.assertEqual(set(payload), EXPECTED_RUNTIME_KEYS)
        for forbidden in SENSITIVE_KEYS:
            self.assertNotIn(forbidden, payload)
        self.assertNotIn("secret-profile-root", json.dumps(payload))
        self.assertIs(payload["auto_failover"], True)
        self.assertIs(payload["auto_resume_default"], False)
        self.assertIsNone(payload["hard_quota_threshold_pct"])
        self.assertEqual(payload["default_timeout_seconds"], 600)
        self.assertEqual(payload["max_parallel_workers"], 2)
        self.assertEqual(payload["max_parallel_workers_per_pool"], 1)
        self.assertEqual(payload["max_retries"], 2)
        self.assertEqual(payload["agy_model"], "default")
        self.assertEqual(payload["routing_policy"], "SMART_ROUTING")

    def test_post_runtime_settings_persists_valid_updates_and_updates_memory(self) -> None:
        update = {
            "auto_failover": False,
            "auto_resume_default": True,
            "cross_account_failover": True,
            "route_named_accounts": True,
            "hard_quota_threshold_pct": 12.5,
            "disabled_adapters": ["fixture"],
            "quota_reserves": {"claude": 15, "codex-work": 25.5},
            "default_timeout_seconds": 900,
            "max_parallel_workers": 6,
            "max_parallel_workers_per_pool": 3,
            "max_retries": 4,
            "agy_model": "gemini-2.5-pro",
            "proactive_warn_pct": 30,
            "proactive_handover_pct": 8.5,
            "routing_policy": "SMART_ROUTING",
        }
        refreshed, _ = self.request("POST", RUNTIME_API, body=update)
        self.assertEqual(set(refreshed), EXPECTED_RUNTIME_KEYS)
        self.assertIs(refreshed["auto_failover"], False)
        self.assertIs(refreshed["auto_resume_default"], True)
        self.assertIs(refreshed["cross_account_failover"], True)
        self.assertIs(refreshed["route_named_accounts"], True)
        self.assertEqual(refreshed["hard_quota_threshold_pct"], 12.5)
        self.assertEqual(refreshed["disabled_adapters"], ["fixture"])
        self.assertEqual(refreshed["quota_reserves"], {"claude": 15.0, "codex-work": 25.5})
        self.assertEqual(refreshed["default_timeout_seconds"], 900)
        self.assertEqual(refreshed["max_parallel_workers"], 6)
        self.assertEqual(refreshed["max_parallel_workers_per_pool"], 3)
        self.assertEqual(refreshed["max_retries"], 4)
        self.assertEqual(refreshed["agy_model"], "gemini-2.5-pro")
        self.assertEqual(refreshed["proactive_warn_pct"], 30.0)
        self.assertEqual(refreshed["proactive_handover_pct"], 8.5)
        self.assertEqual(refreshed["routing_policy"], "SMART_ROUTING")

        # Persisted on disk and synced into engine.config and engine.router.config
        persisted = load_global_config(self.paths)
        self.assertIs(persisted.auto_failover, False)
        self.assertEqual(persisted.hard_quota_threshold_pct, 12.5)
        self.assertEqual(persisted.quota_reserves, {"claude": 15.0, "codex-work": 25.5})
        self.assertEqual(persisted.default_timeout_seconds, 900)
        self.assertEqual(persisted.max_parallel_workers, 6)
        self.assertEqual(persisted.max_parallel_workers_per_pool, 3)
        self.assertEqual(persisted.agy_model, "gemini-2.5-pro")
        self.assertEqual(self.engine.config.agy_model, "gemini-2.5-pro")
        self.assertEqual(self.engine.router.config.hard_quota_threshold_pct, 12.5)
        self.assertFalse(self.engine.registry.is_enabled("fixture"))

        # Clearing hard_quota_threshold_pct back to null and re-enabling fixture
        cleared, _ = self.request(
            "POST", RUNTIME_API, body={"hard_quota_threshold_pct": None, "disabled_adapters": []},
        )
        self.assertIsNone(cleared["hard_quota_threshold_pct"])
        self.assertEqual(cleared["disabled_adapters"], [])
        self.assertTrue(self.engine.registry.is_enabled("fixture"))

    def test_post_runtime_settings_rejects_unknown_keys_and_invalid_values(self) -> None:
        invalid_payloads = [
            {},
            {"unknown_key": True},
            {"allow_paid_api_fallback": True},
            {"auto_failover": 1},
            {"auto_failover": "true"},
            {"auto_resume_default": None},
            {"hard_quota_threshold_pct": True},
            {"hard_quota_threshold_pct": -0.1},
            {"hard_quota_threshold_pct": 100.1},
            {"default_timeout_seconds": 59},
            {"default_timeout_seconds": 3601},
            {"default_timeout_seconds": True},
            {"default_timeout_seconds": 120.5},
            {"max_parallel_workers": 0},
            {"max_parallel_workers": 9},
            {"max_parallel_workers_per_pool": 0},
            {"max_parallel_workers_per_pool": 5},
            {"max_parallel_workers": 2, "max_parallel_workers_per_pool": 3},
            {"max_parallel_workers_per_pool": 3},  # exceeds current default max_parallel_workers=2
            {"max_retries": -1},
            {"max_retries": 6},
            {"agy_model": ""},
            {"agy_model": "   "},
            {"agy_model": "a" * 129},
            {"agy_model": "gemini\n2.5"},
            {"agy_model": "gemini\x00"},
            {"agy_model": "--flag"},
            {"proactive_warn_pct": -1},
            {"proactive_warn_pct": 101},
            {"proactive_handover_pct": False},
            {"quota_reserves": "not-a-dict"},
            {"quota_reserves": {"": 10}},
            {"quota_reserves": {"bad name": 10}},
            {"quota_reserves": {"claude": -1}},
            {"quota_reserves": {"claude": 101}},
            {"quota_reserves": {"claude": True}},
            {"disabled_adapters": "claude"},
            {"disabled_adapters": [""]},
            {"disabled_adapters": ["bad/name"]},
            {"routing_policy": "NON_EXISTENT"},
            {"routing_policy": 123},
        ]
        for body in invalid_payloads:
            with self.subTest(body=body):
                self.request("POST", RUNTIME_API, 400, body=body)

        for raw in (
            '{"hard_quota_threshold_pct": NaN}',
            '{"proactive_warn_pct": Infinity}',
            '{"auto_failover": true, "auto_failover": false}',
            '[]',
        ):
            with self.subTest(raw=raw):
                self.request("POST", RUNTIME_API, 400, raw=raw)

        self.request("GET", RUNTIME_API + "?extra=1", 400)
        self.request("DELETE", RUNTIME_API, 405)

    def test_runtime_settings_auth_csrf_read_only_and_control_context(self) -> None:
        session, headers = self.request("POST", "/api/auth/session", body={})
        cookie = {"Cookie": headers["Set-Cookie"].split(";", 1)[0]}
        csrf = {**cookie, "X-Oksoko-CSRF": session["csrf_token"]}

        # GET auth / origin / host / read-only
        self.request("GET", RUNTIME_API, 401, bearer=False)
        self.request("GET", RUNTIME_API, 403, headers={"Origin": "https://foreign.invalid"})
        self.request("GET", RUNTIME_API, 403, headers={"Host": "foreign.invalid"})
        with patch.object(self.engine.store, "_read_only", True):
            self.request("GET", RUNTIME_API, 200, bearer=False, headers=cookie)

        # POST auth / CSRF / origin / host / read-only / control context
        body = {"auto_failover": False}
        self.request("POST", RUNTIME_API, 401, body=body, bearer=False)
        self.request("POST", RUNTIME_API, 403, body=body, bearer=False, headers=cookie)
        self.request("POST", RUNTIME_API, 403, body=body, headers={"Origin": "https://foreign.invalid"})
        self.request("POST", RUNTIME_API, 403, body=body, headers={"Host": "foreign.invalid"})
        with patch.object(self.engine.store, "_read_only", True):
            self.request("POST", RUNTIME_API, 403, body=body, bearer=False, headers=csrf)
        with patch.object(self.engine, "require_control_context", side_effect=PolicyViolationError):
            self.request("POST", RUNTIME_API, 403, body=body)

        # Valid session cookie + CSRF succeeds
        refreshed, _ = self.request("POST", RUNTIME_API, 200, body=body, bearer=False, headers=csrf)
        self.assertIs(refreshed["auto_failover"], False)

    def test_agent_toggle_updates_disabled_adapters_and_reflects_in_status(self) -> None:
        status_before, _ = self.request("GET", AGENTS_STATUS)
        by_id = {agent["id"]: agent for agent in status_before["agents"]}
        self.assertIn("claude", by_id)
        for agent in status_before["agents"]:
            self.assertIn("enabled", agent)
        self.assertIs(by_id["claude"]["enabled"], True)

        # Pause/disable claude and verify in GET /api/agents/status
        toggled, _ = self.request("POST", "/api/agents/claude/toggle", body={"enabled": False})
        self.assertEqual(toggled, {"profile": "claude", "enabled": False})
        self.assertIn("claude", self.engine.config.disabled_adapters)
        self.assertIn("claude", load_global_config(self.paths).disabled_adapters)

        status_paused, _ = self.request("GET", AGENTS_STATUS)
        by_id_paused = {agent["id"]: agent for agent in status_paused["agents"]}
        self.assertIs(by_id_paused["claude"]["enabled"], False)

        # Re-enable claude and verify in GET /api/agents/status
        toggled_back, _ = self.request("POST", "/api/agents/claude/toggle", body={"enabled": True})
        self.assertEqual(toggled_back, {"profile": "claude", "enabled": True})
        self.assertNotIn("claude", self.engine.config.disabled_adapters)
        self.assertNotIn("claude", load_global_config(self.paths).disabled_adapters)

        status_resumed, _ = self.request("GET", AGENTS_STATUS)
        by_id_resumed = {agent["id"]: agent for agent in status_resumed["agents"]}
        self.assertIs(by_id_resumed["claude"]["enabled"], True)

        # Also verify registered adapter in engine.registry flips enabled state
        self.request("POST", "/api/agents/fixture/toggle", body={"enabled": False})
        self.assertFalse(self.engine.registry.is_enabled("fixture"))
        self.request("POST", "/api/agents/fixture/toggle", body={"enabled": True})
        self.assertTrue(self.engine.registry.is_enabled("fixture"))

    def test_agent_toggle_validation_auth_and_read_only_guards(self) -> None:
        session, headers = self.request("POST", "/api/auth/session", body={})
        cookie = {"Cookie": headers["Set-Cookie"].split(";", 1)[0]}
        csrf = {**cookie, "X-Oksoko-CSRF": session["csrf_token"]}
        path = "/api/agents/fixture/toggle"

        self.request("POST", "/api/agents/nonexistent-profile/toggle", 404, body={"enabled": False})
        self.request("POST", "/api/agents/bad!profile/toggle", 400, body={"enabled": False})
        self.request("GET", path, 405)
        for bad_body in ({}, {"enabled": 1}, {"enabled": "false"}, {"enabled": False, "extra": True}):
            with self.subTest(bad_body=bad_body):
                self.request("POST", path, 400, body=bad_body)

        self.request("POST", path, 401, body={"enabled": False}, bearer=False)
        self.request("POST", path, 403, body={"enabled": False}, bearer=False, headers=cookie)
        self.request("POST", path, 403, body={"enabled": False}, headers={"Origin": "https://foreign.invalid"})
        self.request("POST", path, 403, body={"enabled": False}, headers={"Host": "foreign.invalid"})
        with patch.object(self.engine.store, "_read_only", True):
            self.request("POST", path, 403, body={"enabled": False}, bearer=False, headers=csrf)
        with patch.object(self.engine, "require_control_context", side_effect=PolicyViolationError):
            self.request("POST", path, 403, body={"enabled": False})


class ClaudeStatuslineDefaultTtlTests(unittest.TestCase):
    def test_default_ttl_is_1800s_fresh_at_10m_and_stale_at_31m(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
        env = {k: v for k, v in os.environ.items() if k != "OKSOKO_CLAUDE_STATUSLINE_TTL_SECONDS"}
        env["OKSOKO_HOME"] = str(root / "oksoko")
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.enterContext(patch.object(claude_statusline, "shared_default_claude_statusline_state", return_value=None))

        paths = resolve_paths()
        profile = ClaudeAdapter().default_profile()
        payload = json.dumps({
            "version": "2.1.232",
            "rate_limits": {
                "five_hour": {"used_percentage": 20, "resets_at": int((now + timedelta(hours=2)).timestamp())},
                "seven_day": {"used_percentage": 35, "resets_at": int((now + timedelta(days=2)).timestamp())},
            },
        }).encode("utf-8")

        # 10 minutes old -> fresh (600s <= 1800s)
        ten_min_ago = (now - timedelta(minutes=10)).isoformat()
        with patch.object(claude_statusline, "utc_now_iso", return_value=ten_min_ago):
            self.assertEqual(
                claude_statusline.write_statusline("default", False, io.BytesIO(payload), io.BytesIO()),
                0,
            )
        fresh = claude_statusline.read_quota(paths.state_dir, profile, now=now)
        self.assertEqual(fresh.source, "claude_statusline")
        self.assertEqual(fresh.availability, Availability.AVAILABLE)
        self.assertEqual(fresh.ttl_seconds, 1200)
        self.assertTrue(fresh.is_fresh(now))

        # 31 minutes old -> stale (1860s > 1800s)
        thirty_one_min_ago = (now - timedelta(minutes=31)).isoformat()
        with patch.object(claude_statusline, "utc_now_iso", return_value=thirty_one_min_ago):
            self.assertEqual(
                claude_statusline.write_statusline("default", False, io.BytesIO(payload), io.BytesIO()),
                0,
            )
        stale = claude_statusline.read_quota(paths.state_dir, profile, now=now)
        self.assertEqual(stale.source, "claude_statusline:stale")
        self.assertEqual(stale.availability, Availability.UNKNOWN)
        self.assertEqual(stale.windows, ())


if __name__ == "__main__":
    unittest.main()
