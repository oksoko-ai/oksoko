"""Regression coverage for the v0.8.12 debt cleanup."""

import io
import json
import os
import shutil
import signal
import stat
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
import zipfile
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from oksoko import (
    auth_flow, council_sources, git_utils, media_pipeline, telegram_bot, telegram_pairing, update_install, web, web_ui,
)
from oksoko.adapters.context import _verify_oksoko_mcp_entry
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine
from oksoko.mcp_server import render_integration_dry_run
from oksoko.store import StateStore, make_project_id
from oksoko.telegram_pairing import TelegramPairingManager
from oksoko.web import PanelServer
from oksoko.work_folders import WorkFolders


class RestoreFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        result = git_utils._run_git(["init", "--template="], self.repo, isolated_config=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.state = git_utils._restore_state_path(self.repo)
        git_utils._mkdir_private(self.state)
        self.journal = self.state / "active"
        git_utils._mkdir_private(self.journal)


class RestoreDebtTests(RestoreFixture):
    def plan(self, *names):
        entries = []
        for number, name in enumerate(names):
            target = self.repo / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"delivered")
            backup = self.journal / f"old-{number}"
            backup.write_bytes(b"original")
            info = target.lstat()
            entries.append({
                "path": name, "before": git_utils._restore_identity(backup, "sha1"),
                "after": git_utils._restore_identity(target, "sha1"),
                "new_inode": [info.st_dev, info.st_ino],
            })
        plan = {"algorithm": "sha1", "entries": entries}
        (self.journal / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        return plan

    @unittest.skipUnless(hasattr(signal, "SIGKILL"), "requires SIGKILL")
    def test_rollback_can_resume_after_each_move_boundary(self):
        script = """
import os
from pathlib import Path
import signal
import sys
from oksoko import git_utils

root, journal = (Path(value) for value in sys.argv[1:3])
boundary = int(sys.argv[3])
change = sys.argv[4]
move = git_utils._restore_move
calls = 0

def stop():
    os.kill(os.getpid(), signal.SIGKILL)

def moving(root, source, target, directories):
    global calls
    if 2 * calls == boundary:
        stop()
    if calls == 0:
        if change == "bytes":
            source.write_bytes(b"editor")
        if change == "inode":
            replacement = journal / "replacement"
            replacement.write_bytes(source.read_bytes())
            replacement.replace(source)
    move(root, source, target, directories)
    if 2 * calls + 1 == boundary:
        stop()
    calls += 1

git_utils._restore_move = moving
plan, _ = git_utils._read_restore_plan(journal)
git_utils._rollback_restore(root, journal, plan)
"""
        cases = [(i, "") for i in range(4)] + [(1, "bytes"), (1, "inode"), (1, "occupied")]
        for boundary, change in cases:
            with self.subTest(boundary=boundary, change=change):
                self.plan("file")
                target = self.repo / "file"
                original_inode = target.stat().st_ino
                result = subprocess.run(
                    [sys.executable, "-B", "-c", script, str(self.repo), str(self.journal),
                     str(boundary), "bytes" if change == "occupied" else change],
                    capture_output=True, check=False,
                )
                self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr)
                try:
                    if change:
                        if change == "occupied":
                            target.write_bytes(b"another editor")
                        with self.assertRaisesRegex(git_utils.GitError, "Concurrent change"):
                            git_utils._recover_restore(self.repo, self.state, None, {})
                        self.assertEqual((self.journal / "old-0").read_bytes(), b"original")
                        if change == "occupied":
                            self.assertEqual(target.read_bytes(), b"another editor")
                            self.assertEqual((self.journal / "new-0").read_bytes(), b"editor")
                        elif change == "bytes":
                            self.assertEqual(target.read_bytes(), b"editor")
                        else:
                            self.assertEqual(target.read_bytes(), b"delivered")
                            self.assertNotEqual(target.stat().st_ino, original_inode)
                    else:
                        git_utils._recover_restore(self.repo, self.state, None, {})
                        self.assertEqual(target.read_bytes(), b"original")
                        self.assertFalse(self.journal.exists())
                finally:
                    if self.journal.exists():
                        git_utils._rmtree_readonly(self.journal)
                    self.journal.mkdir(mode=0o700)

    def test_legacy_scope_is_checked_before_any_rollback_move(self):
        self.plan("elsewhere/file", "app/file")
        with self.assertRaisesRegex(git_utils.GitError, r"active.*registered project"):
            git_utils.restore_deliverable(self.root / "unused", self.repo, project_rel_path=Path("app"))
        for name in ("elsewhere/file", "app/file"):
            self.assertEqual((self.repo / name).read_bytes(), b"delivered")
        self.assertTrue((self.journal / "old-0").exists())
        self.assertTrue((self.journal / "old-1").exists())

    def test_legacy_journal_inside_project_recovers(self):
        self.plan("app/file")
        with self.assertRaisesRegex(git_utils.GitError, "Deliverable manifest is missing"):
            git_utils.restore_deliverable(self.root / "unused", self.repo, project_rel_path=Path("app"))
        self.assertEqual((self.repo / "app/file").read_bytes(), b"original")
        self.assertFalse(self.journal.exists())

    @unittest.skipIf(os.name == "nt", "requires directory symlinks")
    def test_legacy_scope_preflights_symlink_ancestors_before_moving_any_file(self):
        self.plan("app/alias/file", "app/valid")
        alias = self.repo / "app/alias"
        outside = self.repo / "outside"
        alias.rename(outside)
        alias.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(git_utils.GitError, r"active.*registered project"):
            git_utils.restore_deliverable(self.root / "unused", self.repo, project_rel_path=Path("app"))
        self.assertEqual((outside / "file").read_bytes(), b"delivered")
        self.assertEqual((self.repo / "app/valid").read_bytes(), b"delivered")
        self.assertTrue((self.journal / "old-0").exists())
        self.assertTrue((self.journal / "old-1").exists())

    def test_interrupted_marker_write_never_exposes_a_marker(self):
        marker = self.repo / git_utils._RESTORE_STATE
        with patch.object(os, "fsync", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                with git_utils._linked_restore_guard(marker, self.state):
                    self.fail("Marker should not have been published")
        self.assertFalse(marker.exists())
        with git_utils._linked_restore_guard(marker, self.state):
            self.assertTrue(git_utils._is_restore_downgrade_marker(marker))
        marker.write_bytes(b"unknown")
        with self.assertRaises(git_utils.GitError):
            with git_utils._linked_restore_guard(marker, self.state):
                self.fail("An unknown marker should block restore")
        self.assertEqual(marker.read_bytes(), b"unknown")

    def test_marker_publication_never_replaces_an_existing_file(self):
        marker = self.repo / git_utils._RESTORE_STATE
        module, name = (git_utils, "_publish_move") if os.name == "nt" else (os, "link")
        publish = getattr(module, name)

        def create_competitor(temporary, destination, **kwargs):
            destination.write_bytes(b"another writer")
            publish(temporary, destination, **kwargs)

        with patch.object(module, name, side_effect=create_competitor):
            with self.assertRaisesRegex(git_utils.GitError, "Cannot verify"):
                with git_utils._linked_restore_guard(marker, self.state):
                    self.fail("Unknown marker should block restore")
        self.assertEqual(marker.read_bytes(), b"another writer")

    def test_retired_backup_can_be_removed_with_ledger_clearance(self):
        restore_id = "a" * 32
        retired = self.state / f"retired-{restore_id}"
        self.journal.rename(retired)
        with self.assertRaisesRegex(git_utils.GitError, "pending restore"):
            git_utils.restore_backups(self.repo, remove=[retired.name], pending_ids=lambda: {restore_id})
        with self.assertRaisesRegex(git_utils.GitError, "pending restore"):
            git_utils.restore_backups(self.repo, remove=[retired.name])
        self.assertEqual(git_utils.restore_backups(self.repo, remove=[retired.name],
                                                  pending_ids=lambda: {"b" * 32}), {})
        self.assertFalse(retired.exists())

    def test_retired_backup_cli_requires_a_database_and_explicit_confirmation(self):
        retired = self.state / ("retired-" + "a" * 32)
        self.journal.rename(retired)
        home = self.root / "state"
        args = ["restore-backups", "--root", str(self.repo), "--remove", retired.name, "--json"]
        with (patch.dict(os.environ, {"OKSOKO_HOME": str(home)}),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            self.assertEqual(main([*args, "--confirm"]), 1)
            self.assertTrue(retired.is_dir())
            paths = resolve_paths()
            paths.ensure_all()
            StateStore(paths.db_file)
            self.assertEqual(main(args), 1)
            self.assertTrue(retired.is_dir())
            self.assertEqual(main([*args, "--confirm"]), 0)
        self.assertFalse(retired.exists())

    def test_unreadable_archive_content_has_unknown_size(self):
        unreadable = self.state / "cleanup" / "unreadable"
        unreadable.mkdir(parents=True)
        other = self.state / ("cleanup-" + "b" * 32)
        other.mkdir()
        (other / "readable").write_bytes(b"data")
        iterdir = Path.iterdir

        def list_directory(path):
            if path == unreadable:
                raise PermissionError(path)
            return iterdir(path)

        with patch.object(Path, "iterdir", list_directory):
            self.assertEqual(git_utils.restore_backups(self.repo), {"cleanup": None, other.name: 4})


class SmallDebtTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.paths = resolve_paths(self.root / "state")

    @unittest.skipIf(os.name == "nt", "POSIX executable and directory modes")
    def test_media_discovery_returns_trusted_resolved_executable(self):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        bin_dir.chmod(0o755)  # A shared umask would make the directory untrusted.
        workspace = self.root / "workspace"
        workspace.mkdir()
        target = self.root / "real-tool"
        target.write_bytes(b"fixture")
        target.chmod(0o700)
        (bin_dir / "ffprobe").symlink_to(target)
        pipeline = media_pipeline.MediaExtractor(workspace)
        with patch.dict(os.environ, {"PATH": str(bin_dir)}):
            self.assertEqual(pipeline._binary("ffprobe", workspace), target)
        target.chmod(0o722)
        self.assertFalse(media_pipeline.discover_media_tools(
            str(bin_dir), names=["ffprobe"], workspace_root=workspace,
        )["ffprobe"].available)

    def test_invalid_office_filename_raises_media_error(self):
        document = self.root / "invalid.docx"
        with zipfile.ZipFile(document, "w") as archive:
            archive.writestr("é.xml", "<document/>")
        document.write_bytes(document.read_bytes().replace("é.xml".encode(), b"\xff\xff.xml"))
        with self.assertRaises(media_pipeline.MediaPipelineError):
            media_pipeline.validate_media_file(self.root, document.name)

    def test_bot_retries_transient_lock_contention_before_reading_config(self):
        @contextmanager
        def acquire():
            yield object()

        with (patch.object(telegram_bot, "_telegram_lock", side_effect=[BlockingIOError, acquire()]),
              patch.object(telegram_bot.time, "sleep"),
              patch.object(telegram_bot, "_write_lock_owner"),
              patch.object(telegram_bot, "load_config", side_effect=telegram_bot.BotError("fixture configured"))):
            with self.assertRaisesRegex(telegram_bot.BotError, "fixture configured"):
                telegram_bot.run(self.paths)

    def pairing(self):
        manager = TelegramPairingManager(self.paths, poll=False, clock=lambda: 200)
        self.addCleanup(manager.shutdown)
        token = "123456:" + "a" * 35
        data = manager.start_pairing(token, bot_username="fixture_bot")
        self.assertEqual(data["state"], "waiting")
        return manager, manager._session, data

    def test_old_pairing_commands_do_not_count_in_either_receiver(self):
        manager, session, data = self.pairing()
        command = "/start " + ("0000-0000" if data["code"] != "0000-0000" else "1111-1111")
        message = {"chat": {"id": 7, "type": "private"}, "from": {"id": 7}, "text": command, "date": 199}
        for _ in range(5):
            manager._poll_message(session, message)
        self.assertEqual(session.attempts, 0)
        manager.handle_incoming_message("private", 7, 7, command, "Example", None, 199)
        self.assertEqual(session.attempts, 0)
        self.assertIsNotNone(manager.handle_incoming_message(
            "private", 7, 7, "/start " + data["code"], "Example", None, 200,
        ))

    def test_pairing_bridge_transmits_the_message_timestamp(self):
        manager, session, data = self.pairing()
        token = session.token
        with (patch.object(telegram_pairing, "_read_lock_record", return_value=f"7 {session.id}".encode()),
              patch.object(telegram_pairing.socket, "create_connection") as connect,
              patch.object(telegram_pairing, "_frame", return_value=b"")):
            sender = connect.return_value.__enter__.return_value
            telegram_pairing.forward_pairing(
                self.paths, token, "private", 7, 7, "/start " + data["code"], "Example", None, 199,
            )
        request = sender.sendall.call_args.args[0]
        receiver = Mock()
        with patch.object(telegram_pairing, "_frame", return_value=request.rstrip(b"\n")):
            manager._bridge_attempt(session, token, receiver)
        self.assertEqual(session.state, "waiting")
        receiver.sendall.assert_not_called()

    def test_stopped_bot_pairing_leaves_ordinary_updates_unconfirmed(self):
        manager, session, data = self.pairing()
        offsets = []
        updates = [
            {"update_id": 20, "message": {"text": "ordinary message"}},
            {"update_id": 21, "message": {"chat": {"id": 7, "type": "private"}, "from": {"id": 7},
                                         "text": "/start " + ("0000-0000" if data["code"] != "0000-0000" else "1111-1111"),
                                         "date": 200}},
        ]

        def request(_token, method, _deadline, **params):
            self.assertEqual(method, "getUpdates")
            offsets.append(params.get("offset"))
            if len(offsets) == 3:
                session.stop_waiting.set()
                return []
            return updates

        with (patch.object(manager, "_request", side_effect=request),
              patch.object(session.stop_waiting, "wait")):
            self.assertIsNone(manager._poll_updates(session))
        self.assertEqual(offsets, [None, None, None])
        self.assertEqual(session.attempts, 1)

    def test_sign_in_rechecks_pipe_after_exit_races_with_an_empty_read(self):
        verifier = Mock(return_value=True)
        service = auth_flow.AuthFlowService(verifier=verifier)
        flow = auth_flow._Flow("fixture", "codex", None, time.monotonic() + 3, "")
        flow.proc = Mock()
        flow.proc.poll.return_value = 0
        with (patch.object(service, "_read", side_effect=[None, b""]),
              patch.object(service, "_stop_process")):
            service._monitor(flow)
        self.assertEqual(flow.state, "completed")
        verifier.assert_called_once_with("codex", None)

    def test_checked_out_oversized_council_source_names_relative_path(self):
        directory = self.root / "notes"
        directory.mkdir()
        file = directory / "large.txt"
        file.write_bytes(b"12345")
        with patch.object(council_sources, "MAX_SOURCE_BYTES", 4):
            with self.assertRaisesRegex(git_utils.GitError, "notes/large.txt"):
                council_sources.verify_checked_out_sources(self.root, {"notes/large.txt": "digest"})

    def test_project_list_keeps_damaged_policy_visible_and_denies_providers(self):
        self.paths.data_dir.mkdir(parents=True)
        store = StateStore(self.paths.db_file)
        first = self.root / "first"
        second = self.root / "second"
        first.mkdir()
        second.mkdir()
        damaged = store.register_project(first, allowed_providers=["fixture"])
        healthy = store.register_project(second, allowed_providers=["fixture"])
        for field, value in (("allowed_providers_json", "["), ("provider_grants_json", "[]"),
                             ("quota_reserves_json", "{"), ("quota_reserves_json", b"\xff")):
            with self.subTest(field=field, value=value):
                with store.transaction() as connection:
                    connection.execute(f"UPDATE projects SET {field} = CAST(? AS TEXT) WHERE project_id = ?",
                                       (value, damaged.project_id))
                records = {project.project_id: project for project in store.list_projects()}
                self.assertIn("damaged", records[damaged.project_id].name.lower())
                self.assertEqual(records[damaged.project_id].allowed_providers, [])
                self.assertEqual(records[damaged.project_id].provider_grants, {})
                self.assertEqual(records[healthy.project_id].allowed_providers, ["fixture"])
                with store.transaction() as connection:
                    reset = "[]" if field == "allowed_providers_json" else "{}"
                    connection.execute(f"UPDATE projects SET {field} = ? WHERE project_id = ?",
                                       (reset, damaged.project_id))

    def test_forget_requires_explicit_discard_of_digestless_delivery(self):
        self.paths.data_dir.mkdir(parents=True)
        store = StateStore(self.paths.db_file)
        project = store.register_project(self.root, allowed_providers=[])
        delivery = {"task_id": "worker", "manifest_sha256": None}
        args = (project.project_id, lambda *_: [], lambda *_: [delivery])
        preview = store.forget_project(*args)
        self.assertEqual(preview["status"], "blocked")
        self.assertEqual(preview["unresolved_deliverables"], [delivery])
        result = store.forget_project(*args, discard_deliverables=True)
        self.assertEqual(result["status"], "forgotten")
        self.assertEqual(result["discarded_deliverables"], [delivery])
        self.assertIsNone(store.get_project(project.project_id))

    def test_telegram_rejection_explains_delivery_remains_in_panel_and_cli(self):
        reply = telegram_bot.msg("delivery_rejected", job=7)
        self.assertIn("panel", reply.lower())
        self.assertIn("CLI", reply)

    def test_scoped_and_multi_project_mcp_previews_pass_real_validator(self):
        project = self.root / "project"
        project.mkdir()
        root_var = "OKSOKO_WEB_PROJECT_ROOT"
        flags = ["--external-owner-key-file", str(self.root / "key"), "--external-workflows"]
        with patch.dict(os.environ, {"OKSOKO_HOME": str(self.root / "state"), root_var: str(self.root)}):
            paths = resolve_paths()
            for multi in (True, False):
                with self.subTest(multi=multi):
                    preview = render_integration_dry_run(project_path=str(project), external_args=flags,
                                                         multi_project=multi)
                    entry = tomllib.loads(preview["codex_cli (~/.codex/config.toml)"])["mcp_servers"]["oksoko"]
                    _verify_oksoko_mcp_entry(
                        entry, launch_env={key: value for key, value in os.environ.items() if key != root_var},
                        cwd=project, project_root=project, allow_user_external_mcp=True, anchor_root=None,
                        expected_state_roots=(paths.config_dir, paths.data_dir, paths.state_dir),
                    )
                    self.assertEqual(entry["env"].get(root_var), str(self.root) if multi else None)


@unittest.skipIf(os.name == "nt", "POSIX source wrapper")
class UpdateDebtTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        wrapper = self.root / ".local/bin/oksoko"
        wrapper.parent.mkdir(parents=True)
        for directory in (wrapper.parent, wrapper.parent.parent):
            directory.chmod(0o755)  # Also under a shared umask
        wrapper.write_bytes(b"old wrapper")
        wrapper.chmod(0o700)
        self.installation = update_install._Installation(
            self.root, wrapper, Path(sys.executable), self.root / "old/src", wrapper.read_bytes(), wrapper.stat(),
        )
        self.storage = self.root / "storage"
        self.storage.mkdir()

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux cgroup membership")
    def test_service_detection_checks_unit_and_handles_missing_evidence(self):
        with (patch.dict(os.environ, {"INVOCATION_ID": "fixture"}, clear=True),
              patch.object(update_install.os.path, "lexists", return_value=False),
              patch.object(update_install, "find_executable_on_path", return_value=None),
              patch.object(Path, "read_text") as cgroup):
            cgroup.return_value = "0::/user.slice/user@1000.service/app.slice/app-terminal.scope\n"
            self.assertFalse(update_install._service_managed(self.root, self.installation.source))
            cgroup.return_value = "0::/user.slice/user@1000.service/app.slice/oksoko-panel.service\n"
            self.assertTrue(update_install._service_managed(self.root, self.installation.source))
            cgroup.return_value = "0::/user.slice/user@1000.service/app.slice/my-panel.service\n"
            self.assertTrue(update_install._service_managed(self.root, self.installation.source))
            cgroup.side_effect = OSError("unavailable")
            self.assertTrue(update_install._service_managed(self.root, self.installation.source))

    def test_activation_preserves_private_wrapper_mode(self):
        with update_install._wrapper_directory(self.root) as directory:
            update_install._activate(self.installation, directory, self.root / "new/src")
        self.assertEqual(stat.S_IMODE(self.installation.wrapper.stat().st_mode), 0o700)

    def test_refused_activation_cleans_staged_release(self):
        def stage(*_):
            replacement = self.installation.wrapper.with_name("replacement")
            replacement.write_bytes(b"another wrapper")
            replacement.chmod(0o700)
            replacement.replace(self.installation.wrapper)
            return "fixture commit"

        with (patch.object(update_install, "_installation", return_value=self.installation),
              patch.object(update_install, "_require_git", return_value="fixture-git"),
              patch.object(update_install, "_storage", return_value=self.storage),
              patch.object(update_install, "_declared_version", return_value="0.1.0"),
              patch.object(update_install, "resolve_release"),
              patch.object(update_install, "_stage_source", side_effect=stage),
              patch.object(update_install, "_verify_version")):
            with self.assertRaisesRegex(update_install.UpdateError, "wrapper changed"):
                update_install._install_release("0.2.0")
        self.assertEqual(list(self.storage.iterdir()), [])
        self.assertEqual(self.installation.wrapper.read_bytes(), b"another wrapper")


class CheckoutDebtTests(RestoreFixture):
    def repository(self):
        (self.repo / "tracked").write_bytes(b"fixture")
        for args in (["add", "tracked"], ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                         "commit", "-qm", "Fixture"]):
            result = git_utils._run_git(args, self.repo, isolated_config=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        return self.root / "trees"

    def test_moved_checkout_error_suggests_repair_with_its_path(self):
        trees = self.repository()
        target = trees / "worker"
        replace = Path.replace

        def fail(path, destination):
            if path.name == "gitdir.lock":
                raise OSError("fixture replacement failed")
            return replace(path, destination)

        with patch.object(Path, "replace", fail):
            with self.assertRaisesRegex(git_utils.GitError, r"git worktree repair .*worker"):
                git_utils.create_isolated_worktree(self.repo, trees, "worker")
        self.assertTrue((target / "tracked").exists())
        self.assertEqual(list(self.repo.glob(".git/worktrees/*/gitdir.lock")), [])

    def test_worktree_lock_cleanup_distinguishes_owned_and_foreign_locks(self):
        trees = self.repository()
        path_open = Path.open

        @contextmanager
        def fail_write(file):
            with file:
                class FailingFile:
                    fileno = file.fileno

                    def write(self, _data):
                        raise OSError("fixture write failed")

                yield FailingFile()

        def open_lock(path, mode="r", *args, **kwargs):
            file = path_open(path, mode, *args, **kwargs)
            if path.name == "gitdir.lock" and mode == "xb":
                return fail_write(file)
            return file

        with patch.object(Path, "open", open_lock):
            with self.assertRaisesRegex(git_utils.GitError, "fixture write failed"):
                git_utils.create_isolated_worktree(self.repo, trees, "own")
        self.assertEqual(list(self.repo.glob(".git/worktrees/*/gitdir.lock")), [])

        def foreign_lock(path, mode="r", *args, **kwargs):
            if path.name == "gitdir.lock" and mode == "xb":
                path.write_bytes(b"foreign Git lock")
            return path_open(path, mode, *args, **kwargs)

        with patch.object(Path, "open", foreign_lock):
            with self.assertRaises(git_utils.GitError):
                git_utils.create_isolated_worktree(self.repo, trees, "foreign")
        foreign, = self.repo.glob(".git/worktrees/*/gitdir.lock")
        self.assertEqual(foreign.read_bytes(), b"foreign Git lock")

    def test_moved_checkout_does_not_take_over_a_replaced_git_lock(self):
        trees = self.repository()
        move = git_utils._move_onto_empty_directory

        def replace_lock(source, destination):
            move(source, destination)
            lock, = self.repo.glob(".git/worktrees/*/gitdir.lock")
            replacement = lock.with_name("replacement")
            replacement.write_bytes(b"other lock")
            replacement.replace(lock)

        with patch.object(git_utils, "_move_onto_empty_directory", replace_lock):
            with self.assertRaisesRegex(git_utils.GitError, "git worktree repair"):
                git_utils.create_isolated_worktree(self.repo, trees, "worker")
        foreign, = self.repo.glob(".git/worktrees/*/gitdir.lock")
        self.assertEqual(foreign.read_bytes(), b"other lock")
        self.assertTrue((trees / "worker/tracked").is_file())


class PanelDebtTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "requires Node.js")
    def test_deliverables_retry_without_a_job_state_change(self):
        javascript = web_ui.JS.decode()
        render = javascript.split("function render(state) {", 1)[1].split("const ollamaDiscovery", 1)[0]
        load = javascript.split("async function loadDeliverables(", 1)[1].split("function renderDeliverables", 1)[0]
        script = """
import assert from 'node:assert/strict';
let generation = 1, token = 'fixture', previousState = '', deliveryKey = null, renderedState = null;
let deliveryLoadError = '';
const active = new Set(), waiting = new Set(), projects = {value: 'fixture'}, deliverableMessage = {};
const jobs = {querySelectorAll: () => [], replaceChildren() {}, append() {}};
const element = () => ({}), node = () => ({}), renderQuotas = () => {}, t = key => key;
let attempts = 0, rendered = 0;
async function request() {
  if (++attempts === 1) throw new Error('Temporary failure');
  return {deliverables: []};
}
function renderDeliverables() { rendered++; }
"""
        script += "function render(state) {" + render + "async function loadDeliverables(" + load
        script += """
const state = {jobs: []};
render(state);
await Promise.resolve();
assert.equal(deliverableMessage.textContent, 'Temporary failure');
render(state);
await Promise.resolve();
assert.equal(rendered, 1);
assert.equal(deliverableMessage.textContent, '');
render(state);
await Promise.resolve();
assert.equal(attempts, 2);
"""
        result = subprocess.run(["node", "--input-type=module"], input=script, text=True,
                                capture_output=True, check=False, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_ninth_request_waits_for_a_free_panel_slot(self):
        server = PanelServer.__new__(PanelServer)
        server.slots = threading.BoundedSemaphore(8)
        for _ in range(8):
            self.assertTrue(server.slots.acquire(blocking=False))
        request = Mock()
        acquire = server.slots.acquire

        def start_releasing_slot(*args, **kwargs):
            timer = threading.Timer(0.05, server.slots.release)
            timer.start()
            self.addCleanup(timer.join)
            return acquire(*args, **kwargs)

        address = ("127.0.0.1", 1)
        request.recv.return_value = b""
        with (patch.object(server.slots, "acquire", side_effect=start_releasing_slot) as wait,
              patch.object(server, "shutdown_request"),
              patch.object(web.http.server.ThreadingHTTPServer, "process_request") as process):
            server.process_request(request, address)
        process.assert_called_once_with(request, address)
        request.sendall.assert_not_called()
        self.assertLessEqual(wait.call_args.kwargs["timeout"], 2.1)

    def test_projects_endpoint_with_many_registered_folders(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        paths = resolve_paths(root / "state")
        engine = OksokoEngine(paths=paths, registry=AdapterRegistry([]))
        projects = root / "projects"
        projects.mkdir()
        count = 200
        with engine.store.transaction() as connection:
            for number in range(count):
                path = projects / f"project-{number}"
                path.mkdir()
                connection.execute(
                    """INSERT INTO projects (project_id, name, canonical_path, directory_identity,
                       allowed_providers_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, '', '')""",
                    (make_project_id(path), path.name, str(path), engine.store.project_directory_identity(path),
                     '["fixture"]'),
                )
        with patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(projects)}):
            folders = WorkFolders([], (paths.config_dir, paths.data_dir, paths.state_dir), engine.store)

        server = PanelServer.__new__(PanelServer)
        server.host = "127.0.0.1"
        server.origin = f"http://{server.host}"
        server.token = "test-token"
        server.jobs = SimpleNamespace(engine=engine)
        server.onboarding = SimpleNamespace(folders=folders)
        server.work = SimpleNamespace(folders=folders)
        request_data = (b"GET /api/projects HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                        b"Authorization: Bearer test-token\r\nAccept-Language: en\r\n"
                        b"X-Oksoko-UI-Mode: simple\r\nConnection: close\r\n\r\n")
        durations = []
        for _ in range(5):
            request = Mock()
            request.makefile.return_value = io.BytesIO(request_data)
            start = time.perf_counter()
            web._PanelHandler(request, ("127.0.0.1", 1), server)
            durations.append(time.perf_counter() - start)
            response = b"".join(call.args[0] for call in request.sendall.call_args_list)
            header, _, body = response.partition(b"\r\n\r\n")
            self.assertTrue(header.startswith(b"HTTP/1.0 200"), header)
            payload = json.loads(body)["projects"]
            self.assertEqual(len(payload), count)
            self.assertTrue(all(project["work_folder"] and project["routing_configurable"] for project in payload))
        print(f"/api/projects with {count} registered folders: {statistics.median(durations) * 1000:.1f} ms median")

        with engine.store.transaction() as connection:
            connection.execute("UPDATE projects SET allowed_providers_json = CAST(? AS TEXT) WHERE name = ?",
                               (b"\xff", "project-0"))
        request = Mock()
        request.makefile.return_value = io.BytesIO(request_data)
        web._PanelHandler(request, ("127.0.0.1", 1), server)
        response = b"".join(call.args[0] for call in request.sendall.call_args_list)
        self.assertTrue(response.startswith(b"HTTP/1.0 200"))
        payload = json.loads(response.partition(b"\r\n\r\n")[2])["projects"]
        providers = {project["name"]: project["providers"] for project in payload}
        self.assertEqual(providers["project-0 (damaged)"], [])


class WorkspaceCheckoutDebtTests(unittest.TestCase):
    def test_checkout_list_skips_bad_text_aliases_and_other_project_paths(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        paths = resolve_paths(root / "state")
        engine = OksokoEngine(paths=paths, registry=AdapterRegistry([]))
        copy = root / "copy"
        project = copy / "source"
        project.mkdir(parents=True)
        store = engine.store
        record = store.register_project(project, allowed_providers=[])
        prefix = paths.worktrees_dir / record.project_id
        valid = prefix / "valid"
        entries = (
            str(valid), str(prefix / "nested" / "child"), str(prefix / ".." / "foreign" / "task"),
            str(paths.worktrees_dir / "foreign" / "task"), str(prefix / "task") + os.sep,
            str(prefix / "task") + "\x00", "relative", str(root / "unrelated"),
        )
        with store.transaction() as conn:
            conn.execute("""INSERT INTO sessions (session_id, project_id, provider, role, mode, status,
                          created_at, updated_at) VALUES ('session', ?, 'fixture', 'worker', 'AUTO',
                          'completed', '', '')""", (record.project_id,))
            insert = """INSERT INTO tasks (task_id, project_id, session_id, director_provider, assigned_provider,
                          role, mode, priority, permission_scope, description, working_dir, status,
                          idempotency_key, timeout_seconds, retry_budget, created_at, updated_at, worktree_path)
                          VALUES (?, ?, 'session', 'fixture', 'fixture', 'worker', 'AUTO', 'normal',
                          'read_only', '', ?, 'completed', ?, 600, 0, '', '', {})"""
            for number, value in enumerate(entries):
                task = str(number)
                conn.execute(insert.format("?"), (task, record.project_id, str(project), task, value))
            conn.execute(insert.format("CAST(? AS TEXT)"),
                         ("invalid-utf8", record.project_id, str(project), "invalid-utf8", b"\xff"))
        self.assertEqual(store.workspace_checkouts(copy), [valid])
