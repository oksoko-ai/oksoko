"""Offline checks for live panel access and native client configuration."""

import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from oksoko import cli, client_integrations as clients
from oksoko.adapters.context import SOURCE_MCP_LAUNCHER
from oksoko.config import resolve_paths
from oksoko.mcp_server import load_external_owner_fingerprint
from oksoko.security import SecurityError
from oksoko.store import SCHEMA_VERSION


class HardeningTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.paths = resolve_paths(self.root / "state")
        self.enterContext(patch.dict(os.environ, {"OKSOKO_MANAGED": "", "OKSOKO_MANAGED_ROLE": ""}))
        self.enterContext(patch("oksoko.cli.resolve_paths", return_value=self.paths))

    def run_cli(self, *args, engine=None):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = cli.main(list(args), engine=engine)
        return status, out.getvalue(), err.getvalue()

    def test_live_panel_checks_worker_marker_and_committed_wal(self):
        db = self.paths.db_file
        db.parent.mkdir(parents=True)
        conn = sqlite3.connect(db, isolation_level=None)
        self.addCleanup(conn.close)
        conn.executescript(f"""
            PRAGMA journal_mode=WAL;
            PRAGMA wal_autocheckpoint=0;
            PRAGMA user_version={SCHEMA_VERSION};
            CREATE TABLE sessions(session_id TEXT, role TEXT);
            CREATE TABLE attempts(session_id TEXT, status TEXT, pid INTEGER, pgid INTEGER);
            PRAGMA wal_checkpoint(TRUNCATE);
            INSERT INTO sessions VALUES ('s', 'worker');
            BEGIN IMMEDIATE;
        """)
        self.assertGreater(Path(str(db) + "-wal").stat().st_size, 0)
        pair = ("web", "pair", "--port", "8766")
        with patch("oksoko.web.mint_running_panel_pair_code", return_value={"code": "TESTCODE"}) as mint, \
                patch("oksoko.web.open_running_panel", return_value=True) as open_panel:
            self.assertEqual(self.run_cli(*pair), (0, "TESTCODE\n", ""))
            self.assertEqual(self.run_cli("web", "open"), (0, "", ""))
            with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "worker"}):
                self.assertIn("Managed workers", self.run_cli(*pair)[2])
            conn.execute("INSERT INTO attempts VALUES ('s', 'running', ?, NULL)", (os.getppid(),))
            conn.commit()
            with patch("oksoko.store.get_platform") as platform:
                platform.return_value.os_family = "linux"
                platform.return_value.lstat.side_effect = Path.lstat
                platform.return_value.ancestor_pids.return_value = [os.getppid()]
                platform.return_value.current_process_group.return_value = None
                for args in (pair, ("web", "open")):
                    status, out, err = self.run_cli(*args)
                    self.assertEqual((status, out), (1, ""))
                    self.assertIn("Managed workers", err)
            mint.assert_called_once_with(8766, state_dir=self.paths.state_dir)
            open_panel.assert_called_once()

    def test_missing_path_uses_pinned_launcher(self):
        with patch("shutil.which", return_value=None), patch.object(Path, "home", return_value=self.root):
            self.assertTrue(Path(clients._command(None)).is_absolute())
            entry = clients._entry(self.paths, clients.READONLY, None, None)
            self.assertEqual(entry["command"], str(Path(sys.executable).absolute()))
            self.assertEqual(entry["args"][:4], ["-I", "-B", "-c", SOURCE_MCP_LAUNCHER])
            self.assertEqual(Path(entry["args"][4]), Path(clients.__file__).resolve().parents[1])
            self.assertEqual(entry["args"][5:], ["mcp-serve", "--multi-project", "--read-only"])

    @unittest.skipUnless(os.name == "posix", "POSIX permissions")
    def test_owner_key_modes_match_mcp(self):
        key = self.root / "owner.key"
        key.write_text("a" * 64, encoding="ascii")
        skill = self.root / "SKILL.md"
        skill.write_text("test", encoding="utf-8")

        def plan():
            return clients.plan_integration_updates(
                self.paths, profiles=["codex"], home=self.root / "home", skill_source=skill,
                owner_key_file=key, oksoko_bin="/opt/oksoko",
            )

        key.chmod(0o600)
        self.assertFalse(plan()["blocked"])
        self.assertTrue(load_external_owner_fingerprint(key))
        for mode in (0o400, 0o644, 0o700):
            with self.subTest(mode=oct(mode)):
                key.chmod(mode)
                with self.assertRaisesRegex(ValueError, "owner key"):
                    plan()
                with self.assertRaises(SecurityError):
                    load_external_owner_fingerprint(key)

    def test_exclusive_modes(self):
        for flags in (["--audit", "--apply"], ["--audit", "--rollback", "id"],
                      ["--apply", "--rollback", "id"]):
            with self.subTest(flags=flags), redirect_stderr(StringIO()) as err:
                with self.assertRaises(SystemExit) as exit_code:
                    cli.build_parser().parse_args(["integrate", *flags])
                self.assertEqual(exit_code.exception.code, 2)
                self.assertIn("not allowed with argument", err.getvalue())

    def test_rebind_symlink_loop(self):
        loop = self.root / "loop"
        try:
            loop.symlink_to(loop, target_is_directory=True)
        except OSError as exc:
            self.skipTest(str(exc))
        engine = Mock()
        status, out, err = self.run_cli("--project", str(loop), "rebind", engine=engine)
        self.assertEqual((status, out), (1, ""))
        self.assertIn("symlink loop", err)
        self.assertNotIn("Traceback", err)
        engine.rebind_project.assert_not_called()
