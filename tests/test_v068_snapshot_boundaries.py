"""Offline regressions for context boundaries and OpenCode message assembly."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.opencode import OpenCodeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationService, _private_directory
from oksoko.core import OksokoEngine
from oksoko.panel_i18n import translate
from oksoko.platform import get_platform
from oksoko.runner import ProcessResult
from oksoko.work import WorkService
from oksoko.work_execution import work_workspace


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

    def test_recorded_directory_identity_blocks_copy_and_selection_under_an_alias(self):
        child = self.register_child()
        alias = child.rename(self.parent / "relocated")
        # Keep the canonical location present too. Its new inode must not erase the old identity.
        self.file(child / "replacement.txt")
        self.file(self.parent / "parent.txt")
        with patch.object(self.general, "_dynamic_handler", self.check_copy(("parent.txt",))):
            self.assertEqual(self.send(), "Context checked")
            self.assertEqual(self.run_job(self.submit(self.parent))["status"], "succeeded")
        for folder in (alias, alias / "records"):
            with self.subTest(folder=folder):
                job = self.run_job(self.submit(folder))
                self.assertEqual(job["status"], "failed")
                self.assertEqual(job["error"], translate("tr", "error.folder_project_boundary"))
        self.assertEqual(len(self.general.calls), 2)
        self.assertEqual(self.restricted.calls, [])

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
