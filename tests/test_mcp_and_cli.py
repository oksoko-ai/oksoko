"""Tests for MCP stdio server authorization, CLI commands, extensibility, and install/uninstall."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock, patch

from oksoko.adapters.base import AdapterCapabilities
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main as cli_main
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine
from oksoko.external_jobs import ExternalDispatchRequest, supervise_external_job
from oksoko.mcp_server import (
    EXTERNAL_JOB_CANCEL, EXTERNAL_JOB_RECEIPT, EXTERNAL_JOB_RESERVE, EXTERNAL_JOB_START,
    EXTERNAL_WORKER_PREFLIGHT, UPDATE_CHECK, OksokoMCPServer,
)
from oksoko.models import Availability, CapabilitySupport, PermissionScope, QuotaSnapshot
from oksoko.platform import get_platform


class TestMcpCliAndExtensibility(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve(strict=True)
        self.proj = self.root / "mcp_proj"
        self.proj.mkdir()
        self.paths = resolve_paths(self.root / "oksoko_home")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_workflow_integration_preserves_configured_folder_root_without_writing_state(self) -> None:
        key = self.root / "owner.key"
        flags = ["--external-workflows", "--external-owner-key-file", str(key)]
        settings = {
            "OKSOKO_HOME": str(self.root.resolve(strict=True) / "oksoko_home"),
        }
        with patch.dict(os.environ, {**settings, "OKSOKO_WEB_PROJECT_ROOT": str(self.root)}):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(cli_main(["--json", "--project", str(self.proj), "integrate", "--dry-run", *flags]), 0)
            preview = json.loads(output.getvalue())
        expected = settings.copy()
        if get_platform().os_family == "macos":
            import hashlib

            home = Path(settings["OKSOKO_HOME"])
            roots = [str(home / kind) for kind in ("config", "data", "state")]
            expected["OKSOKO_MCP_ROOTS_SHA256"] = hashlib.sha256(json.dumps(roots).encode()).hexdigest()
        for client in ("claude_code (~/.claude.json or .mcp.json)", "antigravity_cli (mcp_config.json)"):
            server = preview[client]["mcpServers"]["oksoko"]
            self.assertEqual(server["env"], expected)
            self.assertEqual(server["args"][-3:], ["--external-owner-key-file", str(key), "--external-workflows"])
        server = tomllib.loads(preview["codex_cli (~/.codex/config.toml)"])["mcp_servers"]["oksoko"]
        self.assertEqual(server["env"], expected)
        self.assertEqual(sorted(self.root.iterdir()), [self.proj])

    def test_external_worker_preflight_is_opt_in_and_uses_cached_quota(self) -> None:
        engine = OksokoEngine(
            paths=self.paths,
            registry=AdapterRegistry([FakeAdapter("codex"), FakeAdapter("claude")]),
        )
        project = engine.init_project(self.proj, allowed_providers=["codex", "claude"])

        def request(server: OksokoMCPServer, method: str, **params) -> dict:
            return server.handle_message({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})

        default = OksokoMCPServer(engine, bound_project_path=self.proj)
        opted_in = OksokoMCPServer(engine, bound_project_path=self.proj, external_worker="codex")
        for server in (default, opted_in):
            request(server, "initialize")
        self.assertNotIn(EXTERNAL_WORKER_PREFLIGHT, {
            tool["name"] for tool in request(default, "tools/list")["result"]["tools"]
        })
        self.assertTrue(request(default, "tools/call", name=EXTERNAL_WORKER_PREFLIGHT)["result"]["isError"])
        self.assertEqual(
            {tool["name"] for tool in request(opted_in, "tools/list")["result"]["tools"]},
            {"oksoko_status", "oksoko_quota", "oksoko_read_memory", "oksoko_trace", "oksoko_route_explain",
             EXTERNAL_WORKER_PREFLIGHT, UPDATE_CHECK},
        )
        override = request(opted_in, "tools/call", name=EXTERNAL_WORKER_PREFLIGHT, arguments={"provider": "claude"})
        self.assertEqual(override["error"]["code"], -32602)

        def preflight() -> dict:
            response = request(opted_in, "tools/call", name=EXTERNAL_WORKER_PREFLIGHT)["result"]
            self.assertFalse(response["isError"], response)
            return json.loads(response["content"][0]["text"])

        with (
            patch.object(engine.registry, "safe_probe_quota", side_effect=AssertionError("Unexpected quota probe")),
            patch.object(engine.registry, "safe_discover", side_effect=AssertionError("Unexpected provider discovery")),
        ):
            missing = preflight()
            self.assertEqual(missing["project_id"], project.project_id)
            self.assertEqual(missing["worker_profile"], "codex")
            self.assertEqual(missing["permission_scope"], "read_only")
            self.assertFalse(missing["dispatch_authorized"])
            self.assertEqual(missing["cached_quota_observation"], {"state": "missing"})
            engine.set_quota_snapshot(QuotaSnapshot(provider="codex", availability=Availability.AVAILABLE))
            self.assertEqual(preflight()["cached_quota_observation"]["state"], "fresh")

        engine.update_project_config(self.proj, allowed_providers=["claude"])
        revoked = request(opted_in, "tools/call", name=EXTERNAL_WORKER_PREFLIGHT)["result"]
        self.assertTrue(revoked["isError"])
        self.assertIn("not allowed", revoked["content"][0]["text"])
        self.assertIsNone(engine.store.get_lease(project.project_id))

    def test_update_check_uses_only_the_authorized_external_client_scope(self) -> None:
        engine = OksokoEngine(paths=self.paths, registry=AdapterRegistry([FakeAdapter("codex")]))
        engine.init_project(self.proj, allowed_providers=["codex"])
        cached = {"status": "unknown", "current_version": "0.4.8", "latest_version": None,
                  "release_url": None, "apply_supported": True}
        available = {**cached, "status": "update_available", "latest_version": "0.4.9",
                     "release_url": "https://github.com/oksoko-ai/oksoko/releases/tag/v0.4.9"}
        status = Mock(side_effect=lambda paths, *, refresh: {
            **(available if refresh else cached), "cache_path": str(self.root),
        })
        self.enterContext(patch.dict(sys.modules, {"oksoko.updates": SimpleNamespace(get_update_status=status)}))

        def connect(**options):
            server = OksokoMCPServer(engine, bound_project_path=self.proj, **options)
            server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            return server

        def list_tools(server):
            reply = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            return {tool["name"] for tool in reply["result"]["tools"]}

        def call(server, name=UPDATE_CHECK, **arguments):
            return server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                          "params": {"name": name, "arguments": arguments}})

        def read(reply):
            result = reply["result"]
            self.assertFalse(result["isError"], result)
            return json.loads(result["content"][0]["text"])

        default = connect()
        control = connect(read_only=False)
        worker = connect(external_worker="codex")
        workflows = connect(external_workflows=True, external_owner_fingerprint="a" * 64)
        self.assertEqual(len(list_tools(default)), 5)
        for server in (default, control):
            self.assertNotIn(UPDATE_CHECK, list_tools(server))
            self.assertTrue(call(server)["result"]["isError"])
        self.assertIn(UPDATE_CHECK, list_tools(workflows))
        self.assertNotIn(EXTERNAL_WORKER_PREFLIGHT, list_tools(workflows))
        self.assertEqual(call(workflows, apply=True)["error"]["code"], -32602)
        with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "worker"}):
            self.assertEqual(list_tools(worker), set())
            self.assertTrue(call(worker)["result"]["isError"])
            self.assertTrue(call(workflows)["result"]["isError"])
        with patch.object(engine.store, "get_project_by_path", return_value=None):
            self.assertTrue(call(workflows)["result"]["isError"])
        status.assert_not_called()

        self.assertEqual(read(call(worker, EXTERNAL_WORKER_PREFLIGHT))["update"], cached)
        status.assert_called_once_with(self.paths, refresh=False)
        for server in (worker, workflows):
            self.assertEqual(read(call(server)), available)
            status.assert_called_with(self.paths, refresh=True)

        status.reset_mock()
        engine.update_project_config(self.proj, allowed_providers=[])
        self.assertTrue(call(worker)["result"]["isError"])
        status.assert_not_called()

    def test_external_receipt_survives_reconnect_and_is_scoped_to_its_owner(self) -> None:
        engine = OksokoEngine(
            paths=self.paths, registry=AdapterRegistry([FakeAdapter("codex"), FakeAdapter("claude")]),
        )
        project = engine.init_project(self.proj, allowed_providers=["codex", "claude"])
        other_project = self.root / "other_project"
        other_project.mkdir()
        engine.init_project(other_project, allowed_providers=["codex"])

        def connect(owner: str | None, *, path: Path = self.proj, worker: str = "codex") -> OksokoMCPServer:
            server = OksokoMCPServer(
                engine, bound_project_path=path, external_worker=worker, external_owner_fingerprint=owner,
            )
            server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            return server

        def call(server: OksokoMCPServer, name: str, **arguments) -> tuple[bool, str]:
            reply = server.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })["result"]
            return reply["isError"], reply["content"][0]["text"]

        owner = "a" * 64
        submission = {"request_id": "first-request", "description": "Read the public README"}
        with (
            patch.object(engine.registry, "safe_probe_quota", side_effect=AssertionError("Unexpected quota probe")),
            patch.object(engine, "dispatch_external_job", side_effect=AssertionError("Unexpected provider dispatch")),
            ThreadPoolExecutor(max_workers=4) as concurrent,
        ):
            responses = list(concurrent.map(lambda _: call(connect(owner), EXTERNAL_JOB_RESERVE, **submission), range(4)))
            self.assertTrue(all(not error for error, _ in responses), responses)
            receipts = [json.loads(response) for _, response in responses]
            self.assertEqual(receipts, [receipts[0]] * 4)
            job_id = receipts[0]["job_id"]
            self.assertEqual(
                json.loads(call(connect(owner), EXTERNAL_JOB_RECEIPT, job_id=job_id)[1]),
                {"job_id": job_id, "worker_profile": "codex", "status": "reserved"},
            )
            for server in (connect(None), connect("b" * 64), connect(owner, path=other_project),
                           connect(owner, worker="claude")):
                self.assertTrue(call(server, EXTERNAL_JOB_RECEIPT, job_id=job_id)[0])
                self.assertTrue(call(server, EXTERNAL_JOB_CANCEL, job_id=job_id)[0])
            changed = call(connect(owner), EXTERNAL_JOB_RESERVE, **dict(submission, description="Different job"))
            self.assertTrue(changed[0])
            self.assertIn("already bound", changed[1])
            self.assertTrue(call(connect(owner, worker="claude"), EXTERNAL_JOB_RESERVE, **submission)[0])

            cancellations = list(concurrent.map(
                lambda _: call(connect(owner), EXTERNAL_JOB_CANCEL, job_id=job_id), range(4),
            ))
            self.assertTrue(all(not error for error, _ in cancellations), cancellations)
            canceled = {"job_id": job_id, "worker_profile": "codex", "status": "canceled"}
            self.assertEqual([json.loads(response) for _, response in cancellations], [canceled] * 4)
            for result in (call(connect(owner), EXTERNAL_JOB_RECEIPT, job_id=job_id),
                           call(connect(owner), EXTERNAL_JOB_RESERVE, **submission)):
                self.assertFalse(result[0], result)
                self.assertEqual(json.loads(result[1]), canceled)

        events = engine.store.list_events(project_id=project.project_id, event_type="external_job.reserved")
        self.assertEqual(len(events), 1)
        canceled_events = engine.store.list_events(project_id=project.project_id, event_type="external_job.canceled")
        self.assertEqual(len(canceled_events), 1)
        self.assertIsNone(engine.store.get_lease(project.project_id))
        self.assertEqual(engine.store.list_tasks(project_id=project.project_id), [])

    def test_external_dispatch_runs_once_and_reconnect_can_cancel_a_real_fixture_process(self) -> None:
        worker = FakeAdapter("codex", script=[
            FakeScriptStep(stdout="The reference is README.md."),
            FakeScriptStep(sleep_seconds=15),
            FakeScriptStep(returncode=1, stderr="429 quota exceeded"),
        ])
        peer = FakeAdapter("claude")
        engine = OksokoEngine(paths=self.paths, registry=AdapterRegistry([worker, peer]))
        project = engine.init_project(self.proj, allowed_providers=["codex", "claude"], auto_failover=True)

        def launch(request: ExternalDispatchRequest) -> dict:
            results = Queue()
            thread = threading.Thread(target=supervise_external_job, args=(engine, request, results.put))
            thread.start()
            return results.get(timeout=5)

        def connect(*, dispatch: bool = True) -> OksokoMCPServer:
            server = OksokoMCPServer(
                engine, bound_project_path=self.proj, external_worker="codex",
                external_owner_fingerprint="a" * 64, external_dispatch=dispatch,
                external_launcher=launch,
            )
            server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            return server

        def call(server: OksokoMCPServer, tool: str, **arguments) -> dict:
            response = server.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            })["result"]
            self.assertFalse(response["isError"], response)
            return json.loads(response["content"][0]["text"])

        def wait_until(job_id: str, condition) -> dict:
            monitor = connect(dispatch=False)
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                receipt = call(monitor, EXTERNAL_JOB_RECEIPT, job_id=job_id)
                if condition(receipt):
                    return receipt
                time.sleep(0.05)
            self.fail(f"External job did not settle: {receipt}")

        description = "Inspect README.md"
        server = connect()
        first = call(server, EXTERNAL_JOB_RESERVE, request_id="first", description=description)
        with ThreadPoolExecutor(max_workers=4) as concurrent:
            starts = list(concurrent.map(
                lambda _: call(connect(), EXTERNAL_JOB_START, job_id=first["job_id"], description=description),
                range(4),
            ))
        self.assertEqual({start["job_id"] for start in starts}, {first["job_id"]})
        finished = wait_until(first["job_id"], lambda row: row["status"] == "succeeded")
        self.assertEqual(finished["result"], "The reference is README.md.")
        self.assertEqual(finished["authorized_launches"], 1)
        self.assertEqual(len(worker.calls), 1)
        self.assertEqual(worker.calls[0].permission_scope, PermissionScope.READ_ONLY)
        operator_status = call(connect(dispatch=False), "oksoko_status", project_path=str(self.proj))
        self.assertEqual(operator_status["tasks"], [])

        second = call(server, EXTERNAL_JOB_RESERVE, request_id="second", description=description)
        call(server, EXTERNAL_JOB_START, job_id=second["job_id"], description=description)
        try:
            running = wait_until(second["job_id"], lambda row: row.get("authorized_launches") == 1)
            pid = engine.store.list_attempts(running["task_id"])[0]["pid"]
            self.assertTrue(get_platform().is_process_group_alive(pid))
        finally:
            canceled = call(connect(dispatch=False), EXTERNAL_JOB_CANCEL, job_id=second["job_id"])
        self.assertEqual(canceled["status"], "canceled")
        self.assertFalse(get_platform().is_process_group_alive(pid))
        self.assertEqual(call(connect(), EXTERNAL_JOB_START, job_id=second["job_id"],
                              description=description)["status"], "canceled")
        deadline = time.monotonic() + 5
        while (lease := engine.store.get_lease(project.project_id)) and lease.active and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(lease and lease.active)

        third = call(server, EXTERNAL_JOB_RESERVE, request_id="third", description=description)
        call(server, EXTERNAL_JOB_START, job_id=third["job_id"], description=description)
        denied = wait_until(third["job_id"], lambda row: row["status"] == "paused_quota")
        self.assertEqual(denied["authorized_launches"], 1)
        self.assertEqual(len(worker.calls), 3)
        self.assertEqual(peer.calls, [])

    def test_mcp_stdio_protocol_and_role_authorization(self) -> None:
        eng = OksokoEngine(
            paths=self.paths,
            registry=AdapterRegistry([FakeAdapter("claude"), FakeAdapter("codex")]),
        )
        eng.init_project(self.proj, allowed_providers=["claude", "codex"])
        server = OksokoMCPServer(eng, bound_project_path=self.proj, read_only=False)

        # 1. Initialize + tools/list via NDJSON stdio
        req_lines = "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
            ]
        ) + "\n"
        out_buf = io.BytesIO()
        server.serve_stdio(io.BytesIO(req_lines.encode("utf-8")), out_buf)
        responses = [json.loads(line) for line in out_buf.getvalue().decode("utf-8").splitlines() if line]
        self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "oksoko")
        tool_names = {t["name"] for t in responses[1]["result"]["tools"]}
        self.assertIn("oksoko_delegate_worker", tool_names)

        # 2. Worker trying to register as director MUST be blocked
        spoof = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "oksoko_register_session",
                    "arguments": {
                        "project_path": str(self.proj),
                        "provider": "codex",
                        "caller_role": "worker",
                    },
                },
            }
        )
        self.assertTrue(spoof["result"]["isError"])
        self.assertIn("UNAUTHORIZED", spoof["result"]["content"][0]["text"])

        # 3. Legitimate director registers and delegates a worker
        reg_resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "oksoko_register_session",
                    "arguments": {"project_path": str(self.proj), "provider": "claude"},
                },
            }
        )
        self.assertFalse(reg_resp["result"]["isError"])
        sess_data = json.loads(reg_resp["result"]["content"][0]["text"])

        # 4. Unauthorized fencing token on delegate MUST fail
        bad_del = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "oksoko_delegate_worker",
                    "arguments": {
                        "project_path": str(self.proj),
                        "session_id": sess_data["session_id"],
                        "fencing_token": sess_data["fencing_token"] + 77,
                        "description": "Unauthorized subtask",
                    },
                },
            }
        )
        self.assertTrue(bad_del["result"]["isError"])

        # 5. Valid director delegates cleanly
        good_del = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "oksoko_delegate_worker",
                    "arguments": {
                        "project_path": str(self.proj),
                        "session_id": sess_data["session_id"],
                        "fencing_token": sess_data["fencing_token"],
                        "description": "Authorized worker review",
                        "provider": "codex",
                    },
                },
            }
        )
        self.assertFalse(good_del["result"]["isError"])
        eng.store.release_session(sess_data["session_id"])

    def test_single_adapter_degradation_and_custom_adapter_extensibility(self) -> None:
        # Custom provider added with ZERO Core changes + missing capability reported cleanly
        custom = FakeAdapter(
            "opencode",
            script=[FakeScriptStep(returncode=0, stdout="Custom adapter succeeded")],
            capabilities_override=AdapterCapabilities(
                headless_exec=CapabilitySupport.SUPPORTED,
                director_capable=CapabilitySupport.SUPPORTED,
                readonly_sandbox=CapabilitySupport.SUPPORTED,
                quota_telemetry=CapabilitySupport.UNSUPPORTED,
                lifecycle_hooks=CapabilitySupport.UNSUPPORTED,
            ),
        )
        missing = FakeAdapter("claude", installed=False)
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([custom, missing]))
        eng.init_project(self.proj, allowed_providers=["opencode", "claude"])

        doc = eng.doctor()
        self.assertTrue(doc["ok"])
        by_name = {a["provider"]: a for a in doc["adapters"]}
        self.assertFalse(by_name["claude"]["installed"])
        self.assertEqual(by_name["opencode"]["capabilities"]["quota_telemetry"], "unsupported")

        outcome = eng.run_managed_task(project_path=self.proj, prompt="Run on custom adapter")
        self.assertEqual(outcome.director_provider, "opencode")
        self.assertEqual(outcome.final_output, "Custom adapter succeeded")

    def test_cli_end_to_end_and_idempotent_install_uninstall(self) -> None:
        eng = OksokoEngine(
            paths=self.paths,
            registry=AdapterRegistry([FakeAdapter("claude"), FakeAdapter("codex")]),
        )
        self.assertEqual(
            cli_main(
                ["--json", "--project", str(self.proj), "init", "--allow", "claude,codex", "--reserve", "claude=15"],
                engine=eng,
            ),
            0,
        )
        self.assertEqual(
            cli_main(["--json", "--project", str(self.proj), "run", "--agent", "claude", "Hello"], engine=eng),
            0,
        )
        self.assertEqual(
            cli_main(["--json", "--project", str(self.proj), "handover", "--to", "codex"], engine=eng),
            0,
        )
        self.assertEqual(
            cli_main(["--json", "--project", str(self.proj), "status"], engine=eng),
            0,
        )
        self.assertEqual(
            cli_main(["--json", "--project", str(self.proj), "integrate", "--dry-run"], engine=eng),
            0,
        )

        # Test install.sh (twice -> idempotent) and uninstall.sh inside isolated fake HOME
        fake_home = self.root / "fake_home"
        fake_home.mkdir()
        env = os.environ.copy()
        env["HOME"] = str(fake_home)
        env.pop("XDG_CONFIG_HOME", None)
        env.pop("XDG_DATA_HOME", None)
        env.pop("XDG_STATE_HOME", None)
        repo_root = Path(__file__).resolve().parents[1]

        for _ in range(2):
            res = subprocess.run(
                ["bash", str(repo_root / "scripts" / "install.sh")],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
        wrapper = fake_home / ".local" / "bin" / "oksoko"
        self.assertTrue(wrapper.is_file())

        # Uninstall cleans wrapper cleanly
        unres = subprocess.run(
            ["bash", str(repo_root / "scripts" / "uninstall.sh"), "--purge-state"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(unres.returncode, 0, unres.stderr)
        self.assertFalse(wrapper.exists())


if __name__ == "__main__":
    unittest.main()
