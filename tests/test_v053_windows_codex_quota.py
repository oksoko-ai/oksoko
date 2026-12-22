"""Offline regression tests for the Windows Codex quota probe."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from oksoko.adapters import codex
from oksoko.adapters.base import AdapterDiscovery
from oksoko.models import Availability


RATE_LIMITS = {"rateLimits": {"primary": {"usedPercent": 25, "windowDurationMins": 300}}}
INIT_REPLY = b'{"jsonrpc":"2.0","id":1,"result":{}}\n'
QUOTA_REPLY = json.dumps({"jsonrpc": "2.0", "id": 2, "result": RATE_LIMITS}).encode() + b"\n"


class TestSimulatedWindowsCodexQuota(unittest.TestCase):
    def setUp(self) -> None:
        self.stdin = mock.Mock(wraps=io.BytesIO())
        self.proc = mock.Mock(pid=12345, stdin=self.stdin, stdout=mock.Mock(), stderr=None)
        self.proc.stdout.fileno.return_value = 11
        self.platform = mock.Mock()
        self.platform.terminate_process_group.return_value = False
        self.windows_os = SimpleNamespace(name="nt", read=mock.Mock())
        self.enterContext(mock.patch.object(codex, "os", self.windows_os))
        self.popen = self.enterContext(mock.patch.object(codex.subprocess, "Popen", return_value=self.proc))
        self.enterContext(mock.patch.object(codex.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, create=True))
        self.enterContext(mock.patch.object(codex, "get_platform", return_value=self.platform))
        self.selector = self.enterContext(mock.patch.object(codex.selectors, "DefaultSelector"))
        self.pipe_readable = self.enterContext(mock.patch("oksoko._windows.pipe_readable", return_value=True))

    def assert_probe_cleaned_up(self) -> None:
        self.assertEqual(self.popen.call_args.args, (["fake-codex", "-c", "mcp_servers={}", "app-server"],))
        self.assertEqual(self.popen.call_args.kwargs["creationflags"], 0x200)
        self.assertFalse(self.popen.call_args.kwargs.get("start_new_session", False))
        self.selector.assert_not_called()
        self.stdin.close.assert_called_once_with()
        self.proc.stdout.close.assert_called_once_with()
        self.platform.terminate_process_group.assert_called_once_with(self.proc.pid, grace_seconds=1.0)
        self.proc.kill.assert_called_once_with()
        self.proc.wait.assert_called_once_with(timeout=2.0)

    def test_probe_quota_with_no_getpgid(self) -> None:
        self.windows_os.read.side_effect = [
            INIT_REPLY,
            b'{"jsonrpc":"2.0","method":"account/rateLimits/updated"}\n' + QUOTA_REPLY[:15],
            QUOTA_REPLY[15:],
        ]
        adapter = codex.CodexAdapter()
        discovery = AdapterDiscovery(
            provider="codex", installed=True, binary_path="fake-codex", version="fake",
            authenticated=True, auth_method="test", capabilities=adapter.capabilities(),
        )
        with mock.patch.object(adapter, "native_context", return_value=None), \
                mock.patch.object(adapter, "discover_native", return_value=discovery):
            snapshot = adapter.probe_quota()

        self.assertEqual(snapshot.availability, Availability.AVAILABLE)
        self.assertEqual(snapshot.source, "codex_app_server:account/rateLimits/read")
        self.assertEqual(snapshot.bottleneck_remaining_pct(), 75.0)
        requests = [json.loads(call.args[0]) for call in self.stdin.write.call_args_list]
        self.assertEqual([request["method"] for request in requests], [
            "initialize", "initialized", "account/rateLimits/read",
        ])
        self.assertEqual(requests[2]["params"], {"excludeResetCreditDetails": True})
        self.assert_probe_cleaned_up()

    def test_silent_pipe_reaches_deadline_without_reading(self) -> None:
        self.pipe_readable.return_value = False
        with mock.patch.object(codex, "time", SimpleNamespace(
            monotonic=mock.Mock(side_effect=[10.0, 10.0, 11.0]), sleep=mock.Mock(),
        )):
            self.assertIsNone(codex._query_codex_app_server_rate_limits("fake-codex", timeout_seconds=1))

        self.pipe_readable.assert_called_once_with(11)
        self.windows_os.read.assert_not_called()
        self.assert_probe_cleaned_up()

    def test_eof_before_initialize_response(self) -> None:
        self.windows_os.read.return_value = b""
        self.assertIsNone(codex._query_codex_app_server_rate_limits("fake-codex"))
        self.windows_os.read.assert_called_once_with(11, 8192)
        self.assert_probe_cleaned_up()

    def test_rpc_error_cleans_up(self) -> None:
        self.windows_os.read.side_effect = [
            INIT_REPLY,
            b'{"jsonrpc":"2.0","id":2,"error":{"code":-32603,"message":"fake failure"}}\n',
        ]
        self.assertIsNone(codex._query_codex_app_server_rate_limits("fake-codex"))
        self.assert_probe_cleaned_up()


class TestLocalCodexAppServer(unittest.TestCase):
    def run_fake_server(self, *, silent: bool = False, timeout: float = 5.0) -> dict | None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp, "fake app-server.py")
            script.write_text(textwrap.dedent(f"""\
                import json
                import sys
                import time

                assert sys.argv[1:] == ["-c", "mcp_servers={{}}", "app-server"]
                init = json.loads(sys.stdin.readline())
                assert init["method"] == "initialize"
                print(json.dumps({{"jsonrpc": "2.0", "id": init["id"], "result": {{}}}}), flush=True)
                assert json.loads(sys.stdin.readline())["method"] == "initialized"
                quota = json.loads(sys.stdin.readline())
                assert quota["method"] == "account/rateLimits/read"
                assert quota["params"]["excludeResetCreditDetails"] is True
                if {silent!r}:
                    time.sleep(30)
                else:
                    print('not JSON', flush=True)
                    print(json.dumps({{"jsonrpc": "2.0", "id": quota["id"], "result": {RATE_LIMITS!r}}}), flush=True)
                    sys.stdin.read()
                """), encoding="utf-8")
            real_popen = subprocess.Popen
            children = []

            def launch(argv, **kwargs):
                if argv != [sys.executable, "-c", "mcp_servers={}", "app-server"]:
                    return real_popen(argv, **kwargs)
                if os.name == "nt":
                    self.assertEqual(kwargs["creationflags"], subprocess.CREATE_NEW_PROCESS_GROUP)
                else:
                    self.assertIs(kwargs["start_new_session"], True)
                # Run the fixture through Python itself so Windows uses a real .exe and real pipes.
                proc = real_popen([argv[0], "-I", "-B", str(script), *argv[1:]], **kwargs)
                children.append(proc)
                return proc

            try:
                with mock.patch.object(codex.subprocess, "Popen", side_effect=launch):
                    payload = codex._query_codex_app_server_rate_limits(sys.executable, timeout_seconds=timeout)
                self.assertEqual(len(children), 1)
                proc = children[0]
                self.assertIsNotNone(proc.returncode)
                self.assertTrue(proc.stdin.closed)
                self.assertTrue(proc.stdout.closed)
                return payload
            finally:
                for proc in children:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=3)

    def test_real_app_server_pipes_return_quota(self) -> None:
        self.assertEqual(self.run_fake_server(), RATE_LIMITS)

    def test_real_app_server_pipes_time_out_and_reap_child(self) -> None:
        self.assertIsNone(self.run_fake_server(silent=True, timeout=0.5))
