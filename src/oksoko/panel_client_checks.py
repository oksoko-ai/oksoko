"""Offline checks of the panel's local Oksoko CLI and MCP transport."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from oksoko import client_integrations as clients, integrations
from oksoko.adapters.context import SOURCE_MCP_LAUNCHER


def check_connection(paths, profile_id: str, mode: str) -> dict:
    profiles = {item.profile_id: item for item in clients.discover_client_profiles(paths)}
    if profile_id not in profiles or mode not in (clients.SKILL_ONLY, clients.READONLY, clients.WORKFLOWS):
        raise ValueError("Invalid client selection")
    profile = profiles[profile_id]
    result = {"client_session_verified": False, "cli": None, "mcp": None, "tools": None}
    cli = mode == clients.SKILL_ONLY
    result["cli" if cli else "mcp"] = False
    # Never execute a client file's command, arguments or environment. Run only
    # this installation, and report client-side discovery as unverified.
    command = [sys.executable, "-I", "-B", "-c", SOURCE_MCP_LAUNCHER, str(Path(__file__).resolve().parents[1])]
    frames = ""
    try:
        if cli:
            command.extend(["--json", "setup", "check"])
        else:
            _, actual = clients._parse(integrations._load(profile.mcp_path), profile.provider == "codex")
            key = None
            if mode == clients.WORKFLOWS:
                key, _ = clients.panel_workflow_owner(paths, actual)
            elif actual != clients._entry(paths, mode, None, key):
                return result
            command.extend(["mcp-serve", "--multi-project"])
            if mode == clients.READONLY:
                command.append("--read-only")
            else:
                command.extend(["--external-workflows", "--external-owner-key-file", str(key)])
            frames = "".join(json.dumps(message) + "\n" for message in (
                {"jsonrpc": "2.0", "method": "initialize", "id": 1, "params": {
                    "protocolVersion": "2024-11-05", "capabilities": {},
                    "clientInfo": {"name": "oksoko-panel", "version": "1"}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "method": "tools/list", "id": 2},
            ))
        with tempfile.TemporaryDirectory() as cwd:
            probe = subprocess.run(command, input=frames.encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   shell=False, cwd=cwd, timeout=12, env={**os.environ, **clients._environment(paths)})
        if probe.returncode:
            return result
        if cli:
            result["cli"] = isinstance(json.loads(probe.stdout).get("tools"), dict)
        else:
            replies = {r["id"]: r.get("result", {}) for r in map(json.loads, probe.stdout.splitlines())}
            result["mcp"] = replies[1]["serverInfo"]["name"] == "oksoko"
            names = {tool["name"] for tool in replies[2]["tools"]}
            workflow = {"oksoko_work_submit", "oksoko_work_status"}
            result["tools"] = result["mcp"] and {"oksoko_projects", "oksoko_status"} <= names and (
                workflow <= names if mode == clients.WORKFLOWS else not any(n.startswith("oksoko_work_") for n in names))
    except (AttributeError, KeyError, OSError, ValueError, TypeError, subprocess.TimeoutExpired):
        pass
    return result
