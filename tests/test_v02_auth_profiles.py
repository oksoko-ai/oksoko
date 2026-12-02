"""v0.2 WP2a step 1: auth profile config and config-root validation (deterministic, no provider CLIs)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from oksoko.auth_profiles import (
    AuthProfileError,
    AuthProfileSpec,
    is_agy_provider_name,
    parse_auth_profiles,
    validate_config_root,
    validate_profile_name,
)
from oksoko.config import GlobalConfig


class ProfileNameTests(unittest.TestCase):
    def test_accepts_provider_suffix_names(self) -> None:
        for name in ("codex-2", "claude-2", "codex-work", "claude-a1-b2", "agy-2", "agy-work"):
            self.assertEqual(validate_profile_name(name), name)

    def test_rejects_reserved_and_unsafe_names(self) -> None:
        for name in ("codex", "claude", "codex@x", "Codex-2", "../x", "codex-", "codex--x", "agy", "google-2",
                     "codex-2/x", "codex-" + "a" * 25, "", None, 2):
            with self.subTest(name=name), self.assertRaises(AuthProfileError):
                validate_profile_name(name)

    def test_prefix_must_match_provider(self) -> None:
        with self.assertRaises(AuthProfileError):
            validate_profile_name("claude-2", "codex")


class ConfigParsingTests(unittest.TestCase):
    def test_defaults_keep_v01_behavior(self) -> None:
        cfg = GlobalConfig.from_dict({})
        self.assertEqual(cfg.auth_profiles, {})
        self.assertIs(cfg.cross_account_failover, False)

    def test_round_trip(self) -> None:
        raw = {
            "auth_profiles": {"codex-2": {"provider": "codex", "config_root": "/srv/c2", "label": "Account 2"}},
            "cross_account_failover": True,
        }
        cfg = GlobalConfig.from_dict(raw)
        self.assertEqual(cfg.auth_profiles["codex-2"]["config_root"], "/srv/c2")
        self.assertIs(cfg.cross_account_failover, True)
        self.assertEqual(GlobalConfig.from_dict(cfg.to_dict()), cfg)

    def test_label_defaults_to_empty(self) -> None:
        cfg = GlobalConfig.from_dict({"auth_profiles": {"claude-2": {"provider": "claude", "config_root": "/a"}}})
        self.assertEqual(cfg.auth_profiles["claude-2"]["label"], "")

    def test_rejects_invalid_profiles(self) -> None:
        bad = [
            [],
            {"codex-2": "x"},
            {"codex-2": {"provider": "agy", "config_root": "/a"}},
            {"google-2": {"provider": "google", "config_root": "/a"}},
            {"agy": {"provider": "agy", "config_root": "/a"}},
            {"codex-2": {"provider": "claude", "config_root": "/a"}},
            {"codex-2": {"provider": "codex", "config_root": "relative"}},
            {"codex-2": {"provider": "codex", "config_root": ""}},
            {"codex-2": {"provider": "codex", "config_root": "/a\x00b"}},
            {"codex-2": {"provider": "codex", "config_root": "/a", "token": "x"}},
            {"codex-2": {"provider": "codex", "config_root": "/a", "label": "two\nlines"}},
            {"codex-2": {"provider": "codex", "config_root": "/a", "label": 5}},
            {"codex-2": {"provider": "codex", "config_root": "/a"},
             "codex-3": {"provider": "codex", "config_root": "/a/"}},
        ]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(ValueError):
                GlobalConfig.from_dict({"auth_profiles": value})

    def test_cross_account_failover_must_be_bool(self) -> None:
        with self.assertRaises(ValueError):
            GlobalConfig.from_dict({"cross_account_failover": "yes"})

    def test_parse_error_is_value_error_subclass(self) -> None:
        with self.assertRaises(ValueError):
            parse_auth_profiles({"codex": {"provider": "codex", "config_root": "/a"}})


class ConfigRootValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        base = Path(os.environ.get("OKSOKO_TEST_TMP", tempfile.gettempdir()))
        self._tmp = tempfile.TemporaryDirectory(dir=base)
        self.base = Path(self._tmp.name).resolve()
        self.home = self.base / "home"
        self.project = self.base / "projects" / "demo"
        self.state = self.base / "state"
        for path in (self.home, self.project, self.state):
            path.mkdir(parents=True)
        self.root = self.home / ".codex-2"
        self.root.mkdir(mode=0o700)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def spec(self, root: Path | str, name: str = "codex-2", provider: str = "codex") -> AuthProfileSpec:
        return AuthProfileSpec(profile_id=name, provider=provider, config_root=str(root))

    def check(self, spec: AuthProfileSpec, others=()) -> Path:
        return validate_config_root(spec, home=self.home, project_roots=[self.project],
                                    state_roots=[self.state], other_profiles=others)

    def test_accepts_private_isolated_root(self) -> None:
        self.assertEqual(self.check(self.spec(self.root)), self.root)

    def test_rejects_missing_and_non_directory(self) -> None:
        with self.assertRaises(AuthProfileError):
            self.check(self.spec(self.home / "missing"))
        file_root = self.home / "file"
        file_root.write_text("x")
        with self.assertRaises(AuthProfileError):
            self.check(self.spec(file_root))

    def test_rejects_group_or_world_writable(self) -> None:
        for mode in (0o770, 0o707):
            os.chmod(self.root, mode)
            with self.subTest(mode=oct(mode)), self.assertRaises(AuthProfileError):
                self.check(self.spec(self.root))

    def test_rejects_default_root_home_project_and_state_overlap(self) -> None:
        default = self.home / ".codex"
        default.mkdir(mode=0o700)
        inside_default = default / "nested"
        inside_default.mkdir(mode=0o700)
        inside_project = self.project / ".codex-2"
        inside_project.mkdir(mode=0o700)
        inside_state = self.state / "codex"
        inside_state.mkdir(mode=0o700)
        os.chmod(self.base, 0o700)
        os.chmod(self.home, 0o700)
        for root in (default, inside_default, inside_project, inside_state, self.home, self.base):
            with self.subTest(root=root), self.assertRaises(AuthProfileError):
                self.check(self.spec(root))

    def test_symlink_into_project_is_rejected(self) -> None:
        target = self.project / "hidden"
        target.mkdir(mode=0o700)
        link = self.home / "link-root"
        link.symlink_to(target, target_is_directory=True)
        with self.assertRaises(AuthProfileError):
            self.check(self.spec(link))

    def test_claude_default_root_is_reserved(self) -> None:
        default = self.home / ".claude"
        default.mkdir(mode=0o700)
        with self.assertRaises(AuthProfileError):
            self.check(self.spec(default, "claude-2", "claude"))
        other = self.home / ".claude-2"
        other.mkdir(mode=0o700)
        self.assertEqual(self.check(self.spec(other, "claude-2", "claude")), other)

    def test_agy_root_is_a_home_and_default_gemini_root_is_reserved(self) -> None:
        default = self.home / ".gemini"
        default.mkdir(mode=0o700)
        nested = default / "antigravity-cli"
        nested.mkdir(mode=0o700)
        for root in (default, nested, self.home):
            with self.subTest(root=root), self.assertRaises(AuthProfileError):
                self.check(self.spec(root, "agy-2", "agy"))
        other = self.home / "agy-2"
        other.mkdir(mode=0o700)
        self.assertEqual(self.check(self.spec(other, "agy-2", "agy")), other)

    def test_agy_provider_names(self) -> None:
        for name in ("agy", "agy-2", "agy-work"):
            self.assertTrue(is_agy_provider_name(name), name)
        for name in ("agy-", "agy2", "agy--x", "codex-2", "agy-2/x", None):
            self.assertFalse(is_agy_provider_name(name), name)

    def test_rejects_overlapping_profiles(self) -> None:
        nested = self.root / "inner"
        nested.mkdir(mode=0o700)
        first = self.spec(self.root)
        with self.assertRaises(AuthProfileError):
            self.check(self.spec(nested, "codex-3"), others=[first])
        alias = self.home / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(AuthProfileError):
            self.check(self.spec(alias, "claude-2", "claude"), others=[first])


if __name__ == "__main__":
    unittest.main()
