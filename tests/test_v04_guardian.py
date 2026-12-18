"""Offline coverage for Project Guardian."""

import io
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import GlobalConfig, resolve_paths, save_global_config
from oksoko.core import OksokoEngine, PolicyViolationError
from oksoko.git_utils import GitError, _rmtree_readonly, inspect_git
from oksoko.guardian import inspect_project
from oksoko.models import CheckpointRecord, Mode, Role
from oksoko.store import StateStore


class GuardianTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp)
        self.project = self.root / "project"
        self.project.mkdir()
        user_home = self.root / "user"
        user_home.mkdir()
        state = self.root / "oksoko"
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(user_home), "OKSOKO_HOME": str(state), "OKSOKO_MANAGED": "",
            "OKSOKO_MANAGED_ROLE": "", "CODEX_HOME": str(user_home / ".codex"),
            "CLAUDE_CONFIG_DIR": str(user_home / ".claude"), "GIT_CONFIG_NOSYSTEM": "1",
            "XDG_CONFIG_HOME": str(user_home / ".config"),
        }))
        self.engine = OksokoEngine(paths=resolve_paths(state), registry=AdapterRegistry())
        self.store = self.engine.store
        self.project_id = self.engine.init_project(self.project, allowed_providers=["claude", "codex"]).project_id

    def cli(self, *args, project=None, expected=0):
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            code = main(["--project", str(project or self.project), *args])
        self.assertEqual(code, expected, stderr.getvalue())
        return stdout.getvalue(), stderr.getvalue()

    def enable(self):
        self.assertTrue(json.loads(self.cli("config", "--guardian", "on")[0])["guardian_enabled"])

    def check(self):
        return json.loads(self.cli("guardian", "check", "--json")[0])

    def git(self, *args):
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_OPTIONAL_LOCKS="0")
        return subprocess.run(["git", *args], cwd=self.project, env=env, check=True,
                              capture_output=True, text=True).stdout

    def git_fixture(self):
        self.git("init", "-b", "main")
        (self.project / "tracked.txt").write_text("original\n", encoding="utf-8")
        self.git("add", "tracked.txt")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-m", "Initial fixture")

    def create_task(self, session):
        return self.store.create_task(
            project_id=self.project_id, session_id=session.session_id, director_provider="codex",
            assigned_provider="codex", role=Role.DIRECTOR, mode=Mode.SOLO, description="Fixture",
            working_dir=str(self.project),
        )[0]

    def test_opt_in_defaults_off_and_is_scoped_to_project(self):
        other = self.root / "other"
        other.mkdir()
        self.engine.init_project(other)
        with patch.object(StateStore, "inspect_stale_leases", side_effect=AssertionError("disabled scan")):
            output, _ = self.cli("guardian", "check", "--json", expected=1)
        disabled = json.loads(output)
        self.assertEqual(disabled["status"], "disabled")
        self.assertEqual(disabled["findings"], [])
        self.assertEqual(disabled["manifests"], [])
        self.enable()
        self.engine.init_project(self.project)
        self.assertEqual(self.check()["status"], "ok")
        self.assertIn("disabled", self.cli("guardian", "check", project=other, expected=1)[0])
        self.cli("config", "--guardian", "off")
        self.assertEqual(json.loads(self.cli("guardian", "check", "--json", expected=1)[0])["status"], "disabled")

    def test_managed_worker_refused_by_cli_and_core(self):
        self.enable()
        with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "worker"}):
            output, error = self.cli("guardian", "check", "--json", expected=1)
            self.assertIn("Managed workers cannot invoke", error)
            self.assertEqual(output, "")
            with self.assertRaisesRegex(PolicyViolationError, "Managed workers cannot invoke"):
                self.engine.guardian_check(self.project)
        with patch.object(StateStore, "is_pid_in_active_worker_tree", return_value=True):
            _, error = self.cli("guardian", "check", expected=1)
            self.assertIn("Managed workers cannot invoke", error)

    def test_quota_queue_and_review_findings(self):
        self.enable()
        session = self.store.create_director_session(self.project_id, "codex", Mode.SOLO)
        self.assertEqual(self.check()["findings"], [])
        paused, review, applied = (self.create_task(session) for _ in range(3))
        worktree = self.root / "retained"
        worktree.mkdir()
        delivery = self.root / "delivery"
        delivery.mkdir()
        with self.store.transaction() as conn:
            conn.execute(
                "UPDATE tasks SET status = 'paused_quota', updated_at = ?, next_retry_at = ? WHERE task_id = ?",
                ("2026-12-04T10:00:00Z", "2026-12-04T10:15:00Z", paused.task_id),
            )
            conn.execute(
                "UPDATE tasks SET status = 'needs_review', worktree_path = ?, deliverable_path = ? WHERE task_id = ?",
                (str(worktree), str(delivery), review.task_id),
            )
            conn.execute("UPDATE tasks SET status = 'succeeded', deliverable_path = ? WHERE task_id = ?",
                         (str(delivery), applied.task_id))
        review_digest, applied_digest = "a" * 64, "b" * 64
        for task, digest in ((review, review_digest), (applied, applied_digest)):
            self.store.append_event("task.transitioned", "codex", {"manifest_sha256": digest},
                                    project_id=self.project_id, task_id=task.task_id)
            self.store.append_event("deliverable.applied", "oksoko.user", {"manifest_sha256": applied_digest},
                                    project_id=self.project_id, task_id=task.task_id)
        with StateStore.checkpointed_read(self.store.db_path) as store:
            project = store.get_project(self.project_id)
            now = datetime(2026, 12, 4, 10, 5, tzinfo=timezone.utc)
            report = inspect_project(store, project, now=now)
            self.assertEqual(report, inspect_project(store, project, now=now))
        findings = {finding["kind"]: finding for finding in report["findings"]}
        self.assertCountEqual(
            [finding["kind"] for finding in report["findings"]],
            ["paused_quota", "needs_review", "retained_worktree", "unapplied_deliverable"],
        )
        self.assertEqual(findings["paused_quota"], {
            "kind": "paused_quota", "age_seconds": 300, "task_id": paused.task_id,
            "next_retry_at": "2026-12-04T10:15:00Z",
        })
        for kind in ("needs_review", "retained_worktree", "unapplied_deliverable"):
            self.assertEqual(findings[kind]["task_id"], review.task_id)

    def test_stale_lease_and_live_orphan_are_inspected_without_recovery(self):
        self.enable()
        session = self.store.create_director_session(self.project_id, "codex", Mode.SOLO)
        task = self.create_task(session)
        pgid = 900_001
        with self.store.transaction() as conn:
            conn.execute("UPDATE tasks SET status = 'running' WHERE task_id = ?", (task.task_id,))
        attempt = self.store.record_attempt_start(task.task_id, session.session_id, "codex", 1, pgid)
        with self.store.transaction() as conn:
            conn.execute("UPDATE attempts SET process_start_id = 'fixture-child' WHERE attempt_id = ?", (attempt,))
        self.assertEqual(self.check()["findings"], [])
        with self.store.transaction() as conn:
            conn.execute("UPDATE leases SET pid = NULL, owner_pid = NULL")
            conn.execute("UPDATE sessions SET pid = NULL, owner_pid = NULL, child_pid = ?", (pgid + 1,))
        from unittest.mock import MagicMock
        from oksoko.platform import get_platform as real_get_platform
        with patch("oksoko.store.get_platform") as platform, \
                patch.object(StateStore, "transaction", side_effect=AssertionError("state write")):
            real_platform = real_get_platform()
            platform.return_value = MagicMock(wraps=real_platform)
            platform.return_value.ancestor_pids.return_value = []
            platform.return_value.is_process_group_alive.side_effect = lambda pid: pid in (pgid, pgid + 1)
            platform.return_value.process_start_id.return_value = "fixture-child"
            platform.return_value.terminate_process_group.side_effect = AssertionError("process termination")
            findings = self.check()["findings"]
        self.assertEqual(
            [finding["kind"] for finding in findings],
            ["stale_lease", "orphan_process_group", "orphan_process_group"],
        )
        self.assertEqual(findings[1]["pgid"], pgid)
        self.assertEqual(findings[2]["pgid"], pgid + 1)
        self.assertTrue(self.store.get_lease(self.project_id).active)
        self.assertEqual(self.store.get_task(task.task_id).status.value, "running")

    def test_provider_project_context_and_manifest_inventory(self):
        self.enable()
        self.assertEqual(self.check()["manifests"], [])
        self.assertEqual(self.check()["findings"], [])
        claude = self.project / ".claude"
        claude.mkdir()
        (claude / "settings.json").write_text('{"env":{"ANTHROPIC_API_KEY":"fixture-secret"}}', encoding="utf-8")
        codex = self.project / ".codex"
        codex.mkdir()
        (codex / "config.toml").touch()
        for name in ("pyproject.toml", "requirements.txt", "Cargo.toml", "go.mod"):
            (self.project / name).touch()
        (self.project / "nested").mkdir()
        (self.project / "nested" / "package.json").touch()
        (self.root / "package.json").touch()
        (self.project / "outside").symlink_to(self.root, target_is_directory=True)
        (self.project / "package.json").symlink_to(self.root / "package.json")
        report = self.check()
        self.assertEqual(report["manifests"], [
            "Cargo.toml", "go.mod", "nested/package.json", "pyproject.toml", "requirements.txt",
        ])
        self.assertEqual(
            [(item["kind"], item["provider"]) for item in report["findings"]],
            [("provider_context_blocked", "claude"), ("provider_context_blocked", "codex")],
        )
        self.assertNotIn("fixture-secret", json.dumps(report))

    def test_provider_context_for_named_profile(self):
        self.enable()
        profile = self.root / "codex-profile"
        profile.mkdir()
        save_global_config(self.engine.paths, GlobalConfig(auth_profiles={
            "codex-team": {"provider": "codex", "config_root": str(profile), "label": "Team"},
        }))
        self.cli("config", "--allow", "codex-team")
        self.assertEqual(self.check()["findings"], [])
        codex = self.project / ".codex"
        codex.mkdir()
        (codex / "config.toml").touch()
        [finding] = self.check()["findings"]
        self.assertEqual((finding["kind"], finding["provider"]), ("provider_context_blocked", "codex-team"))

    def test_dirty_checkout_comparison_preserves_git_and_state(self):
        self.enable()
        self.git_fixture()
        session = self.store.create_director_session(self.project_id, "codex", Mode.SOLO)
        checkpoint = CheckpointRecord(
            checkpoint_id="cp-fixture", project_id=self.project_id, session_id=session.session_id,
            task_id=None, director_provider="codex", workers=[], summary="", completed_items=[],
            pending_items=[], decisions=[], test_evidence=[], failed_attempts=[], open_issues=[],
            next_step="", git_snapshot=inspect_git(self.project).to_dict(), created_at=session.created_at,
        )
        self.store.save_checkpoint(checkpoint, expected_session_id=session.session_id,
                                   expected_fencing_token=session.fencing_token)
        self.assertEqual(self.check()["status"], "ok")
        (self.project / "tracked.txt").write_text("new content\n", encoding="utf-8")
        (self.project / "token=fixture-private-value").touch()
        status_before = self.git("status", "--porcelain")
        index = self.project / ".git" / "index"
        mtime_before = index.stat().st_mtime_ns
        state_before = {path.name: path.stat().st_mtime_ns for path in self.store.db_path.parent.iterdir()}
        report = self.check()
        [finding] = report["findings"]
        self.assertEqual(finding["kind"], "dirty_working_tree")
        self.assertEqual(finding["checkpoint_id"], checkpoint.checkpoint_id)
        self.assertTrue(finding["changed_since_checkpoint"])
        self.assertIn("tracked.txt", finding["dirty_files"])
        self.assertNotIn("fixture-private-value", json.dumps(report))
        self.assertEqual(index.stat().st_mtime_ns, mtime_before)
        self.assertEqual(self.git("status", "--porcelain"), status_before)
        self.assertEqual(
            {path.name: path.stat().st_mtime_ns for path in self.store.db_path.parent.iterdir()}, state_before,
        )

    def test_global_filter_configuration_is_ignored_by_guardian(self):
        self.enable()
        self.git_fixture()
        (Path(os.environ["HOME"]) / ".gitconfig").write_text(
            '[filter "lfs"]\n\tclean = false\n\trequired = true\n', encoding="utf-8",
        )
        info = self.project / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text("tracked.txt filter=lfs\n", encoding="utf-8")
        tracked = self.project / "tracked.txt"
        tracked.write_text("original\n", encoding="utf-8")
        os.utime(tracked, (1_000_000_000, 1_000_000_000))
        with self.assertRaises(subprocess.CalledProcessError) as error:
            self.git("status", "--porcelain")
        self.assertIn("lfs", error.exception.stderr)

        self.assertEqual(self.check()["status"], "ok")

    def test_local_filter_configuration_prevents_git_status(self):
        self.enable()
        self.git_fixture()
        (self.project / ".gitattributes").write_text("tracked.txt filter=fixture\n", encoding="utf-8")
        self.git("config", "--local", "filter.fixture.clean", "false")
        with self.assertRaisesRegex(GitError, "filters"):
            inspect_git(self.project, local_only=True)
        [finding] = self.check()["findings"]
        self.assertEqual(finding["kind"], "git_status_unavailable")
        self.assertIn("filters", finding["reason"])

    def test_busy_state_is_refused_without_recreating_wal_sidecars(self):
        self.enable()
        before = self.store.db_path.read_bytes()
        with self.store.transaction():
            sidecars = sorted(self.store.db_path.parent.iterdir())
            _, error = self.cli("guardian", "check", expected=1)
            self.assertIn("requires checkpointed Oksoko state", error)
            self.assertEqual(sorted(self.store.db_path.parent.iterdir()), sidecars)
        self.assertEqual(self.store.db_path.read_bytes(), before)

    def test_legacy_project_defaults_off_without_migration_until_opt_in(self):
        with self.store.transaction() as conn:
            conn.execute("ALTER TABLE projects DROP COLUMN guardian_enabled")
            conn.execute("PRAGMA user_version = 6")
        output, _ = self.cli("guardian", "check", "--json", expected=1)
        self.assertEqual(json.loads(output)["status"], "disabled")
        conn = sqlite3.connect(self.store.db_path)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 6)
        finally:
            conn.close()
        self.enable()
        self.assertEqual(self.check()["status"], "ok")


class ReadonlyCleanupTests(unittest.TestCase):
    def test_removes_readonly_files_and_subdirectories(self):
        with tempfile.TemporaryDirectory() as temp:
            objects = Path(temp) / "objects"
            subdirectory = objects / "ab"
            subdirectory.mkdir(parents=True)
            loose_object = subdirectory / "object"
            loose_object.write_bytes(b"fixture")
            loose_object.chmod(0o444)
            subdirectory.chmod(0o555)

            _rmtree_readonly(objects)

            self.assertFalse(objects.exists())
