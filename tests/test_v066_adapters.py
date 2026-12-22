"""Offline regression fixtures for account admission, model catalogs, and terminal evidence."""

import json
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from oksoko.adapters import AgyAdapter, ClaudeAdapter, CodexAdapter, GrokAccess, GrokAdapter, RunRequest
from oksoko.adapters._account_cli import AccountCLIAccess
from oksoko.adapters.codex import _query_codex_app_server
from oksoko.adapters.context import ProviderSettingsOverrideError, inspect_provider_project_paths
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.gemini_cli import GeminiCLIAdapter
from oksoko.adapters.kimi import KimiCodeAdapter
from oksoko.adapters.opencode import OpenCodeAdapter
from oksoko.adapters.qwen import QwenCodeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.billing import BillingEvidence, valid_ack
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine, SubtaskSpec
from oksoko.models import Availability, ErrorKind, Mode, PermissionScope, TaskStatus
from oksoko.panel_i18n import translate
from oksoko.runner import ProcessResult, ProcessRunner
from oksoko.web import _task_payload
from tests.test_v065_grok_and_opencode_issues import init_git_repo


class AdapterFixTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root), "PATH": os.defpath}, clear=True))
        self.request = RunRequest("Review", self.root)

    def test_registration_lists_grok_and_kimi_without_probing_accounts(self):
        for adapter_type in (GrokAdapter, KimiCodeAdapter):
            with (
                self.subTest(adapter=adapter_type.name),
                patch.object(adapter_type, "_find_binary", return_value="/fixture/provider"),
                patch.object(adapter_type, "_default_access_probe", side_effect=AssertionError("Account probed")) as probe,
                patch("oksoko.adapters.registry.OPTIONAL_CLI_ADAPTERS", (adapter_type,)),
            ):
                registry = AdapterRegistry()
                registry.discover_optional_clis()
                self.assertIsInstance(registry.get(adapter_type.name), adapter_type)
                probe.assert_not_called()

    def test_kimi_ack_requires_account_identity_and_changes_with_the_account(self):
        adapter = KimiCodeAdapter()
        profile = adapter.default_profile()
        state = AccountCLIAccess(authenticated=True, version="2.9.1")
        first = adapter._billing(replace(state, account_id="account-one"))
        ack = {"binding": first.binding(profile), "confirmed_at": datetime.now(timezone.utc).isoformat()}
        self.assertTrue(valid_ack(first, profile, ack))
        for other in (state, replace(state, account_id="account-two")):
            self.assertFalse(valid_ack(adapter._billing(other), profile, ack))

    def test_grok_timeout_is_transient_and_denies_without_obscuring_other_evidence(self):
        status = GrokAccess(True, "unknown", None, "account-one", "1.0.106")
        probe = Mock(side_effect=[status, TimeoutError(), status, replace(status, billing_mode="paid_api")])
        adapter = GrokAdapter(access_probe=probe)
        registry = AdapterRegistry([adapter])
        with patch.object(adapter, "_find_binary", return_value="/fixture/grok"):
            first = registry.safe_discover("grok").billing
            ack = {"binding": first.binding(adapter.default_profile()), "confirmed_at": datetime.now(timezone.utc).isoformat()}
            acknowledgements = {"grok": ack}
            self.assertIsNone(registry.billing_denial("grok", first, acknowledgements))
            attempt = adapter.execute(self.request, runner=None)
            self.assertEqual(attempt.error_kind, ErrorKind.AUTH_REQUIRED)
            self.assertIn("temporarily unavailable", attempt.error_message)
            recovered = registry.safe_discover("grok").billing
            self.assertIsNone(registry.billing_denial("grok", recovered, acknowledgements))
            paid = registry.safe_discover("grok").billing
            self.assertFalse(paid.transient)
            self.assertEqual(registry.billing_denial("grok", paid, acknowledgements)[0], "paid_session")

        adapter = GrokAdapter()
        with (
            patch("oksoko.adapters.grok.run_probe_cmd", side_effect=TimeoutError),
            patch.object(adapter, "_find_binary", return_value="/fixture/grok"),
        ):
            discovery = adapter.discover()
        self.assertTrue(discovery.billing.transient)
        self.assertFalse(discovery.healthy)

    @unittest.skipIf(os.name == "nt", "POSIX managed subprocess fixture")
    def test_grok_team_chat_refusal_and_read_only_worker_quota_failover(self):
        director = FakeAdapter("director", script=[FakeScriptStep(stdout="Director summary")])
        peer = FakeAdapter("peer", script=[FakeScriptStep(stdout="Worker result")])
        probe = Mock(return_value=GrokAccess(True, "subscription", False, "acct", "1.0"))
        grok = GrokAdapter(access_probe=probe)
        project = self.root / "project"
        init_git_repo(project)
        engine = OksokoEngine(paths=resolve_paths(self.root / "state"), registry=AdapterRegistry([director, grok, peer]))
        engine.init_project(project, allowed_providers=["director", "grok", "peer"], auto_failover=False)
        engine.config.hard_quota_threshold_pct = None
        script = self.root / "fixture-grok"
        script.write_text(f"#!{sys.executable} -I\n" + """
import sys
assert sys.argv[sys.argv.index('--sandbox') + 1] == 'read-only'
assert 'Discuss' not in sys.argv[-1]
print('429 Too Many Requests', file=sys.stderr)
sys.exit(1)
""")
        script.chmod(0o700)
        with patch.object(grok, "_find_binary", return_value=str(script)):
            chat = engine.run_managed_task(
                project_path=project, prompt="Coordinate", director_provider="director", mode=Mode.TEAM,
                subtasks=[SubtaskSpec("Discuss", "grok", permission_scope=PermissionScope.CHAT_ONLY)],
            )
            worker = chat.worker_results[0]
            self.assertNotEqual(worker["status"], TaskStatus.SUCCEEDED.value, worker)
            self.assertIn("reason=isolation_required", worker["error_message"])
            attempt, = engine.store.list_attempts(worker["task_id"])
            self.assertEqual(attempt["status"], "not_started")
            task = engine.store.get_task(worker["task_id"])
            for lang in ("en", "tr"):
                self.assertEqual(_task_payload(task, lang)["error_detail"], translate(lang, "agent.grok_chat_only"))
            engine.update_project_config(project, auto_failover=True)
            outcome = engine.run_managed_task(
                project_path=project, prompt="Coordinate", director_provider="director", mode=Mode.TEAM,
                subtasks=[SubtaskSpec("Review", "grok", permission_scope=PermissionScope.READ_ONLY)],
            )
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        worker = outcome.worker_results[0]
        self.assertEqual(worker["provider"], "peer")
        self.assertEqual(worker["director_unchanged"], "director")
        self.assertEqual(worker["failovers"][0]["from"], "grok")

    @unittest.skipIf(os.name == "nt", "POSIX managed subprocess fixture")
    def test_real_grok_stderr_uses_classification_and_keeps_logs_private(self):
        adapter = GrokAdapter(access_probe=lambda *args: GrokAccess(True, "subscription", False, "acct", "1.0"))
        runner = ProcessRunner(self.root / "logs")
        for stderr, terminal, expected, hint in (
            ("429 Too Many Requests\nRetry-After: 25", None, ErrorKind.QUOTA_EXHAUSTED, 25),
            ("401 Unauthorized", None, ErrorKind.AUTH_REQUIRED, None),
            ("402 Payment Required: spending-limit: You have run out of credits", None, ErrorKind.QUOTA_EXHAUSTED, None),
            ("429 Too Many Requests", "Authentication required", ErrorKind.AUTH_REQUIRED, None),
            ("401 Unauthorized", "spending-limit: You have run out of credits", ErrorKind.QUOTA_EXHAUSTED, None),
        ):
            with self.subTest(stderr=stderr, terminal=terminal):
                code = f"import sys; print({stderr + ' private marker'!r}, file=sys.stderr);"
                if terminal:
                    code += f"print({json.dumps({'type': 'error', 'message': terminal + ' private marker'})!r});"
                code += "sys.exit(1)"
                request = replace(self.request, log_name="fixture")
                with (
                    patch.object(adapter, "_find_binary", return_value=sys.executable),
                    patch.object(adapter, "build_command", return_value=[sys.executable, "-I", "-c", code]),
                ):
                    result = adapter.execute(request, runner)
                self.assertEqual(result.error_kind, expected)
                self.assertEqual(result.retry_after_seconds, hint)
                if terminal is None:
                    self.assertNotIn("private marker", result.error_message)
                else:
                    self.assertEqual(result.error_message, terminal + " private marker")
                log = Path(result.log_path).read_text()
                self.assertNotIn("private marker", log)
                self.assertIn("=== STDERR ===\n[omitted]", log)

    def test_expired_gemini_and_qwen_oauth_requires_renewal_evidence(self):
        for adapter in (GeminiCLIAdapter(), QwenCodeAdapter()):
            folder = self.root / ("." + adapter.name)
            folder.mkdir(mode=0o700)
            settings = {
                "security": {"auth": {"selectedType": adapter.oauth_type}},
                "billing": {"overageStrategy": "never"},
            }
            fixture = {"access_token": "fixture", "refresh_token": "fixture-renew", "expiry_date": 1}
            for refresh, expected in (("fixture-renew", True), ("", None)):
                with (
                    self.subTest(adapter=adapter.name, refresh=bool(refresh)),
                    patch.object(adapter, "_probe_version", return_value="1.0"),
                    patch("oksoko.adapters._account_cli._read_account_json",
                          side_effect=[settings, {**fixture, "refresh_token": refresh}]),
                ):
                    access = adapter._default_access_probe("/fixture/provider", self.root, {"HOME": str(self.root)})
                    self.assertIs(access.authenticated, expected)
            proc = ProcessResult(1, "", "Failed to refresh token: invalid_grant private marker", False, False, 0, 1)
            result = adapter.parse_output(proc)
            self.assertEqual(result.error_kind, ErrorKind.AUTH_REQUIRED)
            self.assertEqual(result.error_message, "Native session refresh failed. Sign in again in the provider CLI.")

    def test_context_refusal_preserves_installed_state_and_unknown_authentication(self):
        adapter = ClaudeAdapter()
        registry = AdapterRegistry([adapter])
        with (
            patch.object(adapter, "native_context", side_effect=ProviderSettingsOverrideError("Settings refused")),
            patch.object(adapter, "_find_binary", return_value="/fixture/claude"),
        ):
            blocked = registry.safe_discover("claude", cwd=self.root)
        self.assertTrue(blocked.installed)
        self.assertIsNone(blocked.authenticated)
        self.assertTrue(blocked.settings_override_blocked)
        self.assertIn("Settings refused", blocked.notes)
        with patch.object(adapter, "_find_binary", return_value=None):
            missing = registry.safe_discover("claude", cwd=self.root)
        self.assertFalse(missing.installed)

    def test_project_agents_directory_is_refused_even_when_empty(self):
        project = self.root / "project"
        settings = project / ".agents"
        settings.mkdir(mode=0o700, parents=True)
        with self.assertRaisesRegex(ValueError, r"\.agents"):
            inspect_provider_project_paths("agy", project, home=self.root, project_root=project)
        (settings / "rules.md").touch()
        with self.assertRaisesRegex(ValueError, r"\.agents"):
            inspect_provider_project_paths("agy", project, home=self.root, project_root=project)

    def test_opencode_requires_a_terminal_event_after_tools_and_an_answer(self):
        adapter = OpenCodeAdapter()
        preamble = {"type": "text", "text": "I will investigate."}
        end = {"type": "step_finish", "part": {"type": "step-finish", "reason": "stop"}}
        tool = {"type": "tool_use", "part": {"type": "tool"}}
        final = {"type": "text", "text": "Investigation complete."}
        tool_end = {"type": "step_finish", "part": {"type": "step-finish", "reason": "tool-calls"}}
        for events, success in (
            ([preamble], False), ([preamble, end, tool], False), ([preamble, tool, end], False),
            ([preamble, tool, tool_end, final], False), ([preamble, tool, tool_end, final, end], True),
        ):
            with self.subTest(events=events):
                proc = ProcessResult(0, "\n".join(map(json.dumps, events)), "", False, False, 0, 1)
                result = adapter.parse_output(proc)
                self.assertEqual(result.ok, success)
                self.assertEqual(bool(result.output_text), success)


class ModelCatalogTests(unittest.TestCase):
    @staticmethod
    def discovery(adapter):
        return replace(adapter.discover_native(None), installed=True, authenticated=True, healthy=True,
                       billing=BillingEvidence("subscription"))

    def test_opus_max_and_sonnet_max_are_model_specific(self):
        adapter = ClaudeAdapter()
        adapter.validate_model_selection("opus", "max")
        with self.assertRaisesRegex(ValueError, "requested effort"):
            adapter.validate_model_selection("sonnet", "max")

    def test_codex_model_catalog_and_effort_are_bound_to_the_selected_profile(self):
        first, second = CodexAdapter(), CodexAdapter(config_root=Path("/fixture/profile"))
        first_context = Mock(binary="/fixture/codex", cwd=Path("/fixture"), env={})
        second_context = Mock(binary="/fixture/codex", cwd=Path("/fixture"), env={})
        for adapter, context in ((first, first_context), (second, second_context)):
            discovery = self.discovery(adapter)
            self.enterContext(patch.object(adapter, "native_context", return_value=context))
            self.enterContext(patch.object(adapter, "discover_native", return_value=discovery))

        def models(binary, method, params, *, context):
            self.assertEqual(method, "model/list")
            model = "gpt-6.2-sol" if context is first_context else "profile-model"
            return {"data": [{"model": model, "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]}]}

        with patch("oksoko.adapters.codex._query_codex_app_server", side_effect=models):
            first.validate_model_selection("gpt-6.2-sol", "medium")
            second.validate_model_selection("profile-model", "medium")
            with self.assertRaisesRegex(ValueError, "requested model"):
                second.validate_model_selection("gpt-6.2-sol", None)
            with self.assertRaisesRegex(ValueError, "requested effort"):
                first.validate_model_selection("gpt-6.2-sol", "max")
            runner = Mock()
            runner.run.return_value = ProcessResult(0, "", "", False, False, 0, 1)
            first.execute(RunRequest("Review", Path("/fixture"), model="gpt-6.2-sol", effort="medium"), runner)
            argv = runner.run.call_args.args[0]
            self.assertEqual(argv[argv.index("-m") + 1], "gpt-6.2-sol")
            self.assertIn('model_reasoning_effort="medium"', argv)
            runner.reset_mock()
            refused = second.execute(RunRequest("Review", Path("/fixture"), model="gpt-6.2-sol"), runner)
            self.assertTrue(refused.raw_metadata["admission_denied"])
            runner.run.assert_not_called()
        with patch("oksoko.adapters.codex._query_codex_app_server", return_value=None):
            first.validate_model_selection("gpt-5.4", "xhigh")

    @unittest.skipIf(os.name == "nt", "POSIX app-server subprocess fixture")
    def test_codex_app_server_model_list_paginates_without_prompting(self):
        import subprocess

        script = """
import json
import sys
for line in sys.stdin:
    req = json.loads(line)
    method = req["method"]
    if method == "initialized":
        continue
    if method == "initialize":
        reply = {}
    else:
        assert method == "model/list"
        cursor = req["params"].get("cursor")
        assert cursor in (None, "page-two")
        reply = {"data": [{"model": cursor or "page-one"}], "nextCursor": None if cursor else "page-two"}
    print(json.dumps({"id": req["id"], "result": reply}), flush=True)
"""
        spawn = subprocess.Popen
        started = []

        def start(argv, **kwargs):
            if argv != [sys.executable, "-c", "mcp_servers={}", "app-server"]:
                return spawn(argv, **kwargs)  # macOS process cleanup also runs ps.
            started.append(argv)
            return spawn([sys.executable, "-I", "-c", script], **kwargs)

        with patch("oksoko.adapters.codex.subprocess.Popen", side_effect=start):
            payload = _query_codex_app_server(sys.executable, "model/list", {"limit": 100})
        self.assertEqual(payload["data"], [{"model": "page-one"}, {"model": "page-two"}])
        self.assertEqual(len(started), 1)

    def test_agy_native_catalog_accepts_listed_models_and_uses_claude_gpt_pool(self):
        adapter = AgyAdapter()
        context = Mock(binary="/fixture/agy")
        groups = adapter._groups({"groups": [
            {"name": "Gemini Models", "description": "Gemini", "buckets": [{"window": "5h", "remaining_fraction": 0.9}]},
            {"name": "Claude and GPT models", "description": "Claude and GPT", "buckets": [{"window": "5h", "remaining_fraction": 0}]},
        ]})
        discovery = replace(self.discovery(adapter), groups=groups)
        with (
            patch.object(adapter, "native_context", return_value=context),
            patch.object(adapter, "discover_native", return_value=discovery),
            patch("oksoko.adapters.agy.run_probe_cmd",
                  return_value=(0, "gpt-new-medium\tGPT New (Medium)\nclaude-new\tClaude New", "")) as probe,
        ):
            adapter.validate_model_selection("gpt-new", "medium")
            adapter.validate_model_selection("claude-new", None)
            catalog = adapter.live_model_catalog(context, discovery)
            self.assertEqual({option.quota_scope for option in catalog}, {"Claude and GPT models"})
            with self.assertRaisesRegex(ValueError, "requested model"):
                adapter.validate_model_selection("gpt-new", None)
            self.assertEqual(probe.call_args.args, (["/fixture/agy", "models"],))
            quota = adapter._snapshot(groups, "gpt-new-medium", adapter.default_profile())
            unknown = adapter._snapshot(groups[:1], "gpt-new-medium", adapter.default_profile())
        self.assertEqual(quota.quota_pool, "agy:default:Claude and GPT models")
        self.assertEqual(quota.availability, Availability.EXHAUSTED)
        self.assertEqual(unknown.quota_pool, quota.quota_pool)
        self.assertEqual(unknown.availability, Availability.UNKNOWN)
