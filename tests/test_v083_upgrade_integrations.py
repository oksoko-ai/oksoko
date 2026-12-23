"""Offline compatibility checks for installed releases and client profiles."""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from oksoko import cli, client_integrations as clients, interactive_update, update_install
from oksoko.config import resolve_paths
from tests.installer_fixture import installer_path
from tests.test_v066_panel_ui import BROWSER, STATIC


ROOT = Path(__file__).resolve().parents[1]
AUDIT = "oksoko integrate --audit"
MARKER = "private-fixture-setting"


class UpgradeIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "user home"
        self.home.mkdir(mode=0o700)
        self.paths = resolve_paths(self.root / "state")
        self.wrapper = self.home / ".local/bin/oksoko"
        self.skill = self.root / "SKILL.md"
        self.skill.write_bytes(b"release skill\n")
        self.options = dict(home=self.home, skill_source=self.skill, oksoko_bin=str(self.wrapper))

    def snapshot(self, root):
        return {p: (p.lstat().st_mode, p.lstat().st_mtime_ns,
                    p.readlink() if p.is_symlink() else p.read_bytes() if p.is_file() else None)
                for p in root.rglob("*")}

    def test_registered_symlink_blocks_the_whole_plan_without_backups(self):
        profile = self.home / "agy-2"
        self.paths.config_dir.mkdir(parents=True)
        self.paths.config_file.write_text(json.dumps({"auth_profiles": {
            "agy-2": {"provider": "agy", "config_root": str(profile)},
        }}))
        skills = profile / ".gemini/config/skills"
        skills.parent.mkdir(parents=True)
        external = self.root / "shared"
        (external / "oksoko").mkdir(parents=True)
        (external / "oksoko/SKILL.md").write_text(MARKER)
        try:
            skills.symlink_to(external, target_is_directory=True)
        except OSError as exc:
            self.skipTest(str(exc))

        before = self.snapshot(self.root)
        report = clients.audit_client_integrations(self.paths, **self.options)
        row = next(p for p in report["profiles"] if p["profile_id"] == "agy-2")
        self.assertEqual(row["skills"][0]["status"], "blocked")
        summary = clients.summarize_upgrade_integrations(self.paths, **self.options)
        self.assertEqual(summary["blocked_count"], 1)
        self.assertEqual(summary["profile_count"], 4)
        self.assertEqual(summary["summary"]["skills"]["blocked"], 1)
        self.assertNotIn(str(self.root), json.dumps(summary))
        plan = clients.plan_integration_updates(self.paths, **self.options)
        self.assertTrue(plan["blocked"])
        self.assertEqual([(c["path"], c["kind"]) for c in plan["changes"] if c["action"] == "blocked"],
                         [(str(skills / "oksoko/SKILL.md"), "skill")])
        with patch.object(clients, "_backup") as backup, patch.object(clients.integrations, "_save") as save:
            self.assertEqual(clients.apply_integration_updates(self.paths, confirm=True, **self.options), plan)
            backup.assert_not_called()
            save.assert_not_called()
        self.assertFalse(plan["applied"])
        self.assertIsNone(plan["backup_id"])
        self.assertNotIn(MARKER, json.dumps([report, plan, summary]))
        self.assertEqual(self.snapshot(self.root), before)

    def test_refused_mcp_and_owner_key_reads_are_masked_and_block_apply(self):
        key = self.root / "key"
        mcp = self.home / ".claude.json"
        original = clients.integrations._load

        def load(path):
            if path == mcp:
                raise NotADirectoryError(MARKER)
            if path == key:
                raise ValueError(MARKER)
            return original(path)

        before = self.snapshot(self.root)
        with patch.object(clients.integrations, "_load", side_effect=load):
            result = clients.apply_integration_updates(self.paths, **self.options, profiles=["claude"],
                                                       owner_key_file=key, confirm=True)
        self.assertTrue(result["blocked"])
        self.assertEqual({c["kind"] for c in result["changes"] if c["action"] == "blocked"},
                         {"owner_key", "mcp"})
        self.assertNotIn(MARKER, json.dumps(result))
        self.assertEqual(self.snapshot(self.root), before)

    def test_owner_key_swapped_to_symlink_after_read_blocks_apply(self):
        key = self.root / "key"
        target = self.root / "other-key"
        key_text = "a" * 64 + "\n"
        for path in (key, target):
            path.write_text(key_text, encoding="utf-8")
            path.chmod(0o600)
        replacement = self.root / "key-link"
        try:
            replacement.symlink_to(target)
        except OSError as exc:
            self.skipTest(str(exc))
        original_load = clients.integrations._load

        def load(path):
            contents = original_load(path)
            if path == key:
                replacement.replace(key)
            return contents

        with (patch.object(clients.integrations, "_load", side_effect=load),
              patch.object(clients, "_backup") as backup,
              patch.object(clients.integrations, "_save") as save):
            result = clients.apply_integration_updates(self.paths, **self.options, profiles=["claude"],
                                                       owner_key_file=key, confirm=True)
            backup.assert_not_called()
            save.assert_not_called()
        self.assertTrue(result["blocked"])
        self.assertFalse(result["applied"])
        self.assertEqual([(c["path"], c["kind"]) for c in result["changes"] if c["action"] == "blocked"],
                         [(str(key), "owner_key")])
        self.assertTrue(key.is_symlink())
        self.assertEqual(key.resolve(strict=True), target.resolve(strict=True))
        self.assertEqual(target.read_text(encoding="utf-8"), key_text)

    def test_summary_only_returns_counts_and_never_mutates_clients(self):
        key = self.root / "private-owner.key"
        clients.apply_integration_updates(self.paths, **self.options, owner_key_file=key, confirm=True)
        before = self.snapshot(self.root)
        current = clients.summarize_upgrade_integrations(self.paths, **self.options)
        self.assertEqual(current, {
            "status": "current", "profile_count": 3, "needs_attention_count": 0, "blocked_count": 0,
            "summary": {"skills": {"current": 4}, "mcp": {"current": 3}}, "recommended_command": AUDIT,
        })
        self.assertEqual(self.snapshot(self.root), before)

        (self.home / ".claude/skills/oksoko/SKILL.md").write_text(MARKER)
        (self.home / ".claude.json").write_text(MARKER)
        before = self.snapshot(self.root)
        summary = clients.summarize_upgrade_integrations(self.paths, **self.options)
        self.assertEqual(summary["status"], "needs_attention")
        self.assertEqual(summary["needs_attention_count"], 1)
        self.assertEqual(summary["summary"], {"skills": {"current": 3, "outdated": 1},
                                             "mcp": {"current": 2, "corrupt": 1}})
        with patch.object(clients, "audit_client_integrations", side_effect=RuntimeError(str(key) + MARKER)):
            unavailable = clients.summarize_upgrade_integrations(self.paths, **self.options)
        self.assertEqual(unavailable, {
            "status": "unavailable", "profile_count": 0, "needs_attention_count": 0, "blocked_count": 0,
            "summary": {"skills": {}, "mcp": {}}, "recommended_command": AUDIT,
        })
        self.assertEqual(self.snapshot(self.root), before)
        for private in (str(self.root), key.name, key.read_text().strip(), MARKER):
            self.assertNotIn(private, json.dumps([current, summary, unavailable]))

    @unittest.skipUnless(os.name == "posix", "POSIX wrapper activation")
    def test_install_audits_the_activated_skill_and_survives_diagnostic_failure(self):
        clients.apply_integration_updates(self.paths, **self.options, mode=clients.READONLY, confirm=True)
        (self.home / ".local").mkdir(mode=0o700)
        self.wrapper.parent.mkdir(mode=0o700)
        python = Path(sys.executable).resolve()
        self.wrapper.write_bytes(update_install._wrapper_contents(python, ROOT / "src"))
        self.wrapper.chmod(0o755)

        def stage(git, repo, version):
            package = repo / "src/oksoko"
            skill = package / "assets/skills/oksoko/SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_bytes(self.skill.read_bytes())
            (repo / "pyproject.toml").write_text(f'[project]\nname = "oksoko"\nversion = "{version}"\n')
            (package / "__init__.py").write_text(f'__version__ = "{version}"\n')
            (package / "cli.py").touch()
            return "a" * 40

        def installation():
            return update_install._Installation(self.home, self.wrapper, python, ROOT / "src",
                                                self.wrapper.read_bytes(), self.wrapper.stat())

        self.enterContext(patch.object(update_install, "_installation", side_effect=installation))
        self.enterContext(patch.object(update_install, "_find_git", return_value="fixture-git"))
        self.enterContext(patch.object(update_install, "_stage_source", side_effect=stage))
        self.enterContext(patch.object(update_install, "resolve_release"))
        self.enterContext(patch.object(update_install, "resolve_paths", return_value=self.paths))
        with patch.object(clients, "summarize_upgrade_integrations",
                          wraps=clients.summarize_upgrade_integrations) as audit:
            result = update_install._install_release("999.0.0")
        source = Path(result["rollback_path"]).parent / "source/src"
        self.assertEqual(self.wrapper.read_bytes(), update_install._wrapper_contents(python, source))
        self.assertEqual(audit.call_args.kwargs["skill_source"], source / "oksoko/assets/skills/oksoko/SKILL.md")
        self.assertEqual(result["client_integrations"]["status"], "current")
        with patch.object(clients, "summarize_upgrade_integrations", side_effect=RuntimeError(MARKER)):
            result = update_install._install_release("999.0.1")
        self.assertEqual(result["status"], "applied")
        self.assertEqual(result["client_integrations"]["status"], "unavailable")
        self.assertNotIn(MARKER, json.dumps(result))

    def test_cli_human_json_and_interactive_job_show_one_notice(self):
        result = dict(status="applied", version="999.0.0", wrapper_path="wrapper", rollback_path="backup",
                      commit="a" * 40, client_integrations=clients.summarize_upgrade_integrations(
                          self.paths, **self.options))
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)}, clear=True))
        self.enterContext(patch.object(cli, "resolve_paths", return_value=self.paths))
        self.enterContext(patch("oksoko.updates.apply_update", return_value=result))
        args = ["update", "apply", "999.0.0", "--confirm"]
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(args), 0)
        self.assertEqual(output.getvalue().count(AUDIT), 1)
        self.assertIn("oksoko integrate --apply", output.getvalue())
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main([*args, "--json"]), 0)
        self.assertEqual(json.loads(output.getvalue()), result)

        with patch.object(clients, "summarize_upgrade_integrations") as audit:
            self.assertEqual(self.interactive(lambda: cli.main(["run", "fixture"])).count(AUDIT), 1)
            audit.assert_not_called()
            audit.return_value = result["client_integrations"]
            self.assertEqual(self.interactive(lambda: interactive_update.offer_job_update(
                self.paths, ["run", "fixture"], lambda version: 0)).count(AUDIT), 1)
            audit.assert_called_once_with(self.paths)
            audit.side_effect = RuntimeError(MARKER)
            self.assertNotIn(MARKER, self.interactive(lambda: interactive_update.offer_job_update(
                self.paths, ["run", "fixture"], lambda version: 0)))
        for summary in ({}, {"needs_attention_count": 0}):
            result["client_integrations"] = summary
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(args), 0)
            self.assertNotIn(AUDIT, output.getvalue())

    def interactive(self, submit):
        available = {"status": "available", "latest_version": "999.0.0", "apply_supported": True}
        with (patch.object(interactive_update, "get_update_status", return_value=available),
              patch.object(interactive_update, "get_platform", return_value=None),
              patch("builtins.input", return_value="y"), patch("sys.stdin.isatty", return_value=True),
              redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr,
              patch.object(stderr, "isatty", return_value=True), patch("os.execv") as execute):
            self.assertEqual(submit(), 0)
            execute.assert_called_once()
        return stdout.getvalue() + stderr.getvalue()

    @unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "shell installer")
    def test_installer_hint_is_read_only_and_audit_failure_is_nonfatal(self):
        env = {"PATH": installer_path(self.root), "HOME": str(self.home),
               "OKSOKO_HOME": str(self.paths.config_dir.parent)}

        def install():
            result = subprocess.run(["bash", str(ROOT / "scripts/install.sh")], cwd=self.home,
                                    env=env, capture_output=True, text=True, timeout=30, check=True)
            self.assertNotIn(MARKER, result.stdout + result.stderr)
            return result.stdout

        def client_files():
            return {p: item for p, item in self.snapshot(self.home).items() if ".local" not in p.parts}

        config = self.home / ".claude.json"
        config.write_text(json.dumps({"unrelated": MARKER}))
        self.assertIn(AUDIT, install())
        self.assertEqual(config.read_text(), json.dumps({"unrelated": MARKER}))
        self.assertFalse((self.home / ".codex").exists())
        self.assertFalse((self.paths.data_dir / "integration-backups").exists())
        clients.apply_integration_updates(self.paths, mode=clients.READONLY, home=self.home,
                                          oksoko_bin=str(self.wrapper), confirm=True)
        before = client_files()
        self.assertNotIn(AUDIT, install())
        self.paths.config_file.write_text(MARKER)
        self.assertNotIn(AUDIT, install())
        self.assertEqual(self.paths.config_file.read_text(), MARKER)
        self.assertEqual(client_files(), before)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required to execute the panel modules")
    def test_settings_displays_only_the_count_and_fixed_audit_command(self):
        shutil.copytree(STATIC / "js", self.root / "js")
        (self.root / "package.json").write_text('{"type":"module"}')
        scenario = r"""
const {mountSettings} = await import("./js/views/settings.js");
const {applyPreferences} = await import("./js/i18n.js");
location.hash = "#/settings?tab=devices";
const version = "999.0.0";
for (const count of [1, 17, 0, undefined, "private-fixture-setting"]) {
  applyPreferences({lang: count === 1 ? "en" : "tr"});
  globalThis.fetch = async (path, options) => {
    if (path === "/api/update") return json({status: "available", latest_version: version, apply_supported: true});
    assert.equal(path, "/api/update/apply");
    assert.deepEqual(JSON.parse(options.body), {version, confirm: true});
    return json({version, client_integrations: {needs_attention_count: count, recommended_command: "private-fixture-setting"}});
  };
  stage.replaceChildren();
  mountSettings(context);
  await flush();
  click(stage, t("applyUpdate"));
  click(dialogs, t("applyUpdate"));
  await flush();
  assert.ok(stage.textContent.includes(t("updateApplied", {version})));
  assert.equal(stage.textContent.includes("oksoko integrate --audit"), count === 1 || count === 17);
  if (count === 1) assert.ok(stage.textContent.includes("1 client profile(s) with"));
  assert.equal(stage.textContent.includes("17"), count === 17);
  assert.ok(!stage.textContent.includes("private-fixture-setting"));
}
"""
        result = subprocess.run(["node", "--input-type=module"], input=BROWSER + scenario,
                                cwd=self.root, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required to execute the panel modules")
    def test_settings_shows_pre_update_integration_notice_for_current_and_manual_updates(self):
        shutil.copytree(STATIC / "js", self.root / "js")
        (self.root / "package.json").write_text('{"type":"module"}')
        scenario = r"""
const {mountSettings} = await import("./js/views/settings.js");
const {applyPreferences} = await import("./js/i18n.js");
location.hash = "#/settings?tab=devices";
for (const result of [
  {status: "available", latest_version: "999.0.0", apply_supported: false,
   client_integrations: {needs_attention_count: 2, blocked_count: 3}},
  {status: "current", latest_version: "1.0.0", apply_supported: true,
   client_integrations: {needs_attention_count: 1, blocked_count: 1}},
  {status: "current", latest_version: "1.0.0", apply_supported: false,
   client_integrations: {needs_attention_count: 0, blocked_count: 3}},
]) {
  applyPreferences({lang: "en"});
  globalThis.fetch = async () => json(result);
  stage.replaceChildren();
  mountSettings(context);
  await flush();
  const content = stage.textContent;
  if (result.client_integrations.needs_attention_count > 0) {
    assert.ok(content.includes("Review Skill/MCP settings"));
    assert.ok(content.includes("oksoko integrate --audit"));
    assert.ok(content.includes("blocked file(s) need review before applying."));
  } else {
    assert.ok(!content.includes("oksoko integrate --audit"));
    assert.ok(!content.includes("blocked file(s) need review before applying."));
  }
}
""";
        result = subprocess.run(["node", "--input-type=module"], input=BROWSER + scenario,
                                cwd=self.root, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_update_api_includes_read_only_counts_only_integration_summary(self):
        from types import SimpleNamespace
        from tests.test_v04_panel_i18n_modes import PanelI18nModesTests

        fixture = PanelI18nModesTests("test_update_status_is_authenticated_and_read_only")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        client_file = self.home / ".claude.json"
        client_file.write_text(MARKER)
        before = client_file.read_bytes()
        status = {
            "status": "available", "current_version": "0.8.3", "latest_version": "0.8.4",
            "release_url": "https://github.com/oksoko-ai/oksoko/releases/tag/v0.8.4", "apply_supported": False,
        }
        with (patch.object(Path, "home", return_value=self.home),
              patch.dict(sys.modules, {"oksoko.updates": SimpleNamespace(get_update_status=lambda _paths: status)})):
            code, payload, _ = fixture.request("GET", "/api/update")
        self.assertEqual(code, 200)
        result = payload["client_integrations"]
        encoded = json.dumps(payload)
        self.assertNotIn(str(self.home), encoded)
        self.assertNotIn(str(fixture.engine.paths.state_dir), encoded)
        self.assertNotIn(str(fixture.engine.paths.config_dir), encoded)
        self.assertNotIn(MARKER, encoded)
        self.assertEqual(client_file.read_bytes(), before)
        self.assertEqual(set(result), {"status", "profile_count", "needs_attention_count", "blocked_count",
                                       "summary", "recommended_command"})
        self.assertEqual(result["status"], "needs_attention")
        self.assertEqual(result["summary"]["mcp"].get("corrupt"), 1)
