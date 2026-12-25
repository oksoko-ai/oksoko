"""Offline coverage for recovering a replaced project registration."""

import hashlib
import io
import json
import os
import shutil
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine, PolicyViolationError
from oksoko.council import Council
from oksoko.models import CheckpointRecord, Mode, Role, TaskStatus, utc_now_iso
from oksoko.store import _RESTORE_TRACKING_COLUMNS, ProjectDirectoryChangedError, ProjectIdentityError
from oksoko.cli import main


class ProjectDirectoryRebindTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.enterContext(patch.dict(os.environ, {"OKSOKO_MANAGED": "0", "OKSOKO_MANAGED_ROLE": "director"}))
        self.paths = resolve_paths(self.root / "oksoko")
        self.engine = OksokoEngine(
            paths=self.paths, registry=AdapterRegistry([FakeAdapter("fixture")]),
            config=GlobalConfig(allowed_providers=["fixture"]),
        )
        self.store = self.engine.store
        self.project_id = self.engine.init_project(self.project).project_id

    def replace_directory(self, *, copy=False):
        previous = self.project.rename(self.root / "original-project")
        if copy:
            shutil.copytree(previous, self.project)
        else:
            self.project.mkdir()
        return previous

    def snapshot(self):
        with self.store.read_transaction() as conn:
            return list(conn.iterdump())

    def audit_events(self):
        return self.store.list_events(project_id=self.project_id, event_type="project.directory_rebound")

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args],
            cwd=self.project, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"}, capture_output=True, check=True,
        ).stdout

    def test_preview_and_rebind_preserve_history_and_dirty_checkout(self):
        self.git("init", "-q")
        dirty = self.project / "tracked.txt"
        dirty.write_text("staged version\n", encoding="utf-8")
        self.git("add", "--", dirty.name)
        dirty.write_text("working version\n", encoding="utf-8")
        memory = self.project / "devam.md"
        memory.write_text("Preserve this note.\n", encoding="utf-8")

        session = self.store.create_director_session(self.project_id, "fixture", Mode.SOLO)
        fence = {"expected_session_id": session.session_id, "expected_fencing_token": session.fencing_token}
        task, _ = self.store.create_task(
            project_id=self.project_id, session_id=session.session_id, director_provider="fixture",
            assigned_provider="fixture", role=Role.DIRECTOR, mode=Mode.SOLO, description="Keep the ledger",
            working_dir=str(self.project),
        )
        checkpoint = CheckpointRecord(
            checkpoint_id="cp-before-replacement", project_id=self.project_id, session_id=session.session_id,
            task_id=task.task_id, director_provider="fixture", workers=[], summary="Saved progress",
            completed_items=[], pending_items=[], decisions=[], test_evidence=[], failed_attempts=[],
            open_issues=[], next_step="Continue work", git_snapshot={}, created_at=utc_now_iso(),
        )
        self.store.save_checkpoint(checkpoint, **fence)
        delivery = self.paths.delivery_location(self.project_id, task.task_id)
        delivery.mkdir(parents=True)
        manifest = delivery / "manifest.json"
        manifest.write_bytes(b'{"files": []}')
        task = self.store.transition_task(
            task.task_id, TaskStatus.CANCELED, deliverable_path=str(delivery),
            deliverable_manifest_sha256=hashlib.sha256(manifest.read_bytes()).hexdigest(), **fence,
        )
        self.store.release_session(session.session_id)
        old_identity = self.store.registered_directory_identity(self.project)
        self.replace_directory(copy=True)
        git_status = self.git("status", "--porcelain=v1")
        index = (self.project / ".git" / "index").read_bytes()

        with self.assertRaises(ProjectDirectoryChangedError):
            self.store.get_project_by_path(self.project)
        before = self.snapshot()
        preview = self.engine.rebind_project(self.project)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(preview["status"], "changed_identity")
        self.assertEqual(preview["project_id"], self.project_id)
        self.assertEqual(preview["canonical_path"], str(self.project))
        self.assertEqual(preview["recorded_identity"], old_identity)
        self.assertNotEqual(preview["current_identity"], old_identity)
        self.assertTrue(preview["can_rebind"])
        self.assertEqual(preview["blockers"], [])
        for key in ("tasks_count", "checkpoints_count", "deliverables_count"):
            self.assertEqual(preview[key], 1, key)

        rebound = self.engine.rebind_project(self.project, confirm=True)
        self.assertTrue(rebound["rebound"])
        self.assertEqual(rebound["status"], "ok")
        self.assertEqual(self.store.get_project_by_path(self.project).project_id, self.project_id)
        self.assertEqual(self.store.registered_directory_identity(self.project), preview["current_identity"])
        self.assertEqual(self.store.get_task(task.task_id, project_id=self.project_id), task)
        self.assertEqual(self.store.get_latest_checkpoint(self.project_id), checkpoint)
        self.assertEqual(manifest.read_bytes(), b'{"files": []}')
        self.assertEqual(dirty.read_text(encoding="utf-8"), "working version\n")
        self.assertEqual(memory.read_text(encoding="utf-8"), "Preserve this note.\n")
        self.assertEqual(self.git("status", "--porcelain=v1"), git_status)
        self.assertEqual((self.project / ".git" / "index").read_bytes(), index)
        event, = self.audit_events()
        self.assertEqual(event["actor"], "oksoko.user")
        self.assertEqual(event["payload"], {
            "old_identity_sha256": hashlib.sha256(old_identity.encode()).hexdigest(),
            "new_identity_sha256": hashlib.sha256(preview["current_identity"].encode()).hexdigest(),
        })

    def test_matching_identity_is_idempotent(self):
        before = self.snapshot()
        for _ in range(2):
            result = self.engine.rebind_project(self.project, confirm=True)
            self.assertEqual(result["status"], "ok")
            self.assertFalse(result["rebound"])
            self.assertFalse(result["can_rebind"])
        self.assertEqual(self.snapshot(), before)

    @unittest.skipIf(os.name == "nt", "Directory symlinks require elevated privileges on Windows")
    def test_symlink_and_dangling_symlink_are_refused(self):
        previous = self.project.rename(self.root / "original-project")
        before = self.snapshot()
        for target in (previous, self.root / "absent"):
            with self.subTest(target=target.name):
                self.project.symlink_to(target, target_is_directory=True)
                self.assertEqual(self.engine.rebind_project(self.project)["status"], "symlink_refused")
                with self.assertRaisesRegex(ProjectIdentityError, "symlink_refused"):
                    self.engine.rebind_project(self.project, confirm=True)
                self.project.unlink()
        self.assertEqual(self.snapshot(), before)

    @unittest.skipIf(os.name == "nt", "Directory symlinks require elevated privileges on Windows")
    def test_cli_rebind_reports_symlink_refused(self):
        alias = self.root / "project-link"
        alias.symlink_to(self.project, target_is_directory=True)
        output = io.StringIO()
        with patch("sys.stdout", output):
            result = main(["--project", str(alias), "rebind", "--json"], engine=self.engine)
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(output.getvalue())["status"], "symlink_refused")

    def test_preview_of_older_database_asks_to_update_it_first(self):
        self.replace_directory()
        engine = partial(OksokoEngine, paths=self.paths, registry=AdapterRegistry([FakeAdapter("fixture")]),
                         config=GlobalConfig(allowed_providers=["fixture"]))

        def run(*args):
            with (patch("oksoko.cli.OksokoEngine", engine), redirect_stdout(io.StringIO()) as stdout,
                  redirect_stderr(io.StringIO()) as stderr):
                return main(["--project", str(self.project), *args]), stdout.getvalue(), stderr.getvalue()

        for legacy in ("restore_tracking", "schema_8"):
            with self.subTest(legacy=legacy):
                with self.store.transaction() as db:
                    if legacy == "schema_8":
                        db.execute("DROP TABLE project_activities")
                        db.execute("PRAGMA user_version = 8")
                    else:
                        for table, columns in _RESTORE_TRACKING_COLUMNS.items():
                            for column in columns:
                                db.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
                before = self.snapshot()
                result, _, stderr = run("rebind", "--json")
                self.assertEqual(result, 1)
                self.assertIn("An older version of Oksoko last used this state database. "
                              "Run `oksoko status` in this directory to update it first.", stderr)
                self.assertEqual(self.snapshot(), before)
                result, _, stderr = run("status")
                self.assertEqual(result, 1)
                self.assertIn("directory identity has changed", stderr)
                result, stdout, stderr = run("rebind", "--json")
                self.assertEqual(result, 0, stderr)
                self.assertEqual(json.loads(stdout)["status"], "changed_identity")
                self.assertTrue(json.loads(stdout)["can_rebind"])

    def test_missing_unregistered_and_non_directory_targets(self):
        unregistered = self.root / "unregistered"
        unregistered.mkdir()
        self.project.rmdir()
        for path, status in ((self.project, "missing"), (unregistered, "not_registered")):
            with self.subTest(status=status):
                self.assertEqual(self.engine.rebind_project(path)["status"], status)
                with self.assertRaisesRegex(ProjectIdentityError, status):
                    self.engine.rebind_project(path, confirm=True)
        self.project.touch()
        for confirm in (False, True):
            with self.assertRaisesRegex(ProjectIdentityError, "real directory"):
                self.engine.rebind_project(self.project, confirm=confirm)

    def test_identity_conflict_with_another_active_registration(self):
        other = self.root / "other-project"
        other.mkdir()
        other_id = self.engine.init_project(other).project_id
        self.project.rename(self.root / "original-project")
        other.rename(self.project)
        before = self.snapshot()
        result = self.engine.rebind_project(self.project)
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(result["project_id"], self.project_id)
        self.assertEqual(result["current_identity"], self.store.recorded_project_directory_identity(other_id, other))
        self.assertFalse(result["can_rebind"])
        with self.assertRaisesRegex(ProjectIdentityError, "identity_conflict"):
            self.engine.rebind_project(self.project, confirm=True)
        self.assertEqual(self.snapshot(), before)

    def test_active_lease_blocks_rebind(self):
        self.store.create_director_session(self.project_id, "fixture", Mode.SOLO)
        self.replace_directory()
        self.assert_blocked("active_lease")

    def test_rebind_at_project_lookup_refuses_the_request(self):
        require = self.engine.require_project

        def rebind(*args, **kwargs):
            project = require(*args, **kwargs)
            self.replace_directory()
            self.assertTrue(self.engine.rebind_project(self.project, confirm=True)["rebound"])
            return project

        with patch.object(self.engine, "require_project", rebind):
            with self.assertRaises(ProjectDirectoryChangedError):
                self.engine.run_managed_task(project_path=self.project, prompt="Inspect the fixture", mode=Mode.SOLO)
        self.assertIsNone(self.store.get_lease(self.project_id))
        self.assertEqual(self.engine.registry.get("fixture").calls, [])

    def test_handover_cannot_take_a_lease_created_after_rebind(self):
        require = self.engine.require_project

        def rebind(*args, **kwargs):
            project = require(*args, **kwargs)
            self.replace_directory()
            self.assertTrue(self.engine.rebind_project(self.project, confirm=True)["rebound"])
            self.store.create_director_session(self.project_id, "fixture", Mode.SOLO)
            return project

        with patch.object(self.engine, "require_project", rebind):
            with self.assertRaises(ProjectDirectoryChangedError):
                self.engine.handover(self.project, "fixture")
        self.assertTrue(self.store.get_lease(self.project_id).active)

    def test_rebind_after_council_selection_stops_before_the_lease(self):
        council = Council(self.engine, self.project)

        def rebind(council_id):
            self.replace_directory()
            self.assertTrue(self.engine.rebind_project(self.project, confirm=True)["rebound"])

        result = council.run("Review the fixture", on_start=rebind)
        self.assertEqual(result["status"], "stopped")
        self.assertIn("directory identity has changed", result["reason"])
        self.assertIsNone(self.store.get_lease(self.project_id))

    def test_rebind_during_quota_check_refuses_shared_and_exclusive_sessions(self):
        refresh = self.engine.refresh_quotas

        def rebind(*args, **kwargs):
            self.replace_directory()
            self.assertTrue(self.engine.rebind_project(self.project, confirm=True)["rebound"])
            return refresh(*args, **kwargs)

        for exclusive in (False, True):
            with self.subTest(exclusive=exclusive), patch.object(self.engine, "refresh_quotas", rebind):
                with self.assertRaises(ProjectDirectoryChangedError):
                    self.engine.run_managed_task(
                        project_path=self.project, prompt="Inspect the fixture", mode=Mode.SOLO,
                        has_external_side_effects=exclusive,
                    )
                self.assertIsNone(self.store.get_lease(self.project_id))
                self.assertEqual(self.store.list_tasks(project_id=self.project_id), [])
            (self.root / "original-project").rename(self.root / f"previous-{exclusive}")

    def test_resume_and_rerun_keep_the_directory_chosen_before_dispatch(self):
        run = self.engine.run_managed_task
        task = run(project_path=self.project, prompt="Inspect the fixture", mode=Mode.SOLO, idempotent=True,
                   idempotency_key="original").task

        def rebind(**kwargs):
            self.replace_directory()
            self.assertTrue(self.engine.rebind_project(self.project, confirm=True)["rebound"])
            return run(**kwargs)

        with patch.object(self.engine, "run_managed_task", rebind):
            with self.subTest(command="rerun"), self.assertRaises(ProjectDirectoryChangedError):
                self.engine.rerun_task(task.task_id, project_path=self.project, confirm=True)
            (self.root / "original-project").rename(self.root / "before-rerun")
            with self.store.transaction() as db:
                db.execute("UPDATE tasks SET status = 'pending' WHERE task_id = ?", (task.task_id,))
            with self.subTest(command="resume"), self.assertRaises(ProjectDirectoryChangedError):
                self.engine.resume_project(self.project)
        self.assertEqual(self.store.get_task(task.task_id).status, TaskStatus.PENDING)
        self.assertEqual(len(self.engine.registry.get("fixture").calls), 1)

    def test_active_lease_using_this_project_as_source_blocks_rebind(self):
        workspace = self.root / "execution-workspace"
        workspace.mkdir()
        workspace_id = self.engine.init_project(workspace).project_id
        session = self.store.create_director_session(workspace_id, "fixture", Mode.SOLO)
        self.store.create_task(
            project_id=workspace_id, session_id=session.session_id, director_provider="fixture",
            assigned_provider="fixture", role=Role.DIRECTOR, mode=Mode.SOLO, description="Bound to source project",
            working_dir=str(workspace), execution_spec={"source_project_id": self.project_id},
        )
        self.replace_directory()
        self.assert_blocked("active_lease")

    def test_pending_restore_record_blocks_rebind_after_directory_replacement(self):
        session = self.store.create_director_session(self.project_id, "deliverable-restore", Mode.SOLO)
        self.store.set_pending_restore(session, None, "restore-fixture")
        self.store.release_session(session.session_id)
        self.replace_directory()
        self.assert_blocked("pending_restore_journal")

    def test_restore_journal_in_replacement_directory_blocks_rebind(self):
        self.replace_directory()
        self.git("init", "-q")
        journal = self.project / ".git" / ".oksoko-restore" / "active"
        journal.mkdir(parents=True)
        (journal / "plan.json").write_text("{}")
        self.assert_blocked("pending_restore_journal")
        self.assertTrue(journal.is_dir())

    def assert_blocked(self, blocker):
        before = self.snapshot()
        preview = self.engine.rebind_project(self.project)
        self.assertEqual(preview["status"], "changed_identity")
        self.assertIn(blocker, preview["blockers"])
        self.assertFalse(preview["can_rebind"])
        with self.assertRaisesRegex(ProjectIdentityError, blocker):
            self.engine.rebind_project(self.project, confirm=True)
        self.assertEqual(self.snapshot(), before)

    def test_managed_worker_cannot_preview_or_confirm(self):
        self.replace_directory()
        with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "worker"}):
            for confirm in (False, True):
                with self.subTest(confirm=confirm), self.assertRaisesRegex(PolicyViolationError, "Managed workers"):
                    self.engine.rebind_project(self.project, confirm=confirm)

    def test_audit_failure_rolls_back_identity_update(self):
        self.replace_directory()
        before = self.snapshot()
        with patch.object(self.store, "append_event", side_effect=RuntimeError("audit failure")):
            with self.assertRaisesRegex(RuntimeError, "audit failure"):
                self.engine.rebind_project(self.project, confirm=True)
        self.assertEqual(self.snapshot(), before)
        with self.assertRaises(ProjectDirectoryChangedError):
            self.store.get_project_by_path(self.project)

    def test_directory_replaced_during_confirmation_is_refused(self):
        self.replace_directory()
        before = self.snapshot()
        number = count()

        def replace_during_journal_check(path, **_options):
            path.rename(self.root / f"replacement-{next(number)}")
            path.mkdir()
            return False, []

        with patch("oksoko.store.inspect_restore_journals", side_effect=replace_during_journal_check):
            with self.assertRaisesRegex(ProjectIdentityError, "changed during rebind"):
                self.engine.rebind_project(self.project, confirm=True)
        self.assertEqual(self.snapshot(), before)

    def test_a_second_replacement_while_waiting_for_dead_owners_is_refused(self):
        self.replace_directory()
        seen = self.store.inspect_project_rebind(self.project)["current_identity"]
        before = self.snapshot()

        def replace_again(_project_id):
            self.project.rename(self.root / "first-replacement")
            self.project.mkdir()

        with patch.object(self.store, "_release_dead_owners", replace_again):
            with self.assertRaisesRegex(ProjectIdentityError, "changed during rebind"):
                self.engine.rebind_project(self.project, confirm=True)
        self.assertEqual(self.snapshot(), before)
        self.assertNotEqual(self.store.inspect_project_rebind(self.project)["current_identity"], seen)
