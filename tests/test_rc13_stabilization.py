"""Offline regression checks for the RC13 audit fixes."""

import json
import os
import sqlite3
import stat
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path
from unittest.mock import DEFAULT, Mock, patch

from oksoko import __version__, git_utils
from oksoko.adapters.base import RunRequest
from oksoko.adapters.context import NativeContext, ProviderContextError, SOURCE_MCP_LAUNCHER
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.core import SubtaskSpec
from oksoko.mcp_server import render_integration_dry_run
from oksoko.models import ErrorKind, Mode, Role, TaskStatus
from oksoko.runner import ProcessResult, ProcessRunner
from oksoko.security import redact_secrets

import test_rc5_stabilization as fixtures


class RC13StabilizationTests(unittest.TestCase):
    setUp = fixtures.RC5StabilizationTests.setUp
    git = fixtures.RC5StabilizationTests.git
    engine = fixtures.RC5StabilizationTests.engine
    commit_fixture = fixtures.RC5StabilizationTests.commit_fixture
    worktree = fixtures.RC5StabilizationTests.worktree

    def test_older_git_reads_committed_attributes_without_touching_the_user_index(self):
        self.commit_fixture(**{"nested/data.txt": b"data"})
        unfiltered = self.git(self.repo, "rev-parse", "HEAD").decode().strip()
        self.commit_fixture(**{"nested/.gitattributes": b"*.txt filter=fixture\n"})
        filtered = self.git(self.repo, "rev-parse", "HEAD").decode().strip()
        self.git(self.repo, "rm", "nested/.gitattributes")
        index = self.repo / ".git" / "index"
        original_index = index.read_bytes()
        run_git = git_utils._run_git

        def older_git(args, *positional, **kwargs):
            if args[:1] == ["check-attr"] and any(arg.startswith("--source=") for arg in args):
                return subprocess.CompletedProcess(args, 129, b"", b"error: unknown option 'source'")
            return run_git(args, *positional, **kwargs)

        with patch.object(git_utils, "_run_git", side_effect=older_git):
            git_utils._assert_no_external_checkout_filters(self.repo, unfiltered)
            with self.assertRaisesRegex(git_utils.GitError, "External Git checkout filter"):
                git_utils._assert_no_external_checkout_filters(self.repo, filtered)
        self.assertEqual(index.read_bytes(), original_index)

    def test_older_git_with_localized_error_text_uses_the_private_index_check(self):
        self.commit_fixture(**{"nested/data.txt": b"data"})
        unfiltered = self.git(self.repo, "rev-parse", "HEAD").decode().strip()
        self.commit_fixture(**{"nested/.gitattributes": b"*.txt filter=fixture\n"})
        filtered = self.git(self.repo, "rev-parse", "HEAD").decode().strip()
        self.git(self.repo, "rm", "nested/.gitattributes")
        run_git = git_utils._run_git

        def localized_older_git(args, *positional, **kwargs):
            if args[:1] == ["check-attr"] and any(arg.startswith("--source=") for arg in args):
                return subprocess.CompletedProcess(args, 129, b"", "hata: bilinmeyen seçenek".encode())
            return run_git(args, *positional, **kwargs)

        with patch.object(git_utils, "_run_git", side_effect=localized_older_git):
            git_utils._assert_no_external_checkout_filters(self.repo, unfiltered)
            with self.assertRaisesRegex(git_utils.GitError, "External Git checkout filter"):
                git_utils._assert_no_external_checkout_filters(self.repo, filtered)
        self.assertEqual(git_utils._git_env()["LC_ALL"], "C")

    def test_native_context_pins_intermediate_directory_aliases(self):
        home = self.root / "provider-home"
        home.mkdir()
        target = self.root / "package"
        target.mkdir()
        binary = target / "claude"
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o700)
        alias = self.root / "package-link"
        alias.symlink_to(target.name)
        entry = self.root / "claude"
        entry.symlink_to("package-link/claude")
        context = NativeContext.capture("claude", self.repo, str(entry), {"HOME": str(home)})
        self.assertIn(alias.parent.resolve() / alias.name, context.symlinks)
        context.verify()
        alias.unlink()
        alias.symlink_to(target)
        with self.assertRaises(ProviderContextError):
            context.verify()

    def test_handover_releases_lease_after_transient_sqlite_contention(self):
        engine = self.engine(FakeAdapter("d"))
        project = engine.require_project(self.repo)
        release = engine.store.release_session
        with patch.object(engine.store, "release_session",
                          side_effect=[sqlite3.OperationalError("database is locked"), DEFAULT],
                          wraps=release) as retried:
            handover = engine.handover(self.repo, "d")
        self.assertEqual(retried.call_count, 2)
        self.assertFalse(engine.store.get_lease(project.project_id).active)
        self.assertEqual(engine.store.get_session(handover["session_id"]).status, "completed")

    def test_stale_handover_recovers_safe_tasks_and_requires_review_for_side_effects(self):
        engine = self.engine(FakeAdapter("d"), FakeAdapter("w"))
        project_id = engine.require_project(self.repo).project_id
        for use_engine in (True, False):
            with self.subTest(use_engine=use_engine):
                old = engine.store.create_director_session(project_id, "d", Mode.SOLO, pid=2147000000)
                tasks = []
                for risky in (False, True):
                    task, _ = engine.store.create_task(
                        project_id=project_id, session_id=old.session_id, director_provider="d",
                        assigned_provider="d", role=Role.DIRECTOR, mode=Mode.SOLO,
                        description="Offline fixture", working_dir=str(self.repo),
                        has_external_side_effects=risky,
                    )
                    engine.store.transition_task(task.task_id, TaskStatus.RUNNING,
                                                 expected_session_id=old.session_id,
                                                 expected_fencing_token=old.fencing_token)
                    tasks.append(task.task_id)
                if use_engine:
                    token = engine.handover(self.repo, "w")["fencing_token"]
                else:
                    new = engine.store.transfer_director_lease(project_id, old.session_id, "w", "fixture")
                    token = new.fencing_token
                    engine.store.release_session(new.session_id)
                self.assertGreater(token, old.fencing_token)
                self.assertEqual([engine.store.get_task(task_id).status for task_id in tasks],
                                 [TaskStatus.PENDING, TaskStatus.NEEDS_REVIEW])

    def test_legacy_paid_fallback_recipe_does_not_block_a_later_queue_entry(self):
        adapter = FakeAdapter("d", quota_snapshot=fixtures.quota("d", 0))
        engine = self.engine(adapter)
        project_id = engine.require_project(self.repo).project_id
        legacy = engine.run_managed_task(project_path=self.repo, prompt="Legacy queue entry").task
        normal = engine.run_managed_task(project_path=self.repo, prompt="Continue the queue").task
        self.assertEqual((legacy.status, normal.status), (TaskStatus.PAUSED_QUOTA,) * 2)
        recipe = {**legacy.execution_spec, "allow_paid_api_fallback": True}
        with engine.store.transaction() as db:
            db.execute("UPDATE tasks SET execution_spec_json = ? WHERE task_id = ?",
                       (json.dumps(recipe), legacy.task_id))
        adapter.set_quota_snapshot(fixtures.quota("d", 80))
        engine.set_quota_snapshot(fixtures.quota("d", 80))
        result, = engine.resume_project(self.repo, force=True)
        self.assertEqual((result.task.task_id, result.task.status), (normal.task_id, TaskStatus.SUCCEEDED))
        self.assertEqual(engine.store.count_attempts(legacy.task_id), 0)
        blocked, = engine.store.list_events(project_id=project_id, event_type="recovery.task_blocked")
        self.assertEqual(blocked["task_id"], legacy.task_id)

    def test_package_and_runtime_share_the_rc13_version(self):
        metadata = Path(__file__).resolve().parents[1] / "pyproject.toml"
        package_version = tomllib.loads(metadata.read_text(encoding="utf-8"))["project"]["version"]
        self.assertEqual(package_version, __version__)

    def test_successful_delivery_retries_lease_release_without_reapplying(self):
        engine = self.engine(FakeAdapter("d"))
        project = engine.require_project(self.repo)
        release = engine.store.release_session
        handle = self.worktree()
        (handle.worktree_path / "output.txt").write_text("fixture output")
        git_utils.capture_worktree_deliverable(handle, engine.paths.delivery_location(project.project_id), "fixture")
        digest = engine.inspect_deliverable(self.repo, "fixture")["manifest_sha256"]
        with (
            patch("oksoko.core.restore_deliverable", wraps=git_utils.restore_deliverable) as restore,
            patch.object(engine.store, "release_session", wraps=release,
                         side_effect=[sqlite3.OperationalError("database is locked"), DEFAULT]),
        ):
            result = engine.apply_deliverable(self.repo, "fixture", confirm=True, expected_manifest_sha256=digest)
        restore.assert_called_once()
        self.assertEqual(result["applied_files"], ["output.txt"])
        self.assertFalse(engine.store.get_lease(project.project_id).active)

    def test_cached_dispatch_race_retries_lease_release_without_reexecution(self):
        director = FakeAdapter("d", quota_snapshot=fixtures.quota("d", 80))
        engine = self.engine(director)
        project = engine.require_project(self.repo)
        request = {"project_path": self.repo, "prompt": "Record progress", "idempotency_key": "cache-race"}
        done = engine.run_managed_task(**request)
        release = engine.store.release_session
        with (
            patch.object(engine.store, "find_task_by_idempotency_key", return_value=None),
            patch.object(engine.store, "release_session", wraps=release,
                         side_effect=[sqlite3.OperationalError("database is locked"), DEFAULT]),
        ):
            result = engine.run_managed_task(**request)
        self.assertEqual(result.task.task_id, done.task.task_id)
        self.assertEqual(len(director.calls), 1)
        self.assertFalse(engine.store.get_lease(project.project_id).active)

    def test_plain_console_script_and_symlink_render_verified_readonly_mcp(self):
        home = self.root / "provider-home"
        home.mkdir()
        console = self.root / "oksoko"
        console.write_text("#!/usr/bin/env python3\nfrom oksoko.cli import main\nmain()\n")
        console.chmod(0o700)
        alias_dir = self.root / "alias"
        alias_dir.mkdir()
        alias = alias_dir / "oksoko"
        alias.symlink_to(console)
        for entry in (console, alias):
            with self.subTest(entry=entry), patch.dict(os.environ, {"HOME": str(home)}, clear=True):
                proposal = render_integration_dry_run(str(entry), str(self.repo))
                config = proposal["claude_code (~/.claude.json or .mcp.json)"]
                command = config["mcpServers"]["oksoko"]
                self.assertEqual(command["command"], sys.executable)
                self.assertEqual(command["args"][:4], ["-I", "-B", "-c", SOURCE_MCP_LAUNCHER])
                (self.repo / ".mcp.json").write_text(json.dumps(config))
                NativeContext.capture("claude", self.repo, sys.executable, {"HOME": str(home)}).verify()

    def test_resumes_legacy_director_recipes_and_worker_records(self):
        director = FakeAdapter("d", quota_snapshot=fixtures.quota("d", 0))
        worker = FakeAdapter(
            "w", script=[FakeScriptStep(returncode=1, stderr="429 quota exceeded"), FakeScriptStep()],
            quota_snapshot=fixtures.quota("w", 0),
        )
        engine = self.engine(director, worker)
        solo = engine.run_managed_task(project_path=self.repo, prompt="Basic validation").task
        director.set_quota_snapshot(fixtures.quota("d", 80))
        engine.set_quota_snapshot(fixtures.quota("d", 80))
        worker.set_quota_snapshot(fixtures.quota("w", 80))
        engine.set_quota_snapshot(fixtures.quota("w", 80))
        team = engine.run_managed_task(
            project_path=self.repo, prompt="Record progress", director_provider="d",
            subtasks=[SubtaskSpec("Review work", "w")],
        ).task
        child, = engine.store.list_child_tasks(team.task_id)
        self.assertEqual((solo.status, team.status, child.status), (TaskStatus.PAUSED_QUOTA,) * 3)
        with engine.store.transaction() as db:
            for task in (solo, team):
                old_spec = {key: value for key, value in task.execution_spec.items()
                            if key not in ("version", "working_dir")}
                db.execute("UPDATE tasks SET execution_spec_json = ? WHERE task_id = ?",
                           (json.dumps(old_spec), task.task_id))
            db.execute("UPDATE tasks SET execution_spec_json = NULL WHERE task_id = ?", (child.task_id,))
        engine.set_quota_snapshot(fixtures.quota("w", 80))
        outcomes = engine.resume_project(self.repo, force=True)
        self.assertEqual({result.task.task_id: result.task.status for result in outcomes},
                         {solo.task_id: TaskStatus.SUCCEEDED, team.task_id: TaskStatus.SUCCEEDED})
        self.assertEqual(engine.store.get_task(child.task_id).status, TaskStatus.SUCCEEDED)
        self.assertTrue(director.calls[0].prompt.endswith("Basic validation"))

    def test_redacts_basic_credentials_without_redacting_prose(self):
        text = "Implement basic validation and Basic Configuration"
        self.assertEqual(redact_secrets(text), text)
        token = "dXNlcjpwYXNz"
        self.assertEqual(redact_secrets(f"Basic {token}"), "Basic [REDACTED]")
        self.assertEqual(redact_secrets(f"Authorization: Basic {token}"), "Authorization: [REDACTED]")

    def test_deliverable_masks_the_full_diff_before_applying_the_byte_limit(self):
        handle = git_utils.create_isolated_worktree(self.repo, self.root / "trees", "summary")
        (handle.worktree_path / "example.txt").write_text(
            "Bearer fixture-placeholder-xxyyzz\n" + "continued output " * 20,
        )
        unbounded = git_utils.capture_worktree_deliverable(handle, self.root / "bundles", "unbounded")
        prefix = unbounded.diff_summary.split("Bearer ", 1)[0] + "Bearer "
        limit = len(prefix.encode()) + len("fixture-")
        bounded = git_utils.capture_worktree_deliverable(
            handle, self.root / "bundles", "bounded", max_diff_summary_bytes=limit,
        )
        self.assertIn("Bearer [REDACTE", bounded.diff_summary)
        self.assertNotIn("fixture", bounded.diff_summary)
        self.assertIn("diff summary truncated", bounded.diff_summary)

    def test_incomplete_output_returns_process_error_and_preserves_runtime_metadata(self):
        log = str(self.root / "provider.log")
        runner = Mock(spec=ProcessRunner)
        runner.run.return_value = ProcessResult(0, "partial", "", False, False, 0.1, 42,
                                               log_path=log, output_incomplete=True)
        result = FakeAdapter("d").execute(RunRequest("Read fixture", self.repo), runner)
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, ErrorKind.PROCESS_ERROR)
        self.assertEqual(result.output_text, "")
        self.assertEqual((result.returncode, result.pid, result.log_path), (0, 42, log))

    def test_regular_process_log_is_truncated_and_has_private_permissions(self):
        runner = ProcessRunner(self.root / "logs")
        log = runner.logs_dir / "fixture.log"
        log.write_text("old content " * 100)
        log.chmod(0o640)
        result = runner.run([sys.executable, "-c", "print('new fixture output')"],
                            cwd=self.repo, log_name="fixture")
        self.assertEqual(result.log_path, str(log))
        self.assertIn("new fixture output", log.read_text())
        self.assertNotIn("old content", log.read_text())
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)

    def test_process_log_refuses_a_symlink_without_creating_its_target(self):
        runner = ProcessRunner(self.root / "logs")
        target = self.root / "missing"
        (runner.logs_dir / "fixture.log").symlink_to(target)
        with self.assertRaises(OSError):
            runner.run([sys.executable, "-c", "pass"], cwd=self.repo, log_name="fixture")
        self.assertFalse(target.exists())
