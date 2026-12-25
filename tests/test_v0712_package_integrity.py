import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters import context as native_context
from oksoko.adapters.context import NativeContext, ProviderContextError


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux Codex standalone layout")
class CodexPackageIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.package = self.root / "package"
        self.binary = self.package / "bin/codex"
        self.cwd = self.root / "project"
        self.cwd.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        members = (
            "bin/codex", "bin/codex-code-mode-host", "bin/codex-exec-server",
            "codex-path/rg", "codex-resources/bwrap",
        )
        self.contents = {member: f"Synthetic {member}\n".encode() for member in members}
        for member, content in self.contents.items():
            path = self.package / member
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(content)
            path.chmod(0o755)
        pins = {member: hashlib.sha256(content).hexdigest() for member, content in self.contents.items()}
        self.enterContext(patch.object(native_context, "_CODEX_PACKAGE_HASHES", {
            "0.172.0": pins, "0.179.0": pins,
        }))
        self.marker = self.package / "codex-package.json"
        self.manifest = {
            "layoutVersion": 1, "version": "0.179.0", "variant": "codex",
            "target": "x86_64-unknown-linux-musl", "entrypoint": "bin/codex",
            "execServer": "bin/codex-exec-server", "resourcesDir": "codex-resources", "pathDir": "codex-path",
        }
        self.write_manifest()

        stamp = native_context._stamp

        def fixture_stamp(path, *, identity_only=False):
            if path.is_relative_to("/etc/codex") or (path.name == ".codex" and not path.is_relative_to(self.root)):
                return None
            return stamp(path, identity_only=identity_only)

        self.enterContext(patch.object(native_context, "_stamp", side_effect=fixture_stamp))

    def write_manifest(self, **overrides):
        self.marker.write_text(json.dumps(self.manifest | overrides), encoding="utf-8")

    def capture(self, *, binary=None, profile="default"):
        return NativeContext.capture(
            "codex", self.cwd, str(binary or self.binary),
            {"HOME": str(self.home), "CODEX_HOME": str(self.root / profile)},
        )

    def test_required_members_reject_missing_nonexecutable_and_changed_files(self):
        for member, content in self.contents.items():
            path = self.package / member
            for defect in ("missing", "nonexecutable", "changed"):
                with self.subTest(member=member, defect=defect):
                    try:
                        if defect == "missing":
                            path.unlink()
                        elif defect == "nonexecutable":
                            path.chmod(0o644)
                        else:
                            path.write_bytes(content.lower())
                        with self.assertRaises(ProviderContextError):
                            self.capture()
                    finally:
                        path.write_bytes(content)
                        path.chmod(0o755)

    def test_required_members_reject_symlinks_even_with_matching_contents(self):
        for member in self.contents:
            with self.subTest(member=member):
                path = self.package / member
                displaced = self.root / path.name
                path.rename(displaced)
                path.symlink_to(displaced)
                try:
                    with self.assertRaises(ProviderContextError):
                        self.capture()
                finally:
                    path.unlink()
                    displaced.rename(path)

    def test_a_linked_member_directory_is_checked_behind_its_link(self):
        for name, member in (("bin", None), ("codex-path", "rg"), ("codex-resources", "bwrap")):
            with self.subTest(directory=name):
                path = self.package / name
                displaced = self.root / name
                path.rename(displaced)
                path.symlink_to(displaced, target_is_directory=True)
                try:
                    if member is None:  # The executable must lie in the package itself.
                        with self.assertRaises(ProviderContextError):
                            self.capture()
                        continue
                    context = self.capture()
                    context.verify()
                    content = (displaced / member).read_bytes()
                    (displaced / member).write_bytes(content.lower())
                    with self.assertRaisesRegex(ProviderContextError, "changed before launch"):
                        context.verify()
                    with self.assertRaisesRegex(ProviderContextError, f"cannot verify {name}/{member}"):
                        self.capture()
                    (displaced / member).write_bytes(content)
                    # The same content behind another link target is another installation.
                    context = self.capture()
                    copy = self.root / "copy"
                    shutil.copytree(displaced, copy)
                    path.unlink()
                    path.symlink_to(copy, target_is_directory=True)
                    with self.assertRaisesRegex(ProviderContextError, "changed before launch"):
                        context.verify()
                    self.capture().verify()
                    shutil.rmtree(copy)
                    with self.assertRaisesRegex(ProviderContextError, "cannot verify"):
                        self.capture()
                finally:
                    path.unlink()
                    displaced.rename(path)

    def test_shared_contexts_and_fresh_capture_reject_changed_cached_member(self):
        alias = self.root / "codex"
        alias.symlink_to(self.binary)
        self.write_manifest(version="0.172.0")
        first = self.capture(binary=alias, profile="first")
        with patch.object(native_context.os, "open", wraps=os.open) as open_file:
            second = self.capture(binary=alias, profile="second")
        member_names = {Path(member).name for member in self.contents}
        self.assertFalse(any(call.args[0] in member_names for call in open_file.call_args_list))
        helper = self.package / "codex-path/rg"
        before = helper.stat()
        helper.write_bytes(self.contents["codex-path/rg"].lower())
        os.utime(helper, ns=(before.st_atime_ns, before.st_mtime_ns))
        for context in (first, second):
            with self.assertRaisesRegex(ProviderContextError, "changed before launch"):
                context.verify()
        with self.assertRaisesRegex(ProviderContextError, "codex-path/rg"):
            self.capture(binary=alias)

    def test_oversized_member_is_rejected_before_opening(self):
        with (self.package / "codex-resources/bwrap").open("r+b") as stream:
            stream.truncate(5 << 20)
        with patch.object(native_context.os, "open", wraps=os.open) as open_file:
            with self.assertRaisesRegex(ProviderContextError, "codex-resources/bwrap"):
                self.capture()
        self.assertFalse(any(call.args[0] == "bwrap" for call in open_file.call_args_list))

    def test_member_replaced_during_read_is_rejected(self):
        helper = self.package / "codex-path/rg"
        replacement = self.package / "codex-path/replacement"
        replacement.write_bytes(helper.read_bytes())
        replacement.chmod(0o755)
        original_fstat = os.fstat
        before = helper.stat()
        helper_checks = 0

        def replace_before_final_stamp(fd):
            nonlocal helper_checks
            info = original_fstat(fd)
            if (info.st_dev, info.st_ino) == (before.st_dev, before.st_ino):
                helper_checks += 1
                if helper_checks == 2:
                    replacement.replace(helper)
            return info

        with patch.object(native_context.os, "fstat", side_effect=replace_before_final_stamp):
            with self.assertRaisesRegex(ProviderContextError, "codex-path/rg"):
                self.capture()
        self.assertFalse(replacement.exists())
        self.capture().verify()

    def test_other_target_keeps_existing_helper_check(self):
        self.write_manifest(target="aarch64-unknown-linux-musl")
        (self.package / "codex-path/rg").unlink()
        self.capture().verify()
        (self.package / "bin/codex-code-mode-host").unlink()
        with self.assertRaisesRegex(ProviderContextError, "codex-code-mode-host"):
            self.capture()
