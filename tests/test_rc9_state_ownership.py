"""State lifecycle and ownership checks with disposable roots."""

import json
import os
import sqlite3
import subprocess
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from oksoko.adapters.install_fingerprint import InstallIdentity
from oksoko.cli import main
from oksoko.config import resolve_paths
from oksoko.git_utils import _restore_move
from oksoko.install_evidence import MANAGED_RUN, InstallEvidence
from oksoko.state_ownership import OWNER_FILE, StateOwnershipError, classify_state_root, purge_state, runtime_guard


class StateOwnershipTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "home alias target"
        self.home.mkdir()
        self.paths = resolve_paths(self.home / "app")
        environments = {"HOME": str(self.home), "OKSOKO_HOME": str(self.home / "app"),
                        "TMPDIR": str(self.root), "PATH": "/usr/bin:/bin"}
        env = patch.dict(os.environ, environments, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.source = Path(__file__).resolve().parents[1]

    def test_install_refuses_foreign_roots_without_side_effects(self):
        for root in (self.paths.config_dir, self.paths.data_dir, self.paths.state_dir):
            root.mkdir(mode=0o755, parents=True)
            (root / "personal.txt").write_text("fixture user data")
        before = {p: p.lstat().st_mode for p in self.home.rglob("*")}
        response = subprocess.run(["bash", str(self.source / "scripts/install.sh")], capture_output=True)
        self.assertNotEqual(response.returncode, 0)
        self.assertEqual({p: p.lstat().st_mode for p in self.home.rglob("*")}, before)
        self.assertTrue(all(p.read_text() == "fixture user data" for p in self.home.rglob("personal.txt")))

    def test_paths_command_has_no_side_effects(self):
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["--json", "paths"]), 0)
        self.assertEqual({root["classification"] for root in json.loads(output.getvalue())["paths"]}, {"absent"})
        self.assertEqual(list(self.home.iterdir()), [])

    def test_legacy_and_mixed_roots_are_usable_without_purge_entitlement(self):
        self.paths.config_dir.mkdir(mode=0o755, parents=True)
        self.paths.config_dir.chmod(0o755)
        user_config = self.paths.config_dir / "config.json"
        user_config.write_text("{}")
        self.paths.data_dir.mkdir(mode=0o755, parents=True)
        self.paths.data_dir.chmod(0o755)
        sqlite3.connect(self.paths.db_file).close()
        foreign = self.paths.data_dir / "thesis.txt"
        foreign.write_text("precious")
        self.paths.ensure_all()
        self.assertEqual(self.paths.config_dir.stat().st_mode & 0o777, 0o755)
        self.assertEqual(self.paths.data_dir.stat().st_mode & 0o777, 0o755)
        self.assertEqual(json.loads((self.paths.config_dir / OWNER_FILE).read_text())["adopted"], "legacy")
        self.assertFalse((self.paths.data_dir / OWNER_FILE).exists())
        for dry in (False, True):
            with self.assertRaises(StateOwnershipError):
                purge_state(self.paths, dry_run=dry)
        self.assertEqual((user_config.read_text(), foreign.read_text()), ("{}", "precious"))

    def test_absent_roots_are_created_private_and_empty_purge_is_dry_runnable(self):
        self.paths.ensure_all()
        roots = (self.paths.config_dir, self.paths.data_dir, self.paths.state_dir)
        self.assertTrue(all(root.stat().st_mode & 0o777 == 0o700 for root in roots))
        self.assertEqual(len({json.loads((root / OWNER_FILE).read_text())["install_id"] for root in roots}), 1)
        before = {p: p.lstat() for p in self.home.rglob("*")}
        expected = purge_state(self.paths, dry_run=True)
        self.assertTrue(set(map(str, roots)).issubset(expected))
        self.assertEqual({p: p.lstat() for p in self.home.rglob("*")}.keys(), before.keys())
        for p, info in before.items():
            current = p.lstat()
            self.assertEqual((current.st_ino, current.st_mtime_ns), (info.st_ino, info.st_mtime_ns))
        self.assertEqual(purge_state(self.paths), expected)
        self.assertTrue(all(not r.exists() for r in roots))

    def test_the_installation_evidence_is_owned_content(self):
        self.paths.ensure_all()
        InstallEvidence(self.paths.state_dir).record("one", InstallIdentity("single_file", "a" * 64), "1.0.0",
                                                     (MANAGED_RUN,))
        self.assertLessEqual({"install-evidence.json", "install-evidence.lock"},
                             {path.name for path in self.paths.state_dir.iterdir()})
        root = classify_state_root(self.paths.state_dir, "state")
        self.assertEqual((root.classification, root.foreign_count), ("owned", 0))

    def test_known_leaf_names_and_nested_foreign_files_are_not_proof(self):
        self.paths.ensure_all()
        replacement = self.paths.config_file
        replacement.write_text("locally created fixture")
        with self.assertRaises(StateOwnershipError):
            purge_state(self.paths)
        self.assertEqual(replacement.read_text(), "locally created fixture")
        replacement.unlink()
        foreign = self.paths.logs_dir / "existing.log"
        foreign.write_text("foreign")
        with self.assertRaises(StateOwnershipError):
            purge_state(self.paths)
        self.assertTrue(all(root.exists() for root in (
            self.paths.config_dir, self.paths.data_dir, self.paths.state_dir,
        )))
        self.assertEqual(foreign.read_text(), "foreign")

    def test_active_runtime_blocks_purge_and_purge_blocks_new_runtime(self):
        self.paths.ensure_all()
        with runtime_guard(self.paths):
            with self.assertRaisesRegex(StateOwnershipError, "already in use"):
                purge_state(self.paths)
        with runtime_guard(self.paths, exclusive=True):
            with self.assertRaisesRegex(StateOwnershipError, "already in use"):
                self.paths.ensure_all()
        self.assertTrue(self.paths.state_dir.is_dir())

    def test_change_after_preflight_is_refused_without_deleting_user_files(self):
        self.paths.ensure_all()
        original = self.paths.config_dir
        saved = original.with_name("moved-owned-config")
        new_user_data = b"fixture bytes for operator"

        def replace_once(root, source, target):
            if source == original:
                original.rename(saved)
                original.mkdir()
                (original / "config.json").write_bytes(new_user_data)
            _restore_move(root, source, target)

        with patch("oksoko.git_utils._restore_move", side_effect=replace_once):
            with self.assertRaises(StateOwnershipError):
                purge_state(self.paths)
        self.assertEqual((original / "config.json").read_bytes(), new_user_data)
        self.assertTrue((saved / OWNER_FILE).exists())
        self.assertTrue(self.paths.state_dir.exists())

    def test_symlinked_final_root_is_refused_even_when_ancestor_aliases_are_allowed(self):
        alias = self.root / "home alias"
        alias.symlink_to(self.home, target_is_directory=True)
        paths = resolve_paths(alias / "other base")
        paths.ensure_all()
        paths.state_dir.rename(paths.state_dir.with_name("saved-state"))
        target = self.root / "private local fixture"
        target.mkdir()
        (target / "keep").write_text("safe")
        paths.state_dir.symlink_to(target, target_is_directory=True)
        with self.assertRaises(StateOwnershipError):
            purge_state(paths)
        self.assertEqual((target / "keep").read_text(), "safe")
