"""Loopback HTTP integration and managed routing tests for the local text adapter."""

import io
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.base import RunRequest
from oksoko.adapters.openai_compat import OpenAICompatLocalAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import GlobalConfig, resolve_paths, save_global_config
from oksoko.core import OksokoEngine, SubtaskSpec, WorkerUnavailable
from oksoko.models import Availability, ErrorKind, Mode, PermissionScope, QuotaModelType, Role, TaskStatus
from oksoko.security import SecurityError


def completion(content="Hello from loopback"):
    return json.dumps({
        "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
    }).encode()


class LocalOpenAIAdapterTests(unittest.TestCase):
    def setUp(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = []
        self.status = 200
        self.headers = {}
        self.body = completion()
        self.stall = False
        self.send_length = True
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                data = self.rfile.read(int(self.headers["Content-Length"]))
                fixture.calls.append((self.path, dict(self.headers), json.loads(data)))
                fixture.started.set()
                if fixture.stall and not fixture.release.wait(3):
                    return
                try:
                    self.send_response(fixture.status)
                    for key, value in fixture.headers.items():
                        self.send_header(key, value)
                    if fixture.send_length:
                        self.send_header("Content-Length", str(len(fixture.body)))
                    self.end_headers()
                    self.wfile.write(fixture.body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *args):
                pass

        try:
            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        except PermissionError as exc:
            self.skipTest(f"Loopback TCP unavailable: {exc.strerror}")
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()

        def close_server():
            self.release.set()
            server.shutdown()
            server.server_close()
            thread.join()

        self.addCleanup(close_server)
        self.url = f"http://127.0.0.1:{server.server_port}/v1"
        self.adapter = self.make_adapter()
        self.request = RunRequest("Text with Unicode π", Path("/unused"), timeout_seconds=2)

    def make_adapter(self, **options):
        return OpenAICompatLocalAdapter("local-test", base_url=self.url, model="test-model", **options)

    def test_round_trip_redaction_and_no_credentials(self):
        private_text = "Bearer a-local-fixture-secret"
        self.body = completion(f"Hello\nAuthorization: {private_text}")
        with patch.dict(os.environ, {
            "OPENAI_API_KEY": "fixture", "http_proxy": "http://127.0.0.1:1", "no_proxy": "",
        }):
            result = self.adapter.execute(replace(self.request, permission_scope=PermissionScope.CHAT_ONLY), None)
        self.assertTrue(result.ok, result)
        self.assertIn("Hello", result.output_text)
        self.assertNotIn(private_text, result.output_text)
        (path, headers, payload), = self.calls
        self.assertEqual(path, "/v1/chat/completions")
        self.assertNotIn("Authorization", headers)
        self.assertEqual(payload, {
            "model": "test-model", "messages": [{"role": "user", "content": self.request.prompt}], "stream": False,
        })

    def test_malformed_json_and_non_text_completions(self):
        for body in (
            b"{broken", completion([{"type": "text", "text": "hello"}]),
            b'{"choices":[{"message":{"role":"assistant","content":"text","tool_calls":[{}]}}]}',
            b'{"choices":[],"choices":[{"message":{"role":"assistant","content":"text"}}]}',
        ):
            with self.subTest(body=body):
                self.body = body
                result = self.adapter.execute(self.request, None)
                self.assertEqual(result.error_kind, ErrorKind.PROCESS_ERROR)
                self.assertEqual(result.output_text, "")

    def test_bounded_response_with_and_without_content_length(self):
        self.body = completion("x" * 1024)
        for self.send_length in (True, False):
            with self.subTest(send_length=self.send_length):
                result = self.make_adapter(max_response_bytes=256).execute(self.request, None)
                self.assertEqual(result.error_kind, ErrorKind.PROCESS_ERROR)
                self.assertIn("byte limit", result.error_message)

    def test_bounded_request_and_unsupported_scopes_send_nothing(self):
        denied = (
            self.make_adapter(max_request_bytes=96).execute(replace(self.request, prompt="π" * 96), None),
            self.adapter.execute(replace(self.request, permission_scope=PermissionScope.WORKSPACE_WRITE), None),
            self.adapter.execute(replace(self.request, input_image=Path("unused.png")), None),
        )
        for result in denied:
            self.assertTrue(result.raw_metadata["admission_denied"])
            self.assertFalse(result.ok)
        self.assertEqual(self.calls, [])

    def test_http_errors_ignore_untrusted_body_and_redirects(self):
        self.body = b"untrusted-secret"
        for status in (500, 307):
            with self.subTest(status=status):
                self.status = status
                self.headers = {"Location": self.url + "/redirected"}
                result = self.adapter.execute(self.request, None)
                self.assertEqual(result.error_kind, ErrorKind.PROCESS_ERROR)
                self.assertEqual(result.error_message, f"Local endpoint returned HTTP {status}")
        self.assertEqual([path for path, _, _ in self.calls], ["/v1/chat/completions"] * 2)

    def test_timeout(self):
        self.stall = True
        result = self.adapter.execute(replace(self.request, timeout_seconds=0.3), None)
        self.assertTrue(self.started.is_set())
        self.assertEqual(result.error_kind, ErrorKind.TIMEOUT)
        self.assertLess(result.duration_seconds, 1)

    def test_cancel_in_flight_and_enforce_capacity(self):
        self.stall = True
        cancel = threading.Event()
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(self.adapter.execute, self.request, None, cancel_event=cancel)
            try:
                self.assertTrue(self.started.wait(1))
                self.assertEqual(self.adapter.probe_quota().availability, Availability.EXHAUSTED)
                self.assertEqual(self.adapter.execute(self.request, None).error_kind, ErrorKind.QUOTA_EXHAUSTED)
            finally:
                cancel.set()
            self.assertEqual(future.result(timeout=1).error_kind, ErrorKind.CANCELED)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.adapter.probe_quota().availability, Availability.AVAILABLE)
        self.assertEqual(self.adapter.probe_quota().quota_model, QuotaModelType.LOCAL_CAPACITY)
        self.assertEqual(self.adapter.execute(self.request, None, cancel_event=cancel).error_kind, ErrorKind.CANCELED)
        self.assertEqual(len(self.calls), 1)

    def test_real_managed_worker_dispatch(self):
        engine, delegate = make_dispatch(self, self.url, self.calls)
        verify_dispatch(self, engine, delegate(provider="local-test"))
        self.assertEqual(len(self.calls), 1)


class LocalOpenAIConfigTests(unittest.TestCase):
    url = "http://127.0.0.1:1/v1"

    def test_only_verified_loopback_urls_are_accepted(self):
        invalid = (
            "http://example.com", "http://192.168.1.5", "http://0.0.0.0", "http://[::]",
            "http://[::ffff:127.0.0.1]", "https://127.0.0.1", "http://user:pass@127.0.0.1",
            "http://127.0.0.1/v1?", "http://127.0.0.1:0",
        )
        for url in invalid:
            with self.subTest(url=url), self.assertRaises(ValueError):
                OpenAICompatLocalAdapter("local-test", base_url=url, model="test-model")
        for url in ("http://[::1]/v1", "http://127.3.4.5/v1"):
            with self.subTest(url=url):
                self.assertTrue(OpenAICompatLocalAdapter("local-test", base_url=url, model="test-model").discover().healthy)
        with patch.object(Path, "open", return_value=io.StringIO("127.0.0.1 mixed\n192.168.1.5 mixed\n")):
            with self.assertRaises(ValueError):
                OpenAICompatLocalAdapter("local-test", base_url="http://mixed", model="test-model")
        with patch.object(Path, "open", return_value=io.StringIO("127.0.0.1 local-alias\n::1 local-alias\n")):
            adapter = OpenAICompatLocalAdapter("local-test", base_url="http://local-alias/v1", model="test-model")
            self.assertTrue(adapter.discover().healthy)

    def test_config_rejects_credentials_and_non_boolean_enablement(self):
        for overrides in (
            {"api_key": "fixture"},
            {"base_url": "http://user:password@127.0.0.1/v1"},
            {"enabled": "true"},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                GlobalConfig.from_dict({"adapter_configs": {"local-test": {
                    "enabled": True, "base_url": self.url, "model": "test-model", **overrides,
                }}})

    def test_only_the_exact_class_is_trusted(self):
        class UntrustedAdapter(OpenAICompatLocalAdapter):
            pass

        with self.assertRaises(SecurityError):
            AdapterRegistry([UntrustedAdapter("local-test", base_url=self.url, model="test-model")])

    def test_cli_validation_and_managed_launch_tracking(self):
        engine, delegate = make_dispatch(self, self.url, [])
        adapter = engine.registry.get("local-test")
        sent = []

        def post(payload, deadline, interrupted, authorize_launch):
            authorize_launch(lambda: sent.append(json.loads(payload)))
            return 200, completion(), None

        with patch.object(adapter, "_post", side_effect=post):
            verify_dispatch(self, engine, delegate(provider="local-test"))
        self.assertIn("/literal prompt", sent[0]["messages"][0]["content"])


def make_dispatch(case, url, calls):
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    root = Path(tmp.name)
    project_path = root / "project"
    project_path.mkdir()
    paths = resolve_paths(root / "state")
    config = GlobalConfig.from_dict({"adapter_configs": {
        "local-test": {"enabled": True, "base_url": url, "model": "test-model"},
        "local-disabled": {"enabled": False, "base_url": "http://example.com"},
        "local-unset": {"base_url": url, "model": "test-model"},
    }})
    save_global_config(paths, config)
    engine = OksokoEngine(paths=paths)
    case.assertIsNone(engine.registry.get("local-disabled"))
    case.assertIsNone(engine.registry.get("local-unset"))
    case.assertTrue(engine.registry.validate_adapter("local-test")["manifest"]["trusted"])
    with redirect_stdout(io.StringIO()) as output:
        case.assertEqual(main(["adapters", "validate", "local-test", "--json"], engine=engine), 0)
    case.assertTrue(json.loads(output.getvalue())["adapters"][0]["valid"])
    case.assertEqual(calls, [])

    project = engine.init_project(project_path, allowed_providers=["local-test"])
    parent = engine.store.create_director_session(
        project.project_id, "fixture-director", Mode.TEAM, permission_scope=PermissionScope.WORKSPACE_WRITE,
    )
    case.addCleanup(engine.store.release_session, parent.session_id)

    def delegate(**kwargs):
        return engine.delegate_subtask(
            project_path=project_path, parent_session_id=parent.session_id,
            parent_fencing_token=parent.fencing_token, parent_task_id=None,
            spec=SubtaskSpec(description="/literal prompt", timeout_seconds=3, **kwargs),
        )

    with case.assertRaises(WorkerUnavailable):
        delegate()
    with case.assertRaisesRegex(WorkerUnavailable, "file_editing"):
        delegate(provider="local-test", permission_scope=PermissionScope.WORKSPACE_WRITE)
    with case.assertRaisesRegex(WorkerUnavailable, "director_capable"):
        engine._verify_adapter_eligible("local-test", Role.DIRECTOR, PermissionScope.READ_ONLY)
    case.assertEqual(calls, [])

    return engine, delegate


def verify_dispatch(case, engine, result):
    case.assertEqual(result["status"], TaskStatus.SUCCEEDED.value, result)
    case.assertEqual(result["output"], "Hello from loopback")
    task_id = result["task_id"]
    case.assertTrue(engine.store.completion_verified(task_id))
    attempt, = engine.store.list_attempts(task_id)
    case.assertIsNone(attempt["pid"])
    case.assertTrue(attempt["launch_acknowledged"])
