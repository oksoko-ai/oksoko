"""Git subprocesses ignore inherited repository and configuration state."""

import ast
import os
import unittest
from pathlib import Path
from unittest.mock import patch

import test_rc5_stabilization as fixtures
from oksoko.git_utils import _git_env, inspect_git, restore_deliverable


class GitEnvironmentTests(unittest.TestCase):
    setUp = fixtures.RC5StabilizationTests.setUp
    git = fixtures.RC5StabilizationTests.git
    worktree = fixtures.RC5StabilizationTests.worktree
    capture = fixtures.RC5StabilizationTests.capture

    def test_git_env_strips_inherited_git_variables(self):
        incoming = {"GIT_DIR": "ambient", "GIT_INDEX_FILE": "ambient", "GIT_PAGER": "ambient",
                    "GIT_CONFIG_COUNT": "9", "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1", "LANG": "C"}
        with patch.dict(os.environ, incoming):
            clean = _git_env({"GIT_INDEX_FILE": "/fixture/private-index"})
        self.assertEqual({k: v for k, v in clean.items() if k.startswith("GIT_")},
                         {"GIT_INDEX_FILE": "/fixture/private-index", "GIT_TERMINAL_PROMPT": "0",
                          "GIT_OPTIONAL_LOCKS": "0"})
        self.assertEqual(clean["LANG"], "C")

    def test_staged_changes_and_foreign_git_dir_survive_capture_and_restore(self):
        source = self.repo / "operator"
        source.write_text("staged bytes")
        self.git(self.repo, "add", "operator")
        own_index = self.repo / ".git/index"
        index_bytes = own_index.read_bytes()
        other = self.root / "another"
        other.mkdir()
        self.git(other, "init", "-q")
        self.git(other, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-q", "--allow-empty", "-m", "unrelated")
        original_head = inspect_git(self.repo).head_sha
        other_head = inspect_git(other).head_sha
        with patch.dict(os.environ, {
            "GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other),
            "GIT_INDEX_FILE": str(own_index), "GIT_EXEC_PATH": str(self.root / "missing"),
            "GIT_OBJECT_DIRECTORY": str(other / ".git/objects"),
        }):
            handle = self.worktree()
            self.assertEqual(handle.base_ref, original_head)
            (handle.worktree_path / "result.txt").write_text("worker fixture")
            bundle = self.capture(handle)
            applied = restore_deliverable(bundle.deliverable_dir, self.repo)
        self.assertEqual(applied, ["result.txt"])
        self.assertEqual(own_index.read_bytes(), index_bytes)
        self.assertEqual(inspect_git(other).head_sha, other_head)
        self.assertEqual(source.read_text(), "staged bytes")

    def test_poisoned_git_config_env_runs_no_hooks(self):
        script = self.root / "monitor"
        marker = self.root / "hook-was-called"
        script.write_text(f'#!/bin/sh\nprintf called >"{marker}"\n')
        script.chmod(0o700)
        before = inspect_git(self.repo)
        with patch.dict(os.environ, {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.fsmonitor",
                                     "GIT_CONFIG_VALUE_0": str(script)}):
            after = inspect_git(self.repo)
        self.assertEqual(before, after)
        self.assertFalse(marker.exists())

    def test_read_only_git_disables_fsmonitor(self):
        script = self.root / "configured-monitor"
        marker = self.root / "monitor-was-called"
        script.write_text(f'#!/bin/sh\nprintf called >"{marker}"\n')
        script.chmod(0o700)
        self.git(self.repo, "config", "core.fsmonitor", str(script))
        self.assertTrue(inspect_git(self.repo).is_git_repo)
        self.assertFalse(marker.exists())

    def test_no_direct_git_spawn_outside_git_utils(self):
        source = Path(__file__).resolve().parents[1] / "src/oksoko"
        for path in source.rglob("*.py"):
            if path.name == "git_utils.py":
                continue
            for call in (node for node in ast.walk(ast.parse(path.read_text())) if isinstance(node, ast.Call)):
                if call.args and isinstance(call.args[0], ast.List) and call.args[0].elts:
                    command = call.args[0].elts[0]
                    self.assertFalse(isinstance(command, ast.Constant) and command.value == "git", path)
