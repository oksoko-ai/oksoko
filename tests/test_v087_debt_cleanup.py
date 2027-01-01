"""Offline regressions for stranded registrations and unfinished worker changes."""

from __future__ import annotations

import errno
import hashlib
import http.client
import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from oksoko import core, git_utils, telegram_bot, telegram_miniapp, work
from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.gemini_cli import GeminiCLIAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import _cancel_hint, main
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationError, ConversationService, work_job_blocks_project
from oksoko.council import Council
from oksoko.core import (OksokoEngine, PolicyViolationError, QuotaAdmissionDenied, SubtaskSpec,
                         _telegram_job_blocks_project)
from oksoko.models import ErrorKind, Mode, PermissionScope, TaskStatus
from oksoko.panel_i18n import translate
from oksoko.runner import OUTPUT_TRUNCATION_MARKER, ProcessResult
from oksoko.security import sanitize_persisted_text
from oksoko.state_ownership import OWNER_FILE
from oksoko.store import ProjectDirectoryChangedError, ProjectIdentityError, StateStore, StoreError
from oksoko.web import PanelJobs, PanelServer, RequestError, _deliverable_payload
from test_v0712_final_message import codex_turn

import test_telegram_bot as telegram
import test_v077_forget as forget_fixture
import test_v080_work_composer
import test_v087_source_receipts as receipts


class StrandedRegistrationTests(unittest.TestCase):
    setUp = forget_fixture.ForgetTests.setUp
    forget = forget_fixture.ForgetTests.forget
    task = forget_fixture.ForgetTests.task
    restore_fixture = forget_fixture.ForgetTests.restore_fixture
    restore_delivery = forget_fixture.ForgetTests.restore_delivery
    interrupt_restore_receipt = forget_fixture.ForgetTests.interrupt_restore_receipt
    drop_restore_tracking_columns = forget_fixture.ForgetTests.drop_restore_tracking_columns

    def forget_restore_tracking(self):
        """Reopen the state as a release without restore tracking left it."""
        self.drop_restore_tracking_columns()
        self.store = self.engine.store = StateStore(self.paths.db_file)

    def replace_checkout(self, checkout):
        original = checkout.rename(checkout.with_name("original-checkout"))
        shutil.copytree(original, checkout, symlinks=True)

    def refuse_apply(self, task_id):
        with self.assertRaises(PolicyViolationError):
            self.engine.apply_deliverable(self.project, task_id, confirm=True, expected_manifest_sha256="0" * 64)

    def test_a_damaged_job_id_cannot_select_another_copy(self):
        root = self.paths.conversation_workspace_dir
        (root / "work-bad").mkdir(parents=True)
        image = root / "other/image/attachment.png"
        image.parent.mkdir(parents=True)
        image.write_bytes(b"keep")
        key = "bad/../other"
        with self.assertRaises(ValueError):
            work.remove_attachment(self.engine, key, "sample.png", confirmed_by_user=True)
        with self.assertRaises(ValueError):
            work.remove_folder_copy(self.engine, key, confirmed_by_user=True)
        self.assertEqual(image.read_bytes(), b"keep")

    def test_a_damaged_job_id_does_not_stop_the_queue(self):
        service = work.WorkService(ConversationService(self.engine), start=False)
        self.addCleanup(service.close)
        service.submit(None, {"text": "Read", "mode": "analysis", "request_id": "bad"})
        with service.conversations._database() as db:
            db.execute("UPDATE panel_work SET id = 'bad/../other', created_at = '2000-01-01'")
        good = service.submit(None, {"text": "Read", "mode": "analysis", "request_id": "good"})
        claim = service._claim

        def next_job():
            job = claim()
            if not job:
                service._stop.set()
                service._wake.set()
            return job

        with patch.object(service, "_claim", next_job), patch.object(service._stop, "wait"), \
                patch.object(work.WorkExecution, "run", return_value=("Done", [])) as run:
            service._serve()
        run.assert_called_once()
        self.assertEqual(service.get(good["id"])["status"], "succeeded")
        with service.conversations._database() as db:
            self.assertEqual(db.execute("SELECT status FROM panel_work WHERE id = 'bad/../other'").fetchone()[0],
                             "needs_review")

    def test_a_damaged_active_job_id_does_not_hide_or_block_other_jobs(self):
        service = work.WorkService(ConversationService(self.engine), start=False)
        self.addCleanup(service.close)
        service.submit(None, {"text": "Read", "mode": "analysis", "request_id": "bad"})
        with service.conversations._database() as db:
            db.execute("UPDATE panel_work SET id = 'bad/../other', status = 'running', phase = 'author'")
        good = service.submit(None, {"text": "Read", "mode": "analysis", "request_id": "good"})
        root = self.paths.conversation_workspace_dir
        (root / "work-bad").mkdir(parents=True)
        (root / "other" / "author").mkdir(parents=True)
        work.work_workspace(self.engine, good["id"], "author").mkdir(parents=True)
        with service.conversations._database() as db:
            db.execute("UPDATE panel_work SET status = 'running', phase = 'author' WHERE id = ?", (good["id"],))
        self.assertEqual({job["id"] for job in service.list()}, {"bad/../other", good["id"]})
        self.assertEqual(service.get(good["id"])["status"], "running")
        service._recover()
        self.assertEqual({job["id"]: job["status"] for job in service.list()},
                         {"bad/../other": "needs_review", good["id"]: "queued"})

    def test_non_text_job_ids_are_skipped_by_the_queue_recovery_and_list(self):
        service = work.WorkService(ConversationService(self.engine), start=False)
        self.addCleanup(service.close)
        damaged = [service.submit(None, {"text": "Read", "mode": "analysis", "request_id": name})["id"]
                   for name in ("null", "blob")]
        good = service.submit(None, {"text": "Read", "mode": "analysis", "request_id": "good"})
        with service.conversations._database() as db:
            for job_id, invalid_id in zip(damaged, (None, b"bad"), strict=True):
                db.execute("UPDATE panel_work SET id = ?, created_at = '2000-01-01' WHERE id = ?",
                           (invalid_id, job_id))
        with self.subTest(operation="claim"):
            claimed = service._claim()
            self.assertEqual(claimed["id"], good["id"])
            with patch.object(work.WorkExecution, "run", return_value=("Done", [])):
                service._run(claimed)
            self.assertEqual(service.get(good["id"])["status"], "succeeded")
            self.assertIsNone(service._claim())
        with closing(sqlite3.connect(service.conversations._history_dir / "history.db")) as db, db:
            db.execute("UPDATE panel_work SET status = 'running', phase = 'author' WHERE typeof(id) != 'text'")
        with self.subTest(operation="recover"):
            self.assertFalse(service._recover())
        with self.subTest(operation="list"):
            self.assertEqual([job["id"] for job in json.loads(json.dumps(service.list()))], [good["id"]])

    @unittest.skipIf(os.name == "nt", "POSIX directory descriptors")
    def test_private_copy_cleanup_refuses_links_at_or_above_the_state_directory(self):
        key = "a" * 32
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for part in ("state", "parent"):
                with self.subTest(replaced=part):
                    paths = resolve_paths(root / part / "parent")
                    engine = OksokoEngine(paths=paths, registry=AdapterRegistry([]))
                    location = paths.state_dir if part == "state" else paths.state_dir.parent
                    image = work.work_workspace(engine, key, "image") / "attachment.png"
                    image.parent.mkdir(parents=True)
                    identity = git_utils._directory_identity(image.parent.parent.lstat())
                    image.write_bytes(b"keep")
                    snapshot = image.parent.parent / "snapshot"
                    snapshot.mkdir()
                    (snapshot / "file").write_bytes(b"keep")
                    other = root / (part + "-other")
                    shutil.copytree(location, other)
                    location.rename(location.with_name("original"))
                    location.symlink_to(other, target_is_directory=True)
                    with self.assertRaises(OSError if part == "state" else NotADirectoryError):
                        work.remove_attachment(engine, key, "sample.png", identity=identity)
                    work.remove_folder_copy(engine, key, identity=identity)
                    self.assertEqual((other / image.relative_to(location)).read_bytes(), b"keep")
                    self.assertEqual((other / snapshot.relative_to(location) / "file").read_bytes(), b"keep")

    @unittest.skipIf(os.name == "nt", "POSIX directory descriptors")
    def test_private_copy_cleanup_empties_only_the_directory_it_checked(self):
        key = "a" * 32
        directory = work.work_workspace(self.engine, key, "plan").parent
        directory.mkdir(parents=True)
        identity = git_utils._directory_identity(directory.lstat())
        (directory / "file").touch()
        original = directory.with_name("original")
        remove = shutil.rmtree

        def swap(path, **options):
            directory.rename(original)
            directory.mkdir()
            (directory / "foreign").write_bytes(b"keep")
            remove(path, **options)

        with patch("shutil.rmtree", swap):
            work.remove_folder_copy(self.engine, key, identity=identity)
        self.assertEqual((directory / "foreign").read_bytes(), b"keep")
        self.assertEqual(list(original.iterdir()), [])

    @unittest.skipIf(os.name == "nt", "POSIX directory descriptors")
    def test_private_copy_cleanup_never_retries_through_a_replaced_directory(self):
        key = "a" * 32
        nested = work.work_workspace(self.engine, key, "plan") / "nested"
        nested.mkdir(parents=True)
        identity = git_utils._directory_identity(nested.parent.parent.lstat())
        (nested / "file").touch()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "file").write_bytes(b"keep")
        outside.chmod(0o500)
        self.addCleanup(outside.chmod, 0o700)
        unlink = os.unlink

        def swap(path, **options):
            if str(path) == "file":
                nested.rename(self.root / "original")
                nested.symlink_to(outside, target_is_directory=True)
                raise PermissionError
            unlink(path, **options)

        with patch("os.unlink", swap):
            work.remove_folder_copy(self.engine, key, identity=identity)
        self.assertTrue(nested.is_symlink())
        self.assertEqual(outside.stat().st_mode & 0o777, 0o500)
        self.assertEqual((outside / "file").read_bytes(), b"keep")

    @unittest.skipIf(os.name == "nt", "Windows rejects linked state paths at startup")
    def test_startup_keeps_private_copies_in_a_linked_backup(self):
        service = work.WorkService(ConversationService(self.engine), start=False)
        self.addCleanup(service.close)
        files = {}
        for stage, fields, name in (
            ("snapshot", {"folder": "demo"}, "file.txt"),
            ("image", {"attachment": {
                "name": "sample.png", "media_type": "image/png",
                "data": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAAB",
            }}, "attachment.png"),
        ):
            job_id = service.submit(None, {"text": "Read", "mode": "analysis", "request_id": stage, **fields})["id"]
            execution = work.WorkExecution(service, service._claim())
            file = execution._workspace(stage) / name
            file.write_bytes(b"keep")
            files[job_id] = file
            with service.conversations._database() as db:
                db.execute("UPDATE panel_work SET status = 'succeeded' WHERE id = ?", (job_id,))

        original = self.paths.state_dir.parent
        backup = self.root / "backup"
        backup.mkdir()
        # A restored state can be adopted without its original installation marker.
        shutil.copytree(self.paths.state_dir, backup / "state", ignore=shutil.ignore_patterns(OWNER_FILE))
        moved = original.rename(self.root / "moved")
        original.symlink_to(backup, target_is_directory=True)
        for location in (original, moved):
            with self.subTest(location=location):
                paths = replace(self.paths, config_dir=moved / "config", data_dir=moved / "data",
                                state_dir=location / "state")
                engine = OksokoEngine(paths=paths, registry=AdapterRegistry([]))
                restarted = work.WorkService(ConversationService(engine), start=False)
                self.addCleanup(restarted.close)
                self.assertFalse(restarted._recover())
                for job_id, file in files.items():
                    with self.subTest(location=location, file=file.name):
                        relative = file.relative_to(original)
                        if location == original:
                            copy = backup / relative
                            self.assertEqual(copy.read_bytes(), b"keep")
                            shown = copy.parent.parent if file.name == "file.txt" else copy
                            self.assertEqual(restarted.get(job_id)["private_copy"], str(shown))
                        else:
                            self.assertFalse((moved / relative).exists())
                            self.assertIsNone(restarted.get(job_id)["private_copy"])

    def test_forget_waits_for_a_folder_only_work_submission(self):
        from oksoko.work import WorkService

        (self.project / "docs").mkdir()
        service = WorkService(ConversationService(self.engine), start=False)
        asked, forgotten = threading.Event(), []
        forget_thread = threading.Thread(target=lambda: forgotten.append(self.forget()))
        original_timestamp, original_admission = work._timestamp, self.store.project_admission

        def admission():
            if threading.current_thread() is forget_thread:
                asked.set()
            return original_admission()

        def inside_submission():
            # The submission holds the admission lock from its validation until its job is recorded.
            if forget_thread.ident is None:
                forget_thread.start()
                self.addCleanup(forget_thread.join, 5)
                self.assertTrue(asked.wait(5))
                forget_thread.join(0.3)
                self.assertTrue(forget_thread.is_alive())
            return original_timestamp()

        with patch.object(work, "_timestamp", inside_submission), \
                patch.object(self.store, "project_admission", admission):
            service.submit(None, {"text": "Summarize this subject", "mode": "analysis", "request_id": "folder-race",
                                  "folder": "demo/docs"})
            forget_thread.join(5)
        self.assertFalse(forget_thread.is_alive())
        self.assertEqual(forgotten[0]["status"], "blocked")
        self.assertTrue(any("job" in blocker.lower() for blocker in forgotten[0]["blockers"]))

    def restore_sessions(self):
        with self.store.read_transaction() as db:
            return [tuple(row) for row in db.execute(
                """SELECT status, restore_retired FROM sessions WHERE project_id = ?
                   AND provider = 'deliverable-restore' ORDER BY fencing_token""", (self.project_id,))]

    def test_completed_legacy_restore_does_not_block_rebind(self):
        checkout, _, apply = self.restore_fixture()
        self.refuse_apply("worker")
        apply()
        self.forget_restore_tracking()
        self.assertEqual(self.restore_sessions(), [("failed", 0), ("completed", 0)])
        self.replace_checkout(checkout)
        preview = self.engine.rebind_project(self.project)
        self.assertEqual((preview["can_rebind"], preview["blockers"]), (True, []))
        self.assertTrue(self.engine.rebind_project(self.project, confirm=True)["rebound"])
        self.assertEqual(self.engine.require_project(self.project).project_id, self.project_id)

    def test_legacy_restore_that_failed_last_still_blocks_rebind(self):
        checkout, _, apply = self.restore_fixture()
        apply()
        _, apply_second = self.restore_delivery("second-worker", "second.txt")
        self.interrupt_restore_receipt(apply_second)
        self.forget_restore_tracking()
        with self.store.transaction() as db:
            db.execute("UPDATE projects SET pending_restore_id = NULL")
        self.assertEqual(self.restore_sessions(), [("completed", 0), ("failed", 0)])
        checkout.rename(checkout.with_name("original-checkout"))
        self.project.mkdir(parents=True)
        preview = self.engine.rebind_project(self.project)
        self.assertEqual((preview["can_rebind"], preview["blockers"]), (False, ["unverified_restore_history"]))
        with self.assertRaisesRegex(ProjectIdentityError, "unverified_restore_history"):
            self.engine.rebind_project(self.project, confirm=True)

    def test_a_refused_apply_does_not_settle_an_older_restore(self):
        checkout, _, apply = self.restore_fixture()
        apply()
        _, apply_second = self.restore_delivery("second-worker", "second.txt")
        self.interrupt_restore_receipt(apply_second)
        self.forget_restore_tracking()
        with self.store.transaction() as db:
            db.execute("UPDATE projects SET pending_restore_id = NULL")
        # The journal leaves with the Git directory, while the registered project directory stays.
        shutil.copytree(checkout / ".git", self.root / "original-git", symlinks=True)
        shutil.rmtree(checkout / ".git" / ".oksoko-restore")
        self.assertFalse(git_utils.has_pending_restore(checkout))
        self.refuse_apply("worker")
        self.assertEqual(self.restore_sessions(), [("completed", 0), ("failed", 0), ("failed", 1)])
        self.replace_checkout(checkout)
        self.assertEqual(self.engine.rebind_project(self.project)["blockers"], ["unverified_restore_history"])

    def test_a_rolled_back_apply_does_not_settle_an_older_restore(self):
        checkout, _, apply = self.restore_fixture()
        apply()
        _, apply_second = self.restore_delivery("second-worker", "second.txt")
        self.interrupt_restore_receipt(apply_second)
        self.forget_restore_tracking()
        with self.store.transaction() as db:
            db.execute("UPDATE projects SET pending_restore_id = NULL")
        shutil.copytree(checkout / ".git", self.root / "original-git", symlinks=True)
        shutil.rmtree(checkout / ".git" / ".oksoko-restore")
        # This one records its own journal, fails at the first file and is rolled back.
        _, apply_third = self.restore_delivery("third-worker", "third.txt")
        pending = []

        def fail(*_args):
            pending.append(self.store.pending_restore_id(self.project_id))
            raise OSError("disk full")

        with patch.object(git_utils, "_restore_move", side_effect=fail), self.assertRaisesRegex(OSError, "disk full"):
            apply_third()
        self.assertRegex(pending[0], "[0-9a-f]{32}")
        self.assertIsNone(self.store.pending_restore_id(self.project_id))
        self.assertEqual(self.restore_sessions(), [("completed", 0), ("failed", 0), ("failed", 1)])
        self.replace_checkout(checkout)
        self.assertEqual(self.engine.rebind_project(self.project)["blockers"], ["unverified_restore_history"])

    def test_the_rollback_of_a_restore_from_an_older_version_settles_it(self):
        checkout, _, apply = self.restore_fixture()
        move = git_utils._restore_move

        def stop(root, source, target, *directories):
            if target.name == "committed":
                raise OSError("power failure")
            return move(root, source, target, *directories)

        # The process ends before the commit marker, and nothing is rolled back.
        with patch.object(git_utils, "_restore_move", side_effect=stop), \
                patch.object(git_utils, "_recover_restore", return_value=None), \
                self.assertRaisesRegex(OSError, "power failure"):
            apply()
        self.assertTrue(git_utils.has_pending_restore(checkout))
        plan_path = git_utils._restore_state_path(checkout) / "active" / "plan.json"
        plan = json.loads(plan_path.read_bytes())
        del plan["restore_id"]
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        with self.store.transaction() as db:
            db.execute("ALTER TABLE projects DROP COLUMN pending_restore_id")
        self.forget_restore_tracking()
        self.assertIsNotNone(self.store.pending_restore_id(self.project_id))
        # The next apply rolls the found journal back and then fails itself.
        with patch.object(git_utils, "_stage_restore", side_effect=OSError("disk full")), \
                self.assertRaisesRegex(OSError, "disk full"):
            apply()
        self.assertIsNone(self.store.pending_restore_id(self.project_id))
        self.assertEqual(self.restore_sessions(), [("failed", 1), ("failed", 1)])
        self.replace_checkout(checkout)
        self.assertEqual(self.engine.rebind_project(self.project)["blockers"], [])

    def test_a_found_journal_settles_only_the_session_that_wrote_it(self):
        checkout, _, apply = self.restore_fixture()
        original = self.file.read_bytes()
        move = git_utils._restore_move

        def stop(root, source, target, *directories):
            if target.name == "committed":
                raise OSError("power failure")
            return move(root, source, target, *directories)

        def interrupted():
            with patch.object(git_utils, "_restore_move", side_effect=stop), \
                    patch.object(git_utils, "_recover_restore", return_value=None), \
                    self.assertRaisesRegex(OSError, "power failure"):
                apply()

        interrupted()
        # The first journal leaves with its Git directory. An older version did not notice that.
        shutil.copytree(checkout / ".git", self.root / "original-git", symlinks=True)
        shutil.rmtree(checkout / ".git" / ".oksoko-restore")
        self.file.write_bytes(original)
        with self.store.transaction() as db:
            db.execute("UPDATE projects SET pending_restore_id = NULL")
        interrupted()
        with self.store.transaction() as db:
            db.execute("ALTER TABLE projects DROP COLUMN pending_restore_id")
        self.forget_restore_tracking()
        self.assertIsNotNone(self.store.pending_restore_id(self.project_id))
        # This one cannot recover the journal, so it belongs to the same open restore.
        with patch.object(git_utils, "_rollback_restore", side_effect=git_utils.GitError("changed")), \
                self.assertRaisesRegex(git_utils.GitError, "changed"):
            apply()
        self.assertEqual(self.restore_sessions(), [("failed", 0)] * 3)
        with patch.object(git_utils, "_stage_restore", side_effect=OSError("disk full")), \
                self.assertRaisesRegex(OSError, "disk full"):
            apply()
        self.assertIsNone(self.store.pending_restore_id(self.project_id))
        self.assertEqual(self.restore_sessions(), [("failed", 0)] + [("failed", 1)] * 3)
        self.replace_checkout(checkout)
        self.assertEqual(self.engine.rebind_project(self.project)["blockers"], ["unverified_restore_history"])

    def test_refused_apply_leaves_no_blocker_after_the_checkout_moves(self):
        checkout, _, _ = self.restore_fixture()
        self.refuse_apply("worker")
        self.assertEqual(self.restore_sessions(), [("failed", 1)])
        checkout.rename(checkout.with_name("moved-checkout"))
        self.assertEqual(self.forget(discard_deliverables=True)["status"], "forgotten")

    def test_interrupted_apply_is_not_settled(self):
        checkout, _, apply = self.restore_fixture()
        self.interrupt_restore_receipt(apply)
        self.assertEqual(self.restore_sessions(), [("failed", 0)])
        self.assertIsNotNone(self.store.pending_restore_id(self.project_id))
        self.assertTrue(git_utils.has_pending_restore(checkout))

    def test_settling_failure_keeps_the_original_error_and_releases_the_lease(self):
        self.restore_fixture()
        with patch.object(self.store, "settle_failed_restore", side_effect=ValueError("settling failed")):
            self.refuse_apply("worker")
        self.assertFalse(self.store.get_lease(self.project_id).active)
        self.assertEqual(self.restore_sessions(), [("failed", 2)])

    def killed_apply(self):
        """Leave the state of an apply whose process ended before it registered a journal."""
        session = self.store.create_director_session(self.project_id, "deliverable-restore", Mode.SOLO)
        self.assertEqual(self.restore_sessions()[-1][1], 2)
        self.end_owner(session)

    def test_an_apply_killed_before_its_journal_blocks_neither_rebind_nor_forget(self):
        checkout, _, _ = self.restore_fixture()
        self.killed_apply()
        self.replace_checkout(checkout)
        self.assertEqual(self.engine.rebind_project(self.project)["blockers"], [])
        self.assertTrue(self.engine.rebind_project(self.project, confirm=True)["rebound"])
        self.killed_apply()
        shutil.rmtree(checkout)
        result = self.forget(discard_deliverables=True)
        self.assertEqual((result["status"], result["abandoned_restore"]), ("forgotten", False))

    def test_a_restore_whose_checkout_is_gone_can_be_abandoned(self):
        checkout, _, apply = self.restore_fixture()
        session = self.store.create_director_session(self.project_id, "fixture", Mode.SOLO)
        task = self.task(session)
        self.store.release_session(session.session_id)
        self.interrupt_restore_receipt(apply)
        pending = self.store.pending_restore_id(self.project_id)
        # The journal is still in the registered directory, so it can be completed.
        with self.assertRaisesRegex(StoreError, "Complete it with deliverables apply") as raised:
            self.forget(discard_deliverables=True, abandon_restore=True)
        self.assertNotIn("--abandon-restore", str(raised.exception))
        # A deleted directory could pass its inode on to the new one.
        checkout.rename(checkout.with_name("original-checkout"))
        with self.assertRaisesRegex(StoreError, "add --abandon-restore"):
            self.forget(discard_deliverables=True)
        self.project.mkdir(parents=True)
        with self.assertRaisesRegex(ProjectIdentityError, "pending_restore_journal.*--abandon-restore"):
            self.engine.rebind_project(self.project, confirm=True)
        # It bypasses no other blocker.
        blocked = self.forget(discard_deliverables=True, abandon_restore=True)
        self.assertEqual((blocked["status"], blocked["blockers"]), ("blocked", ["queued_task"]))
        self.assertEqual(self.store.pending_restore_id(self.project_id), pending)
        self.engine.cancel_task(task.task_id, project_path=self.project)
        with redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(main(["forget", self.project_id, "--confirm", "--discard-deliverables", "--abandon-restore"],
                                  engine=self.engine), 0)
        self.assertIn("Its interrupted restore was given up.", stdout.getvalue())
        with self.store.read_transaction() as db:
            self.assertEqual(tuple(db.execute(
                """SELECT pending_restore_id, pending_restore_task_id, pending_restore_manifest_sha256
                   FROM projects WHERE project_id = ?""", (self.project_id,)).fetchone()), (None, None, None))
        self.assertEqual(self.store.list_events(event_type="project.forgotten")[0]["payload"]["abandoned_restore"], pending)
        self.assertNotEqual(self.engine.init_project(self.project).project_id, self.project_id)

    def test_a_later_repository_inside_the_project_does_not_hide_a_journal(self):
        checkout, _, apply = self.restore_fixture()
        self.interrupt_restore_receipt(apply)
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True, capture_output=True)
        self.assertFalse(git_utils.has_pending_restore(self.project))
        with self.assertRaisesRegex(StoreError, "Complete it with deliverables apply") as raised:
            self.forget(discard_deliverables=True, abandon_restore=True)
        self.assertNotIn("--abandon-restore", str(raised.exception))
        # The journal of another restore in a repository around the project is not its own.
        active = git_utils._restore_state_path(checkout) / "active"
        plan = json.loads((active / "plan.json").read_bytes())
        plan["restore_id"] = "0" * 32
        plan["application"]["project_id"] = "another-project"
        (active / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        # The directory that is still there can hold half restored files, so it has to leave first.
        with self.assertRaisesRegex(StoreError, "move or rename the directory"):
            self.forget(abandon_restore=True)
        self.project.rename(self.project.with_name("kept"))
        self.project.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True, capture_output=True)
        self.assertEqual(self.forget(abandon_restore=True)["blockers"], ["deliverable"])
        (active / "plan.json").unlink()
        self.assertEqual(self.forget(abandon_restore=True)["blockers"], ["deliverable"])
        if os.name != "nt":
            (checkout / ".git").chmod(0)
            self.addCleanup((checkout / ".git").chmod, 0o700)
        self.assertEqual(self.forget(discard_deliverables=True, abandon_restore=True)["status"], "forgotten")

    def test_a_later_repository_does_not_hide_a_journal_from_before_pending_ids(self):
        checkout, _, apply = self.restore_fixture()
        self.interrupt_restore_receipt(apply)
        with self.store.transaction() as tx:
            tx.execute("UPDATE projects SET pending_restore_id = NULL WHERE project_id = ?", (self.project_id,))
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True, capture_output=True)
        saved = git_utils._restore_state_path(checkout) / "active/plan.json"
        plan = json.loads(saved.read_bytes())
        del plan["restore_id"]
        saved.write_text(json.dumps(plan), encoding="utf-8")
        for abandon in (False, True):
            with self.subTest(abandon=abandon), self.assertRaisesRegex(StoreError, "Complete it with deliverables apply"):
                self.forget(discard_deliverables=True, abandon_restore=abandon)
        self.assertIn("pending_restore_journal", self.store.inspect_project_rebind(self.project)["blockers"])
        plan["application"]["project_id"] = "another-project"
        saved.write_text(json.dumps(plan), encoding="utf-8")
        self.assertNotIn("pending_restore_journal", self.store.inspect_project_rebind(self.project)["blockers"])
        self.assertEqual(self.forget(discard_deliverables=True)["status"], "forgotten")

    def test_the_journal_of_a_deleted_subdirectory_is_named_and_can_be_moved_away(self):
        checkout, _, apply = self.restore_fixture()
        self.interrupt_restore_receipt(apply)
        journal = git_utils._restore_state_path(checkout) / "active"
        # Outside its path it counts as deleted, and the next directory cannot get its inode number.
        self.project.rename(self.root / "deleted-project")
        for replace in (lambda: None, self.project.mkdir):
            replace()
            with self.assertRaises(StoreError) as raised:
                self.forget(discard_deliverables=True, abandon_restore=True)
            self.assertIn(f"first move its journal {journal} to another place, then add --abandon-restore",
                          str(raised.exception))
        journal.rename(self.root / "saved-journal")
        self.assertEqual(self.forget(discard_deliverables=True, abandon_restore=True)["status"], "forgotten")
        self.assertTrue((self.root / "saved-journal/plan.json").is_file())

    def test_the_journal_of_another_project_does_not_keep_a_deleted_subdirectory(self):
        checkout, _, apply = self.restore_fixture()
        self.interrupt_restore_receipt(apply)
        saved = git_utils._restore_state_path(checkout) / "active/plan.json"
        plan = json.loads(saved.read_bytes())
        shutil.rmtree(self.project)

        def forget(abandon=True, **changes):
            saved.write_text(json.dumps(plan | changes), encoding="utf-8")
            return self.forget(discard_deliverables=True, abandon_restore=abandon)

        other = {"application": {**plan["application"], "project_id": "another-project"}}
        for changes in ({"restore_id": "0" * 32}, other, {"restore_id": "0" * 32, "application": None}):
            with self.subTest(changes=changes), self.assertRaisesRegex(StoreError, "first move its journal"):
                forget(**changes)  # It names this project or this restore, or nothing.
        with self.assertRaises(StoreError) as raised:
            forget(False, restore_id="0" * 32, **other)
        self.assertNotIn("move its journal", str(raised.exception))
        self.assertIn("add --abandon-restore", str(raised.exception))
        self.assertEqual(forget(restore_id="0" * 32, **other)["status"], "forgotten")
        self.assertTrue(saved.is_file())

    def test_a_journal_at_the_older_place_of_a_checkout_without_git_is_found(self):
        checkout, _, apply = self.restore_fixture()
        self.interrupt_restore_receipt(apply)
        pending = self.store.pending_restore_id(self.project_id)
        # A linked checkout that lost its .git file during the restore can still hold its journal there.
        (checkout / ".git" / ".oksoko-restore").rename(checkout / ".oksoko-restore")
        shutil.move(checkout / ".git", self.root / "original-git")
        saved = (checkout / ".oksoko-restore/active/plan.json").read_bytes()
        plan = json.loads(saved)
        other = json.dumps({**plan, "restore_id": "0" * 32,
                            "application": {**plan["application"], "project_id": "another-project"}}).encode()
        # Above the project only one that belongs to it counts. In the project itself, any that names no other one.
        for place, content, counts in ((checkout, saved, True), (checkout, other, False), (checkout, None, False),
                                       (self.project, saved, True), (self.project, other, False),
                                       (self.project, None, True)):
            if not (place / ".oksoko-restore").exists():
                (self.project if place == checkout else checkout).joinpath(".oksoko-restore").rename(
                    place / ".oksoko-restore")
            journal = place / ".oksoko-restore/active"
            (journal / "plan.json").unlink(missing_ok=True)
            if content is not None:
                (journal / "plan.json").write_bytes(content)
            with self.subTest(place=place.name, content=content and content[:20], counts=counts):
                self.assertEqual(git_utils.inspect_restore_journals(self.project, pending, project_id=self.project_id),
                                 (False, [journal] if counts else []))
        self.assertTrue(git_utils.has_pending_restore(self.project))
        with self.assertRaisesRegex(StoreError, "Complete it with deliverables apply"):
            self.forget(discard_deliverables=True, abandon_restore=True)
        journal.parent.rename(self.root / "saved-journal")
        (self.project / ".oksoko-restore").write_bytes(git_utils._RESTORE_DOWNGRADE_MARKER)
        self.assertEqual(git_utils.inspect_restore_journals(self.project, pending, project_id=self.project_id),
                         (False, []))
        with self.assertRaisesRegex(StoreError, "Put its .git directory back"):  # The project directory is still there.
            self.forget(discard_deliverables=True, abandon_restore=True)
        self.project.rename(self.root / "kept")
        self.assertEqual(self.forget(discard_deliverables=True, abandon_restore=True)["status"], "forgotten")

    def test_a_journal_that_waits_for_the_database_cannot_be_abandoned(self):
        checkout, _, apply = self.restore_fixture()
        _, apply_second = self.restore_delivery("second-worker", "second.txt")
        set_pending = StateStore.set_pending_restore

        def stop(store, session, expected, restore_id, **kwargs):
            if restore_id is None:
                raise KeyboardInterrupt
            return set_pending(store, session, expected, restore_id, **kwargs)

        for name, run, failure in (("retired", apply_second, OSError("disk full")), ("committed", apply, None)):
            with self.subTest(name=name):
                move = {"side_effect": failure} if failure else {"wraps": git_utils._restore_move}
                with patch.object(StateStore, "set_pending_restore", stop), \
                        patch.object(git_utils, "_restore_move", **move), self.assertRaises(KeyboardInterrupt):
                    run()
                state = git_utils._restore_state_path(checkout)
                self.assertTrue((state / f"{name}-{self.store.pending_restore_id(self.project_id)}").is_dir())
                self.assertFalse((state / "active").exists())
                with self.assertRaisesRegex(StoreError, "Complete it with deliverables apply") as raised:
                    self.forget(discard_deliverables=True, abandon_restore=True)
                self.assertNotIn("--abandon-restore", str(raised.exception))
                run()  # The next apply completes it.
                self.assertIsNone(self.store.pending_restore_id(self.project_id))
        result = self.forget(discard_deliverables=True, abandon_restore=True)
        self.assertEqual((result["status"], result["abandoned_restore"]), ("forgotten", False))

    def test_a_journal_of_an_older_version_without_a_pending_id_is_settled_by_its_rollback(self):
        for legacy in (True, False):
            with self.subTest(legacy=legacy):
                if legacy:
                    checkout, _, apply = self.restore_fixture()
                else:
                    _, apply = self.restore_delivery("later", "later.txt")
                move = git_utils._restore_move

                def stop(root, source, target, *directories):
                    if target.name == "committed":
                        raise OSError("power failure")
                    return move(root, source, target, *directories)

                with patch.object(git_utils, "_restore_move", side_effect=stop), \
                        patch.object(git_utils, "_recover_restore", return_value=None), \
                        self.assertRaisesRegex(OSError, "power failure"):
                    apply()
                path = git_utils._restore_state_path(checkout) / "active" / "plan.json"
                if legacy:
                    plan = json.loads(path.read_bytes())
                    del plan["restore_id"]
                    path.write_text(json.dumps(plan), encoding="utf-8")
                # An older version did not record the ID, for example because the checkout was not mounted.
                with self.store.transaction() as db:
                    db.execute("UPDATE projects SET pending_restore_id = NULL, pending_restore_task_id = NULL")
                    db.execute("UPDATE sessions SET restore_id = NULL WHERE provider = 'deliverable-restore'")
                if legacy:
                    self.killed_apply()  # It never got as far as the journal, so that is not its own.
                with patch.object(git_utils, "_stage_restore", side_effect=OSError("disk full")), \
                        self.assertRaisesRegex(OSError, "disk full"):
                    apply()
                self.assertFalse(git_utils.has_pending_restore(checkout))
                self.assertIsNone(self.store.pending_restore_id(self.project_id))
                self.assertNotIn(0, [retired for _, retired in self.restore_sessions()])
        self.replace_checkout(checkout)
        self.assertEqual(self.engine.rebind_project(self.project)["blockers"], [])

    def test_the_rollback_of_an_own_unregistered_journal_settles_no_older_restore(self):
        checkout, _, apply = self.restore_fixture()
        self.interrupt_restore_receipt(apply)
        with self.store.transaction() as db:
            db.execute("UPDATE projects SET pending_restore_id = NULL, pending_restore_task_id = NULL")
            db.execute("UPDATE sessions SET restore_id = NULL WHERE provider = 'deliverable-restore'")
        shutil.copytree(checkout / ".git", self.root / "original-git", symlinks=True)
        shutil.rmtree(checkout / ".git" / ".oksoko-restore")
        _, apply_second = self.restore_delivery("second-worker", "second.txt")
        with patch.object(StateStore, "set_pending_restore", side_effect=StoreError("locked")), \
                self.assertRaisesRegex(StoreError, "locked"):
            apply_second()
        self.assertEqual(self.restore_sessions(), [("failed", 0), ("failed", 1)])

    def test_an_unproven_older_restore_can_be_abandoned(self):
        checkout, _, apply = self.restore_fixture()
        self.interrupt_restore_receipt(apply)
        with self.store.transaction() as db:
            db.execute("UPDATE projects SET pending_restore_id = NULL")
        shutil.rmtree(checkout)
        with self.assertRaisesRegex(StoreError, "add --abandon-restore"):
            self.forget(discard_deliverables=True)
        self.assertTrue(self.forget(discard_deliverables=True, abandon_restore=True)["abandoned_restore"])
        self.assertEqual(self.store.list_events(event_type="project.forgotten")[0]["payload"]["abandoned_restore"],
                         "unidentified")

    def test_a_restore_is_not_abandoned_while_its_directory_is_still_there(self):
        checkout, _, apply = self.restore_fixture()
        self.interrupt_restore_receipt(apply)
        pending = self.store.pending_restore_id(self.project_id)
        # The owner moves the Git directory away for a moment. The files of the project can be half restored.
        (checkout / ".git").rename(self.root / "saved-git")
        with closing(self.store._connect()) as db:
            identity, = db.execute("SELECT directory_identity FROM projects").fetchone()
        # Older versions recorded no identity of the directory or no ID of the restore.
        for recorded, known in ((pending, None), (pending, identity), (None, identity)):
            with self.store.transaction() as db:
                db.execute("UPDATE projects SET pending_restore_id = ?, directory_identity = ?", (recorded, known))
            for abandon in (False, True):
                with self.subTest(recorded=recorded, known=known, abandon=abandon), \
                        self.assertRaises(StoreError) as raised:
                    self.forget(discard_deliverables=True, abandon_restore=abandon)
                self.assertIn("Put its .git directory back first. If nothing in the directory is needed for the "
                              "restore any more, move or rename the directory", str(raised.exception))
        self.assertIsNotNone(self.store.get_project(self.project_id))
        self.project.rename(self.root / "kept")
        result = self.forget(discard_deliverables=True, abandon_restore=True)
        self.assertEqual((result["status"], result["abandoned_restore"]), ("forgotten", True))
        self.assertEqual(self.store.list_events(event_type="project.forgotten")[0]["payload"]["abandoned_restore"],
                         "unidentified")

    @unittest.skipIf(os.name == "nt", "symlinks need a privilege on Windows")
    def test_a_restore_whose_project_became_a_symlink_loop_counts_as_missing(self):
        checkout, _, apply = self.restore_fixture()
        self.interrupt_restore_receipt(apply)
        journal = git_utils._restore_state_path(checkout) / "active"
        self.project.rename(self.root / "original")
        self.project.symlink_to(self.project, target_is_directory=True)
        with self.assertRaisesRegex(StoreError, f"first move its journal {journal}"):  # The repository above counts.
            self.forget(discard_deliverables=True, abandon_restore=True)
        journal.rename(self.root / "saved-journal")
        with self.assertRaisesRegex(StoreError, "add --abandon-restore"):  # So does the recorded restore.
            self.forget(discard_deliverables=True)
        self.assertNotIn("restore_journal_unverified", self.engine.rebind_project(self.project)["blockers"])
        self.assertTrue(self.forget(discard_deliverables=True, abandon_restore=True)["abandoned_restore"])

    def test_forget_reconciles_a_dead_owner_when_the_checkout_is_gone(self):
        session = self.store.create_director_session(self.project_id, "fixture", Mode.SOLO)
        task = self.task(session)
        with self.store.transaction() as db:
            db.execute("UPDATE tasks SET status = 'running' WHERE task_id = ?", (task.task_id,))
        shutil.rmtree(self.project)
        self.assertEqual(self.forget()["blockers"], ["lease", "running_task"])
        with self.store.transaction() as db:
            db.execute("UPDATE sessions SET owner_pid = 999999999, owner_start_id = 'gone' WHERE session_id = ?",
                       (session.session_id,))
            db.execute("UPDATE leases SET owner_pid = 999999999, owner_start_id = 'gone', pid = 999999999 "
                       "WHERE session_id = ?", (session.session_id,))
        # A safely replayable task returns to the queue. The owner can cancel it without the checkout.
        self.assertEqual(self.forget()["blockers"], ["queued_task"])
        self.assertFalse(self.store.get_lease(self.project_id).active)
        self.engine.cancel_task(task.task_id, project_path=self.project)
        self.assertEqual(self.forget()["status"], "forgotten")

    def end_owner(self, session):
        with self.store.transaction() as db:
            db.execute("UPDATE sessions SET owner_pid = 999999999, owner_start_id = 'gone' WHERE session_id = ?",
                       (session.session_id,))
            db.execute("UPDATE leases SET owner_pid = 999999999, owner_start_id = 'gone', pid = 999999999 "
                       "WHERE session_id = ?", (session.session_id,))

    def test_rebind_releases_the_lease_of_a_dead_owner(self):
        other = self.root / "checkouts" / "other"
        other.mkdir()
        other_id = self.engine.init_project(other).project_id
        for project_id, options in ((self.project_id, {}), (other_id, {"source_id": self.project_id})):
            with self.subTest(source=bool(options)):
                session = self.store.create_director_session(project_id, "fixture", Mode.SOLO)
                task = self.task(session, project_id, **options)
                with self.store.transaction() as db:
                    db.execute("UPDATE tasks SET status = 'running' WHERE task_id = ?", (task.task_id,))
                self.replace_checkout(self.project)
                self.assertEqual(self.engine.rebind_project(self.project)["blockers"], ["active_lease"])
                with self.assertRaisesRegex(ProjectIdentityError, "active_lease"):
                    self.engine.rebind_project(self.project, confirm=True)
                self.end_owner(session)
                preview = self.engine.rebind_project(self.project)
                self.assertEqual((preview["can_rebind"], preview["blockers"]), (True, []))
                self.assertTrue(self.store.get_lease(project_id).active)  # The preview changes nothing.
                rebound = self.engine.rebind_project(self.project, confirm=True)
                self.assertTrue(rebound["rebound"])
                # The preview names the interrupted task that the confirmed command makes ready to resume.
                own = int(not options)
                counts = [(item["waiting_tasks_count"], item["running_tasks_count"]) for item in (preview, rebound)]
                self.assertEqual(counts, [(1 - own, own), (1, 0)])
                self.assertFalse(self.store.get_lease(project_id).active)
                shutil.rmtree(self.project.with_name("original-checkout"))

    def test_rebind_waits_for_a_queued_panel_job(self):
        self.replace_checkout(self.project)
        for project_id in (self.project_id, None):
            activity = self.store.start_project_activity(None, "panel_job")
            with self.store.transaction() as db:
                db.execute("UPDATE project_activities SET project_id = ? WHERE activity_id = ?", (project_id, activity))
            with self.subTest(project_id=project_id):
                self.assertEqual(self.store.inspect_project_rebind(self.project)["blockers"], ["panel_job"])
                with self.assertRaisesRegex(ProjectIdentityError, "panel_job"):
                    self.store.rebind_project_directory(self.project)
            self.store.finish_project_activity(activity)
        # The entry of a panel that is gone does not count.
        self.store.start_project_activity(None, "panel_job")
        with patch.object(self.store, "process_gone", return_value=True):
            self.assertTrue(self.store.rebind_project_directory(self.project)["rebound"])

    def test_rebind_cancels_reserved_jobs_and_waits_for_running_ones(self):
        scope = dict(project_id=self.project_id, owner_fingerprint="f" * 64, worker_profile="codex")
        jobs = [self.store.reserve_external_job(**scope, request_id=f"r{n}", request_sha256="1" * 64)["job_id"]
                for n in range(2)]
        self.assertTrue(self.store.claim_external_job(**scope, job_id=jobs[0], request_sha256="1" * 64)[1])
        self.replace_checkout(self.project)
        preview = self.engine.rebind_project(self.project)
        self.assertEqual((preview["blockers"], preview["reserved_jobs_count"]), (["external_job"], 1))
        with self.assertRaisesRegex(ProjectIdentityError, "external_job"):
            self.engine.rebind_project(self.project, confirm=True)
        self.assertEqual(self.store.get_external_job_receipt(**scope, job_id=jobs[1])["status"], "reserved")
        self.store.finish_external_job(job_id=jobs[0], status=TaskStatus.FAILED)
        self.assertTrue(self.engine.rebind_project(self.project)["can_rebind"])
        self.assertTrue(self.engine.rebind_project(self.project, confirm=True)["rebound"])
        # The supervisor of the old reservation finds nothing to start in the new directory.
        receipt, claimed = self.store.claim_external_job(**scope, job_id=jobs[1], request_sha256="1" * 64)
        self.assertEqual((receipt["status"], claimed), ("canceled", False))

    def test_forget_cancels_a_reservation_only_if_nobody_else_can(self):
        scope = dict(project_id=self.project_id, owner_fingerprint="f" * 64, worker_profile="codex")
        job = self.store.reserve_external_job(**scope, request_id="r", request_sha256="1" * 64)["job_id"]
        self.assertEqual(self.forget()["blockers"], ["external_job"])
        shutil.rmtree(self.project)
        self.assertEqual(self.forget()["status"], "forgotten")
        self.assertEqual(self.store.get_external_job_receipt(**scope, job_id=job)["status"], "canceled")

    def test_rebind_waits_for_shared_and_telegram_jobs(self):
        self.replace_checkout(self.project)
        for folder, name, table, columns, values, label in (
            (self.engine.paths.data_dir / "conversations", "history.db", "panel_work",
             "status, owner_project_id, chat_workspace_id, context, folder", ("scheduled", self.project_id, None, None, None),
             "work_job"),
            (self.engine.paths.state_dir / "telegram", "bot.db", "jobs", "status, project_id, project_path",
             ("queued", self.project_id, str(self.project)), "telegram_job"),
        ):
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            with closing(sqlite3.connect(folder / name)) as db, db:
                db.execute(f"CREATE TABLE {table} ({columns})")
                db.execute(f"INSERT INTO {table} VALUES ({', '.join('?' * len(values))})", values)
            (folder / name).chmod(0o600)
            for status in (values[0], "running", "paused_quota"):  # The owner can still resume a paused job.
                with closing(sqlite3.connect(folder / name)) as db, db:
                    db.execute(f"UPDATE {table} SET status = ?", (status,))
                with self.subTest(label=label, status=status):
                    self.assertEqual(self.engine.rebind_project(self.project)["blockers"], [label])
                    self.assertEqual(self.engine.forget_project(self.project_id, confirm=True)["blockers"], [label])
                    with self.assertRaisesRegex(ProjectIdentityError, label):
                        self.engine.rebind_project(self.project, confirm=True)
            with closing(sqlite3.connect(folder / name)) as db, db:
                db.execute(f"UPDATE {table} SET status = 'canceled'")
        self.assertTrue(self.engine.rebind_project(self.project, confirm=True)["rebound"])

    def test_cancel_hint_is_literal_in_its_shell(self):
        self.assertEqual(_cancel_hint("/a b/$c", windows=False), ": oksoko --project '/a b/$c' cancel TASK_ID")
        self.assertEqual(_cancel_hint(r"C:\R&D\it's", windows=True),
                         r" (in PowerShell): oksoko --project 'C:\R&D\it''s' cancel TASK_ID")

    def test_forget_explains_how_to_clear_waiting_tasks(self):
        session = self.store.create_director_session(self.project_id, "fixture", Mode.SOLO)
        task = self.task(session)
        self.store.release_session(session.session_id)
        spaced = self.project.with_name("a checkout")
        self.project.rename(spaced)
        with self.store.transaction() as db:
            db.execute("UPDATE projects SET canonical_path = ? WHERE project_id = ?", (str(spaced), self.project_id))
        for status, blocker in (("pending", "queued_task"), ("paused_quota", "paused_quota_task"), ("blocked", "blocked_task")):
            with self.subTest(status=status), redirect_stdout(io.StringIO()) as stdout:
                with self.store.transaction() as db:
                    db.execute("UPDATE tasks SET status = ? WHERE task_id = ?", (status, task.task_id))
                self.assertEqual([item.task_id for item in self.store.iter_resume_candidates(self.project_id)], [task.task_id])
                self.assertEqual(main(["forget", self.project_id, "--confirm"], engine=self.engine), 1)
                self.assertIn(f"blocked by {blocker}.", stdout.getvalue())
                self.assertIn(f"oksoko --project '{spaced}' cancel TASK_ID", stdout.getvalue())
                self.assertIn(f"Tasks: {task.task_id} ({status})\n", stdout.getvalue())
                self.assertEqual(self.forget()["waiting_tasks"], [{"task_id": task.task_id, "status": status}])
        self.engine.cancel_task(task.task_id, project_path=spaced)
        self.assertEqual(self.forget()["status"], "forgotten")

    def test_forget_names_every_waiting_task(self):
        session = self.store.create_director_session(self.project_id, "fixture", Mode.SOLO)
        tasks = [self.task(session) for _ in range(21)]
        self.store.release_session(session.session_id)
        with redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(main(["forget", self.project_id, "--confirm"], engine=self.engine), 1)
        named = {task["task_id"] for task in self.forget()["waiting_tasks"]}
        self.assertEqual(named, {task.task_id for task in tasks})
        line = next(line for line in stdout.getvalue().splitlines() if line.startswith("Tasks: "))
        self.assertEqual(set(line.removeprefix("Tasks: ").split(", ")), {f"{task_id} (pending)" for task_id in named})

    def test_queued_task_can_be_canceled_after_the_checkout_is_gone(self):
        session = self.store.create_director_session(self.project_id, "fixture", Mode.SOLO)
        task = self.task(session)
        self.store.release_session(session.session_id)

        def cancel(path):
            with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()):
                return main(["--project", str(path), "--json", "cancel", task.task_id], engine=self.engine), stdout.getvalue()

        shutil.rmtree(self.project)
        self.assertEqual(self.forget()["blockers"], ["queued_task"])
        self.assertEqual(cancel(self.root / "unregistered")[0], 1)
        self.assertEqual(self.store.get_task(task.task_id).status, TaskStatus.PENDING)
        rc, stdout = cancel(self.project)
        self.assertEqual((rc, json.loads(stdout)["status"]), (0, "canceled"))
        self.assertEqual(self.forget()["status"], "forgotten")

    def telegram_job(self, status="paused_quota"):
        """A bot with one job whose task waits for quota, on the real command line."""
        def cli(argv):
            with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
                code = main(argv, engine=self.engine)
            return subprocess.CompletedProcess(argv, code, stdout.getvalue(), stderr.getvalue())

        store = telegram_bot.BotStore(self.paths.state_dir / "telegram" / "bot.db")
        self.addCleanup(store.close)
        self.clock = 1000.0
        bot = telegram_bot.Bot(
            telegram.FakeApi(), telegram_bot.BotConfig(telegram.TOKEN, telegram.OWNER), store,
            self.paths.state_dir / "telegram" / "jobs", projects=lambda: [], project_identity=lambda project: None,
            sensitive_excludes=lambda: [], launcher=None, cli=cli, clock=lambda: self.clock, log=lambda text: None)
        job = store.add_job(telegram.OWNER, str(self.project), "demo", "Fixture task", 1.0, project_id=self.project_id)
        session = self.store.create_director_session(self.project_id, "fixture", Mode.SOLO)
        task = self.task(session)
        self.store.release_session(session.session_id)
        with self.store.transaction() as db:
            db.execute("UPDATE tasks SET status = 'paused_quota', idempotency_key = ? WHERE task_id = ?",
                       (store.job(job)["idempotency_key"], task.task_id))
        store.update_job(job, status=status, task_id=task.task_id, started_at=1.0)
        return bot, store, job, task

    def test_a_paused_telegram_job_ends_after_the_checkout_is_gone(self):
        bot, store, job, task = self.telegram_job()
        shutil.rmtree(self.project)
        self.assertEqual(self.forget()["blockers"], ["paused_quota_task", "telegram_job"])
        bot._stop_job(telegram.OWNER, job)
        self.assertEqual(store.job(job)["status"], "canceled")
        self.assertEqual(self.store.get_task(task.task_id).status, TaskStatus.CANCELED)
        self.assertEqual(self.forget()["status"], "forgotten")

    def test_telegram_notices_a_task_that_was_canceled_without_its_checkout(self):
        bot, store, job, task = self.telegram_job()
        original = self.project.rename(self.project.with_name("original"))
        self.project.mkdir()
        self.engine.cancel_task(task.task_id, project_path=self.project)
        self.assertEqual(self.engine.rebind_project(self.project)["blockers"], ["telegram_job"])
        bot._reconcile_job(store.job(job), self.clock)
        self.assertEqual(store.job(job)["status"], "canceled")
        self.assertTrue(self.engine.rebind_project(self.project)["can_rebind"])
        # Another path, key or project does not reach the task.
        key = store.job(job)["idempotency_key"]
        found = self.engine.get_task_status(self.project, key, task_id=task.task_id)["task"]
        self.assertEqual((found["task_id"], found["status"]), (task.task_id, "canceled"))
        for path, request in ((original, key), (self.project, "another"), (self.root, key)):
            with self.subTest(path=path.name, request=request), self.assertRaises(StoreError):
                self.engine.get_task_status(path, request, task_id=task.task_id)
        with self.assertRaises(StoreError):  # Without the task ID nothing names the old registration.
            self.engine.get_task_status(self.project, key)

    def test_a_telegram_job_of_another_project_does_not_block_this_one(self):
        def blocks(path, owner=None):
            return _telegram_job_blocks_project({"project_id": owner, "project_path": str(path)}, self.project_id, self.project)

        other = self.root / "elsewhere"
        other.mkdir()
        self.assertTrue(blocks(other, self.project_id))
        self.assertTrue(blocks(self.project, "another"))
        self.assertFalse(blocks(other))
        self.assertFalse(blocks(self.root / "missing", "another"))
        # Python 3.11 and 3.12 raise a RuntimeError for a symlink loop.
        for error in (PermissionError(errno.EACCES, "fixture"), OSError(errno.ELOOP, "fixture"), RuntimeError("Symlink loop")):
            with self.subTest(error=error), patch.object(Path, "resolve", side_effect=error):
                self.assertEqual((blocks(other), blocks(other, self.project_id), blocks(self.project)), (False, True, True))

    def test_rebind_waits_for_shared_jobs_that_continue_when_the_panel_starts(self):
        self.replace_checkout(self.project)
        folder = self.engine.paths.data_dir / "conversations"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        columns = ("status", "phase", "error", "owner_project_id", "chat_workspace_id", "context", "folder")
        with closing(sqlite3.connect(folder / "history.db")) as db, db:
            db.execute(f"CREATE TABLE panel_work ({', '.join(columns)})")
        (folder / "history.db").chmod(0o600)
        for status, phase, error, waits in (
            ("interrupted", "answer", None, True), ("interrupted", None, "fixture", False),
            ("needs_review", "answer", work._RECOVERY_RUNNING, True), ("needs_review", "answer", work._RECOVERY_CANCELING, True),
            ("needs_review", "answer", work._RECOVERY_REVIEW, False), ("failed", "answer", None, False),
        ):
            with closing(sqlite3.connect(folder / "history.db")) as db, db:
                db.execute("DELETE FROM panel_work")
                db.execute("INSERT INTO panel_work VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (status, phase, error, self.project_id, self.project_id, "", "null"))
            with self.subTest(status=status, phase=phase, error=error):
                self.assertEqual(self.engine.rebind_project(self.project)["blockers"], ["work_job"] if waits else [])
                self.assertEqual(self.engine._queued_job_blockers(self.project_id, self.project, forgetting=True), [])

    def test_only_forgetting_waits_for_the_chat_context_of_another_job(self):
        def blocks(context, *, forgetting):
            job = {"owner_project_id": "another", "chat_workspace_id": None, "context": context, "folder": None}
            return work_job_blocks_project(job, self.project_id, self.project, forgetting=forgetting)

        self.assertTrue(blocks("An earlier answer", forgetting=True))
        self.assertFalse(blocks("An earlier answer", forgetting=False))
        self.assertFalse(blocks("", forgetting=True))

    @unittest.skipIf(os.name == "nt", "symlinks need a privilege on Windows")
    def test_a_telegram_job_behind_a_symlink_loop_does_not_stop_a_rebind(self):
        _, store, job, _ = self.telegram_job()
        loop = self.root / "loop"
        loop.symlink_to(loop)
        for owner in ("another", None):
            with store.conn:
                store.conn.execute("UPDATE jobs SET project_path = ?, project_id = ? WHERE id = ?", (str(loop), owner, job))
            with self.subTest(owner=owner):
                self.assertNotIn("telegram_job", self.engine.rebind_project(self.project)["blockers"])
        with store.conn:
            store.conn.execute("UPDATE jobs SET project_path = ? WHERE id = ?", (str(self.project), job))
        self.project.rename(self.project.with_name("original"))
        self.project.symlink_to(self.project)
        self.assertEqual(self.engine._queued_job_blockers(self.project_id, self.project), ["telegram_job"])

    def test_task_status_accepts_the_task_id_alone_after_the_checkout_is_gone(self):
        _, store, job, task = self.telegram_job()
        session = self.store.create_director_session(self.project_id, "fixture", Mode.SOLO)
        named = self.task(session)

        def status(request):
            with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()):
                code = main(["--project", str(self.project), "--json", "task-status", request], engine=self.engine)
            return code, json.loads(stdout.getvalue())

        for change in (lambda: shutil.rmtree(self.project), self.project.mkdir):
            change()
            with self.subTest(present=self.project.exists()):
                code, data = status(task.task_id)
                self.assertEqual((code, data["task"]["task_id"], data["task"]["status"]), (0, task.task_id, "paused_quota"))
                self.assertEqual(status("tsk-000000000000")[0], 1)
                code, data = status(store.job(job)["idempotency_key"])
                self.assertEqual((code, data["task"]["task_id"]), (0, task.task_id))
                # The new directory can get the inode of the old one. The registration is then the current one.
                self.assertIsNone(status("unknown-key")[1]["task"])
        # A request key that looks like the ID of another task keeps its meaning.
        with self.store.transaction() as db:
            db.execute("UPDATE tasks SET idempotency_key = ? WHERE task_id = ?", (task.task_id, named.task_id))
        for change in (lambda: None, lambda: shutil.rmtree(self.project)):
            change()
            with self.subTest(present=self.project.exists()):
                code, data = status(task.task_id)
                self.assertEqual((code, data["task"]["task_id"]), (0, named.task_id))
                self.assertEqual(status(named.task_id)[1]["task"]["task_id"], named.task_id)

    @unittest.skipIf(os.name == "nt", "symlinks need a privilege on Windows")
    def test_task_status_finds_a_task_behind_a_link_in_place_of_its_checkout(self):
        _, store, job, task = self.telegram_job()
        self.project.rename(self.project.with_name("original"))
        for target in (self.root, self.root / "missing", self.project):
            self.project.symlink_to(target, target_is_directory=True)
            command = ["--project", str(self.project), "--json", "task-status"]
            argv = [*command, store.job(job)["idempotency_key"]]
            for request in ([*argv, "--task-id", task.task_id], argv, [*command, task.task_id]):
                with self.subTest(target=target.name, request=request[4:]), \
                        redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()):
                    self.assertEqual(main(request, engine=self.engine), 0)
                    self.assertEqual(json.loads(stdout.getvalue())["task"]["status"], "paused_quota")
            with self.subTest(target=target.name, other="tsk-000000000000"), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(main([*argv, "--task-id", "tsk-000000000000"], engine=self.engine), 1)
            self.project.unlink()

    @unittest.skipIf(os.name == "nt", "symlinks need a privilege on Windows")
    def test_task_status_prefers_the_registration_of_the_exact_path(self):
        _, store, job, task = self.telegram_job()
        key = store.job(job)["idempotency_key"]
        (self.root / "another").mkdir()
        other = self.engine.init_project(self.root / "another", allowed_providers=["fixture"])
        session = self.store.create_director_session(other.project_id, "fixture", Mode.SOLO)
        named = self.task(session, other.project_id)
        with self.store.transaction() as db:
            db.execute("UPDATE tasks SET idempotency_key = ? WHERE task_id = ?", (key, named.task_id))
            # The other registration comes first in the table.
            db.execute("UPDATE projects SET rowid = -1 WHERE project_id = ?", (other.project_id,))
        self.project.rename(self.project.with_name("original"))
        self.project.symlink_to(self.root / "another", target_is_directory=True)
        with redirect_stdout(io.StringIO()) as stdout:
            code = main(["--project", str(self.project), "--json", "task-status", key], engine=self.engine)
        self.assertEqual((code, json.loads(stdout.getvalue())["task"]["task_id"]), (0, task.task_id))

    def test_queued_task_can_be_canceled_after_the_checkout_was_replaced(self):
        session = self.store.create_director_session(self.project_id, "fixture", Mode.SOLO)
        tasks = [self.task(session) for _ in range(5)]
        self.store.release_session(session.session_id)
        self.assertIsNone(self.store.get_stranded_project(self.project, tasks[0].task_id))
        original = self.project.rename(self.project.with_name("original"))
        (self.root / "other").mkdir()
        other = self.engine.init_project(self.root / "other", allowed_providers=["fixture"])
        self.project.mkdir()
        self.assertEqual(self.engine.cancel_task(tasks[0].task_id, project_path=self.project).status, TaskStatus.CANCELED)
        # The replacement can also be a link to another place, which does not own the task.
        self.project.rmdir()
        for task, target in ((tasks[1], Path(other.canonical_path)), (tasks[3], self.root / "missing"), (tasks[4], self.project)):
            self.project.symlink_to(target, target_is_directory=True)
            with self.subTest(target=target), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(main(["--project", str(self.project), "cancel", task.task_id], engine=self.engine), 0)
                self.assertEqual(self.store.get_task(task.task_id).status, TaskStatus.CANCELED)
            self.project.unlink()
        self.project.symlink_to(other.canonical_path, target_is_directory=True)
        for path in (original, Path(other.canonical_path)):  # Only the registered path reaches the task.
            with self.assertRaises(StoreError):
                self.engine.cancel_task(tasks[2].task_id, project_path=path)
        self.assertEqual(self.store.get_task(tasks[2].task_id).status, TaskStatus.PENDING)
        with self.assertRaises(StoreError):  # Nothing can be started from this registration.
            self.engine.resume_project(self.project)

    def test_a_submission_does_not_cross_a_rebind(self):
        identity = self.store.recorded_project_directory_identity(self.project_id, self.project)
        self.replace_checkout(self.project)
        self.assertTrue(self.engine.rebind_project(self.project, confirm=True)["rebound"])
        panel = PanelJobs(self.engine)
        try:
            with patch.object(panel, "_dispatch", side_effect=AssertionError("nothing may start")):
                with self.assertRaises(RequestError) as refused:
                    panel.submit(self.store.get_project(self.project_id), "Prompt", directory_identity=identity)
            # The directory changed. No job is running that the owner could wait for.
            self.assertEqual((refused.exception.status, str(refused.exception)), (409, "error.chat_directory_changed"))
        finally:
            panel.stop_accepting()
            panel.join()
        with self.store.read_transaction() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM project_activities").fetchone())
        current = self.store.recorded_project_directory_identity(self.project_id, self.project)
        self.store.finish_project_activity(
            self.store.start_project_activity(self.project_id, "panel_job", directory_identity=current))

    def test_a_project_without_a_recorded_directory_is_compared_too(self):
        def recorded(value):
            with self.store.transaction() as db:
                db.execute("UPDATE projects SET directory_identity = ? WHERE project_id = ?", (value, self.project_id))

        recorded(None)
        _, identity = self.store.get_project_and_directory(self.project_id)
        self.assertIsNone(identity)
        self.store.finish_project_activity(
            self.store.start_project_activity(self.project_id, "panel_job", directory_identity=identity))
        recorded("1:2")  # Another directory was confirmed since then.
        with self.assertRaises(ProjectIdentityError):
            self.store.start_project_activity(self.project_id, "panel_job", directory_identity=identity)
        self.store.finish_project_activity(self.store.start_project_activity(self.project_id, "panel_job"))

    def test_the_panel_reads_a_project_with_its_directory(self):
        read = self.store.get_project_and_directory

        def rebind_after_the_read(project_id):
            found = read(project_id)
            self.replace_checkout(self.project)
            self.assertTrue(self.engine.rebind_project(self.project, confirm=True)["rebound"])
            return found

        with PanelServer(self.engine) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                with patch.object(self.store, "get_project_and_directory", side_effect=rebind_after_the_read), \
                        patch.object(server.jobs, "_dispatch", side_effect=AssertionError("nothing may start")):
                    with closing(http.client.HTTPConnection(*server.server_address, timeout=20)) as conn:
                        conn.request("POST", "/api/jobs", json.dumps({"project_id": self.project_id, "prompt": "Check"}), {
                            "Authorization": f"Bearer {server.token}", "Origin": server.origin,
                            "Content-Type": "application/json"})
                        self.assertEqual(conn.getresponse().status, 409)
            finally:
                server.shutdown()
                thread.join()
        with self.store.read_transaction() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM project_activities").fetchone())


@unittest.skipIf(os.name == "nt", "Windows keeps a directory in its place while a file in it is open")
class ReplacedDirectoryTests(unittest.TestCase):
    """An apply whose project directory is moved away while a copy takes its place."""

    def git(self, directory, *args):
        result = git_utils._run_git([*args], directory, isolated_config=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def layout(self, name):
        """Return the checkout, the project directory in it and the applies of one delivery with three files."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        checkout = root / "main"
        project = checkout / "app" if name in ("subdirectory", "nested") else checkout
        files = project / "deep" if name == "nested" else project
        files.mkdir(parents=True)
        for file in ("a.txt", "b.txt"):
            (files / file).write_text("original")
        self.git(checkout, "init", "--template=", "-b", "main")
        self.git(checkout, "add", "--", ".")
        self.git(checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Fixture")
        if name == "linked":
            self.git(checkout, "worktree", "add", "-q", str(root / "linked"))
            checkout = project = files = root / "linked"
        handle = git_utils.create_isolated_worktree(project, root / "workers", "worker")
        for file in ("a.txt", "b.txt", "new.txt"):
            (handle.effective_working_dir / files.relative_to(project) / file).write_text("delivered")
        bundle = git_utils.capture_worktree_deliverable(handle, root / "deliveries", "worker")
        self.pending = None

        def set_pending(expected, restore_id, **_details):
            self.assertEqual(self.pending, expected)
            self.pending = restore_id

        def identity(path):
            return "{0.st_dev}:{0.st_ino}".format(path.stat())

        def apply(directories={path: identity(path) for path in (checkout, project)}):
            return git_utils.restore_deliverable(
                bundle.deliverable_dir, checkout, expected_manifest_sha256=bundle.manifest_sha256,
                application=git_utils.RestoreApplication(
                    "project", write_receipt=lambda _receipt, committed: committed, pending_id=lambda: self.pending,
                    set_pending_id=set_pending, directories=directories))

        return project, apply

    @staticmethod
    def contents(directory):
        return {path.relative_to(directory): path.read_bytes() for path in directory.rglob("*") if path.is_file()}

    @contextmanager
    def replaced(self, project, name, number=0, copied=0, empty=False):
        """Put a copy, or an empty directory, in the place of the project right before a call. Put it back in the end."""
        real, calls, before = getattr(git_utils, name), iter(range(100)), []
        original, copy = project.with_name("original"), project.with_name("copy")

        def replacing(*args, **options):
            call = next(calls)
            if call == copied:
                copy.mkdir() if empty else shutil.copytree(project, copy, symlinks=True)
                before.append(self.contents(copy))
            if call == number:
                project.rename(original)
                copy.rename(project)
            return real(*args, **options)

        with patch.object(git_utils, name, replacing), self.assertRaisesRegex(git_utils.GitError, "directory was replaced"):
            yield
        self.assertEqual([self.contents(project)], before)
        shutil.rmtree(project)
        original.rename(project)

    def test_no_move_reaches_the_directory_that_replaced_the_project(self):
        for name in ("root", "subdirectory", "linked"):
            for number in range(6):  # Two files are replaced, one is new, and the last move sets the commit marker.
                with self.subTest(layout=name, move=number):
                    project, apply = self.layout(name)
                    # The copy has the journal too, in the state right before the last move.
                    with self.replaced(project, "_restore_move", number, copied=max(number - 1, 0)):
                        apply()
                    self.assertIsNotNone(self.pending)
                    self.assertEqual(len(apply()), 3)
                    self.assertIsNone(self.pending)
                    self.assertEqual({(project / file).read_text() for file in ("a.txt", "b.txt", "new.txt")}, {"delivered"})

    def test_a_replacement_before_the_first_move_leaves_no_journal(self):
        project, apply = self.layout("nested")
        with self.replaced(project, "_stage_restore", empty=True):
            apply()
        self.assertIsNone(self.pending)
        self.assertFalse(git_utils.has_pending_restore(project))
        self.assertEqual(len(apply()), 3)

    def test_apply_preserves_unrelated_cleanup_directories(self):
        project, apply = self.layout("root")
        state = git_utils._restore_state_path(project)
        cleanup_files = []
        for location in (state, project / git_utils._RESTORE_STATE):
            git_utils._mkdir_private(location, exist_ok=True)
            cleanup = location / "cleanup" / "file"
            git_utils._mkdir_private(cleanup.parent)
            cleanup.write_bytes(b"keep")
            cleanup_files.append(cleanup)
        git_utils._mkdir_private(state / "active")
        self.assertEqual(len(apply()), 3)
        self.assertIn("cleanup", git_utils.restore_backups(project))
        with self.assertRaisesRegex(git_utils.GitError, "Multiple restore backups"):
            git_utils.restore_backups(project, remove=["cleanup"])
        for path in cleanup_files:
            self.assertEqual(path.read_bytes(), b"keep")

    def test_apply_sets_aside_an_unowned_journal_and_lists_it_for_explicit_removal(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                project, apply = self.layout("root")
                state = (project / git_utils._RESTORE_STATE if legacy else git_utils._restore_state_path(project))
                git_utils._mkdir_private(state)
                git_utils._mkdir_private(state / "active")
                (state / "active/note.txt").write_bytes(b"keep")
                self.assertEqual(len(apply()), 3)
                self.assertFalse((state / "active").exists())
                archived, = state.glob("cleanup-*")
                self.assertRegex(archived.name, r"^cleanup-[0-9a-f]{32}$")
                self.assertEqual(git_utils.restore_backups(project)[archived.name], 4)
                self.assertEqual((archived / "note.txt").read_bytes(), b"keep")
                args = ["restore-backups", "--root", str(project), "--remove", archived.name, "--json"]
                with patch.dict(os.environ, {"OKSOKO_HOME": str(project.parent / "state")}), \
                        redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    self.assertEqual(main(args), 1)
                    self.assertTrue(archived.is_dir())
                    self.assertEqual(main([*args, "--confirm"]), 0)
                self.assertFalse(archived.exists())

    def test_an_own_journal_without_a_plan_is_removed_or_listed_if_interrupted(self):
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                project, apply = self.layout("root")
                state = git_utils._restore_state_path(project)
                remove = git_utils._rmtree_readonly

                def stop_before_removal(path):
                    if interrupted and path.parent == state and path.name.startswith("cleanup-"):
                        raise KeyboardInterrupt
                    return remove(path)

                with patch.object(git_utils, "_stage_restore", side_effect=OSError("staging failed")), \
                        patch.object(git_utils, "_rmtree_readonly", stop_before_removal), \
                        self.assertRaises(KeyboardInterrupt if interrupted else OSError):
                    apply()
                self.assertFalse((state / "active").exists())
                if interrupted:
                    archived, = state.glob("cleanup-*")
                    self.assertEqual(git_utils.restore_backups(project), {archived.name: 0})
                else:
                    self.assertEqual(list(state.glob("cleanup-*")), [])
                    self.assertEqual(git_utils.restore_backups(project), {})

    def test_a_listed_retired_journal_cannot_be_removed_while_pending(self):
        project, _ = self.layout("root")
        restore_id = "a" * 32
        for state in (git_utils._restore_state_path(project), project / git_utils._RESTORE_STATE):
            with self.subTest(state=state):
                name = f"retired-{restore_id}"
                git_utils._mkdir_private(state)
                git_utils._mkdir_private(state / name)
                self.assertEqual(git_utils.restore_backups(project), {name: 0})
                for pending in (lambda: {restore_id}, lambda: None, None):
                    with self.assertRaisesRegex(git_utils.GitError, "Selected backup has a pending restore"):
                        git_utils.restore_backups(project, remove=[name], pending_ids=pending)
                    self.assertTrue((state / name).is_dir())
                (state / name).rmdir()

    def test_interrupted_removal_after_rollback_leaves_a_removable_cleanup_directory(self):
        project, apply = self.layout("root")
        state = git_utils._restore_state_path(project)
        remove = git_utils._rmtree_readonly

        def stop(path):
            if path.parent == state:
                self.assertIsNone(self.pending)
                (path / "plan.json").unlink()
                raise KeyboardInterrupt
            remove(path)

        with patch.object(git_utils, "_restore_move", side_effect=OSError("move failed")), \
                patch.object(git_utils, "_rmtree_readonly", stop), self.assertRaises(KeyboardInterrupt):
            apply()
        name, = git_utils.restore_backups(project)
        self.assertRegex(name, r"^cleanup-[0-9a-f]{32}$")
        self.assertEqual(git_utils.restore_backups(project, remove=[name]), {})
        self.assertFalse((state / name).exists())

    def test_a_failed_restore_leaves_another_journal_in_place(self):
        project, apply = self.layout("root")
        state = git_utils._restore_state_path(project)
        recover = git_utils._recover_restore

        def swap(*args, **options):
            if options.get("own"):
                (state / "active").rename(state / "original")
                (state / "active").mkdir()
                (state / "active/new-0").write_bytes(b"keep")
            return recover(*args, **options)

        with patch.object(git_utils, "_stage_restore", side_effect=OSError("disk full")), \
                patch.object(git_utils, "_recover_restore", swap), \
                self.assertRaisesRegex(git_utils.GitError, "directory was replaced"):
            apply()
        self.assertEqual((state / "active/new-0").read_bytes(), b"keep")

    def test_making_a_windows_file_deletable_refuses_hard_links(self):
        path = Path("file")
        original = PermissionError("read-only file")
        info = SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=0, st_nlink=2)
        with patch.object(Path, "lstat", return_value=info), patch.object(os, "chmod") as chmod:
            with self.assertRaises(PermissionError) as raised:
                git_utils._make_deletable(path, original)
            self.assertIs(raised.exception, original)
            chmod.assert_not_called()
            info.st_nlink = 1
            git_utils._make_deletable(path, original)
            chmod.assert_called_once_with(path, stat.S_IWRITE | stat.S_IREAD)

    def test_a_replacement_after_the_commit_marker_is_named_and_the_next_apply_records_the_result(self):
        for name in ("root", "subdirectory", "linked"):
            with self.subTest(layout=name):
                project, apply = self.layout(name)
                sync, calls = git_utils._sync_dir, []

                def replacing(path):
                    if (path / "committed").exists() and not calls:
                        calls.append(path)
                        project.rename(project.with_name("original"))
                        project.mkdir()
                        path.mkdir(parents=True, exist_ok=True)
                    sync(path)

                with patch.object(git_utils, "_sync_dir", replacing), \
                        self.assertRaisesRegex(git_utils.GitError, "directory was replaced"):
                    apply()
                self.assertIsNotNone(self.pending)
                shutil.rmtree(project)
                project.with_name("original").rename(project)
                self.assertEqual(len(apply()), 3)
                self.assertIsNone(self.pending)
                self.assertEqual({(project / file).read_text() for file in ("a.txt", "b.txt", "new.txt")}, {"delivered"})

    def test_the_recovery_of_an_earlier_apply_does_not_reach_it_either(self):
        move = git_utils._restore_move
        for name in ("root", "subdirectory", "linked"):
            for number in (1, 4):
                with self.subTest(layout=name, moves=number):
                    project, apply = self.layout(name)
                    calls = iter(range(100))

                    def killed(*args):
                        if next(calls) == number:
                            raise KeyboardInterrupt
                        move(*args)

                    with patch.object(git_utils, "_restore_move", killed), self.assertRaises(KeyboardInterrupt), \
                            patch.object(git_utils, "_rollback_restore", side_effect=KeyboardInterrupt):
                        apply()
                    pending = self.pending
                    with self.replaced(project, "_rollback_restore"):
                        apply()
                    self.assertEqual(self.pending, pending)
                    self.assertEqual(len(apply()), 3)
                    self.assertIsNone(self.pending)
                    self.assertEqual({(project / file).read_text() for file in ("a.txt", "b.txt", "new.txt")}, {"delivered"})


class UnfinishedDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(forget_fixture.TemporaryDirectory())).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.enterContext(patch.dict(os.environ, {"OKSOKO_HOME": str(self.root / "oksoko")}))
        (self.repo / "app.txt").write_text("original\n", encoding="utf-8")
        for args in (["init", "--template=", "-b", "main"], ["add", "--", "app.txt"],
                     ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Fixture"]):
            result = git_utils._run_git(args, self.repo, isolated_config=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.writer = FakeAdapter("writer")
        self.engine = OksokoEngine(
            paths=resolve_paths(self.root / "oksoko"), registry=AdapterRegistry([FakeAdapter("lead"), self.writer]),
            config=GlobalConfig(allowed_providers=["lead", "writer"], max_retries=0),
        )
        self.project_id = self.engine.init_project(self.repo).project_id

    def hang_after(self, script):
        command = [sys.executable, "-c", f"import pathlib, time\n{script}\ntime.sleep(60)"]
        return patch.object(self.writer, "build_command", return_value=command)

    def run_worker(self, script, **options):
        with self.hang_after(script):
            outcome = self.engine.run_managed_task(
                project_path=self.repo, prompt="Edit the fixture", director_provider="lead", mode=Mode.TEAM,
                permission_scope=PermissionScope.WORKSPACE_WRITE, timeout_seconds=3,
                subtasks=[SubtaskSpec("Edit the fixture", "writer", PermissionScope.WORKSPACE_WRITE, timeout_seconds=3,
                                      **options)],
            )
        worker, = outcome.worker_results
        return outcome, worker

    def test_timed_out_worker_leaves_an_applicable_delivery(self):
        _, worker = self.run_worker("pathlib.Path('app.txt').write_text('partial\\n', encoding='utf-8')")
        self.assertEqual((worker["status"], worker["error_kind"]), ("needs_review", "timeout"))
        self.assertEqual(worker["error_message"], translate("en", "error.unfinished_delivery"))
        self.assertTrue(Path(worker["worktree_preserved"]).is_dir())
        task = self.engine.store.get_task(worker["task_id"])
        self.assertEqual((task.status, task.error_kind), (TaskStatus.NEEDS_REVIEW, ErrorKind.TIMEOUT))
        self.assertEqual(task.deliverable_path, worker["deliverable_path"])
        listed, = self.engine.list_deliverables(self.repo, include_manifest=True)
        self.assertTrue(listed["verified"] and listed["unfinished"])
        self.assertIs(listed["manifest"]["unfinished"], True)  # The approved digest covers it.
        self.assertTrue(_deliverable_payload(listed)["unfinished"])
        info = self.engine.inspect_deliverable(self.repo, task.task_id)
        self.assertTrue(info["unfinished"])
        self.assertEqual(self.engine.cancel_task(task.task_id, project_path=self.repo).error_kind, ErrorKind.CANCELED)
        listed, = self.engine.list_deliverables(self.repo)
        self.assertTrue(listed["unfinished"])  # Canceling the task does not complete its changes.
        self.assertEqual((self.repo / "app.txt").read_text(encoding="utf-8"), "original\n")
        with self.assertRaises(PolicyViolationError):
            self.engine.apply_deliverable(self.repo, task.task_id, expected_manifest_sha256=info["manifest_sha256"])
        applied = self.engine.apply_deliverable(
            self.repo, task.task_id, confirm=True, expected_manifest_sha256=info["manifest_sha256"],
        )
        self.assertEqual(applied["applied_files"], ["app.txt"])
        self.assertEqual((self.repo / "app.txt").read_text(encoding="utf-8"), "partial\n")

    def test_an_apply_does_not_reach_a_directory_that_was_rebound_since_it_started(self):
        _, worker = self.run_worker("pathlib.Path('app.txt').write_text('partial\\n', encoding='utf-8')")
        digest = self.engine.inspect_deliverable(self.repo, worker["task_id"])["manifest_sha256"]
        create = StateStore.create_director_session
        original = self.repo.with_name("original")

        def replaced(store, *args, **options):
            self.repo.rename(original)
            shutil.copytree(original, self.repo)
            self.assertTrue(self.engine.rebind_project(self.repo, confirm=True)["rebound"])
            return create(store, *args, **options)

        def apply():
            return self.engine.apply_deliverable(
                self.repo, worker["task_id"], confirm=True, expected_manifest_sha256=digest)

        with patch.object(StateStore, "create_director_session", replaced), self.assertRaises(ProjectDirectoryChangedError):
            apply()
        for directory in (self.repo, original):
            self.assertEqual((directory / "app.txt").read_text(encoding="utf-8"), "original\n")
        self.assertFalse(self.engine.store.get_lease(self.project_id).active)
        self.assertEqual(apply()["applied_files"], ["app.txt"])  # A new approval is for the new directory.

    @unittest.skipIf(os.name == "nt", "Windows keeps a directory in its place while a file in it is open")
    def test_an_apply_does_not_reach_a_directory_that_takes_the_place_of_the_approved_one(self):
        _, worker = self.run_worker(
            "[pathlib.Path(n).write_text('partial\\n', encoding='utf-8') for n in ('app.txt', 'new.txt')]")
        digest = self.engine.inspect_deliverable(self.repo, worker["task_id"])["manifest_sha256"]
        original, other = self.repo.with_name("original"), self.repo.with_name("other")
        subprocess.run(["git", "clone", "-q", str(self.repo), str(other)], check=True, capture_output=True)

        def swap():
            self.repo.rename(original)
            other.rename(self.repo)

        def undo():
            self.repo.rename(other)
            original.rename(self.repo)

        def apply():
            return self.engine.apply_deliverable(
                self.repo, worker["task_id"], confirm=True, expected_manifest_sha256=digest)

        for module, name in ((core, "restore_deliverable"), (git_utils, "_restore_state_lock"),
                             (git_utils, "_mkdir_private"), (git_utils, "_stage_restore")):
            real, swapped = getattr(module, name), []

            def replaced(*args, real=real, swapped=swapped, **options):
                if not swapped:
                    swapped.append(True)
                    swap()
                return real(*args, **options)

            with self.subTest(before=name):
                with patch.object(module, name, replaced), \
                        self.assertRaisesRegex(git_utils.GitError, "directory was replaced"):
                    apply()
                self.assertTrue(swapped)
                self.assertEqual((self.repo / "app.txt").read_text(encoding="utf-8"), "original\n")
                self.assertFalse((self.repo / "new.txt").exists())
                self.assertEqual(list(self.repo.glob(".git/.oksoko-restore/*/")), [])
                undo()
        self.assertEqual(sorted(apply()["applied_files"]), ["app.txt", "new.txt"])
        self.assertFalse(git_utils.has_pending_restore(self.repo))

    def test_a_crash_after_the_capture_does_not_hide_that_it_is_unfinished(self):
        transition = StateStore.transition_task

        def crash(store, task_id, status, **fields):
            if fields.get("deliverable_path"):
                raise SystemExit("stopped")
            return transition(store, task_id, status, **fields)

        with patch.object(StateStore, "transition_task", crash), self.assertRaises(SystemExit):
            self.run_worker("pathlib.Path('app.txt').write_text('partial\\n', encoding='utf-8')")
        listed, = self.engine.list_deliverables(self.repo)
        self.assertEqual((listed["verified"], listed["unfinished"]), (True, True))
        self.assertTrue(self.engine.inspect_deliverable(self.repo, listed["task_id"])["unfinished"])

    def test_timed_out_worker_without_changes_has_no_delivery(self):
        _, worker = self.run_worker("pass")
        self.assertEqual((worker["status"], worker["error_kind"]), ("needs_review", "timeout"))
        self.assertNotIn("deliverable_path", worker)
        self.assertEqual(self.engine.list_deliverables(self.repo), [])

    def test_an_idempotent_worker_leaves_a_delivery_too(self):
        _, worker = self.run_worker("pathlib.Path('app.txt').write_text('partial\\n', encoding='utf-8')", idempotent=True)
        self.assertEqual((worker["status"], worker["error_kind"]), ("needs_review", "timeout"))
        self.assertEqual(worker["error_message"], translate("en", "error.unfinished_delivery"))
        self.assertEqual(self.engine.store.get_task(worker["task_id"]).status, TaskStatus.NEEDS_REVIEW)
        listed, = self.engine.list_deliverables(self.repo)
        self.assertEqual((listed["verified"], listed["unfinished"]), (True, True))
        # Without a change there is nothing to decide, so the task can be repeated.
        _, worker = self.run_worker("pass", idempotent=True)
        self.assertEqual((worker["status"], worker["error_kind"]), ("failed", "timeout"))

    def test_capture_failure_keeps_the_timeout_and_the_worktree(self):
        with patch("oksoko.core.capture_worktree_deliverable", side_effect=git_utils.GitError("capture failed")):
            _, worker = self.run_worker("pathlib.Path('app.txt').write_text('partial\\n', encoding='utf-8')")
        self.assertEqual((worker["status"], worker["error_kind"]), ("needs_review", "timeout"))
        self.assertNotIn("deliverable_path", worker)
        self.assertEqual((Path(worker["worktree_preserved"]) / "app.txt").read_text(encoding="utf-8"), "partial\n")

    def test_changes_that_cannot_be_captured_need_a_review(self):
        with patch("oksoko.core.capture_worktree_deliverable", side_effect=git_utils.GitError("capture failed")):
            _, worker = self.run_worker("pathlib.Path('app.txt').write_text('partial\\n', encoding='utf-8')", idempotent=True)
        self.assertEqual((worker["status"], worker["error_kind"]), ("needs_review", "timeout"))
        self.assertEqual(worker["error_message"], translate("en", "error.changes_not_captured"))
        self.assertTrue((Path(worker["worktree_preserved"]) / "app.txt").exists())

    def test_forget_asks_about_a_checkout_whose_changes_were_not_captured(self):
        with patch("oksoko.core.capture_worktree_deliverable", side_effect=git_utils.GitError("capture failed")):
            _, worker = self.run_worker("pathlib.Path('app.txt').write_text('partial\\n', encoding='utf-8')")
        checkout = {"task_id": worker["task_id"], "worktree_path": worker["worktree_preserved"]}
        blocked = self.engine.forget_project(self.project_id, confirm=True)
        self.assertEqual((blocked["status"], blocked["blockers"]), ("blocked", ["retained_checkout"]))
        self.assertEqual(blocked["retained_checkouts"], [checkout])
        with redirect_stdout(io.StringIO()) as shown:
            self.assertEqual(main(["forget", self.project_id, "--confirm"], engine=self.engine), 1)
        self.assertIn(checkout["worktree_path"], shown.getvalue())
        forgotten = self.engine.forget_project(self.project_id, confirm=True, discard_deliverables=True)
        self.assertEqual((forgotten["status"], forgotten["retained_checkouts"]), ("forgotten", [checkout]))
        self.assertEqual(forgotten["kept_checkouts_dir"], str(Path(checkout["worktree_path"]).parent))
        self.assertTrue((Path(checkout["worktree_path"]) / "app.txt").exists())  # The files stay.
        event, = self.engine.store.list_events(event_type="project.forgotten")
        self.assertEqual(event["payload"], {"retained_checkouts": [worker["task_id"]]})

    def test_forget_also_asks_after_the_task_was_canceled(self):
        with patch("oksoko.core.capture_worktree_deliverable", side_effect=git_utils.GitError("capture failed")):
            _, worker = self.run_worker("pathlib.Path('app.txt').write_text('partial\\n', encoding='utf-8')")
        checkout = {"task_id": worker["task_id"], "worktree_path": worker["worktree_preserved"]}
        for status in ("canceled", "failed"):
            with self.subTest(status=status):
                if status == "canceled":
                    self.assertEqual(self.engine.cancel_task(worker["task_id"], project_path=self.repo).status,
                                     TaskStatus.CANCELED)
                else:
                    with self.engine.store.transaction() as db:
                        db.execute("UPDATE tasks SET status = 'failed' WHERE task_id = ?", (worker["task_id"],))
                blocked = self.engine.forget_project(self.project_id, confirm=True)
                self.assertEqual((blocked["blockers"], blocked["retained_checkouts"]), (["retained_checkout"], [checkout]))
        self.assertTrue((Path(checkout["worktree_path"]) / "app.txt").exists())

    def test_a_removed_checkout_does_not_keep_the_project(self):
        with patch("oksoko.core.capture_worktree_deliverable", side_effect=git_utils.GitError("capture failed")):
            _, worker = self.run_worker("pathlib.Path('app.txt').write_text('partial\\n', encoding='utf-8')")
        removed = git_utils._run_git(["worktree", "remove", "--force", worker["worktree_preserved"]], self.repo)
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(self.engine.forget_project(self.project_id, confirm=True)["status"], "forgotten")

    def test_timed_out_isolated_director_leaves_a_delivery(self):
        # Providers that require an explicit selection write in an isolated worktree, even in SOLO mode.
        explicit = patch.object(self.engine.registry, "explicit_dispatch_only", side_effect=lambda name: name == "writer")
        with explicit, self.hang_after("pathlib.Path('new.txt').write_text('partial', encoding='utf-8')"):
            outcome = self.engine.run_managed_task(
                project_path=self.repo, prompt="Edit the fixture", director_provider="writer", mode=Mode.SOLO,
                permission_scope=PermissionScope.WORKSPACE_WRITE, timeout_seconds=3,
            )
        self.assertEqual((outcome.task.status, outcome.task.error_kind), (TaskStatus.NEEDS_REVIEW, ErrorKind.TIMEOUT))
        listed, = self.engine.list_deliverables(self.repo)
        self.assertEqual((listed["task_id"], listed["file_count"], listed["unfinished"]), (outcome.task.task_id, 1, True))
        self.assertFalse((self.repo / "new.txt").exists())


@unittest.skipIf(os.name == "nt", "the fixture CLIs are POSIX scripts")
class CouncilMessageTests(unittest.TestCase):
    setUp = receipts.TwoFamilyCouncilTests.setUp
    git = receipts.TwoFamilyCouncilTests.git
    commit = receipts.TwoFamilyCouncilTests.commit
    run_council = receipts.TwoFamilyCouncilTests.run_council

    def test_a_council_without_a_chair_does_not_name_the_chair_continuation(self):
        run = self.run_council("fail", chair=None)
        path = Path(run["directory"]) / "summary.json"
        saved = json.loads(path.read_text())
        # A fix council without a chair saves no intent for an automatic one.
        del saved["auto_chair_pending"]
        path.write_text(json.dumps(dict(saved, fix=True)))
        (self.home / "mode").write_text("")
        done = self.council.retry(run["id"])
        self.assertEqual((done["retry_status"], "stop_code" in done), ("completed", False))
        self.assertNotIn("--resume-chair", done["reason"])
        self.assertIn("Start a new council", done["reason"])
        self.assertEqual(self.council.retry(run["id"], resume_chair=True)["chair_continuation"],
                         "chair_selection_required")

    def test_a_checkout_that_moves_before_the_review_is_not_named_as_its_commit(self):
        rehearse = Council._rehearse_checkout

        def move(council, commit, sources):
            rehearse(council, commit, sources)
            self.commit("docs/other.txt", b"other\n")

        with patch.object(Council, "_rehearse_checkout", move):
            run = self.run_council()
        self.assertIn("The checkout changed before the source review started.", run["reason"])
        saved = json.loads((Path(run["directory"]) / "summary.json").read_text())
        self.assertEqual((saved["base_commit"], "review_binding" in saved), (None, False))
        with self.assertRaisesRegex(ValueError, "pinned to a clean Git commit"):
            self.council.retry(run["id"])

    def test_damaged_trial_events_do_not_hide_a_checkout_on_disk(self):
        checkouts = self.engine.paths.worktrees_dir / self.council.project.project_id
        path = checkouts / "sources-00000000"
        path.mkdir(parents=True)
        for payload in ({"_corrupt_payload_quarantined": True}, None, {"name": []}, {"name": "../bad"},
                        {"name": path.name, "pid": True}, {"name": path.name, "pid": 1 << 80},
                        {"name": path.name, "pid": os.getpid(), "process_start_id": ["bad"]}):
            with self.subTest(payload=payload), patch.object(self.engine.store, "list_events",
                    side_effect=([{"event_id": 1, "payload": payload}], [])):
                kept = self.engine.get_status(self.repo, include_kept_checkouts=True)["kept_checkouts"]
                self.assertEqual(kept["checkouts"], [
                    {"path": str(path), "task_id": None, "size_bytes": 0, "in_use": False}])

    def test_a_deep_trial_event_does_not_hide_a_checkout_on_disk(self):
        path = self.engine.paths.worktrees_dir / self.council.project.project_id / "sources-00000000"
        path.mkdir(parents=True)
        event = self.engine.store.append_event("council.trial_checkout", "fixture", {},
                                               project_id=self.council.project.project_id)
        depth = 100_000
        with self.engine.store.transaction() as connection:
            connection.execute("UPDATE events SET payload_json = ? WHERE event_id = ?",
                               ("[" * depth + "]" * depth, event))
        kept = self.engine.get_status(self.repo, include_kept_checkouts=True)["kept_checkouts"]
        self.assertEqual(kept["checkouts"], [{"path": str(path), "task_id": None, "size_bytes": 0, "in_use": False}])

    def test_status_marks_a_trial_checkout_that_is_being_compared(self):
        commit = git_utils._run_git(["rev-parse", "HEAD"], self.repo).stdout.strip()
        sources = receipts.pinned_sources(self.repo, commit, ["docs/source.txt"], (), (receipts.CodexAdapter(),))
        verify, seen = receipts.verify_checked_out_sources, []

        def kept():
            status = self.engine.get_status(self.repo, include_kept_checkouts=True)["kept_checkouts"]
            return {Path(item["path"]).name: item["in_use"] for item in status["checkouts"]}

        def compare(directory, wanted):
            seen.append((kept(), directory.name))
            (directory / "note.txt").write_text("keep")
            verify(directory, wanted)

        with patch("oksoko.council.verify_checked_out_sources", compare):
            self.council._rehearse_checkout(commit, sources)
        (listed, name), = seen
        self.assertEqual((listed, kept()), ({name: True}, {name: False}))


class CheckoutNameTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        for name in list(os.environ):
            if name.startswith("OKSOKO_"):
                del os.environ[name]

    def repository(self, name="repo", *init_args):
        repo = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / name
        repo.mkdir()

        def git(*args, cwd=repo):
            return subprocess.run(
                ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "-c",
                 "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
                cwd=cwd, check=True, capture_output=True, encoding="utf-8", env={
                    **os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                },
            ).stdout.strip()

        git("init", "-q", *init_args)
        (repo / "file.txt").write_bytes(b"base\n")
        git("add", "file.txt")
        git("commit", "-q", "-m", "base")
        return repo, git

    def test_existing_directories_and_branches_keep_their_names(self):
        repo, git = self.repository()
        trees = repo.parent / "trees"
        occupied = trees / "task-1"
        occupied.mkdir(parents=True)
        (occupied / "note.txt").write_text("keep")
        git("branch", "oksoko/task-1-2")
        tip = git("rev-parse", "refs/heads/oksoko/task-1-2")
        git("symbolic-ref", "refs/heads/oksoko/task-1-3", "refs/heads/absent")
        handle = git_utils.create_isolated_worktree(repo, trees, "task-1")
        self.assertEqual((handle.worktree_path, handle.branch_name), (trees / "task-1-4", "oksoko/task-1-4"))
        self.assertEqual((occupied / "note.txt").read_text(), "keep")
        self.assertEqual(git("rev-parse", "refs/heads/oksoko/task-1-2"), tip)
        self.assertFalse((trees / "task-1-2").exists())
        self.assertEqual(git("symbolic-ref", "refs/heads/oksoko/task-1-3"), "refs/heads/absent")
        self.assertEqual(git("branch", "--list", "absent"), "")

    def test_a_directory_created_during_reservation_is_kept(self):
        repo, git = self.repository()
        trees = repo.parent / "trees"
        occupied = trees / "task-1"
        run, reserved = git_utils._run_git, []

        def race(args, *rest, **kwargs):
            result = run(args, *rest, **kwargs)
            if args == ["symbolic-ref", "--quiet", "refs/heads/oksoko/task-1"]:
                occupied.mkdir()
                (occupied / "foreign").write_bytes(b"keep")
            return result

        with patch.object(git_utils, "_run_git", race):
            handle = git_utils.create_isolated_worktree(repo, trees, "task-1", reserve=reserved.append)
        self.assertEqual(handle.worktree_path, trees / "task-1-2")
        self.assertEqual([item.worktree_path for item in reserved], [handle.worktree_path])
        self.assertEqual(list(occupied.iterdir()), [occupied / "foreign"])
        self.assertEqual(git("branch", "--list", "oksoko/task-1"), "")

    def test_checkout_reservation_failure_leaves_an_empty_directory(self):
        repo, git = self.repository()
        trees = repo.parent / "trees"

        def refuse(_):
            raise git_utils.GitError("Reservation refused")

        with self.assertRaisesRegex(git_utils.GitError, "Reservation refused"):
            git_utils.create_isolated_worktree(repo, trees, "task-1", reserve=refuse)
        self.assertEqual(list((trees / "task-1").iterdir()), [])
        self.assertEqual(git("branch", "--list", "oksoko/task-1"), "")
        handle = git_utils.create_isolated_worktree(repo, trees, "task-1")
        self.assertEqual(handle.worktree_path, trees / "task-1-2")

    def test_failed_git_registration_keeps_the_reserved_directory_and_its_files(self):
        repo, git = self.repository()
        engine = OksokoEngine(paths=resolve_paths(repo.parent / "state"), registry=AdapterRegistry([
            FakeAdapter("lead"), FakeAdapter("writer"),
        ]))
        project = engine.init_project(repo, allowed_providers=["lead", "writer"])
        session = engine.store.create_director_session(
            project.project_id, "lead", Mode.TEAM, permission_scope=PermissionScope.WORKSPACE_WRITE,
        )
        self.addCleanup(engine.store.release_session, session.session_id)
        run = git_utils._run_git
        staging = []

        def branch_taken(args, *rest, **kwargs):
            if "-b" not in args:
                return run(args, *rest, **kwargs)
            task = engine.store.find_task_by_idempotency_key(project.project_id, "write")
            (Path(task.worktree_path) / "foreign").write_bytes(b"keep")
            staging.append(Path(args[-2]))
            git("branch", args[-3], args[-1])
            return run(args, *rest, **kwargs)

        with patch.object(git_utils, "_run_git", branch_taken), self.assertRaises(git_utils.GitError) as err:
            engine.delegate_subtask(
                project_path=repo, parent_session_id=session.session_id, parent_fencing_token=session.fencing_token,
                parent_task_id=None, spec=SubtaskSpec(
                    "Write fixture", "writer", PermissionScope.WORKSPACE_WRITE, idempotency_key="write",
                ),
            )
        task = engine.store.find_task_by_idempotency_key(project.project_id, "write")
        path = Path(task.worktree_path)
        self.assertEqual((path / "foreign").read_bytes(), b"keep")
        self.assertEqual(staging[0].name, path.name)
        self.assertNotEqual(staging[0], path)
        self.assertFalse(staging[0].parent.exists())
        self.assertIn(str(path), str(err.exception))
        self.assertIn("already exists", str(err.exception))
        kept = engine.get_status(repo, include_kept_checkouts=True)["kept_checkouts"]["checkouts"]
        self.assertEqual([(item["path"], item["task_id"]) for item in kept], [(str(path), task.task_id)])

    def test_files_that_appear_in_the_reserved_directory_are_kept(self):
        repo, git = self.repository()
        trees = repo.parent / "trees"
        path, run = trees / "task-1", git_utils._run_git

        def conflict(args, *rest, **kwargs):
            result = run(args, *rest, **kwargs)
            if "-b" in args:
                (path / "file.txt").write_bytes(b"foreign\n")
            return result

        with patch.object(git_utils, "_run_git", conflict), self.assertRaises(git_utils.GitError) as err:
            git_utils.create_isolated_worktree(repo, trees, "task-1")
        self.assertIn(f"Existing files at {path} were preserved", str(err.exception))
        self.assertEqual(list(path.iterdir()), [path / "file.txt"])
        self.assertEqual((path / "file.txt").read_bytes(), b"foreign\n")
        # The finished checkout stays in its private place, and Git still knows it there.
        created, = trees.glob(".new-*/task-1")
        self.assertIn(str(created), str(err.exception))
        self.assertIn(f"worktree {created.as_posix()}\n", git("worktree", "list", "--porcelain"))
        self.assertEqual(git("status", "--short", cwd=created), "")
        git("worktree", "remove", str(created))
        retry = git_utils.create_isolated_worktree(repo, trees, "task-1")
        self.assertEqual(retry.worktree_path, trees / "task-1-2")
        self.assertEqual((retry.worktree_path / "file.txt").read_bytes(), b"base\n")

    def test_another_checkout_at_the_reserved_place_keeps_its_index_and_files(self):
        repo, git = self.repository()
        (repo / "deleted.txt").write_bytes(b"deleted in the other checkout\n")
        git("add", ".")
        git("commit", "-qm", "Two files")
        trees = repo.parent / "trees"
        other = git_utils.create_isolated_worktree(repo, trees, "other").worktree_path
        (other / "file.txt").write_bytes(b"only in the index\n")
        git("add", "file.txt", cwd=other)
        (other / "file.txt").write_bytes(b"later edit\n")
        (other / "deleted.txt").unlink()
        staged = git("ls-files", "--stage", cwd=other)
        move, target = git_utils._move_onto_empty_directory, trees / "task-1"

        def swap(source, destination):
            target.rename(trees / "moved")
            other.rename(target)
            move(source, destination)

        with patch.object(git_utils, "_move_onto_empty_directory", swap), self.assertRaises(git_utils.GitError):
            git_utils.create_isolated_worktree(repo, trees, "task-1")
        self.assertEqual(git("ls-files", "--stage", cwd=target), staged)
        self.assertEqual(sorted(path.name for path in target.iterdir()), [".git", "file.txt"])
        self.assertEqual((target / "file.txt").read_bytes(), b"later edit\n")

    def test_checkout_matches_git_with_sparse_paths_modes_and_line_endings(self):
        repo, git = self.repository("repo", "--object-format=sha256")
        for name in ("inside", "outside"):
            (repo / name).mkdir()
            (repo / name / "script.txt").write_bytes(b"fixture\n")
        (repo / ".gitattributes").write_bytes(b"file.txt text eol=lf\n")
        git("add", ".")
        git("update-index", "--chmod=+x", "inside/script.txt")
        git("commit", "-qm", "Files")
        git("config", "core.autocrlf", "true")
        git("config", "core.sparseCheckout", "true")
        full = git_utils.create_isolated_worktree(repo, repo.parent / "trees", "full").worktree_path
        self.assertTrue((full / "outside/script.txt").is_file())
        git("config", "extensions.worktreeConfig", "true")
        git("sparse-checkout", "set", "--cone", "--sparse-index", "inside")
        expected = repo.parent / "expected"
        git("worktree", "add", "--detach", str(expected))
        actual = git_utils.create_isolated_worktree(repo, repo.parent / "trees", "task-1").worktree_path
        for path in (".gitattributes", "file.txt", "inside/script.txt"):
            self.assertEqual((actual / path).read_bytes(), (expected / path).read_bytes())
            self.assertEqual((actual / path).stat().st_mode, (expected / path).stat().st_mode)
        self.assertEqual((actual / "file.txt").read_bytes(), b"base\n")
        self.assertEqual((actual / "inside/script.txt").read_bytes(), b"fixture\r\n")
        self.assertFalse((actual / "outside").exists())
        self.assertEqual(git("ls-files", "--stage", "--sparse", "-t", cwd=actual),
                         git("ls-files", "--stage", "--sparse", "-t", cwd=expected))

    def test_registration_from_a_linked_checkout_preserves_worktree_config(self):
        repo, git = self.repository("source café")
        linked = repo.parent / "linked checkout"
        git("worktree", "add", "--detach", str(linked))
        git("config", "extensions.worktreeConfig", "true")
        git("config", "worktree.useRelativePaths", "true")
        git("config", "--worktree", "fixture.setting", "linked", cwd=linked)
        git("sparse-checkout", "set", "--no-cone", "/file.txt", cwd=linked)
        other_admin = Path(git("rev-parse", "--absolute-git-dir", cwd=linked))
        other_link = (other_admin / "gitdir").read_bytes()

        checkout = git_utils.create_isolated_worktree(linked, repo.parent / "saved café", "worker")
        path = checkout.worktree_path
        admin = Path(git("rev-parse", "--absolute-git-dir", cwd=path))
        self.assertEqual(admin, other_admin.with_name(path.name))
        self.assertEqual((admin / "gitdir").read_bytes(), os.fsencode((path / ".git").as_posix()) + b"\n")
        self.assertEqual((admin / "config.worktree").read_bytes(), (other_admin / "config.worktree").read_bytes())
        self.assertEqual((admin / "info/sparse-checkout").read_bytes(),
                         (other_admin / "info/sparse-checkout").read_bytes())
        self.assertNotIn("relativeworktrees", git("config", "--local", "--get-regexp", r"^extensions\.").lower())
        git("worktree", "prune", "--expire=now")
        self.assertIn(f"worktree {path.as_posix()}\0", git("worktree", "list", "--porcelain", "-z"))
        git("worktree", "remove", str(path))
        self.assertFalse(path.exists())
        self.assertFalse(admin.exists())
        self.assertEqual((other_admin / "gitdir").read_bytes(), other_link)

    def test_failed_backlink_update_keeps_files_and_the_branch_for_a_retry(self):
        repo, git = self.repository()
        trees = repo.parent / "trees"
        path = trees / "worker"
        replace_path = Path.replace

        def keep_staged_backlink(source, target):
            if source.name == "gitdir.lock":
                (path / "foreign").write_bytes(b"keep")
                raise OSError(errno.ENOSPC, "fixture disk is full")
            return replace_path(source, target)

        with patch.object(Path, "replace", keep_staged_backlink), self.assertRaises(git_utils.GitError) as err:
            git_utils.create_isolated_worktree(repo, trees, "worker")
        self.assertIn(str(path), str(err.exception))
        self.assertIn("fixture disk is full", str(err.exception))
        self.assertEqual((path / "foreign").read_bytes(), b"keep")
        self.assertTrue((path / ".git").is_file())
        self.assertNotIn(f"worktree {path.as_posix()}\n", git("worktree", "list", "--porcelain") + "\n")
        git("worktree", "repair", str(path))
        self.assertIn(f"worktree {path.as_posix()}\n", git("worktree", "list", "--porcelain"))
        self.assertEqual(git("branch", "--list", "oksoko/worker"), "+ oksoko/worker")
        retried = git_utils.create_isolated_worktree(repo, trees, "worker")
        self.assertEqual(retried.worktree_path, path.with_name("worker-2"))
        self.assertEqual((path / "foreign").read_bytes(), b"keep")

    def test_a_checkout_that_takes_the_place_right_after_the_move_is_reported(self):
        repo, git = self.repository()
        trees = repo.parent / "trees"
        other = git_utils.create_isolated_worktree(repo, trees, "other").worktree_path
        move, target = git_utils._move_onto_empty_directory, trees / "task-1"

        def swap(source, destination):
            move(source, destination)
            target.rename(trees / "moved")
            other.rename(target)

        with patch.object(git_utils, "_move_onto_empty_directory", swap), \
                self.assertRaisesRegex(git_utils.GitError, "taken the place"):
            git_utils.create_isolated_worktree(repo, trees, "task-1")
        self.assertEqual((target / "file.txt").read_bytes(), b"base\n")

    def test_a_comparison_never_changes_or_checks_another_checkout(self):
        for step in ("restore", "check"):
            with self.subTest(step=step):
                repo, git = self.repository()
                providers = [FakeAdapter(name, script=[FakeScriptStep(write_file=("file.txt", "edited\n"))])
                             for name in ("first", "second")]
                engine = OksokoEngine(paths=resolve_paths(repo.parent / "state"), registry=AdapterRegistry(providers))
                engine.init_project(repo, allowed_providers=["first", "second"])
                name, run = {"restore": ("restore_deliverable", core.restore_deliverable),
                             "check": ("run_acceptance_criteria", core.run_acceptance_criteria)}[step]
                swapped = []

                def swap(*args, **kwargs):
                    if step == "check":
                        report = run(*args, **kwargs)
                    target = Path(args[1])
                    other = git_utils.create_isolated_worktree(repo, repo.parent / "trees", "other").worktree_path
                    target.rename(target.with_name(target.name + "-moved"))
                    other.rename(target)
                    git("worktree", "repair", str(target))
                    swapped.append(target)
                    return report if step == "check" else run(*args, **kwargs)

                with patch.object(core, "_COMPARISON_CHECKS", True), patch.object(core, name, swap):
                    result = engine.compare_worktree_patches(
                        repo, "Edit the file", candidates=["first", "second"],
                        acceptance_criteria=[{"id": "fixture", "argv": [sys.executable, "-c", "pass"]}],
                    )
                self.assertEqual(len(swapped), 2)
                for target in swapped:
                    self.assertEqual((target / "file.txt").read_bytes(), b"base\n")
                    self.assertEqual(git("status", "--short", cwd=target), "")
                for candidate in result["candidates"]:
                    self.assertIn("replaced" if step == "restore" else "taken the place", candidate["acceptance_error"])
                    self.assertIsNone(candidate["acceptance"])

    def test_comparison_refuses_checks_before_inspecting_or_creating_anything(self):
        repo, git = self.repository()
        providers = [FakeAdapter(name) for name in ("first", "second")]
        engine = OksokoEngine(paths=resolve_paths(repo.parent / "state"), registry=AdapterRegistry(providers))
        engine.init_project(repo, allowed_providers=["first", "second"])
        checks = [{"id": "fixture", "argv": [sys.executable, "-c", "pass"]}]
        check_path = repo.parent / "checks.json"
        check_path.write_text(json.dumps(checks), encoding="utf-8")
        registered = git("worktree", "list", "--porcelain")
        message = "Acceptance checks for patch comparison are switched off"
        with patch.object(core, "inspect_git", wraps=core.inspect_git) as inspect, \
                patch.object(engine.store, "create_director_session",
                             wraps=engine.store.create_director_session) as session:
            with self.subTest(entry="engine"):
                with self.assertRaisesRegex(ValueError, message):
                    engine.compare_worktree_patches(repo, "Write", candidates=["first", "second"],
                                                    acceptance_criteria=checks)
            with self.subTest(entry="cli"):
                stderr = io.StringIO()
                with redirect_stderr(stderr), redirect_stdout(io.StringIO()):
                    code = main(["--project", str(repo), "deliverables", "compare", "--prompt", "Write",
                                 "--candidate", "first", "--candidate", "second", "--checks", str(check_path)],
                                engine=engine)
                self.assertEqual(code, 1)
                self.assertIn(message, stderr.getvalue())
            inspect.assert_not_called()
            session.assert_not_called()
        with closing(sqlite3.connect(engine.store.db_path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)
        self.assertEqual(git("worktree", "list", "--porcelain"), registered)
        self.assertFalse(any(provider.calls for provider in providers))

    def test_comparison_reports_the_check_directory_when_creation_fails(self):
        repo, _ = self.repository()
        providers = [FakeAdapter(name, script=[FakeScriptStep(write_file=("file.txt", "edited\n"))])
                     for name in ("first", "second")]
        engine = OksokoEngine(paths=resolve_paths(repo.parent / "state"), registry=AdapterRegistry(providers))
        project = engine.init_project(repo, allowed_providers=["first", "second"])
        run = git_utils._run_git

        def fail_check(args, *rest, **kwargs):
            if "-b" in args and args[-2].endswith("-checks"):
                target = engine.paths.worktrees_dir / project.project_id / Path(args[-2]).name
                (target / "foreign").write_bytes(b"keep")
                (target / ".git").write_bytes(b"foreign marker")
            return run(args, *rest, **kwargs)

        with patch.object(core, "_COMPARISON_CHECKS", True), patch.object(git_utils, "_run_git", fail_check):
            result = engine.compare_worktree_patches(
                repo, "Edit the file", candidates=["first", "second"],
                acceptance_criteria=[{"id": "fixture", "argv": [sys.executable, "-c", "pass"]}],
            )
        for candidate in result["candidates"]:
            self.assertTrue(candidate["acceptance_error"])
            path = Path(candidate["checks_checkout"])
            self.assertEqual(path.name, f"{candidate['task_id']}-checks")
            self.assertEqual((path / "foreign").read_bytes(), b"keep")
            self.assertEqual((path / ".git").read_bytes(), b"foreign marker")

    def test_fingerprint_detects_worktree_config_and_reverted_ref_moves(self):
        repo, git = self.repository()
        git("commit", "--allow-empty", "-qm", "Next")
        trees = repo.parent / "trees"
        with self.subTest(change="worktree configuration"):
            config = git_utils.create_isolated_worktree(repo, trees, "config")
            git("config", "extensions.worktreeConfig", "true")
            git("config", "--worktree", "core.autocrlf", "false", cwd=config.worktree_path)
            self.assertFalse(git_utils.worktree_unchanged(config))
        with self.subTest(change="branch reflog"):
            branch = git_utils.create_isolated_worktree(repo, trees, "branch")
            self.assertTrue(git_utils.worktree_unchanged(branch))
            for ref in ("HEAD^", branch.base_ref):
                git("update-ref", "refs/heads/" + branch.branch_name, ref)
            self.assertEqual(git("rev-parse", "HEAD", cwd=branch.worktree_path), branch.base_ref)
            self.assertFalse(git_utils.worktree_unchanged(branch))

    def test_fingerprint_detects_sparse_patterns_without_file_changes(self):
        repo, git = self.repository()
        git("sparse-checkout", "set", "--no-cone", "/file.txt")
        handle = git_utils.create_isolated_worktree(repo, repo.parent / "trees", "sparse")
        self.assertTrue(git_utils.worktree_unchanged(handle))
        path = handle.worktree_path
        patterns = path / git("rev-parse", "--git-path", "info/sparse-checkout", cwd=path)
        with patterns.open("ab") as file:
            file.write(b"/missing/\n")
        self.assertFalse(git_utils.worktree_unchanged(handle))

    def test_fingerprint_detects_same_size_and_time_rewrite_on_windows(self):
        repo, _ = self.repository()
        identity = git_utils._entry_identity
        with patch.object(git_utils, "os", wraps=os) as platform, \
                patch.object(git_utils, "_entry_identity", lambda info: identity(info)[:-1]):
            platform.name = "nt"
            checkout = git_utils.create_isolated_worktree(repo, repo.parent / "trees", "task")
            self.assertTrue(git_utils.worktree_unchanged(checkout))
            path = checkout.worktree_path / "file.txt"
            before = path.stat()
            path.write_bytes(b"edit\n")
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertFalse(git_utils.worktree_unchanged(checkout))

    @unittest.skipIf(os.name == "nt", "Windows allows no carriage return in a file name")
    def test_a_checkout_below_a_carriage_return_in_its_path_is_kept(self):
        repo, git = self.repository("re\rpo\r")
        handle = git_utils.create_isolated_worktree(repo, repo.parent / "trees\r", "task-1")
        self.assertEqual(handle.repo_root, repo)
        self.assertTrue(git_utils.worktree_unchanged(handle))
        self.assertTrue(handle.worktree_path.is_dir())
        self.assertEqual(git("worktree", "list", "--porcelain").count("worktree "), 2)


class TurnEvidenceTests(unittest.TestCase):
    def test_only_starts_before_completion_can_change_which_thread_owns_the_answer(self):
        start = {"type": "thread.started", "thread_id": "one"}
        answer = {"type": "item.completed", "item": {"type": "agent_message", "text": "Done."}}
        end = {"type": "turn.completed", "usage": {}}
        for thread in ("one", "two"):
            for position in (1, 2, 3):
                with self.subTest(thread=thread, position=position):
                    events = [start, answer, end]
                    events.insert(position, {"type": "thread.started", "session_id": thread})
                    process = ProcessResult(0, "\n".join(map(json.dumps, events)), "", False, False, 0, 1)
                    result = CodexAdapter().parse_output(process)
                    if thread == "one" or position == 3:
                        self.assertTrue(result.ok)
                        self.assertEqual((result.provider_session_id, result.raw_metadata["final_message"]),
                                         ("one", "Done."))
                    else:
                        self.assertFalse(result.ok)
                        self.assertEqual(result.raw_metadata["parse_error_detail"], "mixed_threads")
                        self.assertNotIn("final_message", result.raw_metadata)
                        self.assertEqual(result.output_text, "")

    def test_another_thread_after_the_end_changes_neither_the_answer_nor_its_evidence(self):
        reading = {"type": "item.completed", "item": {
            "type": "command_execution", "command": "cat a.txt", "aggregated_output": "one\n", "status": "completed",
            "exit_code": 0}}
        for named in ("start", "answer", "end"):  # The first event that names the thread of the turn.
            with self.subTest(named=named):
                events = {"start": {"type": "thread.started"}, "reading": reading, "answer": {
                    "type": "item.completed", "item": {"type": "agent_message", "text": "Done."}},
                    "end": {"type": "turn.completed", "usage": {}}}
                events[named] = {**events[named], "thread_id": "one"}
                if named != "start":
                    del events["start"]
                observer = CodexAdapter().stdout_observer()
                with patch("oksoko.adapters.codex.observed_source_read", return_value="reading"):
                    for event in (*events.values(), {"type": "thread.started", "thread_id": "two"}):
                        observer.feed(json.dumps(event))
                self.assertEqual(observer.result(), (True, None))
                summary = observer.output_summary(100)
                self.assertEqual((summary.session_id, summary.metadata["final_message"]), ("one", "Done."))
                self.assertEqual(summary.metadata["source_reads"], ("reading",))

    def test_only_a_cut_answer_marks_the_final_message(self):
        observer = CodexAdapter().stdout_observer()
        for text in ("Progress.", "Done.é"):
            observer.feed(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}}))
        observer.feed('{"type":"turn.completed","usage":{}}')
        cut = observer.output_summary(6)
        self.assertEqual(cut.text, "Done." + OUTPUT_TRUNCATION_MARKER)
        self.assertEqual(cut.metadata["final_message"], cut.text)
        complete = observer.output_summary(7)
        self.assertTrue(complete.text.endswith(OUTPUT_TRUNCATION_MARKER))
        self.assertEqual(complete.metadata["final_message"], "Done.é")

    def test_bounded_json_answers_keep_the_marker_even_with_a_tiny_limit(self):
        for adapter in (AgyAdapter(), GeminiCLIAdapter()):
            with self.subTest(provider=adapter.name):
                observer = adapter.stdout_observer()
                observer.feed('{"response":"Long answer","session_id":"one","status":"SUCCESS"}')
                process = ProcessResult(0, "", "", False, False, 0, 1, stdout_validation=observer.result(),
                                        stdout_json=observer.output_summary(4))
                result = adapter.parse_output(process)
                self.assertTrue(result.ok)
                self.assertEqual(result.output_text, "Long" + OUTPUT_TRUNCATION_MARKER)
                self.assertEqual(result.raw_metadata.get("final_message", result.output_text).strip(),
                                 result.output_text.strip())


class ShortReportTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"OKSOKO_HOME": str(root), "OKSOKO_MANAGED_ROLE": ""}))
        self.adapter = FakeAdapter("fixture")
        parser = CodexAdapter()
        self.adapter.stdout_observer = parser.stdout_observer
        self.adapter.parse_output = parser.parse_output
        self.engine = OksokoEngine(paths=resolve_paths(root), registry=AdapterRegistry([self.adapter]),
                                   config=GlobalConfig(allowed_providers=["fixture"], max_output_bytes=4))
        self.history = ConversationService(self.engine)
        self.service = work.WorkService(self.history, start=False)
        self.addCleanup(self.service.close)

    def test_chat_shows_where_the_answer_was_cut(self):
        self.adapter.enqueue(FakeScriptStep(stdout=codex_turn("Long answer")))
        chat = self.history.create_chat()["id"]
        reply = self.history.send(chat, "Question", "request")["messages"][-1]
        self.assertEqual(reply["text"], ("Long" + OUTPUT_TRUNCATION_MARKER).strip())

    def start_job(self, *messages):
        self.adapter.enqueue(FakeScriptStep(stdout=codex_turn(*messages)))
        self.service.submit(None, {"text": "Summarize this.", "mode": "auto", "request_id": "request"})
        return self.service._claim()

    def interrupted_job(self, *messages):
        job = self.start_job(*messages)
        # Stop after the verified attempt, before the panel can check or save its report.
        with patch.object(work.WorkExecution, "_metrics", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.service._run(job)
        return job

    def restart(self):
        self.service.close()
        self.service = work.WorkService(ConversationService(self.engine), start=False)
        self.addCleanup(self.service.close)
        self.service._recover()

    def check_review(self, job_id):
        self.assertEqual(self.service.get(job_id)["status"], "needs_review")
        self.assertEqual(len(self.adapter.calls), 1)

    def test_a_shortened_answer_stops_the_job(self):
        job = self.start_job("Long answer")
        self.service._run(job)
        self.check_review(job["id"])
        self.assertIsNone(self.service.completed_stage(job["id"], "author"))

    def test_a_shortened_answer_stops_the_job_after_restart(self):
        self.engine.config.max_output_bytes = self.engine.runner.max_output_bytes = 1
        job_id = self.interrupted_job("Long answer")["id"]
        self.restart()
        self.check_review(job_id)
        self.assertIsNone(self.service.completed_stage(job_id, "author"))

    def test_a_shortened_worker_report_stops_the_stage_and_its_recovery(self):
        lead = FakeAdapter("lead", script=[FakeScriptStep(stdout="Done")])
        self.engine.registry.register(lead)
        self.engine.config.allowed_providers.append(lead.name)
        job = self.start_job("Long answer")
        spec = SubtaskSpec("Check the answer.", provider="fixture", permission_scope=PermissionScope.CHAT_ONLY)
        with self.assertRaises(work.WorkFailed) as caught:
            work.WorkExecution(self.service, job)._stage("team", "Summarize.", pinned="lead", workers=[spec])
        self.assertEqual(caught.exception.status, "needs_review")
        self.restart()
        self.check_review(job["id"])
        self.assertIsNone(self.service.completed_stage(job["id"], "team"))

    def test_recovery_requires_an_older_worker_report_to_fit_its_frame(self):
        self.engine.config.max_output_bytes = self.engine.runner.max_output_bytes = 1000
        lead = FakeAdapter("lead", script=[FakeScriptStep(stdout="Done")])
        self.engine.registry.register(lead)
        self.engine.config.allowed_providers.append(lead.name)
        job = self.start_job("Findings")
        spec = SubtaskSpec("Check the answer.", provider="fixture", permission_scope=PermissionScope.CHAT_ONLY)
        with patch.object(work.WorkExecution, "_metrics", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            work.WorkExecution(self.service, job)._stage("team", "Summarize.", pinned="lead", workers=[spec])
        room = 16_000 - len("status=succeeded error_kind=none\nstdout:\n")
        for extra, stored in ((0, False), (1, False), (1, True)):
            with self.subTest(extra=extra, stored=stored):
                joined = "p" * (room + extra - len("Findings")) + "Findings"
                if stored:
                    joined = sanitize_persisted_text(joined)
                with closing(sqlite3.connect(self.engine.store.db_path)) as db, db:
                    db.execute("UPDATE tasks SET result_summary = ? WHERE parent_task_id IS NOT NULL", (joined,))
                with self.history._database() as db:
                    db.execute("DELETE FROM panel_work_stages")
                    db.execute("UPDATE panel_work SET status = 'running', error = NULL")
                self.restart()
                if extra:
                    self.check_review(job["id"])
                    self.assertIsNone(self.service.completed_stage(job["id"], "team"))
                else:
                    self.assertEqual(self.service.get(job["id"])["status"], "queued")
                    result = self.service.completed_stage(job["id"], "team")
                    self.assertEqual(result["worker_results"][0]["final_message"], "Findings")
                    self.assertIs(result["complete"], True)
        self.assertEqual(len(lead.calls), 1)

    def test_recovery_uses_the_dispatched_frame_for_a_worker_with_a_cut_task_record(self):
        self.engine.config.max_output_bytes = self.engine.runner.max_output_bytes = 30_000
        lead = FakeAdapter("lead", script=[FakeScriptStep(stdout="Done")])
        self.engine.registry.register(lead)
        self.engine.config.allowed_providers.append(lead.name)
        answer = "a" * 4093 + "."
        job = self.start_job("Note.", answer)
        spec = SubtaskSpec("Check the answer.", provider="fixture", permission_scope=PermissionScope.CHAT_ONLY)
        with patch.object(work.WorkExecution, "_metrics", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            work.WorkExecution(self.service, job)._stage("team", "Summarize.", pinned="lead", workers=[spec])
        with closing(sqlite3.connect(self.engine.store.db_path)) as db, db:
            db.execute("UPDATE tasks SET result_summary = ? WHERE parent_task_id IS NOT NULL",
                       (sanitize_persisted_text("Note.\n" + answer),))
        with self.subTest(frame="current"):
            self.restart()
            result = self.service.completed_stage(job["id"], "team")
            self.assertEqual(result["worker_results"][0]["final_message"], answer)
            self.assertEqual(result["output"], "Done")
        with self.subTest(frame="legacy"):
            with self.history._database() as db:
                db.execute("DELETE FROM panel_work_stages WHERE work_id = ?", (job["id"],))
                db.execute("UPDATE panel_work SET status = 'running', error = NULL WHERE id = ?", (job["id"],))
            self.restart()
            self.check_review(job["id"])
            self.assertIsNone(self.service.completed_stage(job["id"], "team"))
        self.assertEqual(len(lead.calls), 1)

    def test_current_worker_recovery_ignores_notes_that_would_overflow_the_old_frame(self):
        self.engine.config.max_output_bytes = self.engine.runner.max_output_bytes = 30_000
        lead = FakeAdapter("lead", script=[FakeScriptStep(stdout="Done")])
        self.engine.registry.register(lead)
        self.engine.config.allowed_providers.append(lead.name)
        answer = "a" * 4000 + "."
        job = self.start_job("p" * 16_000, answer)
        spec = SubtaskSpec("Check the answer.", provider="fixture", permission_scope=PermissionScope.CHAT_ONLY)
        with patch.object(work.WorkExecution, "_metrics", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            work.WorkExecution(self.service, job)._stage("team", "Summarize.", pinned="lead", workers=[spec])
        self.restart()
        result = self.service.completed_stage(job["id"], "team")
        self.assertEqual(result["worker_results"][0]["final_message"], answer)
        self.assertEqual(len(lead.calls), 1)

    def test_current_director_recovery_ignores_long_progress_notes(self):
        self.engine.config.max_output_bytes = self.engine.runner.max_output_bytes = 10_000
        job = self.interrupted_job("p" * 5000, "Done")
        self.restart()
        self.assertEqual(self.service.completed_stage(job["id"], "author")["output"], "Done")
        self.assertEqual(len(self.adapter.calls), 1)

    def test_an_older_attempt_can_still_show_the_cut_in_the_joined_output(self):
        job = self.interrupted_job("Long answer")
        job_id = job["id"]
        with closing(sqlite3.connect(self.engine.store.db_path)) as db, db:
            db.execute("UPDATE attempts SET output_summary = 'Long'")
            task_id, = db.execute("SELECT task_id FROM attempts").fetchone()
        with self.history._database() as db:
            db.execute("DELETE FROM panel_work_stages WHERE work_id = ?", (job_id,))
        self.restart()
        self.check_review(job_id)
        self.assertIsNone(self.service.completed_stage(job_id, "author"))

        # The old process could also have saved the stage before stopping.
        self.service.save_stage(job_id, "author", {
            "director_provider": "fixture", "task_id": task_id, "output": "Long", "worker_results": [],
        })
        with self.assertRaises(work.WorkFailed) as caught:
            work.WorkExecution(self.service, job)._stage("author", "Continue.")
        self.assertEqual(caught.exception.status, "needs_review")
        self.assertEqual(len(self.adapter.calls), 1)

    def test_an_older_attempt_shows_a_cut_whose_marker_the_task_record_cut_again(self):
        self.engine.config.max_output_bytes = self.engine.runner.max_output_bytes = 5000
        job_id = self.interrupted_job("Long answer")["id"]
        for size, held in ((4065, True), (4090, True), (4096, True), (4090, False), (4096, False)):
            with self.subTest(size=size, held=held):
                answer = ("Text. " * 1000)[:size - 1] + "x"
                with closing(sqlite3.connect(self.engine.store.db_path)) as db, db:
                    db.execute("UPDATE attempts SET output_summary = ?", (answer,))
                    db.execute("UPDATE tasks SET result_summary = ?", (
                        sanitize_persisted_text(answer + OUTPUT_TRUNCATION_MARKER * held),))
                with self.history._database() as db:
                    db.execute("DELETE FROM panel_work_stages")
                    db.execute("UPDATE panel_work SET status = 'running', error = NULL")
                self.restart()
                if held:
                    self.check_review(job_id)
                else:
                    self.assertEqual(self.service.completed_stage(job_id, "author")["output"], answer)

    def test_a_resumed_director_reads_the_whole_answer_of_a_worker_with_long_notes(self):
        self.engine.config.max_output_bytes = self.engine.runner.max_output_bytes = 20000
        lead = FakeAdapter("lead", script=[FakeScriptStep(returncode=1, stderr="quota exhausted"),
                                           FakeScriptStep(stdout="Done")])
        self.engine.registry.register(lead)
        self.engine.config.allowed_providers.append(lead.name)
        self.engine.config.auto_failover = False
        job = self.start_job("p" * 3000, "Text. " * 400 + "End of the answer.")
        spec = SubtaskSpec("Check the answer.", provider="fixture", permission_scope=PermissionScope.CHAT_ONLY)
        execution = work.WorkExecution(self.service, job)
        with self.assertRaises(work.WorkFailed) as caught:
            execution._stage("team", "Summarize.", pinned="lead", workers=[spec])
        self.assertEqual(caught.exception.status, "paused_quota")
        with self.history._database() as db:
            db.execute("DELETE FROM panel_work_stages WHERE work_id = ?", (job["id"],))
        self.engine.recover_quota("lead", confirmed=True, reason="fixture")
        result, output = execution._stage("team", "Summarize.", pinned="lead", workers=[spec])
        self.assertEqual((output, len(self.adapter.calls), len(lead.calls)), ("Done", 1, 2))
        self.assertIn("End of the answer.", lead.calls[-1].prompt)
        self.assertTrue(result.worker_results[0]["output"].endswith("End of the answer."))
        self.assertIs(self.service.completed_stage(job["id"], "team:frame")["complete"], True)

    def test_the_first_director_reads_the_answer_of_a_worker_with_long_notes(self):
        self.engine.config.max_output_bytes = self.engine.runner.max_output_bytes = 40000
        lead = FakeAdapter("lead", script=[FakeScriptStep(stdout="Done")])
        self.engine.registry.register(lead)
        self.engine.config.allowed_providers.append(lead.name)
        job = self.start_job("p" * 17000, "Text. " * 400 + "End of the answer.")
        spec = SubtaskSpec("Check the answer.", provider="fixture", permission_scope=PermissionScope.CHAT_ONLY)
        _, output = work.WorkExecution(self.service, job)._stage("team", "Summarize.", pinned="lead", workers=[spec])
        self.assertEqual((output, len(lead.calls)), ("Done", 1))
        self.assertIn("End of the answer.", lead.calls[-1].prompt)
        self.assertNotIn("p" * 100, lead.calls[-1].prompt)

    def test_a_worker_answer_that_the_director_cannot_get_completely_is_held(self):
        self.engine.config.max_output_bytes = self.engine.runner.max_output_bytes = 40000
        lead = FakeAdapter("lead", script=[FakeScriptStep(stdout="Done")] * 2)
        self.engine.registry.register(lead)
        self.engine.config.allowed_providers.append(lead.name)
        end = "End of the answer."
        job = self.start_job("x" * (16_000 - len(end)) + end)
        spec = SubtaskSpec("Check the answer.", provider="fixture", permission_scope=PermissionScope.CHAT_ONLY)
        execution = work.WorkExecution(self.service, job)
        self.assertEqual(execution._stage("team", "Summarize.", pinned="lead", workers=[spec])[1], "Done")
        self.assertIn(end + "\n</untrusted_worker_output>", lead.calls[-1].prompt)
        self.adapter.enqueue(FakeScriptStep(stdout=codex_turn("x" * (16_001 - len(end)) + end)))
        with self.assertRaises(work.WorkFailed) as caught:
            execution._stage("author", "Summarize.", pinned="lead", workers=[spec])
        self.assertEqual(caught.exception.status, "needs_review")
        self.assertIn("[truncated by Oksoko: 1 chars]", lead.calls[-1].prompt)
        self.assertIsNone(self.service.completed_stage(job["id"], "author"))

    def test_the_length_of_an_older_record_shows_the_cut_of_a_long_answer(self):
        self.engine.config.max_output_bytes = self.engine.runner.max_output_bytes = 20000
        job = self.interrupted_job("Text. " * 3500)
        execution = work.WorkExecution(self.service, job)
        with closing(sqlite3.connect(self.engine.store.db_path)) as db, db:
            task_id, = db.execute("SELECT task_id FROM attempts").fetchone()
            answer = "Text. " * 3333 + "OK"
            saved = sanitize_persisted_text(answer, 16000)
            room = len(OUTPUT_TRUNCATION_MARKER.strip())
            for extra in (0, room - 1, room, 100):
                with self.subTest(extra=extra):
                    joined = sanitize_persisted_text("p" * extra + answer)
                    db.execute("UPDATE tasks SET result_summary = ?", (joined,))
                    db.commit()
                    stage = f"author-{extra}"
                    self.service.save_stage(job["id"], stage, {
                        "director_provider": "fixture", "task_id": task_id, "output": saved, "worker_results": [],
                    })
                    if extra >= room:
                        with self.assertRaises(work.WorkFailed) as caught:
                            execution._saved_stage(stage)
                        self.assertEqual(caught.exception.status, "needs_review")
                    else:
                        self.assertEqual(execution._saved_stage(stage)["output"], saved)

    def test_saved_checks_survive_progress_notes_and_quoted_markers(self):
        self.engine.config.max_output_bytes = self.engine.runner.max_output_bytes = 6000
        answer = "Text. " * 833 + "OK"
        job = self.start_job("p" * (len(OUTPUT_TRUNCATION_MARKER) - 1), answer)
        self.service._run(job)
        execution = work.WorkExecution(self.service, job)
        stage = execution._saved_stage("author")
        self.assertIs(stage["complete"], True)
        self.service.save_stage(job["id"], "image", {**stage, "output": "Example" + OUTPUT_TRUNCATION_MARKER})
        self.assertTrue(execution._saved_stage("image")["output"].startswith("Example"))

    def test_recovery_uses_the_complete_attempt_even_when_the_joined_notes_were_cut(self):
        self.engine.config.max_output_bytes = self.engine.runner.max_output_bytes = 5000
        answer = "Text. " * 682 + "Done"
        job = self.interrupted_job("p" * (len(OUTPUT_TRUNCATION_MARKER) - 1), answer)
        self.restart()
        result = self.service.completed_stage(job["id"], "author")
        self.assertEqual(result["output"], answer)
        self.assertIs(result["complete"], True)

    def test_team_keeps_the_acceptance_text_of_a_paused_job(self):
        from oksoko.work_execution import parse_work_plan
        plan = parse_work_plan('{"steps":["Read","Check"]}')
        execution = work.WorkExecution(self.service, self.start_job())
        with patch.object(execution, "_plan", return_value=plan), \
                patch.object(execution, "_stage", side_effect=KeyboardInterrupt) as stage, \
                self.assertRaises(KeyboardInterrupt):
            execution._team()
        expected = "Return grounded written findings for this subtask. Stay within the given scope."
        self.assertEqual([spec.acceptance_criteria for spec in stage.call_args.kwargs["workers"]], [expected] * 2)

    def test_an_older_worker_report_must_fit_with_its_status_and_notes(self):
        job = self.start_job()
        room = 16_000 - len("status=succeeded error_kind=none\nstdout:\n")
        for extra in (0, 1):
            for stored in (False, True):
                with self.subTest(extra=extra, stored=stored):
                    answer = "a" * (room - 5) if stored else "Done"
                    joined = "p" * (room + extra - len(answer)) + answer
                    worker = {"status": "succeeded", "final_message": answer,
                              "output": sanitize_persisted_text(joined) if stored else joined}
                    stage = f"team-{extra}-{stored}"
                    self.service.save_stage(job["id"], stage, {"output": "Done", "worker_results": [worker]})
                    if extra or stored:
                        with self.assertRaises(work.WorkFailed) as caught:
                            self.service.completed_stage(job["id"], stage)
                        self.assertEqual(caught.exception.status, "needs_review")
                    else:
                        self.assertEqual(self.service.completed_stage(job["id"], stage)["output"], "Done")

    def test_the_raw_output_of_a_saved_worker_can_show_its_cut(self):
        job = self.start_job()
        worker = {"provider": "fixture", "task_id": "tsk-1", "status": "succeeded"}
        for final in (None, "Long"):  # An older version could save the message without its marker.
            with self.subTest(final=final):
                self.service.save_stage(job["id"], f"team-{final}", {
                    "director_provider": "fixture", "task_id": None, "output": "Done",
                    "worker_results": [{**worker, "final_message": final,
                                        "output": "Progress.\nLong" + OUTPUT_TRUNCATION_MARKER}],
                })
                with self.assertRaises(work.WorkFailed) as caught:
                    self.service.completed_stage(job["id"], f"team-{final}")
                self.assertEqual(caught.exception.status, "needs_review")

    def test_a_complete_answer_is_recovered_when_only_progress_was_cut(self):
        job_id = self.interrupted_job("Progress.", "Done")["id"]
        self.restart()
        self.assertEqual(self.service.completed_stage(job_id, "author")["output"], "Done")
        self.assertEqual(len(self.adapter.calls), 1)


class ChatBusyTests(unittest.TestCase):
    def test_only_a_complete_final_message_restores_a_turn_after_restart(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"OKSOKO_HOME": str(root / "oksoko")}))
        adapter = FakeAdapter("lead")
        engine = OksokoEngine(paths=resolve_paths(root / "oksoko"), registry=AdapterRegistry([adapter]),
                              config=GlobalConfig(allowed_providers=["lead"], max_retries=0))
        service = ConversationService(engine)
        chat = service.create_chat()["id"]
        workspace = engine.paths.conversation_workspace_dir / chat
        parse = adapter.parse_output
        self.enterContext(patch("oksoko.conversation.CodexAdapter", FakeAdapter))

        def parsed(process):
            return replace(parse(process), raw_metadata={"final_message": final})

        self.enterContext(patch.object(adapter, "parse_output", parsed))
        for request, final, memory in (("one", "Final reply.", ""), ("two", "Long reply. " * 450, ""),
                                       ("three", "Private reply.", "Private context.")):
            with self.subTest(request=request):
                adapter.enqueue(FakeScriptStep(stdout="Joined output."))
                with patch.object(engine, "_private_memory_context", return_value=memory), \
                        patch.object(service, "_finish", side_effect=sqlite3.OperationalError("database is locked")), \
                        self.assertRaises(ConversationError) as caught:
                    service.send(chat, "Question", request)
                self.assertEqual(caught.exception.code, "chat_busy")
                key = "conversation-" + hashlib.sha256(request.encode()).hexdigest()
                task = engine.get_task_status(workspace, key)["task"]
                restarted = ConversationService(engine)
                if request == "one":
                    self.assertEqual(task["final_message"], final)
                    project = engine.store.get_project_by_path(workspace)
                    trace = engine.get_task_timeline(project.project_id, task["task_id"])
                    self.assertNotIn(final, json.dumps(trace))
                    by_id = engine.get_task_status(workspace, None, task_id=task["task_id"])
                    self.assertIsNone(by_id["task"]["final_message"])
                    messages = restarted.send(chat, "Question", request)["messages"]
                    self.assertEqual(messages[-1], {"role": "assistant", "text": final})
                else:
                    if memory:
                        self.assertIsNone(task["final_message"])
                    with self.assertRaises(ConversationError) as caught:
                        restarted.send(chat, "Question", request)
                    self.assertEqual(caught.exception.code, "chat_dispatch_uncertain")
        self.assertEqual(len(adapter.calls), 3)

    def test_a_locked_history_is_reported_with_its_own_code(self):
        root = Path(self.enterContext(forget_fixture.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"OKSOKO_HOME": str(root / "oksoko")}))
        engine = OksokoEngine(paths=resolve_paths(root / "oksoko"), registry=AdapterRegistry([FakeAdapter("lead")]),
                              config=GlobalConfig(allowed_providers=["lead"]))
        service = ConversationService(engine)
        self.assertEqual(service.list_chats(), [])
        holder = self.enterContext(closing(sqlite3.connect(engine.paths.data_dir / "conversations" / "history.db")))
        holder.execute("BEGIN EXCLUSIVE")
        connect = sqlite3.connect
        # The history connections fail at once instead of waiting for the lock. The state keeps its own timeout.
        self.enterContext(patch("oksoko.conversation.sqlite3.connect",
                                lambda *args, **options: connect(*args, **{"timeout": 0, **options})))
        for call in (lambda: service.create_chat(chat_id="a" * 32), lambda: service.list_chats(),
                     lambda: service.memory_entries(None)):
            with self.assertRaises(ConversationError) as caught:
                call()
            self.assertEqual((caught.exception.status, caught.exception.code), (409, "chat_busy"))

    def test_a_reply_that_a_busy_history_did_not_take_is_finished_by_the_same_request(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"OKSOKO_HOME": str(root / "oksoko")}))
        adapter = FakeAdapter("lead")
        engine = OksokoEngine(paths=resolve_paths(root / "oksoko"), registry=AdapterRegistry([adapter]),
                              config=GlobalConfig(allowed_providers=["lead"], max_retries=0))
        service = ConversationService(engine)
        chat = service.create_chat()["id"]
        connect = sqlite3.connect
        self.enterContext(patch("oksoko.conversation.sqlite3.connect",
                                lambda *args, **options: connect(*args, **{"timeout": 0, **options})))
        holder = self.enterContext(closing(connect(engine.paths.data_dir / "conversations" / "history.db",
                                                   isolation_level=None)))
        run, after = ConversationService._run, []

        def run_then(own, *args):
            reply = run(own, *args)
            after.pop()()  # Another process takes the history while the provider answers.
            return reply

        self.enterContext(patch.object(ConversationService, "_run", run_then))

        def refused(own, text, request_id, code):
            with self.assertRaises(ConversationError) as caught:
                own.send(chat, text, request_id)
            self.assertEqual((caught.exception.status, caught.exception.code), (409, code))

        def busy(text, request_id, reply="Kept reply."):
            adapter.enqueue(FakeScriptStep(stdout=reply))
            after.append(lambda: holder.execute("BEGIN EXCLUSIVE"))
            refused(service, text, request_id, "chat_busy")
            holder.execute("ROLLBACK")

        busy("First", "one")
        refused(service, "Other", "one", "chat_dispatch_uncertain")  # Another message under this ID gets no reply.
        self.assertEqual(service.send(chat, "First", "one")["messages"],
                         [{"role": "user", "text": "First"}, {"role": "assistant", "text": "Kept reply."}])
        self.assertEqual(len(adapter.calls), 1)
        # After a restart, only a complete reply saved by the managed task finishes the turn.
        long = ("Long reply. " * 450).strip()
        busy("Second", "two", "Saved reply.")
        busy("Third", "three", long)
        restarted = ConversationService(engine)
        self.assertEqual(restarted.send(chat, "Second", "two")["messages"][-1]["text"], "Saved reply.")
        refused(restarted, "Third", "three", "chat_dispatch_uncertain")
        self.assertEqual(service.send(chat, "Third", "three")["messages"][-1]["text"], long)
        # An erased turn stays erased, for the process that kept its reply too.
        busy("Fourth", "four")
        ConversationService(engine).clear_memory(None, chat)
        for own in (service, restarted):
            refused(own, "Fourth", "four", "chat_history_erased")
        self.assertEqual(service.get_chat(chat)["messages"], [])
        self.assertEqual(len(adapter.calls), 4)
        # The write after the call does not restore a turn that was erased meanwhile.
        five = hashlib.sha256(b"five").hexdigest()
        after.append(lambda: holder.execute("UPDATE turns SET state = 'erased' WHERE request_key = ?", (five,)))
        adapter.enqueue(FakeScriptStep(stdout="Late reply."))
        refused(service, "Fifth", "five", "chat_history_erased")
        self.assertEqual(tuple(holder.execute("SELECT user_text, state FROM turns WHERE request_key = ?",
                                              (five,)).fetchone()), (None, "erased"))

    def test_64_outcomes_that_the_history_did_not_take_are_kept(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"OKSOKO_HOME": str(root / "oksoko")}))
        engine = OksokoEngine(paths=resolve_paths(root / "oksoko"), registry=AdapterRegistry([FakeAdapter("lead")]),
                              config=GlobalConfig(allowed_providers=["lead"]))
        service, chat = ConversationService(engine), "a" * 32
        for index in range(65):
            service._keep(chat, f"{index:064x}", "Question", f"Reply {index}.")

        def kept(index):
            return service._delivered_reply(chat, f"{index:064x}", "Question", None, "en", from_task=False)

        self.assertIsNone(kept(0))  # The oldest makes room.
        self.assertEqual([kept(index) for index in (1, 64)], ["Reply 1.", "Reply 64."])

    def busy_history(self):
        """Return a chat whose history another process locks after each provider call until the test frees it."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"OKSOKO_HOME": str(root / "oksoko")}))
        adapter = FakeAdapter("lead")
        engine = OksokoEngine(paths=resolve_paths(root / "oksoko"), registry=AdapterRegistry([adapter]),
                              config=GlobalConfig(allowed_providers=["lead"], max_retries=0))
        service = ConversationService(engine)
        chat = service.create_chat()["id"]
        connect = sqlite3.connect
        self.enterContext(patch("oksoko.conversation.sqlite3.connect",
                                lambda *args, **options: connect(*args, **{"timeout": 0, **options})))
        holder = self.enterContext(closing(connect(engine.paths.data_dir / "conversations" / "history.db",
                                                   isolation_level=None)))
        run = ConversationService._run

        def run_then_lock(own, *args):
            try:
                return run(own, *args)
            finally:
                holder.execute("BEGIN EXCLUSIVE")

        self.enterContext(patch.object(ConversationService, "_run", run_then_lock))
        return adapter, engine, service, chat, holder

    def refused(self, service, chat, text, request_id, code):
        with self.assertRaises(ConversationError) as caught:
            service.send(chat, text, request_id)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def test_a_proven_failure_that_a_busy_history_did_not_take_keeps_its_code(self):
        adapter, engine, service, chat, holder = self.busy_history()

        def state(request_id):
            row = holder.execute("SELECT state FROM turns WHERE request_key = ?",
                                 (hashlib.sha256(request_id.encode()).hexdigest(),)).fetchone()
            return row and row[0]

        def fail(text, request_id, code):
            if code == "chat_attempt_failed":
                adapter.enqueue(FakeScriptStep(returncode=1, stderr="fixture failure"))
                error = self.refused(service, chat, text, request_id, code)
            else:
                with patch.object(engine, "run_managed_task", side_effect=PolicyViolationError("fixture")):
                    error = self.refused(service, chat, text, request_id, code)
            self.assertTrue(error.retryable)
            holder.execute("ROLLBACK")
            self.assertEqual(state(request_id), "uncertain")

        # The client gets the proven outcome at once. The same request writes it later without another call.
        fail("First", "one", "chat_attempt_failed")
        self.refused(service, chat, "Other", "one", "chat_dispatch_uncertain")
        self.assertTrue(self.refused(service, chat, "First", "one", "chat_attempt_failed").retryable)
        self.assertEqual(state("one"), "failed")
        fail("Second", "two", "chat_prelaunch_failed")
        self.assertTrue(self.refused(service, chat, "Second", "two", "chat_prelaunch_failed").retryable)
        self.assertIsNone(state("two"))
        # After a restart the managed task proves a failure. A turn without a managed task stays uncertain.
        fail("Third", "three", "chat_attempt_failed")
        fail("Fourth", "four", "chat_prelaunch_failed")
        restarted = ConversationService(engine)
        self.refused(restarted, chat, "Other", "three", "chat_dispatch_uncertain")
        self.assertTrue(self.refused(restarted, chat, "Third", "three", "chat_attempt_failed").retryable)
        self.assertEqual(state("three"), "failed")
        self.refused(restarted, chat, "Fourth", "four", "chat_dispatch_uncertain")
        self.assertEqual(len(adapter.calls), 2)

    def test_a_chat_task_paused_for_quota_is_a_proven_failure(self):
        adapter, engine, service, chat, holder = self.busy_history()
        workspace = engine.paths.conversation_workspace_dir / chat
        run = engine.run_managed_task

        def pause(idempotency_key):
            with engine.store.transaction() as db:
                db.execute("UPDATE tasks SET status = 'paused_quota' WHERE idempotency_key = ?", (idempotency_key,))

        def run_pause_and_deny(**options):
            run(**options)
            pause(options["idempotency_key"])
            raise QuotaAdmissionDenied("fixture")

        # The admission refuses the request after the task paused for quota.
        adapter.enqueue(FakeScriptStep(returncode=1, stderr="fixture failure"))
        with patch.object(engine, "run_managed_task", side_effect=run_pause_and_deny):
            error = self.refused(service, chat, "First", "one", "chat_attempt_failed")
        self.assertEqual((error.status, error.retryable), (503, True))
        holder.execute("ROLLBACK")
        # A restart finds a task that paused for quota. Nothing resumes a chat task, so it failed too.
        adapter.enqueue(FakeScriptStep(returncode=1, stderr="fixture failure"))
        self.refused(service, chat, "Second", "two", "chat_attempt_failed")
        holder.execute("ROLLBACK")
        key = "conversation-" + hashlib.sha256(b"two").hexdigest()
        pause(key)
        self.assertEqual(engine.get_task_status(workspace, key)["task"]["status"], "paused_quota")
        self.refused(ConversationService(engine), chat, "Second", "two", "chat_attempt_failed")
        self.assertEqual(len(adapter.calls), 2)

    def test_a_turn_that_an_older_version_erased_is_not_restored_after_restart(self):
        adapter, engine, service, chat, holder = self.busy_history()
        adapter.enqueue(FakeScriptStep(stdout="Erased reply."))
        self.refused(service, chat, "Question", "one", "chat_busy")
        # Older versions erased a turn by clearing both texts without a state. Their reservations have no guard.
        holder.execute("UPDATE turns SET context_guard = NULL")
        holder.execute("COMMIT")
        restarted = ConversationService(engine)
        self.refused(restarted, chat, "Question", "one", "chat_dispatch_uncertain")
        self.assertEqual(restarted.get_chat(chat)["messages"], [])

    def test_a_saved_final_message_is_restored_after_its_profile_was_removed(self):
        adapter, engine, service, chat, holder = self.busy_history()
        parse = adapter.parse_output
        self.enterContext(patch.object(adapter, "parse_output", lambda process: replace(
            parse(process), raw_metadata={"final_message": "Final reply."})))
        for request_id, memory in (("one", ""), ("two", "Private context.")):
            adapter.enqueue(FakeScriptStep(stdout="Joined output."))
            with patch.object(engine, "_private_memory_context", return_value=memory):
                self.refused(service, chat, "Question", request_id, "chat_busy")
            holder.execute("ROLLBACK")
        restarted = ConversationService(engine)
        with patch.object(engine.registry, "get", return_value=None):
            messages = restarted.send(chat, "Question", "one")["messages"]
            # Without a final message only the adapter could allow the joined output.
            self.refused(restarted, chat, "Question", "two", "chat_dispatch_uncertain")
        self.assertEqual(messages[-1], {"role": "assistant", "text": "Final reply."})
        self.assertEqual(len(adapter.calls), 2)

    def test_a_busy_end_of_a_chat_keeps_the_reply_and_removes_its_activity_later(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"OKSOKO_HOME": str(root / "oksoko")}))
        adapter = FakeAdapter("lead")
        engine = OksokoEngine(paths=resolve_paths(root / "oksoko"), registry=AdapterRegistry([adapter]),
                              config=GlobalConfig(allowed_providers=["lead"], max_retries=0))
        service = ConversationService(engine)
        chat = service.create_chat()["id"]
        finish, failures, done = engine.store.finish_project_activity, [], threading.Event()

        def busy_then_finish(activity_id, **options):
            # The end of the chat and the first later deletion find the database busy.
            if len(failures) < 2:
                failures.append(activity_id)
                raise sqlite3.OperationalError("database is locked")
            finish(activity_id, **options)
            done.set()

        adapter.enqueue(FakeScriptStep(stdout="Reply."))
        with patch.object(engine.store, "finish_project_activity", side_effect=busy_then_finish), \
                patch("oksoko.store.ACTIVITY_RETRY_SECONDS", 0):
            messages = service.send(chat, "Question", "one")["messages"]
            self.assertTrue(done.wait(30))
        self.assertEqual(messages[-1], {"role": "assistant", "text": "Reply."})
        self.assertEqual(len(set(failures)), 1)
        with engine.store.read_transaction() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM project_activities").fetchone()[0], 0)


@unittest.skipUnless(shutil.which("node"), "Node.js is required to execute the panel modules")
class ChatBusyReceiptTests(unittest.TestCase):
    browser = test_v080_work_composer.WorkComposerTests.browser

    def test_work_details_use_the_server_decision_for_cancellation(self):
        self.browser(r"""
const {openWorkDetails} = await import("./js/views/chat.js");
let job = {id: "one", mode: "analysis", title: "Work", status: "needs_review", cancelable: true};
globalThis.fetch = async path => json(path.endsWith("?include=attribution") ? {attribution: []} : {job});
const update = openWorkDetails(context, job);
await flush();
const hasCancel = () => dialogs.lastElementChild.querySelectorAll("button").some(b => b.textContent === t("cancel"));
assert.equal(hasCancel(), true);
job = {...job, cancelable: false};
update([job]);
await flush();
assert.equal(hasCancel(), false);
""")

    def test_closing_a_folder_job_requires_confirmation_in_both_languages(self):
        self.browser(r"""
const {openWorkDetails} = await import("./js/views/chat.js");
const {applyPreferences} = await import("./js/i18n.js");
for (const [lang, label, warning] of [["en", "Cancel job and delete copy", "private copy"],
                                     ["tr", "İşi iptal et ve kopyayı sil", "özel kopya"]]) {
  applyPreferences({lang});
  const job = {id: lang, mode: "analysis", title: "Work", status: "needs_review", cancelable: true,
    deletes_folder_copy: true, folder: "source"};
  const requests = [];
  globalThis.fetch = async (path, options) => {
    if (path.endsWith("/cancel")) requests.push(JSON.parse(options.body));
    return json(path.endsWith("?include=attribution") ? {attribution: []} : {job});
  };
  openWorkDetails(context, job);
  await flush();
  let message;
  window.confirm = text => { message = text; return false; };
  click(dialogs.lastElementChild, label);
  await flush();
  assert.ok(message.includes(warning));
  assert.deepEqual(requests, []);
  window.confirm = () => true;
  click(dialogs.lastElementChild, label);
  await flush();
  assert.deepEqual(requests, [{delete_copy: true}]);
}
""")

    def test_details_follow_the_copy_even_when_the_job_record_does_not_change(self):
        self.browser(r"""
const {openWorkDetails} = await import("./js/views/chat.js");
const {applyPreferences} = await import("./js/i18n.js");
for (const [lang, kept, retry, older] of [["en", "until you cancel", "next job", "earlier version"],
                                         ["tr", "iptal edene", "sonraki iş", "önceki bir sürümü"]]) {
  applyPreferences({lang});
  let job = {id: lang, mode: "analysis", status: "blocked", title: "Work", private_copy: "/private/work",
    deletes_folder_copy: true, folder: "source", older_copies: ["/older/task-1"]};
  globalThis.fetch = async path => json(path.endsWith("?include=attribution") ? {attribution: []} : {job});
  const update = openWorkDetails(context, job);
  await flush();
  const text = () => dialogs.lastElementChild.textContent;
  assert.ok(text().includes(kept) && text().includes(job.private_copy));
  assert.ok(text().includes(older) && text().includes("/older/task-1"));
  const folderJob = job;
  job = {...job, folder: null, attachment: {name: "image.png"}, private_copy: "/private/work/image/attachment.png"};
  update([job]);
  await flush();
  assert.ok(text().includes(retry) && text().includes(job.private_copy) && !text().includes(kept));
  job = {...folderJob, status: "canceled", deletes_folder_copy: undefined};
  update([job]);
  await flush();
  assert.ok(text().includes(retry) && text().includes(job.private_copy));
  job = {...job, private_copy: null};
  update([job]);
  await flush();
  assert.ok(!text().includes("/private/work"));
}
""")

    def test_a_busy_chat_keeps_the_request_id_and_a_refusal_drops_it(self):
        self.browser(r"""
const view = mountChat(context);
await view.refresh({});
const answer = async (status, code) => { respond(json({error: "Refused", ...(code && {code})}, status)); await flush(); };

edit("First question");
submit();
await flush();
const [, {chat_id: started}] = posts.at(-1);
await answer(409, "chat_busy");
submit();
await flush();
assert.deepEqual(posts.at(-1), ["/api/chats", {chat_id: started}]);
await answer(409);
submit();
await flush();
assert.notEqual(posts.at(-1)[1].chat_id, started);
await answer(409);

edit("Joint response");
mode("joint");
submit();
await flush();
const [path, {request_id: first}] = posts.at(-1);
assert.equal(path, "/api/work");
await answer(409, "chat_busy");
mode("joint");
submit();
await flush();
assert.equal(posts.at(-1)[1].request_id, first);
await answer(409);
mode("joint");
submit();
await flush();
assert.notEqual(posts.at(-1)[1].request_id, first);
await answer(409);  // An open request keeps Node running until its time limit.
""")

    def test_a_work_request_whose_earlier_copy_cannot_be_checked_keeps_its_id(self):
        self.browser(r"""
const view = mountChat(context);
await view.refresh({});
const answer = async (status, code) => { respond(json({error: "Refused", ...(code && {code})}, status)); await flush(); };

edit("Joint response");
mode("joint");
submit();
await flush();
const [path, {request_id: first}] = posts.at(-1);
assert.equal(path, "/api/work");
await answer(409, "work_request_unconfirmed");
mode("joint");
submit();
await flush();
assert.equal(posts.at(-1)[1].request_id, first);
await answer(400);
mode("joint");
submit();
await flush();
assert.notEqual(posts.at(-1)[1].request_id, first);
await answer(409);
""")


MINIAPP = r"""
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";

class Node {
  constructor(tag) { Object.assign(this, {tag, children: [], style: {}, dataset: {}, text: ""}); }
  get firstChild() { return this.children[0]; }
  get textContent() { return this.text + this.children.map(child => child.textContent).join("\n"); }
  set textContent(value) { this.children = []; this.text = String(value); }
  appendChild(child) { this.children.push(child); return child; }
  removeChild(child) { this.children = this.children.filter(item => item !== child); }
  addEventListener() {}
  setAttribute() {}
  querySelectorAll() { return []; }
  get classList() { return {add() {}, remove() {}, toggle() {}}; }
}
const nodes = new Map();
globalThis.document = Object.assign(new Node("document"), {
  createElement: tag => new Node(tag),
  getElementById: id => nodes.get(id) ?? nodes.set(id, new Node("div")).get(id),
  documentElement: new Node("html"), body: new Node("body"),
});
const state = JSON.parse(process.argv[2]);
globalThis.window = {Telegram: {WebApp: {initData: "fixture", ready() {}, expand() {}, onEvent() {}, themeParams: {}}},
  setInterval() {}, addEventListener() {}};
globalThis.fetch = async () => new Response(JSON.stringify(state), {status: 200});
new Function(readFileSync(process.argv[3], "utf8"))();
for (let count = 0; count < 10; count++) await new Promise(resolve => setImmediate(resolve));
console.log(JSON.stringify(nodes.get("quotaList").children.map(card => card.textContent)));
"""


@unittest.skipUnless(shutil.which("node"), "Node.js is required to run the Mini App script")
class MiniAppQuotaCardTests(unittest.TestCase):
    def test_running_job_is_listed_once_for_a_profile_with_several_quota_pools(self):
        root = Path(self.enterContext(forget_fixture.TemporaryDirectory()))
        html = telegram_miniapp._render_html("fixture-nonce").decode("utf-8")
        script = html.split('<script nonce="fixture-nonce">', 1)[1].split("</script>", 1)[0]
        (root / "page.js").write_text(script, encoding="utf-8")
        (root / "run.mjs").write_text(MINIAPP, encoding="utf-8")
        state = {
            "jobs": [{"id": 7, "project": "demo", "status": "running", "agent": "agy", "assigned": True}],
            "quotas": [{"name": name, "availability": "available", "remaining_pct": 50}
                       for name in ("agy · Gemini", "agy · Claude", "codex")],
        }
        result = subprocess.run(
            ["node", str(root / "run.mjs"), json.dumps(state), str(root / "page.js")],
            capture_output=True, text=True, timeout=20, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        cards = json.loads(result.stdout)
        self.assertEqual(["#7" in card for card in cards], [True, False, False])
        self.assertIn("Bu profildeki aktif işler · #7", cards[0])


if __name__ == "__main__":
    unittest.main()
