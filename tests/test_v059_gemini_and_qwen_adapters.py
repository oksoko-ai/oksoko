"""Deterministic offline coverage for the Gemini CLI and Qwen Code adapters."""

import json
import os
import re
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from oksoko.adapters import AccountCLIAccess, BaseAdapter, GeminiCLIAdapter, QwenCodeAdapter, RunRequest
from oksoko.adapters.provider_catalog import discover_provider
from oksoko.adapters.registry import AdapterRegistry, default_registry
from oksoko.models import Availability, CapabilitySupport, ErrorKind, PermissionScope, QuotaModelType
from oksoko.runner import DEFAULT_MAX_OUTPUT_BYTES, OUTPUT_TRUNCATION_MARKER, ProcessResult, ProcessRunner


CASES = (
    (GeminiCLIAdapter, "gemini", "gemini-cli", "Gemini CLI", "auto_edit"),
    (QwenCodeAdapter, "qwen", "qwen-code", "Qwen Code", "auto-edit"),
)
PROBE = "oksoko.adapters._account_cli.run_probe_cmd"
ACCESS = AccountCLIAccess(True, "free", False, "fixture-account", "1.2.3")


def transcript(name, response, **fields):
    if name == "gemini":
        return {"response": response, **fields}
    return [{"type": "system"}, {"type": "assistant", "message": "intermediate"},
            {"type": "result", "subtype": "success", "is_error": False, "result": response, **fields}]


def process(stdout="", **fields):
    return replace(ProcessResult(0, stdout, "", False, False, 0, 1), **fields)


class GeminiAndQwenAdapterTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.project = self.root / "project"
        self.project.mkdir()
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home), "PATH": str(self.root),
        }, clear=True))
        self.request = RunRequest("Review the files", self.worktree, project_root=self.project)

    def binary(self, name, directory=None):
        path = (directory or self.root) / (name + (".exe" if os.name == "nt" else ""))
        path.touch(mode=0o700)
        return path

    def test_sdk_registry_and_display_name_parity(self):
        for _, name, *_ in CASES:
            self.binary(name)
        with patch(PROBE) as probe:
            registry = default_registry(disabled_names={"qwen"})
        probe.assert_not_called()
        source = (Path(__file__).resolve().parents[1] / "src/oksoko/ui/static/js/views/agents.js").read_text()
        display_names = dict(re.findall(r'(\w+): "([^"]+)"', source.split("const displayNames = {")[1].split("};")[0]))
        for adapter_type, name, catalog_id, label, _ in CASES:
            with self.subTest(name=name), patch(PROBE, return_value=(0, "1.2.3", "")):
                adapter = registry.get(name)
                self.assertIs(type(adapter), adapter_type)
                self.assertIsInstance(adapter, BaseAdapter)
                self.assertEqual(adapter.contract_version, "1.0")
                self.assertTrue(registry.validate_adapter(name)["valid"])
                self.assertTrue(registry.explicit_dispatch_only(name))
                self.assertIs(registry.is_enabled(name), name != "qwen")
                self.assertEqual(adapter.manifest().declared_permissions,
                                 ("subprocess", "workspace_read", "workspace_write", "network"))
                for capability in ("headless_exec", "structured_json", "worker_capable", "file_editing",
                                   "workspace_isolation"):
                    self.assertIs(getattr(adapter.capabilities(), capability), CapabilitySupport.SUPPORTED)
                self.assertIs(adapter.capabilities().readonly_sandbox, CapabilitySupport.PARTIAL)
                quota = adapter.probe_quota()
                self.assertIs(quota.availability, Availability.UNKNOWN)
                self.assertIs(quota.quota_model, QuotaModelType.UNKNOWN)
                descriptor = discover_provider(catalog_id).descriptor
                self.assertEqual(descriptor.managed_adapter, name)
                self.assertEqual(display_names[name], descriptor.display_name)
                self.assertEqual(display_names[name], label)
        self.assertNotEqual(registry.quota_pool_for("gemini"), registry.quota_pool_for("agy"))

    def test_missing_binary_and_platform_candidate_directory(self):
        self.assertTrue(all(default_registry().get(name) is None for _, name, *_ in CASES))
        for adapter_type, name, *_ in CASES:
            with self.subTest(name=name):
                adapter = adapter_type()
                self.assertFalse(adapter.discover().installed)
                self.assertIs(adapter.probe_quota().availability, Availability.OFFLINE)
                binary = self.binary(name, self.home)
                platform = Mock(os_family="windows" if os.name == "nt" else "linux")
                platform.candidate_bin_dirs.return_value = [self.home]
                with patch("oksoko.adapters.base.get_platform", return_value=platform), patch(
                    PROBE, return_value=(0, "1.2.3", ""),
                ):
                    self.assertEqual(adapter.discover().binary_path, str(binary))

    def test_stock_version_probe_is_neutral_bounded_and_never_attests_billing(self):
        for adapter_type, name, *_ in CASES:
            binary = self.binary(name)
            adapter = adapter_type()

            def version(argv, *, cwd, timeout, max_output_bytes):
                self.assertEqual(argv, [str(binary), "--version"])
                self.assertGreater(timeout, 0)
                self.assertLessEqual(timeout, 5)
                self.assertLessEqual(max_output_bytes, 4096)
                self.assertFalse(cwd.is_relative_to(self.root))
                self.assertEqual(list(cwd.iterdir()), [])
                return 0, "1.2.3", ""

            runner = Mock()
            with self.subTest(name=name), patch(PROBE, side_effect=version):
                discovery = adapter.discover_for(self.worktree)
                self.assertEqual(discovery.version, "1.2.3")
                self.assertIsNone(discovery.authenticated)
                self.assertFalse(discovery.healthy)
                self.assertEqual(discovery.billing.mode, "unknown")
                self.assertIs(adapter.execute(self.request, runner).error_kind, ErrorKind.AUTH_REQUIRED)
            runner.run.assert_not_called()

    def test_paid_env_overrides_and_fallback_block_without_probing(self):
        for adapter_type, name, *_ in CASES:
            self.binary(name)
            access = Mock(return_value=ACCESS)
            adapter = adapter_type(access_probe=access)
            runner = Mock()
            for key in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "DASHSCOPE_API_KEY", "OPENAI_API_KEY",
                        "qwen_api_key", "OPENROUTER_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"):
                with self.subTest(adapter=name, key=key), patch.dict(os.environ, {key: "fixture-secret"}):
                    discovery = adapter.discover()
                    self.assertFalse(discovery.healthy)
                    self.assertEqual(discovery.billing.mode, "paid_api")
                    self.assertIs(adapter.execute(self.request, runner).error_kind, ErrorKind.PAID_API)
                request = replace(self.request, env_overrides={key: "fixture-secret"})
                self.assertIs(adapter.execute(request, runner).error_kind, ErrorKind.PAID_API)
            self.assertIs(adapter.execute(replace(self.request, allow_paid_api_fallback=True), runner).error_kind,
                          ErrorKind.PAID_API)
            self.assertIs(adapter.execute(replace(self.request, env_overrides={"HOME": str(self.root)}), runner).error_kind,
                          ErrorKind.AUTH_REQUIRED)
            access.assert_not_called()
            runner.run.assert_not_called()

    def test_billing_requires_verified_account_and_rechecks_at_launch(self):
        for adapter_type, name, *_ in CASES:
            self.binary(name)
            runner = Mock()

            def gated_run(_argv, *, launch_check, **kwargs):
                launch_check()
                self.fail("Run admitted with changed evidence")

            for status, expected in (
                (None, ErrorKind.AUTH_REQUIRED),
                (replace(ACCESS, authenticated=False), ErrorKind.AUTH_REQUIRED),
                (replace(ACCESS, overage_enabled=None), ErrorKind.AUTH_REQUIRED),
                (replace(ACCESS, billing_mode="unknown"), ErrorKind.AUTH_REQUIRED),
                (replace(ACCESS, billing_mode="paid_api"), ErrorKind.PAID_API),
                (replace(ACCESS, overage_enabled=True), ErrorKind.PAID_API),
            ):
                with self.subTest(adapter=name, status=status):
                    adapter = adapter_type(access_probe=Mock(return_value=status))
                    self.assertIs(adapter.execute(self.request, runner).error_kind, expected)
            runner.run.assert_not_called()
            runner.run.side_effect = gated_run
            access = Mock(side_effect=[ACCESS, replace(ACCESS, account_id="new-account")])
            result = adapter_type(access_probe=access).execute(self.request, runner)
            self.assertIs(result.error_kind, ErrorKind.AUTH_REQUIRED)
            self.assertIn("before launch", result.error_message)
            self.assertEqual(access.call_count, 2)

    def test_native_command_scopes_and_isolation(self):
        for adapter_type, name, _, _, write_mode in CASES:
            binary = self.binary(name)
            adapter = adapter_type()
            for scope in PermissionScope:
                with self.subTest(adapter=name, scope=scope):
                    request = replace(self.request, permission_scope=scope, isolated_worktree=self.worktree,
                                      prompt="--leading-dash; literal")
                    self.assertEqual(adapter.build_command(request), [
                        str(binary), "--approval-mode", write_mode if scope == PermissionScope.WORKSPACE_WRITE
                        else "plan", "--output-format", "json", "--prompt=--leading-dash; literal",
                    ])
            write = replace(self.request, permission_scope=PermissionScope.WORKSPACE_WRITE)
            for request in (write, replace(write, isolated_worktree=self.project),
                            replace(write, working_dir=self.project, isolated_worktree=self.project)):
                with self.assertRaisesRegex(ValueError, "isolated worktree"):
                    adapter.build_command(request)
            with self.assertRaises(ValueError):
                adapter.build_command(replace(self.request, prompt=" /auth"))

    def test_parsing_redacts_before_byte_limit_and_rejects_incomplete_output(self):
        credential = "sk-" + "A" * 45
        text = "a" * (DEFAULT_MAX_OUTPUT_BYTES - 8) + credential + "é" * 100
        for adapter_type, name, *_ in CASES:
            adapter = adapter_type()
            with self.subTest(name=name):
                payload = transcript(name, text, session_id="fixture-session",
                                     usage={"input_tokens": 2, "output_tokens": 3})
                proc = process(json.dumps(payload))
                result = adapter.parse_output(proc)
                self.assertTrue(result.ok, result.error_message)
                self.assertEqual(result.provider_session_id, "fixture-session")
                self.assertEqual(result.raw_metadata, {"usage_tokens": 5})
                self.assertNotIn("sk-", result.output_text)
                self.assertNotIn(credential, repr(result))
                self.assertTrue(result.output_text.endswith(OUTPUT_TRUNCATION_MARKER))
                self.assertLessEqual(len(result.output_text.encode()), DEFAULT_MAX_OUTPUT_BYTES)
                for failure in (replace(proc, stdout_truncated=True), replace(proc, output_incomplete=True),
                                replace(proc, returncode=1), process('{"response": "unfinished"'),
                                process(" " * adapter.stdout_observer().MAX_PARSE_BYTES + proc.stdout)):
                    result = adapter.parse_output(failure)
                    self.assertFalse(result.ok)
                    self.assertEqual(result.output_text, "")
                    self.assertIsNone(result.provider_session_id)
                error = transcript(name, "", error={"code": 429, "message": f"Rate limit; key={credential}"})
                result = adapter.parse_output(process(json.dumps(error)))
                self.assertIs(result.error_kind, ErrorKind.QUOTA_EXHAUSTED)
                self.assertNotIn(credential, repr(result))

    @unittest.skipUnless(sys.platform.startswith("linux"), "Uses Linux managed process groups")
    def test_real_runner_keeps_raw_output_private_and_emits_only_redacted_result(self):
        credential = "sk-" + "B" * 45
        for adapter_type, name, *_ in CASES:
            with self.subTest(name=name):
                binary = self.binary(name)
                payload = json.dumps(transcript(name, f"Answer {credential}"))
                with binary.open("w") as script:
                    script.write(f"#!{sys.executable}\n")
                    script.write("import os, sys\n")
                    script.write("assert 'UNRELATED_SECRET' not in os.environ\n")
                    script.write("if sys.argv[1:] == ['--version']:\n")
                    script.write("    assert os.listdir() == []\n    print('1.2.3')\n    sys.exit()\n")
                    script.write("assert sys.argv[-1] == '--prompt=Review the files'\n")
                    script.write(f"print({payload!r})\nprint({credential!r}, file=sys.stderr)\n")
                access = Mock(return_value=replace(ACCESS, billing_mode="subscription"))
                on_output = Mock()
                check_billing = Mock(return_value=None)
                adapter = adapter_type(access_probe=access)
                runner = ProcessRunner(self.root / "logs")
                with patch.dict(os.environ, {"UNRELATED_SECRET": "fixture"}):
                    stock = adapter_type().discover_for(self.worktree)
                    self.assertEqual(stock.version, "1.2.3")
                    self.assertFalse(stock.healthy)
                    result = adapter.execute(replace(self.request, billing_check=check_billing, log_name=name),
                                             runner, on_output_chunk=on_output)
                self.assertTrue(result.ok, result.error_message)
                self.assertEqual(access.call_count, 2)
                self.assertEqual(check_billing.call_count, 2)
                on_output.assert_called_once_with("stdout", result.output_text)
                self.assertIn("[REDACTED", result.output_text)
                self.assertNotIn(credential, Path(result.log_path).read_text())
                evidence = AdapterRegistry([adapter]).billing_evidence(name, adapter.discover_for(self.worktree))
                self.assertEqual(evidence.mode, "subscription")
                self.assertNotIn("fixture-account", repr(evidence))
