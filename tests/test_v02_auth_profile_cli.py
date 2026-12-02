"""Offline CLI and engine tests for v0.2 WP2a named auth profile management."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main as cli_main
from oksoko.config import GlobalConfig, resolve_paths, set_auth_profile
from oksoko.core import OksokoEngine, PolicyViolationError


class AuthProfileCliTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.base = Path(temp).resolve()
        self.home = self.base / "home"
        self.home.mkdir()
        self.root = self.home / ".codex-2"
        self.root.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home),
            "OKSOKO_HOME": str(self.base / "oksoko"),
        }, clear=True))
        discovery = self.enterContext(patch.object(
            AdapterRegistry, "safe_discover", side_effect=AssertionError("Unexpected provider discovery"),
        ))
        self.addCleanup(discovery.assert_not_called)

    def run_cli(self, *args: str) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = cli_main(["--json", *args])
        return status, stdout.getvalue(), stderr.getvalue()

    def cli_ok(self, *args: str) -> Any:
        status, stdout, stderr = self.run_cli(*args)
        self.assertEqual(status, 0, stderr)
        return json.loads(stdout)

    def cli_refuses(self, message: str, *args: str) -> None:
        status, stdout, stderr = self.run_cli(*args)
        self.assertEqual(status, 1, stderr)
        self.assertEqual(stdout, "")
        self.assertIn(message, stderr)

    def load_config(self) -> GlobalConfig:
        raw = json.loads(resolve_paths().config_file.read_text(encoding="utf-8"))
        return GlobalConfig.from_dict(raw)

    def test_add_list_remove_round_trip_and_audit_events(self) -> None:
        link = self.home / "profile-link"
        link.symlink_to(self.root, target_is_directory=True)
        spec = {"provider": "codex", "config_root": str(self.root), "label": "Second account"}
        profile = {"name": "codex-2", **spec}

        self.assertEqual(self.cli_ok(
            "agents", "profile-add", "codex-2", "--provider", "codex",
            "--config-root", str(link), "--label", "Second account", "--confirm",
        ), profile)
        self.assertEqual(self.load_config().auth_profiles, {"codex-2": spec})
        self.assertEqual(self.cli_ok("agents", "profile-list"), {
            "auth_profiles": [{**profile, "root_status": "ok"}],
        })

        self.assertEqual(self.cli_ok("agents", "profile-remove", "codex-2", "--confirm"), {
            "name": "codex-2", "removed": True,
        })
        self.assertEqual(self.cli_ok("agents", "profile-list"), {"auth_profiles": []})
        self.assertEqual(self.load_config().auth_profiles, {})
        self.assertTrue(self.root.is_dir())
        removed, added = OksokoEngine().store.list_events()
        self.assertEqual((added["event_type"], added["actor"], added["payload"]),
                         ("auth_profile.added", "oksoko.user", profile))
        self.assertEqual((removed["event_type"], removed["actor"], removed["payload"]),
                         ("auth_profile.removed", "oksoko.user", {"name": "codex-2"}))

    def test_add_and_remove_require_confirm(self) -> None:
        args = ("agents", "profile-add", "codex-2", "--provider", "codex", "--config-root", str(self.root))
        self.cli_refuses("requires --confirm", *args)
        self.assertEqual(self.cli_ok("agents", "profile-list"), {"auth_profiles": []})
        self.cli_ok(*args, "--confirm")
        self.cli_refuses("requires --confirm", "agents", "profile-remove", "codex-2")
        self.assertIn("codex-2", self.load_config().auth_profiles)
        self.assertEqual(len(OksokoEngine().store.list_events()), 1)

    def test_duplicate_name_refuses_to_replace_existing_profile(self) -> None:
        args = ("agents", "profile-add", "codex-2", "--provider", "codex", "--confirm", "--config-root")
        self.cli_ok(*args, str(self.root))
        other = self.home / "distinct"
        other.mkdir(mode=0o700)
        self.cli_refuses("already exists", *args, str(other))
        self.assertEqual(self.load_config().auth_profiles["codex-2"]["config_root"], str(self.root))
        self.assertEqual(len(OksokoEngine().store.list_events(event_type="auth_profile.added")), 1)

    def test_refuses_root_inside_registered_project(self) -> None:
        project = self.base / "registered"
        root = project / "profile"
        root.mkdir(mode=0o700, parents=True)
        self.cli_ok("--project", str(project), "init")
        self.cli_refuses(
            "overlaps a registered project", "agents", "profile-add", "codex-2",
            "--provider", "codex", "--config-root", str(root), "--confirm",
        )

    def test_refuses_provider_default_root(self) -> None:
        default = self.home / ".codex"
        default.mkdir(mode=0o700)
        self.cli_refuses(
            "overlaps the default codex root", "agents", "profile-add", "codex-2",
            "--provider", "codex", "--config-root", str(default), "--confirm",
        )

    def test_adds_antigravity_profile_with_home_root(self) -> None:
        root = self.home / "agy-2"
        root.mkdir(mode=0o700)
        profile = {"name": "agy-2", "provider": "agy", "config_root": str(root), "label": "Second Google"}
        self.assertEqual(self.cli_ok(
            "agents", "profile-add", "agy-2", "--provider", "agy", "--config-root", str(root),
            "--label", "Second Google", "--confirm",
        ), profile)
        self.assertEqual(self.cli_ok("agents", "profile-list"), {"auth_profiles": [{**profile, "root_status": "ok"}]})
        default = self.home / ".gemini"
        default.mkdir(mode=0o700)
        self.cli_refuses(
            "overlaps the default agy root", "agents", "profile-add", "agy-3",
            "--provider", "agy", "--config-root", str(default), "--confirm",
        )
        self.cli_refuses(
            "must start with its provider name 'agy'", "agents", "profile-add", "codex-3",
            "--provider", "agy", "--config-root", str(self.root), "--confirm",
        )

    def test_refuses_roots_overlapping_other_profiles(self) -> None:
        self.cli_ok(
            "agents", "profile-add", "codex-2", "--provider", "codex", "--config-root", str(self.root), "--confirm",
        )
        nested = self.root / "nested"
        nested.mkdir(mode=0o700)
        self.cli_refuses(
            "have overlapping config roots", "agents", "profile-add", "claude-2",
            "--provider", "claude", "--config-root", str(nested), "--confirm",
        )

    def test_lists_deleted_root_with_validation_message(self) -> None:
        profile = self.cli_ok(
            "agents", "profile-add", "codex-2", "--provider", "codex", "--config-root", str(self.root), "--confirm",
        )
        self.root.rmdir()
        self.assertEqual(self.cli_ok("agents", "profile-list"), {
            "auth_profiles": [{**profile, "root_status": "Auth profile 'codex-2' config_root does not exist"}],
        })
        self.cli_ok("agents", "profile-remove", "codex-2", "--confirm")

    def test_remove_unknown_profile_raises_key_error(self) -> None:
        with self.assertRaisesRegex(KeyError, "Unknown auth profile"):
            OksokoEngine().remove_auth_profile("codex-missing", confirm=True)

    def test_rejects_confirmation_flags_for_unrelated_actions(self) -> None:
        for action in ("list", "doctor", "profile-list"):
            for flag in ("--confirm", "--revoke"):
                with self.subTest(action=action, flag=flag):
                    self.cli_refuses(f"{flag} requires", "agents", action, flag)
        self.cli_refuses("--revoke requires", "agents", "profile-remove", "codex-2", "--revoke")

    def test_engine_requires_control_context_for_all_profile_operations(self) -> None:
        engine = OksokoEngine()
        with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "worker"}):
            with self.assertRaisesRegex(PolicyViolationError, "Managed workers"):
                engine.list_auth_profiles()
            with self.assertRaisesRegex(PolicyViolationError, "Managed workers"):
                engine.add_auth_profile("codex-2", provider="codex", config_root=self.root, confirm=False)
            with self.assertRaisesRegex(PolicyViolationError, "Managed workers"):
                engine.remove_auth_profile("codex-2", confirm=False)

    def test_set_auth_profile_validates_before_replacing_config(self) -> None:
        paths = resolve_paths()
        spec = {"provider": "codex", "config_root": str(self.root)}
        set_auth_profile(paths, "codex-2", spec)
        with self.assertRaisesRegex(ValueError, "needs an absolute config_root"):
            set_auth_profile(paths, "codex-2", {**spec, "config_root": "relative"})
        self.assertEqual(self.load_config().auth_profiles, {"codex-2": {**spec, "label": ""}})
        set_auth_profile(paths, "codex-2", {**spec, "label": "Updated"})
        self.assertEqual(self.load_config().auth_profiles["codex-2"]["label"], "Updated")
        set_auth_profile(paths, "codex-2", None)
        self.assertEqual(self.load_config().auth_profiles, {})


if __name__ == "__main__":
    unittest.main()
