"""v0.6.4: sign-in CLI resolution under minimal service PATH, and manual-update UI guidance."""

from __future__ import annotations

import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

import test_v057_auth_flow_and_api as base
from oksoko.auth_flow import AuthFlowService
from oksoko.platform import get_platform

ROOT = Path(__file__).resolve().parents[1]
SETTINGS_JS = ROOT / "src/oksoko/ui/static/js/views/settings.js"
I18N_JS = ROOT / "src/oksoko/ui/static/js/i18n.js"


class TestSignInPath(base.LocalStateCase):
    def setUp(self):
        super().setUp()
        self.bin = self.home / ".local" / "bin"
        self.bin.mkdir(parents=True)
        self.cli_path = self.bin / "claude"
        self.cli_path.write_text("#!/bin/sh\nexit 0\n")
        self.cli_path.chmod(0o755)
        self.enterContext(patch.dict(os.environ, {"PATH": "/nonexistent-service-bin"}))

    def service(self, cli):
        service = AuthFlowService(self.engine, spawner=cli)
        self.addCleanup(service.shutdown)
        return service

    @unittest.skipIf(os.name == "nt", "POSIX executable bit semantics")
    def test_resolves_binary_only_in_candidate_dir(self):
        service = self.service(base.FakeCLI("hi"))
        self.assertEqual(service._resolve_binary("claude"), str(self.cli_path))

    @unittest.skipIf(os.name == "nt", "POSIX executable bit semantics")
    def test_spawn_env_path_is_prepended_deduplicated_and_ordered(self):
        cli = base.FakeCLI("hi")
        service = self.service(cli)
        flow_id = service.start("claude", None)["flow_id"]
        try:
            (argv, options), = cli.calls
            # Fake spawners keep the production argv unchanged.
            self.assertEqual(argv, ["claude", "auth", "login"])
            parts = options["env"]["PATH"].split(os.pathsep)
            self.assertEqual(parts[0], str(self.bin))
            self.assertEqual(len(parts), len(set(parts)))
            self.assertEqual(parts[-1], "/nonexistent-service-bin")
            wanted = [str(d) for d in get_platform().candidate_bin_dirs(Path.home()) if d.is_dir()]
            self.assertEqual([p for p in parts if p in wanted], wanted)
        finally:
            service.cancel(flow_id) if hasattr(service, "cancel") else None

    @unittest.skipIf(os.name == "nt", "POSIX executable bit semantics")
    def test_real_popen_gets_resolved_argv0(self):
        service = AuthFlowService(self.engine)
        self.addCleanup(service.shutdown)
        self.assertIs(service._spawn, subprocess.Popen)
        self.assertEqual(service._resolve_binary("claude"), str(self.cli_path))


class TestUpdateUi(unittest.TestCase):
    def test_settings_and_i18n_guidance(self):
        settings = SETTINGS_JS.read_text(encoding="utf-8")
        i18n = I18N_JS.read_text(encoding="utf-8")
        self.assertIn("updateManualHint", settings)
        self.assertIn("openRelease", settings)
        self.assertIn("!result.apply_supported", settings)
        self.assertIn('startsWith("https://github.com/oksoko-ai/oksoko/releases/tag/v")', settings)
        self.assertIn('rel: "noopener noreferrer"', settings)
        self.assertIn(".filter(Boolean)", settings)
        self.assertIn("updateManualHint:", i18n)
        self.assertIn("openRelease:", i18n)
        self.assertIn('"Sürümü indir"', i18n)
        self.assertIn("LaunchAgent/systemd", i18n)


if __name__ == "__main__":
    unittest.main()
