"""Offline integration tests against disposable client homes."""

import json
import stat
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from oksoko import client_integrations as clients
from oksoko.config import resolve_paths
from oksoko.platform import UnsafePathError
from oksoko.store import StateStore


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

    def test_discovery_only_registered_and_defaults(self):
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
        self.assertEqual(self.snapshot(), before)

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
        preview = clients.rollback_integration_updates(self.paths, backup_id)
        self.assertEqual(self.snapshot(), after)
        output = json.dumps([audit, plan, applied, again, preview])
        self.assertNotIn(marker, output)
        self.assertFalse(self.key.read_text().strip() in output)
        clients.rollback_integration_updates(self.paths, backup_id, confirm=True)
        self.assertEqual(before, self.snapshot())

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
