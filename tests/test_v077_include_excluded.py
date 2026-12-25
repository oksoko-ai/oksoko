"""Offline regressions for approval-bound excluded deliverable files."""

import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from oksoko import git_utils
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main as cli_main
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine, PolicyViolationError
from oksoko.models import Mode, Role
from oksoko.platform import UnsafePathError, get_platform
from oksoko.work_folders import WorkFolders
from tests import test_v065_r3_panel as panel_http
from tests import test_v066_panel_ui as panel_ui


class IncludedDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        home = self.root / "home"
        home.mkdir()
        self.enterContext(patch.dict(os.environ, {"HOME": str(home), "XDG_CONFIG_HOME": str(home / "config")}))
        self.paths = resolve_paths(self.root / "state")
        self.engine = OksokoEngine(paths=self.paths, registry=AdapterRegistry([]))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git(self.repo, "init", "--template=", "-b", "main")
        self.git(self.repo, "config", "core.autocrlf", "false")
        self.git(self.repo, "config", "core.quotepath", "false")
        (self.repo / ".gitignore").write_bytes(b"*.ignored\n")
        (self.repo / "a.txt").write_bytes(b"base a\n")
        (self.repo / "b.txt").write_bytes(b"base b\n")
        self.git(self.repo, "add", ".")
        self.commit(self.repo)
        self.project = self.engine.init_project(self.repo)

    def git(self, root, *args):
        result = git_utils._run_git(list(args), root, isolated_config=True, text=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def commit(self, root):
        self.git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Fixture")

    def worker(self):
        store = self.engine.store
        session = store.create_director_session(self.project.project_id, "fixture", Mode.SOLO)
        task, _ = store.create_task(
            project_id=self.project.project_id, session_id=session.session_id, mode=Mode.SOLO, role=Role.DIRECTOR,
            director_provider="fixture", assigned_provider="fixture", description="Fixture", working_dir=str(self.repo),
        )
        task_id = task.task_id
        handle = git_utils.create_isolated_worktree(self.repo, self.paths.worktrees_dir / self.project.project_id, task_id)
        with store.transaction() as tx:
            tx.execute("UPDATE tasks SET worktree_path = ? WHERE task_id = ?", (str(handle.worktree_path), task_id))
        store.release_session(session.session_id)
        return task_id, handle

    def capture(self, task_id, handle, *, record=True):
        bundle = git_utils.capture_worktree_deliverable(handle, self.paths.delivery_location(self.project.project_id), task_id)
        if record:
            self.engine.store.append_event(
                "task.transitioned", "fixture", {"manifest_sha256": bundle.manifest_sha256},
                project_id=self.project.project_id, task_id=task_id,
            )
        return bundle

    def delivery(self, changes):
        task, handle = self.worker()
        for name, content in changes.items():
            target = handle.worktree_path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        return task, handle, self.capture(task, handle)

    def preview(self, task, *paths):
        return self.engine.read_deliverable_patch(self.repo, task, limit=8192, include_excluded=paths)

    def apply(self, task, bundle, preview=None, *paths, **acceptance):
        return self.engine.apply_deliverable(
            self.repo, task, confirm=True, expected_manifest_sha256=bundle.manifest_sha256,
            expected_include_sha256=preview["approval_sha256"] if preview else None,
            include_excluded=paths, **acceptance,
        )

    def test_include_only_uses_combined_paths_patch_and_acceptance(self):
        task, _, bundle = self.delivery({"cache.ignored": b"approved\n", "other.ignored": b"omitted\n"})
        self.assertEqual(bundle.files, ())
        preview = self.preview(task, "cache.ignored")
        self.assertIn(b"+approved", preview["head"])
        self.assertNotIn(b"other.ignored", preview["head"])
        for checks, reason in (({"expected_touched_paths": ["missing"]}, "expected_touched_paths"),
                               ({"test_verdict": False}, "test_verdict")):
            with self.subTest(checks=checks), self.assertRaisesRegex(PolicyViolationError, reason):
                self.apply(task, bundle, preview, "cache.ignored", **checks)
        result = self.apply(task, bundle, preview, "cache.ignored",
                            expected_touched_paths=["cache.ignored"], test_verdict=True)
        self.assertEqual(result["applied_files"], ["cache.ignored"])
        self.assertEqual((self.repo / "cache.ignored").read_bytes(), b"approved\n")
        self.assertFalse((self.repo / "other.ignored").exists())

    def test_include_apply_resolves_source_delivery_for_queue_and_forget(self):
        task, _, bundle = self.delivery({"cache.ignored": b"approved\n"})
        with self.engine.store.transaction() as tx:
            tx.execute("UPDATE tasks SET status = 'succeeded', deliverable_path = ? WHERE task_id = ?",
                       (str(bundle.deliverable_dir), task))
        project_id = self.project.project_id
        entry, = self.engine.store.inspect_project_queue(project_id)
        self.assertFalse(entry["delivery_applied"])
        self.assertEqual(self.engine.forget_project(project_id, confirm=True)["blockers"], ["deliverable"])

        preview = self.preview(task, "cache.ignored")
        self.assertNotEqual(preview["approval_sha256"], bundle.manifest_sha256)
        self.apply(task, bundle, preview, "cache.ignored")
        entry, = self.engine.store.inspect_project_queue(project_id)
        self.assertTrue(entry["delivery_applied"])
        forgotten = self.engine.forget_project(project_id, confirm=True)
        self.assertEqual(forgotten["status"], "forgotten")
        self.assertEqual(forgotten["discarded_deliverables"], [])

    def test_recorded_source_digest_is_required_before_staging(self):
        task, handle = self.worker()
        (handle.worktree_path / "cache.ignored").write_bytes(b"payload\n")
        bundle = self.capture(task, handle, record=False)
        with patch.object(git_utils, "_stage_restore", side_effect=AssertionError("unexpected staging")):
            with self.assertRaises(git_utils.DeliverableManifestChanged):
                self.preview(task, "cache.ignored")
            with self.assertRaisesRegex(PolicyViolationError, "manifest changed"):
                self.apply(task, bundle, {"approval_sha256": "a" * 64}, "cache.ignored")
        self.assertFalse((self.repo / "cache.ignored").exists())

    def test_final_crlf_bytes_and_mode_are_bound_before_publication(self):
        (self.repo / ".gitattributes").write_bytes(b"*.ignored text eol=crlf\n")
        self.git(self.repo, "add", ".gitattributes")
        self.commit(self.repo)
        task, handle, bundle = self.delivery({"cache.ignored": b"one\ntwo\n", "a.txt": b"new a\n"})
        preview = self.preview(task, "cache.ignored")
        final = b"one\r\ntwo\r\n"
        selected, = preview["included_files"]
        self.assertEqual(selected["sha256"], hashlib.sha256(final).hexdigest())
        self.assertEqual(selected["size_bytes"], len(final))
        source = handle.worktree_path / "cache.ignored"
        if os.name != "nt":
            source.chmod(0o755)
            with self.assertRaisesRegex(PolicyViolationError, "manifest changed"):
                self.apply(task, bundle, preview, "cache.ignored")
            source.chmod(0o644)
        source.write_bytes(b"different\n")
        with self.assertRaisesRegex(PolicyViolationError, "manifest changed"):
            self.apply(task, bundle, preview, "cache.ignored")
        source.write_bytes(b"one\ntwo\n")
        accepted = []
        stage = git_utils._stage_restore

        def stage_then_change_source(*args, **kwargs):
            plan = stage(*args, **kwargs)
            staged = plan["inclusion"]
            accepted.append(staged.manifest["files"])
            source.write_bytes(b"change after staging\n")
            return plan

        with patch.object(git_utils, "_stage_restore", side_effect=stage_then_change_source):
            self.apply(task, bundle, preview, "cache.ignored")
        self.assertEqual((self.repo / "cache.ignored").read_bytes(), final)
        self.assertEqual(accepted[0][0]["canonical_oid"], bundle.files[0]["canonical_oid"])

    def test_apply_rejects_changes_to_an_approved_staged_inode(self):
        task, _, bundle = self.delivery({"cache.ignored": b"approved\n"})
        preview = self.preview(task, "cache.ignored")
        stage = git_utils._stage_restore

        def tamper_staged_file(*args, **kwargs):
            plan = stage(*args, **kwargs)
            self.assertEqual(plan["algorithm"], "sha256")
            (args[2] / "new-0").write_bytes(b"tampered\n")
            return plan

        with patch.object(git_utils, "_stage_restore", side_effect=tamper_staged_file):
            with self.assertRaisesRegex(git_utils.GitError, "Approved staging changed"):
                self.apply(task, bundle, preview, "cache.ignored")
        self.assertFalse((self.repo / "cache.ignored").exists())

    def test_plain_apply_checks_the_staged_tree_before_recording_it(self):
        task, _, bundle = self.delivery({"added/file": b"approved\n"})
        set_mode = git_utils._restore_file_mode

        def change(path, *args):
            set_mode(path, *args)
            path.write_bytes(b"tampered\n")

        with patch.object(git_utils, "_restore_file_mode", change):
            with self.assertRaisesRegex(git_utils.GitError, "Staged checkout bytes or modes differ"):
                self.apply(task, bundle)
        self.assertFalse((self.repo / "added").exists())
        self.assertFalse(git_utils.has_pending_restore(self.repo))
        self.apply(task, bundle)
        self.assertEqual((self.repo / "added/file").read_bytes(), b"approved\n")

    def test_plain_apply_checks_the_directories_of_the_staged_tree(self):
        identity, set_mode = git_utils._restore_identity, git_utils._restore_file_mode

        def directory_at_a_deletion(path, *args, **kwargs):
            if path.name == "new-0" and not os.path.lexists(path):
                path.mkdir()
            return identity(path, *args, **kwargs)

        def extra_directory(path, *args):
            set_mode(path, *args)
            (path.parent / "extra").mkdir(exist_ok=True)

        task, _, addition = self.delivery({"added/file": b"approved\n"})
        with patch.object(git_utils, "_restore_file_mode", extra_directory):
            with self.assertRaisesRegex(git_utils.GitError, "Staged checkout bytes or modes differ"):
                self.apply(task, addition)
        self.assertFalse((self.repo / "added").exists())
        self.assertFalse(git_utils.has_pending_restore(self.repo))

        task, handle = self.worker()
        (handle.worktree_path / "b.txt").unlink()
        deletion = self.capture(task, handle)
        with patch.object(git_utils, "_restore_identity", directory_at_a_deletion):
            with self.assertRaisesRegex(git_utils.GitError, "Staged checkout bytes or modes differ"):
                self.apply(task, deletion)
        self.assertEqual((self.repo / "b.txt").read_bytes(), b"base b\n")
        self.assertFalse(git_utils.has_pending_restore(self.repo))
        self.apply(task, deletion)
        self.assertFalse(os.path.lexists(self.repo / "b.txt"))

    def test_plain_restore_accepts_legacy_modes_and_links(self):
        task, handle = self.worker()
        root = handle.worktree_path
        (root / "plain").write_bytes(b"plain\n")
        (root / "program").write_bytes(b"program\n")
        if os.name != "nt":
            (root / "link").symlink_to("program")
        bundle = self.capture(task, handle, record=False)
        manifest = json.loads(bundle.manifest_path.read_bytes())
        manifest["format_version"] = 1
        for entry in manifest["files"]:
            entry.pop("canonical_oid")
            if entry["path"] == "plain":
                entry.pop("mode")
            elif entry["path"] == "program":
                entry["mode"] = "100755"
        bundle.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        (bundle.deliverable_dir / "manifest.sha256").unlink()
        git_utils.restore_deliverable(bundle.deliverable_dir, self.repo)
        self.assertEqual((self.repo / "plain").read_bytes(), b"plain\n")
        self.assertEqual((self.repo / "program").read_bytes(), b"program\n")
        if os.name != "nt":
            self.assertTrue(os.access(self.repo / "program", os.X_OK))
            self.assertEqual(os.readlink(self.repo / "link"), "program")

    def test_plain_apply_rolls_back_before_publishing_a_changed_staged_file(self):
        task, _, bundle = self.delivery({"a.txt": b"new a\n", "b.txt": b"new b\n"})
        stage, move = git_utils._stage_restore, git_utils._restore_move

        def changed(*args, **kwargs):
            plan = stage(*args, **kwargs)
            (args[2] / "new-1").write_bytes(b"other\n")
            return plan

        with patch.object(git_utils, "_stage_restore", changed), \
                patch.object(git_utils, "_restore_move", wraps=move) as moves:
            with self.assertRaisesRegex(git_utils.GitError, "changed before publication"):
                self.apply(task, bundle)
        self.assertNotIn("new-1", [call.args[1].name for call in moves.call_args_list])
        self.assertEqual((self.repo / "a.txt").read_bytes(), b"base a\n")
        self.assertEqual((self.repo / "b.txt").read_bytes(), b"base b\n")
        self.assertFalse(git_utils.has_pending_restore(self.repo))
        self.assertEqual(self.apply(task, bundle)["applied_files"], ["a.txt", "b.txt"])

    def test_plain_apply_preserves_a_concurrent_edit_and_the_original_during_publication(self):
        task, _, bundle = self.delivery({"a.txt": b"new a\n"})
        move = git_utils._restore_move

        def edited(root, source, target, directories):
            move(root, source, target, directories)
            if source.name == "new-0":
                target.write_bytes(b"concurrent edit\n")

        with patch.object(git_utils, "_restore_move", edited):
            with self.assertRaisesRegex(git_utils.GitError, "Concurrent change"):
                self.apply(task, bundle)
        journal = git_utils._restore_state_path(self.repo) / "active"
        self.assertEqual((journal / "old-0").read_bytes(), b"base a\n")
        self.assertEqual((self.repo / "a.txt").read_bytes(), b"concurrent edit\n")
        self.assertFalse((journal / "committed").exists())

    def test_include_rejects_original_row_oid_mismatch(self):
        task, _, bundle = self.delivery({"extra.txt": b"worker\r\n", "cache.ignored": b"selected\n"})
        (self.repo / ".gitattributes").write_bytes(b"extra.txt text eol=lf\n")
        with self.assertRaisesRegex(git_utils.GitError, "Git attributes or encoding differ"):
            self.preview(task, "cache.ignored")
        self.assertFalse((self.repo / "extra.txt").exists())
        self.assertTrue(bundle.files[0]["canonical_oid"])

    def interrupt_receipt(self, task, bundle, preview=None, *paths):
        append = self.engine.store.append_event

        def interrupt(event_type, *args, **kwargs):
            append(event_type, *args, **kwargs)
            if event_type == "deliverable.applied":
                raise sqlite3.OperationalError("interrupted receipt")

        with patch.object(self.engine.store, "append_event", side_effect=interrupt):
            with self.assertRaisesRegex(sqlite3.OperationalError, "interrupted receipt"):
                self.apply(task, bundle, preview, *paths)
        journal = git_utils._restore_state_path(self.repo) / "active"
        self.assertTrue((journal / "committed").exists())
        return journal

    def receipt(self, task):
        event, = self.engine.store.list_events(project_id=self.project.project_id,
                                               task_id=task, event_type="deliverable.applied")
        return event["payload"]

    def test_plain_apply_recovers_interrupted_include(self):
        included, _, bundle = self.delivery({"cache.ignored": b"approved\n"})
        plain, _, plain_bundle = self.delivery({"b.txt": b"new b\n"})
        preview = self.preview(included, "cache.ignored")
        journal = self.interrupt_receipt(included, bundle, preview, "cache.ignored")
        self.apply(plain, plain_bundle)
        self.assertFalse(journal.exists())
        receipt = self.receipt(included)
        self.assertEqual(receipt["manifest_sha256"], preview["approval_sha256"])
        self.assertEqual(receipt["approval_sha256"], preview["approval_sha256"])
        self.assertEqual(receipt["source_manifest_sha256"], bundle.manifest_sha256)
        self.assertEqual(receipt["include_paths"], ["cache.ignored"])
        self.assertEqual(receipt["applied_files"], ["cache.ignored"])
        self.assertEqual(self.receipt(plain)["manifest_sha256"], plain_bundle.manifest_sha256)

    def test_include_apply_recovers_interrupted_plain(self):
        plain, _, bundle = self.delivery({"a.txt": b"new a\n"})
        included, _, included_bundle = self.delivery({"cache.ignored": b"approved\n"})
        preview = self.preview(included, "cache.ignored")
        journal = self.interrupt_receipt(plain, bundle)
        self.apply(included, included_bundle, preview, "cache.ignored")
        self.assertFalse(journal.exists())
        receipt = self.receipt(plain)
        self.assertRegex(receipt.pop("restore_id"), r"^[0-9a-f]{32}$")
        self.assertEqual(receipt, {"task_id": plain, "manifest_sha256": bundle.manifest_sha256,
                                   "applied_files": ["a.txt"]})
        self.assertEqual(self.receipt(included)["approval_sha256"], preview["approval_sha256"])

    def test_recovery_verifies_existing_receipt_after_retirement_interruption(self):
        plain, _, bundle = self.delivery({"a.txt": b"new a\n"})
        included, _, included_bundle = self.delivery({"cache.ignored": b"approved\n"})
        preview = self.preview(included, "cache.ignored")
        with patch.object(git_utils, "_retire_restore", side_effect=OSError("retirement interrupted")):
            with self.assertRaisesRegex(OSError, "retirement interrupted"):
                self.apply(included, included_bundle, preview, "cache.ignored")
        journal = git_utils._restore_state_path(self.repo) / "active"
        self.assertTrue((journal / "committed").exists())
        before = self.receipt(included)
        self.apply(plain, bundle)
        self.assertFalse(journal.exists())
        self.assertEqual(self.receipt(included), before)

    @unittest.skipIf(os.name == "nt", "requires POSIX symlinks")
    def test_selected_symlink_uses_safe_project_target(self):
        task, handle = self.worker()
        root = handle.worktree_path
        (root / "link.ignored").symlink_to("a.txt")
        bundle = self.capture(task, handle)
        for target in ("../outside.txt", "auth.json"):
            (root / "link.ignored").unlink()
            (root / "link.ignored").symlink_to(target)
            with self.subTest(target=target), self.assertRaisesRegex(git_utils.GitError, "symlink"):
                self.preview(task, "link.ignored")
        (root / "link.ignored").unlink()
        (root / "link.ignored").symlink_to("a.txt")
        preview = self.preview(task, "link.ignored")
        self.assertEqual(preview["included_files"][0]["mode"], "120000")
        self.apply(task, bundle, preview, "link.ignored")
        self.assertEqual(os.readlink(self.repo / "link.ignored"), "a.txt")

    def test_invalid_journal_metadata_keeps_committed_journal(self):
        included, _, bundle = self.delivery({"cache.ignored": b"approved\n"})
        plain, _, plain_bundle = self.delivery({"b.txt": b"new b\n"})
        preview = self.preview(included, "cache.ignored")
        journal = self.interrupt_receipt(included, bundle, preview, "cache.ignored")
        plan = journal / "plan.json"
        data = json.loads(plan.read_bytes())
        data["application"]["metadata"]["include_paths"] = ["different.ignored"]
        plan.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(git_utils.GitError, "Invalid included restore receipt"):
            self.apply(plain, plain_bundle)
        self.assertTrue((journal / "committed").exists())
        self.assertEqual((self.repo / "b.txt").read_bytes(), b"base b\n")

    def test_opaque_aliases_in_both_checkouts_head_index_and_filesystem(self):
        names = ["dst-head.ignored", "dst-index.ignored", "dst-fs.ignored",
                 "worker-head.ignored", "worker-index.ignored", "worker-fs.ignored"]
        payloads = {name: ("Opaque fixture " + name + "\n").encode() for name in names}
        task, handle, _ = self.delivery(payloads)
        for prefix, root in (("dst", self.repo), ("worker", handle.worktree_path)):
            for layer, path in (("head", "auth.json"), ("index", "oauth_creds.json"), ("fs", "token.json")):
                target = root / path
                target.write_bytes(payloads[f"{prefix}-{layer}.ignored"])
                if layer != "fs":
                    self.git(root, "add", "--", path)
                if layer == "head":
                    self.commit(root)
                    self.git(root, "rm", "-q", "--", path)
                elif layer == "index":
                    target.unlink()
        details = self.engine.inspect_deliverable(self.repo, task)
        self.assertEqual({row["path"] for row in details["excluded_files"] if not row["includable"]}, set(names))
        for name in names:
            with self.subTest(name=name), self.assertRaisesRegex(git_utils.GitError, "sensitive-file policy"):
                self.preview(task, name)
        public = handle.worktree_path / "public.txt"
        public.write_bytes(payloads["worker-head.ignored"])
        second = git_utils.capture_worktree_deliverable(handle, self.root / "second", "second")
        self.assertIn("public.txt", second.skipped_sensitive_files)

    def test_shared_path_rules_and_base_only_opaque_alias(self):
        base = self.repo / "auth.json"
        base.write_bytes(b"Opaque bytes from the old base\n")
        self.git(self.repo, "add", "auth.json")
        self.commit(self.repo)
        task, handle = self.worker()
        retained = handle.worktree_path
        (retained / "old.ignored").write_bytes(base.read_bytes())
        (retained / "auth.json").unlink()
        self.git(retained, "add", "-u")
        self.commit(retained)
        base.unlink()
        self.git(self.repo, "add", "-u")
        self.commit(self.repo)
        self.capture(task, handle)
        with self.assertRaisesRegex(git_utils.GitError, "sensitive-file policy"):
            self.preview(task, "old.ignored")
        folders = WorkFolders([], ())
        with patch.dict(os.environ, {"GOOGLE_APPLICATION_CREDENTIALS": str(self.root / "custom.json")}):
            for path in ("nested/auth.json", "oauth_creds.json", "visible/opencode/config.json",
                         ".config/codex/config.toml", "elsewhere/custom.json"):
                with self.subTest(path=path):
                    self.assertTrue(git_utils.sensitive_deliverable_path(path))
                    self.assertFalse(folders._allowed(path))
                    with self.assertRaisesRegex(git_utils.GitError, "protected paths"):
                        git_utils._verify_link_target("shortcut", path, lambda _: None, [], Path("."))

    def test_pem_secret_hardlink_and_redirected_ancestor_are_ineligible(self):
        task, handle, _ = self.delivery(dict.fromkeys(
            ("secret.ignored", "pem.ignored", "hard.ignored", "redirect/nested.ignored"), b"safe\n",
        ))
        root = handle.worktree_path
        (root / "secret.ignored").write_bytes(b"password = fixture-value\n")
        (root / "pem.ignored").write_bytes(b"-----BEGIN PRIVATE KEY-----\nZmFrZQ==\n-----END PRIVATE KEY-----\n")
        (root / "hard.ignored").unlink()
        os.link(root / "a.txt", root / "hard.ignored")
        for path in ("secret.ignored", "pem.ignored", "hard.ignored"):
            with self.subTest(path=path), self.assertRaises(git_utils.GitError):
                self.preview(task, path)
        if os.name != "nt":
            (root / "redirect").rename(root / "old-directory")
            (root / "redirect").symlink_to(self.root, target_is_directory=True)
            with self.assertRaises((OSError, git_utils.GitError)):
                self.preview(task, "redirect/nested.ignored")

    def test_panel_selected_unicode_paths_use_server_approval(self):
        first, second = "file-\ue000.ignored", "file-\U00010000.ignored"
        task, _, bundle = self.delivery({first: b"one\n", second: b"two\n"})
        harness = SimpleNamespace()
        panel_http.PanelHandlerTests.setUp(harness)
        harness.server.jobs.engine = self.engine
        request = lambda *args: panel_http.PanelHandlerTests.request(harness, *args)[:2]
        endpoint = f"/api/projects/{self.project.project_id}/deliverables"
        status, listing = request("GET", endpoint)
        self.assertEqual(status, 200)
        item, = listing["deliverables"]
        self.assertEqual(item["excluded_count"], 2)
        endpoint += "/" + task
        status, detail = request("GET", endpoint)
        self.assertEqual(status, 200)
        self.assertEqual([row["path"] for row in detail["excluded_files"]], [first, second])
        selection = {"manifest_sha256": bundle.manifest_sha256, "include_excluded": [second, first]}
        self.assertEqual(request("POST", endpoint + "/preview", selection)[0], 405)
        self.assertEqual(request("GET", endpoint + "/include-preview")[0], 405)
        status, preview = request("POST", endpoint + "/include-preview", selection)
        self.assertEqual(status, 200, preview)
        self.assertEqual(preview["approval_sha256"], self.preview(task, first, second)["approval_sha256"])
        apply = {**selection, "confirm": True, "approval_sha256": preview["approval_sha256"]}
        self.assertEqual(request("POST", endpoint + "/apply", {**apply, "include_excluded": [first]})[0], 409)
        self.assertEqual(request("POST", endpoint + "/apply", apply)[0], 200)
        self.assertEqual((self.repo / first).read_bytes(), b"one\n")
        self.assertEqual((self.repo / second).read_bytes(), b"two\n")

    def test_cli_preview_then_apply(self):
        task, _, bundle = self.delivery({"cache.ignored": b"approved\n"})
        args = ["--project", str(self.repo), "deliverables"]

        def invoke(action, *options):
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli_main(
                    [*args, action, task, "--include-excluded", "cache.ignored", "--json", *options],
                    engine=self.engine,
                ), 0)
            return json.loads(output.getvalue())

        preview = invoke("preview")
        result = invoke("apply", "--confirm", "--expect-manifest-sha256", bundle.manifest_sha256,
                        "--expect-include-sha256", preview["approval_sha256"])
        self.assertEqual(result["applied_files"], ["cache.ignored"])


class WindowsSafeReaderTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.root / "entry.txt"
        self.path.write_bytes(b"fixture")

    def test_windows_path_and_handle_metadata_are_stable_independently(self):
        info = self.path.lstat()
        fields = {key: getattr(info, key) for key in (
            "st_dev", "st_ino", "st_mode", "st_nlink", "st_size", "st_mtime_ns", "st_ctime_ns",
        )}
        fields["st_birthtime_ns"] = getattr(info, "st_birthtime_ns", None)
        fields["st_ctime_ns"] += 1
        fields["st_mode"] |= 0o111
        before = SimpleNamespace(**fields)

        def read(after):
            fd = os.open(self.path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
            return git_utils._read_regular_entry(fd, lambda: after, before, 100, windows=True)

        self.assertEqual(read(before), b"fixture")
        fields["st_ctime_ns"] += 1
        with self.assertRaisesRegex(git_utils.GitError, "changed during reading"):
            read(SimpleNamespace(**fields))

    def test_windows_reader_pins_before_open_and_rejects_redirects(self):
        pinned = []

        @contextmanager
        def pin(path, *, private):
            self.assertEqual(path, self.root)
            self.assertFalse(private)
            pinned.append(path)
            try:
                yield
            finally:
                pinned.pop()

        def verify_open(path, flags, *, private):
            self.assertEqual(pinned, [self.root])
            self.assertFalse(private)
            return os.open(path, flags | getattr(os, "O_BINARY", 0))

        platform = SimpleNamespace(os_family="windows", pin_directory=pin, lstat=Path.lstat,
                                   open_nofollow=verify_open)
        with patch.object(git_utils, "get_platform", return_value=platform):
            self.assertEqual(git_utils._read_delivery_entry(self.root, self.path.name)[1], b"fixture")
            with self.assertRaises(git_utils.GitError):
                git_utils._read_delivery_entry(self.root, self.path.name, limit=3)
            with patch.object(platform, "pin_directory", side_effect=UnsafePathError("reparse point")), \
                    patch.object(platform, "open_nofollow", side_effect=AssertionError("must not open")):
                with self.assertRaisesRegex(git_utils.GitError, "Unsafe delivery entry"):
                    git_utils._read_delivery_entry(self.root, self.path.name)
            replacement = self.root / "replacement"
            replacement.write_bytes(b"fixture")
            with patch.object(platform, "open_nofollow", side_effect=lambda *_args, **_kwargs: os.open(
                replacement, os.O_RDONLY | getattr(os, "O_BINARY", 0),
            )):
                with self.assertRaisesRegex(git_utils.GitError, "changed delivery file"):
                    git_utils._read_delivery_entry(self.root, self.path.name)
            os.link(self.path, self.root / "hardlink.txt")
            with self.assertRaisesRegex(git_utils.GitError, "Unsafe Windows delivery file"):
                git_utils._read_delivery_entry(self.root, self.path.name)

    @unittest.skipUnless(os.name == "nt", "requires native Windows handles")
    def test_native_windows_regular_file_and_junction(self):
        self.assertEqual(get_platform().os_family, "windows")
        self.assertEqual(git_utils._read_delivery_entry(self.root, self.path.name)[1], b"fixture")
        junction = self.root / "junction"
        peer = self.root / "peer"
        peer.mkdir()
        (peer / self.path.name).write_bytes(b"redirected")
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(peer)],
                       check=True, capture_output=True)
        with self.assertRaises(git_utils.GitError):
            git_utils._read_delivery_entry(self.root, "junction/entry.txt")


@unittest.skipUnless(shutil.which("node"), "Node.js is required to execute the panel modules")
class IncludedDeliveryBrowserTests(unittest.TestCase):
    def test_list_placeholder_fetches_detail_and_submits_server_approval(self):
        module_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copytree(panel_ui.STATIC / "js", module_dir / "js")
        (module_dir / "package.json").write_text('{"type":"module"}', encoding="utf-8")
        self.module_dir = module_dir
        panel_ui.PanelUiTests.browser(self, r"""
const {mountProjects} = await import("./js/views/projects.js");
const project = {id: "p", name: "Fixture", providers: [], writable: true};
const paths = ["file-\ue000.ignored", "file-\u{10000}.ignored"];
const endpoint = "/api/projects/p/deliverables/worker";
const delivery = {task_id: "worker", title: "Fixture changes", verified: true, file_count: 0, files: [],
  manifest_sha256: "source", excluded_count: 2, excluded_files: [], diff_summary: {added: 0, modified: 0, deleted: 0}};
const locations = [];
const selection = {manifest_sha256: "source", include_excluded: paths};
const preview = {manifest_sha256: "source", lines: [], proof: {claims: []}, unrelated_changed_files: []};
globalThis.fetch = async (path, options) => {
  if (path === "/api/projects") return json({projects: [project]});
  if (path === "/api/projects/p") return json({writable: true, settings: {}, jobs: []});
  if (path === "/api/projects/p/deliverables") return json({deliverables: [delivery]});
  if (path === endpoint) {
    locations.push("detail");
    return json({...delivery, excluded_count: 3, excluded_paths: ["custom/output"],
      excluded_files: paths.map(path => ({path, includable: true, reason: "safe_to_include"}))});
  }
  if (path === endpoint + "/preview" && options.method === "GET") return json(preview);
  if (path === endpoint + "/include-preview") {
    locations.push("selection");
    assert.deepEqual(JSON.parse(options.body), selection);
    return json({...preview, approval_sha256: "server-generated",
      file_count: 2, included_files: paths.map(path => ({path}))});
  }
  if (path === endpoint + "/apply") {
    locations.push("apply");
    assert.deepEqual(JSON.parse(options.body), {...selection, confirm: true, approval_sha256: "server-generated"});
    return json({});
  }
  assert.fail(path);
};
const view = mountProjects(context);
await view.refresh();
click(stage, t("deliverables") + "1");
await flush();
click(stage, t("preview"));
await flush();
assert.deepEqual(locations, ["detail"]);
assert.match(dialogs.textContent, /custom\/output/);
const checkboxes = dialogs.querySelectorAll("input");
assert.equal(checkboxes.length, 2);
for (const checkbox of checkboxes) {
  checkbox.checked = true;
  checkbox.fire("change");
}
click(dialogs.lastElementChild, t("deliveryReviewSelection"));
await flush();
assert.deepEqual(locations, ["detail", "selection"]);
click(dialogs.lastElementChild, t("apply"));
await flush();
assert.deepEqual(locations, ["detail", "selection", "apply"]);
""")
