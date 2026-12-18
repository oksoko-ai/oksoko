"""Offline regression tests for official sign-in and the Phase 1A control APIs."""

from __future__ import annotations

import gc
import http.client
import json
import os
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime
from http.cookies import SimpleCookie
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.auth_broker import _SigninBroker, _descriptor
from oksoko.auth_flow import AuthFlowError, AuthFlowService, acknowledge_profile_billing, create_clean_profile
from oksoko.auth_profiles import AuthProfileError
from oksoko.billing import BillingEvidence
from oksoko.cli import main
from oksoko.config import load_global_config, resolve_paths
from oksoko.core import OksokoEngine
from oksoko.models import Availability, QuotaSnapshot, QuotaWindow, TaskStatus
from oksoko.platform import get_platform
from oksoko.web import AccessPairingManager, PanelServer

SIGNIN = "/api/agents/signin"
PAIR_CODE = "/api/access/pair-code"
PAIR = "/api/access/pair"
SESSION = "/api/auth/session"
LOGOUT = "/api/auth/logout"
AGENTS = "/api/agents/status"
BILLING_ACK = "/api/agents/billing-ack"
CREATE_PROFILE = "/api/agents/profiles/create-clean"
REMOTE = "https://panel.fixture.internal:8443"
DEVICE_CODE = "AB12-CD345"
CODEX_URL = "https://auth.openai.com/device"
FLOW_FIELDS = {"flow_id", "state", "url", "code", "expires_at"}
WAIT_FOR_INPUT = "sys.stdin.readline()\n"
HOLD = "time.sleep(60)\n"
TCPConnection = http.client.HTTPConnection


# The injected spawner receives the production argv and process options. Only
# the executable is substituted, so the child uses the service's PTY and session.
class FakeCLI:
    def __init__(self, output="", action=WAIT_FOR_INPUT):
        self.script = f"import os, signal, subprocess, sys, time\nprint({output!r}, flush=True)\n{action}"
        self.calls = []
        self.processes = []

    def __call__(self, argv, **options):
        self.calls.append((argv, options))
        child = subprocess.Popen([sys.executable, "-u", "-c", self.script], **options)
        self.processes.append(child)
        return child


class LocalStateCase(unittest.TestCase):
    def setUp(self):
        native_windows = os.name == "nt"
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(
            dir=os.environ.get("LOCALAPPDATA") if native_windows else None,
            ignore_cleanup_errors=native_windows,
        ))).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home),
            "LOCALAPPDATA": str(self.home / "AppData" / "Local"),
            "OKSOKO_MANAGED": "", "OKSOKO_MANAGED_ROLE": "",
        }))
        (self.home / "AppData" / "Local").mkdir(parents=True)
        self.worker = FakeAdapter("fixture", quota_snapshot=self.quota(0))
        state_base = self.root / "state"
        if native_windows:
            get_platform().ensure_private_directory(state_base)
        paths = resolve_paths(state_base)
        self.engine = OksokoEngine(paths=paths, registry=AdapterRegistry([self.worker]))
        if native_windows:
            self.addCleanup(self.release_engine)

    def release_engine(self):
        self.engine = None
        gc.collect()

    @staticmethod
    def quota(remaining):
        return QuotaSnapshot(
            "fixture", Availability.AVAILABLE if remaining else Availability.EXHAUSTED,
            confidence="high", source="fixture", account_scope="fixture-account",
            windows=(QuotaWindow("fixture", remaining_pct=remaining),),
        )

    def wait_for(self, check, *, timeout=5):
        deadline = time.monotonic() + timeout
        while True:
            value = check()
            if value:
                return value
            if time.monotonic() >= deadline:
                self.fail(f"Timed out waiting for {check.__name__}")
            time.sleep(0.01)

    def wait_for_flow(self, status, predicate):
        last = {}

        def expected_flow():
            nonlocal last
            last = status()
            return last if predicate(last) else None

        try:
            return self.wait_for(expected_flow)
        except AssertionError as exc:
            self.fail(f"{exc}. Last flow response: {last}")

    def assert_flow(self, flow, state, *, url=None, code=None, api=False):
        self.assertEqual(set(flow), FLOW_FIELDS | ({"result"} if api else set()))
        if api:
            result = flow["result"]
            self.assertEqual(set(result), {"signed_in", "admitted", "code", "message"})
            self.assertIs(type(result["signed_in"]), bool)
            self.assertIs(type(result["admitted"]), bool)
            self.assertTrue(result["message"])
        self.assertRegex(flow["flow_id"], r"^[0-9a-f]{32}$")
        self.assertIsNotNone(datetime.fromisoformat(flow["expires_at"]).utcoffset())
        self.assertEqual((flow["state"], flow["url"], flow["code"]), (state, url, code))

    def assert_flow_error(self, status, operation, *args, **kwargs):
        with self.assertRaises(AuthFlowError) as raised:
            operation(*args, **kwargs)
        self.assertEqual(raised.exception.status, status)

    def run_server(self, server_type, **kwargs):
        try:
            server = server_type(self.engine, **kwargs)
        except PermissionError:
            # Preserve HTTP serialization and handler dispatch in sandboxes
            # that disallow loopback sockets.
            def init_without_socket(server, address, handler):
                host, port = address
                socketserver.BaseServer.__init__(server, (host, port or 31357), handler)
                server.server_port = server.server_address[1]
                server.socket = Mock()

            with patch.object(socketserver.TCPServer, "__init__", init_without_socket):
                server = server_type(self.engine, **kwargs)
            self.enterContext(server)

            class InMemoryConnection(TCPConnection):
                def connect(self):
                    request = BytesIO()

                    def respond(_mode):
                        response = BytesIO()
                        peer = Mock()
                        peer.makefile.return_value = BytesIO(request.getvalue())
                        peer.sendall.side_effect = response.write
                        server.finish_request(peer, ("127.0.0.1", 0))
                        response.seek(0)
                        return response

                    self.sock = Mock()
                    self.sock.sendall.side_effect = request.write
                    self.sock.makefile.side_effect = respond

            self.connection = InMemoryConnection
            return server

        self.enterContext(server)
        self.connection = TCPConnection
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        return server

    @staticmethod
    def billing(mode="unknown"):
        return BillingEvidence(mode, provenance="fixture", account="fixture-account",
                               account_evidence="fixture-account-evidence")

    def discovery(self, evidence):
        return replace(self.worker.discover(), billing=evidence), None


@unittest.skipUnless(os.name == "posix", "Requires POSIX PTYs and process groups")
class TestAuthFlowService(LocalStateCase):
    def service(self, cli, **kwargs):
        service = AuthFlowService(self.engine, spawner=cli, **kwargs)
        self.addCleanup(service.shutdown)
        return service

    def test_extracts_ansi_wrapped_provider_urls_and_device_code(self):
        cases = (
            ("claude", ["claude", "auth", "login"], "https://claude.ai/oauth/authorize",
             "CLAUDE_CONFIG_DIR"),
            ("claude", ["claude", "auth", "login"], "https://console.anthropic.com/oauth/authorize",
             "CLAUDE_CONFIG_DIR"),
            ("codex", ["codex", "login", "--device-auth"], CODEX_URL, "CODEX_HOME"),
            ("agy", ["agy", "login", "--no-browser"], "https://accounts.google.com/o/oauth2/auth", "HOME"),
        )
        for index, (provider, argv, url, isolation_var) in enumerate(cases):
            with self.subTest(url=url):
                profile = create_clean_profile(self.engine, provider, name=f"{provider}-fixture-{index}")
                cli = FakeCLI(f"Open \x1b[32m{url}\x1b[0m and enter ({DEVICE_CODE})")
                service = self.service(cli)
                flow_id = service.start(provider, profile["name"])["flow_id"]
                try:
                    visible = self.wait_for_flow(lambda: service.status(flow_id), lambda flow: flow["code"])
                    self.assert_flow(visible, "pending", url=url, code=DEVICE_CODE)
                    (actual_argv, options), = cli.calls
                    self.assertEqual(actual_argv, argv)
                    self.assertIs(options["shell"], False)
                    self.assertIs(options["start_new_session"], True)
                    self.assertEqual(options["env"][isolation_var], profile["config_root"])
                finally:
                    service.shutdown()

    def test_rejects_untrusted_urls_and_claude_key_pages(self):
        cases = {
            "codex": ["https://example.invalid/device", "http://auth.openai.com/device"],
            "claude": ["https://example.invalid/oauth", "https://console.anthropic.com/api",
                       "https://console.anthropic.com/api/keys", "https://console.anthropic.com/%61pi/keys",
                       "https://console.anthropic.com/settings/keys"],
            "agy": ["https://example.invalid/oauth", "https://accounts.google.com.example.invalid/oauth"],
        }
        for provider, rejected in cases.items():
            with self.subTest(provider=provider):
                cli = FakeCLI("\n".join([*rejected, DEVICE_CODE]))
                service = self.service(cli)
                flow_id = service.start(provider)["flow_id"]
                try:
                    visible = self.wait_for_flow(lambda: service.status(flow_id), lambda flow: flow["code"])
                    self.assert_flow(visible, "pending", code=DEVICE_CODE)
                finally:
                    service.shutdown()

    def test_drops_secrets_and_raw_process_metadata(self):
        fake_key = "sk-proj-" + "x" * 48
        fake_env = {
            "ANTHROPIC_API_KEY": "fixture-anthropic-secret",
            "OPENAI_API_KEY": fake_key,
            "GEMINI_API_KEY": "fixture-gemini-secret",
            "OKSOKO_ACCESS_TOKEN": "fixture-panel-secret",
            "CODEX_HOME": "fixture-unvalidated-config",
        }
        cli = FakeCLI(
            "fixture-raw-stdout\n"
            + f"https://auth.openai.com/device?access_token={fake_key}\n"
            + f"{CODEX_URL}\n{DEVICE_CODE}",
            "print('fixture-raw-stderr', file=sys.stderr, flush=True)\n" + WAIT_FOR_INPUT,
        )
        service = self.service(cli)
        with patch.dict(os.environ, fake_env), redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            started = service.start("codex")
            flow_id = started["flow_id"]
            visible = self.wait_for_flow(lambda: service.status(flow_id), lambda flow: flow["code"])
            service.shutdown()
        self.assert_flow(started, "pending")
        self.assert_flow(visible, "pending", url=CODEX_URL, code=DEVICE_CODE)
        self.assertTrue(fake_env.keys().isdisjoint(cli.calls[0][1]["env"]))
        public = json.dumps([started, visible]) + out.getvalue() + err.getvalue()
        for private in (*fake_env.values(), "fixture-raw-stdout", "fixture-raw-stderr",
                        "--device-auth", cli.calls[0][1]["cwd"]):
            self.assertNotIn(private, public)
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))

    def test_validates_code_bounds_and_forwards_exactly_one_line(self):
        for submitted in ("aB._", "aB._-" + "0" * 507):
            with self.subTest(length=len(submitted)):
                received = self.root / "received"
                received.unlink(missing_ok=True)
                cli = FakeCLI(DEVICE_CODE,
                              f"from pathlib import Path\nPath({str(received)!r}).write_text(sys.stdin.readline())\n"
                              + HOLD)
                service = self.service(cli)
                flow_id = service.start("codex")["flow_id"]
                try:
                    for invalid in ("", "abc", "x" * 513, "abc\n", " abc", "abcd!", "tést", None):
                        self.assert_flow_error(400, service.submit_code, flow_id, invalid)
                    self.assertFalse(received.exists())
                    service.submit_code(flow_id, submitted)
                    self.wait_for(lambda: received.exists() and received.stat().st_size > 0)
                    self.assertEqual(received.read_text(), submitted + "\n")
                    self.assert_flow_error(409, service.submit_code, flow_id, "next")
                    self.assertNotIn(submitted, json.dumps(service.status(flow_id)))
                finally:
                    service.shutdown()

    def test_claude_accepts_one_code_state_separator_for_named_profile(self):
        profile = create_clean_profile(self.engine, "claude", name="claude-hash")["name"]
        for submitted in ("a#bc", "aB._/+=-#0123456789xyz", "c" * 255 + "#" + "s" * 256):
            with self.subTest(length=len(submitted)):
                received = self.root / "received"
                received.unlink(missing_ok=True)
                cli = FakeCLI(DEVICE_CODE,
                              f"from pathlib import Path\nPath({str(received)!r}).write_text(sys.stdin.readline())\n"
                              + HOLD)
                service = self.service(cli)
                with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                    flow_id = service.start("claude", profile)["flow_id"]
                    try:
                        self.assertEqual(cli.calls[0][0][:3], ["claude", "auth", "login"])
                        self.assertIn("CLAUDE_CONFIG_DIR", cli.calls[0][1]["env"])
                        self.wait_for_flow(lambda: service.status(flow_id), lambda flow: flow["code"])
                        errors = []
                        for invalid in ("a#b", "#abcd", "abcd#", "#", "####", "ab##cd", "ab#cd#ef",
                                        "ab #cd", "ab# cd", "ab#cd ", "ab\t#cd", "ab#cd\n", "ab\n#cd",
                                        "ab#c\rd", "ab#cé", "ab!#cd", "ab#c%d", "c" * 256 + "#" + "s" * 256,
                                        "x" * 513, "abc", ""):
                            with self.assertRaises(AuthFlowError) as raised:
                                service.submit_code(flow_id, invalid)
                            self.assertEqual(raised.exception.status, 400)
                            self.assertEqual(str(raised.exception), "Invalid sign-in code")
                            errors.append(str(raised.exception))
                        self.assertFalse(received.exists())
                        visible = self.wait_for_flow(lambda: service.status(flow_id), lambda flow: flow["code"])
                        self.assert_flow(visible, "pending", code=DEVICE_CODE)
                        payload = service.submit_code(flow_id, submitted)
                        self.wait_for(lambda: received.exists() and received.stat().st_size > 0)
                        self.assertEqual(received.read_text(), submitted + "\n")
                        self.assert_flow_error(409, service.submit_code, flow_id, "next#code")
                        self.assert_flow_error(409, service.submit_code, flow_id, submitted)
                        public = json.dumps([payload, service.status(flow_id), errors])
                        self.assertNotIn(submitted, public)
                        self.assertNotIn("#", public)
                    finally:
                        service.shutdown()
                self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))

    def test_code_state_separator_is_rejected_for_other_providers(self):
        received = self.root / "received"
        cli = FakeCLI(DEVICE_CODE,
                      f"from pathlib import Path\nPath({str(received)!r}).write_text(sys.stdin.readline())\n" + HOLD)
        service = self.service(cli)
        flow_id = service.start("codex")["flow_id"]
        with self.assertRaises(AuthFlowError) as raised:
            service.submit_code(flow_id, "abcd#efgh")
        self.assertEqual((raised.exception.status, str(raised.exception)), (400, "Invalid sign-in code"))
        self.assertFalse(received.exists())
        # The rejected separator form does not consume the one-shot submission.
        service.submit_code(flow_id, "plain-code")
        self.wait_for(lambda: received.exists() and received.stat().st_size > 0)
        self.assertEqual(received.read_text(), "plain-code\n")
        self.assert_flow_error(409, service.submit_code, flow_id, "second-plain-code")

    def test_completion_requires_zero_exit_and_successful_probe(self):
        for returncode, verified, expected in ((0, True, "completed"), (0, False, "failed"),
                                                (3, True, "failed")):
            with self.subTest(returncode=returncode, verified=verified):
                cli = FakeCLI(CODEX_URL, WAIT_FOR_INPUT + f"sys.exit({returncode})\n")
                verifier = Mock(return_value=verified)
                service = self.service(cli, verifier=verifier)
                flow_id = service.start("codex")["flow_id"]
                status = lambda: service.status(flow_id)
                self.assert_flow(self.wait_for_flow(status, lambda flow: flow["url"]), "pending", url=CODEX_URL)
                verifier.assert_not_called()
                service.submit_code(flow_id, "finish")
                terminal = self.wait_for_flow(status, lambda flow: flow["state"] != "pending")
                self.assert_flow(terminal, expected)
                if returncode == 0:
                    verifier.assert_called_once_with("codex", None)
                else:
                    verifier.assert_not_called()
                service.shutdown()

    def test_timeout_and_cancel_stop_the_process_group(self):
        for cancel, expected in ((True, "canceled"), (False, "expired")):
            with self.subTest(state=expected):
                # Reap the child on SIGTERM. The child must receive the group
                # signal for this handler to finish without escalating to SIGKILL.
                child_pid_file = self.root / "child-pid"
                child_pid_file.unlink(missing_ok=True)
                cli = FakeCLI(action=f"""
from pathlib import Path
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], shell=False)
def stop(*_):
    child.wait()
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
Path({str(child_pid_file)!r}).write_text(str(child.pid))
time.sleep(60)
""")
                verifier = Mock(return_value=True)
                service = self.service(cli, verifier=verifier, timeout=2 if not cancel else 30)
                flow_id = service.start("codex")["flow_id"]
                parent, = cli.processes
                self.wait_for(lambda: child_pid_file.exists() and child_pid_file.stat().st_size > 0)
                child_pid = int(child_pid_file.read_text())
                self.assertEqual(os.getpgid(child_pid), parent.pid)
                if cancel:
                    self.assert_flow(service.cancel(flow_id), expected)
                status = lambda: service.status(flow_id)
                self.assert_flow(self.wait_for_flow(status, lambda flow: flow["state"] != "pending"), expected)
                self.wait_for(lambda: not get_platform().is_process_group_alive(parent.pid))
                self.assertEqual(parent.wait(timeout=5), 0)
                self.assertFalse(get_platform().is_pid_alive(child_pid))
                verifier.assert_not_called()
                self.assert_flow(service.cancel(flow_id), expected)
                service.shutdown()

    def test_profile_and_global_limits_hold_across_service_instances(self):
        first_profile = create_clean_profile(self.engine, "codex", name="codex-first")["name"]
        second_profile = create_clean_profile(self.engine, "codex", name="codex-second")["name"]
        cli = FakeCLI()
        first, second = self.service(cli), self.service(cli)
        first.start("codex", first_profile)
        self.assert_flow_error(409, first.start, "codex", first_profile)
        self.assert_flow_error(409, second.start, "codex", first_profile)
        second.start("codex", second_profile)
        self.assert_flow_error(409, first.start, "claude")
        self.assertEqual(len(cli.calls), 2)
        first.shutdown()
        self.assert_flow(second.start("claude"), "pending")
        self.assertEqual(len(cli.calls), 3)


class TestProfilesAndCLI(LocalStateCase):
    def cli(self, *args, exit_code=0):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            code = main(list(args), engine=self.engine)
        self.assertEqual(code, exit_code, err.getvalue())
        if exit_code:
            self.assertEqual(out.getvalue(), "")
            return err.getvalue()
        self.assertEqual(err.getvalue(), "")
        return json.loads(out.getvalue())

    def test_clean_profile_persists_and_refreshes_registry(self):
        created = create_clean_profile(self.engine, "codex", name="codex-clean", label="Fixture account")
        home_key = "LOCALAPPDATA" if os.name == "nt" else "HOME"
        base_name = "oksoko-profiles" if os.name == "nt" else ".oksoko-profiles"
        root = Path(os.environ[home_key]) / base_name / "codex-clean"
        self.assertEqual(created, {
            "name": "codex-clean", "provider": "codex", "config_root": str(root), "label": "Fixture account",
        })
        self.assertEqual(list(root.iterdir()), [])
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
        self.assertEqual(load_global_config(self.engine.paths).auth_profiles["codex-clean"],
                         {key: created[key] for key in ("provider", "config_root", "label")})
        registered = self.engine.registry.get_profile("codex-clean")
        self.assertEqual((registered.agent, registered.auth_profile), ("codex", "codex-clean"))

    @unittest.skipUnless(os.name == "posix", "Requires POSIX directory symlinks and modes")
    def test_clean_profile_refuses_overlap_and_symlinks_without_side_effects(self):
        base = self.home / ".oksoko-profiles"
        base.mkdir(mode=0o700)
        self.engine.init_project(base, allowed_providers=["fixture"])
        with self.assertRaisesRegex(AuthProfileError, "overlaps a registered project"):
            create_clean_profile(self.engine, "codex", name="codex-overlap")
        self.assertFalse((base / "codex-overlap").exists())

        target = self.root / "symlink-target"
        target.mkdir(mode=0o700)
        link = base / "claude-link"
        link.symlink_to(target, target_is_directory=True)
        self.assert_flow_error(409, create_clean_profile, self.engine, "claude", name="claude-link")
        self.assertTrue(link.is_symlink())
        link.unlink()
        base.rmdir()
        base.symlink_to(target, target_is_directory=True)
        self.assert_flow_error(400, create_clean_profile, self.engine, "agy", name="agy-link")
        self.assertEqual(list(target.iterdir()), [])
        self.assertEqual(load_global_config(self.engine.paths).auth_profiles, {})
        for name in ("codex-overlap", "claude-link", "agy-link"):
            self.assertIsNone(self.engine.registry.get_profile(name))

    def test_billing_ack_requires_matching_fresh_unknown_billing(self):
        name = create_clean_profile(self.engine, "codex")["name"]
        profile = self.engine.registry.get_profile(name)
        unknown = self.billing()
        paid = self.billing("paid_api")
        binding = unknown.binding(profile)
        with patch.object(self.engine, "discover_onboarding_billing", return_value=self.discovery(unknown)) as probe:
            self.assert_flow_error(400, acknowledge_profile_billing, self.engine, name, binding=binding, confirmed=False)
            self.assert_flow_error(409, acknowledge_profile_billing, self.engine, name,
                                   binding="0" * 64, confirmed=True)
            self.assertEqual(load_global_config(self.engine.paths).billing_acks, {})
            result = acknowledge_profile_billing(self.engine, name, binding=binding, confirmed=True)
            self.assertEqual((result["profile"], result["billing_ack"], result["billing_mode"]),
                             (name, True, "unknown"))
            saved = load_global_config(self.engine.paths).billing_acks
            self.assertEqual(saved[name]["binding"], binding)
            self.assertGreater(datetime.fromisoformat(result["expires_at"]),
                               datetime.fromisoformat(saved[name]["confirmed_at"]))
            probe.return_value = self.discovery(paid)
            self.assert_flow_error(409, acknowledge_profile_billing, self.engine, name,
                                   binding=paid.binding(profile), confirmed=True)
            self.assertEqual(load_global_config(self.engine.paths).billing_acks, saved)

    def test_cli_creates_clean_profile(self):
        args = ("--json", "agents", "profile-create-clean", "agy", "--name", "agy-cli", "--label", "CLI fixture")
        rejected = self.cli(*args, exit_code=1)
        self.assertIn("--confirm", rejected)
        self.assertEqual(load_global_config(self.engine.paths).auth_profiles, {})
        created = self.cli(*args, "--confirm")
        self.assertEqual((created["name"], created["provider"], created["label"]), ("agy-cli", "agy", "CLI fixture"))
        self.assertTrue(Path(created["config_root"]).is_dir())
        self.assertIsNotNone(self.engine.registry.get_profile("agy-cli"))

    @unittest.skipUnless(os.name == "posix", "Requires POSIX PTYs and private descriptor permissions")
    def test_cli_signin_hands_off_and_broker_controls_hide_device_challenges(self):
        created = create_clean_profile(self.engine, "codex", name="codex-cli")
        profile = created["name"]
        server = self.run_server(_SigninBroker)
        cli = FakeCLI(f"{CODEX_URL}\n{DEVICE_CODE}")
        server.auth_flows = AuthFlowService(self.engine, spawner=cli)
        self.addCleanup(server.auth_flows.shutdown)
        self.enterContext(patch("oksoko.auth_broker.http.client.HTTPConnection", self.connection))
        descriptor = _descriptor(self.engine.paths)
        descriptor.parent.parent.mkdir(mode=0o700)
        descriptor.parent.mkdir(mode=0o700)
        descriptor.touch(mode=0o600)
        descriptor.write_text(json.dumps({"port": server.server_port, "key": server.token}), encoding="ascii")

        start = self.cli("auth", "signin", "start", "--provider", "codex", "--profile", profile, "--json")
        self.assertEqual(set(start), {"state", "message"})
        self.assertEqual(start["state"], "panel_required")
        self.assertIn("Sign in", start["message"])
        self.assertEqual(cli.calls, [])

        flow_id = server.auth_flows.start("codex", profile)["flow_id"]
        visible = self.wait_for_flow(lambda: server.auth_flows.status(flow_id), lambda flow: flow["code"])
        self.assert_flow(visible, "pending", url=CODEX_URL, code=DEVICE_CODE)
        self.assert_flow(self.cli("auth", "signin", "status", flow_id, "--json"), "pending")
        self.assertEqual(cli.calls[0][1]["env"]["CODEX_HOME"], created["config_root"])
        self.assert_flow(self.cli("auth", "signin", "cancel", flow_id, "--json"), "canceled")
        self.assert_flow(self.cli("auth", "signin", "status", flow_id, "--json"), "canceled")


class TestPanelControlAPI(LocalStateCase):
    def setUp(self):
        super().setUp()
        self.server = self.run_server(PanelServer, remote_origin=REMOTE)

    def request(self, method, path, expected=200, *, data=None, bearer=True, remote=False, headers=None):
        origin = REMOTE if remote else self.server.origin
        outgoing = {"Origin": origin, "Host": origin.split("://", 1)[1]}
        if bearer:
            outgoing["Authorization"] = f"Bearer {self.server.token}"
        if data is not None:
            outgoing["Content-Type"] = "application/json"
        outgoing.update(headers or {})
        connection = self.connection(*self.server.server_address, timeout=5)
        try:
            connection.request(method, path, body=json.dumps(data) if data is not None else None, headers=outgoing)
            response = connection.getresponse()
            payload = json.loads(response.read())
            self.assertEqual(response.status, expected, payload)
            return payload, response.headers
        finally:
            connection.close()

    def assert_session_cookie(self, headers, *, secure, revoked=False):
        cookies = SimpleCookie(headers["Set-Cookie"])
        self.assertEqual(set(cookies), {"oksoko_session"})
        cookie = cookies["oksoko_session"]
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Strict")
        self.assertEqual(cookie["path"], "/")
        self.assertEqual(bool(cookie["secure"]), secure)
        if revoked:
            self.assertEqual((cookie.value, cookie["max-age"]), ("", "0"))
        else:
            self.assertRegex(cookie.value, r"^[0-9a-f]{64}$")
            self.assertGreater(int(cookie["max-age"]), 0)
        return f"{cookie.key}={cookie.value}"

    def test_pairing_on_loopback_and_validated_remote_https_origin(self):
        with self.assertRaisesRegex(ValueError, "https"):
            PanelServer(self.engine, remote_origin="http://panel.fixture.internal:8443")
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        for remote in (False, True):
            with self.subTest(remote=remote):
                self.request("POST", PAIR_CODE, 401, bearer=False, remote=remote)
                minted, _ = self.request("POST", PAIR_CODE, remote=remote)
                code = minted["code"]
                self.assertRegex(code, r"^[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}$")
                self.assertEqual(len(code.replace("-", "")), 8)
                self.assertGreater(datetime.fromisoformat(minted["expires_at"]).timestamp(), time.time())
                wrong_origin = self.server.origin if remote else REMOTE
                self.request("POST", PAIR, 403, data={"code": code}, bearer=False, remote=remote,
                             headers={"Origin": wrong_origin})
                result, headers = self.request("POST", PAIR, data={"code": code.lower(), "session": True},
                                               bearer=False, remote=remote)
                self.assertEqual(result["access_key"], self.server.token)
                cookie = self.assert_session_cookie(headers, secure=remote)
                session, _ = self.request("GET", SESSION, bearer=False, remote=remote, headers={"Cookie": cookie})
                self.assertEqual(session, {"csrf_token": result["csrf_token"]})
                self.request("GET", SESSION, 401, bearer=False, remote=not remote, headers={"Cookie": cookie})
                self.request("POST", PAIR, 401, data={"code": code}, bearer=False, remote=remote)

    def test_pairing_expires_and_locks_after_five_failed_attempts(self):
        clock = Mock(return_value=100.0)
        self.server.pairing = AccessPairingManager(clock=clock)
        with patch("oksoko.web.secrets.choice", return_value="A"):
            expired, _ = self.request("POST", PAIR_CODE)
            clock.return_value = 399.0
            self.request("POST", PAIR, 401, data={"code": "BBBB-BBBB"}, bearer=False)
            clock.return_value = 400.0
            self.request("POST", PAIR, 401, data={"code": expired["code"]}, bearer=False)

            clock.return_value = 700.0
            minted, _ = self.request("POST", PAIR_CODE)
            for attempt in range(5):
                with self.subTest(attempt=attempt + 1):
                    self.request("POST", PAIR, 401, data={"code": "BBBB-BBBB"}, bearer=False)
            self.request("POST", PAIR, 429, data={"code": minted["code"]}, bearer=False)
            renewed, _ = self.request("POST", PAIR_CODE)
            self.request("POST", PAIR, 429, data={"code": renewed["code"]}, bearer=False)

            clock.return_value = 1000.0
            fresh, _ = self.request("POST", PAIR_CODE)
        result, headers = self.request("POST", PAIR, data={"code": fresh["code"]}, bearer=False)
        self.assertEqual(result, {"access_key": self.server.token})
        self.assertIsNone(headers.get("Set-Cookie"))

    def test_session_cookie_requires_csrf_for_mutations_and_logout_revokes_it(self):
        self.request("GET", SESSION, 401, bearer=False)
        self.request("POST", SESSION, 401, bearer=False)
        session, headers = self.request("POST", SESSION)
        csrf = session["csrf_token"]
        self.assertRegex(csrf, r"^[0-9a-f]{64}$")
        cookie = {"Cookie": self.assert_session_cookie(headers, secure=False)}
        self.assertEqual(self.request("GET", SESSION, bearer=False, headers=cookie)[0], session)
        payload = {"provider": "codex", "name": "codex-csrf"}
        self.request("POST", CREATE_PROFILE, 403, bearer=False, headers=cookie, data=payload)
        self.request("POST", CREATE_PROFILE, 403, bearer=False, data=payload,
                     headers={**cookie, "X-Oksoko-CSRF": "0" * 64})
        self.assertEqual(load_global_config(self.engine.paths).auth_profiles, {})

        browser = {**cookie, "X-Oksoko-CSRF": csrf}
        self.request("POST", CREATE_PROFILE, 403, bearer=False, headers={**browser, "Origin": REMOTE}, data=payload)
        result, _ = self.request("POST", CREATE_PROFILE, 201, bearer=False, headers=browser, data=payload)
        self.assertEqual(result, {"provider": "codex", "name": "codex-csrf", "label": ""})
        self.request("POST", LOGOUT, 403, bearer=False, headers=cookie)
        self.assertEqual(self.request("GET", SESSION, bearer=False, headers=cookie)[0], session)
        result, headers = self.request("POST", LOGOUT, bearer=False, headers=browser)
        self.assertEqual(result, {"logged_out": True})
        self.assert_session_cookie(headers, secure=False, revoked=True)
        self.request("GET", SESSION, 401, bearer=False, headers=cookie)
        self.request("POST", CREATE_PROFILE, 401, bearer=False, headers=browser, data=payload)

    @unittest.skipUnless(os.name == "posix", "Requires POSIX PTYs for the fake sign-in CLI")
    def test_agent_signin_status_profile_and_billing_routes(self):
        name = "codex-web"
        cli = FakeCLI(f"{CODEX_URL}\n{DEVICE_CODE}")
        self.server.auth_flows = AuthFlowService(self.engine, spawner=cli, verifier=self.server.onboarding.verify_signin)
        evidence = self.billing()
        create = {"provider": "codex", "name": name, "label": "Panel fixture"}
        self.request("POST", CREATE_PROFILE, 401, bearer=False, data=create)
        self.assertEqual(self.request("POST", CREATE_PROFILE, 201, data=create)[0], create)
        self.request("POST", CREATE_PROFILE, 409, data=create)
        self.request("GET", AGENTS, 401, bearer=False)
        self.request("POST", SIGNIN, 401, bearer=False, data={"provider": "codex", "profile": name})
        self.request("POST", SIGNIN, 400, data={"provider": "invalid"})
        signin = {"provider": "codex", "profile": name}

        def flow_status():
            return self.request("GET", path)[0]

        with patch.object(self.engine, "discover_onboarding_billing", return_value=self.discovery(evidence)) as probe:
            start, _ = self.request("POST", SIGNIN, 202, data=signin)
            self.assert_flow(start, "pending", api=True)
            path = f"{SIGNIN}/{start['flow_id']}"
            visible = self.wait_for_flow(flow_status, lambda flow: flow["code"])
            self.assert_flow(visible, "pending", url=CODEX_URL, code=DEVICE_CODE, api=True)
            self.request("GET", path, 401, bearer=False)
            self.request("POST", path + "/code", 400, data={"code": "bad!"})
            self.request("POST", path + "/code", data={"code": "fixture-code"})
            completed = self.wait_for_flow(flow_status, lambda flow: flow["state"] != "pending")
            self.assert_flow(completed, "completed", api=True)
            self.assertTrue(completed["result"]["signed_in"])
            self.assertFalse(completed["result"]["admitted"])
            self.assertEqual(completed["result"]["code"], "billing_unverified")
            self.request("POST", path + "/code", 409, data={"code": "another-code"})

            listing, _ = self.request("GET", AGENTS)
            card, = [item for item in listing["agents"] if item["id"] == name]
            self.assertEqual((card["kind"], card["authenticated"], card["can_acknowledge_billing"]),
                             ("codex", True, True))
            self.assertEqual(card["quota"]["name"], name)
            self.assertIs(type(listing["clock_skew_suspected"]), bool)
            binding = evidence.binding(self.engine.registry.get_profile(name))
            self.assertEqual(card["billing_binding"], binding)
            ack = {"profile": name, "binding": binding, "confirmed": True}
            self.request("POST", BILLING_ACK, 409, data={**ack, "binding": "0" * 64})
            result, _ = self.request("POST", BILLING_ACK, data=ack)
            self.assertEqual((result["profile"], result["billing_ack"], result["billing_mode"]),
                             (name, True, "unknown"))
            self.assertEqual(load_global_config(self.engine.paths).billing_acks[name]["binding"], binding)
            probe.return_value = self.discovery(self.billing("paid_api"))
            self.request("POST", BILLING_ACK, 409, data=ack)

        # Use a different profile slot so a completed flow finishing its cleanup
        # cannot affect the cancellation assertions.
        start, _ = self.request("POST", SIGNIN, 202, data={"provider": "codex"})
        path = f"{SIGNIN}/{start['flow_id']}"
        self.assert_flow(self.request("DELETE", path)[0], "canceled", api=True)
        self.assert_flow(self.request("DELETE", path)[0], "canceled", api=True)
        self.assert_flow(flow_status(), "canceled", api=True)
        self.request("GET", SIGNIN + "/" + "0" * 32, 404)

    @unittest.skipUnless(os.name == "posix", "Requires POSIX PTYs for the fake sign-in CLI")
    def test_panel_claude_signin_accepts_code_state_after_invalid_attempts(self):
        name = "claude-web"
        received = self.root / "received"
        cli = FakeCLI("https://claude.ai/oauth/authorize?fixture=1",
                      f"from pathlib import Path\nPath({str(received)!r}).write_text(sys.stdin.readline())\n"
                      + "sys.exit(0)\n")
        verifier = Mock(return_value=True)
        self.server.auth_flows = AuthFlowService(self.engine, spawner=cli, verifier=verifier)
        self.addCleanup(self.server.auth_flows.shutdown)
        create = {"provider": "claude", "name": name, "label": "Panel Claude fixture"}
        self.assertEqual(self.request("POST", CREATE_PROFILE, 201, data=create)[0], create)
        start, _ = self.request("POST", SIGNIN, 202, data={"provider": "claude", "profile": name})
        path = f"{SIGNIN}/{start['flow_id']}"
        self.wait_for_flow(lambda: self.request("GET", path)[0], lambda flow: flow["url"])
        submitted = "Fixture-Auth_Code.0123#fixture-state-4567"
        responses = []
        for invalid in ("x" * 255 + "#" + "y" * 257, "ab##cd", "ab#cd#ef", "#abcd", "abcd#", "ab #cd", "ab#cd\n", "ab#cé"):
            rejected, _ = self.request("POST", path + "/code", 400, data={"code": invalid})
            self.assertEqual((rejected["code"], rejected["signed_in"], rejected["admitted"]),
                             ("code_rejected", False, False))
            self.assertIn("#", rejected["message"])
            self.assertNotIn(invalid, json.dumps(rejected))
            responses.append(rejected)
        self.assertFalse(received.exists())
        accepted, _ = self.request("POST", path + "/code", data={"code": submitted})
        responses.append(accepted)
        self.wait_for(lambda: received.exists() and received.stat().st_size > 0)
        self.assertEqual(received.read_text(), submitted + "\n")
        completed = self.wait_for_flow(lambda: self.request("GET", path)[0],
                                       lambda flow: flow["state"] != "pending")
        self.assert_flow(completed, "completed", api=True)
        verifier.assert_called_once_with("claude", name)
        responses.append(completed)
        responses.append(self.request("POST", path + "/code", 409, data={"code": submitted})[0])
        public = json.dumps(responses)
        self.assertNotIn(submitted, public)
        for part in submitted.split("#"):
            self.assertNotIn(part, public)

    def test_task_cancel_and_resume_are_idempotent_and_project_scoped(self):
        project_path, other_path = self.root / "project", self.root / "other"
        for path in (project_path, other_path):
            path.mkdir()
        project = self.engine.init_project(project_path, allowed_providers=["fixture"])
        other = self.engine.init_project(other_path, allowed_providers=["fixture"])

        def enqueue(path, prompt):
            task = self.engine.run_managed_task(project_path=path, prompt=prompt).task
            self.assertEqual(task.status, TaskStatus.PAUSED_QUOTA)
            return task

        canceled = enqueue(project_path, "Cancel this fixture task")
        resumed = enqueue(project_path, "Resume this fixture task")
        untouched = enqueue(project_path, "Leave this fixture task queued")
        unrelated = enqueue(other_path, "Another project's fixture task")

        def control(project, task, action, expected=200, **kwargs):
            return self.request("POST", f"/api/projects/{project.project_id}/tasks/{task.task_id}/{action}",
                                expected, **kwargs)[0]

        control(project, canceled, "cancel", 401, bearer=False)
        for action in ("cancel", "resume"):
            control(other, canceled, action, 404)
            control(project, unrelated, action, 404)
        self.assertEqual(self.engine.store.get_task(canceled.task_id).status, TaskStatus.PAUSED_QUOTA)
        for _ in range(2):
            result = control(project, canceled, "cancel")
            self.assertEqual(result, {"task_id": canceled.task_id, "status": "canceled"})

        self.worker.set_quota_snapshot(self.quota(90))
        for _ in range(2):
            result = control(project, resumed, "resume")
            self.assertEqual(result, {"task_id": resumed.task_id, "status": "succeeded"})
        self.assertEqual(control(project, canceled, "resume")["status"], "canceled")
        self.assertEqual(len(self.worker.calls), 1)
        self.assertEqual(self.engine.store.count_attempts(resumed.task_id), 1)
        for task in (untouched, unrelated):
            self.assertEqual(self.engine.store.get_task(task.task_id).status, TaskStatus.PAUSED_QUOTA)
