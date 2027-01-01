"""Offline regressions for context boundaries and OpenCode message assembly."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import stat
import tempfile
import unittest
from contextlib import closing, nullcontext, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.opencode import OpenCodeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationService, _private_directory
from oksoko.core import OksokoEngine, QuotaAdmissionDenied
from oksoko.models import WorkspaceType
from oksoko.panel_i18n import translate
from oksoko.platform import UnsafePathError, WindowsPlatform, get_platform
from oksoko.runner import ProcessResult
from oksoko.store import StateStore
from oksoko.web import _PanelHandler
from oksoko.work import WorkService
from oksoko.work_execution import MODES, stage_context_intact, work_workspace

_MOVED_PROJECT = {
    "en": "A subfolder cannot be told apart from a registered project that was moved or deleted. "
          "Renew that project with `oksoko rebind` or remove it with `oksoko forget`, then start a new job.",
    "tr": "Bir alt klasör, taşınmış veya silinmiş kayıtlı bir projeden ayırt edilemiyor. "
          "O projeyi `oksoko rebind` ile yenileyin veya `oksoko forget` ile kaldırın, sonra yeni bir iş başlatın.",
}


class SnapshotBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.folders = self.root / "folders"
        self.parent = self.folders / "group" / "parent"
        self.parent.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(self.folders)}))
        self.general = FakeAdapter("general-fixture")
        self.restricted = FakeAdapter("restricted-fixture")
        self.engine = OksokoEngine(
            paths=resolve_paths(self.root / "state"),
            config=GlobalConfig(allowed_providers=[self.general.name], max_retries=0),
            registry=AdapterRegistry([self.general, self.restricted]),
        )
        self.chat = ConversationService(self.engine)
        self.work = self.enterContext(closing(WorkService(self.chat, start=False)))
        self.project = self.engine.init_project(self.parent, allowed_providers=[self.general.name])

    def file(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("Synthetic fixture", encoding="utf-8")
        return path

    def register_child(self):
        child = self.parent / "docs" / "restricted"
        self.file(child / "records" / "child.txt")
        self.engine.init_project(child, allowed_providers=[self.restricted.name])
        return child

    def check_copy(self, expected):
        def reply(request, _):
            copy = request.working_dir / "project"
            self.assertEqual({path.relative_to(copy).as_posix() for path in copy.rglob("*") if path.is_file()},
                             set(expected))
            return FakeScriptStep(stdout="Context checked")
        return reply

    def send(self):
        scope = {"workspace_id": self.project.project_id}
        chat = self.chat.create_chat(**scope)
        return self.chat.send(chat["id"], "Review the project", "snapshot", **scope)["messages"][-1]["text"]

    def submit(self, selection):
        folder = selection.relative_to(self.folders).as_posix()
        return self.work.submit(None, {
            "text": "Review the selected files", "mode": "shadow", "request_id": folder, "folder": folder,
        })

    def run_job(self, job):
        claimed = self.work._claim()
        self.assertEqual(claimed["id"], job["id"])
        self.work._run(claimed)
        return self.work.get(job["id"])

    def retained_snapshot(self, job_id):
        snapshot = work_workspace(self.engine, job_id, "snapshot")
        for parent in (snapshot.parent.parent, snapshot.parent):
            _private_directory(parent)
        return snapshot

    def test_project_chat_skips_nested_registered_project(self):
        self.register_child()
        self.file(self.parent / "docs" / "parent.txt")
        # The filter must distinguish paths instead of excluding a common folder name.
        self.file(self.parent / "examples" / "restricted" / "example.txt")
        expected = ("docs/parent.txt", "examples/restricted/example.txt")
        with patch.object(self.general, "_dynamic_handler", self.check_copy(expected)):
            self.assertEqual(self.send(), "Context checked")
        self.assertEqual(self.restricted.calls, [])

    def test_project_free_work_prunes_projects_and_uses_selected_child_policy(self):
        child = self.register_child()
        self.file(self.parent / "parent.txt")
        self.file(self.parent.parent / "group.txt")
        for folder, adapter, expected in (
            (self.parent.parent, self.general, "group.txt"),
            (self.parent, self.general, "parent.txt"),
            (child / "records", self.restricted, "child.txt"),
        ):
            with self.subTest(folder=folder), patch.object(adapter, "_dynamic_handler", self.check_copy((expected,))):
                job = self.run_job(self.submit(folder))
                self.assertEqual(job["status"], "succeeded", job)
        self.assertEqual(len(self.general.calls), 2)
        self.assertEqual(len(self.restricted.calls), 1)

    def test_moved_project_blocks_copy_and_selection_under_an_alias(self):
        child = self.register_child()
        alias = child.rename(self.parent / "relocated")
        # Keep the canonical location present too. Its new inode must not erase the old identity.
        self.file(child / "replacement.txt")
        self.file(self.parent / "parent.txt")
        for folder in (self.parent, alias, alias / "records"):
            with self.subTest(folder=folder):
                job = self.run_job(self.submit(folder))
                self.assertEqual(job["status"], "failed")
                self.assertEqual(job["error"], _MOVED_PROJECT["tr"])
        self.assertEqual(self.general.calls, [])
        self.assertEqual(self.restricted.calls, [])

    def test_deleted_registered_project_identity_fails_the_job_without_a_copy(self):
        old = self.folders / "old"
        old.mkdir()
        project = self.engine.init_project(old)
        self.file(self.parent / "notes.txt")
        collision = self.file(self.parent / "new" / "context.txt").parent
        old.rmdir()
        with self.engine.store.transaction() as db:
            db.execute("UPDATE projects SET directory_identity = ? WHERE project_id = ?",
                       (self.engine.store._directory_identity(collision), project.project_id))

        job = self.run_job(self.submit(self.parent))
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["error"], _MOVED_PROJECT["tr"])
        self.assertIsNone(job["result"])
        self.assertEqual(self.general.calls, [])
        self.assertEqual(self.restricted.calls, [])
        workspace = work_workspace(self.engine, job["id"], "snapshot").parent
        self.assertFalse((workspace / "snapshot").exists())
        self.assertFalse((workspace / "watch" / "project").exists())
        self.assertEqual(list(workspace.glob(".folder-*")), [])
        self.assertFalse((workspace / ".snapshot-filters").exists())

        for lang, expected in _MOVED_PROJECT.items():
            report = {"job": {**job, "error": _MOVED_PROJECT["en"]}}
            _PanelHandler._present_jobs(None, report, lang)
            self.assertEqual(report["job"]["error"], expected)
        with redirect_stdout(output := io.StringIO()):
            self.assertEqual(main(["--json", "work", "status", job["id"]], engine=self.engine), 0)
        self.assertEqual(json.loads(output.getvalue())["error"], _MOVED_PROJECT["en"])

    def test_project_chat_answers_with_a_note_if_a_project_may_have_moved(self):
        self.register_child().rename(self.parent / "relocated")
        self.file(self.parent / "notes.txt")
        reply = self.send()
        self.assertTrue(reply.endswith(translate("en", "chat.project_snapshot_unavailable")), reply)
        self.assertEqual(self.restricted.calls, [])

    def set_identity(self, project_id, path):
        with self.engine.store.transaction() as db:
            db.execute("UPDATE projects SET directory_identity = ? WHERE project_id = ?",
                       (self.engine.store._directory_identity(path), project_id))

    def test_project_moved_from_data_directory_blocks_copy(self):
        self.check_moved_project(self.engine.paths.data_dir)

    def test_project_moved_from_state_directory_blocks_copy(self):
        self.check_moved_project(self.engine.paths.state_dir)

    def test_user_general_chat_project_moved_from_a_work_directory_blocks_copy(self):
        root = self.retained_snapshot("c" * 32).parent
        child = self.file(root / "checkout" / "child.txt").parent
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main([
                "--json", "--project", str(child), "init", "--workspace-type", "general_chat",
                "--allow", self.restricted.name,
            ], engine=self.engine), 0)
        project = self.engine.store.get_project_by_path(child)
        self.assertEqual(project.workspace_type, WorkspaceType.GENERAL_CHAT)
        self.assertEqual(project.allowed_providers, [self.restricted.name])
        self.check_moved_context(child)

    def check_moved_project(self, root):
        child = self.file(root / "checkout" / "child.txt").parent
        self.engine.init_project(child, allowed_providers=[self.restricted.name])
        self.check_moved_context(child)

    def check_moved_context(self, child):
        child.rename(self.parent / "relocated")
        self.file(self.parent / "notes.txt")
        with self.subTest(context="work"):
            job = self.run_job(self.submit(self.parent))
            self.assertEqual(job["status"], "failed")
            self.assertEqual(job["error"], _MOVED_PROJECT["tr"])
            self.assertEqual(self.general.calls, [])
            self.assertEqual(self.restricted.calls, [])
            workspace = work_workspace(self.engine, job["id"], "snapshot").parent
            self.assertFalse((workspace / "snapshot").exists())
            self.assertFalse((workspace / "watch" / "project").exists())
            self.assertEqual(list(workspace.glob(".folder-*")), [])
            self.assertFalse((workspace / ".snapshot-filters").exists())
        files = []

        def reply(request, _):
            files.extend(path.name for path in request.working_dir.rglob("*") if path.is_file())
            return FakeScriptStep(stdout="Context checked")

        with self.subTest(context="chat"), patch.object(self.general, "_dynamic_handler", reply):
            answer = self.send()
            self.assertEqual(files, [])
            self.assertEqual(answer, "Context checked\n\n" + translate("en", "chat.project_snapshot_unavailable"))
            self.assertEqual(self.restricted.calls, [])

    def register_deleted_stage(self, stage, collision):
        # Simulate identity reuse at registration so the original evidence and record agree.
        _private_directory(stage)
        identity = StateStore._directory_identity

        def lookup(path, **kwargs):
            return identity(collision if path == stage else path, **kwargs)

        with patch.object(StateStore, "_directory_identity", side_effect=lookup):
            self.engine.init_project(stage, workspace_type=WorkspaceType.GENERAL_CHAT, _internal_workspace=True)
        stage.rmdir()

    def test_deleted_stage_directory_does_not_hide_a_new_folder(self):
        stage = self.retained_snapshot("a" * 32).parent / "watch"
        folder = self.file(self.parent / "new" / "context.txt").parent
        self.register_deleted_stage(stage, folder)
        with patch.object(self.general, "_dynamic_handler", self.check_copy(("new/context.txt",))):
            job = self.run_job(self.submit(self.parent))
        self.assertEqual(job["status"], "succeeded", job)

    def test_work_and_chat_register_their_own_directories(self):
        self.file(self.parent / "notes.txt")
        job = self.run_job(self.submit(self.parent))
        self.assertEqual(job["status"], "succeeded", job)
        stage = work_workspace(self.engine, job["id"], "watch")
        chat = self.chat.create_chat()
        self.chat.send(chat["id"], "Hello", "first")
        self.chat.send(chat["id"], "Hello again", "second")
        workspace = self.engine.paths.conversation_workspace_dir / chat["id"]
        workspace.rename(self.root / "removed-chat")
        records = {path: identity for _, path, identity in self.engine.store.list_project_directories()}
        filters = self.work.folders._snapshot_filters(self.parent)
        for path in (stage, workspace):
            with self.subTest(path=path):
                self.assertFalse(path.exists())
                self.assertIn(records[path], filters.legacy_identities)
                self.assertNotIn(records[path], filters.moved_identities)

    def test_internal_registration_cannot_adopt_or_reclaim_user_projects(self):
        store = self.engine.store
        for case in ("user", "reinit", "config", "rebind", "legacy", "changed"):
            with self.subTest(case=case):
                stage = self.retained_snapshot("d" * 32).parent / case
                _private_directory(stage)
                project = self.engine.init_project(
                    stage, workspace_type=WorkspaceType.GENERAL_CHAT, _internal_workspace=case != "user",
                )
                if case == "reinit":
                    self.engine.init_project(stage, allowed_providers=[self.restricted.name])
                elif case == "config":
                    self.engine.update_project_config(stage, allowed_providers=[self.restricted.name])
                elif case == "rebind":
                    stage.rename(self.root / "original")
                    _private_directory(stage)
                    self.assertTrue(store.rebind_project_directory(stage)["rebound"])
                elif case == "legacy":
                    with store.transaction() as db:
                        db.execute("UPDATE projects SET internal_workspace_identity = NULL WHERE project_id = ?",
                                   (project.project_id,))
                elif case == "changed":
                    stage.rename(self.root / "replaced")
                    _private_directory(stage)
                    self.set_identity(project.project_id, stage)
                self.engine.init_project(stage, workspace_type=WorkspaceType.GENERAL_CHAT, _internal_workspace=True)
                moved = stage.rename(self.parent / case)
                filters = self.work.folders._snapshot_filters(self.parent)
                self.assertIn(store.project_directory_identity(moved), filters.moved_identities)

    def test_intact_project_with_the_number_of_a_deleted_one_is_still_skipped(self):
        child = self.register_child()
        self.file(self.parent / "notes.txt")
        old = self.folders / "old"
        old.mkdir()
        deleted = self.engine.init_project(old)
        old.rmdir()
        self.set_identity(deleted.project_id, child)
        with patch.object(self.general, "_dynamic_handler", self.check_copy(("notes.txt",))):
            job = self.run_job(self.submit(self.parent))
        self.assertEqual(job["status"], "succeeded", job)
        self.assertEqual(self.restricted.calls, [])

    def test_reused_identity_allows_selection_and_skips_a_case_renamed_project(self):
        child = self.register_child()
        self.file(self.parent / "notes.txt")
        old = self.folders / "old"
        old.mkdir()
        deleted = self.engine.init_project(old)
        old.rmdir()
        self.set_identity(deleted.project_id, child)
        with (
            self.subTest(folder=child),
            patch.object(self.restricted, "_dynamic_handler", self.check_copy(("records/child.txt",))),
        ):
            job = self.run_job(self.submit(child))
            self.assertEqual(job["status"], "succeeded", job)
            self.assertEqual(len(self.restricted.calls), 1)

        renamed = child.rename(child.with_name("temporary")).rename(child.with_name("Restricted"))
        identity = StateStore._directory_identity

        def lookup(path, **kwargs):
            return identity(renamed if path == child else path, **kwargs)

        with (
            self.subTest(folder=self.parent),
            patch.object(StateStore, "_directory_identity", side_effect=lookup),
            patch.object(self.general, "_dynamic_handler", self.check_copy(("notes.txt",))),
        ):
            job = self.run_job(self.submit(self.parent))
            self.assertEqual(job["status"], "succeeded", job)
            self.assertEqual(len(self.general.calls), 1)

    def test_work_still_skips_a_registered_project_at_its_original_path(self):
        self.register_child()
        self.file(self.parent / "notes.txt")
        with patch.object(self.general, "_dynamic_handler", self.check_copy(("notes.txt",))):
            job = self.run_job(self.submit(self.parent))
        self.assertEqual(job["status"], "succeeded", job)
        self.assertEqual(len(self.general.calls), 1)
        self.assertEqual(self.restricted.calls, [])

    def test_paused_job_reuses_a_legacy_fingerprint_with_a_deleted_archived_directory(self):
        child = self.register_child()
        store = self.engine.store
        archived = store.get_project_by_path(child)
        recorded = store._directory_identity(child)
        self.assertEqual(self.engine.forget_project(archived.project_id, confirm=True)["status"], "forgotten")
        shutil.rmtree(child)
        source = self.file(self.parent / "notes.txt")
        current = store._directory_identity(self.parent)
        folders = self.work.folders
        # The previous format included the recorded identity and the missing current identity.
        old_fingerprint = hashlib.sha256(json.dumps([
            sorted([(archived.project_id, str(child), recorded, None),
                    (self.project.project_id, str(self.parent), current, current)]),
            [], [], folders.excludes,
        ]).encode("utf-8")).hexdigest()
        job = self.submit(self.parent)
        with patch("oksoko.work_folders.PROVIDER_PATH_ENV", ()), patch(
            "oksoko.work_folders.opencode_user_paths", return_value=(),
        ):
            with patch.object(self.engine, "run_managed_task", side_effect=QuotaAdmissionDenied("fixture")):
                self.assertEqual(self.run_job(job)["status"], "paused_quota")
            snapshot = work_workspace(self.engine, job["id"], "snapshot")
            stamp = snapshot.with_name(".snapshot-filters")
            self.assertEqual(stamp.read_text(encoding="ascii"), "v2:" + old_fingerprint)
            stamp.write_text(old_fingerprint, encoding="ascii")
            source.unlink()
            self.work.resume(job["id"])
            with patch.object(self.general, "_dynamic_handler", self.check_copy(("notes.txt",))):
                result = self.run_job(job)
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual(len(self.general.calls), 1)

    def test_retained_legacy_copy_cannot_hide_an_omitted_directory(self):
        for case in ("registered", "archived", "stage", "saved"):
            with self.subTest(case=case):
                source = self.parent / case
                self.file(source / "notes.txt")
                child = self.file(source / "plan" / "trip.txt").parent
                if case == "stage":
                    old = self.retained_snapshot("f" * 32).parent / "watch"
                    self.register_deleted_stage(old, child)
                else:
                    old = self.folders / ("old-" + case)
                    old.mkdir()
                    project = self.engine.init_project(old)
                    old.rmdir()
                    self.set_identity(project.project_id, child)
                if case in ("archived", "saved"):
                    self.assertEqual(self.engine.forget_project(project.project_id, confirm=True)["status"], "forgotten")
                job = self.submit(source)
                snapshot = self.retained_snapshot(job["id"])
                _private_directory(snapshot)
                self.file(snapshot / "notes.txt")
                stamp = self.work.folders._snapshot_filters(source).fingerprint
                snapshot.with_name(".snapshot-filters").write_text(stamp, encoding="ascii")
                if case == "saved":
                    self.work.save_stage(job["id"], "watch", {
                        "director_provider": self.general.name, "task_id": "prior", "output": "Saved",
                        "worker_results": [],
                    })
                result = self.run_job(job)
                self.assertEqual(result["status"], "failed", result)
                self.assertIsNone(result["result"])
                self.assertEqual(result["error"], translate("tr", "error.folder_moved_project"
                                                            if case == "registered" else "error.folder_context_changed"))
                self.assertEqual(self.general.calls, [])

    def test_user_registration_in_a_conversation_directory_keeps_its_boundary(self):
        old = self.retained_snapshot("b" * 32).parent / "watch"
        _private_directory(old)
        self.file(old / "private.txt")
        self.engine.init_project(old, allowed_providers=[self.restricted.name])
        old.rename(self.parent / "moved")
        self.file(self.parent / "notes.txt")
        result = self.run_job(self.submit(self.parent))
        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(result["error"], _MOVED_PROJECT["tr"])
        self.assertEqual(self.general.calls, [])

    def legacy_snapshot(self, source):
        self.file(source / "notes.txt")
        job = self.submit(source)
        snapshot = self.retained_snapshot(job["id"])
        _private_directory(snapshot)
        self.file(snapshot / "notes.txt")
        stamp = snapshot.with_name(".snapshot-filters")
        stamp.write_text(self.work.folders._snapshot_filters(source).fingerprint, encoding="ascii")
        return job, stamp

    def test_legacy_collision_requires_restart_even_after_removal(self):
        for case in ("archived", "stage", "replaced", "unreadable"):
            with self.subTest(case=case):
                source = self.parent / case
                child = source / "plan"
                if case == "stage":
                    child.mkdir(parents=True)
                    self.register_deleted_stage(self.retained_snapshot("f" * 32).parent / "watch", child)
                else:
                    old = child if case == "replaced" else self.folders / ("old-" + case)
                    old.mkdir(parents=True)
                    project = self.engine.init_project(old)
                    if case == "replaced":
                        old.rename(self.root / "original")
                    else:
                        child.mkdir(parents=True)
                        old.rmdir()
                        self.set_identity(project.project_id, child)
                    self.assertEqual(self.engine.forget_project(project.project_id, confirm=True)["status"], "forgotten")
                removed = self.file(child / "trip.txt")
                job, stamp = self.legacy_snapshot(source)
                removed.unlink()
                # The collision alone must suffice, even with no visible timestamp change.
                future = child.stat().st_ctime + 3600
                os.utime(stamp, (future, future))
                with self.refuse_directory(child) if case == "unreadable" else nullcontext():
                    result = self.run_job(job)
                self.assertEqual(result["status"], "failed", result)
                self.assertEqual(result["error"], translate("tr", "error.folder_context_changed"))
                self.assertEqual(self.general.calls, [])

    def test_legacy_archive_checks_only_its_own_directory_times(self):
        for case in ("ctime", "nested", "unchanged"):
            with self.subTest(case=case):
                source = self.parent / case
                archive = source / "old"
                archive.mkdir(parents=True)
                project = self.engine.init_project(archive)
                self.assertEqual(self.engine.forget_project(project.project_id, confirm=True)["status"], "forgotten")
                directory = archive / "nested" if case == "nested" else archive
                if case != "unchanged":
                    removed = self.file(directory / "trip.txt")
                job, stamp = self.legacy_snapshot(source)
                if case != "unchanged":
                    removed.unlink()
                # Separate times explicitly, including a removal with a restored mtime.
                now = directory.stat().st_ctime
                if case == "ctime":
                    os.utime(directory, (now - 7200, now - 7200))
                    os.utime(stamp, (now - 3600, now - 3600))
                else:
                    os.utime(stamp, (now + 3600, now + 3600))
                    if case == "unchanged":
                        directory = self.file(source / "other" / "new.txt").parent
                    os.utime(directory, (now + 7200, now + 7200))
                before = len(self.general.calls)
                with patch.object(self.general, "_dynamic_handler", self.check_copy(("notes.txt",))):
                    result = self.run_job(job)
                if case == "unchanged":
                    self.assertEqual(result["status"], "succeeded", result)
                else:
                    self.assertEqual(result["status"], "failed", result)
                    self.assertEqual(result["error"], translate("tr", "error.folder_context_changed"))
                    self.assertEqual(len(self.general.calls), before)

    def test_legacy_archive_does_not_accept_an_in_place_binary_rewrite(self):
        archive = self.parent / "old"
        document = self.file(archive / "trip.txt")
        project = self.engine.init_project(archive)
        self.assertEqual(self.engine.forget_project(project.project_id, confirm=True)["status"], "forgotten")
        job, stamp = self.legacy_snapshot(self.parent)
        document.write_bytes(b"binary\0")
        later = stamp.stat().st_mtime + 3600
        os.utime(document, (later, later))
        result = self.run_job(job)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], translate("tr", "error.folder_context_changed"))
        self.assertEqual(self.general.calls, [])

    def test_legacy_archive_requires_restart_without_opening_an_unreadable_file(self):
        archive = self.parent / "old"
        document = self.file(archive / "trip.txt")
        project = self.engine.init_project(archive)
        self.assertEqual(self.engine.forget_project(project.project_id, confirm=True)["status"], "forgotten")
        job, _ = self.legacy_snapshot(self.parent)
        platform = get_platform()
        open_nofollow = platform.open_nofollow
        attempts = []

        def refuse_document(path, *args, **kwargs):
            if Path(path).name == document.name:
                attempts.append(path)
                raise PermissionError
            return open_nofollow(path, *args, **kwargs)

        with patch.object(platform, "open_nofollow", refuse_document):
            result = self.run_job(job)
        self.assertEqual(attempts, [])
        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(result["error"], translate("tr", "error.folder_context_changed"))
        self.assertEqual(self.general.calls, [])

    def test_legacy_archive_requires_restart_on_deletion_during_enumeration(self):
        for case in ("direct", "nested"):
            with self.subTest(case=case):
                source = self.parent / case
                archive = source / "old"
                directory = archive / "nested" if case == "nested" else archive
                document = self.file(directory / "trip.txt")
                project = self.engine.init_project(archive)
                self.assertEqual(self.engine.forget_project(project.project_id, confirm=True)["status"], "forgotten")
                job, stamp = self.legacy_snapshot(source)
                before = directory.stat()
                # Keep both directory samples older than the stamp, with distinct mtimes.
                later = before.st_mtime + 3600
                os.utime(stamp, (later, later))
                scandir = os.scandir

                def delete_before_listing(path):
                    info = os.fstat(path) if isinstance(path, int) else os.stat(path)
                    if os.path.samestat(info, before) and document.exists():
                        document.unlink()
                        earlier = before.st_mtime - 3600
                        os.utime(directory, (earlier, earlier))
                    return scandir(path)

                with patch("os.scandir", delete_before_listing):
                    result = self.run_job(job)
                self.assertFalse(document.exists())
                self.assertEqual(result["status"], "failed", result)
                self.assertEqual(result["error"], translate("tr", "error.folder_context_changed"))
                self.assertEqual(self.general.calls, [])

    def test_legacy_unreadable_moved_registration_still_protects_its_identity(self):
        child = self.register_child().rename(self.parent / "moved")
        job, _ = self.legacy_snapshot(self.parent)
        with self.refuse_directory(child):
            result = self.run_job(job)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], _MOVED_PROJECT["tr"])
        self.assertEqual(self.general.calls, [])

    def test_legacy_scan_limits_require_restart(self):
        for case in ("entries", "depth"):
            with self.subTest(case=case):
                source = self.parent / case
                depth = 25 if case == "depth" else 1
                (source / ("sub/" * depth)).mkdir(parents=True)
                job, _ = self.legacy_snapshot(source)
                with patch("oksoko.work_folders._MAX_ENTRIES", 100 if case == "depth" else 1):
                    result = self.run_job(job)
                self.assertEqual(result["status"], "failed", result)
                self.assertEqual(result["error"], translate("tr", "error.folder_context_changed"))
                self.assertEqual(self.general.calls, [])

    def test_legacy_pause_with_an_empty_or_excluded_archive_resumes(self):
        for kind in ("empty", "excluded", "nested"):
            with self.subTest(kind=kind):
                source = self.parent / kind
                child = source / "old"
                child.mkdir(parents=True)
                self.file(source / "notes.txt")
                if kind != "empty":
                    self.file(child / "ignored.bin")
                    self.file(child / ".hidden" / "private.txt")
                    self.file(child / "vendor" / "private.txt")
                if kind == "nested":
                    self.file(child / "new" / "inside.md")
                project = self.engine.init_project(child)
                self.assertEqual(self.engine.forget_project(project.project_id, confirm=True)["status"], "forgotten")
                job = self.submit(source)
                snapshot = self.retained_snapshot(job["id"])
                _private_directory(snapshot)
                self.file(snapshot / "notes.txt")
                stamp = self.work.folders._snapshot_filters(source).fingerprint
                snapshot.with_name(".snapshot-filters").write_text(stamp, encoding="ascii")
                before = len(self.general.calls)
                with patch.object(self.general, "_dynamic_handler", self.check_copy(("notes.txt",))):
                    result = self.run_job(job)
                if kind == "nested":
                    self.assertEqual(result["status"], "failed")
                    self.assertEqual(result["error"], translate("tr", "error.folder_context_changed"))
                    self.assertEqual(len(self.general.calls), before)
                else:
                    self.assertEqual(result["status"], "succeeded", result)
                    self.assertEqual(len(self.general.calls), before + 1)

    def refuse_directory(self, unreadable):
        cls = type(get_platform())
        operation = "pin_directory" if isinstance(get_platform(), WindowsPlatform) else "open_directory"
        original = getattr(cls, operation)

        def refuse(platform, path, **kwargs):
            if Path(path).name == unreadable.name:
                raise PermissionError
            return original(platform, path, **kwargs)

        return patch.object(cls, operation, refuse)

    def test_new_inventory_cannot_silently_skip_an_unreadable_child(self):
        self.file(self.parent / "notes.txt")
        unreadable = self.file(self.parent / "private" / "inside.txt").parent
        job = self.submit(self.parent)
        with self.refuse_directory(unreadable):
            result = self.run_job(job)
        self.assertEqual(result["status"], "failed")
        self.assertFalse(self.general.calls)

    def test_recovered_inventory_needs_the_complete_original_path_set(self):
        self.file(self.parent / "notes.txt")
        self.file(self.parent / "nested" / "inside.txt")
        folder = self.parent.relative_to(self.folders).as_posix()
        job = self.work.submit(None, {
            "text": "List all files", "mode": "shadow", "request_id": "inventory", "folder": folder,
        })
        snapshot = self.retained_snapshot(job["id"])
        self.work.folders.snapshot(self.work.folders.bind(folder), snapshot, project_id=self.project.project_id)
        (snapshot / "nested" / "inside.txt").unlink()
        self.work.save_stage(job["id"], "watch", {
            "director_provider": self.general.name, "task_id": "prior", "output": "notes.txt",
            "worker_results": [], "complete": True,
        })
        result = self.run_job(job)
        self.assertEqual(result["status"], "failed")
        self.assertFalse(self.general.calls)

    def test_saved_folder_claims_without_a_snapshot_fail_without_replay(self):
        self.file(self.parent / "notes.txt")
        folder = self.parent.relative_to(self.folders).as_posix()
        for index, (prompt, answer) in enumerate((
            ("List all files", "notes.txt"),
            ("Count the files", "1"),
            ("Review the selected files", "1 file"),
            ("Review the selected files", "I reviewed all files.\nnotes.txt"),
            ("Review the selected files", "I cannot read the files."),
        )):
            with self.subTest(prompt=prompt, answer=answer):
                job = self.work.submit(None, {
                    "text": prompt, "mode": "shadow", "request_id": f"saved-{index}", "folder": folder,
                })
                self.work.save_stage(job["id"], "watch", {
                    "director_provider": self.general.name, "task_id": "prior", "output": answer,
                    "worker_results": [], "complete": True,
                })
                result = self.run_job(job)
                self.assertEqual(result["status"], "failed")
                # A refusal stays readable next to the reason. Unverified claims about the files are not shown.
                self.assertEqual(result["result"], answer if answer.startswith("I cannot") else None)
                self.assertFalse(self.general.calls)
                self.assertFalse(self.restricted.calls)

    def test_legacy_pause_keeps_ignoring_an_unreadable_child(self):
        unreadable = self.file(self.parent / "unreadable" / "inside.txt").parent
        job, _ = self.legacy_snapshot(self.parent)
        with self.refuse_directory(unreadable), patch.object(
            self.general, "_dynamic_handler", self.check_copy(("notes.txt",)),
        ):
            result = self.run_job(job)
        self.assertEqual(result["status"], "succeeded", result)

    def test_unrelated_registration_does_not_hide_saved_answers_or_authorize_new_calls(self):
        for version in ("old", "new"):
            for saved in (True, False):
                with self.subTest(version=version, saved=saved):
                    source = self.file(self.parent / f"{version}-{saved}" / "notes.txt").parent
                    job = self.submit(source)
                    snapshot = self.retained_snapshot(job["id"])
                    self.work.folders.snapshot(self.work.folders.bind(source.relative_to(self.folders).as_posix()),
                                               snapshot, project_id=self.project.project_id)
                    if version == "old":
                        stamp = snapshot.with_name(".snapshot-filters")
                        stamp.write_text(stamp.read_text(encoding="ascii").removeprefix("v2:"), encoding="ascii")
                    if saved:
                        self.work.save_stage(job["id"], "watch", {
                            "director_provider": self.general.name, "task_id": "prior", "output": "Saved",
                            "worker_results": [],
                        })
                    other = self.root / f"other-{version}-{saved}"
                    other.mkdir()
                    self.engine.init_project(other)
                    result = self.run_job(job)
                    if saved:
                        self.assertEqual((result["status"], result["result"]), ("succeeded", "Saved"))
                    else:
                        self.assertEqual(result["status"], "failed")
                        self.assertEqual(result["error"], translate("tr", "error.folder_context_changed"))
                    self.assertEqual(self.general.calls, [])

    def test_provider_paths_from_environment_are_excluded_before_opening(self):
        config_root = self.parent / "provider-config"
        data_root = self.parent / "provider-data"
        config = self.file(config_root / "opencode" / "config.json")
        config_variant = self.file(config_root / "opencode" / "Config.JSON")
        auth = self.file(data_root / "opencode" / "auth.json")
        cloud = self.file(self.parent / "cloud-profile.yaml")
        self.file(self.parent / "archive" / "config.json")
        self.file(config_root / "notes.txt")
        protected = [config, config_variant, auth, cloud]
        if os.name != "nt":
            target = self.file(self.parent / "archive" / "session-fixture.yaml")
            (config_root / "opencode" / "opencode.jsonc").symlink_to(target)
            protected.append(target)
        protected_ids = {(info.st_dev, info.st_ino) for info in (path.stat() for path in protected)}
        platform_class = type(get_platform())
        open_nofollow = platform_class.open_nofollow

        def check_open(platform, path, *args, **kwargs):
            try:
                info = os.stat(path, dir_fd=kwargs.get("dir_fd"), follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                self.assertNotIn((info.st_dev, info.st_ino), protected_ids)
            return open_nofollow(platform, path, *args, **kwargs)

        expected = ("archive/config.json", "provider-config/notes.txt")
        with (
            patch.dict(os.environ, {"XDG_CONFIG_HOME": str(config_root), "XDG_DATA_HOME": str(data_root),
                                    "GOOGLE_APPLICATION_CREDENTIALS": str(cloud)}),
            patch.object(platform_class, "open_nofollow", check_open),
            patch.object(self.general, "_dynamic_handler", self.check_copy(expected)),
        ):
            self.assertEqual(self.send(), "Context checked")
            job = self.run_job(self.submit(self.parent))
            self.assertEqual(job["status"], "succeeded", job)

    def test_retained_folder_snapshot_cannot_bypass_new_boundaries(self):
        self.file(self.parent / "docs" / "restricted" / "old.txt")
        job = self.submit(self.parent)
        snapshot = self.retained_snapshot(job["id"])
        self.work.folders.snapshot(self.work.folders.bind("group/parent"), snapshot,
                                   project_id=self.project.project_id)
        self.assertTrue((snapshot / "docs" / "restricted" / "old.txt").is_file())
        self.register_child()

        result = self.run_job(job)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], translate("tr", "error.folder_context_changed"))
        self.assertEqual(self.general.calls, [])
        self.assertEqual(self.restricted.calls, [])

    def test_legacy_folder_snapshot_without_filter_evidence_is_refused(self):
        self.file(self.parent / "parent.txt")
        job = self.submit(self.parent)
        snapshot = self.retained_snapshot(job["id"])
        self.file(snapshot / "legacy.txt")

        result = self.run_job(job)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], translate("tr", "error.folder_context_changed"))
        self.assertEqual(self.general.calls, [])

    def test_next_stage_reuses_the_snapshot_only_without_links(self):
        self.engine.config.allowed_providers.append(self.restricted.name)
        self.engine.init_project(self.parent, allowed_providers=self.engine.config.allowed_providers)
        outside = self.file(self.root / "outside.txt")
        sources = {kind: self.file(self.parent / kind / "nested/context.txt")
                   for kind in ("unchanged", "symbolic", "hard")}
        for kind, source in sources.items():
            with self.subTest(kind=kind):
                job = self.submit(source.parent.parent)
                snapshot = work_workspace(self.engine, job["id"], "snapshot")
                phases = []
                copies = []

                def reply(request, _):
                    phase = request.working_dir.name
                    phases.append(phase)
                    if phase == "watch":
                        self.assertEqual(os.lstat(snapshot / "nested/context.txt").st_nlink, 1)
                        source.write_text("Changed after the snapshot", encoding="utf-8")
                        link = snapshot / "nested/linked.txt"
                        if kind == "symbolic":
                            link.symlink_to(outside)
                        elif kind == "hard":
                            os.link(snapshot / "nested/context.txt", link)
                    else:
                        copy = request.working_dir / "project/nested"
                        copies.append(((copy / "linked.txt").exists(),
                                       (copy / "context.txt").read_text(encoding="utf-8")))
                    return FakeScriptStep(stdout="Context checked")

                if kind == "symbolic":
                    probe = self.root / "link-probe"
                    try:
                        probe.symlink_to(outside)
                    except OSError as exc:
                        if getattr(exc, "winerror", None) == 1314:
                            self.skipTest("Creating symbolic links requires permission")
                        raise
                    probe.unlink()
                with patch.object(self.general, "_dynamic_handler", reply), \
                        patch.object(self.restricted, "_dynamic_handler", reply):
                    result = self.run_job(job)
                if kind == "unchanged":
                    self.assertEqual(result["status"], "succeeded", result)
                    self.assertEqual(phases, ["watch", "verify"])
                    self.assertEqual(copies, [(False, "Synthetic fixture")])
                else:
                    self.assertEqual(result["status"], "failed", result)
                    self.assertEqual(result["error"], translate("tr", "error.folder_context_changed"))
                    self.assertEqual(phases, ["watch"])

    def make_link(self, link, target, *, directory=False):
        try:
            link.symlink_to(target, target_is_directory=directory)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest("Creating symbolic links requires permission")
            raise

    def test_resumed_stage_refuses_changed_folder_entries_before_dispatch(self):
        outside = self.file(self.root / "outside" / "file.txt")
        kinds = (
            "file", "directory", "hard", "beside", "deep-beside", "hard-beside", "git", "project", "dangling",
            "unreadable",
        )
        for kind in kinds:
            self.file(self.parent / kind / "nested/context.txt")
        for kind in kinds:
            with self.subTest(kind=kind):
                job = self.submit(self.parent / kind)
                with patch.object(self.engine, "run_managed_task", side_effect=QuotaAdmissionDenied("fixture")):
                    paused = self.run_job(job)
                    self.assertEqual(paused["status"], "paused_quota", paused)
                stage = work_workspace(self.engine, job["id"], "watch")
                copy = stage / "project"
                self.assertTrue((copy / "nested/context.txt").is_file())
                if kind == "file":
                    self.make_link(copy / "link", outside)
                elif kind == "directory":
                    self.make_link(copy / "nested/link", outside.parent, directory=True)
                elif kind == "hard":
                    os.link(outside, copy / "hard.txt")
                elif kind == "beside":
                    self.make_link(stage / "link", outside)
                elif kind in ("deep-beside", "hard-beside"):
                    nested = stage / "client" / ".git" / "cache"
                    nested.mkdir(parents=True)
                    if kind == "deep-beside":
                        self.make_link(nested / "link", outside)
                    else:
                        os.link(outside, nested / "link")
                elif kind == "git":
                    self.make_link(stage / ".git", outside.parent, directory=True)
                elif kind in ("project", "dangling"):
                    copy.rename(stage / "old")
                    target = outside.parent if kind == "project" else self.root / "missing"
                    self.make_link(copy, target, directory=True)

                scan = os.scandir
                unreadable = copy / "nested"
                identity = unreadable.lstat() if kind == "unreadable" else None

                def scan_directory(path):
                    if identity is not None:
                        match = (os.path.samestat(os.fstat(path), identity) if isinstance(path, int)
                                 else Path(path) == unreadable)
                        if match:
                            raise PermissionError
                    return scan(path)

                self.work.resume(job["id"])
                with patch("os.scandir", scan_directory):
                    result = self.run_job(job)
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["error"], translate("tr", "error.folder_context_changed"))
                self.assertFalse(any(call.working_dir == stage for adapter in (self.general, self.restricted)
                                     for call in adapter.calls))

    def test_saved_folder_result_checks_a_retained_copy_before_reuse(self):
        outside = self.file(self.root / "outside.txt")
        for kind in ("linked", "dangling", "intact", "missing-copy", "missing-stage"):
            with self.subTest(kind=kind):
                job = self.submit(self.file(self.parent / kind / "context.txt").parent)
                self.work.save_stage(job["id"], "watch", {
                    "director_provider": self.general.name, "task_id": "prior", "output": "Saved", "worker_results": [],
                })
                stage = self.retained_snapshot(job["id"]).parent / "watch"
                if kind != "missing-stage":
                    _private_directory(stage)
                if kind == "dangling":
                    self.make_link(stage / "project", self.root / "missing", directory=True)
                elif kind in ("intact", "linked"):
                    (stage / "project").mkdir()
                    if kind == "linked":
                        os.link(outside, stage / "client.txt")
                result = self.run_job(job)
                if kind in ("linked", "dangling"):
                    self.assertEqual(result["status"], "failed")
                    self.assertEqual(result["error"], translate("tr", "error.folder_context_changed"))
                    self.assertIsNone(result["result"])
                else:
                    self.assertEqual((result["status"], result["result"]), ("succeeded", "Saved"))
                self.assertEqual(self.general.calls, [])

    def test_stage_rejects_windows_file_reparse_points_even_when_lstat_follows_them(self):
        stage = self.root / "stage"
        leaf = self.file(stage / "project" / "file.txt")
        platform = WindowsPlatform()
        original = os.lstat
        for hidden in (True, False):
            def attributes(path):
                if hidden and path == leaf:
                    raise UnsafePathError("Reparse point")

            def lstat(path):
                if not hidden and Path(path) == leaf:
                    return SimpleNamespace(st_mode=stat.S_IFREG, st_nlink=1,
                                           st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                return original(path)

            with (
                self.subTest(hidden=hidden),
                patch("oksoko.work_execution._held_workspace", return_value=nullcontext((stage, None))),
                patch("oksoko.work_execution.get_platform", return_value=platform),
                patch.object(platform, "hold_directory", return_value=nullcontext()),
                patch.object(platform, "_check_file_attributes", side_effect=attributes),
                patch("os.lstat", side_effect=lstat),
            ):
                self.assertFalse(stage_context_intact(self.engine, stage))

    def test_stage_skips_only_missing_non_project_directories_on_open(self):
        stage = self.retained_snapshot("a" * 32).parent / "watch"
        _private_directory(stage)
        (stage / "project").mkdir()
        (stage / "temporary").mkdir()
        platform = get_platform()
        method = "hold_directory" if os.name == "nt" else "open_directory"
        original = getattr(platform, method)
        for name, error, intact in (
            ("temporary", FileNotFoundError, True), ("temporary", PermissionError, False),
            ("project", FileNotFoundError, False),
        ):
            def open_child(path, **kwargs):
                if Path(path).name == name:
                    raise error
                return original(path, **kwargs)

            with self.subTest(name=name, error=error), patch.object(platform, method, side_effect=open_child):
                self.assertEqual(stage_context_intact(self.engine, stage), intact)

    def test_folder_stage_rejects_a_link_left_by_its_last_attempt(self):
        outside = self.file(self.root / "outside.txt")
        probe = self.root / "link-probe"
        self.make_link(probe, outside)
        probe.unlink()
        sources = {kind: self.file(self.parent / kind / "context.txt").parent
                   for kind in ("success", "raised_quota", "raised", "canceled", "quota")}
        for kind, source in sources.items():
            with self.subTest(kind=kind):
                job = self.submit(source)
                run_managed = self.engine.run_managed_task
                execute = self.engine._safe_execute_adapter

                def execute_and_change_copy(provider, request, **kwargs):
                    result = execute(provider, request, **kwargs)
                    self.make_link(request.working_dir / "project" / "link", outside)
                    return result

                def finish_run(**kwargs):
                    outcome = run_managed(**kwargs)
                    if kind == "raised_quota":
                        raise QuotaAdmissionDenied("fixture")
                    if kind == "raised":
                        raise RuntimeError("fixture")
                    if kind == "canceled":
                        self.work.cancel(job["id"])
                    return outcome

                step = (FakeScriptStep(returncode=1, stderr="Rate limit exceeded") if kind == "quota"
                        else FakeScriptStep(stdout="Context checked"))
                with (
                    patch.object(self.general, "_dynamic_handler", return_value=step),
                    patch.object(self.engine, "_safe_execute_adapter", side_effect=execute_and_change_copy),
                    patch.object(self.engine, "run_managed_task", side_effect=finish_run),
                ):
                    result = self.run_job(job)
                self.assertEqual(result["status"], "canceled" if kind == "canceled" else "failed", result)
                self.assertEqual(result["error"], None if kind == "canceled" else
                                 translate("tr", "error.folder_context_changed"))
                self.assertIsNone(result["result"])
                self.assertIsNone(self.work.completed_stage(job["id"], "watch"))
                self.assertEqual(result["metrics"], [])

    def test_recovery_checks_the_folder_copy_before_it_keeps_a_result(self):
        outside = self.file(self.root / "outside.txt")
        for kind, status in (("unchanged", "succeeded"), ("changed", "failed")):
            with self.subTest(kind=kind):
                job = self.submit(self.file(self.parent / kind / "context.txt").parent)
                run_managed = self.engine.run_managed_task

                def stop_after_the_result(**kwargs):
                    run_managed(**kwargs)
                    raise KeyboardInterrupt

                with (
                    patch.object(self.general, "_dynamic_handler", return_value=FakeScriptStep(
                        stdout="context.txt contains the text Synthetic fixture.")),
                    patch.object(self.engine, "run_managed_task", side_effect=stop_after_the_result),
                    self.assertRaises(KeyboardInterrupt),
                ):
                    self.run_job(job)
                if kind == "changed":
                    self.make_link(work_workspace(self.engine, job["id"], "watch") / "project" / "link", outside)
                calls = len(self.general.calls)
                self.assertFalse(self.work._recover())
                if kind == "unchanged":
                    self.run_job(job)
                result = self.work.get(job["id"])
                self.assertEqual(result["status"], status, result)
                self.assertEqual(result["error"], translate("tr", "error.folder_context_changed")
                                 if kind == "changed" else None)
                self.assertEqual(self.work.completed_stage(job["id"], "watch") is None, kind == "changed")
                self.assertEqual(len(self.general.calls), calls)

    def test_resumed_folder_stages_allow_client_data_interrupted_copies_and_an_image(self):
        self.file(self.parent / "context.txt")
        self.general.accepts_image_input = True
        third = FakeAdapter("third-fixture")
        self.engine.registry.register(third)
        verdict = json.dumps({"checks": [
            {"criterion_id": name, "passed": True, "evidence": "Context checked", "reason": "Grounded"}
            for name in ("scope", "grounding", "uncertainty")
        ]})
        for adapter in (self.general, self.restricted, third):
            adapter._dynamic_handler = lambda request, _: FakeScriptStep(
                stdout='{"steps":["Inspect context","Identify risks"]}' if request.working_dir.name == "plan"
                else verdict if "verify" in request.working_dir.name or "judge" in request.working_dir.name
                else "Context checked")
        self.engine.config.allowed_providers.extend([self.restricted.name, "third-fixture"])
        self.engine.init_project(self.parent, allowed_providers=self.engine.config.allowed_providers)
        attachment = {"name": "sample.png", "media_type": "image/png", "data": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAAB"}
        for mode in sorted(MODES):
            with self.subTest(mode=mode):
                future = datetime.now(timezone.utc) + timedelta(minutes=1)
                schedule = {"run_at": future.isoformat()} if mode == "autopilot" else {}
                job = self.work.submit(None, {
                    "text": "Review the selected files", "mode": mode, "request_id": mode,
                    "folder": "group/parent", "attachment": attachment if mode == "shadow" else None, **schedule,
                })
                if mode == "autopilot":
                    self.work.approve(job["id"], job["approval"]["digest"])
                with (
                    patch("oksoko.work._timestamp", return_value=(future + timedelta(minutes=1)).isoformat()),
                    patch.object(self.engine, "run_managed_task", side_effect=QuotaAdmissionDenied("fixture")),
                ):
                    paused = self.run_job(job)
                    self.assertEqual(paused["status"], "paused_quota", paused)
                stage = work_workspace(self.engine, job["id"], paused["phase"])
                self.assertTrue((stage / "project/context.txt").is_file())
                self.file(stage / "client.txt")
                for name in ("client", ".context-left", ".git-left", ".git-left-old"):
                    (stage / name).mkdir()
                self.file(stage / "client" / "cache.txt")
                self.work.resume(job["id"])
                result = self.run_job(job)
                self.assertEqual(result["status"], "succeeded", result)
                if mode == "shadow":
                    self.assertTrue(any(call.working_dir == stage and call.input_image for call in self.general.calls))

    def test_link_appearing_after_snapshot_entry_check_is_not_followed(self):
        self.file(self.parent / "context.txt")
        link = self.root / "link"
        self.make_link(link, self.file(self.root / "outside.txt"))
        copytree = shutil.copytree

        def replace_after_check(src, dst, *, ignore, **options):
            def switch(path, names):
                ignored = ignore(path, names)
                link.replace(Path(path) / "context.txt")
                return ignored

            return copytree(src, dst, ignore=switch, **options)

        with patch("shutil.copytree", replace_after_check):
            result = self.run_job(self.submit(self.parent))
        self.assertFalse(link.is_symlink())
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], translate("tr", "error.folder_context_changed"))
        self.assertEqual(self.general.calls, [])


class OpenCodeMessageTests(unittest.TestCase):
    def parse(self, *parts, trailing_error=False):
        events = [{"type": "text", "part": {"type": "text", "text": part}} for part in parts]
        events.append({"type": "step_finish", "part": {"type": "step-finish", "reason": "stop"}})
        if trailing_error:
            events.append({"type": "error", "message": "Rate limit exceeded"})
        proc = ProcessResult(0, "\n".join(json.dumps(event) for event in events), "", False, False, 0, 1)
        return OpenCodeAdapter().parse_output(proc)

    def test_final_message_preserves_standalone_whitespace_parts(self):
        result = self.parse("First paragraph.", "\n\n", "Second", " ", "paragraph.")
        self.assertTrue(result.ok, result.error_message)
        self.assertEqual(result.output_text, "First paragraph.\n\nSecond paragraph.")

    def test_only_whitespace_is_neither_success_nor_prior_result_evidence(self):
        for error in (False, True):
            with self.subTest(trailing_error=error):
                result = self.parse(" ", "\n\t", trailing_error=error)
                self.assertFalse(result.ok)
                self.assertEqual(result.output_text, "")
                self.assertFalse(result.raw_metadata.get("result_produced", False))
