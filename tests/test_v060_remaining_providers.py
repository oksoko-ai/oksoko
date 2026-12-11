"""Deterministic SDK, billing, transport, and permission tests for the remaining providers."""

import io
import json
import os
import socket
import ssl
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.request import Request

from oksoko.adapters import (
    AccountCLIAccess, BaseAdapter, DeepSeekAccess, DeepSeekAdapter, GeminiAPIAccess, GeminiAPIAdapter,
    KimiCodeAdapter, RunRequest, AdapterRegistry, default_registry,
)
from oksoko.adapters.provider_catalog import discover_provider
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine, SubtaskSpec
from oksoko.models import CapabilitySupport, ErrorKind, Mode, PermissionScope, QuotaModelType, TaskStatus
from oksoko.platform import PlatformUnsupportedError
from oksoko.runner import OUTPUT_TRUNCATION_MARKER, ProcessResult

KEY = "fixture-key-with-no-known-prefix"
FREE = GeminiAPIAccess(True, "free", False)
PAID = DeepSeekAccess(True, "paid_api", False, 2, 1)
ACCOUNT = AccountCLIAccess(True, "subscription", False, version="0.23.5")


class Response(io.BytesIO):
    def __init__(self, body, status=200, encoding=None):
        super().__init__(body if isinstance(body, bytes) else json.dumps(body).encode())
        self.status = status
        self.encoding = encoding
        self.read_sizes = []

    def getheader(self, name, default=None):
        return self.encoding or default

    def read(self, size=-1):
        self.read_sizes.append(size)
        return super().read(size)


class Transport:
    def __init__(self, response):
        self.response = response
        self.requests = []

    @contextmanager
    def __call__(self, request, *, timeout, authorize_launch):
        authorize_launch(lambda: self.requests.append((request, timeout)))
        with self.response as response:
            yield response


def gemini_response(text="review complete"):
    return {
        "modelVersion": GeminiAPIAdapter.default_model,
        "candidates": [{"finishReason": "STOP", "content": {"role": "model", "parts": [
            {"text": "internal reasoning", "thought": True}, {"text": text},
        ]}}],
        "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 5},
    }


def deepseek_response(text="review complete"):
    return {
        "model": DeepSeekAdapter.default_model, "usage": {"prompt_tokens": 3, "completion_tokens": 5},
        "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
    }


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = self.root / "home"
        self.project = self.root / "project"
        self.worktree = self.root / "worktree"
        for path in (self.home, self.project, self.worktree):
            path.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home), "PATH": str(self.root),
            "DEEPSEEK_API_KEY": KEY, "GEMINI_API_KEY": KEY,
        }, clear=True))
        self.req = RunRequest("Review the project", self.worktree, project_root=self.project)
        self.kimi_binary = str(self.root / ("kimi.exe" if os.name == "nt" else "kimi"))

    def test_sdk_registry_catalog_and_ui_parity(self):
        executable_lookup = self.enterContext(patch.object(KimiCodeAdapter, "_find_binary", return_value=self.kimi_binary))
        version = self.enterContext(patch.object(KimiCodeAdapter, "_probe_version", return_value="0.23.5"))
        registry = default_registry()
        executable_lookup.assert_called_once()
        version.assert_not_called()
        ui = (Path(__file__).resolve().parents[1] / "src/oksoko/ui/static/js/views/agents.js").read_text()
        display_names = ui.split("const displayNames = {", 1)[1].split("};", 1)[0]
        for kind, catalog_id, ui_label in (
            (KimiCodeAdapter, "kimi-code", 'kimi: "Kimi Code"'),
            (DeepSeekAdapter, "deepseek", 'deepseek: "DeepSeek"'),
            (GeminiAPIAdapter, "gemini-api-free-tier", '"gemini-api": "Gemini API"'),
        ):
            with self.subTest(provider=kind.name):
                adapter = registry.get(kind.name)
                self.assertIsInstance(adapter, BaseAdapter)
                self.assertIs(type(adapter), kind)
                self.assertTrue(registry.explicit_dispatch_only(kind.name))
                desc = registry.validate_adapter(kind.name)
                self.assertTrue(desc["valid"])
                self.assertEqual(desc["contract_version"], "1.0")
                self.assertEqual(adapter.quota_model, QuotaModelType.UNKNOWN)
                self.assertFalse(registry.safe_discover(kind.name).healthy)
                catalog = discover_provider(catalog_id)
                self.assertEqual(catalog.descriptor.managed_adapter, kind.name)
                self.assertFalse(catalog.execution_allowed)
                self.assertFalse(catalog.automatic_routing)
                self.assertIn(ui_label, display_names)
                self.assertEqual(registry.is_in_process_openai(kind.name), kind is not KimiCodeAdapter)
                self.assertEqual(adapter.capabilities().file_editing is CapabilitySupport.SUPPORTED,
                                 kind is KimiCodeAdapter)

    def test_gemini_free_scope_request_and_launch_fence(self):
        for scope in (PermissionScope.CHAT_ONLY, PermissionScope.READ_ONLY):
            transport = Transport(Response(gemini_response()))
            probe = Mock(return_value=FREE)
            launch = Mock(side_effect=lambda send: send())
            chunks = Mock()
            adapter = GeminiAPIAdapter(access_probe=probe, transport=transport)
            result = adapter.execute(replace(self.req, permission_scope=scope,
                                             authorize_in_process_launch=launch), None, on_output_chunk=chunks)
            self.assertTrue(result.ok)
            self.assertEqual(result.output_text, "review complete")
            self.assertEqual(result.raw_metadata, {"usage_tokens": 8})
            launch.assert_called_once()
            chunks.assert_called_once_with("stdout", "review complete")
            self.assertEqual([call.args for call in probe.call_args_list], [(adapter.default_model, KEY)] * 2)
            request, timeout = transport.requests[0]
            self.assertLessEqual(timeout, 60)
            self.assertEqual(request.full_url, "https://generativelanguage.googleapis.com/v1beta/models/"
                                               f"{adapter.default_model}:generateContent")
            self.assertEqual(dict(request.header_items())["X-goog-api-key"], KEY)
            self.assertNotIn(KEY, request.full_url)
            self.assertEqual(json.loads(request.data)["generationConfig"]["maxOutputTokens"], 4096)

    def test_gemini_explicit_managed_dispatch_records_authorized_redacted_result(self):
        transport = Transport(Response(gemini_response(KEY)))
        adapter = GeminiAPIAdapter(transport=transport, access_probe=Mock(return_value=FREE))
        engine = OksokoEngine(paths=resolve_paths(self.root / "state"), registry=AdapterRegistry([adapter]))
        project = engine.init_project(self.project, allowed_providers=[adapter.name])
        parent = engine.store.create_director_session(
            project.project_id, "fixture-director", Mode.TEAM, permission_scope=PermissionScope.WORKSPACE_WRITE,
        )
        self.addCleanup(engine.store.release_session, parent.session_id)
        result = engine.delegate_subtask(
            project_path=self.project, parent_session_id=parent.session_id, parent_fencing_token=parent.fencing_token,
            parent_task_id=None, spec=SubtaskSpec(description="Review the project", provider=adapter.name,
                                                  timeout_seconds=5),
        )
        self.assertEqual(result["status"], TaskStatus.SUCCEEDED.value, result)
        self.assertEqual(result["output"], "[REDACTED]")
        self.assertEqual(len(transport.requests), 1)
        self.assertNotIn(KEY, repr(engine.store.list_events()))

    def test_paid_and_unknown_evidence_blocks_before_transport(self):
        for kind in (DeepSeekAdapter, GeminiAPIAdapter):
            for options, probe in (
                ({}, None),
                ({}, Mock(return_value=PAID)),
                ({"allow_paid_api": True, "budget_cap_usd": 2}, Mock(return_value=None)),
                ({"allow_paid_api": True, "budget_cap_usd": 2}, Mock(return_value=replace(PAID, overage_enabled=True))),
                ({"allow_paid_api": True, "budget_cap_usd": 2}, Mock(return_value=replace(PAID, budget_cap_usd=3))),
                ({"allow_paid_api": True, "budget_cap_usd": 2}, Mock(return_value=replace(PAID, remaining_budget_usd=0))),
                ({"allow_paid_api": True, "budget_cap_usd": 2}, Mock(return_value=replace(PAID, authenticated=None))),
                ({"allow_paid_api": True, "budget_cap_usd": 2}, Mock(return_value=replace(PAID, budget_cap_usd=None))),
                ({}, Mock(return_value=replace(FREE, overage_enabled=None))),
                ({}, Mock(side_effect=ValueError(KEY))),
            ):
                with self.subTest(provider=kind.name, options=options, probe=probe):
                    transport = Mock()
                    result = kind(access_probe=probe, transport=transport, **options).execute(self.req, None)
                    self.assertFalse(result.ok)
                    self.assertTrue(result.raw_metadata["admission_denied"])
                    self.assertNotIn(KEY, repr(result))
                    transport.assert_not_called()
            with self.assertRaises(ValueError):
                kind(allow_paid_api=True)
            with self.assertRaises(ValueError):
                kind(allow_paid_api=True, budget_cap_usd=float("inf"))

    def test_paid_opt_in_requires_its_verified_cap_at_send_time(self):
        for kind, body in ((DeepSeekAdapter, deepseek_response()), (GeminiAPIAdapter, gemini_response())):
            with self.subTest(provider=kind.name):
                transport = Transport(Response(body))
                adapter = kind(allow_paid_api=True, budget_cap_usd=2, access_probe=Mock(return_value=PAID),
                               transport=transport)
                self.assertTrue(adapter.execute(self.req, None).ok)
                if kind is DeepSeekAdapter:
                    request, _ = transport.requests[0]
                    self.assertEqual(request.full_url, "https://api.deepseek.com/chat/completions")
                    self.assertEqual(dict(request.header_items())["Authorization"], f"Bearer {KEY}")
                    self.assertEqual(json.loads(request.data)["max_tokens"], 4096)
                transport = Transport(Response(body))
                probe = Mock(side_effect=[PAID, replace(PAID, overage_enabled=True)])
                adapter = kind(allow_paid_api=True, budget_cap_usd=2, access_probe=probe, transport=transport)
                result = adapter.execute(self.req, None)
                self.assertEqual(result.error_kind, ErrorKind.PAID_API)
                self.assertTrue(result.raw_metadata["admission_denied"])
                self.assertEqual(transport.requests, [])

    def test_prelaunch_denials_and_billing_hold(self):
        transport = Mock()
        adapter = GeminiAPIAdapter(transport=transport, access_probe=Mock(return_value=FREE))
        for req in (replace(self.req, permission_scope=PermissionScope.WORKSPACE_WRITE),
                    replace(self.req, allow_paid_api_fallback=True),
                    replace(self.req, billing_check=lambda _: KEY),
                    replace(self.req, model="gemini-2.5-pro"),
                    replace(self.req, env_overrides={"GEMINI_API_KEY": "override"})):
            result = adapter.execute(req, None)
            self.assertFalse(result.ok)
            self.assertNotIn(KEY, repr(result))
        transport.assert_not_called()
        paid = {**gemini_response(), "billing_mode": "paid_api"}
        adapter = GeminiAPIAdapter(access_probe=Mock(return_value=FREE), transport=Transport(Response(paid)))
        self.assertEqual(adapter.execute(self.req, None).error_kind, ErrorKind.PAID_API)
        self.assertFalse(adapter.discover().healthy)

    def test_timeout_cancellation_and_key_rotation_prevent_launch(self):
        transport = Mock(side_effect=TimeoutError(KEY))
        adapter = GeminiAPIAdapter(transport=transport, access_probe=Mock(return_value=FREE))
        result = adapter.execute(replace(self.req, timeout_seconds=2), None)
        self.assertEqual(result.error_kind, ErrorKind.TIMEOUT)
        self.assertNotIn(KEY, repr(result))
        self.assertLessEqual(transport.call_args.kwargs["timeout"], 2)

        canceled = adapter.execute(self.req, None, is_canceled_fn=lambda: True)
        self.assertEqual(canceled.error_kind, ErrorKind.CANCELED)
        self.assertEqual(transport.call_count, 1)

        @contextmanager
        def rotating_transport(request, *, timeout, authorize_launch):
            with patch.dict(os.environ, {"GEMINI_API_KEY": "rotated-fixture-key"}):
                authorize_launch(send)
                yield Response(gemini_response())

        send = Mock()
        adapter = GeminiAPIAdapter(transport=rotating_transport, access_probe=Mock(return_value=FREE))
        result = adapter.execute(self.req, None)
        self.assertEqual(result.error_kind, ErrorKind.PAID_API)
        self.assertTrue(result.raw_metadata["admission_denied"])
        send.assert_not_called()

    def test_redirect_content_encoding_and_oversized_response_rejected(self):
        for kind, access, options in (
            (DeepSeekAdapter, PAID, {"allow_paid_api": True, "budget_cap_usd": 2}),
            (GeminiAPIAdapter, FREE, {}),
        ):
            for response, reads in (
                (Response({"redirect": f"https://untrusted.invalid/{KEY}"}, 307), []),
                (Response(b"compressed", encoding="gzip"), []),
                (Response(b"x" * 100), [33]),
            ):
                with self.subTest(provider=kind.name, status=response.status, reads=reads):
                    transport = Transport(response)
                    result = kind(access_probe=Mock(return_value=access), transport=transport,
                                  max_response_bytes=32, **options).execute(self.req, None)
                    self.assertEqual(result.error_kind, ErrorKind.PROCESS_ERROR)
                    self.assertEqual(response.read_sizes, reads)
                    self.assertEqual(len(transport.requests), 1)
                    self.assertNotIn(KEY, repr(result))

    def test_direct_https_pins_dns_sni_and_verified_tls_for_both_providers(self):
        os.environ.update(HTTPS_PROXY="http://untrusted.invalid", SSLKEYLOGFILE="/invalid/path")
        for kind in (DeepSeekAdapter, GeminiAPIAdapter):
            with self.subTest(provider=kind.name):
                adapter = kind()
                peer = Mock()
                peer.__enter__ = Mock(return_value=peer)
                peer.__exit__ = Mock()
                peer.dup.return_value = peer
                connection = Mock()
                response = Response(b"", status=302)
                connection.getresponse.return_value = response
                original = ssl.SSLContext
                tls_client = Mock()

                def tls(protocol):
                    context = original(protocol)
                    self.assertTrue(context.check_hostname)
                    self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
                    return tls_client

                with (
                    patch("oksoko.adapters._pinned_https.socket.getaddrinfo", return_value=[
                        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.0.2.1", 443)),
                    ]) as lookup,
                    patch("oksoko.adapters._pinned_https.socket.socket", return_value=peer),
                    patch("oksoko.adapters._pinned_https.ssl.SSLContext", side_effect=tls),
                    patch("oksoko.adapters._pinned_https.http.client.HTTPConnection", return_value=connection) as http,
                ):
                    with adapter._open_response(Request(f"https://{kind.host}/exact", data=b"{}"), timeout=2,
                                                authorize_launch=lambda send: send()) as opened:
                        self.assertIs(opened, response)
                    with self.assertRaises(ValueError):
                        with adapter._open_response(Request("https://evil.invalid/exact"), timeout=2,
                                                    authorize_launch=None):
                            self.fail("Unpinned origin connected")
                lookup.assert_called_once_with(kind.host, 443, type=socket.SOCK_STREAM)
                http.assert_called_once_with(kind.host, 443)
                self.assertFalse(connection.auto_open)
                tls_client.load_default_certs.assert_called_once_with()
                tls_client.wrap_socket.assert_called_once_with(peer, server_hostname=kind.host)
                connection.request.assert_called_once_with("POST", "/exact", b"{}", {})

    def test_secret_redacted_before_display_truncation_and_from_prompt(self):
        body = gemini_response("x" * 83 + KEY + "y" * 200)
        transport = Transport(Response(body))
        chunks = Mock()
        with patch("oksoko.adapters._verified_api.DEFAULT_MAX_OUTPUT_BYTES", 128):
            result = GeminiAPIAdapter(access_probe=Mock(return_value=FREE), transport=transport).execute(
                replace(self.req, prompt=f"Echo {KEY}"), None, on_output_chunk=chunks,
            )
        self.assertTrue(result.ok)
        self.assertIn("[REDACTED]", result.output_text)
        self.assertTrue(result.output_text.endswith(OUTPUT_TRUNCATION_MARKER))
        self.assertNotIn(KEY[:8], repr(result))
        self.assertNotIn(KEY, transport.requests[0][0].data.decode())
        chunks.assert_called_once_with("stdout", result.output_text)

    @unittest.skipIf(os.name == "nt", "POSIX private-file fixture")
    def test_kimi_default_probe_recognizes_local_oauth_without_admitting_it(self):
        # Keep keys for the HTTP tests out of the CLI environment.
        os.environ.pop("DEEPSEEK_API_KEY")
        os.environ.pop("GEMINI_API_KEY")
        directory = self.home / ".kimi"
        directory.mkdir(mode=0o700)
        path = directory / "oauth_creds.json"
        path.write_text(json.dumps({"access_token": KEY, "refresh_token": "private-refresh",
                                   "expires_at": 4_000_000_000}))
        path.chmod(0o600)
        adapter = KimiCodeAdapter()
        with (
            patch.object(adapter, "_find_binary", return_value=self.kimi_binary),
            patch("oksoko.adapters.kimi.run_probe_cmd", return_value=(0, "kimi, version 0.23.5", KEY)) as probe,
        ):
            found = adapter.discover()
            self.assertIs(found.authenticated, True)
            self.assertFalse(found.healthy)
            self.assertEqual(found.billing.mode, "unknown")
            self.assertIsNone(found.billing.account_evidence)
            self.assertEqual(probe.call_args.args[0], [self.kimi_binary, "--version"])
            self.assertNotIn(KEY, repr(found))
            path.rename(directory / "credentials.json")
            self.assertIs(adapter.discover().authenticated, True)
            (directory / "credentials.json").chmod(0o644)
            self.assertIsNone(adapter.discover().authenticated)
            (directory / "credentials.json").chmod(0o600)
            path.symlink_to(directory / "credentials.json")
            self.assertIsNone(adapter.discover().authenticated)
            path.unlink()
            nested = directory / "credentials"
            nested.mkdir(mode=0o755)
            (directory / "credentials.json").rename(nested / "kimi-code.json")
            found = adapter.discover()
            self.assertIs(found.authenticated, True)
            self.assertFalse(found.healthy)
            runner = Mock()
            for env_key in ("KIMI_API_KEY", "MOONSHOT_API_KEY", "OPENAI_API_KEY"):
                with patch.dict(os.environ, {env_key: KEY}):
                    result = adapter.execute(self.req, runner)
                self.assertEqual(result.error_kind, ErrorKind.PAID_API)
                self.assertNotIn(KEY, repr(result))
            runner.run.assert_not_called()

    def test_kimi_read_only_chat_and_write_sandbox(self):
        os.environ.pop("DEEPSEEK_API_KEY")
        os.environ.pop("GEMINI_API_KEY")
        adapter = KimiCodeAdapter(access_probe=Mock(return_value=ACCOUNT))
        self.enterContext(patch.object(adapter, "_find_binary", return_value=self.kimi_binary))
        sandbox = self.enterContext(patch("oksoko.adapters.kimi.ProcessRunner.verify_readonly_sandbox",
                                          return_value="/usr/bin/bwrap"))
        runner = Mock()

        def run(argv, **kwargs):
            kwargs["launch_check"]()
            self.assertFalse(kwargs["retain_raw_output"])
            self.assertIsNotNone(kwargs["on_start"])
            return ProcessResult(
                0, '{"role":"assistant","content":"result\\naccess_token=private-fixture-secret"}\n'
                   '{"type":"session.resume_hint","session_id":"private-session"}',
                "", False, False, 0.1, 1,
            )

        runner.run.side_effect = run
        read = adapter.execute(self.req, runner)
        self.assertTrue(read.ok)
        self.assertNotIn("private-fixture-secret", read.output_text)
        self.assertIsNone(read.provider_session_id)
        self.assertNotIn("--bind", runner.run.call_args.args[0])
        self.assertEqual(runner.run.call_args.args[0][0], "/usr/bin/bwrap")

        (self.home / ".kimi").mkdir(mode=0o700)
        inside_home = self.home / "project"
        inside_home.mkdir()
        self.assertTrue(adapter.execute(replace(self.req, working_dir=inside_home), runner).ok)
        (inside_home / ".kimi").mkdir()
        self.assertFalse(adapter.execute(replace(self.req, working_dir=inside_home), runner).ok)

        self.assertTrue(adapter.execute(replace(self.req, permission_scope=PermissionScope.CHAT_ONLY), runner).ok)
        argv = runner.run.call_args.args[0]
        self.assertEqual(argv[argv.index("--chdir") + 1], "/dev/shm/skills")

        write = replace(self.req, permission_scope=PermissionScope.WORKSPACE_WRITE)
        runner.reset_mock()
        self.assertFalse(adapter.execute(write, runner).ok)
        self.assertFalse(adapter.execute(replace(write, isolated_worktree=self.project), runner).ok)
        self.assertFalse(adapter.execute(replace(write, isolated_worktree=self.worktree), runner).ok)
        runner.run.assert_not_called()
        git_dir = self.project / ".git" / "worktrees" / "worker"
        git_dir.mkdir(parents=True)
        (git_dir / "commondir").write_text("../..\n")
        (git_dir / "gitdir").write_text(str(self.worktree / ".git"))
        (self.worktree / ".git").write_text(f"gitdir: {git_dir}\n")
        self.assertTrue(adapter.execute(replace(write, isolated_worktree=self.worktree), runner).ok)
        argv = runner.run.call_args.args[0]
        index = argv.index("--bind")
        self.assertEqual(argv[index:index + 3], ["--bind", str(self.worktree), str(self.worktree)])
        runner.reset_mock()
        sandbox.side_effect = PlatformUnsupportedError("unavailable")
        self.assertFalse(adapter.execute(self.req, runner).ok)
        runner.run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
