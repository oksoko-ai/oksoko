"""Offline setup checks through the normal CLI entry point."""

from __future__ import annotations

import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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
            self.env.update(USERPROFILE=str(self.home), PATHEXT=".cmd")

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
        suffix = ".cmd" if os.name == "nt" else ""
        git = self.bin_dir / ("git" + suffix)
        claude = self.bin_dir / ("claude" + suffix)
        self.trap(git)
        self.trap(claude)
        self.trap(self.bin_dir / "codex", permissions=0o644)
        self.trap(self.root / "relative-bin" / ("codex" + suffix))
        self.trap(self.home / "bin" / ("codex" + suffix))
        local_agy = self.home / ".local" / "bin" / "agy"
        if os.name == "nt":
            self.trap(self.root / "codex.cmd")
            self.trap(local_agy.with_suffix(".cmd"))
        else:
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
            "agy": ({"status": "missing", "path": None, "source": None} if os.name == "nt" else
                    {"status": "found", "path": str(local_agy), "source": "default install"}),
        })
        self.assertEqual(report["provider_checks"], {
            "authentication": "unchecked", "billing": "unchecked", "managed_readiness": "unchecked",
        })
        human = self.run_setup()
        self.assertEqual(human.returncode, 0, human.stderr)
        self.assertIn("Codex (codex): missing", human.stdout)
        self.assertIn("Provider authentication, billing, and managed readiness: unchecked", human.stdout)
        self.assertEqual(set(self.root.rglob("*")), original_paths)
        self.assertFalse(self.state.exists())
        self.assertFalse((self.root / "trap-invoked").exists())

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
        group = os.getpgrp() if os.name != "nt" else None
        connection.execute("INSERT INTO attempts VALUES ('session', 'running', NULL, ?)", (group,))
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
