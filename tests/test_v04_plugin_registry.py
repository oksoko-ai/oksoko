"""Offline CLI tests for persistent external adapter registration."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from oksoko.cli import main


class PluginRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp).resolve()
        self.marker = self.root / "executed"
        self.executable = self.root / "fixture-adapter"
        self.executable.write_text(
            f"#!/bin/sh\n: > {shlex.quote(str(self.marker))}\nexit 1\n", encoding="utf-8",
        )
        self.executable.chmod(0o700)
        self.oksoko_home = self.root / "oksoko"
        self.config_file = self.oksoko_home / "config" / "config.json"
        self.env = {
            "HOME": str(self.root),
            "OKSOKO_HOME": str(self.oksoko_home),
            "PATH": str(self.root),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        }
        self.addCleanup(lambda: self.assertFalse(self.marker.exists(), "Listing or registration ran the executable"))

    def run_cli(self, *args: str, fresh_process: bool = False, **env: str) -> subprocess.CompletedProcess[str]:
        argv = ["adapters", *args]
        environment = {**self.env, **env}
        if fresh_process:
            return subprocess.run(
                [sys.executable, "-B", "-W", "default", "-m", "oksoko", *argv],
                env=environment, cwd=self.root, capture_output=True, text=True, timeout=10,
            )
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, environment, clear=True), redirect_stdout(stdout), redirect_stderr(stderr):
            status = main(argv)
        return subprocess.CompletedProcess(argv, status, stdout.getvalue(), stderr.getvalue())

    def cli_ok(self, *args: str, fresh_process: bool = False) -> dict[str, Any]:
        result = self.run_cli(*args, fresh_process=fresh_process)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def cli_refuses(self, message: str, *args: str, **env: str) -> None:
        result = self.run_cli(*args, **env)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(message, result.stderr)

    def register(self, *args: str) -> dict[str, Any]:
        return self.cli_ok("register", "local-fixture", "--executable", str(self.executable), "--confirm", *args)

    def list_plugin(self) -> dict[str, Any]:
        return self.cli_ok("list", "local-fixture", "--json")["adapters"][0]

    def test_fresh_process_lists_metadata_without_running_executable(self) -> None:
        # Protect against running provider discovery as part of an unfiltered listing.
        (self.root / "codex").symlink_to(self.executable)
        descriptor = self.register("--contract-version", "1.0", "--permission", "workspace_read",
                                   "--permission", "subprocess")
        self.assertEqual(descriptor, {
            "name": "local-fixture",
            "executable": str(self.executable),
            "sha256": hashlib.sha256(self.executable.read_bytes()).hexdigest(),
            "contract_version": "1.0",
            "declared_permissions": ["workspace_read", "subprocess"],
            "registered_at": descriptor["registered_at"],
        })
        self.assertTrue(descriptor["registered_at"])
        self.assertEqual(json.loads(self.config_file.read_bytes())["registered_plugins"], {"local-fixture": descriptor})
        result = self.cli_ok("list", "--json", fresh_process=True)
        self.assertIn({"adapter": "local-fixture", **descriptor, "digest_verified": True}, result["adapters"])
        self.assertEqual(result, self.cli_ok("list"))

    def test_confirmed_removal_survives_restart(self) -> None:
        self.register()
        removal = self.cli_ok("unregister", "local-fixture", "--confirm", fresh_process=True)
        self.assertTrue(removal["removed"])
        names = [item["adapter"] for item in self.cli_ok("list", "--json", fresh_process=True)["adapters"]]
        self.assertNotIn("local-fixture", names)
        self.assertEqual(json.loads(self.config_file.read_bytes())["registered_plugins"], {})

    def test_missing_confirmation_preserves_config(self) -> None:
        self.cli_refuses("requires --confirm", "register", "local-fixture", "--executable", str(self.executable))
        self.assertFalse(self.oksoko_home.exists())
        self.register()
        before = self.config_file.read_bytes()
        self.cli_refuses("requires --confirm", "unregister", "local-fixture")
        self.cli_refuses("requires --confirm", "register", "another", "--executable", str(self.executable))
        self.assertEqual(self.config_file.read_bytes(), before)

    def test_name_collisions_preserve_original(self) -> None:
        descriptor = self.register()
        before = self.config_file.read_bytes()
        other = self.root / "other"
        other.write_text("different executable", encoding="utf-8")
        for name in ("codex", "offline-process", "local-fixture"):
            with self.subTest(name=name):
                self.cli_refuses("already", "register", name, "--executable", str(other), "--confirm")
                self.assertEqual(self.config_file.read_bytes(), before)
        self.assertEqual(self.list_plugin()["sha256"], descriptor["sha256"])

    def test_changed_executable_requires_fresh_approval(self) -> None:
        descriptor = self.register()
        before = self.config_file.read_bytes()
        self.executable.write_bytes(self.executable.read_bytes() + b"# changed\n")
        item = self.list_plugin()
        self.assertIs(item["digest_verified"], False)
        self.assertEqual(item["sha256"], descriptor["sha256"])
        self.cli_refuses("already registered", "register", "local-fixture", "--executable",
                         str(self.executable), "--confirm")
        self.assertEqual(self.config_file.read_bytes(), before)
        self.cli_ok("unregister", "local-fixture", "--confirm")
        self.assertNotEqual(self.register()["sha256"], descriptor["sha256"])
        self.assertIs(self.list_plugin()["digest_verified"], True)

    def test_managed_workers_cannot_change_or_list_registrations(self) -> None:
        self.register()
        before = self.config_file.read_bytes()
        for managed in ({"OKSOKO_MANAGED": "1"}, {"OKSOKO_MANAGED_ROLE": "worker"}):
            with self.subTest(managed=managed):
                self.cli_refuses("Managed workers", "register", "another", "--executable",
                                 str(self.executable), "--confirm", **managed)
                self.cli_refuses("Managed workers", "unregister", "local-fixture", "--confirm", **managed)
                self.cli_refuses("Managed workers", "list", "--json", **managed)
                self.assertEqual(self.config_file.read_bytes(), before)

    def test_invalid_paths_and_permissions_are_rejected(self) -> None:
        link = self.root / "linked-executable"
        link.symlink_to(self.executable)
        linked_dir = self.root / "linked-parent"
        linked_dir.symlink_to(self.root, target_is_directory=True)
        options = (
            ("--executable", self.executable.name),
            ("--executable", str(self.root)),
            ("--executable", str(self.root / "missing")),
            ("--executable", str(link)),
            ("--executable", str(linked_dir / self.executable.name)),
            ("--executable", str(self.executable), "--permission", "arbitrary"),
            ("--executable", str(self.executable), "--contract-version", "2.0"),
        )
        for args in options:
            with self.subTest(args=args):
                result = self.run_cli("register", "local-fixture", *args, "--confirm")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertFalse(self.config_file.exists())

    def test_missing_or_symlinked_executable_fails_verification(self) -> None:
        self.register()
        replacement = self.root / "replacement"
        self.executable.rename(replacement)
        self.assertIs(self.list_plugin()["digest_verified"], False)
        self.executable.symlink_to(replacement)
        self.assertIs(self.list_plugin()["digest_verified"], False)
