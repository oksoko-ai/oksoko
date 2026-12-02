"""Tests for MCP stdio server authorization, CLI commands, extensibility, and install/uninstall."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from oksoko.adapters.base import AdapterCapabilities
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main as cli_main
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine
from oksoko.mcp_server import OksokoMCPServer
from oksoko.models import CapabilitySupport


class TestMcpCliAndExtensibility(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.proj = self.root / "mcp_proj"
        self.proj.mkdir()
        self.paths = resolve_paths(self.root / "oksoko_home")

    def tearDown(self) -> None:
        self.tmp.cleanup()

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
