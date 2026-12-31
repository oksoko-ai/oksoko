"""Offline integration tests against disposable client homes."""

import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from oksoko import client_integrations as clients
from oksoko.config import mcp_roots_fingerprint, resolve_paths
from oksoko.panel_client_checks import check_connection
from oksoko.platform import MacOSPlatformAdapter, UnsafePathError
from oksoko.state_ownership import OWNER_FILE, StateOwnershipError, preflight
from oksoko.store import StateStore, StoreError


class ClientIntegrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "home"
        self.paths = resolve_paths(self.root / "state-root")
        self.skill = self.root / "SKILL.md"
        self.skill.write_bytes(b"canonical\r\n")
        self.options = dict(home=self.home, skill_source=self.skill, oksoko_bin="/opt/oksoko")
        self.key = self.root / "owner.key"
        self.claude = self.home / ".claude.json"
        self.codex = self.home / ".codex/config.toml"
        self.agy = self.home / ".gemini/config/mcp_config.json"

    def write(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())

    def snapshot(self):
        return {p: (p.read_bytes(), stat.S_IMODE(p.stat().st_mode))
                for p in self.root.rglob("*") if p.is_file() and "integration-backups" not in p.parts}

    def audit(self):
        report = clients.audit_client_integrations(self.paths, **self.options)
        return {p["profile_id"]: p for p in report["profiles"]}

    def apply(self, **options):
        return clients.apply_integration_updates(self.paths, **self.options, **options,
                                                 owner_key_file=self.key, confirm=True)

    def assert_restored(self, before, *, workflows=False, expected_key=None):
        # Rollback restores client files while intentionally retaining the shared owner key
        # and leaving the verified installation intact.
        after = self.snapshot()
        for root in preflight(self.paths):
            self.assertEqual(root.classification, "owned")
            after.pop(root.path / OWNER_FILE)
        if workflows:
            after.pop(self.paths.db_file)
            self.assertEqual(StateStore(self.paths.db_file, immutable=True).list_projects(), [])
            if expected_key is not None:
                self.assertEqual(after.pop(self.key), expected_key)
        self.assertEqual(before, after)

    def test_batch_preserves_custom_owner_and_rejects_replacement(self):
        self.apply(profiles=["claude"])
        original = self.claude.read_bytes()
        clients.apply_integration_updates(self.paths, **self.options, profiles=["claude", "codex"], confirm=True)
        self.assertEqual(self.claude.read_bytes(), original)
        for options in (dict(owner_key_file=self.root / "other"), dict(mode=clients.READONLY)):
            plan = clients.apply_integration_updates(self.paths, **self.options, profiles=["claude"],
                                                     confirm=True, **options)
            self.assertTrue(plan["blocked"])
            self.assertEqual(self.claude.read_bytes(), original)

    def test_strong_connections_block_updates_even_with_skip_blocked(self):
        for flag in ("--allow-write", "--allow-workspace-write", "--external-worker=other",
                     "--external-dispatch", "--allow-wr"):
            entry = {"command": "/opt/oksoko", "args": ["mcp-serve", flag]}
            self.write(self.claude, json.dumps({"mcpServers": {"oksoko": entry}}))
            before = self.snapshot()
            plan = self.apply(profiles=["claude"], skip_blocked=True)
            self.assertEqual(plan["skipped_profiles"], ["claude"])
            self.assertEqual(self.snapshot(), before)

    def test_alias_prevents_key_removal_and_recreation(self):
        result = self.apply(profiles=["claude"])
        doc = json.loads(self.claude.read_text())
        doc["mcpServers"]["alias"] = {"args": ["--external-owner-key-file=" + str(self.key)]}
        self.write(self.claude, json.dumps(doc))
        with self.assertRaises(ValueError):
            clients.rollback_integration_updates(self.paths, result["backup_id"], confirm=True)
        self.assertTrue(self.key.exists())
        self.key.unlink()
        del doc["mcpServers"]["oksoko"]
        self.write(self.claude, json.dumps(doc))
        self.assertTrue(self.apply(profiles=["claude"])["blocked"])
        self.assertFalse(self.key.exists())

    def test_abbreviated_relative_owner_key_alias_blocks_rollback_without_blocking_ordinary_servers(self):
        from oksoko.cli import build_parser

        parser = build_parser()
        result = self.apply(profiles=["claude"])
        base = json.loads(self.claude.read_text())
        aliased_args = (
            ["mcp-serve", "--multi-project", "--external-workflows", "--external-o", "owner.key"],
            ["mcp-serve", "--multi-project", "--external-workflows", "--external-o=owner.key"],
            ["mcp-serve", "--multi-project", "--external-workflows", "--external-owner", "./owner.key"],
            ["mcp-serve", "--multi-project", "--external-workflows", "--external-owner=~/owner.key"],
            ["acp-serve", "--o", "owner.key"],
            ["acp-serve", "--owner=owner.key"],
        )
        for args in aliased_args:
            with self.subTest(args=args):
                parsed = parser.parse_args(args)
                self.assertEqual(
                    getattr(parsed, "external_owner_key_file", getattr(parsed, "owner_key_file", None)),
                    Path(args[-1].partition("=")[2] if "=" in args[-1] else args[-1]),
                )
                doc = json.loads(json.dumps(base))
                doc["mcpServers"]["alias"] = {"command": "/opt/oksoko", "args": args}
                self.write(self.claude, json.dumps(doc))
                with self.assertRaises(ValueError):
                    clients.rollback_integration_updates(self.paths, result["backup_id"], confirm=True)
                self.assertTrue(self.key.exists())
        # Ordinary unrelated servers with relative paths or `--` must not block rollback.
        key_bytes = self.key.read_bytes()
        key_stat = self.key.lstat()
        doc = json.loads(json.dumps(base))
        doc["mcpServers"]["ordinary"] = {
            "command": "node",
            "args": ["server.js", "--", "relative/script.js", "--output=out.log", "-o", "err.log"],
        }
        self.write(self.claude, json.dumps(doc))
        rolled = clients.rollback_integration_updates(self.paths, result["backup_id"], confirm=True)
        self.assertTrue(rolled["rolled_back"])
        self.assertEqual(rolled["retained_keys"], [str(self.key)])
        self.assertTrue(self.key.is_file())
        self.assertEqual(self.key.read_bytes(), key_bytes)
        self.assertTrue(os.path.samestat(key_stat, self.key.lstat()))
        self.assertIn("ordinary", json.loads(self.claude.read_text())["mcpServers"])

    def test_nested_claude_project_and_server_map_aliases_block_rollback(self):
        from oksoko.cli import build_parser

        parser = build_parser()
        result = self.apply(profiles=["claude"])
        base = json.loads(self.claude.read_text())
        project_dir = self.root / "demo-project"
        project_dir.mkdir()
        # A private file inside the project directory must not be read during rollback checks.
        project_mcp = project_dir / ".mcp.json"
        self.write(project_mcp, json.dumps({"mcpServers": {"external": {"args": [str(self.key)]}}}))

        blocked_cases = (
            ("project_external_o_abs", lambda d: d.setdefault("projects", {}).update({
                str(project_dir): {"mcpServers": {"alias": {
                    "command": "/opt/oksoko",
                    "args": ["mcp-serve", "--multi-project", "--external-workflows", f"--external-o={self.key}"],
                }}}
            }), ["mcp-serve", "--multi-project", "--external-workflows", f"--external-o={self.key}"]),
            ("project_external_owner_abs", lambda d: d.setdefault("projects", {}).update({
                str(project_dir): {"mcpServers": {"alias": {
                    "command": "/opt/oksoko",
                    "args": ["mcp-serve", "--multi-project", "--external-workflows", f"--external-owner={self.key}"],
                }}}
            }), ["mcp-serve", "--multi-project", "--external-workflows", f"--external-owner={self.key}"]),
            ("project_external_o_rel", lambda d: d.setdefault("projects", {}).update({
                str(project_dir): {"mcpServers": {"alias": {
                    "command": "/opt/oksoko",
                    "args": ["mcp-serve", "--multi-project", "--external-workflows", "--external-o=owner.key"],
                }}}
            }), ["mcp-serve", "--multi-project", "--external-workflows", "--external-o=owner.key"]),
            ("project_dangling_owner_opt", lambda d: d.setdefault("projects", {}).update({
                str(project_dir): {"mcpServers": {"alias": {
                    "command": "/opt/oksoko",
                    "args": ["mcp-serve", "--multi-project", "--external-workflows", "--external-o"],
                }}}
            }), None),
            ("deeply_nested_server_map", lambda d: d.update({
                "nested": [{"workspace": {"mcp_servers": {"alias": {
                    "command": "/opt/oksoko",
                    "args": ["acp-serve", "--o", "owner.key"],
                }}}}]
            }), ["acp-serve", "--o", "owner.key"]),
            ("malformed_nested_server_map", lambda d: d.setdefault("projects", {}).update({
                str(project_dir): {"mcpServers": ["not-a-dict"]}
            }), None),
            ("malformed_nested_server_entry", lambda d: d.setdefault("projects", {}).update({
                str(project_dir): {"mcpServers": {"alias": "not-a-dict"}}
            }), None),
        )
        for label, mutate, parse_args in blocked_cases:
            with self.subTest(label=label):
                if parse_args is not None:
                    parsed = parser.parse_args(parse_args)
                    self.assertIsNotNone(
                        getattr(parsed, "external_owner_key_file", getattr(parsed, "owner_key_file", None))
                    )
                doc = json.loads(json.dumps(base))
                mutate(doc)
                self.write(self.claude, json.dumps(doc))
                with self.assertRaises(ValueError):
                    clients.rollback_integration_updates(self.paths, result["backup_id"], confirm=True)
                self.assertTrue(self.key.exists())

        # Ordinary unrelated nested servers do not block rollback, and project .mcp.json is not read.
        doc = json.loads(json.dumps(base))
        doc["projects"] = {
            str(project_dir): {
                "mcpServers": {
                    "ordinary": {
                        "command": "node",
                        "args": ["server.js", "--output=out.log", "relative/path.js"],
                    }
                }
            }
        }
        self.write(self.claude, json.dumps(doc))
        load = clients.integrations._load
        read_paths = []

        def track_load(path):
            read_paths.append(Path(path).resolve())
            return load(path)

        key_bytes = self.key.read_bytes()
        key_stat = self.key.lstat()
        with patch.object(clients.integrations, "_load", side_effect=track_load):
            rolled = clients.rollback_integration_updates(self.paths, result["backup_id"], confirm=True)
        self.assertTrue(rolled["rolled_back"])
        self.assertEqual(rolled["retained_keys"], [str(self.key)])
        self.assertTrue(self.key.is_file())
        self.assertEqual(self.key.read_bytes(), key_bytes)
        self.assertTrue(os.path.samestat(key_stat, self.key.lstat()))
        self.assertNotIn(project_mcp.resolve(), read_paths)
        restored_doc = json.loads(self.claude.read_text())
        self.assertIn("ordinary", restored_doc["projects"][str(project_dir)]["mcpServers"])

    def test_discovery_only_registered_and_defaults(self):
        self.paths.ensure_all()
        roots = self.root / "profiles"
        specs = {p + "-work": {"provider": p, "config_root": str(roots / p)}
                 for p in ("agy", "claude", "codex")}
        self.write(self.paths.config_file, json.dumps({"auth_profiles": specs}))
        sibling = roots / "other/config.toml"
        self.write(sibling, "unregistered")
        found = {p.profile_id: p for p in clients.discover_client_profiles(self.paths, self.home)}
        self.assertEqual(set(found), {"claude", "codex", "agy", *specs})
        self.assertEqual(found["agy-work"].mcp_path, roots / "agy/.gemini/config/mcp_config.json")
        self.assertEqual(found["claude-work"].mcp_path, roots / "claude/.claude.json")
        self.assertEqual(found["codex-work"].skill_paths, (roots / "codex/skills/oksoko/SKILL.md",))
        self.assertIn(self.home / ".agents/skills/oksoko/SKILL.md", found["codex"].skill_paths)
        self.apply(profiles=list(specs), mode=clients.READONLY)
        self.assertFalse(self.home.exists())
        self.assertEqual(sibling.read_text(), "unregistered")
        self.assertTrue(all(not self.audit()[name]["needs_attention"] for name in specs))
        with self.assertRaises(ValueError):
            self.apply(profiles=["codex-other"])

    def test_read_only_audit_and_empty_repair(self):
        self.write(self.claude, "")
        self.write(self.home / ".claude/skills/oksoko/SKILL.md", "old")
        self.write(self.codex, "[invalid")
        before = self.snapshot()
        rows = self.audit()
        self.assertEqual(before, self.snapshot())
        self.assertFalse(self.paths.data_dir.exists())
        self.assertEqual(rows["agy"]["mcp"]["status"], "missing")
        self.assertEqual(rows["agy"]["skills"][0]["status"], "missing")
        self.assertEqual(rows["claude"]["skills"][0]["status"], "outdated")
        for name in ("claude", "codex"):
            self.assertEqual(rows[name]["mcp"]["status"], "corrupt")
        self.assertTrue(self.apply()["blocked"])
        self.assertEqual(self.snapshot(), before)
        result = self.apply(profiles=["claude"], mode=clients.READONLY)
        self.assertIn("repair", [c["action"] for c in result["changes"]])
        self.assertEqual(self.audit()["claude"]["mcp"]["status"], "current")
        clients.rollback_integration_updates(self.paths, result["backup_id"], confirm=True)
        self.assert_restored(before)

    def test_refused_file_is_reported_without_stopping_the_audit(self):
        self.write(self.claude, "{}")
        self.write(self.codex, 'secret = "fake-sensitive-setting"')
        skill = self.home / ".agents/skills/oksoko/SKILL.md"
        load = clients.integrations._load

        def refuse(path):
            if path == self.claude:
                raise UnsafePathError("Windows path has an unverified owner: S-1-5-21-1 (home)")
            if path == skill:
                raise PermissionError(13, "Permission denied", str(path))
            return load(path)

        with patch.object(clients.integrations, "_load", side_effect=refuse):
            report = clients.audit_client_integrations(self.paths, **self.options)
            rows = {p["profile_id"]: p for p in report["profiles"]}
            self.assertEqual(rows["claude"]["mcp"], {
                "path": str(self.claude), "status": "blocked", "mode": None,
                "reason": "Windows path has an unverified owner: S-1-5-21-1 (home)",
            })
            self.assertEqual(rows["codex"]["skills"][1],
                             {"path": str(skill), "status": "blocked", "reason": "Permission denied"})
            before = self.snapshot()
            result = self.apply(profiles=["claude"], mode=clients.READONLY)
            self.assertTrue(result["blocked"])
            self.assertFalse(result["applied"])
            self.assertIsNone(result["backup_id"])
            self.assertEqual(result["changes"][-1]["action"], "blocked")
            self.assertNotIn("unverified owner", json.dumps(result))
            self.assertEqual(self.snapshot(), before)
        self.assertEqual(rows["codex"]["mcp"]["status"], "missing")
        self.assertEqual(rows["agy"]["mcp"]["status"], "missing")
        self.assertTrue(rows["claude"]["needs_attention"])
        self.assertEqual(report["summary"]["mcp"], {"blocked": 1, "missing": 2})
        self.assertNotIn("fake-sensitive-setting", json.dumps(report))

    def test_stale_project_identity_and_environment(self):
        project = self.root / "project"
        project.mkdir()
        StateStore(self.paths.db_file).register_project(project, allowed_providers=["claude"])
        entry = {"command": "/opt/oksoko", "args": ["--project", str(project), "mcp-serve", "--read-only"]}
        self.write(self.claude, json.dumps({"mcpServers": {"oksoko": entry}}))
        self.assertEqual(self.audit()["claude"]["mcp"]["status"], "outdated")
        project.rename(self.root / "old")
        project.mkdir()
        self.assertEqual(self.audit()["claude"]["mcp"]["status"], "incompatible")
        entry["args"] = ["mcp-serve", "--multi-project", "--read-only"]
        for env in ({}, {"OKSOKO_HOME": str(self.paths.config_dir.parent), "HOME": "legacy"}):
            entry["env"] = env
            self.write(self.claude, json.dumps({"mcpServers": {"oksoko": entry}}))
            self.assertEqual(self.audit()["claude"]["mcp"]["status"], "outdated")

    def test_preview_apply_idempotency_and_rollback(self):
        marker = "fake-sensitive-setting"
        firebase = {"env": {"TOKEN": marker}}
        self.write(self.claude, json.dumps({"theme": "red", "mcpServers": {"firebase": firebase}}))
        start = '# general\r\nmodel = "local"\r\n[mcp_servers.firebase]\r\ncommand = "firebase"\r\n'
        end = '# unrelated\n[features]\nactive = true\n'
        self.write(self.codex, start + '[mcp_servers.oksoko]\ncommand = "old#value" # keep me\n' + end)
        before = self.snapshot()
        options = dict(self.options, owner_key_file=self.key)
        plan = clients.plan_integration_updates(self.paths, **options)
        self.assertEqual(plan, clients.apply_integration_updates(self.paths, **options))
        self.assertEqual(before, self.snapshot())
        self.assertFalse(self.paths.data_dir.exists())
        applied = self.apply()
        backup_id = applied["backup_id"]
        directory = self.paths.data_dir / "integration-backups" / backup_id
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        self.assertTrue((directory / "manifest.json").is_file())
        self.assertEqual(stat.S_IMODE(self.key.stat().st_mode), 0o600)
        config = json.loads(self.claude.read_text())
        self.assertEqual(config["theme"], "red")
        self.assertEqual(config["mcpServers"]["firebase"], firebase)
        self.assertEqual(config["mcpServers"]["oksoko"]["args"],
                         ["mcp-serve", "--multi-project", "--external-workflows",
                          "--external-owner-key-file", str(self.key)])
        self.assertIn((start + end).encode(), self.codex.read_bytes())
        self.assertIn("# keep me", self.codex.read_text())
        self.assertNotIn("#value", self.codex.read_text())
        self.assertTrue(tomllib.loads(self.codex.read_text())["features"]["active"])
        audit = clients.audit_client_integrations(self.paths, **self.options)
        self.assertEqual(audit["needs_attention_count"], 0)
        after = self.snapshot()
        again = self.apply()
        self.assertEqual(again["changes"], [])
        key_bytes = self.key.read_bytes()
        key_stat = self.key.lstat()
        preview = clients.rollback_integration_updates(self.paths, backup_id)
        self.assertEqual(self.snapshot(), after)
        self.assertEqual(preview["retained_keys"], [str(self.key)])
        self.assertIn({
            "path": str(self.key), "kind": "owner_key", "action": "retain",
            "reason": "Shared external owner key is retained at its private path",
        }, preview["changes"])
        output = json.dumps([audit, plan, applied, again, preview])
        self.assertNotIn(marker, output)
        self.assertFalse(self.key.read_text().strip() in output)
        rolled = clients.rollback_integration_updates(self.paths, backup_id, confirm=True)
        self.assertTrue(rolled["rolled_back"])
        self.assertEqual(rolled["retained_keys"], [str(self.key)])
        self.assertTrue(os.path.samestat(key_stat, self.key.lstat()))
        self.assert_restored(before, workflows=True, expected_key=(key_bytes, stat.S_IMODE(key_stat.st_mode)))

    def test_skill_only_and_rollback_guards(self):
        result = self.apply(profiles=["codex"], mode="skill_only")
        self.assertFalse(self.key.exists())
        self.assertFalse(self.codex.exists())
        self.assertEqual(result["change_count"], 2)
        for invalid in ("../escape", "/tmp", "", result["backup_id"] + "/.."):
            with self.assertRaises(ValueError):
                clients.rollback_integration_updates(self.paths, invalid, confirm=True)
        self.write(self.home / ".agents/skills/oksoko/SKILL.md", "later change")
        before = self.snapshot()
        with self.assertRaises(ValueError):
            clients.rollback_integration_updates(self.paths, result["backup_id"], confirm=True)
        self.assertEqual(self.snapshot(), before)

    def rewrite(self, path, change):
        """Save the file the way a client does, keeping the Oksoko entry."""
        document = json.loads(path.read_text(encoding="utf-8"))
        change(document)
        path.write_bytes(json.dumps(document, indent=2).encode())

    def test_rollback_keeps_later_client_changes(self):
        previous = {"command": "/old/oksoko", "args": ["mcp-serve"], "env": {"OKSOKO_HOME": "/old"}}
        firebase = {"command": "firebase"}
        for name, servers in (("replaced", {"firebase": firebase, "oksoko": previous}),
                              ("added", {"firebase": firebase}), ("no servers", None), ("new file", False)):
            with self.subTest(name):
                self.claude.unlink(missing_ok=True)
                if servers is not False:
                    self.write(self.claude, json.dumps({"runs": 1, **({"mcpServers": servers} if servers else {})}))
                backup_id = self.apply(profiles=["claude"], mode=clients.READONLY)["backup_id"]
                self.rewrite(self.claude, lambda document: document.update(runs=2, tip="new"))
                before = self.snapshot()
                preview = clients.rollback_integration_updates(self.paths, backup_id)
                self.assertEqual(self.snapshot(), before)
                self.assertIn({"path": str(self.claude), "kind": "mcp", "action": "restore_entry"}, preview["changes"])
                self.assertTrue(clients.rollback_integration_updates(self.paths, backup_id, confirm=True)["rolled_back"])
                document = json.loads(self.claude.read_text(encoding="utf-8"))
                self.assertEqual((document["runs"], document["tip"]), (2, "new"))
                self.assertEqual(document.get("mcpServers") or {}, servers or {})
                # A second run finds nothing left to restore.
                self.assertEqual(clients.rollback_integration_updates(self.paths, backup_id)["changes"], [])

    def test_rollback_refuses_a_changed_oksoko_entry(self):
        self.write(self.claude, '{"runs": 1}')
        backup_id = self.apply(profiles=["claude"], mode=clients.READONLY)["backup_id"]
        applied = self.claude.read_bytes()
        for change in (
            lambda document: document["mcpServers"]["oksoko"]["args"].append("--extra"),
            lambda document: document["mcpServers"].update(oksoko={"command": "other"}),
            lambda document: document["mcpServers"].update(oksoko="broken"),
        ):
            self.claude.write_bytes(applied)
            self.rewrite(self.claude, change)
            before = self.snapshot()
            with self.assertRaisesRegex(ValueError, "changed since the integration update"):
                clients.rollback_integration_updates(self.paths, backup_id, confirm=True)
            self.assertEqual(self.snapshot(), before)
        self.claude.write_bytes(b"{broken")
        with self.assertRaisesRegex(ValueError, "changed since the integration update"):
            clients.rollback_integration_updates(self.paths, backup_id, confirm=True)

    def test_rollback_keeps_later_codex_changes(self):
        entry = '[mcp_servers.oksoko]\ncommand = "/old/oksoko"\nargs = ["mcp-serve"]\nenv = { OKSOKO_HOME = "/old" }\n'
        later = '\n[projects.demo]\ntrust_level = "trusted"\n'
        for original, expected in (('model = "local"\n', None), ('model = "local"\n' + entry, "/old/oksoko")):
            with self.subTest(expected=expected):
                self.write(self.codex, original)
                backup_id = self.apply(profiles=["codex"], mode=clients.READONLY)["backup_id"]
                self.codex.write_bytes(self.codex.read_bytes() + later.encode())
                clients.rollback_integration_updates(self.paths, backup_id, confirm=True)
                document = tomllib.loads(self.codex.read_text(encoding="utf-8"))
                self.assertEqual(document["model"], "local")
                self.assertEqual(document["projects"]["demo"]["trust_level"], "trusted")
                self.assertEqual(document.get("mcp_servers", {}).get("oksoko", {}).get("command"), expected)
        # An entry with other keys cannot be written back without loss.
        self.write(self.codex, entry + "startup_timeout_sec = 9\n")
        backup_id = self.apply(profiles=["codex"], mode=clients.READONLY)["backup_id"]
        self.codex.write_bytes(self.codex.read_bytes() + later.encode())
        with self.assertRaisesRegex(ValueError, "changed since the integration update"):
            clients.rollback_integration_updates(self.paths, backup_id, confirm=True)

    def test_manifest_tampering_is_rejected(self):
        result = self.apply(profiles=["agy"], mode=clients.READONLY)
        backup_id = result["backup_id"]
        manifest = self.paths.data_dir / "integration-backups" / backup_id / "manifest.json"
        manifest.write_text(manifest.read_text().replace("mcp_config.json", "other.json"))
        before = self.snapshot()
        with self.assertRaises(ValueError):
            clients.rollback_integration_updates(self.paths, backup_id, confirm=True)
        self.assertEqual(before, self.snapshot())

    def test_rollback_concurrent_nested_reference_during_last_read_retains_key_without_move_or_delete(self):
        project_dir = self.root / "race-project"
        project_dir.mkdir()
        nested_alias_doc = json.dumps({
            "projects": {
                str(project_dir): {
                    "mcpServers": {
                        "alias": {
                            "command": "/opt/oksoko",
                            "args": [
                                "mcp-serve", "--multi-project", "--external-workflows",
                                f"--external-o={self.key}",
                            ],
                        }
                    }
                }
            }
        })
        result = self.apply(profiles=["claude"])
        original_key = self.key.read_bytes()
        original_stat = self.key.lstat()
        original_mode = stat.S_IMODE(original_stat.st_mode)
        real_load = clients.integrations._load
        injected = False

        def write_nested_ref_after_agy_read(path):
            nonlocal injected
            value = real_load(path)
            if not injected and Path(path) == self.agy:
                # Independent writer creates a nested MCP reference after the last read of agy.
                self.write(self.agy, nested_alias_doc)
                injected = True
            return value

        with patch.object(clients.integrations, "_load", side_effect=write_nested_ref_after_agy_read), \
             patch.object(clients, "_restore_move") as restore_move:
            rolled = clients.rollback_integration_updates(self.paths, result["backup_id"], confirm=True)

        self.assertTrue(injected)
        self.assertTrue(rolled["rolled_back"])
        self.assertEqual(rolled["retained_keys"], [str(self.key)])
        self.assertIn("retain", [c["action"] for c in rolled["changes"] if c["kind"] == "owner_key"])
        restore_move.assert_not_called()
        self.assertFalse(self.claude.exists())
        self.assertTrue(self.key.is_file())
        self.assertEqual(self.key.read_bytes(), original_key)
        self.assertEqual(stat.S_IMODE(self.key.lstat().st_mode), original_mode)
        self.assertTrue(os.path.samestat(original_stat, self.key.lstat()))
        self.assertEqual(self.agy.read_text(encoding="utf-8"), nested_alias_doc)
        self.assertEqual(list(self.key.parent.glob(".oksoko-rm-*")), [])

    def test_rollback_concurrent_writes_preserve_key_and_unaffected_configs(self):
        nested_alias_doc = json.dumps({
            "nested": [{"mcpServers": {"alias": {"args": [f"--external-owner-key-file={self.key}"]}}}]
        })
        cases = (
            ("other_client_during_review", "review", self.agy, nested_alias_doc),
            ("restored_client_after_save", "after_mcp_save", self.claude, nested_alias_doc),
            ("corrupt_other_client_after_save", "after_mcp_save", self.agy, "{corrupt"),
        )
        for label, inject_at, target, payload in cases:
            with self.subTest(label=label):
                for path in (self.claude, self.agy, self.key):
                    path.unlink(missing_ok=True)
                result = self.apply(profiles=["claude"])
                original_key = self.key.read_bytes()
                original_stat = self.key.lstat()
                original_mode = stat.S_IMODE(original_stat.st_mode)
                save = clients.integrations._save
                injected = False

                def inject_during_review(_result, _changes):
                    nonlocal injected
                    if not injected:
                        self.write(target, payload)
                        injected = True

                def inject_after_mcp_save(path, before, after):
                    nonlocal injected
                    save(path, before, after)
                    if not injected and path == self.claude:
                        self.write(target, payload)
                        injected = True

                with patch.object(clients, "_restore_move") as restore_move:
                    if inject_at == "review":
                        rolled = clients.rollback_integration_updates(
                            self.paths, result["backup_id"], confirm=True, review=inject_during_review,
                        )
                    else:
                        with patch.object(clients.integrations, "_save", side_effect=inject_after_mcp_save):
                            rolled = clients.rollback_integration_updates(
                                self.paths, result["backup_id"], confirm=True,
                            )

                self.assertTrue(injected)
                self.assertTrue(rolled["rolled_back"])
                self.assertEqual(rolled["retained_keys"], [str(self.key)])
                restore_move.assert_not_called()
                self.assertTrue(self.key.is_file())
                self.assertEqual(self.key.read_bytes(), original_key)
                self.assertEqual(stat.S_IMODE(self.key.lstat().st_mode), original_mode)
                self.assertTrue(os.path.samestat(original_stat, self.key.lstat()))
                self.assertEqual(target.read_text(encoding="utf-8"), payload)
                self.assertEqual(list(self.key.parent.glob(".oksoko-rm-*")), [])

    def test_rollback_retry_and_missing_or_tampered_owner_key_checks(self):
        result = self.apply(profiles=["claude"])
        backup_id = result["backup_id"]
        original_key = self.key.read_bytes()
        original_stat = self.key.lstat()
        original_mode = stat.S_IMODE(original_stat.st_mode)

        # Simulate an interrupted rollback where MCP is restored but Skill fails, then retry.
        real_save = clients.integrations._save
        failed_once = False

        def fail_on_skill(path, before, after):
            nonlocal failed_once
            if not failed_once and path.name == "SKILL.md":
                failed_once = True
                raise OSError("simulated fsync failure")
            real_save(path, before, after)

        with patch.object(clients.integrations, "_save", side_effect=fail_on_skill):
            with self.assertRaises(OSError):
                clients.rollback_integration_updates(self.paths, backup_id, confirm=True)
        self.assertTrue(failed_once)
        self.assertFalse(self.claude.exists())
        self.assertTrue((self.home / ".claude/skills/oksoko/SKILL.md").exists())
        self.assertTrue(os.path.samestat(original_stat, self.key.lstat()))

        # Retry finishes restoring the remaining skill and still retains the key untouched.
        retried = clients.rollback_integration_updates(self.paths, backup_id, confirm=True)
        self.assertTrue(retried["rolled_back"])
        self.assertEqual(retried["retained_keys"], [str(self.key)])
        self.assertFalse((self.home / ".claude/skills/oksoko/SKILL.md").exists())
        self.assertTrue(os.path.samestat(original_stat, self.key.lstat()))

        # A subsequent preview/retry sees no client mutations left and still reports the retained key.
        again_preview = clients.rollback_integration_updates(self.paths, backup_id)
        self.assertEqual(again_preview["retained_keys"], [str(self.key)])
        self.assertEqual([c["action"] for c in again_preview["changes"]], ["retain"])
        again_apply = clients.rollback_integration_updates(self.paths, backup_id, confirm=True)
        self.assertTrue(again_apply["rolled_back"])
        self.assertEqual(again_apply["retained_keys"], [str(self.key)])
        self.assertTrue(os.path.samestat(original_stat, self.key.lstat()))

        # Tampered owner key permissions or content blocks rollback.
        if os.name != "nt":
            self.key.chmod(0o644)
            with self.assertRaises(ValueError):
                clients.rollback_integration_updates(self.paths, backup_id, confirm=True)
            self.key.chmod(original_mode)

        self.key.write_bytes(b"b" * 64 + b"\n")
        with self.assertRaises(ValueError):
            clients.rollback_integration_updates(self.paths, backup_id, confirm=True)
        self.key.write_bytes(original_key)

        # Missing owner key (including a prior interrupted staged removal) blocks rollback instead of claiming complete.
        staged = self.key.parent / ".oksoko-rm-prior"
        self.key.rename(staged)
        with self.assertRaises(ValueError):
            clients.rollback_integration_updates(self.paths, backup_id)
        with self.assertRaises(ValueError):
            clients.rollback_integration_updates(self.paths, backup_id, confirm=True)
        self.assertFalse(self.key.exists())
        self.assertEqual(staged.read_bytes(), original_key)

    def test_rollback_actual_concurrent_writer_thread_never_loses_owner_key(self):
        result = self.apply(profiles=["claude"])
        original_key = self.key.read_bytes()
        original_stat = self.key.lstat()
        original_mode = stat.S_IMODE(original_stat.st_mode)
        concurrent_doc = json.dumps({
            "projects": {
                str(self.root / "concurrent"): {
                    "mcpServers": {
                        "alias": {
                            "command": "/opt/oksoko",
                            "args": ["mcp-serve", "--multi-project", "--external-workflows", f"--external-o={self.key}"],
                        }
                    }
                }
            }
        })
        start_writer = threading.Event()
        writer_done = threading.Event()
        writer_error = []

        def concurrent_writer():
            try:
                start_writer.wait(timeout=5)
                self.write(self.agy, concurrent_doc)
            except BaseException as exc:  # pragma: no cover - test diagnostic
                writer_error.append(exc)
            finally:
                writer_done.set()

        thread = threading.Thread(target=concurrent_writer, daemon=True)
        thread.start()
        real_load = clients.integrations._load

        def trigger_writer_after_agy_read(path):
            value = real_load(path)
            if Path(path) == self.agy and not start_writer.is_set():
                start_writer.set()
                writer_done.wait(timeout=5)
            return value

        with patch.object(clients.integrations, "_load", side_effect=trigger_writer_after_agy_read), \
             patch.object(clients, "_restore_move") as restore_move:
            rolled = clients.rollback_integration_updates(self.paths, result["backup_id"], confirm=True)

        thread.join(timeout=5)
        self.assertEqual(writer_error, [])
        self.assertTrue(writer_done.is_set())
        self.assertTrue(rolled["rolled_back"])
        self.assertEqual(rolled["retained_keys"], [str(self.key)])
        restore_move.assert_not_called()
        self.assertFalse(self.claude.exists())
        self.assertEqual(self.agy.read_text(encoding="utf-8"), concurrent_doc)
        self.assertTrue(self.key.is_file())
        self.assertEqual(self.key.read_bytes(), original_key)
        self.assertEqual(stat.S_IMODE(self.key.lstat().st_mode), original_mode)
        self.assertTrue(os.path.samestat(original_stat, self.key.lstat()))
        self.assertEqual(list(self.key.parent.glob(".oksoko-rm-*")), [])


@unittest.skipUnless(os.name == "posix", "Disposable POSIX home without an installed wrapper")
class FreshClientIntegrationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = root / "home"
        self.cwd = root / "client"
        self.cwd.mkdir()
        (self.home / ".codex").mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "TMPDIR": str(root), "PATH": str(root / "empty-bin"),
            "PYTHONPATH": str(Path(clients.__file__).resolve().parents[1]),
        }, clear=True))
        self.paths = resolve_paths()
        self.config = self.home / ".codex/config.toml"
        self.key = self.paths.config_dir / "external-owner.key"

    def integrate(self, *args):
        run = subprocess.run([sys.executable, "-B", "-m", "oksoko", "--json", "integrate", *args],
                             cwd=self.cwd, capture_output=True, text=True, timeout=20)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def check_mcp(self, workflows):
        entry = tomllib.loads(self.config.read_text())["mcp_servers"]["oksoko"]
        self.assertEqual(entry["command"], str(Path(sys.executable).absolute()))
        requests = [
            {"id": 1, "method": "initialize"},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/list"},
            {"id": 3, "method": "tools/call", "params": {"name": "oksoko_projects", "arguments": {}}},
            {"id": 4, "method": "tools/call", "params": {
                "name": "oksoko_status", "arguments": {"project_path": str(self.cwd)}}},
        ]
        frames = "".join(json.dumps({"jsonrpc": "2.0", **r}) + "\n" for r in requests)
        run = subprocess.run([entry["command"], *entry["args"]], env={**os.environ, **entry["env"]},
                             cwd=self.cwd, input=frames, capture_output=True, text=True, timeout=20)
        self.assertEqual(run.returncode, 0, run.stderr)
        replies = {r["id"]: r["result"] for r in map(json.loads, run.stdout.splitlines())}
        self.assertEqual(replies[1]["serverInfo"]["name"], "oksoko")
        names = {tool["name"] for tool in replies[2]["tools"]}
        self.assertTrue({"oksoko_status", "oksoko_projects"} <= names)
        if workflows:
            self.assertTrue({"oksoko_work_submit", "oksoko_work_status"} <= names)
        else:
            self.assertFalse(any(name.startswith("oksoko_work_") for name in names))
        self.assertFalse(replies[3]["isError"])
        self.assertEqual(json.loads(replies[3]["content"][0]["text"]), {"projects": []})
        self.assertTrue(replies[4]["isError"])
        self.assertIn("oksoko_projects", replies[4]["content"][0]["text"])

    def exercise_install(self, mode):
        self.assertEqual({r.classification for r in preflight(self.paths)}, {"absent"})
        result = self.integrate("--apply", "--profiles", "codex", "--mode", mode, "--confirm")
        self.assertTrue(result["applied"])
        self.assertEqual({r.classification for r in preflight(self.paths)}, {"owned"})
        self.assertFalse(self.paths.config_file.exists())
        skills = [self.home / name / "skills/oksoko/SKILL.md" for name in (".codex", ".agents")]
        for skill in skills:
            self.assertEqual(skill.read_bytes(), clients.integrations.SKILL.read_bytes())
        workflows = mode == clients.WORKFLOWS
        self.assertEqual(self.paths.db_file.exists(), workflows)
        self.assertEqual(self.key.exists(), workflows)
        if mode == clients.SKILL_ONLY:
            self.assertFalse(self.config.exists())
        else:
            self.check_mcp(workflows)
        check = check_connection(self.paths, "codex", mode)
        self.assertFalse(check["client_session_verified"])
        if mode == clients.SKILL_ONLY:
            self.assertTrue(check["cli"], check)
            self.assertIsNone(check["mcp"])
        else:
            self.assertTrue(check["mcp"] and check["tools"], check)
        key_before = (self.key.read_bytes(), self.key.lstat()) if workflows else None
        preview = self.integrate("--rollback", result["backup_id"])
        self.assertFalse(preview["rolled_back"])
        self.assertEqual(preview["retained_keys"], [str(self.key)] if workflows else [])
        undo = self.integrate("--rollback", result["backup_id"], "--confirm")
        self.assertTrue(undo["rolled_back"])
        self.assertEqual(undo["retained_keys"], [str(self.key)] if workflows else [])
        for path in (*skills, self.config):
            self.assertFalse(path.exists(), path)
        if workflows:
            self.assertTrue(self.key.is_file())
            self.assertEqual(self.key.read_bytes(), key_before[0])
            self.assertTrue(os.path.samestat(key_before[1], self.key.lstat()))
        else:
            self.assertFalse(self.key.exists())
        self.assertEqual(self.paths.db_file.exists(), workflows)
        self.assertEqual({r.classification for r in preflight(self.paths)}, {"owned"})

    def test_macos_launch_roots_round_trip(self):
        adapter = MacOSPlatformAdapter()
        self.enterContext(patch("oksoko.platform._DEFAULT_PLATFORM", adapter))
        names = ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")
        for mask in range(8):
            overrides = {name: str(self.home / name) for i, name in enumerate(names) if mask & (1 << i)}
            with self.subTest(overrides=overrides), patch.dict(os.environ, overrides):
                paths = resolve_paths()
                entry = clients._entry(paths, clients.READONLY, None, None)
                pins = entry["env"]
                self.assertEqual({k: pins[k] for k in overrides}, overrides)
                with patch.dict(os.environ, {"HOME": str(self.home), **pins}, clear=True):
                    self.assertEqual(resolve_paths(), paths)
                conflicts = {name: str(self.cwd / name) for name in (*names, "OKSOKO_HOME")}
                with patch.dict(os.environ, {**conflicts, **pins}):
                    self.assertEqual(resolve_paths(), paths)
                self.assertEqual(len({paths.config_dir, paths.data_dir, paths.state_dir}), 3)
        with patch.dict(os.environ, {"OKSOKO_HOME": str(self.cwd), **overrides}):
            roots = (self.cwd / "config", self.cwd / "data", self.cwd / "state")
            self.assertEqual(clients._environment(resolve_paths()), {
                "OKSOKO_HOME": str(self.cwd), clients.MCP_ROOTS_ENV: mcp_roots_fingerprint(roots),
            })

    def test_macos_native_owner_and_stale_pins(self):
        self.enterContext(patch("oksoko.platform._DEFAULT_PLATFORM", MacOSPlatformAdapter()))
        paths = resolve_paths()
        for name in ("OKSOKO_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
            with patch.dict(os.environ, {name: str(self.cwd)}), self.assertRaises(ValueError):
                clients._environment(paths)
        self.config.write_text('theme = "dark"\n[mcp_servers.other]\ncommand = "other"\n')
        options = dict(profiles=["codex"], confirm=True, owner_key_file=self.cwd / "custom.key")
        clients.apply_integration_updates(paths, **options)
        doc = tomllib.loads(self.config.read_text())
        self.assertEqual(doc["theme"], "dark")
        self.assertEqual(doc["mcp_servers"]["other"], {"command": "other"})
        entry = doc["mcp_servers"]["oksoko"]
        key, digest = clients.panel_workflow_owner(paths, entry)
        self.assertEqual(key, options["owner_key_file"])
        with patch.dict(os.environ, entry["env"]):
            self.assertEqual(clients.panel_workflow_owner(resolve_paths(), entry), (key, digest))
        stale = dict(entry, env={**entry["env"], "XDG_CONFIG_HOME": str(paths.config_dir.parent)})
        with self.assertRaises(ValueError):
            clients.panel_workflow_owner(paths, stale)
        readonly = clients._entry(paths, clients.READONLY, None, None)
        readonly["env"] = stale["env"]
        self.config.write_text(clients._merge("", True, readonly))
        profile = next(p for p in clients.discover_client_profiles(paths) if p.profile_id == "codex")
        self.assertEqual(clients._audit_mcp(paths, profile, None)["status"], "outdated")

    def test_macos_mcp_conflicting_client_environment(self):
        from oksoko import cli
        from oksoko.adapters.context import _verify_oksoko_mcp_entry

        self.enterContext(patch("oksoko.platform._DEFAULT_PLATFORM", MacOSPlatformAdapter()))
        paths = resolve_paths()
        paths.ensure_all()
        conflicts = {name: str(self.cwd / name) for name in ("OKSOKO_HOME", *clients._XDG_ROOTS)}
        entry = clients._entry(paths, clients.READONLY, None, None)
        for toml in (True, False):
            saved = clients._merge("" if toml else "{}", toml, entry)
            self.assertEqual(clients._parse(saved, toml), ("present", entry))
        _verify_oksoko_mcp_entry(
            entry, launch_env={**os.environ, **conflicts}, cwd=self.cwd, project_root=None,
            expected_state_roots=(paths.config_dir, paths.data_dir, paths.state_dir), anchor_root=None,
            allow_user_external_mcp=True,
        )
        # Exercise a real child process with the macOS adapter even on Linux.
        script = ("import oksoko.platform as p; p._DEFAULT_PLATFORM=p.MacOSPlatformAdapter(); "
                  "from oksoko.cli import main; raise SystemExit(main())")
        frames = "".join(json.dumps({"jsonrpc": "2.0", **request}) + "\n" for request in (
            {"id": 1, "method": "initialize"},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/list"},
        ))
        run = subprocess.run([sys.executable, "-B", "-c", script, *entry["args"][-3:]],
                             env={**os.environ, **conflicts, **entry["env"]}, cwd=self.cwd,
                             input=frames, capture_output=True, text=True, timeout=20)
        self.assertEqual(run.returncode, 0, run.stderr)
        replies = {r["id"]: r["result"] for r in map(json.loads, run.stdout.splitlines())}
        self.assertEqual(replies[1]["serverInfo"]["name"], "oksoko")
        names = {tool["name"] for tool in replies[2]["tools"]}
        self.assertTrue({"oksoko_projects", "oksoko_status"} <= names)
        self.assertFalse(any(name.startswith("oksoko_work_") for name in names))
        with patch.dict(os.environ, {**entry["env"], "HOME": str(self.cwd)}):
            resolve_paths().ensure_all()
        for mode in (clients.READONLY, clients.WORKFLOWS):
            args = clients._entry(paths, mode, None, self.cwd / "owner.key")["args"]
            with patch.dict(os.environ, {**entry["env"], "HOME": str(self.cwd)}), \
                    patch.object(cli, "OksokoEngine") as engine, patch.object(cli, "is_managed_worker_readonly") as db, \
                    patch.object(cli, "load_external_owner_fingerprint") as owner, patch("sys.stderr") as stderr:
                self.assertEqual(cli.main(args[args.index("mcp-serve"):]), 1)
                self.assertIn("MCP application roots", str(stderr.write.call_args_list))
                engine.assert_not_called()
                db.assert_not_called()
                owner.assert_not_called()

    def test_macos_stale_inherited_fingerprint(self):
        from oksoko.adapters.context import ProviderContextError, _verify_oksoko_mcp_entry
        from oksoko.mcp_server import render_integration_dry_run

        self.enterContext(patch("oksoko.platform._DEFAULT_PLATFORM", MacOSPlatformAdapter()))
        with patch.dict(os.environ, {"HOME": str(self.cwd)}):
            stale = clients._environment(resolve_paths())[clients.MCP_ROOTS_ENV]
        script = ("import oksoko.platform as p; p._DEFAULT_PLATFORM=p.MacOSPlatformAdapter(); "
                  "from oksoko.cli import main; raise SystemExit(main())")
        for overrides in ({}, {"XDG_DATA_HOME": str(self.cwd / "partial")},
                          {"OKSOKO_HOME": str(self.cwd / "explicit")}):
            with self.subTest(overrides=overrides), patch.dict(os.environ, overrides):
                paths = resolve_paths()
                dry = render_integration_dry_run(multi_project=True)
                entry = dry["antigravity_cli (mcp_config.json)"]["mcpServers"]["oksoko"]
                applied = clients.apply_integration_updates(paths, profiles=["codex"], mode=clients.READONLY,
                                                            confirm=True)
                self.assertTrue(applied["applied"])
                self.assertEqual(tomllib.loads(self.config.read_text())["mcp_servers"]["oksoko"], entry)
                launch = {**os.environ, clients.MCP_ROOTS_ENV: stale, "OKSOKO_HOME": str(self.cwd / "other")}
                options = dict(launch_env=launch, cwd=self.cwd, project_root=None, anchor_root=None,
                               expected_state_roots=(paths.config_dir, paths.data_dir, paths.state_dir),
                               allow_user_external_mcp=True)
                _verify_oksoko_mcp_entry(entry, **options)
                args = entry["args"]
                command = [sys.executable, "-B", "-c", script, *args[args.index("mcp-serve"):]]

                def serve(env):
                    return subprocess.run(command, env=env, cwd=self.cwd, capture_output=True, text=True,
                                          input='{"jsonrpc":"2.0","method":"initialize","id":1}\n', timeout=20)

                child = {**launch, **entry["env"]}
                run = serve(child)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(json.loads(run.stdout)["result"]["serverInfo"]["name"], "oksoko")
                for name in (["OKSOKO_HOME"] if "OKSOKO_HOME" in overrides else ["HOME", "OKSOKO_HOME"]):
                    drift = {name: str(self.cwd / "drift")}
                    with self.assertRaises(ProviderContextError):
                        _verify_oksoko_mcp_entry(dict(entry, env={**entry["env"], **drift}), **options)
                    run = serve({**child, **drift})
                    self.assertEqual(run.returncode, 1)
                    self.assertIn("MCP application roots", run.stderr)
                clients.rollback_integration_updates(paths, applied["backup_id"], confirm=True)

    def test_macos_explicit_home_legacy_migration(self):
        from oksoko.adapters.context import _verify_oksoko_mcp_entry

        self.enterContext(patch("oksoko.platform._DEFAULT_PLATFORM", MacOSPlatformAdapter()))
        home = {"OKSOKO_HOME": str(self.cwd / "explicit")}
        self.enterContext(patch.dict(os.environ, home))
        paths = resolve_paths()
        key = self.cwd / "custom.key"
        key.write_text("a" * 64)
        key.chmod(0o600)
        for mode in (clients.READONLY, clients.WORKFLOWS):
            current = clients._entry(paths, mode, None, key)
            legacy = dict(current, env=home)
            _verify_oksoko_mcp_entry(legacy, launch_env=dict(os.environ), cwd=self.cwd, project_root=None,
                                     expected_state_roots=(paths.config_dir, paths.data_dir, paths.state_dir),
                                     anchor_root=None, allow_user_external_mcp=True)
            saved = clients._merge("", True, legacy)
            self.config.write_text(saved)
            clients.panel_connection_state(paths, "codex", mode)
            if mode == clients.WORKFLOWS:
                joined = dict(legacy, args=[*legacy["args"][:-2], f"--external-owner-key-file={key}"])
                self.assertEqual(clients.panel_workflow_owner(paths, joined, allow_legacy=True)[0], key)
                for invalid in ({"OKSOKO_HOME": str(self.cwd)}, {**home, "XDG_DATA_HOME": str(self.cwd)},
                                {**home, clients.MCP_ROOTS_ENV: "0" * 64}):
                    with self.assertRaises(ValueError):
                        clients.panel_workflow_owner(paths, dict(legacy, env=invalid), allow_legacy=True)
            result = clients.apply_integration_updates(paths, profiles=["codex"], mode=mode, confirm=True)
            self.assertTrue(result["applied"])
            self.assertEqual(clients._parse(self.config.read_text(), True), ("present", current))
            clients.rollback_integration_updates(paths, result["backup_id"], confirm=True)
            self.assertEqual(self.config.read_text(), saved)

    def test_macos_pre_fingerprint_workflow_rollback(self):
        import io
        from unittest.mock import Mock
        from oksoko import cli
        from oksoko.web import _PanelHandler, RequestError

        self.enterContext(patch("oksoko.platform._DEFAULT_PLATFORM", MacOSPlatformAdapter()))
        home = {"OKSOKO_HOME": str(self.cwd / "explicit")}
        self.enterContext(patch.dict(os.environ, home))
        paths = resolve_paths()
        key = self.cwd / "custom.key"
        other = self.cwd / "other.key"
        for path, value in ((key, "a"), (other, "b")):
            path.write_text(value * 64)
            path.chmod(0o600)
        handler = Mock()
        handler.server.jobs.engine.paths = paths

        def panel(operation, **body):
            handler._control_body.return_value = body
            return _PanelHandler._client_connections(handler, operation, handler.path)

        with patch.object(clients, "_environment", return_value=home):
            split = clients._entry(paths, clients.WORKFLOWS, None, key)
            joined = dict(split, args=[*split["args"][:-2], f"--external-owner-key-file={key}"])
            readonly = clients._entry(paths, clients.READONLY, None, key)
        for via, previous in (("cli", joined), ("panel", joined), ("panel", readonly), ("panel", None)):
            with self.subTest(via=via, previous=previous):
                saved = clients._merge("", True, previous) if previous else None
                if saved is None:
                    self.config.unlink(missing_ok=True)
                else:
                    self.config.write_text(saved)
                with patch.object(clients, "_environment", return_value=home):
                    result = clients.apply_integration_updates(
                        paths, profiles=["codex"], owner_key_file=key, confirm=True)
                backup = result["backup_id"]
                installed = self.config.read_text()
                self.assertEqual(clients._parse(installed, True)[1], split)
                with patch("oksoko.panel_client_checks.subprocess", TimeoutExpired=subprocess.TimeoutExpired) as probe:
                    self.assertFalse(check_connection(paths, "codex", clients.WORKFLOWS)["mcp"])
                    probe.run.assert_not_called()
                if via == "cli":
                    args = ["--json", "integrate", "--rollback", backup]
                    with patch("sys.stdout", new_callable=io.StringIO):
                        self.assertEqual(cli.main(args), 0)
                        self.assertEqual(self.config.read_text(), installed)
                        self.assertEqual(cli.main([*args, "--confirm"]), 0)
                else:
                    plan = panel("rollback-preview", backup_id=backup)
                    self.assertEqual(self.config.read_text(), installed)
                    self.assertTrue(panel("rollback", backup_id=backup, confirmed=True,
                                          revision=plan["revision"])["rolled_back"])
                self.assertEqual(self.config.read_text() if self.config.exists() else None, saved)

        # Even a matching backup digest cannot authorize another owner or environment.
        saved = clients._merge("", True, joined)
        for invalid in (dict(split, args=[*split["args"][:-1], str(other)]),
                        dict(split, env={"OKSOKO_HOME": str(self.cwd)}),
                        dict(split, env={**home, "HOME": str(self.home)}),
                        dict(split, env={**home, clients.MCP_ROOTS_ENV: "0" * 64})):
            installed = clients._merge("", True, invalid)
            self.config.write_text(installed)
            change = clients._Change(self.config, "mcp", saved, installed, "update")
            backup = clients._backup(paths, [change], self.home)
            with self.assertRaises(ValueError):
                clients.rollback_integration_updates(paths, backup, confirm=True)
            with self.assertRaises(RequestError):
                panel("rollback-preview", backup_id=backup)
            if invalid["env"] != home:
                # With no saved owner, only the Panel review checks the installed entry.
                created = clients._Change(self.config, "mcp", None, installed, "create")
                with self.assertRaises(RequestError):
                    panel("rollback-preview", backup_id=clients._backup(paths, [created], self.home))
            self.assertEqual(self.config.read_text(), installed)

    def test_macos_legacy_workflow_update_cli_and_panel(self):
        import io
        from unittest.mock import Mock
        from oksoko import cli
        from oksoko.web import _PanelHandler

        self.enterContext(patch("oksoko.platform._DEFAULT_PLATFORM", MacOSPlatformAdapter()))
        paths = resolve_paths()
        key = self.cwd / "custom.key"
        key.write_text("a" * 64)
        key.chmod(0o600)
        identity = key.stat()
        current = clients._entry(paths, clients.WORKFLOWS, None, key)
        legacy = dict(current, env={"XDG_CONFIG_HOME": str(paths.config_dir.parent),
                                    "XDG_DATA_HOME": str(paths.data_dir.parent),
                                    "XDG_STATE_HOME": str(paths.state_dir.parent)})
        for invalid in (dict(legacy, command="/wrong/oksoko"),
                        dict(legacy, env={**legacy["env"], "XDG_DATA_HOME": str(self.cwd)}),
                        dict(legacy, args=[*legacy["args"], "--external-dispatch"])):
            with self.assertRaises(ValueError):
                clients.panel_workflow_owner(paths, invalid, allow_legacy=True)
        key.chmod(0o644)
        with self.assertRaises(ValueError):
            clients.panel_workflow_owner(paths, legacy, allow_legacy=True)
        key.chmod(0o600)
        for name in ("codex", "claude"):
            profile = next(p for p in clients.discover_client_profiles(paths) if p.profile_id == name)
            toml = name == "codex"
            source = 'theme = "dark"\n' if toml else '{"theme":"dark"}'
            saved = clients._merge(source, toml, legacy)
            profile.mcp_path.write_text(saved)
            self.assertEqual(clients._audit_mcp(paths, profile, None)["status"], "outdated")
            with patch("oksoko.panel_client_checks.subprocess", TimeoutExpired=subprocess.TimeoutExpired) as probe:
                self.assertFalse(check_connection(paths, name, clients.WORKFLOWS)["mcp"])
                probe.run.assert_not_called()
            with self.assertRaises(ValueError):
                clients.panel_connection_state(paths, name, clients.READONLY)
            if toml:
                args = ["--json", "integrate", "--apply", "--profiles", name, "--mode", clients.WORKFLOWS]
                with patch("sys.stdout", new_callable=io.StringIO):
                    self.assertEqual(cli.main(args), 0)
                    self.assertEqual(profile.mcp_path.read_text(), saved)
                with patch("sys.stdout", new_callable=io.StringIO) as output:
                    self.assertEqual(cli.main([*args, "--confirm"]), 0)
                    result = json.loads(output.getvalue())
            else:
                handler = Mock()
                handler.server.jobs.engine.paths = paths
                body = {"profile": name, "mode": clients.WORKFLOWS}
                handler._control_body.return_value = body
                plan = _PanelHandler._client_connections(handler, "client-preview", handler.path)
                self.assertEqual(profile.mcp_path.read_text(), saved)
                handler._control_body.return_value = dict(body, confirmed=True, revision=plan["revision"])
                result = _PanelHandler._client_connections(handler, "client-apply", handler.path)
                self.assertTrue(result["applied"])
            updated = profile.mcp_path.read_text()
            self.assertEqual(clients._parse(updated, toml), ("present", current))
            self.assertEqual((tomllib.loads if toml else json.loads)(updated)["theme"], "dark")
            self.assertTrue(os.path.samestat(identity, key.stat()))
            self.assertEqual(key.read_text(), "a" * 64)
            self.assertFalse((paths.config_dir / "external-owner.key").exists())

            backup = result["backup_id"]
            changed = dict(current, args=[*current["args"][:-1], str(self.cwd / "other.key")])
            profile.mcp_path.write_text(clients._merge(updated, toml, changed))
            for confirm in (False, True):
                with self.assertRaises(ValueError):
                    clients.rollback_integration_updates(paths, backup, confirm=confirm)
            profile.mcp_path.write_text(updated)
            if toml:
                args = ["--json", "integrate", "--rollback", backup]
                with patch("sys.stdout", new_callable=io.StringIO):
                    self.assertEqual(cli.main(args), 0)
                    self.assertEqual(profile.mcp_path.read_text(), updated)
                    self.assertEqual(cli.main([*args, "--confirm"]), 0)
            else:
                handler._control_body.return_value = {"backup_id": backup}
                plan = _PanelHandler._client_connections(handler, "rollback-preview", handler.path)
                self.assertEqual(profile.mcp_path.read_text(), updated)
                handler._control_body.return_value = dict(backup_id=backup, confirmed=True, revision=plan["revision"])
                self.assertTrue(_PanelHandler._client_connections(handler, "rollback", handler.path)["rolled_back"])
            self.assertEqual(profile.mcp_path.read_text(), saved)
            self.assertTrue(os.path.samestat(identity, key.stat()))
            self.assertEqual(key.read_text(), "a" * 64)

    def test_macos_legacy_readonly_panel_update(self):
        from unittest.mock import Mock
        from oksoko.web import _PanelHandler, RequestError

        self.enterContext(patch("oksoko.platform._DEFAULT_PLATFORM", MacOSPlatformAdapter()))
        paths = resolve_paths()
        current = clients._entry(paths, clients.READONLY, None, None)
        roots = (paths.config_dir, paths.data_dir, paths.state_dir)
        legacy = dict(current, env=dict(zip(clients._XDG_ROOTS, (str(r.parent) for r in roots), strict=True)))
        handler = Mock()
        handler.server.jobs.engine.paths = paths
        body = {"profile": "codex", "mode": clients.READONLY}
        handler._control_body.return_value = body
        for invalid in (dict(legacy, command="/wrong/oksoko"),
                        dict(legacy, args=legacy["args"][:-1]),
                        dict(legacy, env={**legacy["env"], "OKSOKO_HOME": str(self.cwd)})):
            self.config.write_text(clients._merge("", True, invalid))
            with self.assertRaises(RequestError):
                _PanelHandler._client_connections(handler, "client-preview", handler.path)
        saved = clients._merge("", True, legacy)
        self.config.write_text(saved)
        with patch("oksoko.panel_client_checks.subprocess", TimeoutExpired=subprocess.TimeoutExpired) as probe:
            self.assertFalse(check_connection(paths, "codex", clients.READONLY)["mcp"])
            probe.run.assert_not_called()
        plan = _PanelHandler._client_connections(handler, "client-preview", handler.path)
        self.assertEqual(self.config.read_text(), saved)
        handler._control_body.return_value = dict(body, confirmed=True, revision=plan["revision"])
        self.assertTrue(_PanelHandler._client_connections(handler, "client-apply", handler.path)["applied"])
        self.assertEqual(clients._parse(self.config.read_text(), True), ("present", current))

    def test_macos_dry_run_formats_and_scope(self):
        from oksoko.adapters.context import _verify_oksoko_mcp_entry, ProviderContextError
        from oksoko.mcp_server import render_integration_dry_run

        self.enterContext(patch("oksoko.platform._DEFAULT_PLATFORM", MacOSPlatformAdapter()))
        owner = ["--external-workflows", "--external-owner-key-file", str(self.cwd / "owner.key")]
        conflicts = {name: str(self.cwd / name) for name in ("OKSOKO_HOME", *clients._XDG_ROOTS)}
        for overrides in ({}, {"XDG_DATA_HOME": str(self.cwd / "data base")}, {"OKSOKO_HOME": str(self.cwd)}):
            with patch.dict(os.environ, overrides):
                paths = resolve_paths()
                pins = clients._environment(paths)
                for multi in (False, True):
                    for flags in (None, owner):
                        result = render_integration_dry_run(project_path=str(self.cwd), multi_project=multi,
                                                           external_args=flags)
                        entry = result["claude_code (~/.claude.json or .mcp.json)"]["mcpServers"]["oksoko"]
                        self.assertEqual(entry["env"], pins)
                        self.assertEqual(result["antigravity_cli (mcp_config.json)"]["mcpServers"]["oksoko"], entry)
                        toml = tomllib.loads(result["codex_cli (~/.codex/config.toml)"])
                        self.assertEqual(toml["mcp_servers"]["oksoko"], entry)
                        self.assertEqual(shlex.split(result["antigravity_cli (command)"]), [
                            "/usr/bin/env", *(f"{k}={v}" for k, v in pins.items()), entry["command"], *entry["args"]])
                        target = ["mcp-serve", "--multi-project"] if multi else ["--project", str(self.cwd), "mcp-serve"]
                        tail = [*target, *(flags or ["--read-only"])]
                        self.assertEqual(entry["args"][-len(tail):], tail)
                        options = dict(launch_env={**os.environ, **conflicts}, cwd=self.cwd, project_root=self.cwd,
                                       expected_state_roots=(paths.config_dir, paths.data_dir, paths.state_dir),
                                       anchor_root=None, allow_user_external_mcp=multi or bool(flags))
                        _verify_oksoko_mcp_entry(entry, **options)
                        if clients.MCP_ROOTS_ENV in pins:
                            bad = dict(entry, env={**pins, clients.MCP_ROOTS_ENV: "0" * 64})
                            with self.assertRaises(ProviderContextError):
                                _verify_oksoko_mcp_entry(bad, **options)

    def test_fresh_read_only(self):
        self.exercise_install(clients.READONLY)

    def test_fresh_workflows(self):
        self.exercise_install(clients.WORKFLOWS)

    def test_fresh_skill_only(self):
        self.exercise_install(clients.SKILL_ONLY)

    def test_owned_roots_without_database_and_existing_database(self):
        self.paths.ensure_all()
        self.assertFalse(self.paths.db_file.exists())
        clients.apply_integration_updates(self.paths, profiles=["codex"], confirm=True)
        self.check_mcp(workflows=True)
        db = self.paths.db_file
        before = db.stat()
        clients.apply_integration_updates(self.paths, profiles=["claude"], confirm=True)
        self.assertTrue(os.path.samestat(before, db.stat()))
        self.assertEqual(db.stat().st_mtime_ns, before.st_mtime_ns)

    def test_preview_blocked_denied_and_managed_calls_do_not_initialize_state(self):
        def deny(plan, changes):
            raise ValueError("denied")

        options = {"profiles": ["codex"]}
        self.assertFalse(clients.apply_integration_updates(self.paths, **options)["applied"])
        self.config.write_text("[invalid")
        self.assertTrue(clients.apply_integration_updates(self.paths, confirm=True, **options)["blocked"])
        self.config.unlink()
        with self.assertRaisesRegex(ValueError, "denied"):
            clients.apply_integration_updates(self.paths, confirm=True, review=deny, **options)
        with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "worker"}), self.assertRaisesRegex(ValueError, "Managed"):
            clients.apply_integration_updates(self.paths, confirm=True, **options)
        self.assertEqual(list(self.home.rglob("*")), [self.home / ".codex"])

    def test_managed_worker_cannot_rollback(self):
        result = clients.apply_integration_updates(self.paths, profiles=["codex"], confirm=True)
        before = sorted(self.home.rglob("*"))
        with patch.dict(os.environ, {"OKSOKO_MANAGED": "1"}), self.assertRaisesRegex(ValueError, "Managed"):
            clients.rollback_integration_updates(self.paths, result["backup_id"], confirm=True)
        self.assertEqual(sorted(self.home.rglob("*")), before)

    def test_current_integration_does_not_recreate_missing_database(self):
        options = {"profiles": ["codex"], "confirm": True}
        clients.apply_integration_updates(self.paths, **options)
        self.paths.db_file.unlink()
        before = sorted(self.home.rglob("*"))
        self.assertFalse(clients.apply_integration_updates(self.paths, **options)["applied"])
        self.assertEqual(sorted(self.home.rglob("*")), before)

    def test_unowned_data_is_never_adopted(self):
        data = self.paths.data_dir
        data.mkdir(parents=True)
        for name in (None, "integration-backups", "state.db"):
            with self.subTest(name=name):
                if name:
                    (data / name).touch()
                before = sorted(self.home.rglob("*"))
                with self.assertRaises(StateOwnershipError):
                    clients.apply_integration_updates(self.paths, profiles=["codex"], confirm=True)
                self.assertEqual(sorted(self.home.rglob("*")), before)
                if name:
                    (data / name).unlink()

    def test_unsafe_backup_directory_blocks_database_creation(self):
        self.paths.ensure_all()
        (self.paths.data_dir / "integration-backups").symlink_to(self.cwd, target_is_directory=True)
        before = sorted(self.home.rglob("*"))
        with self.assertRaises(StateOwnershipError):
            clients.apply_integration_updates(self.paths, profiles=["codex"], confirm=True)
        self.assertEqual(sorted(self.home.rglob("*")), before)
        self.assertEqual(list(self.cwd.iterdir()), [])

    def test_workflow_initialization_does_not_replace_a_concurrent_database(self):
        self.paths.ensure_all()
        publish = clients._restore_move

        def race(root, staged, target):
            target.write_bytes(b"another writer")
            publish(root, staged, target)

        with patch.object(clients, "_restore_move", side_effect=race), self.assertRaises(FileExistsError):
            clients.apply_integration_updates(self.paths, profiles=["codex"], confirm=True)
        self.assertEqual(self.paths.db_file.read_bytes(), b"another writer")
        self.assertFalse(self.key.exists())
        self.assertFalse(self.config.exists())
        self.assertFalse((self.paths.data_dir / "integration-backups").exists())

    def test_unsafe_or_uninitialized_ledger_is_never_repaired(self):
        self.paths.ensure_all()
        db = self.paths.db_file
        for kind in ("symlink", "orphan", "empty"):
            with self.subTest(kind=kind):
                path = db.with_name("state.db-wal") if kind == "orphan" else db
                if kind == "symlink":
                    path.symlink_to(self.cwd / "missing")
                else:
                    path.touch(mode=0o600)
                before = sorted(self.home.rglob("*"))
                with self.assertRaises((StateOwnershipError, StoreError)):
                    clients.apply_integration_updates(self.paths, profiles=["codex"], confirm=True)
                self.assertEqual(sorted(self.home.rglob("*")), before)
                self.assertFalse((self.cwd / "missing").exists())
                if kind != "symlink":
                    self.assertEqual(path.stat().st_size, 0)
                path.unlink()
