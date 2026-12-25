import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters import context as native_context
from oksoko.adapters.context import NativeContext, ProviderContextError


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux Codex standalone layout")
class CodexPackageContextTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cwd = self.root / "project"
        self.cwd.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        package = self.root / "package"
        self.binary = package / "bin" / "codex"
        self.binary.parent.mkdir(parents=True)
        self.write_executable(self.binary)
        self.write_executable(self.binary.with_name("codex-exec-server"))
        self.helper = self.binary.with_name("codex-code-mode-host")
        self.marker = package / "codex-package.json"

        stamp = native_context._stamp

        def fixture_stamp(path, *, identity_only=False):
            if path.is_relative_to("/etc/codex") or (path.name == ".codex" and not path.is_relative_to(self.root)):
                return None
            return stamp(path, identity_only=identity_only)

        self.enterContext(patch.object(native_context, "_stamp", side_effect=fixture_stamp))

    @staticmethod
    def write_executable(path, body=b"synthetic executable\n"):
        path.write_bytes(body)
        path.chmod(0o755)

    def write_manifest(self, **overrides):
        manifest = {
            "layoutVersion": 1,
            "entrypoint": "bin/codex",
            "version": "0.179.0",
            "variant": "codex",
            "execServer": "bin/codex-exec-server",
        }
        self.marker.write_text(json.dumps(manifest | overrides), encoding="utf-8")

    def capture(self, *, binary=None, profile="default"):
        return NativeContext.capture(
            "codex", self.cwd, str(binary or self.binary),
            {"HOME": str(self.home), "CODEX_HOME": str(self.root / profile)},
        )

    def test_known_packages_resolve_through_executable_symlink(self):
        self.write_executable(self.helper)
        alias = self.root / "codex"
        alias.symlink_to(self.binary)
        for version in ("0.172.0", "0.179.0", "0.180.0"):
            with self.subTest(version=version):
                self.write_manifest(version=version)
                context = self.capture(binary=alias)
                self.assertEqual(context.binary, str(alias))
                context.verify()

    def test_known_package_requires_an_executable_regular_helper(self):
        self.write_manifest()
        with self.assertRaisesRegex(ProviderContextError, "codex-code-mode-host"):
            self.capture()

        self.helper.write_bytes(b"non-executable fixture")
        with self.assertRaisesRegex(ProviderContextError, "codex-code-mode-host"):
            self.capture()
        self.helper.unlink()

        self.helper.mkdir(mode=0o755)
        with self.assertRaisesRegex(ProviderContextError, "codex-code-mode-host"):
            self.capture()
        self.helper.rmdir()

        self.helper.symlink_to(self.root / "missing")
        with self.assertRaisesRegex(ProviderContextError, "codex-code-mode-host"):
            self.capture()
        self.helper.unlink()

        # A link counts if it leads to an executable file.
        self.helper.symlink_to(self.binary)
        self.capture().verify()

    def test_same_version_replacements_invalidate_all_shared_profiles(self):
        self.write_manifest()
        self.write_executable(self.helper)
        for path in (self.helper, self.marker):
            with self.subTest(path=path.name):
                profiles = ("first-profile", "second-profile")
                contexts = [self.capture(profile=profile) for profile in profiles]
                replacement = path.with_name("replacement")
                replacement.write_bytes(path.read_bytes())
                replacement.chmod(path.stat().st_mode & 0o777)
                replacement.replace(path)
                for profile, context in zip(profiles, contexts):
                    with self.assertRaisesRegex(ProviderContextError, "changed before launch"):
                        context.verify()
                    self.assertNotEqual(context.account_context, self.capture(profile=profile).account_context)

    def test_plain_binaries_wrappers_and_other_layouts_do_not_require_helper(self):
        self.capture().verify()
        for overrides in ({"layoutVersion": 2}, {"version": "0.999.0"}, {"variant": "other"}):
            with self.subTest(overrides=overrides):
                self.write_manifest(**overrides)
                self.capture().verify()

        self.write_manifest()
        wrapper = self.marker.parent / "codex"
        self.write_executable(wrapper, b"#!/bin/sh\nexit 0\n")
        self.capture(binary=wrapper).verify()
