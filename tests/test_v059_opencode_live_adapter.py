"""Offline tests for stock OpenCode model admission and scoped execution."""

import os
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from oksoko.adapters import OpenCodeAdapter, RunRequest
from oksoko.adapters.opencode import OpenCodeRunCapabilities
from oksoko.models import CapabilitySupport, ErrorKind, PermissionScope
from oksoko.runner import ProcessResult


FREE = "opencode/subq-savant-1.4-free"
OTHER = "opencode/deepseek-v4.1-flash-free"
PAID = "opencode/paid"
PROBE = "oksoko.adapters.opencode.run_probe_cmd"


class OpenCodeLiveAdapterTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root), "PATH": str(self.root)}, clear=True))
        self.binary = self.root / ".opencode/bin" / ("opencode.exe" if os.name == "nt" else "opencode")
        self.binary.parent.mkdir(parents=True)
        self.binary.touch(mode=0o700)
        # The fixture models a 1.x CLI whose `run --help` lists --pure (v0.7.6 isolation preflight).
        self.enterContext(patch("oksoko.adapters.opencode.probe_run_capabilities",
                                return_value=OpenCodeRunCapabilities("compatible", "1.19.6")))
        self.tree = self.root / "worktree"
        self.tree.mkdir()
        self.request = RunRequest(prompt="Review", working_dir=self.tree, isolated_worktree=self.tree)
        self.adapter = OpenCodeAdapter()
        self.runner = Mock()
        self.runner.run.side_effect = self.run_cli

    @staticmethod
    def run_cli(argv, *, launch_check, **kwargs):
        launch_check()
        return ProcessResult(0, '{"result":"ok"}', "", False, False, 0, 1)

    @unittest.skipIf(os.name == "nt", "POSIX executable fixture")
    def test_home_install_and_real_probe_in_neutral_directory(self):
        self.binary.write_text(
            '#!/bin/sh\n[ "$#" = 1 ] && [ "$1" = models ] && [ "$PWD" != "$HOME/worktree" ] '
            '&& [ -z "$UNRELATED_SECRET" ] || exit 1\n'
            f"echo {FREE}\necho {PAID}\necho {FREE}\necho {OTHER}\n"
            "echo 'other/model-free'\necho 'opencode/bad/nested-free'\necho 'error: opencode/noise-free'\n"
        )
        with patch.dict(os.environ, {"UNRELATED_SECRET": "private"}):
            self.assertEqual(self.adapter.discover_free_models(), (OTHER, FREE))
            discovery = self.adapter.discover_for(self.tree)
        self.assertEqual(discovery.binary_path, str(self.binary))
        self.assertTrue(discovery.healthy)
        self.assertEqual(discovery.billing.mode, "free")

    def test_scopes_pin_listed_model_with_one_catalog_probe(self):
        for scope in PermissionScope:
            with self.subTest(scope=scope), patch(PROBE, return_value=(0, FREE + "\n" + OTHER, "")) as probe:
                write = scope == PermissionScope.WORKSPACE_WRITE
                request = replace(self.request, permission_scope=scope, model=FREE if write else None)
                result = self.adapter.execute(request, self.runner)
                self.assertTrue(result.ok, result.error_message)
                self.assertEqual(probe.call_count, 1)
                self.assertEqual(self.runner.run.call_args.args[0], [
                    str(self.binary), "run", *([] if write else ["--agent", "plan"]),
                    "--pure", "--format", "json", "--model", FREE if write else OTHER, "--", "Review",
                ])

    def test_unavailable_and_unlisted_models_fail_closed(self):
        for probe_result, model in [
            ((0, PAID, ""), None), ((1, FREE, ""), None),
            ((0, FREE, ""), PAID), ((0, FREE, ""), OTHER),
        ]:
            with self.subTest(probe=probe_result, model=model), patch(PROBE, return_value=probe_result):
                for scope in PermissionScope:
                    result = self.adapter.execute(replace(self.request, permission_scope=scope, model=model), self.runner)
                    self.assertFalse(result.ok)
        self.runner.run.assert_not_called()

    def test_fresh_attempt_rediscovers_a_withdrawn_model(self):
        request = replace(self.request, model=FREE)
        with patch(PROBE, side_effect=[(0, FREE, ""), (0, OTHER, "")]):
            self.assertTrue(self.adapter.execute(request, self.runner).ok)
            result = self.adapter.execute(request, self.runner)
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, ErrorKind.PAID_API)
        self.runner.run.assert_called_once()

    def test_paid_environment_or_override_blocks_execution(self):
        with patch(PROBE) as probe:
            with patch.dict(os.environ, {"OPENROUTER_API_KEY": "blocked"}):
                self.assertEqual(self.adapter.discover_free_models(), ())
                result = self.adapter.execute(self.request, self.runner)
                self.assertEqual(result.error_kind, ErrorKind.PAID_API)
            request = replace(self.request, env_overrides={"OPENCODE_API_KEY": "blocked"})
            self.assertEqual(self.adapter.execute(request, self.runner).error_kind, ErrorKind.PAID_API)
        probe.assert_not_called()
        self.runner.run.assert_not_called()

    def test_write_requires_isolated_worktree(self):
        with patch(PROBE, return_value=(0, FREE, "")):
            for tree in (None, self.root / "another"):
                request = replace(self.request, isolated_worktree=tree, permission_scope=PermissionScope.WORKSPACE_WRITE)
                self.assertFalse(self.adapter.execute(request, self.runner).ok)
        self.runner.run.assert_not_called()
        for capability in ("worker_capable", "file_editing", "workspace_isolation"):
            self.assertEqual(getattr(self.adapter.capabilities(), capability), CapabilitySupport.SUPPORTED)
        self.assertIn("workspace_write", self.adapter.manifest().declared_permissions)
