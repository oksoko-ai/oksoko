"""FIELD-V073-02: a changed or unset HOME must not move Oksoko state or quota resolution."""

import json
import os
import shlex
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from oksoko import config, mcp_server
from oksoko.adapters.context import ProviderContextError, _verify_oksoko_mcp_entry
from oksoko.platform import LinuxPlatformAdapter, MacOSPlatformAdapter, configured_xdg_path
from oksoko.update_install import _wrapper_contents

SRC = Path(__file__).resolve().parents[1] / "src"
INSTALLER = Path(__file__).resolve().parents[1] / "scripts/install.sh"
PYTHON = Path(sys.executable).resolve(strict=True)
CLEAN = {"PATH": "/usr/bin:/bin"}
RELATIVE_XDG = {"XDG_CONFIG_HOME": "rel-config", "XDG_DATA_HOME": "rel-data", "XDG_STATE_HOME": "rel-state"}


class WrapperHomeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = self.root / "owner"
        self.fake = self.root / "fake"
        (self.home / ".local/bin").mkdir(parents=True)
        self.fake.mkdir()
        self.wrapper = self.home / ".local/bin/oksoko"
        self.wrapper.write_bytes(_wrapper_contents(PYTHON, SRC))
        self.wrapper.chmod(0o755)

    def paths(self, env):
        result = subprocess.run([str(self.wrapper), "paths", "--json"], env={**CLEAN, **env},
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout), result.stderr

    def state_roots(self, payload):
        return {Path(item["path"]) for item in payload["paths"]}

    def test_changed_home_restores_owner_state_and_warns(self):
        payload, err = self.paths({"HOME": str(self.fake)})
        self.assertTrue(all(root.is_relative_to(self.home) for root in self.state_roots(payload)), payload)
        self.assertIn("HOME differs", err)
        self.assertIn(str(self.home), err)
        self.assertEqual(err.count("warning"), 1)
        self.assertFalse(any(self.fake.iterdir()))

    def test_unset_home_restores_owner_state_and_warns(self):
        payload, err = self.paths({})
        self.assertTrue(all(root.is_relative_to(self.home) for root in self.state_roots(payload)))
        self.assertIn("HOME is unset", err)

    def test_relative_xdg_values_restore_owner_home(self):
        payload, err = self.paths({"HOME": str(self.fake), **RELATIVE_XDG})
        self.assertTrue(all(root.is_relative_to(self.home) for root in self.state_roots(payload)), payload)
        self.assertIn("HOME differs", err)
        self.assertNotIn(str(self.fake), json.dumps(payload))

    def test_matching_home_is_silent(self):
        payload, err = self.paths({"HOME": str(self.home)})
        self.assertTrue(all(root.is_relative_to(self.home) for root in self.state_roots(payload)))
        self.assertEqual(err, "")

    def test_explicit_oksoko_home_is_honored_without_warning(self):
        explicit = self.root / "explicit"
        payload, err = self.paths({"HOME": str(self.fake), "OKSOKO_HOME": str(explicit)})
        self.assertTrue(all(root.is_relative_to(explicit) for root in self.state_roots(payload)))
        self.assertEqual(err, "")

    def test_explicit_xdg_state_is_honored_without_warning(self):
        state = self.root / "xdg-state"
        payload, err = self.paths({"HOME": str(self.fake), "XDG_STATE_HOME": str(state)})
        roots = self.state_roots(payload)
        self.assertIn(state / "oksoko", roots)
        self.assertEqual(err, "")

    def test_wrapper_outside_local_bin_does_not_restore(self):
        other = self.root / "elsewhere/oksoko"
        other.parent.mkdir()
        other.write_bytes(self.wrapper.read_bytes())
        other.chmod(0o755)
        result = subprocess.run([str(other), "paths", "--json"], env={**CLEAN, "HOME": str(self.fake)},
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertTrue(all(Path(i["path"]).is_relative_to(self.fake) for i in json.loads(result.stdout)["paths"]))

    def test_install_script_wrapper_matches_update_install_contents(self):
        home = self.root / "installed"
        home.mkdir()
        env = {"HOME": str(home), "TMPDIR": str(self.root),
               "PATH": os.pathsep.join((str(PYTHON.parent), "/usr/bin", "/bin"))}
        result = subprocess.run(["bash", str(INSTALLER)], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        installed = (home / ".local/bin/oksoko").read_bytes()
        interpreter = shlex.split(installed.decode().splitlines()[2])[4]
        self.assertEqual(installed, _wrapper_contents(Path(interpreter), SRC))
        probe = subprocess.run([str(home / ".local/bin/oksoko"), "paths", "--json"],
                               env={**CLEAN, "HOME": str(self.fake)}, capture_output=True, text=True, timeout=30)
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertIn("HOME differs", probe.stderr)
        self.assertTrue(all(Path(i["path"]).is_relative_to(home) for i in json.loads(probe.stdout)["paths"]))


class HelperTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def test_mismatch_helper_precedence(self):
        owner = self.root / "owner"
        self.assertIsNone(config.detect_home_mismatch({"HOME": str(owner)}, owner_home=owner))
        self.assertIsNone(config.detect_home_mismatch({"HOME": "/x", "OKSOKO_HOME": "/y"}, owner_home=owner))
        for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
            self.assertIsNone(config.detect_home_mismatch({"HOME": "/x", name: "/y"}, owner_home=owner))
        changed = config.detect_home_mismatch({"HOME": "/x"}, owner_home=owner)
        self.assertEqual(changed.owner_home, owner)
        self.assertIn("differs", changed.message())
        unset = config.detect_home_mismatch({}, owner_home=owner)
        self.assertIn("unset", unset.message())
        self.assertIsNone(config.detect_home_mismatch({"HOME": "/x"}))  # no recorded owner, no passwd lookup

    def test_only_absolute_xdg_values_override_home(self):
        self.assertFalse(config.explicit_path_env(RELATIVE_XDG))
        self.assertTrue(config.explicit_path_env({**RELATIVE_XDG, "XDG_DATA_HOME": str(self.root)}))
        self.assertFalse(config.explicit_path_env({**RELATIVE_XDG, "OKSOKO_HOME": "relative-oksoko"}))

    def test_passwd_fallback_is_opt_in(self):
        with mock.patch.object(config, "passwd_home", return_value=self.root):
            self.assertIsNone(config.detect_home_mismatch({"HOME": "/x"}, argv0="/nonexistent/oksoko"))
            found = config.detect_home_mismatch({"HOME": "/x"}, argv0="/nonexistent/oksoko", use_passwd=True)
        self.assertEqual((found.owner_home, found.source), (self.root, "passwd"))

    def test_resolve_paths_ignores_home_when_explicit(self):
        explicit = self.root / "explicit"
        env = {"HOME": str(self.root / "fake"), "OKSOKO_HOME": str(explicit)}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(config.resolve_paths().state_dir, explicit.resolve() / "state")
        xdg = {"HOME": str(self.root / "fake"), "XDG_CONFIG_HOME": str(self.root / "c"),
               "XDG_DATA_HOME": str(self.root / "d"), "XDG_STATE_HOME": str(self.root / "s")}
        with mock.patch.dict(os.environ, xdg, clear=True):
            paths = config.resolve_paths()
        self.assertEqual((paths.config_dir, paths.data_dir, paths.state_dir),
                         (self.root / "c/oksoko", self.root / "d/oksoko", self.root / "s/oksoko"))

    def test_resolve_dirs_explicit_xdg_precedence(self):
        home = self.root / "home"
        env = {"XDG_STATE_HOME": str(self.root / "s"), "XDG_CONFIG_HOME": "relative"}
        self.assertEqual(LinuxPlatformAdapter().resolve_dirs(home, env),
                         (home / ".config/oksoko", home / ".local/share/oksoko", self.root / "s/oksoko"))
        self.assertEqual(MacOSPlatformAdapter().resolve_dirs(home, {})[0],
                         home / "Library/Application Support/oksoko/config")
        self.assertIsNone(configured_xdg_path({"XDG_DATA_HOME": "rel"}, "XDG_DATA_HOME"))


@unittest.skipIf(os.name == "nt", "XDG pinning is POSIX-specific")
class McpEnvTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.owner = self.root / "owner"
        self.owner.mkdir()
        self.project = self.root / "project"
        self.project.mkdir()

    def render(self, env, executable="/nonexistent/oksoko"):
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(mcp_server, "get_platform", return_value=LinuxPlatformAdapter()):
            return mcp_server.render_integration_dry_run(executable, str(self.project))

    def entry(self, rendered):
        return rendered["claude_code (~/.claude.json or .mcp.json)"]["mcpServers"]["oksoko"]

    def test_standard_env_pins_owner_xdg_paths(self):
        rendered = self.render({"HOME": str(self.owner)})
        self.assertEqual(self.entry(rendered)["env"], {
            "XDG_CONFIG_HOME": str(self.owner / ".config"),
            "XDG_DATA_HOME": str(self.owner / ".local/share"),
            "XDG_STATE_HOME": str(self.owner / ".local/state"),
        })
        for key in ("XDG_STATE_HOME=" + str(self.owner / ".local/state"),):
            self.assertIn(key, rendered["antigravity_cli (command)"])
            self.assertIn("XDG_STATE_HOME", rendered["codex_cli (~/.codex/config.toml)"])
        self.assertEqual(self.entry(rendered), self.entry(rendered))

    def test_rendered_env_is_independent_of_later_home_change(self):
        rendered = self.render({"HOME": str(self.owner)})
        env = self.entry(rendered)["env"]
        # A client launching with HOME changed or unset still resolves the owner state via the pinned env.
        for launch in ({"HOME": str(self.root / "fake")}, {}):
            with mock.patch.dict(os.environ, {**launch, **env}, clear=True):
                paths = config.resolve_paths(platform_adapter=LinuxPlatformAdapter())
            self.assertEqual(paths.state_dir, self.owner / ".local/state/oksoko")
            self.assertEqual(paths.config_dir, self.owner / ".config/oksoko")

    def test_relative_xdg_values_pin_wrapper_owner_defaults(self):
        wrapper = self.owner / ".local/bin/oksoko"
        wrapper.parent.mkdir(parents=True)
        wrapper.write_bytes(_wrapper_contents(PYTHON, SRC))
        wrapper.chmod(0o755)
        other_home = str(self.root / "changed-home")
        rendered = self.render({"HOME": other_home, **RELATIVE_XDG}, str(wrapper))
        self.assertEqual(self.entry(rendered)["env"], {
            "XDG_CONFIG_HOME": str(self.owner / ".config"),
            "XDG_DATA_HOME": str(self.owner / ".local/share"),
            "XDG_STATE_HOME": str(self.owner / ".local/state"),
        })
        self.assertNotIn(other_home, json.dumps(rendered))

    def test_explicit_overrides_are_respected_and_no_secrets_leak(self):
        explicit = self.root / "explicit"
        rendered = self.render({"HOME": str(self.owner), "OKSOKO_HOME": str(explicit),
                                "OPENAI_API_KEY": "sk-secret-value"})
        self.assertEqual(self.entry(rendered)["env"], {"OKSOKO_HOME": str(explicit)})
        self.assertNotIn("sk-secret-value", json.dumps(rendered))
        custom = self.root / "custom-state"
        rendered = self.render({"HOME": str(self.owner), "XDG_STATE_HOME": str(custom),
                                "ANTHROPIC_API_KEY": "sk-secret-value"})
        env = self.entry(rendered)["env"]
        self.assertEqual(env["XDG_STATE_HOME"], str(custom))
        self.assertEqual(env["XDG_CONFIG_HOME"], str(self.owner / ".config"))
        self.assertNotIn("sk-secret-value", json.dumps(rendered))

    def test_partial_managed_entry_checks_owner_roots(self):
        wrapper = self.owner / ".local/bin/oksoko"
        wrapper.parent.mkdir(parents=True)
        wrapper.write_bytes(_wrapper_contents(PYTHON, SRC))
        wrapper.chmod(0o755)
        other = self.root / "changed"
        custom = self.root / "custom-state"
        entry = {"command": str(wrapper), "args": ["--project", str(self.project), "mcp-serve", "--read-only"],
                 "env": {"XDG_STATE_HOME": str(custom)}}
        options = dict(launch_env={"HOME": str(other)}, cwd=self.project, project_root=self.project, anchor_root=None)
        with mock.patch("oksoko.adapters.context.get_platform", return_value=LinuxPlatformAdapter()):
            _verify_oksoko_mcp_entry(entry, expected_state_roots=(
                self.owner / ".config/oksoko", self.owner / ".local/share/oksoko", custom / "oksoko"), **options)
            with self.assertRaises(ProviderContextError):
                _verify_oksoko_mcp_entry(entry, expected_state_roots=(
                    other / ".config/oksoko", other / ".local/share/oksoko", custom / "oksoko"), **options)

    def test_partial_xdg_uses_wrapper_owner_for_remaining_roots(self):
        wrapper = self.owner / ".local/bin/oksoko"
        wrapper.parent.mkdir(parents=True)
        wrapper.write_bytes(_wrapper_contents(PYTHON, SRC))
        wrapper.chmod(0o755)
        other_home = str(self.root / "changed-home")
        custom = str(self.root / "custom-state")
        for relative in ({}, RELATIVE_XDG):
            with self.subTest(relative=relative):
                rendered = self.render({"HOME": other_home, **relative, "XDG_STATE_HOME": custom}, str(wrapper))
                self.assertEqual(self.entry(rendered)["env"], {
                    "XDG_CONFIG_HOME": str(self.owner / ".config"),
                    "XDG_DATA_HOME": str(self.owner / ".local/share"),
                    "XDG_STATE_HOME": custom,
                })
                self.assertNotIn(other_home, json.dumps(rendered))
                env = {"HOME": other_home, **relative, "XDG_STATE_HOME": custom, "OKSOKO_HOME": "relative"}
                with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(sys, "argv", [str(wrapper)]):
                    paths = config.resolve_paths(platform_adapter=LinuxPlatformAdapter())
                self.assertEqual(self.entry(self.render(env, str(wrapper)))["env"], {
                    "XDG_CONFIG_HOME": str(paths.config_dir.parent),
                    "XDG_DATA_HOME": str(paths.data_dir.parent),
                    "XDG_STATE_HOME": str(paths.state_dir.parent),
                })


if __name__ == "__main__":
    unittest.main()
