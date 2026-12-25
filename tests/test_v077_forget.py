"""Offline regression coverage for project archival and digest-bound approvals."""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import shutil
import sqlite3
import threading
import time
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from oksoko import git_utils
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationError, ConversationService
from oksoko.core import OksokoEngine, PolicyViolationError, _unresolved_deliveries
from oksoko.models import Mode, Role, TaskStatus
from oksoko.observability import EVENT_CATALOG
from oksoko.platform import UnsafePathError, get_platform
from oksoko.store import FencingTokenError, StateStore, StoreError
from oksoko.web import PanelJobs
from oksoko.work import WorkService

import test_telegram_bot as telegram


class ForgetTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.paths = resolve_paths(self.root / "oksoko")
        self.project = self.root / "checkouts" / "demo"
        self.project.mkdir(parents=True)
        self.file = self.project / "project.txt"
        self.file.write_text("Keep this file.", encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {"OKSOKO_HOME": str(self.root / "oksoko"),
                                                "OKSOKO_WEB_PROJECT_ROOT": str(self.project.parent)}))
        self.adapter = FakeAdapter("fixture", dynamic_handler=lambda *_: FakeScriptStep(stdout="fixture reply"))
        self.engine = OksokoEngine(paths=self.paths, registry=AdapterRegistry([self.adapter]),
                                   config=GlobalConfig(allowed_providers=["fixture"], max_retries=0))
        self.store = self.engine.store
        self.project_id = self.engine.init_project(self.project).project_id

    def forget(self, **kwargs):
        return self.engine.forget_project(self.project_id, confirm=True, **kwargs)

    def task(self, session, project_id=None, *, source_id=None):
        project_id = project_id or self.project_id
        task, _ = self.store.create_task(
            project_id=project_id, session_id=session.session_id, director_provider="fixture",
            assigned_provider="fixture", role=Role.DIRECTOR, mode=Mode.SOLO, description="Fixture task",
            working_dir=str(self.project), execution_spec={"source_project_id": source_id} if source_id else None,
        )
        return task

    def reserve(self, request_id):
        return self.store.reserve_external_job(project_id=self.project_id, owner_fingerprint="owner",
                                               request_id=request_id, worker_profile="fixture",
                                               request_sha256="a" * 64)["job_id"]

    def work(self):
        service = ConversationService(self.engine)
        return WorkService(service, start=False)

    def submit_subfolder(self, work):
        folder = self.project / "docs"
        folder.mkdir(exist_ok=True)
        return work.submit(None, {"text": "Summarize this subject", "mode": "analysis",
                                  "request_id": "folder-work", "folder": "demo/docs"})

    def report(self, work, job, *, legacy):
        # Seed an earlier completed job as well as a turn derived from its report.
        with work.conversations._database() as db:
            row = db.execute("SELECT folder FROM panel_work WHERE id = ?", (job["id"],)).fetchone()
            binding = json.loads(row["folder"])
            if legacy:
                binding = {key: binding[key] for key in ("path", "identity")}
            db.execute("UPDATE panel_work SET folder = ?, status = 'succeeded' WHERE id = ?",
                       (json.dumps(binding), job["id"]))
            db.execute("INSERT INTO work_context (chat_id,work_id,request,result) VALUES (?,?,?,?)",
                       (job["chat_id"], job["id"], "previous work request", "private report marker"))
            db.execute("""INSERT INTO turns (chat_id, request_key, user_text, assistant_text, state)
                          VALUES (?, 'old-key', 'derived question marker', 'derived answer marker', 'completed')""",
                       (job["chat_id"],))
            return binding

    def test_cli_archives_registration_and_restores_with_fresh_binding(self):
        def cli(*args):
            with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()):
                rc = main(["forget", *args, "--json"], engine=self.engine)
            return rc, stdout.getvalue()

        self.assertEqual(cli(str(self.project))[0], 1)
        self.assertIsNotNone(self.store.get_project(self.project_id))
        rc, stdout = cli(self.project_id, "--confirm")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout)["status"], "forgotten")
        self.assertEqual(self.store.list_projects(), [])
        self.assertEqual(self.file.read_text(encoding="utf-8"), "Keep this file.")
        self.assertEqual(self.forget()["status"], "forgotten")
        self.assertEqual(len(self.store.list_events(event_type="project.forgotten")), 1)
        restored = self.engine.init_project(self.project)
        self.assertNotEqual(restored.project_id, self.project_id)
        self.assertEqual(self.store.list_projects(), [restored])
        self.assertEqual(self.store.list_events(event_type="project.restored")[0]["project_id"], restored.project_id)
        self.assertEqual(self.store.list_tasks(project_id=restored.project_id), [])
        rc, stdout = cli(str(self.project), "--confirm")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout)["project_id"], restored.project_id)

    def test_forget_by_path_does_not_archive_a_new_registration(self):
        other = OksokoEngine(paths=self.paths, registry=AdapterRegistry([]))

        def register_again(project_id):
            other.forget_project(project_id, confirm=True)
            replacement = other.init_project(self.project)
            delivery = self.paths.delivery_location(replacement.project_id, "waiting")
            delivery.mkdir(parents=True)
            (delivery / "manifest.json").write_bytes(b'{"task_id":"waiting","files":[]}')

        with patch.object(self.store, "_release_dead_owners", register_again):
            with self.assertRaisesRegex(StoreError, "project at this path changed"):
                self.engine.forget_project(self.project, confirm=True, discard_deliverables=True)
        self.assertNotEqual(self.engine.require_project(self.project).project_id, self.project_id)
        self.assertFalse(self.store.list_events(event_type="deliverable.discarded"))

    def test_forget_refuses_a_path_registered_during_only_one_lookup(self):
        with self.store.read_transaction() as db:
            row = self.store._forget_target(db, self.project)
        for lookups in ((None, row), (row, None)):
            with self.subTest(initially_registered=lookups[0] is not None):
                with patch.object(self.store, "_forget_target", side_effect=lookups):
                    with self.assertRaisesRegex(StoreError, "project at this path changed"):
                        self.engine.forget_project(self.project, confirm=True)
        self.assertEqual(self.engine.require_project(self.project).project_id, self.project_id)

    def test_forget_refuses_a_rebind_between_lookups(self):
        other = OksokoEngine(paths=self.paths, registry=AdapterRegistry([]))

        def rebind(project_id):
            self.project.rename(self.root / "original")
            self.project.mkdir()
            self.assertTrue(other.rebind_project(self.project, confirm=True)["rebound"])

        with patch.object(self.store, "_release_dead_owners", rebind):
            with self.assertRaisesRegex(StoreError, "project at this path changed"):
                self.forget()
        self.assertEqual(self.engine.require_project(self.project).project_id, self.project_id)

    def test_forget_refuses_a_first_record_of_the_directory_identity_until_it_is_repeated(self):
        with self.store.transaction() as db:
            db.execute("UPDATE projects SET directory_identity = NULL WHERE project_id = ?", (self.project_id,))

        def record(project_id):
            self.assertEqual(self.engine.init_project(self.project).project_id, project_id)

        with patch.object(self.store, "_release_dead_owners", record):
            with self.assertRaisesRegex(StoreError, "project at this path changed"):
                self.forget()
        self.assertEqual(self.engine.require_project(self.project).project_id, self.project_id)
        self.assertEqual(self.forget()["status"], "forgotten")

    def test_forget_lists_waiting_tasks_after_an_interrupted_cancel(self):
        session = self.store.create_director_session(self.project_id, "fixture", Mode.SOLO)
        tasks = {self.task(session).task_id: status for status in ("pending", "paused_quota", "blocked")}
        self.store.release_session(session.session_id)
        with self.store.transaction() as db:
            db.executemany("UPDATE tasks SET status = ? WHERE task_id = ?",
                           [(status, task_id) for task_id, status in tasks.items()])
        for task_id in tasks:
            self.store.request_task_cancel(task_id, project_id=self.project_id)
        blocked = self.forget()
        self.assertEqual(blocked["blockers"], ["blocked_task", "paused_quota_task", "queued_task"])
        self.assertCountEqual(blocked["waiting_tasks"], [{"task_id": key, "status": value}
                                                         for key, value in tasks.items()])
        self.assertEqual(list(self.store.iter_resume_candidates(self.project_id)), [])
        for task_id in tasks:
            self.engine.cancel_task(task_id, project_path=self.project)
        self.assertEqual(self.forget()["status"], "forgotten")

    def test_forget_names_a_worker_task_that_a_stopped_runner_left_before_its_lease(self):
        session = self.store.create_director_session(self.project_id, "fixture", Mode.SOLO)
        worker = self.task(session)
        self.store.release_session(session.session_id)
        with self.store.transaction() as db:  # Like the task of an External Director job whose runner was killed
            db.execute("UPDATE tasks SET role = 'worker' WHERE task_id = ?", (worker.task_id,))
        shutil.rmtree(self.project)
        blocked = self.forget()
        self.assertEqual(blocked["blockers"], ["queued_task"])
        self.assertEqual(blocked["waiting_tasks"], [{"task_id": worker.task_id, "status": "pending"}])
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()):
            rc = main(["--project", str(self.project), "--json", "cancel", worker.task_id], engine=self.engine)
        self.assertEqual((rc, json.loads(stdout.getvalue())["status"]), (0, "canceled"))
        self.assertEqual(self.forget()["status"], "forgotten")

    def test_active_lease_task_and_reservation_each_block(self):
        session = self.store.create_director_session(self.project_id, "fixture", Mode.SOLO)
        self.assertIn("lease", self.forget()["blockers"])
        task = self.task(session)
        with self.store.transaction() as db:
            db.execute("UPDATE leases SET active = 0 WHERE project_id = ?", (self.project_id,))
        self.assertEqual(self.forget()["blockers"], ["queued_task"])
        with self.store.transaction() as db:
            db.execute("UPDATE tasks SET status = 'canceled' WHERE task_id = ?", (task.task_id,))
        self.reserve("reserved")
        self.assertEqual(self.forget()["blockers"], ["external_job"])

    def test_core_lease_inherited_from_a_chat_workspace_blocks(self):
        private = self.root / "scratch"
        private.mkdir()
        project = self.engine.init_project(private)
        session = self.store.create_director_session(project.project_id, "fixture", Mode.SOLO)
        task = self.task(session, project.project_id, source_id=self.project_id)
        with self.store.transaction() as db:
            db.execute("UPDATE tasks SET status = 'needs_review' WHERE task_id = ?", (task.task_id,))
        self.assertEqual(self.forget()["blockers"], ["lease"])

    def test_a_chat_that_was_killed_before_its_launch_does_not_block_for_good(self):
        private = self.root / "scratch"
        private.mkdir()
        project = self.engine.init_project(private)
        session = self.store.create_director_session(project.project_id, "fixture", Mode.SOLO)
        task = self.task(session, project.project_id, source_id=self.project_id)
        with self.store.transaction() as db:
            db.execute("UPDATE tasks SET status = 'running' WHERE task_id = ?", (task.task_id,))
        self.assertEqual(self.forget()["blockers"], ["lease", "running_task"])
        with self.store.transaction() as db:
            db.execute("UPDATE sessions SET owner_pid = 999999999, owner_start_id = 'gone' WHERE session_id = ?",
                       (session.session_id,))
            db.execute("UPDATE leases SET owner_pid = 999999999, owner_start_id = 'gone', pid = 999999999 "
                       "WHERE session_id = ?", (session.session_id,))
        # Nobody can resume or cancel a task of an internal workspace, so it must not hold the project.
        self.assertEqual(self.forget()["status"], "forgotten")
        self.assertEqual(self.store.get_task(task.task_id).status, TaskStatus.PENDING)

    def test_a_damaged_recipe_of_another_task_blocks_without_an_internal_error(self):
        private = self.root / "scratch"
        private.mkdir()
        project = self.engine.init_project(private)
        session = self.store.create_director_session(project.project_id, "fixture", Mode.SOLO)
        task = self.task(session, project.project_id, source_id=self.project_id)
        for damaged in ("not json", "[" * 100_000 + "]" * 100_000, "[]", '{"source_project_id": 7}'):
            with self.subTest(recipe=damaged[:20]):
                with self.store.transaction() as db:
                    db.execute("UPDATE tasks SET execution_spec_json = ? WHERE task_id = ?", (damaged, task.task_id))
                blocked = self.forget()
                self.assertEqual(blocked["status"], "blocked")
                self.assertIn(f"damaged_task_recipe:{project.project_id}:{task.task_id}", blocked["blockers"])
                with self.store.read_transaction() as db:
                    # It could use this project, so its lease counts for a rebind, too.
                    leases = self.store._leases_using_project(db, self.project_id)
                    self.assertIn(project.project_id, [lease["project_id"] for lease in leases])
                    row = db.execute("SELECT * FROM tasks WHERE task_id = ?", (task.task_id,)).fetchone()
                    # A launch must not leave out a source project that the recipe could name.
                    with self.assertRaisesRegex(FencingTokenError, "recipe of this task is damaged"):
                        self.store._launch_source_project(db, row)
        self.assertEqual(self.store.get_project(self.project_id).project_id, self.project_id)
        decoded = StateStore._decode_quota_snapshot("fixture", "[" * 100_000 + "]" * 100_000)
        self.assertEqual(decoded.error_message, "Stored quota snapshot is invalid")

    def test_stale_claims_settle_and_unverifiable_claim_blocks(self):
        session = self.store.create_director_session(self.project_id, "fixture", Mode.SOLO)
        task = self.task(session)
        self.store.transition_task(task.task_id, TaskStatus.CANCELED, expected_session_id=session.session_id,
                                   expected_fencing_token=session.fencing_token)
        self.store.release_session(session.session_id)
        canceled, dead, replaced, unknown = (self.reserve(name) for name in ("canceled", "dead", "replaced", "unknown"))
        with self.store.transaction() as db:
            db.executemany(
                "UPDATE external_job_receipts SET status = 'claimed', runner_pid = ?, runner_start_id = ?, task_id = ? "
                "WHERE job_id = ?",
                [(11, "boot:1", task.task_id, canceled), (12, "boot:1", None, dead),
                 (13, "boot:1", None, replaced), (None, None, None, unknown)],
            )

        platform = get_platform()
        with patch.object(type(platform), "is_pid_alive", side_effect=lambda pid: pid != 12), patch.object(
            type(platform), "process_start_id", return_value="boot:2",
        ):
            self.assertEqual(self.forget()["blockers"], ["external_job"])
        with self.store.transaction() as db:
            statuses = dict(db.execute("SELECT job_id, status FROM external_job_receipts"))
            self.assertEqual(statuses, {canceled: "canceled", dead: "needs_review",
                                        replaced: "needs_review", unknown: "claimed"})
            db.execute("UPDATE external_job_receipts SET status = 'canceled' WHERE job_id = ?", (unknown,))
        self.assertEqual(self.forget()["status"], "forgotten")
        with self.assertRaises(StoreError):
            self.reserve("post-forget")

    def test_digestless_and_pending_deliverables_and_exact_discard(self):
        delivery = self.paths.delivery_location(self.project_id, "worker")
        delivery.mkdir(parents=True)
        self.assertEqual(self.forget(discard_deliverables=True)["blockers"], ["unverified_deliverable"])
        manifest = delivery / "manifest.json"
        original = b'{"task_id":"worker","files":[]}'
        digest = hashlib.sha256(original).hexdigest()
        manifest.write_bytes(original)
        self.store.append_event("deliverable.applied", "test", {}, project_id=self.project_id, task_id="worker")
        self.assertEqual(self.forget()["blockers"], ["deliverable"])
        discarded = self.forget(discard_deliverables=True)
        self.assertEqual(discarded["discarded_deliverables"], [{"task_id": "worker", "manifest_sha256": digest}])
        self.engine.init_project(self.project)
        self.assertTrue(self.engine.inspect_deliverable(self.project, "worker")["discarded"])
        self.assertEqual(self.engine.list_deliverables(self.project), [])
        with self.assertRaises((PolicyViolationError, StoreError)):
            self.engine.apply_deliverable(self.project, "worker", confirm=True, expected_manifest_sha256=digest)
        manifest.write_bytes(original + b"\n")
        with self.assertRaises(StoreError):
            self.engine.inspect_deliverable(self.project, "worker")
        self.assertEqual(self.file.read_text(encoding="utf-8"), "Keep this file.")

    def restore_fixture(self):
        checkout = self.project.parent
        for args in (["init", "--template=", "-b", "main"], ["add", "--", "demo/project.txt"],
                     ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                      "commit", "-qm", "Fixture"]):
            result = git_utils._run_git(args, checkout, isolated_config=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        bundle, apply = self.restore_delivery("worker", self.file.name)
        return checkout, bundle, apply

    def restore_delivery(self, task_id, filename):
        handle = git_utils.create_isolated_worktree(self.project, self.root / "workers", task_id)
        (handle.effective_working_dir / filename).write_text("Restored file.", encoding="utf-8")
        bundle = git_utils.capture_worktree_deliverable(
            handle, self.paths.delivery_location(self.project_id), task_id,
        )

        def apply():
            return self.engine.apply_deliverable(
                self.project, task_id, confirm=True, expected_manifest_sha256=bundle.manifest_sha256,
            )

        return bundle, apply

    def interrupt_restore_receipt(self, apply):
        append = self.store.append_event

        def interrupt_receipt(event_type, *args, **kwargs):
            if event_type == "deliverable.applied":
                raise sqlite3.OperationalError("interrupted receipt")
            return append(event_type, *args, **kwargs)

        with patch.object(self.store, "append_event", side_effect=interrupt_receipt):
            with self.assertRaisesRegex(sqlite3.OperationalError, "interrupted receipt"):
                apply()

    def test_an_apply_killed_right_after_it_created_its_journal_blocks_neither_rebind_nor_forget(self):
        checkout, _, _ = self.restore_fixture()
        session = self.store.create_director_session(self.project_id, "deliverable-restore", Mode.SOLO)
        with self.store.transaction() as db:  # Its process is gone.
            db.execute("UPDATE sessions SET owner_pid = 999999999, owner_start_id = 'gone' WHERE session_id = ?",
                       (session.session_id,))
            db.execute("UPDATE leases SET owner_pid = 999999999, owner_start_id = 'gone', pid = 999999999 "
                       "WHERE session_id = ?", (session.session_id,))
        journal = git_utils._restore_state_path(checkout) / "active"
        journal.mkdir(parents=True)
        (journal / "plan.tmp").write_bytes(b"{")  # Staging can have begun, but no plan was published.
        # A copy of the checkout takes its place, with the journal.
        shutil.copytree(checkout.rename(checkout.with_name("original-checkout")), checkout, symlinks=True)
        self.assertEqual(self.engine.rebind_project(self.project)["blockers"], [])
        self.assertTrue(self.engine.rebind_project(self.project, confirm=True)["rebound"])
        self.assertEqual(self.forget(discard_deliverables=True)["status"], "forgotten")
        # A journal with a plan, a commit marker or an original still waits.
        for entry in ("plan.json", "committed", "old-0"):
            (journal / entry).write_bytes(b"")
            with self.subTest(entry=entry):
                self.assertEqual(git_utils.inspect_restore_journals(self.project)[1], [journal])
            (journal / entry).unlink()

    def test_apply_keeps_an_original_whose_plan_was_lost(self):
        checkout, _, apply = self.restore_fixture()
        state = git_utils._restore_state_path(checkout)
        with git_utils._restore_state_lock(state):  # Creates the private directory as an apply does.
            pass
        journal = state / "active"
        git_utils._mkdir_private(journal)
        (journal / "old-0").write_text("Only copy of the original.", encoding="utf-8")
        self.assertEqual(git_utils.inspect_restore_journals(self.project)[1], [journal])
        with self.assertRaisesRegex(Exception, "Cannot verify the restore journal plan"):
            apply()
        self.assertEqual((journal / "old-0").read_text(encoding="utf-8"), "Only copy of the original.")
        self.assertEqual(self.file.read_text(encoding="utf-8"), "Keep this file.")

    def test_interrupted_restore_blocks_forget_even_with_discard(self):
        checkout, _, apply = self.restore_fixture()
        self.interrupt_restore_receipt(apply)
        journal = git_utils._restore_state_path(checkout) / "active"
        self.assertTrue((journal / "committed").is_file())
        self.assertFalse(self.store.get_lease(self.project_id).active)
        for discard in (False, True):
            with self.subTest(discard_deliverables=discard):
                with self.assertRaisesRegex(StoreError, "Complete it with deliverables apply"):
                    self.forget(discard_deliverables=discard)
        self.assertTrue((journal / "committed").is_file())
        self.assertEqual(self.store.get_project_by_path(self.project).project_id, self.project_id)
        self.assertFalse(self.store.list_events(event_type="deliverable.discarded"))
        self.assertEqual(apply()["applied_files"], ["demo/project.txt"])
        self.assertFalse(journal.exists())
        self.assertEqual(self.forget()["status"], "forgotten")

    def test_forget_after_checkout_moves_when_recovery_session_wrote_receipt(self):
        checkout, _, apply = self.restore_fixture()
        self.interrupt_restore_receipt(apply)
        interrupted_session = self.store.get_lease(self.project_id).session_id
        self.drop_restore_tracking_columns()
        self.store = self.engine.store = StateStore(self.paths.db_file)

        self.interrupt_after_restore_rename(apply)
        receipt, = self.store.list_events(event_type="deliverable.applied")
        self.assertNotEqual(receipt["session_id"], interrupted_session)

        self.assertEqual(apply()["applied_files"], ["demo/project.txt"])
        self.assertIsNone(self.store.pending_restore_id(self.project_id))
        self.assertFalse(git_utils.has_pending_restore(checkout))
        checkout.rename(checkout.with_name("moved-checkout"))
        self.assertEqual(self.forget()["status"], "forgotten")

    def test_interrupted_restore_blocks_cli_forget_after_checkout_moves(self):
        checkout, bundle, apply = self.restore_fixture()
        self.interrupt_restore_receipt(apply)
        journal = git_utils._restore_state_path(checkout) / "active"
        self.assertTrue((journal / "committed").is_file())
        self.assertFalse(self.store.get_lease(self.project_id).active)
        self.assertEqual(self.store.list_events(event_type="deliverable.applied"), [])
        original = bundle.manifest_path.read_bytes()
        moved = checkout.with_name("moved-checkout")
        checkout.rename(moved)
        self.assertFalse(git_utils.has_pending_restore(self.project))

        args = ["forget", self.project_id, "--confirm", "--discard-deliverables", "--json"]
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(main(args, engine=self.engine), 1)
        self.assertIn("Complete it with deliverables apply", stderr.getvalue())
        with self.assertRaisesRegex(StoreError, "Complete it with deliverables apply"):
            self.forget()
        self.assertEqual(self.store.get_project(self.project_id).canonical_path, str(self.project))
        self.assertEqual(bundle.manifest_path.read_bytes(), original)
        self.assertFalse(self.store.delivery_discarded(self.project_id, "worker", bundle.manifest_sha256))

        self.project.mkdir(parents=True)
        with self.assertRaisesRegex(StoreError, "Complete it with deliverables apply"):
            self.forget(discard_deliverables=True)
        self.project.rmdir()
        checkout.rmdir()
        moved.rename(checkout)
        self.assertEqual(apply()["applied_files"], ["demo/project.txt"])
        self.assertFalse(journal.exists())
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()):
            self.assertEqual(main(args, engine=self.engine), 0)
        self.assertEqual(json.loads(stdout.getvalue())["status"], "forgotten")
        self.assertEqual(self.store.list_events(event_type="deliverable.discarded"), [])

    def test_legacy_interrupted_restore_blocks_cli_forget_when_moved_before_migration(self):
        checkout, bundle, apply = self.restore_fixture()
        self.interrupt_restore_receipt(apply)
        plan_path = git_utils._restore_state_path(checkout) / "active" / "plan.json"
        plan = json.loads(plan_path.read_bytes())
        del plan["restore_id"]
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        with self.store.transaction() as db:
            db.execute("ALTER TABLE projects DROP COLUMN pending_restore_id")
            db.execute("ALTER TABLE projects DROP COLUMN archived_path")
            db.execute("DROP TABLE project_activities")
            db.execute("PRAGMA user_version = 8")
        moved = checkout.rename(checkout.with_name("moved-checkout"))
        self.store = self.engine.store = StateStore(self.paths.db_file)
        self.assertIsNone(self.store.pending_restore_id(self.project_id))

        args = ["forget", self.project_id, "--confirm", "--discard-deliverables", "--json"]
        for recreate_path in (False, True):
            with self.subTest(recreate_path=recreate_path):
                if recreate_path:
                    self.project.mkdir(parents=True)
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as stderr:
                    self.assertEqual(main(args, engine=self.engine), 1)
                self.assertIn("Complete it with deliverables apply", stderr.getvalue())
        self.assertIsNotNone(self.store.get_project(self.project_id))
        self.assertFalse(self.store.delivery_discarded(self.project_id, "worker", bundle.manifest_sha256))
        self.project.rmdir()
        checkout.rmdir()
        moved.rename(checkout)

        # Reopening an existing schema 9 backfills the reachable legacy journal.
        self.store = self.engine.store = StateStore(self.paths.db_file)
        restore_id = self.store.pending_restore_id(self.project_id)
        self.assertRegex(restore_id, r"^[0-9a-f]{32}$")
        self.assertEqual(apply()["applied_files"], ["demo/project.txt"])
        self.assertIsNone(self.store.pending_restore_id(self.project_id))
        self.assertEqual(self.forget()["status"], "forgotten")

    def test_legacy_receipt_blocks_forget_when_checkout_moves_before_migration(self):
        checkout, bundle, apply = self.restore_fixture()
        with patch.object(git_utils, "_retire_restore", side_effect=OSError("interrupted before retirement")):
            with self.assertRaisesRegex(OSError, "interrupted before retirement"):
                apply()
        plan_path = git_utils._restore_state_path(checkout) / "active" / "plan.json"
        plan = json.loads(plan_path.read_bytes())
        del plan["restore_id"]
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        self.make_legacy_receipt()
        self.drop_restore_tracking_columns()
        with self.store.transaction() as db:
            db.execute("ALTER TABLE projects DROP COLUMN pending_restore_id")
            db.execute("ALTER TABLE projects DROP COLUMN archived_path")
            db.execute("DROP TABLE project_activities")
            db.execute("PRAGMA user_version = 8")
        moved = checkout.rename(checkout.with_name("moved-checkout"))
        self.store = self.engine.store = StateStore(self.paths.db_file)
        self.assertIsNone(self.store.pending_restore_id(self.project_id))
        with self.store.read_transaction() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 9)
            self.assertEqual(_unresolved_deliveries(self.paths, db, self.project_id), [])
        event, = self.store.list_events(event_type="deliverable.applied")
        self.assertEqual(event["payload"]["manifest_sha256"], bundle.manifest_sha256)

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(main(["forget", self.project_id, "--confirm"], engine=self.engine), 1)
        self.assertIn("Complete it with deliverables apply", stderr.getvalue())
        self.assertIsNotNone(self.store.get_project(self.project_id))
        self.assertTrue(git_utils.has_pending_restore(moved))

        moved.rename(checkout)
        self.assertEqual(apply()["applied_files"], ["demo/project.txt"])
        checkout.rename(moved)
        self.assertEqual(self.forget()["status"], "forgotten")

    def test_missing_checkout_without_restore_history_can_be_forgotten(self):
        shutil.rmtree(self.project)
        self.assertEqual(self.forget()["status"], "forgotten")

    def test_unsafe_path_is_only_ignored_for_a_directory_loop(self):
        platform = type(get_platform())
        lstat = platform.lstat

        def refuse(own, path):
            if path == self.project / ".git":
                raise UnsafePathError("unsafe link")
            return lstat(own, path)

        with patch.object(platform, "lstat", refuse):
            with self.assertRaisesRegex(StoreError, "Cannot verify restore journal"):
                self.forget()
            self.project.rename(self.root / "original")
            with self.assertRaisesRegex(StoreError, "Cannot verify restore journal"):
                self.forget()
            try:
                self.project.symlink_to(self.project, target_is_directory=True)
            except OSError:
                self.skipTest("Directory symlinks need a privilege here")
            self.assertEqual(self.forget()["status"], "forgotten")

    @unittest.skipIf(os.name == "nt", "Directory symlinks require elevated privileges on Windows")
    def test_project_replaced_by_link_to_itself_is_found(self):
        shutil.rmtree(self.project)
        self.project.symlink_to(self.project, target_is_directory=True)
        loop = self.root / "loop"
        loop.symlink_to(loop, target_is_directory=True)

        def cli(selector):
            with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
                rc = main(["forget", str(selector), "--confirm", "--json"], engine=self.engine)
            return rc, stdout.getvalue(), stderr.getvalue()

        rc, stdout, stderr = cli(loop)
        self.assertEqual((rc, json.loads(stdout)), (1, {"status": "not_registered"}), stderr)
        # The loop leads to no directory, as if it were missing. Another error still stops forget.
        self.assertIsNone(StateStore._directory_identity(self.project))
        windows = OSError(errno.EINVAL, "The name of the file cannot be resolved by the system")
        windows.winerror = 1921
        with patch.object(Path, "stat", side_effect=windows):
            self.assertIsNone(StateStore._directory_identity(self.project))
        lstat = Path.lstat
        for error in (errno.EACCES, errno.EIO):
            def failing(path, *args, error=error, **kwargs):
                if path == self.project / ".git":
                    raise OSError(error, os.strerror(error))
                return lstat(path, *args, **kwargs)

            with self.subTest(error=errno.errorcode[error]):
                with patch.object(Path, "lstat", failing):
                    rc, _, stderr = cli(self.project_id)
                self.assertEqual(rc, 1)
                self.assertIn("Cannot verify restore journal state before forgetting this project.", stderr)
                with patch.object(Path, "stat", side_effect=OSError(error, os.strerror(error))), \
                        self.assertRaises(OSError):
                    StateStore._directory_identity(self.project)
        self.assertIsNotNone(self.store.get_project(self.project_id))
        rc, stdout, stderr = cli(self.project)
        self.assertEqual((rc, json.loads(stdout)["project_id"]), (0, self.project_id), stderr)
        self.assertEqual(json.loads(cli(self.project_id)[1])["status"], "forgotten")

    def test_restore_retirement_precedes_pending_clear_and_backup_removal(self):
        checkout, _, apply = self.restore_fixture()
        set_pending = self.store.set_pending_restore

        def interrupt_clear(session, expected, restore_id, **kwargs):
            if restore_id is None:
                self.assertFalse(git_utils.has_pending_restore(checkout))
                self.assertTrue((git_utils._restore_state_path(checkout) / f"committed-{expected}").is_dir())
                self.assertEqual(self.store.pending_restore_id(self.project_id), expected)
                raise sqlite3.OperationalError("interrupted pending record clear")
            return set_pending(session, expected, restore_id, **kwargs)

        with patch.object(self.store, "set_pending_restore", side_effect=interrupt_clear):
            with self.assertRaisesRegex(sqlite3.OperationalError, "interrupted pending record clear"):
                apply()
        restore_id = self.store.pending_restore_id(self.project_id)
        self.assertIsNotNone(restore_id)
        self.assertFalse(git_utils.has_pending_restore(checkout))
        backup = f"committed-{restore_id}"
        self.assertIn(backup, git_utils.restore_backups(checkout))
        self.assertFalse(self.store.get_lease(self.project_id).active)
        self.assertEqual(len(self.store.list_events(event_type="deliverable.applied")), 1)
        args = ["restore-backups", "--root", str(checkout), "--remove", backup, "--confirm", "--json"]
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(main(args, engine=self.engine), 1)
        self.assertIn("Selected backup has a pending restore", stderr.getvalue())
        self.assertIn(backup, git_utils.restore_backups(checkout))
        with self.assertRaisesRegex(StoreError, "Complete it with deliverables apply"):
            self.forget(discard_deliverables=True)
        self.assertEqual(apply()["applied_files"], ["demo/project.txt"])
        self.assertIsNone(self.store.pending_restore_id(self.project_id))
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(main(args, engine=self.engine), 0, stderr.getvalue())
        self.assertEqual(json.loads(stdout.getvalue())["backups"], [])
        self.assertEqual(len(self.store.list_events(event_type="deliverable.applied")), 1)
        checkout.rename(checkout.with_name("moved-checkout"))
        self.assertEqual(self.forget()["status"], "forgotten")

    def make_legacy_receipt(self):
        event, = self.store.list_events(event_type="deliverable.applied")
        payload = event["payload"]
        del payload["restore_id"]
        with self.store.transaction() as db:
            db.execute("UPDATE events SET payload_json = ? WHERE event_id = ?", (json.dumps(payload), event["event_id"]))

    def drop_restore_tracking_columns(self):
        with self.store.transaction() as db:
            db.execute("ALTER TABLE projects DROP COLUMN pending_restore_task_id")
            db.execute("ALTER TABLE projects DROP COLUMN pending_restore_manifest_sha256")
            db.execute("ALTER TABLE sessions DROP COLUMN restore_id")
            db.execute("ALTER TABLE sessions DROP COLUMN restore_retired")
            db.execute("ALTER TABLE events DROP COLUMN restore_retired")

    def interrupt_after_restore_rename(self, apply):
        def interrupt(journal, application, pending_id, **kwargs):
            git_utils._retire_restore(journal, pending_id)
            raise sqlite3.OperationalError("interrupted after retirement")

        with patch.object(git_utils, "_finish_restore", side_effect=interrupt):
            with self.assertRaisesRegex(sqlite3.OperationalError, "interrupted after retirement"):
                apply()

    def test_removed_backup_requires_matching_legacy_receipt_with_pending_metadata(self):
        checkout, bundle, apply = self.restore_fixture()
        _, apply_other = self.restore_delivery("second-worker", "second.txt")
        self.interrupt_after_restore_rename(apply)
        restore_id = self.store.pending_restore_id(self.project_id)
        self.make_legacy_receipt()
        git_utils.restore_backups(checkout, remove=[f"committed-{restore_id}"])
        with self.store.transaction() as db:
            db.execute("UPDATE projects SET pending_restore_manifest_sha256 = ? WHERE project_id = ?",
                       ("0" * 64, self.project_id))
        with self.assertRaisesRegex(git_utils.GitError, "Pending restore journal is unavailable"):
            apply()
        self.assertEqual(self.store.pending_restore_id(self.project_id), restore_id)
        with self.store.transaction() as db:
            db.execute("UPDATE projects SET pending_restore_manifest_sha256 = ? WHERE project_id = ?",
                       (bundle.manifest_sha256, self.project_id))
        with self.assertRaisesRegex(git_utils.GitError, "Pending restore journal is unavailable"):
            apply_other()
        self.assertEqual(self.store.pending_restore_id(self.project_id), restore_id)
        self.assertEqual(apply()["applied_files"], ["demo/project.txt"])
        self.assertIsNone(self.store.pending_restore_id(self.project_id))
        checkout.rename(checkout.with_name("moved-checkout"))
        self.assertEqual(self.forget(discard_deliverables=True)["status"], "forgotten")

    def test_missing_journal_preserves_pending_restore_without_metadata_on_either_retry(self):
        checkout, _, apply_first = self.restore_fixture()
        _, apply_second = self.restore_delivery("second-worker", "second.txt")
        self.assertEqual(apply_first()["applied_files"], ["demo/project.txt"])
        self.make_legacy_receipt()
        self.interrupt_restore_receipt(apply_second)
        restore_id = self.store.pending_restore_id(self.project_id)
        self.assertIsNotNone(restore_id)
        shutil.rmtree(git_utils._restore_state_path(checkout) / "active")
        self.drop_restore_tracking_columns()
        self.store = self.engine.store = StateStore(self.paths.db_file)

        original_receipt, = self.store.list_events(event_type="deliverable.applied")
        self.assertEqual(original_receipt["task_id"], "worker")
        self.assertNotIn("restore_id", original_receipt["payload"])
        self.assertEqual(self.store.pending_restore_id(self.project_id), restore_id)
        self.assertFalse(git_utils.has_pending_restore(checkout))
        for task_id, retry in (("second-worker", apply_second), ("worker", apply_first)):
            with self.subTest(task_id=task_id):
                with self.assertRaisesRegex(git_utils.GitError, "Pending restore journal is unavailable"):
                    retry()
                self.assertEqual(self.store.pending_restore_id(self.project_id), restore_id)
                self.assertEqual(self.store.list_events(event_type="deliverable.applied"), [original_receipt])

    def test_forget_after_later_restore_retires_earlier_legacy_receipt(self):
        checkout, _, apply_first = self.restore_fixture()
        _, apply_second = self.restore_delivery("second-worker", "second.txt")
        self.assertEqual(apply_first()["applied_files"], ["demo/project.txt"])
        self.make_legacy_receipt()
        self.drop_restore_tracking_columns()
        self.store = self.engine.store = StateStore(self.paths.db_file)

        self.assertEqual(apply_second()["applied_files"], ["demo/second.txt"])
        self.assertIsNone(self.store.pending_restore_id(self.project_id))
        self.assertFalse(git_utils.has_pending_restore(checkout))
        checkout.rename(checkout.with_name("moved-checkout"))
        self.assertEqual(self.forget()["status"], "forgotten")
        with self.store.read_transaction() as db:
            retired = dict(db.execute(
                "SELECT task_id, restore_retired FROM events WHERE project_id = ? AND event_type = 'deliverable.applied'",
                (self.project_id,),
            ))
        self.assertEqual(retired, {"worker": 1, "second-worker": 1})

    def test_removed_backup_recovers_interrupted_retirement_from_verified_receipt(self):
        checkout, bundle, apply = self.restore_fixture()
        self.interrupt_after_restore_rename(apply)
        restore_id = self.store.pending_restore_id(self.project_id)
        backup = f"committed-{restore_id}"
        self.assertIn(backup, git_utils.restore_backups(checkout))
        args = ["restore-backups", "--root", str(checkout), "--remove", backup, "--confirm", "--json"]
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(main(args), 1, stderr.getvalue())
        self.assertIn("Selected backup has a pending restore", stderr.getvalue())
        self.assertIn(backup, git_utils.restore_backups(checkout))
        # Simulate removal by the old command, before it consulted SQLite.
        self.assertEqual(git_utils.restore_backups(checkout, remove=[backup]), {})

        # A receipt for the same delivery cannot clear a different pending restore.
        other_id = "0" * 32
        with self.store.transaction() as db:
            db.execute("UPDATE projects SET pending_restore_id = ? WHERE project_id = ?", (other_id, self.project_id))
        with self.assertRaisesRegex(git_utils.GitError, "Pending restore journal is unavailable"):
            apply()
        self.assertEqual(self.store.pending_restore_id(self.project_id), other_id)
        with self.store.transaction() as db:
            db.execute("UPDATE projects SET pending_restore_id = ? WHERE project_id = ?", (restore_id, self.project_id))

        self.assertEqual(apply()["applied_files"], ["demo/project.txt"])
        self.assertIsNone(self.store.pending_restore_id(self.project_id))
        event, = self.store.list_events(event_type="deliverable.applied")
        self.assertEqual(event["payload"]["manifest_sha256"], bundle.manifest_sha256)
        self.assertEqual(event["payload"]["restore_id"], restore_id)
        self.assertEqual(self.forget(discard_deliverables=True)["status"], "forgotten")

    def test_legacy_subfolder_and_derived_turns_stay_out_after_root_change(self):
        work = self.work()
        job = self.submit_subfolder(work)
        self.report(work, job, legacy=True)
        self.assertEqual(self.forget()["status"], "forgotten")
        alternate = self.root / "different-root"
        (alternate / "demo" / "docs").mkdir(parents=True)
        with patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(alternate)}):
            service = ConversationService(self.engine)
            entry, = self.engine.export_memory("conversation")
            for marker in ("private report marker", "derived question marker", "derived answer marker"):
                self.assertNotIn(marker, str(entry))
            with self.assertRaises(ConversationError) as raised:
                service.send(job["chat_id"], "Explain earlier results", "blocked")
            self.assertEqual(raised.exception.code, "work_binding_unresolved")
            self.assertEqual(self.adapter.calls, [])
            service.send(job["chat_id"], "Fresh question", "clean", clean_context=True)
            service.send(job["chat_id"], "Follow up on the fresh question", "followup")
            entry, = self.engine.export_memory("conversation")
            self.assertIn("Fresh question", entry["context"])
            self.assertTrue(any(message["text"] == "Fresh question" for message in entry["messages"]))
            prompt = self.adapter.calls[-1].prompt
            self.assertIn("Fresh question", prompt)
            for marker in ("private report marker", "derived question marker", "derived answer marker"):
                self.assertNotIn(marker, prompt)
            resumed = WorkService(service, start=False).submit(
                job["chat_id"], {"text": "Analyze the fresh question", "mode": "analysis", "request_id": "new-work"},
            )
            with service._database() as db:
                context = db.execute("SELECT context FROM panel_work WHERE id = ?", (resumed["id"],)).fetchone()[0]
            self.assertIn("Fresh question", context)
            self.assertNotIn("private report marker", context)

    def test_new_and_provable_legacy_bindings_persist_and_expire_on_forget(self):
        work = self.work()
        job = self.submit_subfolder(work)
        binding = self.report(work, job, legacy=False)
        self.assertEqual(binding["canonical_path"], str(self.project / "docs"))
        self.assertEqual(binding["project_id"], self.project_id)
        # A legacy scoped job carries the originating project along with its folder identity.
        with work.conversations._database() as db:
            legacy = {key: binding[key] for key in ("path", "identity")}
            db.execute("UPDATE panel_work SET folder = ?, owner_project_id = ? WHERE id = ?",
                       (json.dumps(legacy), self.project_id, job["id"]))
        work.conversations.send(job["chat_id"], "Explain the verified report", "verified")
        self.assertIn("private report marker", self.adapter.calls[-1].prompt)
        with work.conversations._database() as db:
            saved = json.loads(db.execute("SELECT folder FROM panel_work WHERE id = ?", (job["id"],)).fetchone()[0])
        self.assertEqual(saved, binding)
        self.assertEqual(self.forget()["status"], "forgotten")
        self.engine.init_project(self.project)
        with self.assertRaises(ConversationError) as raised:
            work.conversations.send(job["chat_id"], "Explain it again", "forgotten")
        self.assertEqual(raised.exception.code, "work_project_forgotten")

    def test_legacy_root_and_inode_cannot_prove_a_restored_registration(self):
        work = self.work()
        job = self.submit_subfolder(work)
        binding = self.report(work, job, legacy=False)
        legacy = {key: binding[key] for key in ("root", "path", "identity")}
        with work.conversations._database() as db:
            db.execute("UPDATE panel_work SET folder = ? WHERE id = ?", (json.dumps(legacy), job["id"]))
        self.assertEqual(self.forget()["status"], "forgotten")
        self.engine.init_project(self.project)
        with self.assertRaises(ConversationError) as raised:
            work.conversations.send(job["chat_id"], "Continue the old report", "after-restore")
        self.assertEqual(raised.exception.code, "work_binding_unresolved")
        self.assertEqual(self.adapter.calls, [])

    def test_pending_work_and_telegram_jobs_block(self):
        work = self.work()
        job = self.submit_subfolder(work)
        self.assertIn("work_job", self.forget()["blockers"])
        work.cancel(job["id"])
        with closing(telegram.tb.BotStore(self.paths.state_dir / "telegram" / "bot.db")) as bot:
            job_id = bot.add_job(telegram.OWNER, str(self.project), "demo", "Request", 1.0)
            self.assertIn("telegram_job", self.forget()["blockers"])
            bot.update_job(job_id, status="canceled")
        self.assertEqual(self.forget()["status"], "forgotten")

    def test_deleted_archived_directory_does_not_hide_the_reused_identity(self):
        self.check_stale_archive_copy(replaced=False)

    def test_replaced_archived_directory_filters_neither_the_old_identity_nor_the_old_path(self):
        self.check_stale_archive_copy(replaced=True)

    def check_stale_archive_copy(self, *, replaced):
        self.assertEqual(self.forget()["status"], "forgotten")
        picker = self.project.parent
        collision = picker / "other" / "new"
        collision.mkdir(parents=True)
        (collision / "new.txt").write_text("New files", encoding="utf-8")
        (collision.parent / "other.txt").write_text("Other files", encoding="utf-8")
        replacement = self.root / "replacement"
        replacement.mkdir()
        (replacement / "replacement.txt").write_text("Replacement files", encoding="utf-8")
        shutil.rmtree(self.project)
        if replaced:
            replacement.rename(self.project)
        with self.store.transaction() as db:
            db.execute("UPDATE projects SET directory_identity = ? WHERE project_id = ?",
                       (self.store._directory_identity(collision), self.project_id))

        copies = []

        def reply(request, _):
            copy = request.working_dir / "project"
            copies.append({path.relative_to(copy).as_posix(): path.read_text(encoding="utf-8")
                           for path in copy.rglob("*.txt")})
            return FakeScriptStep(stdout="Files checked")

        cases = [
            (picker, "other", {"other.txt": "Other files", "new/new.txt": "New files"}),
            (picker, "other/new", {"new.txt": "New files"}),
        ]
        if replaced:
            cases.extend([
                (picker, "demo", {"replacement.txt": "Replacement files"}),
                (picker.parent, picker.name, {"demo/replacement.txt": "Replacement files",
                                             "other/other.txt": "Other files", "other/new/new.txt": "New files"}),
            ])
        with closing(self.work()) as work, patch.object(self.adapter, "_dynamic_handler", reply):
            for root, folder, expected in cases:
                with self.subTest(folder=folder):
                    work.folders.root = root
                    job = work.submit(None, {"text": "Review the selected files", "mode": "shadow",
                                             "request_id": folder, "folder": folder})
                    claimed = work._claim()
                    self.assertEqual(claimed["id"], job["id"])
                    before = len(copies)
                    work._run(claimed)
                    result = work.get(job["id"])
                    self.assertEqual(result["status"], "succeeded", result)
                    self.assertEqual(copies[before:], [expected])

    def test_archived_directory_at_its_original_path_is_copied_only_from_its_parent(self):
        self.assertEqual(self.forget()["status"], "forgotten")
        picker = self.project.parent
        (picker / "notes.txt").write_text("Other files", encoding="utf-8")
        copies = []

        def reply(request, _):
            copy = request.working_dir / "project"
            copies.append({path.relative_to(copy).as_posix() for path in copy.rglob("*.txt")})
            return FakeScriptStep(stdout="Files checked")

        with closing(self.work()) as work, patch.object(self.adapter, "_dynamic_handler", reply):
            work.folders.root = picker.parent
            job = work.submit(None, {"text": "Review the selected files", "mode": "shadow",
                                     "request_id": "intact-archive", "folder": picker.name})
            claimed = work._claim()
            self.assertEqual(claimed["id"], job["id"])
            work._run(claimed)
            result = work.get(job["id"])
            self.assertEqual(result["status"], "succeeded", result)
            parent = self.engine.init_project(picker)
            scope = {"workspace_id": parent.project_id}
            chat = work.conversations.create_chat(**scope)
            reply = work.conversations.send(chat["id"], "Review the project", "archive", **scope)
            self.assertEqual(reply["messages"][-1]["text"], "Files checked")

            with self.assertRaises(ConversationError) as refused:
                work.submit(None, {"text": "Review the selected files", "mode": "shadow",
                                   "request_id": "direct-archive", "folder": "checkouts/demo"})
            self.assertEqual(refused.exception.code, "work_binding_unresolved")
        expected = {"notes.txt", "demo/project.txt"}
        self.assertEqual(copies, [expected, expected])

    def test_invalid_legacy_queue_entry_does_not_stop_later_work(self):
        work = self.work()
        job = self.submit_subfolder(work)
        with work.conversations._database() as db:
            folder = json.loads(db.execute("SELECT folder FROM panel_work WHERE id = ?", (job["id"],)).fetchone()[0])
            legacy = {key: folder[key] for key in ("path", "identity")}
            db.execute("UPDATE panel_work SET folder = ? WHERE id = ?", (json.dumps(legacy), job["id"]))
        valid = work.submit(None, {"text": "Compare these ideas", "mode": "analysis", "request_id": "valid"})
        self.assertEqual(work._claim()["id"], valid["id"])
        self.assertEqual(work.get(job["id"])["status"], "needs_review")

    def test_schema_8_preserves_active_state_on_migration(self):
        session = self.store.create_director_session(self.project_id, "fixture", Mode.SOLO)
        task = self.task(session)
        with self.store.transaction() as db:
            db.execute("ALTER TABLE projects DROP COLUMN archived_path")
            db.execute("ALTER TABLE projects DROP COLUMN pending_restore_id")
            db.execute("DROP TABLE project_activities")
            db.execute("PRAGMA user_version = 8")
        self.assertEqual(StateStore(self.paths.db_file, read_only=True).list_projects()[0].project_id, self.project_id)
        migrated = StateStore(self.paths.db_file)
        self.assertEqual(migrated.get_project(self.project_id).canonical_path, str(self.project))
        self.assertEqual(migrated.get_task(task.task_id), task)
        self.assertEqual(migrated.get_lease(self.project_id).session_id, session.session_id)
        self.assertTrue(migrated.list_events(event_type="task.created", task_id=task.task_id))
        with migrated.read_transaction() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 9)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_existing_schema_9_adds_pending_restore_state(self):
        with self.store.transaction() as db:
            db.execute("ALTER TABLE projects DROP COLUMN pending_restore_id")
        reopened = StateStore(self.paths.db_file)
        self.assertIsNone(reopened.pending_restore_id(self.project_id))
        with reopened.read_transaction() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 9)

    def test_schema_8_migrates_preserving_legacy_tombstones_and_refuses_downgrade(self):
        with self.store.transaction() as db:
            db.execute("ALTER TABLE projects DROP COLUMN archived_path")
            db.execute("ALTER TABLE projects ADD COLUMN forgotten_at TEXT")
            db.execute("UPDATE projects SET forgotten_at = 'legacy'")
            db.execute("PRAGMA user_version = 8")
        migrated = StateStore(self.paths.db_file)
        self.assertEqual(migrated.list_projects(), [])
        self.assertEqual(migrated.archived_project_directories()[0][1], self.project)
        with migrated.read_transaction() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 9)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        with patch("oksoko.store.SCHEMA_VERSION", 8):
            for read_only in (False, True):
                with self.subTest(read_only=read_only), self.assertRaisesRegex(StoreError, "newer version"):
                    StateStore(self.paths.db_file, read_only=read_only)

    def test_panel_cleanup_retries_per_activity_and_shutdown_is_bounded(self):
        panel = PanelJobs(self.engine)
        self.addCleanup(panel.join)
        self.addCleanup(panel.stop_accepting)
        project = self.store.get_project(self.project_id)
        first_started, release_first, second_finished = threading.Event(), threading.Event(), threading.Event()
        injected, cleanup_attempted = threading.Event(), threading.Event()
        self.addCleanup(release_first.set)

        def dispatch(job):
            if job.prompt == "first":
                first_started.set()
                self.assertTrue(release_first.wait(5))
            else:
                second_finished.set()

        real_finish = self.store.finish_project_activity

        def finish(activity_id):
            if not injected.is_set():
                injected.set()
                raise StoreError("Injected sidecar validation failure")
            cleanup_attempted.set()
            real_finish(activity_id)

        with patch.object(panel, "_dispatch", side_effect=dispatch), patch.object(
            self.store, "finish_project_activity", side_effect=finish,
        ):
            panel.submit(project, "first")
            self.assertTrue(first_started.wait(2))
            panel.submit(project, "second")
            self.assertIn("panel_job", self.forget()["blockers"])
            with self.store.transaction():
                release_first.set()
                self.assertTrue(second_finished.wait(2))
                self.assertTrue(injected.wait(2))
                self.assertTrue(cleanup_attempted.wait(2))
                panel.stop_accepting()
                started = time.monotonic()
                panel.join()
                self.assertLess(time.monotonic() - started, 1.5)
                self.assertTrue(panel.cleanup_worker.is_alive())
            panel.cleanup_worker.join(3)
        self.assertFalse(panel.cleanup_worker.is_alive())
        self.assertEqual(self.forget()["status"], "forgotten")

    def test_catalog_covers_forget_events(self):
        self.assertTrue({"project.forgotten", "project.restored", "deliverable.discarded"} <= EVENT_CATALOG.keys())


class TelegramForgetTests(unittest.TestCase):
    def setUp(self):
        self.fixture = telegram.TelegramBotTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)

    def test_reject_verifies_digest_and_replacement_remains_actionable(self):
        bot = self.fixture
        _, stale_apply, stale_reject = bot.finished_write()
        info = bot.deliveries["worker"]
        digest_a = info["manifest_sha256"]
        info["manifest_sha256"] = "b" * 64
        bot.deliver(telegram.press(stale_reject))
        self.assertEqual(bot.api.texts()[-1], telegram.tb.msg("delivery_changed"))
        self.assertFalse(bot.store.delivery_rejected(1, "worker", digest_a))
        info["manifest_sha256"] = digest_a
        bot.bot._send_delivery_card(bot.store.job(1), "worker", info["manifest"], digest_a)
        reject = bot.api.buttons()[-1]["callback_data"]
        bot.deliver(telegram.press(reject, update_id=3))
        self.assertTrue(bot.store.delivery_rejected(1, "worker", digest_a))
        info["manifest_sha256"] = "b" * 64
        bot.bot._send_deliveries(bot.store.job(1))
        _, apply, _ = (button["callback_data"] for button in bot.api.buttons())
        bot.deliver(telegram.press(stale_apply, update_id=4), telegram.press(apply, update_id=5))
        apply_calls = [call for call in bot.cli_calls if "apply" in call]
        self.assertEqual(len(apply_calls), 1)
        self.assertEqual(apply_calls[0][-1], "b" * 64)

    def test_legacy_reject_needs_a_fresh_card_and_discard_is_explained(self):
        bot = self.fixture
        bot.finished_write()
        old = bot.deliveries["worker"]
        digest = old["manifest_sha256"]
        payload = {"job": 1, "task": "worker", "digest": digest}
        bot.store.conn.execute("INSERT INTO rejected_deliverables VALUES (1, 'worker')")
        bot.store.conn.execute("DELETE FROM fresh_delivery_cards")
        bot.store.conn.execute("INSERT INTO notified_deliverables VALUES (1, 'worker', ?)", (digest,))
        self.assertFalse(bot.store.delivery_notified(1, "worker", digest))
        bot.bot._on_delivery(telegram.OWNER, "apply", payload)
        self.assertIn(telegram.tb.msg("delivery_reconfirm"), bot.api.texts())
        self.assertFalse(any("apply" in call for call in bot.cli_calls))
        bot.deliveries["worker"] = {"task_id": "worker", "discarded": True, "manifest_sha256": digest}
        bot.bot._on_delivery(telegram.OWNER, "apply", payload)
        self.assertEqual(bot.api.texts()[-1], telegram.tb.msg("delivery_discarded"))
        count = len(bot.api.texts())
        bot.bot._send_deliveries(bot.store.job(1))
        self.assertEqual(len(bot.api.texts()), count)
