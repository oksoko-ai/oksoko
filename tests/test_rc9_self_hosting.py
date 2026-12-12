"""Protect an installed source tree while allowing separate development."""

from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import test_rc5_stabilization as fixtures
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.core import PolicyViolationError, SubtaskSpec
from oksoko.git_utils import GitTimeoutError, capture_worktree_deliverable
from oksoko.models import Mode, PermissionScope, TaskStatus


WRITE = PermissionScope.WORKSPACE_WRITE


class SelfHostingTests(TestCase):
    setUp = fixtures.RC5StabilizationTests.setUp
    git = fixtures.RC5StabilizationTests.git
    engine = fixtures.RC5StabilizationTests.engine
    worktree = fixtures.RC5StabilizationTests.worktree

    def package(self):
        package = self.repo / "src/oksoko/__init__.py"
        package.parent.mkdir(parents=True)
        package.write_text("fixture install source")
        return package

    def test_director_and_apply_refuse_running_checkout_before_leasing(self):
        package = self.package()
        fake = FakeAdapter("d")
        engine = self.engine(fake)
        project = engine.require_project(self.repo)
        handle = self.worktree()
        (handle.worktree_path / "output.txt").write_text("fixture output")
        capture_worktree_deliverable(handle, engine.paths.delivery_location(project.project_id), "fixture")
        digest = engine.inspect_deliverable(self.repo, "fixture")["manifest_sha256"]
        with patch("oksoko.__file__", str(package)):
            with self.assertRaisesRegex(PolicyViolationError, "separate development checkout"):
                engine.run_managed_task(project_path=self.repo, prompt="fixture", permission_scope=WRITE)
            with self.assertRaisesRegex(PolicyViolationError, "separate development checkout"):
                engine.apply_deliverable(self.repo, "fixture", confirm=True, expected_manifest_sha256=digest)
        self.assertIsNone(engine.store.get_lease(project.project_id))
        self.assertFalse(fake.calls)
        self.assertEqual(package.read_text(), "fixture install source")

    def test_git_timeout_does_not_cache_a_partial_protected_list(self):
        engine = self.engine(FakeAdapter("d"))
        with patch("oksoko.core.git_checkout_root", side_effect=GitTimeoutError("slow")):
            with self.assertRaises(GitTimeoutError):
                engine.project_overlaps_installed_source(self.repo)
        self.assertIsNone(engine._protected_source_paths)

    def test_overlap_detection_covers_parent_child_and_aliases(self):
        package = self.package()
        directory = self.repo / "docs"
        directory.mkdir()
        alias = self.root / "linked source"
        alias.symlink_to(self.repo, target_is_directory=True)
        separated = self.root.resolve() / "development"
        separated.mkdir()
        engine = self.engine(FakeAdapter("d"))
        with patch("oksoko.__file__", str(package)):
            for path in (self.repo, self.root, directory, alias):
                self.assertTrue(engine.project_overlaps_installed_source(path), path)
            self.assertFalse(engine.project_overlaps_installed_source(separated))
            actual = engine.store._directory_identity
            with patch.object(engine.store, "_directory_identity", side_effect=lambda path: (
                actual(self.repo) if path == separated else actual(path)
            )):
                self.assertTrue(engine.project_overlaps_installed_source(separated))

    def test_read_only_director_and_isolated_write_worker_remain_usable(self):
        package = self.package()
        d = FakeAdapter("d")
        w = FakeAdapter("w", script=[FakeScriptStep(write_file=("fixture.txt", "isolated"))])
        engine = self.engine(d, w)
        project = engine.require_project(self.repo)
        with patch("oksoko.__file__", str(package)):
            result = engine.run_managed_task(project_path=self.repo, prompt="Read fixture", director_provider="d")
            self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
            session = engine.store.create_director_session(project.project_id, "d", Mode.TEAM, permission_scope=WRITE)
            try:
                worker = engine.delegate_subtask(
                    project_path=self.repo, parent_session_id=session.session_id,
                    parent_fencing_token=session.fencing_token, parent_task_id=None,
                    spec=SubtaskSpec("Fixture write", "w", permission_scope=WRITE),
                )
            finally:
                engine.store.release_session(session.session_id)
            self.assertEqual(worker["status"], "succeeded")
            task_id = worker["task_id"]
            digest = engine.inspect_deliverable(self.repo, task_id)["manifest_sha256"]
            with self.assertRaises(PolicyViolationError):
                engine.apply_deliverable(self.repo, task_id, confirm=True, expected_manifest_sha256=digest)
        self.assertFalse((self.repo / "fixture.txt").exists())

    def test_site_packages_layout_protects_only_relevant_package_tree(self):
        package = self.root / "site-packages/oksoko/__init__.py"
        package.parent.mkdir(parents=True)
        package.write_text("fixture installed distribution")
        engine = self.engine(FakeAdapter("d", script=[FakeScriptStep(write_file=("fixture.txt", "edit"))]))
        with patch("oksoko.__file__", str(package)):
            self.assertTrue(engine.project_overlaps_installed_source(package.parent))
            self.assertFalse(engine.project_overlaps_installed_source(self.repo))
            outcome = engine.run_managed_task(project_path=self.repo, prompt="Fixture", permission_scope=WRITE)
            self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
