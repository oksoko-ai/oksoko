"""Offline MCP launch and effective state propagation regressions."""

import json
import os
import shlex
import subprocess
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from oksoko.cli import main
from oksoko.mcp_server import render_integration_dry_run
from oksoko.models import WorkspaceType


class MCPEntryTests(unittest.TestCase):
    def setUp(self):
        td = TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.home = self.root / "home 'ü'"
        self.home.mkdir()
        self.project = self.root / "project 'ü'"
        self.project.mkdir()
        self.clean = {"HOME": str(self.home), "TMPDIR": str(self.root), "PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"}
        self.xdg = {f"XDG_{key}_HOME": str(self.root / f"directories '{key}' ü")
                    for key in ("CONFIG", "DATA", "STATE")}

    def test_clean_client_uses_same_store_and_quoted_entry(self):
        from oksoko.platform import get_platform

        with patch.dict(os.environ, self.clean | self.xdg, clear=True):
            with redirect_stdout(StringIO()):
                self.assertEqual(main(["--project", str(self.project), "init", "--workspace-type",
                                       WorkspaceType.GENERAL_CHAT.value]), 0)
            config = render_integration_dry_run(project_path=str(self.project))
        entry = config["claude_code (~/.claude.json or .mcp.json)"]["mcpServers"]["oksoko"]
        expected = {key: str(Path(value).resolve()) for key, value in self.xdg.items()}
        if get_platform().os_family == "macos":
            import hashlib

            roots = [str(Path(expected[f"XDG_{kind}_HOME"]) / "oksoko") for kind in ("CONFIG", "DATA", "STATE")]
            expected["OKSOKO_HOME"] = ""
            expected["OKSOKO_MCP_ROOTS_SHA256"] = hashlib.sha256(json.dumps(roots).encode()).hexdigest()
        self.assertEqual(entry["env"], expected)
        self.assertEqual(tomllib.loads(config["codex_cli (~/.codex/config.toml)"])["mcp_servers"]["oksoko"], entry)
        stdio = '{"jsonrpc":"2.0","id":1,"method":"initialize"}\n{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n'
        invocations = (
            ([entry["command"], *entry["args"]], self.clean | entry["env"]),
            (shlex.split(config["antigravity_cli (command)"]), self.clean),
        )
        for command, env in invocations:
            reply = subprocess.run(command, env=env, input=stdio, text=True, capture_output=True, timeout=10)
            self.assertEqual(reply.returncode, 0, reply.stderr)
            _, listing = map(json.loads, reply.stdout.splitlines())
            self.assertEqual({row["name"] for row in listing["result"]["tools"]},
                             {"oksoko_status", "oksoko_quota", "oksoko_read_memory", "oksoko_trace", "oksoko_route_explain"})
        self.assertEqual(list(self.home.iterdir()), [])

    def test_mcp_serve_never_creates_missing_state(self):
        with patch.dict(os.environ, self.clean | self.xdg, clear=True), redirect_stderr(StringIO()) as err:
            self.assertEqual(main(["--project", str(self.project), "mcp-serve"]), 1)
        self.assertIn("MCP requires existing state", err.getvalue())
        self.assertIn("XDG", err.getvalue())
        self.assertFalse(any(Path(value).exists() for value in self.xdg.values()))
        self.assertEqual(list(self.home.iterdir()), [])
