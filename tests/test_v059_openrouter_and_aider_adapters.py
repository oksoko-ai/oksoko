"""Offline coverage for explicit OpenRouter and Aider dispatch."""

import io
import json
import os
import re
import socket
import ssl
import sys
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from oksoko.adapters import AccountCLIAccess, AiderAdapter, BaseAdapter, OpenRouterAccess, OpenRouterAdapter, RunRequest
from oksoko.adapters.openrouter import _open_response
from oksoko.adapters.provider_catalog import discover_provider
from oksoko.adapters.registry import AdapterRegistry, default_registry
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine, SubtaskSpec
from oksoko.models import CapabilitySupport, ErrorKind, Mode, PermissionScope, QuotaModelType, TaskStatus
from oksoko.platform import PlatformUnsupportedError
from oksoko.runner import OUTPUT_TRUNCATION_MARKER, ProcessResult, ProcessRunner

FREE = "meta-llama/llama-3.3-70b-instruct:free"
PAID = "meta-llama/llama-3.3-70b-instruct"
KEY = "fixture-key-not-matched-by-generic-redaction"
LOCAL = "ollama_chat/local-model"
ACCESS = AccountCLIAccess(True, "local", False, version="0.88.0")
ENDPOINT = "https://openrouter.ai/api/v1"
LIMIT = {"limit": 1, "limit_remaining": 0.7, "limit_reset": None, "include_byok_in_limit": True}


def completion(model=FREE, text="review complete", cost=0):
    return {
        "model": model, "usage": {"cost": cost, "prompt_tokens": 10, "completion_tokens": 20},
        "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
    }


class Response(io.BytesIO):
    def __init__(self, payload, status):
        super().__init__(payload if isinstance(payload, bytes) else json.dumps(payload).encode())
        self.status = status
        self.read_sizes = []

    def read(self, size=-1):
        self.read_sizes.append(size)
        return super().read(size)

    def getheader(self, name, default=None):
        return default


class Transport:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.requests = []

    @contextmanager
    def __call__(self, request, *, timeout, authorize_launch):
        def send():
            self.requests.append((request, timeout))
        if authorize_launch is None:
            send()
        else:
            authorize_launch(send)
        with next(self.responses) as response:
            yield response


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = self.root / "home"
        self.project = self.root / "project"
        self.worktree = self.root / "worktree"
        for path in (self.home, self.project, self.worktree):
            path.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home), "PATH": str(self.root),
        }, clear=True))
        self.req = RunRequest("Review the project", self.worktree, project_root=self.project)

    def aider_binary(self, directory=None):
        binary = (directory or self.root) / ("aider.exe" if os.name == "nt" else "aider")
        binary.touch(mode=0o700)
        return binary

    def test_sdk_registry_catalog_and_ui_parity(self):
        self.assertIsNone(default_registry().get("aider"))
        self.assertIsNone(default_registry().get("openrouter"))
        self.aider_binary()
        os.environ["OPENROUTER_API_KEY"] = KEY
        with patch("oksoko.adapters.aider.run_probe_cmd") as probe:
            registry = default_registry(disabled_names={"aider"})
        probe.assert_not_called()
        source = (Path(__file__).resolve().parents[1] / "src/oksoko/ui/static/js/views/agents.js").read_text()
        display_names = dict(re.findall(r'(\w+): "([^"]+)"', source.split("const displayNames = {")[1].split("};")[0]))
        for adapter_type in (OpenRouterAdapter, AiderAdapter):
            name = adapter_type.name
            with self.subTest(name=name), patch("oksoko.adapters.aider.run_probe_cmd", return_value=(0, "aider 0.88.0", "")):
                adapter = registry.get(name)
                self.assertIsInstance(adapter, BaseAdapter)
                self.assertIs(type(adapter), adapter_type)
                report = registry.validate_adapter(name)
                self.assertTrue(report["valid"])
                self.assertEqual(report["contract_version"], "1.0")
                self.assertEqual(report["enabled"], name == "openrouter")
                self.assertTrue(registry.explicit_dispatch_only(name))
                self.assertEqual(adapter.probe_quota().quota_model, QuotaModelType.UNKNOWN)
                descriptor = discover_provider(name).descriptor
                self.assertEqual(descriptor.managed_adapter, name)
                self.assertEqual(display_names[name], descriptor.display_name)
                self.assertEqual(adapter.capabilities().worker_capable, CapabilitySupport.SUPPORTED)
        self.assertTrue(registry.is_in_process_openai("openrouter"))
        self.assertEqual(registry.get("openrouter").manifest().declared_permissions, ("network",))
        self.assertEqual(registry.get("aider").manifest().declared_permissions,
                         ("subprocess", "workspace_read", "workspace_write", "network"))

    def test_openrouter_pins_free_model_host_and_billing(self):
        os.environ["OPENROUTER_API_KEY"] = KEY
        response = Response(completion(text=f"{KEY} OPENAI_API_KEY=sk-fixture-secret-value"), 200)
        transport = Transport(response)
        adapter = OpenRouterAdapter(transport=transport)
        billing = Mock(return_value=None)
        chunks = Mock()
        authorized = Mock(side_effect=lambda launch: launch())
        req = replace(self.req, permission_scope=PermissionScope.CHAT_ONLY, model=FREE, billing_check=billing,
                      authorize_in_process_launch=authorized, timeout_seconds=900, prompt=f"Review {KEY}")
        result = adapter.execute(req, None, on_output_chunk=chunks)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.raw_metadata, {"usage_tokens": 30})
        self.assertNotIn(KEY, result.output_text)
        self.assertNotIn("sk-fixture-secret-value", result.output_text)
        chunks.assert_called_once_with("stdout", result.output_text)
        authorized.assert_called_once()
        evidence = billing.call_args.args[0].billing
        self.assertEqual(evidence.mode, "free")
        [(request, timeout)] = transport.requests
        self.assertEqual(request.full_url, ENDPOINT + "/chat/completions")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {KEY}")
        self.assertGreater(timeout, 0)
        self.assertLessEqual(timeout, 60)
        data = json.loads(request.data)
        self.assertEqual(data["model"], FREE)
        self.assertFalse(data["provider"]["allow_fallbacks"])
        self.assertEqual(set(data["provider"]["max_price"].values()), {0})
        self.assertNotIn("models", data)
        self.assertNotIn(KEY.encode(), request.data)
        self.assertEqual(response.read_sizes, [256 * 1024 + 1])

    def test_openrouter_explicit_managed_worker_dispatch(self):
        os.environ["OPENROUTER_API_KEY"] = KEY
        transport = Transport(Response(completion(text=KEY), 200))
        adapter = OpenRouterAdapter(model=FREE, transport=transport)
        engine = OksokoEngine(paths=resolve_paths(self.root / "state"), registry=AdapterRegistry([adapter]))
        project = engine.init_project(self.project, allowed_providers=[adapter.name])
        parent = engine.store.create_director_session(
            project.project_id, "fixture-director", Mode.TEAM, permission_scope=PermissionScope.WORKSPACE_WRITE,
        )
        self.addCleanup(engine.store.release_session, parent.session_id)
        result = engine.delegate_subtask(
            project_path=self.project, parent_session_id=parent.session_id,
            parent_fencing_token=parent.fencing_token, parent_task_id=None,
            spec=SubtaskSpec(description="Review the project", provider=adapter.name, timeout_seconds=5),
        )
        self.assertEqual(result["status"], TaskStatus.SUCCEEDED.value, result)
        self.assertEqual(result["output"], "[REDACTED]")
        self.assertEqual(len(transport.requests), 1)
        self.assertNotIn(KEY, repr(engine.store.list_events()))

    def test_openrouter_rejects_scope_paid_fallback_and_unknown_access_before_http(self):
        transport = Mock()
        adapter = OpenRouterAdapter(transport=transport)
        os.environ["OPENROUTER_API_KEY"] = KEY
        for model in (PAID, "openrouter/free", "openrouter/auto"):
            self.assertIs(adapter.execute(replace(self.req, model=model), None).error_kind, ErrorKind.PAID_API)
            with self.assertRaises(ValueError):
                adapter.validate_model_selection(model, None)
        self.assertIs(adapter.execute(replace(self.req, allow_paid_api_fallback=True), None).error_kind,
                      ErrorKind.PAID_API)
        self.assertIs(adapter.execute(replace(self.req, permission_scope=PermissionScope.WORKSPACE_WRITE), None).error_kind,
                      ErrorKind.PROCESS_ERROR)
        self.assertIs(adapter.execute(replace(self.req, env_overrides={"OPENROUTER_API_KEY": KEY}), None).error_kind,
                      ErrorKind.PROCESS_ERROR)
        probe = Mock(return_value=OpenRouterAccess(True, "free", True))
        blocked = OpenRouterAdapter(transport=transport, access_probe=probe)
        self.assertIs(blocked.execute(replace(self.req, model=FREE), None).error_kind, ErrorKind.PAID_API)
        probe.assert_called_once_with(FREE)
        del os.environ["OPENROUTER_API_KEY"]
        self.assertIs(adapter.execute(self.req, None).error_kind, ErrorKind.AUTH_REQUIRED)
        transport.assert_not_called()

    def test_openrouter_paid_requires_verified_enforced_nonresetting_key_cap(self):
        os.environ["OPENROUTER_API_KEY"] = KEY
        for invalid in (None, 0, -1, True, "1", float("nan"), float("inf")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                OpenRouterAdapter(allow_paid_api=True, budget_cap_usd=invalid)
        req = replace(self.req, model=PAID)
        self.assertIs(OpenRouterAdapter(budget_cap_usd=1).execute(req, None).error_kind, ErrorKind.PAID_API)
        for changes in ({"limit": None}, {"limit": 1.01}, {"limit_remaining": 0},
                        {"include_byok_in_limit": False}, {"limit_reset": "monthly"}):
            with self.subTest(changes=changes):
                transport = Transport(Response({"data": LIMIT | changes}, 200))
                adapter = OpenRouterAdapter(allow_paid_api=True, budget_cap_usd=1, transport=transport)
                result = adapter.execute(req, None)
                self.assertIs(result.error_kind, ErrorKind.PAID_API)
                self.assertTrue(result.raw_metadata["admission_denied"])
                self.assertEqual([request.full_url for request, _ in transport.requests], [ENDPOINT + "/key"])
        transport = Transport(Response({"data": LIMIT, "key": KEY}, 200), Response(completion(PAID, cost=0.02), 200))
        adapter = OpenRouterAdapter(allow_paid_api=True, budget_cap_usd=1, transport=transport)
        billing = Mock(return_value=None)
        self.assertTrue(adapter.execute(replace(req, billing_check=billing), None).ok)
        self.assertEqual(billing.call_args.args[0].billing.mode, "paid_api")
        key_req, completion_req = [request for request, _ in transport.requests]
        self.assertEqual((key_req.get_method(), key_req.full_url), ("GET", ENDPOINT + "/key"))
        self.assertEqual((completion_req.get_method(), completion_req.full_url), ("POST", ENDPOINT + "/chat/completions"))
        provider = json.loads(completion_req.data)["provider"]
        self.assertFalse(provider["allow_fallbacks"])
        self.assertTrue(provider["require_parameters"])
        self.assertGreater(provider["max_price"]["prompt"], 0)
        self.assertEqual(provider["max_price"]["prompt"], provider["max_price"]["completion"])
        self.assertEqual(provider["max_price"]["request"], 0)
        self.assertEqual(provider["max_price"]["image"], 0)
        refused = Transport(Response({"data": LIMIT}, 200), Response(completion(PAID, cost=0.71), 200))
        adapter = OpenRouterAdapter(allow_paid_api=True, budget_cap_usd=1, transport=refused)
        self.assertIs(adapter.execute(req, None).error_kind, ErrorKind.PAID_API)
        self.assertIs(adapter.execute(req, None).error_kind, ErrorKind.PAID_API)
        self.assertEqual(len(refused.requests), 2)

    def test_openrouter_redirect_invalid_oversized_and_paid_responses(self):
        os.environ["OPENROUTER_API_KEY"] = KEY
        req = replace(self.req, model=FREE)
        for status, body, expected in (
            (302, KEY.encode(), ErrorKind.PROCESS_ERROR), (429, KEY.encode(), ErrorKind.QUOTA_EXHAUSTED),
            (200, b"?" * 513, ErrorKind.PROCESS_ERROR), (200, {"error": KEY}, ErrorKind.PROCESS_ERROR),
            (200, completion(PAID, KEY), ErrorKind.PAID_API),
            (200, completion(text=KEY, cost=0.001), ErrorKind.PAID_API),
        ):
            with self.subTest(status=status, expected=expected):
                response = Response(body, status)
                transport = Transport(response)
                adapter = OpenRouterAdapter(transport=transport, max_response_bytes=512)
                result = adapter.execute(req, None)
                self.assertIs(result.error_kind, expected)
                self.assertNotIn(KEY, repr(result))
                self.assertEqual(len(transport.requests), 1)
                self.assertEqual(response.read_sizes, [513] if status == 200 else [])
                if expected is ErrorKind.PAID_API:
                    self.assertIs(adapter.execute(req, None).error_kind, ErrorKind.PAID_API)
                    self.assertEqual(len(transport.requests), 1)

    def test_openrouter_default_transport_uses_verified_tls_and_never_reissues_redirect(self):
        from urllib.request import Request
        peer = Mock()
        peer.__enter__ = Mock(return_value=peer)
        peer.__exit__ = Mock(return_value=False)
        peer.dup.return_value = peer
        connection = Mock()
        response = Mock(status=302)
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        connection.getresponse.return_value = response
        real_context = ssl.SSLContext

        tls_client = Mock()

        def tls(protocol):
            configured = real_context(protocol)
            self.assertTrue(configured.check_hostname)
            self.assertEqual(configured.verify_mode, ssl.CERT_REQUIRED)
            return tls_client

        with patch("oksoko.adapters.openrouter.socket.getaddrinfo", return_value=[
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.0.2.1", 443))
        ]) as lookup, patch("oksoko.adapters.openrouter.socket.socket", return_value=peer), patch(
            "oksoko.adapters.openrouter.ssl.SSLContext", side_effect=tls
        ) as context, patch("oksoko.adapters.openrouter.http.client.HTTPConnection", return_value=connection) as http:
            with _open_response(Request(ENDPOINT + "/chat/completions", data=b"{}"), timeout=2) as opened:
                self.assertIs(opened, response)
        lookup.assert_called_once_with("openrouter.ai", 443, type=socket.SOCK_STREAM)
        http.assert_called_once_with("openrouter.ai", 443)
        self.assertIs(connection.auto_open, False)
        # The TLS configuration and wire request are independent of redirect headers.
        context.assert_called_once_with(ssl.PROTOCOL_TLS_CLIENT)
        tls_client.load_default_certs.assert_called_once_with()
        tls_client.wrap_socket.assert_called_once_with(peer, server_hostname="openrouter.ai")
        connection.request.assert_called_once_with("POST", "/api/v1/chat/completions", b"{}", {})
        peer.connect.assert_called_once_with(("192.0.2.1", 443))

    def test_aider_discovery_and_paid_env_denial(self):
        binary = self.aider_binary(self.home)
        platform = Mock(os_family="windows" if os.name == "nt" else "linux")
        platform.candidate_bin_dirs.return_value = [self.home]

        def version(argv, *, cwd, timeout, max_output_bytes):
            self.assertEqual(argv, [str(binary), "--config", os.devnull, "--version"])
            self.assertEqual(list(cwd.iterdir()), [])
            self.assertNotEqual(cwd, self.project)
            self.assertEqual((timeout, max_output_bytes), (5, 4096))
            return 0, "aider 0.88.0", ""

        with patch("oksoko.adapters.base.get_platform", return_value=platform), patch(
            "oksoko.adapters.aider.run_probe_cmd", side_effect=version,
        ):
            discovery = AiderAdapter().discover_for(self.project)
        self.assertEqual(discovery.binary_path, str(binary))
        self.assertEqual(discovery.version, "0.88.0")
        self.assertFalse(discovery.healthy)
        self.aider_binary()
        probe = Mock(return_value=ACCESS)
        adapter = AiderAdapter(model=LOCAL, access_probe=probe)
        runner = Mock()
        for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "GEMINI_API_KEY",
                    "DEEPSEEK_API_KEY", "lower_api_key", "GOOGLE_APPLICATION_CREDENTIALS"):
            with self.subTest(key=key), patch.dict(os.environ, {key: KEY}):
                self.assertEqual(adapter.discover().billing.mode, "paid_api")
                self.assertIs(adapter.execute(self.req, runner).error_kind, ErrorKind.PAID_API)
            self.assertIs(adapter.execute(replace(self.req, env_overrides={key: KEY}), runner).error_kind,
                          ErrorKind.PAID_API)
        probe.assert_not_called()
        runner.run.assert_not_called()

    def test_aider_refuses_implicit_config_and_rechecks_at_launch(self):
        self.aider_binary()
        probe = Mock(return_value=ACCESS)
        adapter = AiderAdapter(model=LOCAL, access_probe=probe)
        runner = Mock()
        config = self.worktree / ".env"
        config.write_text("OPENAI_API_KEY=fixture\n")
        self.assertIs(adapter.execute(self.req, runner).error_kind, ErrorKind.AUTH_REQUIRED)
        probe.assert_not_called()
        runner.run.assert_not_called()
        config.unlink()

        def run(_argv, **kwargs):
            config.touch()
            kwargs["launch_check"]()
            self.fail("Launch must fail after an implicit config appears")

        runner.run.side_effect = run
        self.assertIs(adapter.execute(self.req, runner).error_kind, ErrorKind.AUTH_REQUIRED)

    def test_aider_commands_read_only_and_isolated_write(self):
        binary = self.aider_binary()
        adapter = AiderAdapter(model=LOCAL, access_probe=Mock(return_value=ACCESS))
        model_flags = [argv_flag for option in ("--model", "--weak-model", "--editor-model")
                       for argv_flag in (option, LOCAL)]
        argv = adapter.build_command(self.req)
        self.assertEqual(argv[0], str(binary))
        self.assertIn("--dry-run", argv)
        self.assertEqual(argv[argv.index("--chat-mode") + 1], "ask")
        self.assertIn("--no-auto-commits", argv)
        self.assertNotIn("--yes-always", argv)
        self.assertEqual(argv[argv.index("--model"):argv.index("--model") + 6], model_flags)
        write = replace(self.req, permission_scope=PermissionScope.WORKSPACE_WRITE)
        for invalid in (write, replace(write, isolated_worktree=self.project),
                        replace(write, isolated_worktree=self.worktree, working_dir=self.project)):
            with self.assertRaisesRegex(ValueError, "isolated worktree"):
                adapter.build_command(invalid)
        directory = self.worktree / "nested"
        directory.mkdir()
        (self.worktree / ".git").touch()
        argv = adapter.build_command(replace(write, working_dir=directory, isolated_worktree=self.worktree))
        self.assertIn("--no-auto-commits", argv)
        self.assertIn("--yes-always", argv)
        self.assertNotIn("--dry-run", argv)
        self.assertNotIn("--chat-mode", argv)
        for prompt in ("/run something", "\0", ""):
            with self.assertRaises(ValueError):
                adapter.build_command(replace(self.req, prompt=prompt))

    def test_aider_write_launch_binds_only_the_isolated_worktree_writable(self):
        binary = self.aider_binary()
        (self.worktree / ".git").touch()
        adapter = AiderAdapter(model=LOCAL, access_probe=Mock(return_value=ACCESS))
        req = replace(self.req, permission_scope=PermissionScope.WORKSPACE_WRITE, isolated_worktree=self.worktree)
        runner = Mock()
        runner.run.return_value = ProcessResult(0, "done", "", False, False, 0, 1)
        with patch.object(ProcessRunner, "verify_readonly_sandbox", return_value="/usr/bin/bwrap"):
            self.assertTrue(adapter.execute(req, runner).ok)
        argv = runner.run.call_args.args[0]
        self.assertEqual(argv[0], "/usr/bin/bwrap")
        self.assertEqual(argv[argv.index("--ro-bind"):][:3], ["--ro-bind", "/", "/"])
        self.assertEqual(argv[argv.index("--bind"):][:3], ["--bind", str(self.worktree), str(self.worktree)])
        self.assertEqual(argv.count("--bind"), 1)
        self.assertEqual(argv[argv.index("--") + 1], str(binary))
        self.assertIn("--yes-always", argv)
        runner.reset_mock()
        with patch.object(ProcessRunner, "verify_readonly_sandbox", side_effect=PlatformUnsupportedError("missing")):
            result = adapter.execute(req, runner)
        self.assertFalse(result.ok)
        self.assertTrue(result.raw_metadata["admission_denied"])
        runner.run.assert_not_called()

    @unittest.skipIf(os.name == "nt", "Uses a POSIX fixture executable")
    def test_aider_runner_redacts_before_output_truncation_and_omits_raw_logs(self):
        binary = self.aider_binary()
        binary.write_text(f"#!{sys.executable}\nimport os\nprint('x' * 18 + os.environ['DEEPSEEK_API_KEY'] + 'y' * 128)\n")
        os.environ["DEEPSEEK_API_KEY"] = KEY
        probe = Mock(return_value=ACCESS)
        adapter = AiderAdapter(model=LOCAL, access_probe=probe, credential_env_keys=("DEEPSEEK_API_KEY",))
        runner = ProcessRunner(self.root / "logs", max_output_bytes=64)
        chunks = Mock()
        result = adapter.execute(replace(self.req, log_name="aider"), runner, on_output_chunk=chunks)
        self.assertTrue(result.ok, result)
        self.assertTrue(result.output_text.endswith(OUTPUT_TRUNCATION_MARKER))
        self.assertIn("[REDACTED]", result.output_text)
        self.assertNotIn(KEY[:15], result.output_text)
        self.assertLessEqual(len(result.output_text.encode()), 64)
        self.assertNotIn(KEY, Path(result.log_path).read_text())
        chunks.assert_called_once_with("stdout", result.output_text)
        self.assertGreaterEqual(probe.call_count, 2)

    def test_aider_paid_backend_requires_both_allowlist_and_opt_in(self):
        self.aider_binary()
        os.environ["DEEPSEEK_API_KEY"] = KEY
        probe = Mock(return_value=AccountCLIAccess(True, "paid_api", True))
        runner = Mock(return_value=None)
        runner.run.return_value = ProcessResult(0, "done", "", False, False, 0, 1)
        args = {"model": "deepseek/example", "access_probe": probe, "credential_env_keys": ("DEEPSEEK_API_KEY",)}
        blocked = AiderAdapter(**args)
        self.assertIs(blocked.execute(self.req, runner).error_kind, ErrorKind.PAID_API)
        runner.run.assert_not_called()
        adapter = AiderAdapter(**args, allow_paid_api=True)
        result = adapter.execute(self.req, runner)
        self.assertTrue(result.ok, result)
        self.assertEqual(runner.run.call_args.kwargs["prepared_env"]["DEEPSEEK_API_KEY"], KEY)
