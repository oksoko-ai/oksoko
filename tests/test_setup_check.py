"""Offline setup checks through the normal CLI entry point."""

from __future__ import annotations

import io
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from oksoko.cli import _print_setup_check, _setup_check
from oksoko.config import resolve_paths


class SetupCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "home"
        self.bin_dir = self.root / "path-bin"
        self.state = self.root / "oksoko"
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{self.bin_dir}{os.pathsep}relative-bin",
            "OKSOKO_HOME": str(self.state),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        }
        if os.name == "nt":
            for name in ("SystemRoot", "PROCESSOR_ARCHITECTURE", "PROCESSOR_ARCHITEW6432"):
                if name in os.environ:
                    self.env[name] = os.environ[name]
            self.env.update(USERPROFILE=str(self.home), PATHEXT=".exe;.cmd")

    def run_setup(self, *flags: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", "-m", "oksoko", *flags, "setup", "check"],
            cwd=self.root, env={**self.env, **env}, capture_output=True, text=True, timeout=10,
        )

    def trap(self, path: Path, permissions: int = 0o755) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            path.write_text("@echo invoked > trap-invoked\n", encoding="ascii")
        else:
            path.write_text("#!/bin/sh\nprintf invoked > trap-invoked\n", encoding="ascii")
            path.chmod(permissions)

    def test_reports_presence_and_missing_tools_without_running_or_writing(self) -> None:
        suffix = ".exe" if os.name == "nt" else ""
        git = self.bin_dir / ("git" + suffix)
        claude = self.bin_dir / ("claude" + suffix)
        self.trap(git)
        self.trap(claude)
        self.trap(self.bin_dir / "codex", permissions=0o644)
        self.trap(self.root / "relative-bin" / ("codex" + suffix))
        self.trap(self.home / "other-bin" / ("codex" + suffix))
        local_agy = self.home / ".local" / "bin" / "agy"
        if os.name == "nt":
            self.trap(self.root / "codex.cmd")
            local_agy = local_agy.with_suffix(".cmd")
        self.trap(local_agy)
        original_paths = set(self.root.rglob("*"))

        result = self.run_setup("--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["platform"], {
            "os": platform.system(), "arch": platform.machine(), "python_version": platform.python_version(),
        })
        self.assertEqual(report["tools"], {
            "git": {"status": "found", "path": str(git), "source": "PATH"},
            "claude": {"status": "found", "path": str(claude), "source": "PATH"},
            "codex": {"status": "missing", "path": None, "source": None},
            "agy": {"status": "found", "path": str(local_agy), "source": "default install"},
        })
        self.assertEqual(report["provider_checks"], {
            "authentication": "unchecked", "billing": "unchecked", "managed_readiness": "unchecked",
        })
        options = report["provider_options"]
        self.assertEqual(set(options), {"claude", "codex", "agy"})
        self.assertTrue(all(option["optional"] for option in options.values()))
        self.assertEqual(options["claude"]["client_status"], "cli_found")
        self.assertEqual(options["claude"]["next_action"], "verify_cli_and_account")
        self.assertEqual(options["codex"]["client_status"], "cli_missing")
        self.assertEqual(options["codex"]["next_action"], "offer_cli_install")
        self.assertEqual(options["codex"]["install_url"], "https://developers.openai.com/codex/cli/")
        self.assertIn("get approval", options["codex"]["guidance"])
        human = self.run_setup()
        self.assertEqual(human.returncode, 0, human.stderr)
        self.assertIn("Codex (codex): missing", human.stdout)
        self.assertIn("Provider authentication, billing, and managed readiness: unchecked", human.stdout)
        self.assertIn("You can skip any optional provider and continue setup.", human.stdout)
        self.assertIn("Official CLI instructions: https://developers.openai.com/codex/cli/", human.stdout)
        self.assertEqual(set(self.root.rglob("*")), original_paths)
        self.assertFalse(self.state.exists())
        self.assertFalse((self.root / "trap-invoked").exists())

    def test_macos_antigravity_ide_requires_bundle_artifacts_and_defers_to_cli(self) -> None:
        system_apps = self.root / "Applications"
        bundle = system_apps / "Antigravity IDE.app"
        launcher = bundle / "Contents" / "Resources" / "app" / "bin" / "antigravity-ide"
        launcher.parent.mkdir(parents=True)
        (bundle / "Contents" / "Info.plist").touch()
        # The newer Antigravity desktop app has a different bundle and purpose.
        other_app = self.home / "Applications" / "Antigravity.app" / "Contents"
        other_app.mkdir(parents=True)
        (other_app / "Info.plist").touch()
        with (
            patch("oksoko.cli.sys.platform", "darwin"),
            patch("oksoko.cli._MACOS_APPLICATIONS", system_apps),
            patch.object(Path, "home", return_value=self.home),
            patch("oksoko.cli.find_executable_on_path", return_value=None) as find_cli,
        ):
            option = _setup_check()["provider_options"]["agy"]
            self.assertEqual(option["client_status"], "cli_missing")
            self.assertIsNone(option["ide_path"])
            self.trap(launcher)

            with patch.object(Path, "open", side_effect=AssertionError("setup opened a file")):
                report = _setup_check()
            self.assertEqual(report["tools"]["agy"], {"status": "missing", "path": None, "source": None})
            option = report["provider_options"]["agy"]
            self.assertEqual(option["client_status"], "ide_only")
            self.assertEqual(option["ide_path"], str(bundle))
            self.assertEqual(option["next_action"], "offer_cli_install")
            self.assertEqual(option["install_url"], "https://antigravity.google/download#antigravity-cli")
            with redirect_stdout(io.StringIO()) as stream:
                _print_setup_check(report)
            self.assertIn(f"Antigravity IDE detected at {bundle}.", stream.getvalue())
            self.assertIn("The agy CLI is required for managed jobs.", stream.getvalue())

            user_bundle = self.home / "Applications" / bundle.name
            shutil.copytree(bundle, user_bundle)
            self.assertEqual(_setup_check()["provider_options"]["agy"]["ide_path"], str(user_bundle))

            agy = self.bin_dir / "agy"
            self.trap(agy)
            find_cli.side_effect = lambda name: str(agy) if name == "agy" else None
            report = _setup_check()
            self.assertEqual(report["tools"]["agy"], {"status": "found", "path": str(agy), "source": "PATH"})
            self.assertEqual(report["provider_options"]["agy"]["client_status"], "cli_found")
            self.assertIsNone(report["provider_options"]["agy"]["ide_path"])

    def test_claude_only_setup_still_offers_both_optional_cli_installations(self) -> None:
        with (
            patch("oksoko.cli.sys.platform", "linux"),
            patch.object(Path, "home", return_value=self.home),
            patch("oksoko.cli.find_executable_on_path") as find_cli,
        ):
            claude = self.bin_dir / "claude"
            self.trap(claude)
            find_cli.side_effect = lambda name: str(claude) if name == "claude" else None
            options = _setup_check()["provider_options"]
        self.assertEqual(options["claude"]["client_status"], "cli_found")
        for provider in ("codex", "agy"):
            with self.subTest(provider=provider):
                self.assertTrue(options[provider]["optional"])
                self.assertEqual(options[provider]["client_status"], "cli_missing")
                self.assertEqual(options[provider]["next_action"], "offer_cli_install")
                self.assertIsNone(options[provider]["ide_path"])
        self.assertFalse(self.state.exists())

    def test_managed_worker_is_rejected_without_creating_state(self) -> None:
        result = self.run_setup("--json", OKSOKO_MANAGED_ROLE="worker")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Managed workers cannot invoke Oksoko control operations", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.state.exists())

    def test_worker_guard_checks_existing_database_without_creating_a_wal_sidecar(self) -> None:
        db = resolve_paths(self.state).db_file
        db.parent.mkdir(parents=True)
        original = self.root / "original.db"
        connection = sqlite3.connect(original)
        self.addCleanup(connection.close)
        connection.executescript("""
            PRAGMA journal_mode = WAL;
            CREATE TABLE sessions (session_id TEXT, role TEXT);
            CREATE TABLE attempts (session_id TEXT, status TEXT, pid INTEGER, pgid INTEGER);
            INSERT INTO sessions VALUES ('session', 'worker');
        """)
        # Windows conservatively blocks any recorded running worker until ancestry is available.
        # A PID namespace reports 0 for a process group created outside it. Match this process instead.
        group = os.getpgrp() if os.name != "nt" else None
        pid = os.getpid() if group == 0 else None
        connection.execute("INSERT INTO attempts VALUES ('session', 'running', ?, ?)", (pid, group or None))
        connection.commit()
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        shutil.copyfile(original, db)
        result = self.run_setup("--json")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Managed workers cannot invoke Oksoko control operations", result.stderr)
        self.assertEqual(list(db.parent.iterdir()), [db])

        connection.execute("DELETE FROM attempts")
        connection.commit()
        wal = db.with_name(db.name + "-wal")
        shutil.copyfile(original.with_name(original.name + "-wal"), wal)
        result = self.run_setup("--json")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Cannot verify managed worker status", result.stderr)
        self.assertEqual(set(db.parent.iterdir()), {db, wal})

        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        shutil.copyfile(original, db)
        wal.unlink()
        result = self.run_setup("--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(db.parent.iterdir()), [db])
