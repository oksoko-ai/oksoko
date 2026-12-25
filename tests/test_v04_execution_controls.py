"""Offline coverage for delivery verification, Smart Context and failure memory."""

import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import resolve_paths
from oksoko.context_bundle import ContextSource, FailureMemoryStore, build_context_bundle
from oksoko.core import OksokoEngine, PolicyViolationError, SubtaskSpec
from oksoko.git_utils import capture_worktree_deliverable, create_isolated_worktree
from oksoko.models import PermissionScope, TaskStatus
from oksoko.security import SecurityError
from oksoko.verification import verify_deliverable


class SmartContextTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.project = Path(temp).resolve(strict=True) / "project"
        self.project.mkdir()

    def test_bundle_caps_serialized_bytes_and_redacts_before_truncating(self):
        token = "ghp_" + "X" * 28
        source = self.project / "notes.txt"
        source.write_text(f"api_key={token}\n" + 'ü"\\\n' * 200, encoding="utf-8")
        bundle = build_context_bundle(self.project, ["notes.txt"], max_bytes=401)
        entry, = bundle
        serialized = json.dumps(bundle, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.assertLessEqual(len(serialized), 401)
        self.assertGreater(len(serialized), 390)
        self.assertEqual((entry["source_kind"], entry["source_ref"]), ("file", "notes.txt"))
        self.assertTrue(entry["truncated"])
        content = entry["content"].encode("utf-8")
        self.assertEqual(entry["byte_length"], len(content))
        self.assertEqual(entry["sha256"], hashlib.sha256(content).hexdigest())
        self.assertIn(b"api_key=[REDACTED_GH_TOKEN]", content)
        self.assertNotIn(token.encode(), serialized)

        # Very small budgets cannot fit provenance.
        self.assertEqual(build_context_bundle(self.project, [source], max_bytes=2), [])

    def test_context_filters_protected_content_and_keeps_inline_provenance(self):
        (self.project / ".env").write_text("UNCLASSIFIED=opaque-fixture-string\n", encoding="utf-8")
        (self.project / "alias").symlink_to(".env")
        (self.project / "huge.txt").write_bytes(b"x" * (1024 * 1024 + 1))
        token = "ghp_" + "X" * 28
        bundle = build_context_bundle(self.project, [
            "alias", "huge.txt", ContextSource("failure", token, "Retry was blocked"),
        ])
        for entry in bundle[:2]:
            self.assertEqual(entry["content"], "")
            self.assertTrue(entry["truncated"])
        self.assertEqual(bundle[2]["source_kind"], "failure")
        self.assertEqual(bundle[2]["source_ref"], "[REDACTED_GH_TOKEN]")
        self.assertEqual(bundle[2]["content"], "Retry was blocked")
        self.assertFalse(bundle[2]["truncated"])

    def test_rejects_traversal_absolute_paths_and_symlink_escapes(self):
        outside = self.project.parent / "outside.txt"
        outside.write_text("outside", encoding="utf-8")
        (self.project / "escape").symlink_to(outside)
        (self.project / "escape-dir").symlink_to(outside.parent, target_is_directory=True)
        (self.project / "nested").mkdir()
        (self.project / "inside.txt").write_text("inside", encoding="utf-8")
        (self.project / "inside-link").symlink_to("inside.txt")
        for path in ("../outside.txt", outside, "escape", "escape-dir/outside.txt", "nested/../inside.txt"):
            with self.subTest(path=path), self.assertRaises(SecurityError):
                build_context_bundle(self.project, [path])
        entry, = build_context_bundle(self.project, ["inside-link"])
        self.assertEqual((entry["source_ref"], entry["content"]), ("inside-link", "inside"))


class FailureMemoryTests(unittest.TestCase):
    def test_persists_redacted_deduplicated_and_scoped_signatures(self):
        data_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = FailureMemoryStore(data_dir)
        self.assertEqual(store.list_failures("alpha"), [])
        self.assertFalse(store.path.exists())
        secret = "ghp_" + "X" * 28
        other_secret = "ghp_" + "Y" * 28
        first = store.record_failure(
            "alpha", "process_error", f"Authentication failed for {secret}",
            f"token={secret}", signature=f"authentication failed for {secret}",
        )
        restarted = FailureMemoryStore(data_dir)
        second = restarted.record_failure(
            "alpha", "process_error", f"Authentication failed for {other_secret}",
            "Refresh the configured credentials", signature=f"authentication failed for {other_secret}",
        )
        self.assertEqual(first["signature_hash"], second["signature_hash"])
        self.assertEqual(first["occurrences"], 1)
        self.assertEqual(second["occurrences"], 2)
        self.assertIn("[REDACTED_GH_TOKEN]", first["resolution_hint"])
        self.assertIn("[REDACTED_GH_TOKEN]", first["summary"])
        restarted.record_failure("beta", "process_error", "Private beta summary",
                                 signature=f"authentication failed for {secret}")
        third = restarted.record_failure("alpha", "timeout", "Timed out")
        self.assertEqual(stat.S_IMODE(store.path.stat().st_mode), 0o600)
        self.assertNotIn(secret.encode(), store.path.read_bytes())
        self.assertNotIn(other_secret.encode(), store.path.read_bytes())

        reader = FailureMemoryStore(data_dir, read_only=True)
        self.assertCountEqual(reader.list_failures("alpha"), [second, third])
        self.assertEqual(len(reader.list_failures("alpha", limit=1)), 1)
        beta, = reader.list_failures("beta")
        self.assertEqual(beta["signature_hash"], second["signature_hash"])
        self.assertEqual(beta["occurrences"], 1)
        self.assertEqual(beta["summary"], "Private beta summary")
        self.assertEqual(reader.list_failures("unknown"), [])
        self.assertEqual(reader.list_failures("alpha", limit=0), [])
        with self.assertRaises(SecurityError):
            reader.record_failure("alpha", "timeout", "A disallowed write")

    def test_rejects_unsafe_storage(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = FailureMemoryStore(root / "data")
        store.path.parent.mkdir()
        outside = root / "other.db"
        outside.touch(mode=0o600)
        store.path.symlink_to(outside)
        with self.assertRaises(SecurityError):
            store.record_failure("alpha", "process_error", "fixture")
        self.assertEqual(outside.stat().st_size, 0)


class DeliverableVerificationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project = self.root / "project"
        self.project.mkdir()
        self.paths = resolve_paths(self.root / "home")
        self.enterContext(patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "", "OKSOKO_HOME": str(self.root / "home")}))
        for args in (
            ("init", "-b", "main"),
            ("-c", "user.name=Test", "-c", "user.email=test@oksoko.local",
             "commit", "--allow-empty", "-m", "Initial"),
        ):
            subprocess.run(["git", *args], cwd=self.project, capture_output=True, check=True)
        director = FakeAdapter("director")
        writer = FakeAdapter("writer", script=[FakeScriptStep(write_file=("output.txt", "fixture"))])
        self.engine = OksokoEngine(paths=self.paths, registry=AdapterRegistry([director, writer]))
        self.record = self.engine.init_project(self.project, allowed_providers=["director", "writer"])

    def captured_delivery(self):
        result = self.engine.run_managed_task(
            project_path=self.project, prompt="TEAM: Write output.txt", director_provider="director",
            permission_scope=PermissionScope.WORKSPACE_WRITE,
            subtasks=[
                SubtaskSpec("Write output.txt", provider="writer", permission_scope=PermissionScope.WORKSPACE_WRITE),
            ],
        )
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        worker, = result.worker_results
        task_id = worker["task_id"]
        delivery = Path(worker["deliverable_path"])
        digest = hashlib.sha256((delivery / "manifest.json").read_bytes()).hexdigest()
        return task_id, delivery, digest

    def test_verifies_captured_delivery_and_gates_application(self):
        task_id, delivery, digest = self.captured_delivery()
        report = verify_deliverable(
            delivery, expected_manifest_sha256=digest, expected_touched_paths=["output.txt"], test_verdict=True,
        )
        self.assertTrue(report.passed, report.checks)
        self.assertEqual(report.manifest_sha256, digest)
        self.assertTrue(report.checked_at)
        automatic = self.engine.verify_deliverable(self.project, task_id)
        self.assertTrue(automatic.passed, automatic.checks)
        self.assertEqual(automatic.manifest_sha256, digest)
        self.assertFalse((self.project / "output.txt").exists())

        for criteria in ({"expected_touched_paths": ["missing.txt"]}, {"test_verdict": False}):
            with self.subTest(criteria=criteria):
                with self.assertRaisesRegex(PolicyViolationError, "acceptance checks failed"):
                    self.engine.apply_deliverable(
                        self.project, task_id, confirm=True, expected_manifest_sha256=digest, **criteria,
                    )
                self.assertFalse((self.project / "output.txt").exists())
        applied = self.engine.apply_deliverable(
            self.project, task_id, confirm=True, expected_manifest_sha256=digest, test_verdict=True,
        )
        self.assertEqual(applied["applied_files"], ["output.txt"])
        self.assertEqual((self.project / "output.txt").read_text(), "fixture")
        checkout = Path(self.engine.store.get_task(task_id).worktree_path)
        self.assertEqual((checkout / "output.txt").read_text(), "fixture")

    def test_fails_closed_on_tampering_even_with_rewritten_checksum(self):
        task_id, delivery, digest = self.captured_delivery()
        self.assertFalse(verify_deliverable(delivery, expected_manifest_sha256="0" * 64).passed)
        diff = delivery / "changes.patch"
        patch_bytes = diff.read_bytes()
        diff.write_bytes(patch_bytes + b"\n")
        self.assertFalse(verify_deliverable(delivery, expected_manifest_sha256=digest).passed)
        diff.write_bytes(patch_bytes)
        manifest = delivery / "manifest.json"
        raw = manifest.read_bytes()
        manifest.write_bytes(raw + b"\n")
        report = verify_deliverable(delivery, expected_manifest_sha256=digest)
        self.assertEqual(report.checks, {"manifest_integrity": False})
        rewritten = hashlib.sha256(manifest.read_bytes()).hexdigest()
        (delivery / "manifest.sha256").write_text(rewritten, encoding="ascii")
        report = verify_deliverable(delivery, expected_manifest_sha256=digest)
        self.assertFalse(report.passed)
        self.assertFalse(report.checks["manifest_digest"])
        self.assertEqual(report.manifest_sha256, rewritten)
        self.assertFalse(self.engine.verify_deliverable(self.project, task_id, expected_manifest_sha256=rewritten).passed)
        with self.assertRaisesRegex(PolicyViolationError, "Deliverable manifest changed"):
            self.engine.apply_deliverable(self.project, task_id, confirm=True, expected_manifest_sha256=rewritten)
        self.assertFalse((self.project / "output.txt").exists())

    def test_checks_run_in_their_own_copy_of_the_delivery_and_keep_it(self):
        handle = create_isolated_worktree(self.project, self.paths.worktrees_dir, "candidate")
        (handle.worktree_path / "output.txt").write_text("delivered")
        bundle = capture_worktree_deliverable(handle, self.paths.delivery_location(self.record.project_id), "candidate")
        task = SimpleNamespace(task_id="candidate", timeout_seconds=30)
        command = ("from pathlib import Path; p = Path('output.txt'); "
                   "assert p.read_text() == 'delivered'; p.write_text('check output')")
        for name in ("candidate-checks", "candidate-checks-2"):
            report = self.engine._check_comparison_acceptance(
                self.record, task, bundle, bundle.manifest_sha256,
                [{"id": "check", "argv": [sys.executable, "-c", command]}],
            )
            self.assertTrue(report.passed)
            path = self.paths.worktrees_dir / self.record.project_id / name
            self.assertEqual((path / "output.txt").read_text(), "check output")
        self.assertEqual((handle.worktree_path / "output.txt").read_text(), "delivered")

    def test_empty_changes_fail_acceptance(self):
        task_id = "empty"
        handle = create_isolated_worktree(self.project, self.paths.worktrees_dir, task_id)
        delivery = capture_worktree_deliverable(
            handle, self.paths.delivery_location(self.record.project_id), task_id,
        )
        report = verify_deliverable(
            delivery.deliverable_dir, expected_manifest_sha256=delivery.manifest_sha256,
        )
        self.assertFalse(report.passed)
        self.assertFalse(report.checks["non_empty_diff"])

    def test_inspection_hooks_use_registered_project_and_control_context(self):
        other = self.root / "other-project"
        other.mkdir()
        other_record = self.engine.init_project(other, allowed_providers=["director"])
        store = FailureMemoryStore(self.paths.data_dir)
        store.record_failure(other_record.project_id, "timeout", "Other project")
        expected = store.record_failure(self.record.project_id, "timeout", "This project")
        reader = OksokoEngine(paths=self.paths, registry=AdapterRegistry([]), read_only=True)
        self.assertEqual(reader.list_failure_memory(self.project), [expected])
        with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "worker"}):
            with self.assertRaises(PolicyViolationError):
                reader.list_failure_memory(self.project)
            with self.assertRaises(PolicyViolationError):
                reader.verify_deliverable(self.project, "missing")
