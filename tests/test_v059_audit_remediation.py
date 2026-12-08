"""Deterministic regressions for the v0.5.9 audit."""

import errno
import json
import multiprocessing
import os
from contextlib import contextmanager
from dataclasses import replace
from unittest.mock import MagicMock, patch

from oksoko import config
from oksoko.adapters.base import RunRequest
from oksoko.adapters.aider import AiderAdapter
from oksoko.adapters.gemini_cli import GeminiCLIAdapter
from oksoko.adapters.qwen import QwenCodeAdapter
from oksoko.auth_flow import AuthFlowService
from oksoko.config import load_global_config, update_global_config
from oksoko.platform import get_platform
from oksoko.web import PanelServer

if __package__:
    from .test_v057_auth_flow_and_api import FakeCLI, LocalStateCase
else:
    from test_v057_auth_flow_and_api import FakeCLI, LocalStateCase


def _update_retries(paths, begin, at_lock):
    original_lock = config.global_config_lock

    @contextmanager
    def signal_lock(paths):
        at_lock.set()
        with original_lock(paths):
            yield

    if not begin.wait(15):
        raise RuntimeError("First writer never started")
    with patch.object(config, "global_config_lock", signal_lock):
        update_global_config(paths, lambda current: replace(current, max_retries=4))


class AuditRemediationTests(LocalStateCase):
    def test_cross_process_config_update(self):
        paths = self.engine.paths
        ctx = multiprocessing.get_context("spawn")
        begin, at_lock = ctx.Event(), ctx.Event()
        child = ctx.Process(target=_update_retries, args=(paths, begin, at_lock))
        child.start()
        try:
            def add_profile(current):
                begin.set()
                self.assertTrue(at_lock.wait(15))
                current.auth_profiles["codex-team"] = {"provider": "codex", "config_root": str(self.root / "team")}
                return current

            saved = update_global_config(paths, add_profile)
            child.join(15)
            self.assertEqual(child.exitcode, 0)
            persisted = load_global_config(paths)
            self.assertEqual(persisted.auth_profiles, saved.auth_profiles)
            self.assertEqual(persisted.max_retries, 4)
        finally:
            if child.is_alive():
                child.terminate()
            child.join()

    def test_panel_handlers_use_locked_mutation(self):
        server = self.run_server(PanelServer)
        with patch("oksoko.web.update_global_config", wraps=update_global_config) as update:
            for url, body in (("/api/agents/fixture/toggle", {"enabled": False}),
                              ("/api/settings/runtime", {"max_retries": 3})):
                call = self.connection(*server.server_address, timeout=5)
                try:
                    call.request("POST", url, json.dumps(body), {
                        "Authorization": "Bearer " + server.token, "Origin": server.origin,
                        "Content-Type": "application/json",
                    })
                    with call.getresponse() as response:
                        self.assertEqual(response.status, 200, response.read())
                finally:
                    call.close()
            self.assertEqual(update.call_count, 2)
        saved = load_global_config(self.engine.paths)
        self.assertEqual((saved.disabled_adapters, saved.max_retries), (["fixture"], 3))

    def test_corrupt_private_panel_files(self):
        for name in ("panel_sessions.json", "panel_verified_agents.json"):
            path = self.engine.paths.state_dir / name
            path.write_text("{")
            path.chmod(0o600)
        server = self.run_server(PanelServer)
        self.assertEqual(server.sessions._sessions, {})
        self.assertEqual(server.onboarding._verified, {})

    def test_signin_thread_failure_releases_child_descriptors_and_locks(self):
        cli = FakeCLI()
        service = AuthFlowService(self.engine, spawner=cli)
        with patch.object(service, "_cleanup", wraps=service._cleanup) as cleanup:
            with patch("threading.Thread.start", side_effect=RuntimeError("thread unavailable")):
                with self.assertRaisesRegex(RuntimeError, "thread unavailable"):
                    service.start("codex")
            flow, = cleanup.call_args.args
        self.assertIsNone(flow.worker)
        self.assertIsNotNone(cli.processes[0].poll())
        self.assertEqual(service._flows, {})
        for fd in {flow.input_fd, flow.output_fd}:
            with self.assertRaises(OSError) as error:
                os.fstat(fd)
            self.assertEqual(error.exception.errno, errno.EBADF)
        for name in ("profile-codex", "slot-0"):
            with get_platform().directory_lock(self.engine.paths.locks_dir / "signin" / name):
                pass
        service.shutdown()

    def test_default_oauth_probes(self):
        with patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)}, clear=True):
            for adapter in (GeminiCLIAdapter(), QwenCodeAdapter()):
                with self.subTest(provider=adapter.name), patch.object(adapter, "_find_binary", return_value="cli"), patch.object(
                    adapter, "_probe_version", return_value="1.2.3"
                ):
                    directory = self.home / ("." + adapter.name)
                    directory.mkdir(mode=0o700)
                    settings = {"security": {"auth": {"selectedType": adapter.oauth_type}},
                                "billing": {"overageStrategy": "never"}}
                    (directory / "settings.json").write_text(json.dumps(settings))
                    (directory / "settings.json").chmod(0o600)
                    creds = directory / "oauth_creds.json"
                    self.assertFalse(adapter.discover().healthy)
                    creds.write_text(json.dumps({"access_token": "fixture-secret", "refresh_token": "fixture-refresh",
                                                 "expiry_date": 4102444800000}))
                    creds.chmod(0o600)
                    result = adapter.discover()
                    self.assertTrue(result.healthy, result.notes)
                    self.assertNotIn("fixture-", repr(result))
                    for key in ("GOOGLE_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY"):
                        with patch.dict(os.environ, {key: "fixture-secret"}):
                            self.assertFalse(adapter.discover().healthy)
                    if os.name == "posix":
                        creds.chmod(0o644)
                        self.assertFalse(adapter.discover().healthy)
                        creds.chmod(0o600)
                    with patch.dict(settings["security"]["auth"], {"selectedType": "api-key"}):
                        (directory / "settings.json").write_text(json.dumps(settings))
                        self.assertFalse(adapter.discover().healthy)
                    if adapter.name == "gemini":
                        with patch.dict(settings["billing"], {"overageStrategy": "always"}):
                            (directory / "settings.json").write_text(json.dumps(settings))
                            self.assertFalse(adapter.discover().healthy)
                    (directory / "settings.json").write_text(json.dumps(settings))
                    creds.write_text("[]")
                    self.assertFalse(adapter.discover().healthy)

    def test_default_aider_checks_and_pins_loopback_model(self):
        adapter = AiderAdapter()
        with patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)}, clear=True), patch.object(
            adapter, "_find_binary", return_value="aider"
        ), patch.object(adapter, "_probe_version", return_value="1.0"), patch(
            "oksoko.adapters.local_openai._open_ollama"
        ) as open_local:
            response = open_local.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b'{"models":[{"name":"local-model"}]}'
            self.assertFalse(adapter.discover().healthy)
            for url in ("http://example.com", "http://localhost@external", "http://[::1]"):
                with patch.dict(os.environ, {"OLLAMA_API_BASE": url}):
                    self.assertFalse(adapter.discover().healthy)
            open_local.assert_not_called()
            with patch.dict(os.environ, {"OLLAMA_API_BASE": "http://localhost:11434"}):
                result = adapter.discover()
                self.assertTrue(result.healthy, result.notes)
                self.assertEqual(result.profile.model, "ollama_chat/local-model")
                request = RunRequest("review", self.home)
                argv = adapter._launch_command(request, result, adapter._launch_env({}))
                for option in ("--model", "--weak-model", "--editor-model"):
                    self.assertEqual(argv[argv.index(option) + 1], "ollama_chat/local-model")
                args, kwargs = open_local.call_args
                self.assertEqual(args, ("http://127.0.0.1:11434/api/tags",))
                self.assertLessEqual(kwargs["timeout"], 2)
                with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "fixture"}):
                    self.assertFalse(adapter.discover().healthy)
                self.assertEqual(open_local.call_count, 1)
                response.read.return_value = b'{"models":[{"name":"remote:cloud"}]}'
                self.assertFalse(adapter.discover().healthy)
            with patch.dict(os.environ, {"OLLAMA_API_BASE": "http://localhost:8000/v1"}):
                def serve(url, *, timeout):
                    context = MagicMock()
                    reply = context.__enter__.return_value
                    reply.status = 200 if url.endswith("/v1/models") else 404
                    reply.read.return_value = b'{"data":[{"id":"local-model"}]}'
                    return context

                open_local.side_effect = serve
                result = adapter.discover()
                self.assertTrue(result.healthy, result.notes)
                argv = adapter._launch_command(request, result, adapter._launch_env({}))
                self.assertEqual(argv[argv.index("--model") + 1], "openai/local-model")
                self.assertEqual(argv[argv.index("--openai-api-base") + 1], "http://127.0.0.1:8000/v1")
