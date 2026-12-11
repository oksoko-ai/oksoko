"""Offline fixtures for Grok Build admission and loopback model capacity."""

import json
import os
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from oksoko.adapters import GrokAccess, GrokAdapter, RunRequest, default_registry
from oksoko.adapters.local_openai import host_ram_bytes
from oksoko.adapters.openai_compat import OpenAICompatFreeTierAdapter, OpenAICompatLocalAdapter
from oksoko.config import GlobalConfig
from oksoko.models import Availability, ErrorKind, PermissionScope
from oksoko.runner import ProcessResult


_GROK_BINARY = "/fixtures/bin/grok"
_GROK_JSON = json.dumps({
    "text": "Repository summary", "sessionId": "session-123", "stopReason": "end_turn",
    "usage": {"input_tokens": 10, "output_tokens": 5},
})
_LOCAL_URL = "http://127.0.0.1:11434/v1"
_COMPLETION = b'{"choices":[{"message":{"role":"assistant","content":"Done"}}]}'
_GIB = 1024 ** 3


def process_result(stdout=_GROK_JSON, *, code=0, **kwargs):
    return ProcessResult(code, stdout, "", False, False, 0.1, 123, **kwargs)


class GrokAdapterTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.find_binary = self.enterContext(patch.object(GrokAdapter, "_find_binary", return_value=_GROK_BINARY))
        self.access = Mock(return_value=GrokAccess(True, "subscription", False, "fixture-account", "0.1.42"))
        self.adapter = GrokAdapter(access_probe=self.access)
        self.request = RunRequest("Summarize the source tree", Path("/fixtures/project"))
        self.runner = Mock()

    def test_installed_registry_entry_is_discoverable_but_denies_stock_execution(self):
        registry = default_registry()
        discovery = registry.safe_discover("grok")
        self.assertTrue(discovery.installed)
        self.assertEqual(discovery.binary_path, _GROK_BINARY)
        self.assertTrue(registry.get_manifest("grok").trusted)
        self.assertTrue(registry.validate_adapter("grok")["valid"])
        self.assertTrue(registry.requires_explicit_selection("grok"))
        self.assertFalse(discovery.healthy)
        self.assertIsNone(discovery.authenticated)
        self.assertEqual(discovery.billing.mode, "unknown")
        self.assertEqual(registry.safe_probe_quota("grok").availability, Availability.UNKNOWN)
        self.assertFalse(registry.safe_capabilities("grok").supports("director_capable"))
        result = registry.get("grok").execute(self.request, self.runner)
        self.assertTrue(result.raw_metadata["admission_denied"])
        self.runner.run.assert_not_called()

    def test_missing_binary_prevents_session_probe_and_dispatch(self):
        self.find_binary.return_value = None
        self.assertFalse(self.adapter.discover().installed)
        self.assertEqual(self.adapter.probe_quota().availability, Availability.OFFLINE)
        self.assertFalse(self.adapter.execute(self.request, self.runner).ok)
        self.access.assert_not_called()
        self.runner.run.assert_not_called()

    def test_headless_argv_is_read_only_and_prompt_is_one_argument(self):
        prompt = "--always-approve; $(echo fixture)\nRead-only analysis"
        argv = self.adapter.build_command(replace(self.request, prompt=prompt))
        self.assertEqual(argv[0], _GROK_BINARY)
        self.assertEqual(argv[-1], f"--single={prompt}")
        for flag, value in (("--sandbox", "read-only"), ("--output-format", "json"),
                            ("--tools", "read_file,grep,list_dir"), ("--deny", "MCPTool")):
            self.assertEqual(argv[argv.index(flag) + 1], value)
        self.assertIn("--no-auto-update", argv)
        self.assertNotIn("--always-approve", argv)

    def test_grok_enforces_scope_and_refuses_slash_and_resume_requests(self):
        for overrides in ({"permission_scope": PermissionScope.WORKSPACE_WRITE},
                          {"prompt": "  /settings"},
                          {"resume_session_id": "old-session"}):
            with self.subTest(overrides=overrides):
                request = replace(self.request, **overrides)
                with self.assertRaises(ValueError):
                    self.adapter.build_command(request)
                self.assertFalse(self.adapter.execute(request, self.runner).ok)
        self.runner.run.assert_not_called()

        chat = replace(self.request, permission_scope=PermissionScope.CHAT_ONLY)
        with self.assertRaisesRegex(ValueError, "global rules"):
            self.adapter.build_command(chat)
        self.assertFalse(self.adapter.execute(chat, self.runner).ok)
        self.runner.run.assert_not_called()

    def test_api_key_environment_and_paid_fallback_cannot_be_confirmed(self):
        confirmation = Mock(return_value=None)
        request = replace(self.request, billing_check=confirmation)
        for key in ("XAI_API_KEY", "GROK_API_KEY", "GROK_BUILD_API_KEY"):
            with self.subTest(key=key), patch.dict(os.environ, {key: "fake-fixture"}):
                self.assertEqual(self.adapter.discover().billing.mode, "paid_api")
                self.assertEqual(self.adapter.execute(request, self.runner).error_kind, ErrorKind.PAID_API)
        for change in ({"allow_paid_api_fallback": True}, {"env_overrides": {"XAI_API_KEY": "fake-fixture"}}):
            self.assertEqual(self.adapter.execute(replace(request, **change), self.runner).error_kind,
                             ErrorKind.PAID_API)
        confirmation.assert_not_called()
        self.access.assert_not_called()
        self.runner.run.assert_not_called()

    def test_paid_unverified_overage_and_unsigned_in_sessions_deny_before_launch(self):
        request = replace(self.request, billing_check=lambda _: None)
        for mode, overage, authenticated, kind in (
            ("subscription", None, True, ErrorKind.AUTH_REQUIRED),
            ("free", "false", True, ErrorKind.AUTH_REQUIRED),
            ("free", True, True, ErrorKind.PAID_API),
            ("paid_api", False, True, ErrorKind.PAID_API),
            ("subscription", False, False, ErrorKind.AUTH_REQUIRED),
            ("local", False, True, ErrorKind.AUTH_REQUIRED),
        ):
            with self.subTest(mode=mode, overage=overage, authenticated=authenticated):
                self.access.return_value = GrokAccess(authenticated, mode, overage)
                self.assertEqual(self.adapter.execute(request, self.runner).error_kind, kind)
        self.runner.run.assert_not_called()

    def test_distinct_free_and_subscription_evidence_can_launch_explicitly(self):
        def run(argv, **kwargs):
            kwargs["launch_check"]()
            observer = kwargs["stdout_observer"]
            observer.feed(_GROK_JSON.encode())
            return replace(process_result("", stdout_truncated=True), stdout_validation=observer.result(),
                           stdout_json=observer.output_summary(1024))

        self.runner.run.side_effect = run
        for mode in ("free", "subscription"):
            with self.subTest(mode=mode):
                self.access.return_value = replace(self.access.return_value, billing_mode=mode)
                self.assertEqual(self.adapter.discover().billing.mode, mode)
                result = self.adapter.execute(self.request, self.runner)
                self.assertTrue(result.ok, result.error_message)
                self.assertEqual(result.output_text, "Repository summary")
                self.assertEqual(result.provider_session_id, "session-123")
                self.assertEqual(result.raw_metadata, {"usage_tokens": 15})

    def test_confirmation_requires_bound_unknown_access_and_rechecks_launch(self):
        self.access.return_value = replace(self.access.return_value, billing_mode="unknown")
        self.runner.run.return_value = process_result()
        self.assertFalse(self.adapter.execute(self.request, self.runner).ok)
        self.runner.run.assert_not_called()
        confirmation = Mock(return_value=None)
        request = replace(self.request, billing_check=confirmation)

        def run(argv, **kwargs):
            self.access.return_value = replace(self.access.return_value, account_id="different-account")
            kwargs["launch_check"]()
            self.fail("Changed billing evidence reached launch")

        self.runner.run.side_effect = run
        result = self.adapter.execute(request, self.runner)
        self.assertEqual(result.raw_metadata["prelaunch_phase"], "launch_billing")
        evidence = confirmation.call_args.args[0].billing
        self.assertTrue(evidence.profile_only)
        self.assertIsNotNone(evidence.binding(self.adapter.default_profile()))
        self.assertNotIn("fixture-account", repr(evidence))

    def test_parses_structured_quota_error_and_rejects_invalid_success(self):
        error = '{"type":"error","message":"Rate limit reached. Retry after 30 seconds"}'
        result = self.adapter.parse_output(process_result(error, code=1))
        self.assertEqual(result.error_kind, ErrorKind.QUOTA_EXHAUSTED)
        self.assertEqual(result.retry_after_seconds, 30)
        for proc in (process_result("just plain text"), process_result('{"text":"missing metadata"}'),
                     process_result(_GROK_JSON + _GROK_JSON), process_result(stdout_truncated=True),
                     process_result(output_incomplete=True)):
            with self.subTest(proc=proc):
                result = self.adapter.parse_output(proc)
                self.assertEqual(result.error_kind, ErrorKind.PROCESS_ERROR)
                self.assertEqual(result.output_text, "")


class LocalLimitsTests(unittest.TestCase):
    request = RunRequest("Complete the text", Path("/fixtures/project"), timeout_seconds=10)

    def adapter(self, **settings):
        return OpenAICompatLocalAdapter("local-ollama", base_url=_LOCAL_URL, model="qwen3:4b", **settings)

    def test_local_config_reaches_registry_and_keeps_concurrency_alias(self):
        config = GlobalConfig(adapter_configs={"local-ollama": {
            "enabled": True, "base_url": _LOCAL_URL, "model": "qwen3:4b",
            "max_concurrent_requests": 2, "max_model_memory_gb": 8, "model_memory_gb": 4,
        }})
        registry = default_registry(local_adapter_configs=config.local_adapter_configs())
        adapter = registry.get("local-ollama")
        self.assertEqual(adapter.max_concurrent_requests, 2)
        self.assertEqual(adapter.max_concurrency, 2)
        self.assertEqual(self.adapter(max_concurrency=3).max_concurrent_requests, 3)
        self.assertEqual(registry.safe_discover("local-ollama").billing.mode, "local")

    def test_invalid_and_conflicting_limits_are_rejected(self):
        for settings in ({"max_concurrent_requests": True}, {"max_concurrent_requests": 0},
                         {"max_concurrency": 2, "max_concurrent_requests": 3}, {"max_model_memory_gb": float("nan")},
                         {"max_model_memory_gb": False}, {"model_memory_gb": -1}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                self.adapter(**settings)

    def test_model_budget_and_insufficient_host_ram_deny_before_http(self):
        for settings, message in (({"max_model_memory_gb": 8}, "Insufficient host RAM"),
                                  ({"max_model_memory_gb": 2, "model_memory_gb": 3}, "exceeds max_model_memory_gb")):
            with self.subTest(settings=settings), patch("oksoko.adapters.local_openai.host_ram_bytes", return_value=4 * _GIB):
                adapter = self.adapter(**settings)
                with patch.object(adapter, "_post") as post:
                    result = adapter.execute(self.request, None)
                    post.assert_not_called()
                self.assertTrue(result.raw_metadata["admission_denied"])
                self.assertIn(message, result.error_message)
                self.assertEqual(adapter.probe_quota().availability, Availability.OFFLINE)

    def test_sufficient_or_unknown_ram_keeps_loopback_text_available(self):
        adapter = self.adapter(max_model_memory_gb=8, model_memory_gb=4)
        with patch.object(adapter, "_post", return_value=(200, _COMPLETION, None)) as post:
            for ram in (4 * _GIB, None):
                with self.subTest(ram=ram), patch("oksoko.adapters.local_openai.host_ram_bytes", return_value=ram):
                    self.assertEqual(adapter.probe_quota().availability, Availability.AVAILABLE)
                    self.assertTrue(adapter.execute(self.request, None).ok)
        self.assertEqual(post.call_count, 2)

    def test_proc_uses_available_ram_and_sysconf_falls_back_gracefully(self):
        with patch.object(Path, "read_text", return_value="MemTotal: 8192 kB\nMemAvailable: 0 kB\n"):
            self.assertEqual(host_ram_bytes(), 0)
        with patch.object(Path, "read_text", side_effect=OSError), patch("os.name", "posix"), \
                patch("os.sysconf", create=True, side_effect=lambda name: {
                    "SC_AVPHYS_PAGES": -1, "SC_PHYS_PAGES": 16, "SC_PAGE_SIZE": 4096,
                }[name]):
            self.assertEqual(host_ram_bytes(), 65536)
        with patch.object(Path, "read_text", side_effect=OSError), patch("os.sysconf", create=True, side_effect=ValueError):
            self.assertIsNone(host_ram_bytes())

    def test_concurrency_denial_and_slot_release_without_network(self):
        adapter = self.adapter(max_concurrent_requests=1)
        entered, release = threading.Event(), threading.Event()

        def post(*args):
            entered.set()
            if not release.wait(5):
                raise TimeoutError
            raise OSError

        results = []
        with patch.object(adapter, "_post", side_effect=post) as transport:
            thread = threading.Thread(target=lambda: results.append(adapter.execute(self.request, None)))
            thread.start()
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(adapter.probe_quota().availability, Availability.EXHAUSTED)
                self.assertEqual(adapter.execute(self.request, None).error_kind, ErrorKind.QUOTA_EXHAUSTED)
                self.assertEqual(transport.call_count, 1)
            finally:
                release.set()
                thread.join()
        self.assertEqual(results[0].error_kind, ErrorKind.NETWORK_ERROR)
        self.assertEqual(adapter.probe_quota().availability, Availability.AVAILABLE)

    def test_local_capacity_settings_do_not_admit_cloud_free_or_paid_fallback(self):
        with self.assertRaisesRegex(ValueError, "cloud"):
            OpenAICompatLocalAdapter("local-ollama", base_url=_LOCAL_URL, model="example:120b-cloud")
        with self.assertRaises(ValueError):
            OpenAICompatLocalAdapter("local-ollama", base_url="https://ollama.com/v1", model="qwen3:4b")
        with self.assertRaises(TypeError):
            OpenAICompatFreeTierAdapter("free-remote", base_url="https://example.com/v1", model="demo",
                                        credential_env="FIXTURE_FREE_KEY", max_model_memory_gb=4)
        adapter = self.adapter()
        with patch.object(adapter, "_post") as post:
            self.assertFalse(adapter.execute(replace(self.request, allow_paid_api_fallback=True), None).ok)
            post.assert_not_called()
