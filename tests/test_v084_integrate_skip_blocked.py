"""Offline checks for profile-level integration exclusions."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from oksoko import cli, client_integrations as clients
from oksoko.config import resolve_paths


MARKER = "private-client-setting"


class SkipBlockedTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.paths = resolve_paths(self.root / "state")
        self.home = self.root / "home"
        self.home.mkdir()
        self.key = self.paths.config_dir / "external-owner.key"
        self.backups = self.paths.data_dir / "integration-backups"
        self.options = dict(home=self.home, profiles=["codex", "claude"])
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.object(cli, "resolve_paths", return_value=self.paths))
        self.enterContext(patch.dict(os.environ, {"OKSOKO_MANAGED": "", "OKSOKO_MANAGED_ROLE": ""}))

    def block_codex(self):
        directory = self.home / ".codex"
        directory.mkdir()
        external = self.root / "external"
        (external / "oksoko").mkdir(parents=True)
        self.linked_skill = external / "oksoko/SKILL.md"
        self.linked_skill.write_text(MARKER)
        try:
            (directory / "skills").symlink_to(external, target_is_directory=True)
        except OSError as exc:
            self.skipTest(str(exc))
        self.toml = directory / "config.toml"
        self.toml.write_text(f'private = "{MARKER}"\n')

    def refused_apply(self, **options):
        with patch.object(clients, "_backup") as backup, patch.object(clients.integrations, "_save") as save:
            plan = clients.apply_integration_updates(self.paths, confirm=True, **options)
            backup.assert_not_called()
            save.assert_not_called()
        self.assertFalse(self.backups.exists())
        self.assertFalse(plan["applied"])
        self.assertIsNone(plan["backup_id"])
        self.assertNotIn(MARKER, json.dumps(plan))
        return plan

    def test_default_refuses_all_profiles(self):
        self.block_codex()
        plan = self.refused_apply(**self.options)
        self.assertTrue(plan["blocked"])
        self.assertEqual(plan["blocked_profiles"], ["codex"])
        self.assertEqual(plan["eligible_profiles"], ["claude"])
        self.assertIn("--profiles claude", plan["hint"])
        self.assertIn("--skip-blocked", plan["hint"])
        self.assertFalse(self.key.exists())

    def test_skip_entire_profile_and_rollback(self):
        self.block_codex()
        before = self.toml.read_bytes()
        options = dict(self.options, skip_blocked=True)
        preview = clients.plan_integration_updates(self.paths, **options)
        plan = clients.apply_integration_updates(self.paths, confirm=True, **options)
        self.assertTrue(plan["applied"])
        self.assertFalse(plan["blocked"])
        self.assertEqual(plan["profiles"], ["claude"])
        self.assertEqual(plan["skipped_profiles"], ["codex"])
        self.assertEqual(plan["skipped_changes"], preview["skipped_changes"])
        self.assertEqual([c["kind"] for c in plan["skipped_changes"]], ["skill", "skill", "mcp"])
        self.assertNotIn(MARKER, json.dumps(plan))
        self.assertEqual(self.linked_skill.read_text(), MARKER)
        self.assertEqual(self.toml.read_bytes(), before)
        self.assertFalse((self.home / ".agents/skills/oksoko/SKILL.md").exists())
        self.assertTrue((self.backups / plan["backup_id"]).is_dir())
        files = [self.key, self.home / ".claude.json", self.home / ".claude/skills/oksoko/SKILL.md"]
        for path in files:
            self.assertTrue(path.is_file())
        if os.name == "posix":
            self.assertEqual(self.key.stat().st_mode & 0o777, 0o600)
        key_bytes = self.key.read_bytes()
        key_stat = self.key.lstat()
        result = clients.rollback_integration_updates(self.paths, plan["backup_id"], confirm=True)
        self.assertTrue(result["rolled_back"])
        self.assertEqual(result["retained_keys"], [str(self.key)])
        for path in (self.home / ".claude.json", self.home / ".claude/skills/oksoko/SKILL.md"):
            self.assertFalse(path.exists())
        self.assertTrue(self.key.is_file())
        self.assertEqual(self.key.read_bytes(), key_bytes)
        self.assertTrue(os.path.samestat(key_stat, self.key.lstat()))

    def test_blocked_owner_key_still_refuses(self):
        self.key.mkdir(parents=True)
        default_plan = self.refused_apply(**self.options)
        self.assertTrue(default_plan["blocked"])
        self.assertEqual(default_plan["blocked_profiles"], [])
        self.assertNotIn("hint", default_plan)
        plan = self.refused_apply(**self.options, skip_blocked=True)
        self.assertTrue(plan["blocked"])
        self.assertEqual(plan["changes"][0]["kind"], "owner_key")
        self.assertEqual(plan["changes"][0]["action"], "blocked")

    def test_all_blocked_does_not_validate_or_create_key(self):
        self.block_codex()
        with patch.object(clients.integrations, "_load", wraps=clients.integrations._load) as load:
            plan = self.refused_apply(home=self.home, profiles=["codex"], skip_blocked=True)
            self.assertNotIn((self.key,), [call.args for call in load.call_args_list])
        self.assertEqual(plan["profiles"], [])
        self.assertEqual(plan["change_count"], 0)
        self.assertFalse(self.key.exists())

    def run_cli(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            status = cli.main(["integrate", *args, "--skip-blocked", "--json"])
        return status, output.getvalue(), errors.getvalue()

    def test_cli_preserves_existing_owner_and_refuses_missing_key(self):
        custom = self.home / "custom.key"
        args = ("--apply", "--confirm", "--profiles", "claude")
        self.assertEqual(self.run_cli(*args, "--external-owner-key-file", str(custom))[0], 0)
        config = self.home / ".claude.json"
        original = config.read_bytes()
        self.assertEqual(self.run_cli(*args)[0], 0)
        self.assertEqual(config.read_bytes(), original)
        self.assertFalse(self.key.exists())
        custom.unlink()
        status, output, _ = self.run_cli(*args)
        self.assertNotEqual(status, 0)
        self.assertFalse(json.loads(output)["applied"])
        self.assertFalse(custom.exists())
        self.assertFalse(self.key.exists())

    def test_cli_preview_and_confirm(self):
        self.block_codex()
        for confirm in (False, True):
            status, output, errors = self.run_cli("--apply", *(["--confirm"] if confirm else []))
            self.assertEqual(status, 0, errors)
            plan = json.loads(output)
            self.assertEqual(plan["skipped_profiles"], ["codex"])
            self.assertEqual(plan["applied"], confirm)
            self.assertEqual(self.key.exists(), confirm)
            self.assertEqual(self.backups.exists(), confirm)

    def test_cli_requires_apply(self):
        for args in (("--audit",), ("--rollback", "example"), ("--dry-run",)):
            with self.subTest(args=args):
                status, output, errors = self.run_cli(*args)
                self.assertNotEqual(status, 0)
                self.assertIn("--skip-blocked requires --apply", output + errors)
