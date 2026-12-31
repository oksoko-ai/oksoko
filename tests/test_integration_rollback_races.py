"""Deterministic independent writes during confirmed integration rollback."""

import errno
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from oksoko import client_integrations as clients, integrations
from oksoko.config import resolve_paths


class RollbackRaceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.paths = resolve_paths(self.root / "state")
        self.home = self.root / "home"
        self.config = self.home / ".claude.json"
        self.skill = self.home / ".claude/skills/oksoko/SKILL.md"
        self.other = self.root / "independent"
        self.other.write_bytes(b"independent writer\n")
        self.other.chmod(0o600)
        self.writer = self.other.stat()

    def install(self, path, *, restore=False, merge=False):
        if restore:
            path.parent.mkdir(parents=True)
            path.write_bytes(b'{"runs": 1}\n' if path == self.config else b"old skill\n")
            path.chmod(0o640)
        result = clients.apply_integration_updates(
            self.paths, home=self.home, profiles=["claude"], mode=(
                clients.SKILL_ONLY if path == self.skill else clients.READONLY
            ), oksoko_bin="/opt/oksoko", confirm=True,
        )
        self.assertTrue(result["applied"])
        self.backup_id = result["backup_id"]
        self.backup = self.paths.data_dir / "integration-backups" / self.backup_id
        if merge:
            document = json.loads(path.read_bytes())
            path.write_bytes(json.dumps(dict(document, runs=2)).encode())

    def rollback(self, **options):
        return clients.rollback_integration_updates(self.paths, self.backup_id, confirm=True, **options)

    def assert_writer_at(self, path):
        self.assertTrue(os.path.samestat(path.lstat(), self.writer))
        self.assertEqual(path.read_bytes(), b"independent writer\n")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), stat.S_IMODE(self.writer.st_mode))

    def replace_after_read(self, path):
        read = integrations._read
        reviewed = False

        def review(_plan, _changes):
            nonlocal reviewed
            reviewed = True

        def race(candidate, parent):
            data = read(candidate, parent)
            if reviewed and candidate == path and self.other.exists():
                self.other.replace(path)
            return data

        with patch.object(integrations, "_read", side_effect=race):
            return self.rollback(review=review)

    def check_replacement(self, path, **options):
        self.install(path, **options)
        with self.assertRaises((ValueError, OSError)):
            self.replace_after_read(path)
        self.assertFalse(self.other.exists())
        self.assert_writer_at(path)

    def test_config_removal_preserves_replacement_after_last_read(self):
        self.check_replacement(self.config)

    def test_skill_removal_preserves_replacement_after_last_read(self):
        self.check_replacement(self.skill)

    def test_config_restore_preserves_replacement_after_last_read(self):
        self.check_replacement(self.config, restore=True)

    def test_skill_restore_preserves_replacement_after_last_read(self):
        self.check_replacement(self.skill, restore=True)

    def test_entry_restore_preserves_replacement_after_last_read(self):
        self.check_replacement(self.config, restore=True, merge=True)

    def test_identical_bytes_do_not_authorize_removing_a_different_inode(self):
        self.install(self.skill)
        applied = self.skill.read_bytes()
        self.other.write_bytes(applied)
        with self.assertRaisesRegex(ValueError, "changed during rollback"):
            self.replace_after_read(self.skill)
        self.assertTrue(os.path.samestat(self.skill.stat(), self.writer))
        self.assertEqual(self.skill.read_bytes(), applied)

    def test_in_place_edit_before_detach_is_restored_to_the_same_inode(self):
        self.install(self.config, restore=True, merge=True)
        installed = self.config.lstat()
        move = integrations._restore_move

        def edit(root, old, new, directories):
            if old == self.config:
                old.write_bytes(b"\xfflate non-UTF8 edit")
            move(root, old, new, directories)

        with patch.object(integrations, "_restore_move", side_effect=edit), self.assertRaises(ValueError):
            self.rollback()
        self.assertEqual(self.config.read_bytes(), b"\xfflate non-UTF8 edit")
        self.assertTrue(os.path.samestat(self.config.lstat(), installed))

    def test_content_check_catches_in_place_edit_with_unchanged_size_and_mode(self):
        self.install(self.config)
        original = self.config.stat()
        edited = self.config.read_bytes().replace(b"oksoko", b"edited")
        self.assertNotEqual(edited, self.config.read_bytes())
        move = integrations._restore_move

        def edit(root, old, new, directories):
            if old == self.config:
                old.write_bytes(edited)
                os.utime(old, ns=(original.st_atime_ns, original.st_mtime_ns))
            move(root, old, new, directories)

        with patch.object(integrations, "_restore_move", side_effect=edit):
            with self.assertRaisesRegex(ValueError, "changed during rollback"):
                self.rollback()
        self.assertEqual(self.config.read_bytes(), edited)
        self.assertTrue(os.path.samestat(original, self.config.stat()))

    @unittest.skipUnless(os.name == "posix", "POSIX symlink substitution")
    def test_link_substitution_is_returned_without_changing_its_target(self):
        self.install(self.skill, restore=True)
        target = self.other.rename(self.root / "link-target")
        self.other.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "changed during rollback"):
            self.replace_after_read(self.skill)
        self.assertTrue(self.skill.is_symlink())
        self.assertEqual(self.skill.readlink(), target)
        self.assert_writer_at(target)

    def test_both_writers_survive_a_collision_during_put_back(self):
        self.install(self.config)
        move = integrations._restore_move

        def replace_again(root, old, new, directories):
            move(root, old, new, directories)
            if old == self.config:
                self.config.write_bytes(b"second writer")

        with patch.object(integrations, "_restore_move", side_effect=replace_again):
            with self.assertRaisesRegex(ValueError, "retained file") as error:
                self.replace_after_read(self.config)
        pending, = self.backup.glob("pending-*")
        self.assertIn(str(pending), str(error.exception))
        self.assert_writer_at(pending)
        self.assertEqual(self.config.read_bytes(), b"second writer")
        self.assertTrue(self.skill.is_file())
        self.assert_retry_blocked(pending)
        self.assert_writer_at(pending)
        self.assertEqual(self.config.read_bytes(), b"second writer")
        self.config.write_bytes(b"\xffunreadable")
        self.assert_retry_blocked(pending)
        self.assert_writer_at(pending)
        self.assertEqual(self.config.read_bytes(), b"\xffunreadable")

    def assert_retry_blocked(self, pending):
        for confirm in (False, True):
            with self.assertRaisesRegex(ValueError, "Interrupted client rollback") as error:
                clients.rollback_integration_updates(self.paths, self.backup_id, confirm=confirm)
            self.assertIn(str(pending), str(error.exception))

    def test_exclusive_publish_never_replaces_or_chmods_a_later_writer(self):
        self.install(self.config, restore=True, merge=True)
        before = self.config.read_bytes()
        move = integrations._restore_move

        def occupy_destination(root, old, new, directories):
            if new == self.config and old.name.startswith("proposed-"):
                self.other.replace(new)
            move(root, old, new, directories)

        with patch.object(integrations, "_restore_move", side_effect=occupy_destination):
            with self.assertRaisesRegex(ValueError, "retained file"):
                self.rollback()
        self.assert_writer_at(self.config)
        pending, = self.backup.glob("pending-*")
        self.assertEqual(pending.read_bytes(), before)
        self.assert_retry_blocked(pending)
        self.assert_writer_at(self.config)

    def test_writer_after_successful_publish_never_gets_the_saved_mode(self):
        self.install(self.skill, restore=True)
        move = integrations._restore_move

        def replace_published(root, old, new, directories):
            move(root, old, new, directories)
            if new == self.skill:
                self.assertEqual(new.read_bytes(), b"old skill\n")
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(new.stat().st_mode), 0o640)
                self.other.replace(new)

        with patch.object(integrations, "_restore_move", side_effect=replace_published):
            self.assertTrue(self.rollback()["rolled_back"])
        self.assert_writer_at(self.skill)

    @unittest.skipUnless(os.name == "posix", "POSIX directory fsync")
    def test_detach_fsync_failure_returns_replacement_and_reports_failure(self):
        self.install(self.config)
        fsync = os.fsync
        failed = False

        def fail_after_rename(fd):
            nonlocal failed
            if not failed and not self.config.exists() and any(self.backup.glob("pending-*")):
                failed = True
                raise OSError("injected after detach")
            fsync(fd)

        with patch.object(os, "fsync", side_effect=fail_after_rename), self.assertRaisesRegex(OSError, "after detach"):
            self.replace_after_read(self.config)
        self.assertTrue(failed)
        self.assert_writer_at(self.config)
        self.assertFalse(list(self.backup.glob("pending-*")))
        with self.assertRaises(ValueError):
            self.rollback()
        self.assert_writer_at(self.config)

    @unittest.skipUnless(os.name == "posix", "POSIX directory fsync")
    def test_publication_fsync_failure_and_retry_keep_newer_settings(self):
        self.install(self.config, restore=True, merge=True)
        applied = self.config.stat()
        fsync = os.fsync
        failed = False

        def fail_after_publish(fd):
            nonlocal failed
            if not failed and self.config.exists() and not os.path.samestat(applied, self.config.stat()):
                failed = True
                raise OSError("injected after publication")
            fsync(fd)

        with patch.object(os, "fsync", side_effect=fail_after_publish), self.assertRaisesRegex(OSError, "publication"):
            self.rollback()
        self.assertTrue(failed)
        self.assertEqual(json.loads(self.config.read_bytes()), {"runs": 2, "mcpServers": {}})
        self.assertTrue(self.skill.exists())
        published = self.config.stat()
        self.assertTrue(self.rollback()["rolled_back"])
        self.assertTrue(os.path.samestat(published, self.config.stat()))
        self.assertFalse(self.skill.exists())
        self.assertTrue(any(os.path.samestat(applied, path.stat()) for path in self.backup.glob("retained-*")))

    def test_interrupt_after_detach_restores_applied_file_for_retry(self):
        self.install(self.skill, restore=True)
        installed = self.skill.stat()
        move = integrations._restore_move

        def interrupt(root, old, new, directories):
            move(root, old, new, directories)
            if old == self.skill:
                raise KeyboardInterrupt

        with patch.object(integrations, "_restore_move", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.rollback()
        self.assertTrue(os.path.samestat(installed, self.skill.stat()))
        self.assertTrue(self.rollback()["rolled_back"])
        self.assertEqual(self.skill.read_bytes(), b"old skill\n")

    def test_failed_return_with_missing_target_blocks_false_success_on_retry(self):
        self.install(self.config)
        move = integrations._restore_move

        def interrupted(root, old, new, directories):
            if old == self.config:
                move(root, old, new, directories)
            raise OSError("storage unavailable")

        with patch.object(integrations, "_restore_move", side_effect=interrupted):
            with self.assertRaisesRegex(ValueError, "retained file"):
                self.replace_after_read(self.config)
        self.assertFalse(self.config.exists())
        pending, = self.backup.glob("pending-*")
        self.assert_writer_at(pending)
        self.assert_retry_blocked(pending)
        self.assertFalse(self.config.exists())
        self.assertTrue(self.skill.is_file())
        self.assert_writer_at(pending)

    @unittest.skipUnless(os.name == "posix", "POSIX open descriptor across rename")
    def test_success_retains_late_descriptor_writes_in_private_storage(self):
        self.install(self.skill)
        with self.skill.open("r+b") as writer:
            self.assertTrue(self.rollback()["rolled_back"])
            writer.write(b"late write")
            writer.truncate()
        self.assertFalse(self.skill.exists())
        retained, = self.backup.glob("retained-*")
        self.assertEqual(retained.read_bytes(), b"late write")
        self.assertEqual(stat.S_IMODE(retained.parent.stat().st_mode), 0o700)
        self.assertEqual(self.rollback()["changes"], [])
        self.assertEqual(retained.read_bytes(), b"late write")

    def test_cross_device_backup_uses_private_same_filesystem_storage(self):
        self.install(self.skill, restore=True)
        installed = self.skill.stat()
        move = integrations._restore_move

        def cross_device(root, old, new, directories):
            if old == self.skill and new.parent == self.backup:
                raise OSError(errno.EXDEV, "cross-device rename")
            move(root, old, new, directories)

        with patch.object(integrations, "_restore_move", side_effect=cross_device):
            self.assertTrue(self.rollback()["rolled_back"])
        self.assertEqual(self.skill.read_bytes(), b"old skill\n")
        recovery = self.skill.parent / f".oksoko-rollback-{self.backup_id}"
        retained, = recovery.glob("retained-*")
        self.assertTrue(os.path.samestat(installed, retained.stat()))
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(recovery.stat().st_mode), 0o700)
        self.assertEqual(self.rollback()["changes"], [])

    def test_interrupted_cross_device_removal_is_discoverable_on_retry(self):
        self.install(self.skill)
        move = integrations._restore_move

        def interrupt(root, old, new, directories):
            if old == self.skill:
                if new.parent == self.backup:
                    raise OSError(errno.EXDEV, "cross-device rename")
                # The fallback checks the public file again after EXDEV.
                self.other.replace(old)
                move(root, old, new, directories)
            raise OSError("interrupted")

        with patch.object(integrations, "_restore_move", side_effect=interrupt):
            with self.assertRaisesRegex(ValueError, "retained file"):
                self.rollback()
        self.assertFalse(self.skill.exists())
        recovery = self.skill.parent / f".oksoko-rollback-{self.backup_id}"
        pending, = recovery.glob("pending-*")
        self.assert_retry_blocked(pending)
        self.assert_writer_at(pending)

    @unittest.skipUnless(os.name == "posix", "POSIX directory permissions")
    def test_nonprivate_storage_is_refused_before_any_move(self):
        self.install(self.skill, restore=True)
        self.backup.chmod(0o755)
        before = self.skill.stat()
        with patch.object(integrations, "_restore_move") as move, self.assertRaisesRegex(ValueError, "Unsafe"):
            self.rollback()
        move.assert_not_called()
        self.assertTrue(os.path.samestat(before, self.skill.stat()))
        self.assertEqual(stat.S_IMODE(self.backup.stat().st_mode), 0o755)
