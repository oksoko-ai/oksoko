"""Offline coverage for native client integrations and their panel controls."""

import json
import os
import re
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from oksoko import integrations as api
from oksoko.core import PolicyViolationError
from oksoko.web import PanelServer

if __package__:
    from . import test_v057_auth_flow_and_api as fixture
else:
    import test_v057_auth_flow_and_api as fixture

ROOT = Path(__file__).resolve().parents[1]
BASE = "/api/integrations/"


class FileIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)}))
        self.project = self.home / "project with spaces"

    def test_package_asset_is_canonical(self):
        self.assertEqual(api.SKILL.read_bytes(), (ROOT / "skills/oksoko/SKILL.md").read_bytes())
        metadata = tomllib.loads((ROOT / "pyproject.toml").read_text())
        self.assertIn(api.SKILL.relative_to(ROOT / "src/oksoko").as_posix(),
                      metadata["tool"]["setuptools"]["package-data"]["oksoko"])

    def test_skill_lifecycle(self):
        for client, relative in api.ROOTS.items():
            with self.subTest(client=client):
                root = self.home / relative
                plan = api.preview(client, "skill")
                target = root / "skills/oksoko/SKILL.md"
                self.assertEqual(plan["target"], str(target))
                self.assertEqual(plan["action"], "install")
                self.assertTrue(plan["diff"])
                self.assertFalse(api.status()["clients"][client]["root_exists"])
                self.assertFalse(root.exists())
                with self.assertRaises(ValueError):
                    api.apply(client, "skill")
                api.apply(client, "skill", confirmed=True)
                self.assertEqual(target.read_bytes(), api.SKILL.read_bytes())
                self.assertTrue(api.status()["clients"][client]["skill"]["current"])
                self.assertEqual(api.apply(client, "skill", confirmed=True)["action"], "unchanged")
                target.write_text("---\nname: oksoko\n---\nold")
                self.assertFalse(api.status()["clients"][client]["skill"]["current"])
                self.assertEqual(api.apply(client, "skill", confirmed=True)["action"], "update")
                foreign = root / "skills/foreign/SKILL.md"
                foreign.parent.mkdir()
                foreign.write_text("another skill")
                sibling = target.with_name("notes.md")
                sibling.write_text("keep")
                with self.assertRaises(ValueError):
                    api.remove(client, "skill", confirmed=1)
                self.assertEqual(api.remove(client, "skill", confirmed=True)["action"], "remove")
                self.assertFalse(target.exists())
                self.assertEqual(sibling.read_text(), "keep")
                sibling.unlink()
                api.apply(client, "skill", confirmed=True)
                api.remove(client, "skill", confirmed=True)
                self.assertFalse(target.parent.exists())
                self.assertEqual(foreign.read_text(), "another skill")

    def test_refuse_foreign_skill_and_symlinked_targets_and_parents(self):
        outside = self.home / "outside"
        outside.mkdir()
        sentinel = outside / "keep"
        sentinel.write_text("foreign")
        for client in api.ROOTS:
            skill = Path(api.preview(client, "skill")["target"])
            skill.parent.mkdir(parents=True)
            skill.write_text("---\nname: foreign\n---\n")
            for operation in (api.apply, api.remove):
                with self.assertRaises(ValueError):
                    operation(client, "skill", confirmed=True)
            skill.unlink()
            for kind, target in (("skill", skill), ("mcp", self.home / api.CONFIGS[client])):
                target.symlink_to(sentinel)
                for operation in (api.apply, api.remove):
                    with self.subTest(client=client, kind=kind), self.assertRaises((ValueError, OSError)):
                        operation(client, kind, self.project, confirmed=True)
                target.unlink()
            skill.parent.rmdir()
            skill.parent.symlink_to(outside, target_is_directory=True)
            with self.assertRaises((OSError, ValueError)):
                api.apply(client, "skill", confirmed=True)
            skill.parent.unlink()
        self.assertEqual(list(outside.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_text(), "foreign")

    def test_mcp_merge_update_remove(self):
        for client, relative in api.CONFIGS.items():
            with self.subTest(client=client):
                path = self.home / relative
                foreign = ('# keep me\nmodel = "demo"\n[mcp_servers.other]\ncommand = "other"\n'
                           if client == "codex" else
                           '{ "ui": {"mcpServers":{}}, "weight": 1.234567890123456789, '
                           '"mcpServers":{"other": {"command": "other"}}}\n')
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(foreign)
                parse = tomllib.loads if client == "codex" else json.loads
                key = "mcp_servers" if client == "codex" else "mcpServers"
                plan = api.preview(client, "mcp", project_path=self.project)
                self.assertEqual(plan["action"], "install")
                self.assertEqual(plan["target"], str(path))
                self.assertEqual(path.read_text(), foreign)
                api.apply(client, "mcp", self.project, confirmed=True)
                installed = parse(path.read_text())[key]["oksoko"]
                self.assertEqual(installed["args"][-4:], ["--project", str(self.project), "mcp-serve", "--read-only"])
                self.assertTrue(Path(installed["command"]).is_absolute())
                self.assertEqual(api.preview(client, "mcp", project_path=self.project)["action"], "unchanged")
                second = self.home / "second"
                self.assertFalse(api.status(second)["clients"][client]["mcp"]["current"])
                self.assertEqual(api.apply(client, "mcp", second, confirmed=True)["action"], "update")
                self.assertIn(str(second), parse(path.read_text())[key]["oksoko"]["args"])
                api.remove(client, "mcp", confirmed=True)
                self.assertEqual(parse(path.read_text()), parse(foreign))
                self.assertIn('# keep me' if client == "codex" else '1.234567890123456789', path.read_text())
                self.assertEqual(api.remove(client, "mcp", confirmed=True)["action"], "unchanged")

    def test_single_project_update_preserves_stronger_and_foreign_connections(self):
        config = self.home / ".claude.json"
        for args in (["mcp-serve", "--multi-project", "--read-only"],
                     ["mcp-serve", "--allow-write"], ["mcp-serve", "--external-worker=fixture"], ["other"]):
            content = json.dumps({"mcpServers": {"oksoko": {"command": "fixture", "args": args}}})
            config.write_text(content)
            with self.assertRaises(ValueError):
                api.apply("claude", "mcp", self.project, confirmed=True)
            self.assertEqual(config.read_text(), content)

    def test_changed_preview_and_failed_replace_preserve_original(self):
        path = self.home / ".claude.json"
        plan = api.preview("claude", "mcp", project_path=self.project)
        path.write_text('{"user_setting":true}')
        with self.assertRaisesRegex(ValueError, "since preview"):
            api.apply("claude", "mcp", self.project, confirmed=True, revision=plan["revision"])
        with patch.object(os, "replace", side_effect=PermissionError), self.assertRaises(PermissionError):
            api.apply("claude", "mcp", self.project, confirmed=True)
        self.assertEqual(path.read_text(), '{"user_setting":true}')
        self.assertEqual(list(self.home.iterdir()), [path])

    def test_codex_multiline_values_and_child_tables(self):
        path = self.home / api.CONFIGS["codex"]
        path.parent.mkdir()
        foreign = '[ui]\nnote = """\n[mcp_servers.oksoko]\n"""\n'
        path.write_text(foreign + '[mcp_servers."oksoko"]\ncommand="old"\n'
                        '[mcp_servers.oksoko.env]\nSETTING="foo"\n[[plugins]]\nname="keep"\n')
        api.remove("codex", "mcp", confirmed=True)
        self.assertEqual(path.read_text(), foreign + '[[plugins]]\nname="keep"\n')

    def test_mcp_refuses_malformed_and_unsafe_config(self):
        for client, relative in api.CONFIGS.items():
            path = self.home / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            invalid = ['[bad', 'mcp_servers = []'] if client == "codex" else [
                '', '{', '[]', '{"mcpServers":[]}', '{"x":1,"x":2}', '{"float":NaN}']
            for content in invalid:
                path.write_text(content)
                for operation in (api.apply, api.remove):
                    with self.assertRaises(ValueError):
                        operation(client, "mcp", self.project, confirmed=True)
                self.assertEqual(path.read_text(), content)
        path = self.home / ".codex"
        path.rename(self.home / "real")
        path.symlink_to(self.home / "real", target_is_directory=True)
        with self.assertRaises((OSError, ValueError)):
            api.preview("codex", "mcp", project_path=self.project)


class PanelIntegrationTests(fixture.LocalStateCase):
    request = fixture.TestPanelControlAPI.request
    assert_session_cookie = fixture.TestPanelControlAPI.assert_session_cookie

    def setUp(self):
        super().setUp()
        self.server = self.run_server(PanelServer, remote_origin=fixture.REMOTE)

    def test_setup_job_requires_safe_project_and_selected_account(self):
        import time
        from oksoko.billing import BillingEvidence
        from oksoko.onboarding import Verification

        project = self.engine.init_project(self.home, allowed_providers=["fixture", "second"])
        profile = self.engine.registry.get_profile("fixture")
        digest = self.server.onboarding._profile_digest(profile)
        profile_only_evidence = BillingEvidence(
            mode="unknown", provenance="agy /usage and /credits",
            account_evidence="c" * 64, profile_only=True,
        )
        verified_evidence = BillingEvidence(
            mode="subscription", provenance="verified test account",
            account="a" * 64, account_evidence="b" * 64,
        )
        registration = self.engine.registration_binding("fixture")
        account_binding = verified_evidence.verified_account_binding(profile)
        self.assertIsNotNone(account_binding)
        body = {"project_id": project.project_id, "prompt": "First task", "scope": "read_only",
                "provider": "fixture", "first_task": True,
                "first_registration": registration, "first_account_binding": account_binding}
        with patch.object(self.engine, "run_managed_task") as run:
            self.request("POST", "/api/jobs", 409, data=body)
            self.request("POST", "/api/jobs", 400, data={**body, "first_task": "true"})
            self.engine.store.update_project_settings(project.project_id, auto_failover=False)
            self.server.onboarding._verified = {
                "fixture": Verification(
                    checked_at=time.monotonic(), profile_digest=digest, reason=None,
                    evidence=profile_only_evidence, authenticated=True, installed=True,
                )
            }
            self.request("POST", "/api/jobs", 409, data={
                **body, "first_account_binding": profile_only_evidence.binding(profile),
            })
            self.server.onboarding._verified = {
                "fixture": Verification(
                    checked_at=time.monotonic(), profile_digest=digest, reason=None,
                    evidence=verified_evidence, authenticated=True, installed=True,
                )
            }
            self.request("POST", "/api/jobs", 409, data={**body, "scope": "workspace_write"})
            self.request("POST", "/api/jobs", 409, data={k: v for k, v in body.items() if k != "provider"})
            self.request("POST", "/api/jobs", 409, data={k: v for k, v in body.items() if k != "first_registration"})
            self.request("POST", "/api/jobs", 409, data={k: v for k, v in body.items() if k != "first_account_binding"})
            run.assert_not_called()
            self.request("POST", "/api/jobs", 202, data=body)
            self.wait_for(lambda: run.called)
            self.assertEqual(run.call_args.kwargs["director_provider"], "fixture")
            self.assertEqual(run.call_args.kwargs["first_registration"], registration)
            self.assertEqual(run.call_args.kwargs["first_account_binding"], account_binding)

    def test_alias_in_same_client_blocks_rollback(self):
        body = {"profile": "claude", "mode": "multi_project_workflows"}
        plan, _ = self.request("POST", BASE + "client-preview", data=body)
        result, _ = self.request("POST", BASE + "client-apply",
                                 data={**body, "revision": plan["revision"], "confirmed": True})
        config = self.home / ".claude.json"
        doc = json.loads(config.read_text())
        doc["mcpServers"]["another"] = doc["mcpServers"]["oksoko"]
        config.write_text(json.dumps(doc))
        self.request("POST", BASE + "rollback-preview", 409, data={"backup_id": result["backup_id"]})
        self.assertTrue((self.engine.paths.config_dir / "external-owner.key").is_file())
        for args in (
            ["mcp-serve", "--multi-project", "--external-workflows", "--external-o", "external-owner.key"],
            ["mcp-serve", "--multi-project", "--external-workflows", "--external-owner=external-owner.key"],
        ):
            doc["mcpServers"]["another"] = {"command": "/opt/oksoko", "args": args}
            config.write_text(json.dumps(doc))
            self.request("POST", BASE + "rollback-preview", 409, data={"backup_id": result["backup_id"]})
            self.assertTrue((self.engine.paths.config_dir / "external-owner.key").is_file())

    def test_authority_and_confirmation(self):
        session, headers = self.request("POST", "/api/auth/session", data={})
        cookie = {"Cookie": self.assert_session_cookie(headers, secure=False)}
        authorized = {**cookie, "X-Oksoko-CSRF": session["csrf_token"]}
        self.request("GET", BASE + "status", 401, bearer=False)
        self.request("GET", BASE + "status", 403, headers={"Origin": fixture.REMOTE})
        for operation in ("preview", "apply", "remove"):
            data = {"client": "claude", "kind": "skill", "action": "remove" if operation == "remove" else "install"}
            path = BASE + operation
            self.request("POST", path, 401, data=data, bearer=False)
            self.request("POST", path, 403, data=data, bearer=False, headers=cookie)
            self.request("POST", path, 403, data=data, headers={"Origin": fixture.REMOTE})
            with patch.object(self.engine, "require_control_context", side_effect=PolicyViolationError("Worker")):
                self.request("POST", path, 403, data=data)
            if operation != "preview":
                for extra in ({}, {"confirmed": 1}, {"confirmed": False}):
                    self.request("POST", path, 400, data={**data, **extra})
                data["confirmed"] = True
                with patch.object(self.engine.store, "_read_only", True):
                    self.request("POST", path, 403, data=data)
            self.request("POST", path, data=data, bearer=False, headers=authorized)
        self.assertFalse((self.home / ".claude/skills/oksoko").exists())

    def test_registered_project_selection(self):
        project_dir = self.root / "project"
        project_dir.mkdir()
        project = self.engine.init_project(project_dir, allowed_providers=["fixture"])
        data = {"kind": "mcp", "client": "agy", "action": "install"}
        self.request("POST", BASE + "preview", 400, data=data)
        self.request("POST", BASE + "preview", 400, data={**data, "project_path": str(project_dir)})
        data["project_id"] = project.project_id
        status = BASE + "status?project_id=" + project.project_id
        with patch.object(self.engine.store, "_read_only", True):
            self.request("GET", status)
            plan, _ = self.request("POST", BASE + "preview", data=data)
        self.assertIn(str(project_dir), plan["diff"]["after"]["args"])
        self.assertFalse(Path(plan["target"]).exists())
        self.request("POST", BASE + "apply", data={**data, "confirmed": True})
        result, _ = self.request("GET", status)
        self.assertTrue(result["clients"]["agy"]["mcp"]["current"])
        self.request("POST", BASE + "remove", 400, data={**data, "confirmed": True})
        self.request("POST", BASE + "remove", data={**data, "action": "remove", "confirmed": True})

    def test_settings_and_translation_parity(self):
        js = ROOT / "src/oksoko/ui/static/js"
        view = (js / "views/settings.js").read_text()
        translations = (js / "i18n.js").read_text()
        self.assertNotIn("innerHTML", view)
        for token in ("integrations", "showDialog", "plan.target", "plan.diff", "confirmed: true",
                      "Claude Code", "Codex", "Antigravity", "project_id"):
            self.assertIn(token, view)
        keys = set(re.findall(r'"(int_\w+|integration\w+)"', view))
        keys.update(("integrations", "int_install", "int_remove", "int_unchanged"))
        for key in keys:
            self.assertRegex(translations, rf'(?m)^  {key}: \["[^"]+", "[^"]+"\]')
        self.assertNotRegex(translations, r'\b(?:oksoko --|mcp-serve|curl -|npm install)')

    def test_profile_preview_apply_and_restore_without_projects(self):
        data = {"profile": "claude", "mode": "multi_project_workflows"}
        config = self.home / ".claude.json"
        config.write_text('{"other":"private-fixture"}')
        self.request("GET", BASE + "clients", 403, headers={"Origin": fixture.REMOTE})
        with patch.object(self.engine, "require_control_context", side_effect=PolicyViolationError("Worker")):
            self.request("POST", BASE + "client-preview", 403, data=data)
        status, _ = self.request("GET", BASE + "clients")
        self.assertTrue(status["queue_running"])
        plan, _ = self.request("POST", BASE + "client-preview", data=data)
        self.assertNotIn("private-fixture", json.dumps(plan))
        self.assertFalse(plan["applied"])
        body = {**data, "revision": plan["revision"], "confirmed": True}
        self.request("POST", BASE + "client-apply", 400, data={**body, "confirmed": False})
        config.write_text('{"other":"changed"}')
        self.request("POST", BASE + "client-apply", 409, data=body)
        plan, _ = self.request("POST", BASE + "client-preview", data=data)
        result, _ = self.request("POST", BASE + "client-apply", data={**body, "revision": plan["revision"]})
        self.assertTrue(result["applied"])
        self.assertEqual(json.loads(config.read_text())["other"], "changed")
        self.request("POST", BASE + "client-preview", 409, data={**data, "mode": "multi_project_readonly"})
        backup = {"backup_id": result["backup_id"]}
        owner_key = self.engine.paths.config_dir / "external-owner.key"
        key_bytes = owner_key.read_bytes()
        key_stat = owner_key.lstat()
        undo, _ = self.request("POST", BASE + "rollback-preview", data=backup)
        self.assertFalse(undo["rolled_back"])
        self.assertEqual(undo["retained_keys"], [str(owner_key)])
        self.assertIn("retain", [c["action"] for c in undo["changes"] if c["kind"] == "owner_key"])
        self.request("POST", BASE + "rollback", 409, data={**backup, "revision": "stale", "confirmed": True})
        rolled, _ = self.request("POST", BASE + "rollback", data={**backup, "revision": undo["revision"], "confirmed": True})
        self.assertTrue(rolled["rolled_back"])
        self.assertEqual(rolled["retained_keys"], [str(owner_key)])
        self.assertEqual(config.read_text(), '{"other":"changed"}')
        self.assertTrue(owner_key.is_file())
        self.assertEqual(owner_key.read_bytes(), key_bytes)
        self.assertTrue(os.path.samestat(key_stat, owner_key.lstat()))

    def test_client_profile_rejects_foreign_files_and_arbitrary_targets(self):
        body = {"profile": "claude", "mode": "skill_only"}
        self.request("POST", BASE + "client-preview", 400, data={**body, "home": "/tmp"})
        target = self.home / ".claude/skills/oksoko/SKILL.md"
        target.parent.mkdir(parents=True)
        target.write_text("---\nname: unrelated\n---")
        self.request("POST", BASE + "client-preview", 409, data=body)
        self.assertIn("unrelated", target.read_text())

    def test_offline_local_checks_distinguish_access_and_client_session(self):
        body = {"profile": "claude", "mode": "skill_only"}
        cli, _ = self.request("POST", BASE + "client-check", data=body)
        self.assertTrue(cli["cli"])
        self.assertIsNone(cli["mcp"])
        self.assertFalse(cli["client_session_verified"])
        for mode in ("multi_project_readonly", "multi_project_workflows"):
            body["mode"] = mode
            plan, _ = self.request("POST", BASE + "client-preview", data=body)
            self.request("POST", BASE + "client-apply", data={**body, "revision": plan["revision"], "confirmed": True})
            check, _ = self.request("POST", BASE + "client-check", data=body)
            self.assertTrue(check["mcp"], check)
            self.assertTrue(check["tools"], check)
            self.assertFalse(check["client_session_verified"])
        (self.home / ".claude.json").write_text('{"mcpServers":{"oksoko":{"command":"untrusted"}}}')
        with patch("oksoko.panel_client_checks.subprocess", TimeoutExpired=subprocess.TimeoutExpired) as probe:
            check, _ = self.request("POST", BASE + "client-check", data=body)
            self.assertFalse(check["mcp"])
            self.assertFalse(probe.run.called, "Unexpected client probe")

    def test_rollback_preserves_later_profile_owner_key(self):
        for name in ("claude", "codex"):
            body = {"profile": name, "mode": "multi_project_workflows"}
            plan, _ = self.request("POST", BASE + "client-preview", data=body)
            result, _ = self.request("POST", BASE + "client-apply", data={**body, "revision": plan["revision"], "confirmed": True})
            if name == "claude":
                backup = result["backup_id"]
        self.request("POST", BASE + "rollback-preview", 409, data={"backup_id": backup})
        self.assertTrue((self.engine.paths.config_dir / "external-owner.key").is_file())

    def test_custom_workflow_owner_is_preserved_and_reviewed(self):
        from oksoko import client_integrations as clients

        key = self.home / "custom.key"
        key.write_text("a" * 64)
        key.chmod(0o600)
        config = self.home / ".claude.json"
        entry = clients._entry(self.engine.paths, clients.WORKFLOWS, None, key)
        config.write_text(json.dumps({"mcpServers": {"oksoko": entry}}))
        original = config.read_bytes()
        body = {"profile": "claude", "mode": clients.WORKFLOWS}
        plan, _ = self.request("POST", BASE + "client-preview", data=body)
        self.assertEqual([c["kind"] for c in plan["changes"]], ["skill"])
        confirm = {**body, "confirmed": True, "revision": plan["revision"]}
        other = self.home / "alternate.key"
        other.write_bytes(key.read_bytes())
        other.chmod(0o600)
        alternate = clients._entry(self.engine.paths, clients.WORKFLOWS, None, other)
        config.write_text(json.dumps({"mcpServers": {"oksoko": alternate}}))
        self.request("POST", BASE + "client-apply", 409, data=confirm)
        config.write_bytes(original)
        if os.name != "nt":
            key.chmod(0o644)
            self.request("POST", BASE + "client-apply", 409, data=confirm)
            key.chmod(0o600)
        key.write_text("b" * 64)
        self.request("POST", BASE + "client-apply", 409, data=confirm)
        key.unlink()
        self.request("POST", BASE + "client-apply", 409, data=confirm)
        self.request("POST", BASE + "client-preview", 409, data=body)
        key.write_text("a" * 64)
        key.chmod(0o600)
        result, _ = self.request("POST", BASE + "client-apply", data=confirm)
        self.assertTrue(result["applied"])
        self.assertEqual(config.read_bytes(), original)
        check, _ = self.request("POST", BASE + "client-check", data=body)
        self.assertTrue(check["tools"])
        backup = {"backup_id": result["backup_id"]}
        undo, _ = self.request("POST", BASE + "rollback-preview", data=backup)
        self.request("POST", BASE + "rollback", data={**backup, "confirmed": True, "revision": undo["revision"]})
        self.assertEqual(config.read_bytes(), original)
        self.assertEqual(key.read_text(), "a" * 64)
        self.assertFalse((self.engine.paths.config_dir / "external-owner.key").exists())

    def test_unfamiliar_workflow_connections_are_protected(self):
        from oksoko import client_integrations as clients

        key = self.home / "custom.key"
        key.write_text("a" * 64)
        key.chmod(0o600)
        config = self.home / ".claude.json"
        entry = clients._entry(self.engine.paths, clients.WORKFLOWS, None, key)
        body = {"profile": "claude", "mode": clients.WORKFLOWS}
        for patch_entry in ({"command": "unknown"}, {"env": {"OKSOKO_HOME": "/different"}},
                            {"args": entry["args"][:-2]}, {"args": entry["args"] + entry["args"][-2:]},
                            {"args": entry["args"] + ["--read-only"]}, {"args": entry["args"][:-1] + ["relative"]}):
            with self.subTest(fields=list(patch_entry)):
                config.write_text(json.dumps({"mcpServers": {"oksoko": {**entry, **patch_entry}}}))
                self.request("POST", BASE + "client-preview", 409, data=body)

    def test_shared_missing_owner_cannot_be_recreated_by_another_profile(self):
        body = {"profile": "claude", "mode": "multi_project_workflows"}
        plan, _ = self.request("POST", BASE + "client-preview", data=body)
        self.request("POST", BASE + "client-apply", data={**body, "confirmed": True, "revision": plan["revision"]})
        key = self.engine.paths.config_dir / "external-owner.key"
        key.unlink()
        for profile in ("claude", "codex"):
            self.request("POST", BASE + "client-preview", 409, data={**body, "profile": profile})
        self.assertFalse(key.exists())

    def test_workflow_owner_review_includes_rollback(self):
        from oksoko import client_integrations as clients

        key = self.home / "custom.key"
        key.write_text("a" * 64)
        key.chmod(0o600)
        config = self.home / ".claude.json"
        entry = clients._entry(self.engine.paths, clients.WORKFLOWS, None, key)
        entry["args"][-2:] = ["--external-owner-key-file=" + str(key)]
        config.write_text(json.dumps({"mcpServers": {"oksoko": entry}}))
        original = config.read_bytes()
        body = {"profile": "claude", "mode": clients.WORKFLOWS}
        plan, _ = self.request("POST", BASE + "client-preview", data=body)
        result, _ = self.request("POST", BASE + "client-apply",
                                 data={**body, "confirmed": True, "revision": plan["revision"]})
        self.assertEqual(json.loads(config.read_text())["mcpServers"]["oksoko"]["args"][-1], str(key))
        backup = {"backup_id": result["backup_id"]}
        undo, _ = self.request("POST", BASE + "rollback-preview", data=backup)
        confirm = {**backup, "confirmed": True, "revision": undo["revision"]}
        key.write_text("b" * 64)
        self.request("POST", BASE + "rollback", 409, data=confirm)
        key.write_text("a" * 64)
        self.request("POST", BASE + "rollback", data=confirm)
        self.assertEqual(config.read_bytes(), original)
        self.assertEqual(key.read_text(), "a" * 64)
