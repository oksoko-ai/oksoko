"""Offline round trips for user-level workflow registrations."""

import os
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from oksoko import client_integrations as clients
from oksoko.adapters.context import NativeContext, ProviderContextError, _verify_oksoko_mcp_entry
from oksoko.config import resolve_paths
from oksoko.mcp_server import render_integration_dry_run
from oksoko.platform import MacOSPlatformAdapter


ROOT = "OKSOKO_WEB_PROJECT_ROOT"


class WorkflowRootTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.projects = self.home / "work folders"
        self.projects.mkdir()
        self.config = self.home / ".codex/config.toml"
        self.config.parent.mkdir()
        self.binary = self.home / "codex"
        self.binary.write_text("#!/bin/sh\nexit 1\n")
        self.binary.chmod(0o755)
        self.flags = ["--external-workflows", "--external-owner-key-file", str(self.home / "owner.key")]
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "OKSOKO_HOME": str(self.home / "state-home"), ROOT: str(self.projects),
        }, clear=True))

    def render(self):
        output = render_integration_dry_run(multi_project=True, external_args=self.flags)
        config = output["codex_cli (~/.codex/config.toml)"]
        self.config.write_text(config, encoding="utf-8")
        entry = tomllib.loads(config)["mcp_servers"]["oksoko"]
        self.assertEqual(entry["env"][ROOT], str(self.projects))
        self.assertEqual(output["antigravity_cli (mcp_config.json)"]["mcpServers"]["oksoko"], entry)
        return entry

    def test_rendered_workflow_passes_native_capture(self):
        self.render()
        env = {k: v for k, v in os.environ.items() if k != ROOT}
        context = NativeContext.capture("codex", self.projects, str(self.binary), env)
        self.assertNotIn(ROOT, context.env)

    def verify(self, entry, **overrides):
        paths = resolve_paths()
        options = dict(launch_env=dict(os.environ), cwd=self.projects, project_root=self.projects,
                       expected_state_roots=(paths.config_dir, paths.data_dir, paths.state_dir),
                       anchor_root=None, allow_user_external_mcp=True)
        _verify_oksoko_mcp_entry(entry, **{**options, **overrides})

    def test_client_cannot_supply_its_own_authority_or_change_installation(self):
        entry = self.render()
        for changes in ({ROOT: str(self.home)}, {ROOT: ""}, {ROOT: "relative"}, {ROOT: None},
                        {ROOT: str(self.projects) + "/."}, {"OTHER": str(self.home)},
                        {"OKSOKO_HOME": str(self.home / "other")}):
            with self.subTest(changes=changes), self.assertRaises(ProviderContextError):
                self.verify(dict(entry, env={**entry["env"], **changes}))
        launch = dict(os.environ)
        del os.environ[ROOT]
        with self.assertRaisesRegex(ProviderContextError, ROOT):
            self.verify(entry, launch_env=launch)

    def test_invalid_operator_directory_fails_closed(self):
        entry = self.render()
        for raw in ("", "relative", str(self.home / "missing"), str(self.binary), self.home.anchor):
            with self.subTest(raw=raw), patch.dict(os.environ, {ROOT: raw}):
                with self.assertRaisesRegex(ValueError, ROOT):
                    render_integration_dry_run(multi_project=True, external_args=self.flags)
                with self.assertRaisesRegex(ProviderContextError, ROOT):
                    self.verify(dict(entry, env={**entry["env"], ROOT: raw}))

    @unittest.skipIf(os.name == "nt", "Creating directory symlinks may require privileges")
    def test_link_in_operator_path_is_not_a_trusted_directory(self):
        entry = self.render()
        alias = self.home / "alias"
        alias.symlink_to(self.home, target_is_directory=True)
        for path in (alias, alias / self.projects.name):
            with patch.dict(os.environ, {ROOT: str(path)}), self.assertRaisesRegex(ProviderContextError, ROOT):
                self.verify(dict(entry, env={**entry["env"], ROOT: str(path)}))

    def test_only_authorized_user_workflows_can_pin_a_root(self):
        entry = self.render()
        for options in ({"project_scoped": True}, {"anchor_root": self.projects},
                        {"allow_user_external_mcp": False}):
            with self.subTest(options=options), self.assertRaises(ProviderContextError):
                self.verify(entry, **options)
        with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "worker"}), self.assertRaises(ProviderContextError):
            self.verify(entry)
        for multi in (True, False):
            output = render_integration_dry_run(project_path=str(self.projects), multi_project=multi)
            readonly = output["antigravity_cli (mcp_config.json)"]["mcpServers"]["oksoko"]
            self.assertNotIn(ROOT, readonly["env"])
            self.verify(readonly, allow_user_external_mcp=multi)
            with self.assertRaises(ProviderContextError):
                self.verify(dict(readonly, env=entry["env"]))
        with self.assertRaises(ProviderContextError):
            self.verify(dict(entry, args=entry["args"][:-2]))

    @unittest.skipIf(os.name == "nt", "POSIX installation pins")
    def test_linux_xdg_and_macos_fingerprint(self):
        from oksoko.platform import LinuxPlatformAdapter

        del os.environ["OKSOKO_HOME"]
        os.environ.update({key: str(self.home / key) for key in clients._XDG_ROOTS})
        for platform in (LinuxPlatformAdapter(), MacOSPlatformAdapter()):
            with self.subTest(platform=platform.os_family), patch("oksoko.platform._DEFAULT_PLATFORM", platform):
                entry = self.render()
                self.verify(entry)
                self.assertEqual(entry["env"], {**clients._environment(resolve_paths()), ROOT: str(self.projects)})
                if platform.os_family == "macos":
                    altered = {**entry["env"], clients.MCP_ROOTS_ENV: "0" * 64}
                    with self.assertRaises(ProviderContextError):
                        self.verify(dict(entry, env=altered))

    def test_client_update_audit_and_rollback_preserve_other_server(self):
        original = '[mcp_servers.personal]\ncommand = "local"\n'
        self.config.write_text(original, encoding="utf-8")
        paths = resolve_paths()
        options = dict(profiles=["codex"], mode=clients.WORKFLOWS, confirm=True)
        with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "worker"}), self.assertRaisesRegex(ValueError, "Managed"):
            clients.apply_integration_updates(paths, **options)
        self.assertEqual(self.config.read_text(), original)
        with patch("oksoko.client_integrations.shutil.which", return_value=None):
            result = clients.apply_integration_updates(paths, **options)
            servers = tomllib.loads(self.config.read_text())["mcp_servers"]
            self.assertEqual(servers["personal"], {"command": "local"})
            self.verify(servers["oksoko"])
            self.assertEqual(servers["oksoko"]["env"][ROOT], str(self.projects))
            profile = next(p for p in clients.discover_client_profiles(paths) if p.profile_id == "codex")
            self.assertEqual(clients._audit_mcp(paths, profile, None)["status"], "current")
            with patch.dict(os.environ, {ROOT: str(self.home)}):
                self.assertEqual(clients._audit_mcp(paths, profile, None)["status"], "incompatible")
                self.assertTrue(clients.apply_integration_updates(paths, **options)["blocked"])
            clients.rollback_integration_updates(paths, result["backup_id"], confirm=True)
        self.assertEqual(self.config.read_text(), original)

    def test_migrate_and_restore_previous_unpinned_workflow(self):
        paths = resolve_paths()
        options = dict(profiles=["codex"], mode=clients.WORKFLOWS, confirm=True)
        with patch("oksoko.client_integrations.shutil.which", return_value=None):
            del os.environ[ROOT]
            clients.apply_integration_updates(paths, **options)
            original = self.config.read_bytes()
            os.environ[ROOT] = str(self.projects)
            result = clients.apply_integration_updates(paths, **options)
            self.assertIn(ROOT, self.config.read_text())
            clients.rollback_integration_updates(paths, result["backup_id"], confirm=True)
            self.assertEqual(self.config.read_bytes(), original)
