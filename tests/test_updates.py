"""Offline tests for release status and user-local source updates."""

import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from installer_fixture import installer_path
from oksoko import __version__, update_install, updates
from oksoko.cli import main
from oksoko.config import resolve_paths
from oksoko.store import StoreError


def release_document(version, **overrides):
    return {
        "draft": False, "prerelease": False, "tag_name": f"v{version}",
        "html_url": f"https://github.com/oksoko-ai/oksoko/releases/tag/v{version}",
        **overrides,
    }


class UpdateStatusTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory()))
        self.paths = resolve_paths(base)
        self.cache = self.paths.state_dir / "telemetry/update-status.json"
        self.release = self.enterContext(patch("oksoko.updates.http.client.HTTPSConnection"))
        self.connection = self.release.return_value
        self.response = self.connection.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.read.return_value = json.dumps(release_document("0.10.0")).encode()

    def test_offline_check_does_not_create_state_or_contact_github(self):
        report = updates.get_update_status(self.paths)
        self.assertEqual(report, {
            "status": "unknown", "current_version": __version__, "latest_version": None,
            "release_url": None, "apply_supported": False,
        })
        self.release.assert_not_called()
        self.assertFalse(self.paths.state_dir.exists())

    def test_explicit_refresh_caches_numeric_version_and_only_public_fields(self):
        self.response.read.return_value = json.dumps(release_document("0.10.0", body="private-marker")).encode()
        report = updates.get_update_status(self.paths, refresh=True)
        self.assertEqual(report["status"], "available")
        self.assertEqual(report["latest_version"], "0.10.0")
        self.assertEqual(report["release_url"], release_document("0.10.0")["html_url"])
        self.release.assert_called_once()
        self.assertEqual(self.release.call_args.args, ("api.github.com",))
        self.connection.request.assert_called_once_with("GET", "/repos/oksoko-ai/oksoko/releases/latest", headers={
            "Accept": "application/vnd.github+json", "User-Agent": "Oksoko-Updater",
        })
        self.assertNotIn("private-marker", self.cache.read_text())
        self.assertEqual(updates.get_update_status(self.paths), report)
        self.release.assert_called_once()
        self.response.status = 503
        self.assertEqual(updates.get_update_status(self.paths, refresh=True)["status"], "unknown")
        self.assertEqual(updates.get_update_status(self.paths), report)

    def test_public_release_fields_are_strict(self):
        for document in (
            release_document("0.10.0-rc.1"), release_document("00.10.0"), release_document("0.１０.0"),
            release_document("0.10.0", draft=True), release_document("0.10.0", prerelease=True),
            release_document("0.10.0", html_url="https://example.org/releases/tag/v0.10.0"),
            release_document("0.10.0", tag_name="v0.10.0\n"), [],
        ):
            with self.subTest(document=document):
                self.response.read.return_value = json.dumps(document).encode()
                report = updates.get_update_status(self.paths, refresh=True)
                self.assertEqual(report["status"], "unknown")
                self.assertIsNone(report["release_url"])

    def test_equal_or_older_stable_release_reports_current(self):
        for version in (__version__, "0.0.0"):
            self.response.read.return_value = json.dumps(release_document(version)).encode()
            self.assertEqual(updates.get_update_status(self.paths, refresh=True)["status"], "current")

    def test_redirect_oversized_response_and_timeout_fail_open(self):
        self.response.status = 302
        self.assertEqual(updates.get_update_status(self.paths, refresh=True)["status"], "unknown")
        self.response.read.assert_not_called()
        self.response.status = 200
        self.response.read.return_value = b" " * (updates._RESPONSE_LIMIT + 1)
        self.assertEqual(updates.get_update_status(self.paths, refresh=True)["status"], "unknown")
        self.response.read.assert_called_once_with(updates._RESPONSE_LIMIT + 1)
        self.connection.request.side_effect = TimeoutError
        self.assertEqual(updates.get_update_status(self.paths, refresh=True)["status"], "unknown")

    def test_stalled_request_is_bounded_and_single_flight(self):
        started = threading.Event()
        finish = threading.Event()

        def stalled_request(endpoint):
            started.set()
            finish.wait(timeout=3)

        with patch("oksoko.updates._read_release", side_effect=stalled_request) as request:
            try:
                with patch("oksoko.updates._HTTP_TIMEOUT", 0.05):
                    self.assertEqual(updates.get_update_status(self.paths, refresh=True)["status"], "unknown")
                    self.assertTrue(started.wait(timeout=2))
                    self.assertEqual(updates.get_update_status(self.paths, refresh=True)["status"], "unknown")
                request.assert_called_once()
            finally:
                finish.set()
                if updates._REQUEST_LOCK.acquire(timeout=3):
                    updates._REQUEST_LOCK.release()

    def test_expired_and_malformed_cache_stay_offline(self):
        updates.get_update_status(self.paths, refresh=True)
        self.cache.write_text(json.dumps({"checked_at": 0, "latest_version": "0.10.0"}))
        self.assertEqual(updates.get_update_status(self.paths)["status"], "unknown")
        self.cache.write_bytes(b"[" * (updates._CACHE_LIMIT + 1))
        self.assertEqual(updates.get_update_status(self.paths)["status"], "unknown")
        self.release.assert_called_once()

    def test_managed_or_unverifiable_session_cannot_refresh_or_apply(self):
        for result in (True, StoreError("busy")):
            with self.subTest(result=result), patch("oksoko.updates.is_managed_worker_readonly") as guard:
                if isinstance(result, Exception):
                    guard.side_effect = result
                else:
                    guard.return_value = result
                self.assertEqual(updates.get_update_status(self.paths, refresh=True)["status"], "unknown")
                with self.assertRaises(updates.UpdateError):
                    updates.apply_update(self.paths, "999.0.0", confirm=True)
        self.release.assert_not_called()
        self.assertFalse(self.cache.exists())

    def test_cli_global_json_refresh_and_explicit_apply(self):
        engine = MagicMock(paths=self.paths)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["--json", "update", "check", "--refresh"], engine=engine), 0)
        self.assertEqual(json.loads(output.getvalue())["latest_version"], "0.10.0")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["update", "check"], engine=engine), 0)
        self.release.assert_called_once()
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(main(["update", "apply", "999.0.0"], engine=engine), 1)
        self.assertIn("--confirm", errors.getvalue())
        self.release.assert_called_once()

    def test_exact_release_request_rejects_a_different_release(self):
        with self.assertRaises(updates.UpdateError):
            updates.resolve_release("0.10.1")
        self.assertEqual(self.connection.request.call_args.args[1], "/repos/oksoko-ai/oksoko/releases/tags/v0.10.1")


@unittest.skipUnless(sys.platform in ("linux", "darwin") and os.geteuid() != 0
                     and shutil.which("git", path=os.defpath), "requires unprivileged POSIX source install and Git")
class SourceUpdateTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = self.root / "test 'home'"
        self.wrapper = self.home / ".local/bin/oksoko"
        self.wrapper.parent.mkdir(parents=True)
        for directory in (self.home, self.home / ".local", self.wrapper.parent):
            directory.chmod(0o700)
        self.source = Path(update_install.__file__).resolve().parents[1]
        self.original = update_install._wrapper_contents(Path(sys.executable).resolve(), self.source)
        self.wrapper.write_bytes(self.original)
        self.wrapper.chmod(0o755)
        self.paths = resolve_paths(self.root / "state-root")
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}, clear=True))
        self.enterContext(patch.object(sys, "argv", [str(self.wrapper)]))
        self.detect_service = update_install._service_managed
        self.service = self.enterContext(patch("oksoko.update_install._service_managed", return_value=False))
        self.release = self.enterContext(patch("oksoko.update_install.resolve_release", return_value="999.0.0"))
        self.git = shutil.which("git", path=os.defpath)
        self.upstream = self.root / "upstream"

    def git_run(self, *args):
        return subprocess.run([self.git, *args], cwd=self.upstream, check=True, capture_output=True, text=True,
                              env={"PATH": os.defpath, "HOME": str(self.home), "GIT_CONFIG_NOSYSTEM": "1"}).stdout.strip()

    def make_release(self, version="999.0.0", name="v999.0.0", *, annotated=True):
        if not self.upstream.exists():
            self.upstream.mkdir()
            (self.upstream / "src/oksoko").mkdir(parents=True)
            self.git_run("init", "--quiet", "--template=")
            self.git_run("config", "user.email", "test@example.invalid")
            self.git_run("config", "user.name", "Test")
        (self.upstream / "pyproject.toml").write_text(f'[project]\nname = "oksoko"\nversion = "{version}"\n')
        (self.upstream / "src/oksoko/__init__.py").write_text(f'__version__ = "{version}"\n')
        (self.upstream / "src/oksoko/cli.py").write_text(
            'from oksoko import __version__\ndef main():\n    print("oksoko " + __version__)\n'
        )
        self.git_run("add", ".")
        self.git_run("commit", "--quiet", "--allow-empty", "-m", "Local release fixture")
        if annotated:
            self.git_run("tag", "-a", name, "-m", name)
        else:
            self.git_run("tag", name)
        return self.git_run("rev-parse", "HEAD")

    def use_local_git_transport(self):
        popen = subprocess.Popen

        def local_transport(argv, **kwargs):
            args = [str(self.upstream) if arg == update_install._GIT_URL
                    else "protocol.file.allow=always" if arg == "protocol.https.allow=always"
                    else arg for arg in argv]
            return popen(args, **kwargs)

        return patch("oksoko.update_install.subprocess.Popen", side_effect=local_transport)

    def test_apply_keeps_previous_wrapper_and_launches_verified_tag(self):
        subprocess.run(
            ["bash", str(self.source.parent / "scripts/install.sh")], check=True, capture_output=True, timeout=10,
            env={
                "HOME": str(self.home), "OKSOKO_HOME": str(self.root / "installer-state"),
                "TMPDIR": str(self.root), "PATH": installer_path(self.root),
            },
        )
        self.assertEqual(self.wrapper.read_bytes(), self.original)
        commit = self.make_release()
        self.assertTrue(updates.get_update_status(self.paths)["apply_supported"])
        with self.use_local_git_transport(), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["--json", "update", "apply", "999.0.0", "--confirm"],
                                  engine=MagicMock(paths=self.paths)), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["commit"], commit)
        backup = Path(report["rollback_path"])
        self.assertEqual(backup.read_bytes(), self.original)
        self.assertEqual(self.wrapper.stat().st_mode & 0o777, 0o755)
        result = subprocess.run([str(self.wrapper), "--version"], check=True, capture_output=True, text=True)
        self.assertEqual(result.stdout, "oksoko 999.0.0\n")
        rollback = subprocess.run([str(backup), "--version"], check=True, capture_output=True, text=True)
        self.assertEqual(rollback.stdout, f"oksoko {__version__}\n")
        self.assertTrue((self.source / "oksoko/cli.py").exists())
        self.release.assert_called_once_with("999.0.0")

    def test_mutated_tag_and_wrong_version_leave_wrapper_intact(self):
        old_commit = self.make_release()
        old_tag = self.git_run("rev-parse", "refs/tags/v999.0.0")
        self.git_run("tag", "-d", "v999.0.0")
        self.make_release(version="998.0.0", annotated=False)
        storage = self.home / ".local/share/oksoko-updates"
        git = update_install._git

        def advertise_old_tag(binary, repo, *args, **kwargs):
            if args[0] == "ls-remote":
                return (f"{old_tag}\trefs/tags/v999.0.0\n{old_commit}\trefs/tags/v999.0.0^{{}}\n").encode()
            return git(binary, repo, *args, **kwargs)

        with self.use_local_git_transport():
            with patch("oksoko.update_install._git", side_effect=advertise_old_tag):
                with self.assertRaisesRegex(updates.UpdateError, "tag changed"):
                    updates.apply_update(self.paths, "999.0.0", confirm=True)
            with self.assertRaisesRegex(updates.UpdateError, "does not declare"):
                updates.apply_update(self.paths, "999.0.0", confirm=True)
        self.assertEqual(self.wrapper.read_bytes(), self.original)
        self.assertEqual(list(storage.iterdir()), [])

    def test_wrapper_replaced_while_staging_is_preserved(self):
        self.make_release(annotated=False)
        foreign = b"#!/bin/sh\nexit 0\n"
        stage_source = update_install._stage_source

        def replace_after_staging(*args):
            commit = stage_source(*args)
            replacement = self.wrapper.with_name("replacement")
            replacement.write_bytes(foreign)
            replacement.chmod(0o755)
            os.replace(replacement, self.wrapper)
            return commit

        with self.use_local_git_transport(), patch("oksoko.update_install._stage_source", side_effect=replace_after_staging):
            with self.assertRaisesRegex(updates.UpdateError, "wrapper changed"):
                updates.apply_update(self.paths, "999.0.0", confirm=True)
        self.assertEqual(self.wrapper.read_bytes(), foreign)

    def blocker(self):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["--json", "update", "check"]), 0)
        return json.loads(output.getvalue())["apply_blocker"]

    def test_directory_open_to_a_group_names_the_command_that_fixes_it(self):
        (self.home / ".local/share").mkdir(mode=0o700)
        for name in (".local", ".local/share"):
            (self.home / name).chmod(0o775)
        self.assertFalse(updates.get_update_status(self.paths)["apply_supported"])
        fix = "chmod go-w ~/.local && chmod go-w ~/.local/share"
        with self.assertRaisesRegex(updates.UpdateError, fix):
            updates.apply_update(self.paths, "999.0.0", confirm=True)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["update", "check"]), 0)
        self.assertIn(fix, output.getvalue())
        self.assertNotIn("package manager", output.getvalue())
        self.assertIn(fix, self.blocker())
        self.assertEqual((self.home / ".local").stat().st_mode & 0o777, 0o775)
        # Only the owner can use chmod. For everybody else the ownership comes first.
        owner = (self.home / ".local").stat().st_uid
        with patch("oksoko.update_install.os.geteuid", return_value=owner + 1):
            hint = update_install.permission_hint()
        self.assertRegex(hint, "Another account owns .*~/.local, .*~/.local/share. Make your account the owner")
        self.assertNotIn("chmod", hint)
        linked = self.home.with_name("linked-home")
        linked.symlink_to(self.home)
        with patch.dict(os.environ, HOME=str(linked)), \
                patch("oksoko.update_install.Path.home", return_value=linked), \
                patch("oksoko.update_install.os.geteuid", return_value=owner + 1):
            self.assertIn("Another account owns ~, ~/.local", update_install.permission_hint(2))
        # A directory that cannot even be opened names the same remedy, and only then.
        for name in (".local", ".local/share"):
            (self.home / name).chmod(0o700)
        platform = type(update_install.get_platform())
        opened = platform.open_directory

        def closed(platform, path, *args, **kwargs):
            if str(path) == "bin":
                raise PermissionError(13, "Permission denied")
            return opened(platform, path, *args, **kwargs)

        with patch.object(platform, "open_directory", closed):
            self.assertIsNone(self.blocker())
            with patch("oksoko.update_install.permission_hint", return_value=" Another account owns ~/.local/bin."):
                self.assertIn("Another account owns ~/.local/bin", self.blocker())
            # A directory that is not on the way did not cause it.
            (self.home / ".local/share").chmod(0o777)
            self.assertIsNone(self.blocker())
            (self.home / ".local/share").chmod(0o700)
        self.release.assert_not_called()

        subprocess.run(["sh", "-c", fix], check=True, env={"PATH": os.defpath, "HOME": str(self.home)})
        self.assertTrue(updates.get_update_status(self.paths)["apply_supported"])
        self.assertIsNone(self.blocker())

    def test_a_missing_git_is_named(self):
        with patch("oksoko.update_install._find_git", return_value=None):
            self.assertFalse(updates.get_update_status(self.paths)["apply_supported"])
            self.assertEqual(self.blocker(), "Install system Git before applying an Oksoko update.")
            with self.assertRaisesRegex(updates.UpdateError, "Install system Git"):
                updates.apply_update(self.paths, "999.0.0", confirm=True)
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(["update", "check"]), 0)
            self.assertIn("Install system Git", output.getvalue())
            self.assertNotIn("package manager", output.getvalue())
            # Git does not help an installation of another kind.
            self.wrapper.write_bytes(b"#!/bin/sh\nexit 0\n")
            self.assertIsNone(self.blocker())

    def test_missing_git_precedes_directory_permission_hints(self):
        storage = self.home / ".local/share/oksoko-updates"
        storage.mkdir(parents=True)
        for directory in (storage, self.wrapper.parent):
            directory.chmod(0o775)
            with self.subTest(directory=directory.name), patch.object(update_install, "_find_git", return_value=None):
                with self.assertRaisesRegex(updates.UpdateError, "Install system Git") as caught:
                    updates.apply_update(self.paths, "999.0.0", confirm=True)
                self.assertEqual(self.blocker(), str(caught.exception))
            directory.chmod(0o700)
        self.release.assert_not_called()

    def test_macos_panel_service_blocks_updates(self):
        plist = self.home / "Library/LaunchAgents/io.oksoko.panel.plist"
        self.service.side_effect = self.detect_service
        with patch.object(os.path, "lexists", side_effect=lambda path: path == plist):
            self.assertFalse(updates.get_update_status(self.paths)["apply_supported"])
            with self.assertRaisesRegex(updates.UpdateError, "Service-managed"):
                updates.apply_update(self.paths, "999.0.0", confirm=True)
        self.release.assert_not_called()

    @unittest.skipIf(os.name == "nt", "uses a shell script in place of systemctl")
    def test_a_panel_unit_under_the_xdg_directory_of_the_installation_blocks_updates(self):
        other = self.root / "other"
        # The installation ran without the variable, and the update runs with it.
        for variable, directory in (("XDG_CONFIG_HOME", self.home / ".config"),
                                    ("XDG_DATA_HOME", self.home / ".local/share")):
            unit = directory / "systemd/user/oksoko-panel.service"
            unit.parent.mkdir(parents=True)
            unit.touch()
            with self.subTest(variable=variable), patch.dict(os.environ, {variable: str(other)}):
                self.assertTrue(self.detect_service(self.home, self.source))
            unit.unlink()
        # The other way round, only the user manager knows the unit.
        fake = self.root / "fake bin"
        fake.mkdir()
        log = self.root / "systemctl.log"
        systemctl = fake / "systemctl"
        systemctl.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> {shlex.quote(str(log))}\n'
                             'printf "%s" "$FAKE_ANSWER"\nexit "$FAKE_STATUS"\n')
        systemctl.chmod(0o755)
        answer = f"\n\n{other}/systemd/user/oksoko-panel.service\n"
        for status, output, expected in ((0, answer, True), (0, "\n\n\n", False), (1, answer, False)):
            with self.subTest(status=status, output=output), patch.dict(os.environ, {
                    "PATH": str(fake), "FAKE_ANSWER": output, "FAKE_STATUS": str(status)}):
                self.assertEqual(self.detect_service(self.home, self.source), expected)
        self.assertEqual(log.read_text().splitlines(), [
            "--user show --property=FragmentPath --value oksoko.service oksoko-bot.service oksoko-panel.service"] * 3)

    def test_service_and_foreign_wrappers_cannot_contact_release_endpoint(self):
        unit = self.home / ".config/systemd/user/oksoko-panel.service"
        unit.parent.mkdir(parents=True)
        unit.touch()
        self.service.side_effect = self.detect_service
        self.assertFalse(updates.get_update_status(self.paths)["apply_supported"])
        with self.assertRaisesRegex(updates.UpdateError, "Service-managed"):
            updates.apply_update(self.paths, "999.0.0", confirm=True)
        self.service.side_effect = None
        foreign = self.original + b"# foreign modification\n"
        self.wrapper.write_bytes(foreign)
        with self.assertRaisesRegex(updates.UpdateError, "wrapper"):
            updates.apply_update(self.paths, "999.0.0", confirm=True)
        self.assertEqual(self.wrapper.read_bytes(), foreign)
        self.release.assert_not_called()

    def test_desktop_data_wrapper_is_supported_preserved_and_validated(self):
        desktop_data = str(self.root / "custom data")
        wrapped = update_install._wrapper_contents(
            Path(sys.executable).resolve(), self.source, desktop_data=desktop_data,
        )
        self.wrapper.write_bytes(wrapped)
        self.wrapper.chmod(0o755)
        self.make_release()
        self.assertTrue(updates.get_update_status(self.paths)["apply_supported"])
        with self.use_local_git_transport():
            report = updates.apply_update(self.paths, "999.0.0", confirm=True)
        expected_line = f"# OKSOKO-DESKTOP-DATA={json.dumps(desktop_data)}"
        self.assertEqual(self.wrapper.read_text().splitlines()[2], expected_line)
        self.assertEqual(Path(report["rollback_path"]).read_bytes(), wrapped)

        base_lines = self.original.decode("utf-8").splitlines()
        for raw in ("{", "123", json.dumps("relative/path"), json.dumps("/bad\npath"),
                    json.dumps("/bad\rpath"), json.dumps("/bad\x00path")):
            with self.subTest(raw=raw):
                bad = "\n".join([*base_lines[:2], f"# OKSOKO-DESKTOP-DATA={raw}", *base_lines[2:]]) + "\n"
                self.wrapper.write_text(bad, encoding="utf-8")
                self.wrapper.chmod(0o755)
                self.assertFalse(updates.get_update_status(self.paths)["apply_supported"])
                with self.assertRaisesRegex(updates.UpdateError, "wrapper|desktop data"):
                    updates.apply_update(self.paths, "999.0.0", confirm=True)

    def test_symlink_and_nonwrapper_invocation_are_refused(self):
        with patch.object(sys, "argv", ["/usr/local/bin/oksoko"]):
            with self.assertRaisesRegex(updates.UpdateError, "Run update apply through"):
                updates.apply_update(self.paths, "999.0.0", confirm=True)
        old = self.wrapper.with_name("old")
        self.wrapper.rename(old)
        self.wrapper.symlink_to(old)
        with self.assertRaisesRegex(updates.UpdateError, "verify the installed"):
            updates.apply_update(self.paths, "999.0.0", confirm=True)
        self.assertTrue(self.wrapper.is_symlink())
        self.release.assert_not_called()
