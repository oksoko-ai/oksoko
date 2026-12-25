"""Provider package layouts, launch binding and per-installation evidence."""

import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import patch

import test_v087_source_receipts as council_fixture
from oksoko import cli, onboarding
from oksoko import platform as platform_module
from oksoko.adapters import base as adapter_base
from oksoko.adapters import context as native_context
from oksoko.adapters import install_layout
from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.base import RunResult
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.context import NativeContext, ProviderContextError
from oksoko.adapters.grok import GrokAdapter
from oksoko.adapters import install_fingerprint
from oksoko.adapters.install_fingerprint import InstalledFiles, install_identity
from oksoko.adapters.install_layout import describe_install
from oksoko.adapters.registry import AdapterRegistry
from oksoko.council_sources import required_reads
from oksoko.install_evidence import MANAGED_RUN, SOURCE_READ_RECEIPT, InstallEvidence
from oksoko.models import TaskStatus
from oksoko.platform import detect_platform, get_platform

# Manifests copied from the published 0.180.0 archives. The npm package declares no exec server.
STANDALONE = {"layoutVersion": 1, "version": "0.180.0", "target": "x86_64-unknown-linux-musl", "variant": "codex",
              "entrypoint": "bin/codex", "execServer": "bin/codex-exec-server",
              "resourcesDir": "codex-resources", "pathDir": "codex-path"}
FUTURE = "0.999.0"


class LayoutCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def executable(self, path, body="#!/bin/sh\nexit 0\n"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def manifest(self, path, **values):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(values), encoding="utf-8")
        return path

    def codex_package(self, root, *, suffix="", without=(), **changes):
        manifest = STANDALONE | {"entrypoint": f"bin/codex{suffix}", "execServer": f"bin/codex-exec-server{suffix}"}
        manifest = {key: value for key, value in (manifest | changes).items() if key not in without}
        for name in ("codex", "codex-code-mode-host", "codex-exec-server"):
            if name != "codex-exec-server" or "execServer" in manifest:
                self.executable(root / "bin" / f"{name}{suffix}")
        self.executable(root / "codex-path" / f"rg{suffix}")
        self.executable(root / "codex-resources" / "helper")
        self.manifest(root / "codex-package.json", **manifest)
        return root / "bin" / f"codex{suffix}"

    def codex_npm(self, *, nested=False, **changes):
        """Build the installed form of `@openai/codex` for this machine."""
        modules = self.root / "lib" / "node_modules"
        root = modules / "@openai" / "codex"
        self.manifest(root / "package.json", name="@openai/codex", version="0.180.0")
        entry = self.executable(root / "bin" / "codex.js", "#!/usr/bin/env node\n")
        holder = root / "node_modules" if nested else modules
        package = holder / "@openai" / "codex-linux-x64"
        self.manifest(package / "package.json", name="@openai/codex", version="0.180.0-linux-x64")
        native = self.codex_package(package / "vendor" / "x86_64-unknown-linux-musl", without=("execServer",), **changes)
        return entry, native

    def linux_x64(self):
        self.enterContext(patch.object(install_layout.sys, "platform", "linux"))
        self.enterContext(patch.object(install_layout.host_platform, "machine", return_value="x86_64"))
        # The Node of the test machine must not decide.
        self.node = self.enterContext(patch.object(install_layout, "_node_architecture", return_value=None))


class InstallLayoutTests(LayoutCase):
    def names(self, paths):
        return {path.name for path in paths}

    def test_standalone_packages_of_every_published_target(self):
        for target, suffix in (("x86_64-unknown-linux-musl", ""), ("aarch64-unknown-linux-musl", ""),
                               ("aarch64-apple-darwin", ""), ("x86_64-apple-darwin", ""),
                               ("x86_64-pc-windows-msvc", ".exe")):
            with self.subTest(target=target):
                entry = self.codex_package(self.root / target, suffix=suffix, target=target)
                layout = describe_install("codex", entry)
                self.assertEqual(layout.kind, "codex_package")
                self.assertEqual(self.names(layout.required),
                                 {f"codex-exec-server{suffix}", f"codex-code-mode-host{suffix}"})
                self.assertEqual(self.names(layout.watched), {"codex-package.json", f"rg{suffix}", "helper"})
                self.assertEqual(self.names(layout.directories), {"bin", "codex-path", "codex-resources"})

    def test_a_new_version_needs_what_it_declares_and_watches_the_rest(self):
        entry = self.codex_package(self.root / "p", version=FUTURE)
        layout = describe_install("codex", entry)
        self.assertEqual(self.names(layout.required), {"codex-exec-server"})
        self.assertIn("codex-code-mode-host", self.names(layout.watched))
        entry.with_name("codex-code-mode-host").unlink()
        self.assertIn("codex-code-mode-host", self.names(describe_install("codex", entry).watched))

    def test_unknown_manifests_add_no_requirement(self):
        cases = {"layoutVersion": 2}, {"variant": "other"}
        for index, changes in enumerate(cases):
            with self.subTest(changes=changes):
                entry = self.codex_package(self.root / str(index), **changes)
                layout = describe_install("codex", entry)
                self.assertEqual((layout.kind, layout.required), ("unrecognized_package", ()))
                # Its files are not known, so a run proves nothing about them.
                self.assertIsNone(install_identity("codex", "one", entry))

    def test_a_damaged_manifest_still_needs_the_helpers(self):
        def check(entry, helpers):
            layout = describe_install("codex", entry)
            self.assertEqual((layout.kind, self.names(layout.required)), ("unrecognized_package", helpers))

        both = {"codex-code-mode-host", "codex-exec-server"}
        cases = ({"layoutVersion": True}, {"layoutVersion": "1"}, {"layoutVersion": 0}, {"layoutVersion": -1}, {"variant": None},
                 {"variant": ""}, {"entrypoint": "../bin/codex"},
                 {"entrypoint": 7}, {"entrypoint": "bin/other"}, {"execServer": "/bin/sh"}, {"execServer": "..\\x"}, {"pathDir": "../outside"},
                 {"resourcesDir": 7}, {"version": None}, {"version": []}, {"version": "latest"}, {"version": "0.180"})
        for index, changes in enumerate(cases):
            with self.subTest(changes=changes):
                check(self.codex_package(self.root / str(index), **changes), both)
        entry = self.codex_package(self.root / "broken")
        vendor = self.root / "npm" / "vendor" / "x86_64-unknown-linux-musl"
        self.manifest(self.root / "npm" / "package.json", name="@openai/codex", version="0.180.0")
        native = self.codex_package(vendor, without=("execServer",))
        repeated = (vendor / "codex-package.json").read_text().replace("{", '{"variant": "other", ', 1)
        for body in ("not json", "[]", "{}", "x" * (300 * 1024), repeated, None):
            with self.subTest(body=body and body[:10]):
                for path in (self.root / "broken", vendor):
                    # The directories beside bin/ still show what a lost manifest described.
                    (path / "codex-package.json").write_text(body) if body else (path / "codex-package.json").unlink()
                check(entry, both)
                check(native, {"codex-code-mode-host"})  # The npm packages come without an exec server.
        marker = self.root / "broken" / "codex-package.json"
        shutil.rmtree(marker.parent / "codex-path")
        check(entry, both)
        # Older releases have the directory beside the executable and never had a manifest.
        older = self.executable(self.root / "0.130.0" / "codex")
        self.executable(older.with_name("codex-resources") / "bwrap")
        self.assertEqual(describe_install("codex", older).kind, "single_file")
        marker.mkdir()
        check(entry, both)
        if os.name != "nt":
            marker.rmdir()
            for target in (self.root / "missing", self.root / "0" / "codex-package.json"):
                with self.subTest(target=target.name):
                    marker.symlink_to(target)
                    check(entry, both)
                    marker.unlink()
            marker.write_text("not json")
        if os.name != "nt":
            entry.with_name("codex-code-mode-host").unlink()
            with self.assertRaisesRegex(ProviderContextError, "requires an executable regular codex-code-mode-host. Reinstall or update"):
                native_context._pin_install_layout("codex", entry, {}, {})

    def test_the_npm_manifest_belongs_to_a_native_executable_started_directly(self):
        _, native = self.codex_npm()
        manifest = native.parents[3] / "package.json"
        self.assertIn(manifest, describe_install("codex", native).watched)
        before = install_identity("codex", "one", native)
        self.manifest(manifest, name="@openai/codex", version="0.180.0-linux-x64", changed=True)
        self.assertNotEqual(install_identity("codex", "one", native), before)

    def test_a_malformed_version_is_not_an_error(self):
        for version in ([], {}, None, 7, True):
            with self.subTest(version=version):
                entry = self.codex_package(self.root / repr(version), version=version)
                self.assertEqual(describe_install("codex", entry).kind, "unrecognized_package")
                self.assertIsNone(install_identity("codex", "one", entry))  # The run leaves no evidence.

    @unittest.skipIf(os.name == "nt", "needs symbolic links")
    def test_a_linked_resource_directory_counts_with_its_target(self):
        entry = self.codex_package(self.root / "package", version="0.181.0")
        resources, moved = self.root / "package" / "codex-resources", self.root / "package" / "moved"
        shutil.rmtree(resources, ignore_errors=True)
        moved.mkdir()
        (moved / "data.bin").write_bytes(b"data")
        resources.symlink_to(moved)
        files, directories = {}, {}
        layout = native_context._pin_install_layout("codex", entry, files, directories)
        self.assertIn(moved, directories)
        self.assertLessEqual({resources, moved / "data.bin"}, files.keys())
        before = install_identity("codex", "one", entry)
        (moved / "data.bin").write_bytes(b"other data")
        self.assertNotEqual(install_identity("codex", "one", entry), before)
        # Another target is another installation, and a link to nowhere is a broken one.
        other = self.root / "package" / "other"
        shutil.copytree(moved, other)
        resources.unlink()
        resources.symlink_to(other)
        self.assertNotEqual(describe_install("codex", entry), layout)
        shutil.rmtree(other)
        with self.assertRaisesRegex(ProviderContextError, "directory cannot be verified"):
            native_context._pin_install_layout("codex", entry, {}, {})

    def test_npm_codex_finds_the_native_package_like_node_does(self):
        self.linux_x64()
        for nested in (False, True):
            with self.subTest(nested=nested):
                entry, native = self.codex_npm(nested=nested)
                layout = describe_install("codex", entry)
                self.assertEqual(layout.kind, "codex_npm_package")
                self.assertEqual(layout.required[0], native)
                # The npm package has no exec server, so none is expected.
                self.assertEqual(self.names(layout.required), {"codex", "codex-code-mode-host"})
                self.assertIn(entry.parent.parent / "package.json", layout.watched)
                self.assertIn(native.parents[3] / "package.json", layout.watched)
        # An unknown manifest inside the npm package is watched and adds no requirement. Older packages have none.
        marker = native.parent.parent / "codex-package.json"
        marker.unlink()
        for name in ("codex-path", "codex-resources"):
            shutil.rmtree(marker.with_name(name))
        self.assertEqual(describe_install("codex", entry).required, (native,))
        marker.write_text('{"layoutVersion": 2, "variant": "codex"}')
        layout = describe_install("codex", entry)
        self.assertEqual((layout.kind, layout.required), ("codex_npm_package", (native,)))
        self.assertIn(marker, layout.watched)
        self.assertIn("codex-exec-server", self.names(layout.watched))
        # Older packages keep the executable in another directory. Without either one the package is broken.
        older = native.parent.parent / "codex" / "codex"
        older.parent.mkdir()
        native.replace(older)
        self.assertEqual(describe_install("codex", entry).required, (older,))
        older.unlink()
        self.assertEqual(describe_install("codex", entry).required, (native,))
        # Node can run under another architecture than Python, so the installed package decides.
        for machine in ("aarch64", "riscv64"):
            with patch.object(install_layout.host_platform, "machine", return_value=machine):
                self.assertEqual(describe_install("codex", entry).required, (native,))
        with patch.object(install_layout.sys, "platform", "freebsd14"):
            self.assertEqual(describe_install("codex", entry).kind, "npm_package")

    def test_npm_codex_without_a_platform_package_needs_the_bundled_executable(self):
        self.linux_x64()
        entry, native = self.codex_npm()
        modules = self.root / "lib" / "node_modules"
        # A package in an outer node_modules directory is found too.
        (self.root / "node_modules" / "@openai").mkdir(parents=True)
        outer = (modules / "@openai" / "codex-linux-x64").rename(self.root / "node_modules" / "@openai" / "codex-linux-x64")
        self.assertEqual(describe_install("codex", entry).required[0], outer / native.relative_to(modules / "@openai" / "codex-linux-x64"))
        shutil.rmtree(outer)
        bundled = modules / "@openai" / "codex" / "vendor" / "x86_64-unknown-linux-musl" / "bin" / "codex"
        layout = describe_install("codex", entry)
        self.assertEqual((layout.kind, layout.required), ("codex_npm_package", (bundled,)))
        if os.name != "nt":
            with self.assertRaisesRegex(ProviderContextError, "requires an executable regular codex"):
                native_context._pin_install_layout("codex", entry, {}, {})
        self.executable(bundled)
        self.assertEqual(describe_install("codex", entry).required, (bundled,))

    @unittest.skipIf(os.name == "nt" or hasattr(os, "geteuid") and os.geteuid() == 0, "needs POSIX permissions")
    def test_npm_codex_with_its_own_executable_does_not_need_the_directories_above(self):
        self.linux_x64()
        self.node.return_value = "x64"
        entry, _ = self.codex_npm()
        shutil.rmtree(self.root / "lib" / "node_modules" / "@openai" / "codex-linux-x64")
        outer = self.root / "node_modules" / "@openai"
        outer.mkdir(parents=True)
        bundled = entry.parents[1] / "vendor" / "x86_64-unknown-linux-musl" / "bin" / "codex"
        for directory in (outer, outer.parent):
            directory.chmod(0)
            self.addCleanup(directory.chmod, 0o755)
            with self.subTest(directory=directory.name):
                with self.assertRaises(OSError):  # Node fails there too, and nothing else can start.
                    describe_install("codex", entry)
                self.executable(bundled)
                layout = describe_install("codex", entry)
                self.assertEqual((layout.kind, layout.natives, layout.complete), ("codex_npm_package", (bundled,), False))
                self.assertIsNone(install_identity("codex", "one", entry))
            bundled.unlink()
            directory.chmod(0o755)
        self.executable(bundled)
        self.assertIsNotNone(install_identity("codex", "one", entry))

    @unittest.skipIf(os.name == "nt", "links need a privilege on Windows")
    def test_npm_codex_with_a_linked_manifest_starts_without_evidence(self):
        self.linux_x64()
        entry, native = self.codex_npm()
        manifest = self.root / "lib" / "node_modules" / "@openai" / "codex-linux-x64" / "package.json"
        self.assertIsNotNone(install_identity("codex", "one", entry))
        target = manifest.replace(self.root / "stored-package.json")
        manifest.symlink_to(target)
        for described in (entry, native):
            with self.subTest(entry=described.name):
                layout = describe_install("codex", described)
                self.assertNotIn("codex-exec-server", self.names(layout.required))
                self.assertIn(target, layout.watched)
                self.assertFalse(layout.complete)
                self.assertIsNone(install_identity("codex", "one", described))
        hashes = {f"bin/{name}": sha256(native.with_name(name).read_bytes()).hexdigest()
                  for name in ("codex", "codex-code-mode-host")} | {"bin/codex-exec-server": "0" * 64}
        with patch.dict(native_context._CODEX_PACKAGE_HASHES, {"0.180.0": hashes}):
            native_context._pin_install_layout("codex", entry, {}, {})

    @unittest.skipIf(os.name == "nt", "links need a privilege on Windows")
    def test_a_package_link_that_changes_shows_in_the_pinned_files(self):
        self.linux_x64()
        entry, _ = self.codex_npm()
        package = self.root / "lib" / "node_modules" / "@openai" / "codex-linux-x64"
        stored = package.rename(self.root / "stored")
        shutil.copytree(stored, self.root / "other")
        package.symlink_to(stored)
        files, directories = {}, {}
        with patch.object(native_context, "_inspect_codex_package"):
            layout = native_context._pin_install_layout("codex", entry, files, directories)
        self.assertTrue(layout.complete)
        self.assertEqual([path for path, tag in files.items() if native_context._stamp(path) != tag], [])
        package.unlink()
        package.symlink_to(self.root / "other")
        # Every file of the earlier package is still in its place.
        self.assertEqual([path for path, tag in files.items() if native_context._stamp(path) != tag],
                         [package / "package.json"])

    @unittest.skipIf(os.name == "nt", "links need a privilege on Windows")
    def test_a_link_without_a_target_gives_no_evidence(self):
        self.linux_x64()
        entry, _ = self.codex_npm()
        modules = self.root / "lib" / "node_modules" / "@openai"
        self.assertIsNotNone(install_identity("codex", "one", entry))
        # Node looks here first. The link can get a target later.
        first = modules / "codex" / "node_modules" / "@openai" / "codex-linux-x64" / "package.json"
        first.parent.mkdir(parents=True)
        self.assertIsNotNone(install_identity("codex", "one", entry))
        first.symlink_to(self.root / "missing.json")
        self.assertFalse(describe_install("codex", entry).complete)
        self.assertIsNone(install_identity("codex", "one", entry))
        self.manifest(self.root / "missing.json", name="@openai/codex", version="0.180.0-linux-x64")
        self.assertNotEqual(describe_install("codex", entry).natives, ())

    def test_npm_codex_with_two_architectures_checks_both(self):
        self.linux_x64()
        entry, native = self.codex_npm()
        package = self.root / "lib" / "node_modules" / "@openai" / "codex-linux-arm64"
        self.manifest(package / "package.json", name="@openai/codex", version="0.180.0-linux-arm64")
        other = self.codex_package(package / "vendor" / "aarch64-unknown-linux-musl", without=("execServer",))
        for machine in ("x86_64", "aarch64"):
            with self.subTest(machine=machine), patch.object(install_layout.host_platform, "machine", return_value=machine):
                layout = describe_install("codex", entry)
                self.assertEqual(set(layout.natives), {native, other})
                self.assertLessEqual({native, other, other.with_name("codex-code-mode-host")}, set(layout.required))
        self.assertIsNotNone(install_identity("codex", "one", entry))
        # The Node behind a version manager is unknown. A package that cannot run must not stop one that can,
        # but it could be the one that Node selects, so this gives no evidence.
        host = other.with_name("codex-code-mode-host")
        for broken in (host, other):
            broken.unlink()
            with self.subTest(broken=broken.name):
                layout = describe_install("codex", entry)
                self.assertEqual((layout.natives, layout.complete), ((native,), False))
                self.assertIn(other, layout.watched)
                self.assertIsNone(install_identity("codex", "one", entry))
                with patch.object(native_context, "_inspect_codex_package"):
                    native_context._pin_install_layout("codex", entry, {}, {})
                self.node.return_value = "x64"
                self.assertIsNotNone(install_identity("codex", "one", entry))
                self.node.return_value = "arm64"
                self.assertIn(broken, describe_install("codex", entry).required)
                self.node.return_value = None
        native.unlink()
        self.assertLessEqual({native, other}, set(describe_install("codex", entry).required))

    def test_a_package_without_a_declared_directory_does_not_stop_the_other_one(self):
        self.linux_x64()
        entry, native = self.codex_npm()
        package = self.root / "lib" / "node_modules" / "@openai" / "codex-linux-arm64"
        self.manifest(package / "package.json", name="@openai/codex", version="0.180.0-linux-arm64")
        other = self.codex_package(package / "vendor" / "aarch64-unknown-linux-musl", without=("execServer",))
        shutil.rmtree(other.parents[1] / "codex-resources")
        # The Node is unclear, and only the first package can run.
        layout = describe_install("codex", entry)
        self.assertEqual((layout.natives, layout.complete), ((native,), False))
        self.assertNotIn(other, layout.required)
        with patch.object(native_context, "_inspect_codex_package"):
            native_context._pin_install_layout("codex", entry, {}, {})
        self.node.return_value = "arm64"
        self.assertIn(other, describe_install("codex", entry).required)

    def test_npm_codex_needs_the_package_for_the_installed_node(self):
        self.linux_x64()
        entry, native = self.codex_npm(version=FUTURE)
        vendor = entry.parent.parent / "vendor" / "aarch64-unknown-linux-musl" / "bin" / "codex"
        self.node.return_value = "x64"
        self.assertEqual(describe_install("codex", entry).natives, (native,))
        self.node.return_value = "arm64"
        layout = describe_install("codex", entry)
        self.assertEqual((layout.natives, layout.required), ((vendor,), (vendor,)))
        self.assertIn(native, layout.watched)
        if os.name != "nt":
            with self.assertRaisesRegex(ProviderContextError, "requires an executable regular codex"):
                native_context._pin_install_layout("codex", entry, {}, {})
        self.executable(vendor)
        before = install_identity("codex", "one", entry)
        native.unlink()  # The other architecture is not needed, but it still belongs to the installation.
        self.assertEqual(describe_install("codex", entry).required, (vendor,))
        if os.name != "nt":
            native_context._pin_install_layout("codex", entry, {}, {})
        self.assertNotEqual(install_identity("codex", "one", entry), before)

    def test_a_lost_npm_manifest_does_not_hide_the_missing_parts(self):
        self.linux_x64()
        entry, native = self.codex_npm(version=FUTURE)
        manifest = entry.parent.parent / "package.json"
        shim = self.executable(self.root / "lib" / "codex.cmd")
        for damage in (manifest.unlink, lambda: manifest.write_text("{"), lambda: self.manifest(manifest, version="1.0.0"),
                       lambda: self.manifest(manifest, name="@fixture/other", version="1.0.0")):
            damage()
            for launcher in (entry, shim):
                with self.subTest(launcher=launcher.name):
                    layout = describe_install("codex", launcher)
                    self.assertEqual((layout.kind, layout.natives), ("codex_npm_package", (native,)))
                    self.assertIn(manifest, layout.watched)
        native.unlink()
        if os.name != "nt":
            with self.assertRaisesRegex(ProviderContextError, "requires an executable regular codex"):
                native_context._pin_install_layout("codex", entry, {}, {})
        # A package in another directory describes itself.
        fork = self.executable(self.root / "lib" / "node_modules" / "@fixture" / "fork" / "bin" / "codex.js")
        self.manifest(fork.parent.parent / "package.json", name="@fixture/fork", version="1.0.0")
        self.assertEqual(describe_install("codex", fork).kind, "npm_package")
        shutil.rmtree(manifest.parent)
        self.assertEqual(describe_install("codex", shim).kind, "single_file")

    @unittest.skipIf(os.name == "nt", "needs symbolic links")
    def test_a_linked_npm_package_outside_node_modules_is_recognized(self):
        self.linux_x64()
        checkout, linked = self.root / "checkout", self.root / "lib/node_modules/@openai/codex"
        entry = self.executable(checkout / "bin/codex.js", "#!/usr/bin/env node\n")
        manifest = self.manifest(checkout / "package.json", name="@openai/codex", version=FUTURE)
        native = self.codex_package(checkout / "vendor/x86_64-unknown-linux-musl", version=FUTURE, without=("execServer",))
        linked.parent.mkdir(parents=True)
        linked.symlink_to(checkout)
        shim = self.executable(self.root / "lib/codex.cmd")
        for launcher in ((linked / "bin/codex.js").resolve(), shim):
            with self.subTest(launcher=launcher.name):
                layout = describe_install("codex", launcher)
                self.assertEqual((layout.kind, layout.natives, layout.complete), ("codex_npm_package", (native,), True))
                self.assertIn(manifest, layout.watched)
        self.assertIn(linked / "package.json", describe_install("codex", shim).watched)
        before = install_identity("codex", "one", linked / "bin/codex.js")
        self.executable(native.with_name("replacement")).replace(native.with_name("codex-code-mode-host"))
        self.assertNotIn(install_identity("codex", "one", linked / "bin/codex.js"), (None, before))
        native.unlink()
        with self.assertRaisesRegex(ProviderContextError, "requires an executable regular codex"):
            native_context._pin_install_layout("codex", entry, {}, {})
        # With a damaged manifest it is still the package, which needs its native executable, but gives no evidence.
        manifest.write_text("{")
        layout = describe_install("codex", entry)
        self.assertEqual((layout.kind, layout.natives, layout.complete), ("codex_npm_package", (native,), False))
        self.assertIn(manifest, layout.watched)
        with self.assertRaisesRegex(ProviderContextError, "requires an executable regular codex"):
            native_context._pin_install_layout("codex", entry, {}, {})
        # A script of the owner can have the same name. It is started, and that is no evidence either.
        for script in (lambda: self.manifest(manifest, name="@fixture/fork"), lambda: self.manifest(manifest, type="module"),
                       manifest.unlink):
            script()
            with self.subTest(manifest=manifest.read_text() if manifest.exists() else None):
                layout = describe_install("codex", entry)
                self.assertEqual((layout.kind, layout.required, layout.complete), ("unrecognized_package", (), False))
                self.assertIn(manifest, layout.watched)
                native_context._pin_install_layout("codex", entry, {}, {})
        claude = self.executable(self.root / "claude/bin/claude.exe")
        self.manifest(self.root / "claude/package.json", name="@anthropic-ai/claude-code", version="2.1.339")
        self.assertEqual(describe_install("claude", claude).kind, "npm_package")
        # A program in a directory that happens to be an npm package is still one file.
        self.manifest(self.root / "package.json", name="@fixture/home")
        self.assertEqual(describe_install("codex", self.executable(self.root / "tools/codex")).kind, "single_file")

    @unittest.skipIf(os.name == "nt" or hasattr(os, "geteuid") and os.geteuid() == 0, "needs POSIX permissions")
    def test_an_unreadable_package_for_the_other_architecture_does_not_stop_codex(self):
        self.linux_x64()
        entry, native = self.codex_npm()
        package = self.root / "lib" / "node_modules" / "@openai" / "codex-linux-arm64"
        self.manifest(package / "package.json", name="@openai/codex", version="0.180.0-linux-arm64")
        other = self.codex_package(package / "vendor" / "aarch64-unknown-linux-musl", without=("execServer",))
        self.assertIsNotNone(install_identity("codex", "one", entry))
        for directory, mode in ((package, 0), (package / "vendor", 0), (other.parent.parent, 0), (other.parent, 0o400),
                                (other.parent.parent / "codex-resources", 0o400)):
            directory.chmod(mode)
            self.addCleanup(directory.chmod, 0o755)
            for node in ("x64", None):
                self.node.return_value = node
                with self.subTest(directory=directory.name, node=node), \
                        patch.object(native_context, "_inspect_codex_package"):
                    layout = native_context._pin_install_layout("codex", entry, {}, {})
                    self.assertEqual((layout.natives, layout.complete), ((native,), False))
                    self.assertIsNone(install_identity("codex", "one", entry))
            self.node.return_value = "arm64"
            with self.subTest(directory=directory.name, node="arm64"), self.assertRaises((OSError, ProviderContextError)):
                native_context._pin_install_layout("codex", entry, {}, {})
            directory.chmod(0o755)
        self.node.return_value = "x64"
        self.assertIsNotNone(install_identity("codex", "one", entry))
        # A manifest that is there but cannot be read leaves the installation unproven too.
        for manifest in (other.parent.parent / "codex-package.json", package / "package.json",
                         entry.parent.parent / "package.json"):
            mode = manifest.stat().st_mode & 0o777
            manifest.chmod(0)
            with self.subTest(manifest=manifest.name):
                layout = describe_install("codex", entry)
                self.assertEqual((layout.natives, layout.complete), ((native,), False))
                self.assertIsNone(install_identity("codex", "one", entry))
            manifest.chmod(mode)
            self.assertIsNotNone(install_identity("codex", "one", entry))

    def test_an_npm_launcher_without_a_valid_manifest_is_checked_but_gives_no_evidence(self):
        self.linux_x64()
        entry, native = self.codex_npm()
        manifests = entry.parent.parent / "package.json", native.parents[3] / "package.json"
        self.assertNotEqual(*manifests)
        for manifest in manifests:
            original = manifest.read_bytes()
            self.assertIsNotNone(install_identity("codex", "one", entry))
            for content in (b"", b"{", b"[]", b'{"name": "@fixture/fork"}') if manifest == manifests[0] else (b"", b"{", b"[]"):
                manifest.write_bytes(content)
                with self.subTest(manifest=manifest, content=content):
                    layout = describe_install("codex", entry)
                    self.assertEqual((layout.natives, layout.complete), ((native,), False))
                    self.assertIn(manifest, layout.watched)
                    self.assertIsNone(install_identity("codex", "one", entry))
            manifest.write_bytes(original)
        marker = native.parents[1] / "codex-package.json"
        original = marker.read_bytes()
        for content in (b"", b"{", b"[]"):
            marker.write_bytes(content)
            with self.subTest(manifest=marker, content=content):
                self.assertFalse(describe_install("codex", entry).complete)
                self.assertIsNone(install_identity("codex", "one", entry))
        marker.write_bytes(original)
        self.assertIsNotNone(install_identity("codex", "one", entry))
        manifests[0].unlink()
        self.assertIsNone(install_identity("codex", "one", entry))
        native.unlink()
        with self.assertRaises(ProviderContextError):
            native_context._pin_install_layout("codex", entry, {}, {})

    def test_a_manifest_that_is_not_read_gives_no_evidence(self):
        entry = self.codex_package(self.root / "codex")
        manifest = entry.parent.parent / "codex-package.json"
        original = manifest.rename(self.root / "manifest.json")

        def link():
            manifest.symlink_to(original)

        def large():
            manifest.write_text(original.read_text() + " " * install_layout._MANIFEST_LIMIT)

        def damaged():
            manifest.write_text("{")

        for change in (large, manifest.mkdir, damaged, link):
            if change is link and os.name == "nt":  # Creating a link needs a privilege there.
                continue
            change()
            with self.subTest(change=change.__name__):
                # The helpers of the package are all there, so a launch stays possible.
                layout = native_context._pin_install_layout("codex", entry, {}, {})
                self.assertEqual((layout.kind, layout.complete), ("unrecognized_package", False))
                self.assertIsNone(install_identity("codex", "one", entry))
            manifest.rmdir() if manifest.is_dir() else manifest.unlink()

    def test_the_architecture_of_node_comes_from_its_executable(self):
        elf, mach = b"\x7fELF\x02\x01" + bytes(12), b"\xcf\xfa\xed\xfe"
        node = self.root / "node"
        for head, expected in ((elf + b"\x3e\x00", "x64"), (elf + b"\xb7\x00", "arm64"), (elf + b"\xf3\x00", None), (elf, None),
                               (mach + b"\x07\x00\x00\x01", "x64"), (mach + b"\x0c\x00\x00\x01", "arm64"),
                               (b"\xca\xfe\xba\xbe" + bytes(16), None), (b"#!/bin/sh\nexec node\n", None), (b"", None)):
            node.write_bytes(head + b"rest" if len(head) >= 8 and expected else head)
            os.truncate(node, install_layout._MIN_NODE_SIZE)  # Sparse, where the file system allows it.
            with self.subTest(head=head), patch.object(install_layout, "find_executable_on_path", return_value=str(node)):
                self.assertEqual(install_layout._node_architecture(), expected)
        # A version manager can put a native program of its own there. Its architecture says nothing about Node.
        node.write_bytes(elf + b"\xb7\x00")
        os.truncate(node, install_layout._MIN_NODE_SIZE - 1)
        with patch.object(install_layout, "find_executable_on_path", return_value=str(node)):
            self.assertIsNone(install_layout._node_architecture())
        node.write_bytes(elf + b"\x3e\x00")
        os.truncate(node, install_layout._MIN_NODE_SIZE)
        manager = self.root / "volta-shim"
        node.rename(manager)
        if os.name != "nt":
            node.symlink_to(manager)
            with patch.object(install_layout, "find_executable_on_path", return_value=str(node)):
                self.assertIsNone(install_layout._node_architecture())
        for missing in (None, str(self.root), str(self.root / "missing")):
            with patch.object(install_layout, "find_executable_on_path", return_value=missing):
                self.assertIsNone(install_layout._node_architecture())

    @unittest.skipIf(os.name == "nt", "Windows has no named pipes in directories")
    def test_a_pipe_named_node_does_not_hold_up_discovery(self):
        node = self.root / "node"
        os.mkfifo(node, 0o700)
        with patch.object(install_layout, "find_executable_on_path", return_value=str(node)):
            self.assertIsNone(install_layout._node_architecture())

    def test_only_npm_packages_come_without_the_exec_server(self):
        self.linux_x64()
        _, native = self.codex_npm()
        self.assertNotIn("codex-exec-server", self.names(describe_install("codex", native).required))
        for index, target in enumerate(("x86_64-unknown-linux-musl", "aarch64-apple-darwin")):
            entry = self.codex_package(self.root / str(index), without=("execServer",), target=target)
            with self.subTest(target=target):
                self.assertIn("codex-exec-server", self.names(describe_install("codex", entry).required))
                if os.name != "nt":
                    with self.assertRaisesRegex(ProviderContextError, "codex-exec-server"):
                        native_context._pin_install_layout("codex", entry, {}, {})
        if get_platform().os_family == "linux":
            entry = self.root / "0" / "bin" / "codex"
            with self.assertRaisesRegex(ProviderContextError, "cannot verify bin/codex"):
                native_context._inspect_codex_package(entry, entry, {}, {}, {})

            # With known content, a package that only does not declare its exec server is complete.
            def verified(_directory, _name, member, _expected):
                if (tag := native_context._stamp(entry.parent.parent / member)) is None:
                    raise ProviderContextError(f"Codex standalone package cannot verify {member}")
                return tag
            with patch.object(native_context, "_verify_codex_package_member", side_effect=verified):
                for member in ("codex-path/rg", "codex-resources/bwrap"):
                    self.executable(entry.parent.parent / member)
                with self.assertRaisesRegex(ProviderContextError, "cannot verify bin/codex-exec-server"):
                    native_context._inspect_codex_package(entry, entry, {}, {}, {})
                server = self.executable(entry.with_name("codex-exec-server"))
                files = {}
                native_context._inspect_codex_package(entry, entry, files, {}, {})
                self.assertIn(server, files)
                self.assertIn(server, native_context._pin_install_layout("codex", entry, files, {}).required)

    def test_a_package_that_is_too_large_to_follow_gives_no_evidence(self):
        entry = self.codex_package(self.root / "codex", version=FUTURE)
        resources = entry.parent.parent / "codex-resources"
        for number in range(5):
            (resources / f"empty-{number}").mkdir(parents=True)
        helper = self.executable(resources / "last" / "helper")
        # Directories do not use up the room for files.
        with patch.object(install_layout, "_MAX_SIDE_FILES", 5):
            layout = describe_install("codex", entry)
            self.assertTrue(layout.complete)
            self.assertIn(helper, layout.watched)
        self.assertIsNotNone(install_identity("codex", "one", entry))
        for limit, value in (("_MAX_SIDE_FILES", 0), ("_MAX_SIDE_DIRECTORIES", 5)):
            with self.subTest(limit=limit), patch.object(install_layout, limit, value):
                files, directories = {}, {}
                self.assertFalse(native_context._pin_install_layout("codex", entry, files, directories).complete)
                self.assertIsNone(install_identity("codex", "one", entry))
        if os.name != "nt" and os.geteuid():
            helper.parent.chmod(0)
            self.addCleanup(helper.parent.chmod, 0o700)
            self.assertFalse(describe_install("codex", entry).complete)

    @unittest.skipIf(os.name == "nt", "creating links needs a privilege on Windows")
    def test_nested_files_and_link_targets_belong_to_the_installation(self):
        entry = self.codex_package(self.root / "codex", version=FUTURE)
        package = entry.parent.parent
        voice = self.executable(package / "codex-resources" / "voice" / "bin" / "voice-host")
        first, second = self.executable(self.root / "first"), self.executable(self.root / "second")
        link = package / "codex-path" / "helper"
        link.symlink_to(first)
        (package / "codex-path" / "broken").symlink_to(self.root / "missing")
        shared = self.executable(self.root / "shared" / "deep" / "tool")
        (package / "codex-path" / "linked").symlink_to(self.root / "shared")
        (self.root / "shared" / "loop").symlink_to(package / "codex-path")
        self.assertLessEqual({voice, link, first, package / "codex-path" / "linked" / "deep" / "tool"},
                             set(describe_install("codex", entry).watched))

        def changes(action):
            before, files, directories = install_identity("codex", "one", entry), {}, {}
            layout = native_context._pin_install_layout("codex", entry, files, directories)
            action()
            self.assertNotEqual(install_identity("codex", "one", entry), before)
            self.assertTrue(describe_install("codex", entry) != layout
                            or any(native_context._stamp(path) != tag for path, tag in files.items()))

        changes(lambda: self.executable(voice, "#!/bin/sh\nexit 1\n"))
        changes(lambda: self.executable(first, "#!/bin/sh\nexit 1\n"))
        changes(lambda: self.executable(shared, "#!/bin/sh\nexit 1\n"))
        changes(lambda: (link.unlink(), link.symlink_to(second)))
        changes(lambda: self.executable(self.root / "missing"))
        changes(lambda: self.executable(package / "codex-resources" / "voice" / "added"))

    def test_other_npm_and_single_file_clis(self):
        root = self.root / "lib" / "node_modules" / "@fixture" / "cli"
        manifest = self.manifest(root / "package.json", name="@fixture/cli", version="1.0.0")
        self.manifest(root / "dist" / "package.json", type="module")  # A nested marker without a name.
        entry = self.executable(root / "dist" / "bin" / "main.js")
        layout = describe_install("gemini-cli", entry)
        self.assertEqual((layout.kind, layout.required, layout.watched), ("npm_package", (), (manifest,)))
        single = self.executable(self.root / "versions" / "2.1.339")
        self.manifest(self.root / "package.json", name="unrelated")
        self.assertEqual(describe_install("claude", single).kind, "single_file")

    def test_a_program_of_npm_link_belongs_to_the_package_that_names_it(self):
        checkout = self.root / "qwen-code"
        entry = self.executable(checkout / "dist" / "cli.js", "#!/usr/bin/env node\n")
        programs = ["dist/cli.js", "./dist/cli.js", {"other": "dist/other.js", "qwen": "dist/cli.js"}]
        if os.name != "nt":  # Creating a link needs a privilege there.
            (checkout / "bin").mkdir()
            (checkout / "bin" / "qwen").symlink_to(Path("..", "dist", "cli.js"))
            programs.append({"qwen": "bin/qwen"})
        for value in programs:
            manifest = self.manifest(checkout / "package.json", name="@fixture/qwen", version="1.0.0", bin=value)
            with self.subTest(bin=value):
                layout = describe_install("qwen", entry)
                self.assertEqual((layout.kind, layout.watched, layout.complete), ("npm_package", (manifest,), True))
        before = install_identity("qwen", "one", entry)
        self.manifest(manifest, name="@fixture/qwen", version="2.0.0", bin="dist/cli.js")
        self.assertNotIn(install_identity("qwen", "one", entry), (None, before))
        # A manifest that does not name this program describes something else.
        for value in ("dist/other.js", {"qwen": "dist/other.js"}, ["dist/cli.js"], {"qwen": ["dist/cli.js"]},
                      "../qwen-code/dist/cli.js", None):
            self.manifest(manifest, name="@fixture/qwen", version="1.0.0", bin=value)
            with self.subTest(bin=value):
                self.assertEqual(describe_install("qwen", entry).kind, "single_file")

    def test_windows_shims_lead_to_the_package(self):
        prefix = self.root / "npm"
        root = prefix / "node_modules" / "@anthropic-ai" / "claude-code"
        self.manifest(root / "package.json", name="@anthropic-ai/claude-code", version="2.1.358")
        native = self.executable(root / "bin" / "claude.exe")
        shim = self.executable(prefix / "claude.cmd")
        layout = describe_install("claude", shim)
        self.assertEqual((layout.kind, layout.watched), ("npm_package", (root / "package.json", native)))
        self.assertEqual(describe_install("claude", native).watched, (root / "package.json",))
        self.assertEqual(describe_install("claude", self.executable(prefix / "claude.sh")).kind, "single_file")

    def test_walked_directories_include_the_other_architecture_without_requiring_it(self):
        self.linux_x64()
        for nested in (False, True):
            with self.subTest(nested=nested):
                entry, native = self.codex_npm(nested=nested, version=FUTURE)
                holder = entry.parent.parent / "node_modules" if nested else self.root / "lib" / "node_modules"
                package = holder / "@openai" / "codex-linux-arm64"
                self.manifest(package / "package.json", name="@openai/codex", version="0.180.0-linux-arm64")
                other = self.codex_package(
                    package / "vendor" / "aarch64-unknown-linux-musl", without=("execServer",), version=FUTURE)
                sub = other.parent.parent / "codex-resources" / "nested"
                sub.mkdir()
                self.node.return_value = "x64"
                layout = describe_install("codex", entry)
                self.assertNotIn(sub, layout.directories)
                self.assertNotIn(other.parent, layout.directories)
                self.assertLessEqual({native.parent, other.parent, sub}, set(layout.walked_directories))
                # A missing directory in the other architecture must not block pinning.
                shutil.rmtree(other.parent.parent / "codex-resources")
                directories = {}
                pinned = native_context._pin_install_layout("codex", entry, {}, directories)
                self.assertNotIn(other.parent, directories)
                self.assertIn(other.parent.parent / "codex-resources", pinned.walked_directories)
                # When Node's architecture is unclear, a broken other package stays optional but walked.
                self.node.return_value = None
                other.unlink()
                directories = {}
                pinned = native_context._pin_install_layout("codex", entry, {}, directories)
                self.assertEqual(pinned.natives, (native,))
                self.assertNotIn(other.parent, pinned.directories)
                self.assertNotIn(other.parent, directories)
                self.assertIn(other.parent, pinned.walked_directories)
                shutil.rmtree(self.root / "lib")
        # Windows npm shim with both architectures where one is incomplete.
        with (patch.object(install_layout.sys, "platform", "win32"),
              patch.object(install_layout.host_platform, "machine", return_value="AMD64")):
            prefix = self.root / "win"
            modules = prefix / "node_modules"
            root = modules / "@openai" / "codex"
            self.manifest(root / "package.json", name="@openai/codex", version="0.180.0")
            shim = self.executable(prefix / "codex.cmd")
            x64_pkg = modules / "@openai" / "codex-win32-x64"
            arm_pkg = modules / "@openai" / "codex-win32-arm64"
            self.manifest(x64_pkg / "package.json", name="@openai/codex", version="0.180.0-win32-x64")
            self.manifest(arm_pkg / "package.json", name="@openai/codex", version="0.180.0-win32-arm64")
            win_x64 = self.codex_package(
                x64_pkg / "vendor" / "x86_64-pc-windows-msvc", suffix=".exe", without=("execServer",),
                target="x86_64-pc-windows-msvc", version=FUTURE)
            win_arm = self.codex_package(
                arm_pkg / "vendor" / "aarch64-pc-windows-msvc", suffix=".exe", without=("execServer",),
                target="aarch64-pc-windows-msvc", version=FUTURE)
            win_arm.unlink()
            self.node.return_value = None
            layout = describe_install("codex", shim)
            self.assertEqual(layout.natives, (win_x64,))
            self.assertNotIn(win_arm.parent, layout.directories)
            self.assertIn(win_arm.parent, layout.walked_directories)


class WindowsDiscoveryTests(LayoutCase):
    """Managed Windows jobs start only .exe files, so a script launcher must not hide one."""

    def windows(self, *directories):
        host = SimpleNamespace(name="nt", environ={"PATHEXT": ".com;.exe;.bat;.cmd"},
                               get_exec_path=lambda: [str(path) for path in directories])
        return patch.object(platform_module, "os", host)

    def test_an_executable_later_on_path_goes_before_a_script(self):
        npm, release = self.root / "npm", self.root / "release"
        shim, native = self.executable(npm / "codex.cmd"), self.executable(release / "codex.exe")
        with self.windows(npm, release):
            self.assertEqual(platform_module.find_executable_on_path("codex").lower(), str(native).lower())
            self.assertEqual(platform_module.find_executable_on_path("codex.cmd").lower(), str(shim).lower())
        with self.windows(npm):
            self.assertEqual(platform_module.find_executable_on_path("codex").lower(), str(shim).lower())

    def test_a_directory_that_cannot_be_searched_does_not_hide_the_next_one(self):
        denied, release = self.root / "denied", self.root / "release"
        shim, native = self.executable(release / "codex.cmd"), self.executable(release / "codex.exe")
        is_file = Path.is_file

        def refused(path, **options):  # As every Python before 3.14 does.
            if denied in path.parents:
                raise PermissionError(13, "fixture", str(path))
            return is_file(path, **options)

        with patch.object(Path, "is_file", refused), patch.dict(os.environ, {"PATHEXT": ".COM;.EXE;.BAT;.CMD"}):
            with self.windows(denied, release):
                self.assertEqual(platform_module.find_executable_on_path("codex").lower(), str(native).lower())
            self.assertEqual(platform_module.find_windows_cli("codex", None, [denied, release]), str(native))
            native.unlink()
            self.assertEqual(platform_module.find_windows_cli("codex", None, [denied, release]), str(shim))
            self.assertIsNone(platform_module.find_posix_cli("codex", None, [denied]))

    def test_setup_and_adapters_find_the_same_cli(self):
        first, second = self.root / "first", self.root / "second"
        script = self.executable(first / "codex.cmd")
        host = SimpleNamespace(os_family="windows", arch="x86_64", candidate_bin_dirs=lambda home: [first, second])

        def found():
            with (patch.object(adapter_base, "get_platform", return_value=host),
                  patch.object(adapter_base, "find_executable_on_path", return_value=None)):
                yield CodexAdapter()._find_binary()
            for module in (onboarding, cli):
                with (patch.object(module.sys, "platform", "win32"), patch.object(module, "get_platform", return_value=host),
                      patch.object(module, "find_executable_on_path", return_value=None)):
                    if module is cli:
                        report = cli._setup_check()
                        self.assertEqual(report["tools"]["codex"]["source"], "default install")
                        yield report["tools"]["codex"]["path"]
                    else:
                        option = onboarding.discover_optional_providers()["providers"]["codex"]
                        self.assertEqual(option["source"], "default install")
                        yield option["cli_path"]

        with patch.dict(os.environ, {"PATHEXT": ".COM;.EXE;.BAT;.CMD"}):
            self.assertEqual(list(found()), [str(script)] * 3)
            native = self.executable(second / "codex.exe")
            self.assertEqual(list(found()), [str(native)] * 3)

    def test_every_search_knows_the_directories_of_the_official_installers(self):
        host = detect_platform("win32", arch="AMD64")
        local = self.root / "AppData" / "Local"
        paths = {"agy": self.executable(local / "agy" / "bin" / "agy.exe"),
                 "grok": self.executable(self.root / ".grok" / "bin" / "grok.exe"),
                 "claude": self.executable(self.root / ".local" / "bin" / "claude.exe")}
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": str(local), "PATHEXT": ".COM;.EXE;.BAT;.CMD"}))
        self.enterContext(patch.object(Path, "home", return_value=self.root))
        self.enterContext(patch.object(sys, "platform", "win32"))
        for module in (adapter_base, onboarding, cli):
            self.enterContext(patch.object(module, "get_platform", return_value=host))
            self.enterContext(patch.object(module, "find_executable_on_path", return_value=None))
        offered = onboarding.discover_optional_providers()["providers"]
        checked = cli._setup_check()["tools"]
        for adapter in (AgyAdapter(), GrokAdapter(), ClaudeAdapter()):
            path = str(paths[adapter.name])
            with self.subTest(name=adapter.name):
                self.assertEqual(adapter._find_binary(), path)
                self.assertEqual((offered[adapter.name]["cli_path"], offered[adapter.name]["client_status"]), (path, "cli_found"))
                if adapter.name in checked:
                    self.assertEqual(checked[adapter.name]["path"], path)

    @unittest.skipIf(os.name == "nt", "uses POSIX executables")
    def test_linux_and_macos_searches_know_the_same_directories(self):
        self.enterContext(patch.object(Path, "home", return_value=self.root))
        adapters = (AgyAdapter(), GrokAdapter(), ClaudeAdapter(), CodexAdapter())
        for system, last in (("linux", ".grok/bin"), ("darwin", ".grok/bin")):
            host = detect_platform(system, arch="x86_64")
            with patch.object(sys, "platform", system):
                for module in (adapter_base, onboarding, cli):
                    self.enterContext(patch.object(module, "get_platform", return_value=host))
                    self.enterContext(patch.object(module, "find_executable_on_path", return_value=None))
                for folder in (last, "bin", ".local/bin"):
                    paths = {item.name: str(self.executable(self.root / folder / item.name)) for item in adapters}
                    (self.root / folder / "codex").chmod(0o644)  # Not a program
                    offered = onboarding.discover_optional_providers()["providers"]
                    checked = cli._setup_check()["tools"]
                    for adapter in adapters:
                        with self.subTest(system=system, folder=folder, name=adapter.name):
                            expected = None if adapter.name == "codex" else paths[adapter.name]
                            self.assertEqual(adapter._find_binary(), expected)
                            self.assertEqual(offered[adapter.name]["cli_path"], expected)
                            if adapter.name in checked:
                                self.assertEqual((checked[adapter.name]["path"], checked[adapter.name]["source"]),
                                                 (expected, expected and "default install"))
            for folder in (".grok", "bin", ".local"):
                shutil.rmtree(self.root / folder)

    def test_an_adapter_prefers_an_installed_executable_to_a_script(self):
        shim, user = self.executable(self.root / "npm" / "codex.cmd"), self.root / "user"
        host = SimpleNamespace(os_family="windows", candidate_bin_dirs=lambda home: [user])
        with (patch.object(adapter_base, "get_platform", return_value=host),
              patch.object(adapter_base, "find_executable_on_path", return_value=str(shim))):
            self.assertEqual(CodexAdapter()._find_binary(), str(shim))
            self.executable(user / "codex.cmd")
            self.assertEqual(CodexAdapter()._find_binary(), str(shim))
            native = self.executable(user / "codex.exe")
            self.assertEqual(CodexAdapter()._find_binary(), str(native))

    def test_a_script_alone_is_reported_as_a_launcher(self):
        shim = self.executable(self.root / "npm" / "codex.cmd")
        found = {"codex": str(shim)}.get
        with patch.object(onboarding.sys, "platform", "win32"), patch.object(onboarding, "find_executable_on_path", found):
            option = onboarding.discover_optional_providers()["providers"]["codex"]
        self.assertEqual((option["client_status"], option["cli_path"], option["next_action"]),
                         ("launcher_only", str(shim), "offer_cli_install"))
        self.assertIn("release package", option["guidance"])
        with patch.object(cli.sys, "platform", "win32"), patch.object(cli, "find_executable_on_path", found):
            option = cli._setup_check()["provider_options"]["codex"]
        self.assertEqual((option["client_status"], option["next_action"]), ("launcher_only", "offer_cli_install"))
        self.assertIn(".exe", option["guidance"])


@unittest.skipIf(os.name == "nt", "uses POSIX executables")
class LaunchBindingTests(LayoutCase):
    def setUp(self):
        super().setUp()
        self.cwd = self.root / "project"
        self.cwd.mkdir()
        (self.root / "home").mkdir()
        stamp = native_context._stamp

        def fixture_stamp(path, *, identity_only=False):
            if path.is_relative_to("/etc/codex") or (path.name == ".codex" and not path.is_relative_to(self.root)):
                return None
            return stamp(path, identity_only=identity_only)

        self.enterContext(patch.object(native_context, "_stamp", side_effect=fixture_stamp))

    def capture(self, binary, provider="codex"):
        return NativeContext.capture(provider, self.cwd, str(binary), {
            "HOME": str(self.root / "home"), "CODEX_HOME": str(self.root / "profile"),
        })

    def test_missing_or_broken_declared_parts_stop_before_launch(self):
        for target in ("aarch64-apple-darwin", "x86_64-unknown-linux-musl"):
            entry = self.codex_package(self.root / target, version=FUTURE, target=target)
            self.capture(entry).verify()
            server = entry.with_name("codex-exec-server")
            server.chmod(0o644)
            with self.subTest(target=target), self.assertRaisesRegex(ProviderContextError, "codex-exec-server"):
                self.capture(entry)
            server.unlink()
            with self.subTest(target=target), self.assertRaisesRegex(ProviderContextError, "codex-exec-server"):
                self.capture(entry)
            self.executable(server)
            shutil.rmtree(self.root / target / "codex-path")
            with self.subTest(target=target), self.assertRaisesRegex(ProviderContextError, "codex-path"):
                self.capture(entry)

    @unittest.skipUnless(sys.platform.startswith("linux"), "the package digest tables apply on Linux")
    def test_a_version_pinned_only_on_another_target_accepts_a_linked_host(self):
        entry = self.codex_package(self.root / "arm", version="0.179.0", target="aarch64-unknown-linux-musl")
        host = entry.with_name("codex-code-mode-host")
        marker = entry.parent.parent / "codex-package.json"
        account = {}
        native_context._inspect_codex_package(entry, entry, {}, {}, account)
        self.assertEqual(account, {str(path): native_context._stamp(path) for path in (host, marker)})

        target = host.rename(self.root / "program")
        middle = self.root / "current"
        middle.symlink_to(target.name)
        host.symlink_to(middle)
        for path in (host, middle, target):
            with self.subTest(path=path):
                context = self.capture(entry)
                replacement = self.root / "replacement"
                if path == target:
                    self.executable(replacement)
                else:
                    replacement.symlink_to(os.readlink(path))
                replacement.replace(path)
                with self.assertRaisesRegex(ProviderContextError, "changed before launch"):
                    context.verify_files()
        target.chmod(0o644)
        with self.assertRaisesRegex(ProviderContextError, "codex-code-mode-host"):
            self.capture(entry)

    def test_a_linked_helper_binds_every_link_and_the_executable(self):
        entry = self.codex_package(self.root / "p", version=FUTURE)
        target = self.executable(self.root / "tools" / "program")
        alias, middle = self.root / "current", self.root / "helper"
        alias.symlink_to("tools")
        middle.symlink_to("current/program")
        for helper in (entry.with_name("codex-exec-server"), self.root / "p" / "codex-path" / "rg"):
            helper.unlink()
            helper.symlink_to(middle)
            for path in (middle, alias, helper, target):
                with self.subTest(helper=helper.name, changed=path.name):
                    context = self.capture(entry)
                    installed = context.installed_files()
                    self.assertLessEqual({helper, middle, alias, target}, dict(installed.members).keys())
                    before = installed.identity("one")
                    self.assertEqual(install_identity("codex", "one", entry), before)
                    replacement = self.root / "replacement"
                    if path == target:
                        self.executable(replacement)
                    else:
                        replacement.symlink_to(os.readlink(path))
                    replacement.replace(path)
                    for check in (context.verify_files, context.verify):
                        with self.assertRaisesRegex(ProviderContextError, "changed before launch"):
                            check()
                    self.assertNotIn(install_identity("codex", "one", entry), (None, before))
                    self.assertEqual(self.capture(entry).account_context, context.account_context)
            helper.unlink()
            self.executable(helper)

    def test_a_helper_below_linked_directories_binds_each_link(self):
        package = self.root / "package"
        entry = self.codex_package(package, version=FUTURE, execServer="tools/server")
        program = self.executable(self.root / "programs/server")
        first, second = package / "tools", self.root / "current"
        first.symlink_to(second, target_is_directory=True)
        second.symlink_to(program.parent, target_is_directory=True)
        for link in (first, second):
            with self.subTest(link=link.name):
                context = self.capture(entry)
                before = context.installed_files().identity("one")
                self.assertEqual(before, install_identity(STANDALONE["variant"], "one", entry))
                replacement = self.root / "replacement"
                replacement.symlink_to(os.readlink(link), target_is_directory=True)
                replacement.replace(link)
                with self.assertRaisesRegex(ProviderContextError, "changed before launch"):
                    context.verify_files()
                self.assertNotIn(install_identity(STANDALONE["variant"], "one", entry), (None, before))
                self.assertIn(program.parent, context.directories)

    def test_a_spelling_difference_alone_does_not_change_the_layout(self):
        entry = self.codex_package(self.root / "p", version=FUTURE)
        provider = STANDALONE["variant"]
        layout = describe_install(provider, entry)
        helper, = layout.required
        realpath = os.path.realpath

        def different_spelling(path, **kwargs):
            if Path(path) == helper:
                return str(helper.with_name(helper.name.upper()))
            return realpath(path, **kwargs)

        with patch.object(os.path, "realpath", different_spelling):
            self.assertEqual(describe_install(provider, entry), layout)

    def test_discovery_accepts_a_linked_required_helper(self):
        entry = self.codex_package(self.root / "p", version=FUTURE)
        helper = entry.with_name("codex-exec-server")
        program = helper.rename(self.root / "program")
        helper.symlink_to(program)
        adapter = CodexAdapter()
        registry = AdapterRegistry([adapter])
        discovery = adapter_base.AdapterDiscovery(
            provider="codex", installed=True, binary_path=str(entry), version=FUTURE, authenticated=True,
            auth_method=None, capabilities=adapter.capabilities(), healthy=True,
        )
        with (patch.object(adapter, "discover_for", return_value=discovery),
              patch.object(adapter, "_find_binary", return_value=str(entry))):
            self.assertTrue(registry.safe_discover("codex").healthy)

    def test_a_directory_on_the_way_to_a_helper_cannot_redirect_the_last_check(self):
        entry = self.codex_package(self.root / "p", version=FUTURE)
        helper = entry.with_name("codex-exec-server")
        helper.unlink()
        via = self.root / "via"
        via.mkdir()
        self.executable(self.root / "program")
        self.executable(self.root / "other" / "program")
        helper.symlink_to(via / ".." / "program")
        context = self.capture(entry)

        def redirect(*args):
            layout = describe_install(*args)
            via.rename(self.root / "other" / "via")
            via.symlink_to("other/via")
            return layout

        with patch.object(native_context, "describe_install", side_effect=redirect), self.assertRaisesRegex(
                ProviderContextError, "changed before launch"):
            context.verify_files()

    def test_a_required_link_must_lead_to_an_executable_file(self):
        entry = self.codex_package(self.root / "p", version=FUTURE)
        helper = entry.with_name("codex-exec-server")
        plain = self.root / "plain"
        plain.write_bytes(b"data")
        for target in (self.root / "missing", self.root, helper, plain):
            helper.unlink()
            helper.symlink_to(target)
            with self.subTest(target=target.name), self.assertRaisesRegex(
                    ProviderContextError, "requires an executable regular codex-exec-server"):
                self.capture(entry)

    def test_any_replaced_part_stops_the_prepared_launch(self):
        entry = self.codex_package(self.root / "p", version=FUTURE)
        for name in ("bin/codex-exec-server", "bin/codex-code-mode-host", "codex-path/rg", "codex-package.json"):
            with self.subTest(name=name):
                context = self.capture(entry)
                path = self.root / "p" / name
                replacement = path.with_name("replacement")
                shutil.copy2(path, replacement)
                replacement.replace(path)
                with self.assertRaisesRegex(ProviderContextError, "changed before launch"):
                    context.verify()
        host = entry.with_name("codex-code-mode-host")
        host.unlink()
        context = self.capture(entry)
        self.executable(host)  # An optional helper that appears is a change too.
        with self.assertRaisesRegex(ProviderContextError, "changed before launch"):
            context.verify()

    def test_a_file_added_after_the_settings_were_read_does_not_launch(self):
        entry = self.codex_package(self.root / "p", version=FUTURE)
        context = self.capture(entry)
        context.verify()
        context.verify_files()  # The last look before the gate opens.
        (self.root / "p" / "codex-resources" / "nested").mkdir()
        self.executable(self.root / "p" / "codex-resources" / "nested" / "added")
        with self.assertRaisesRegex(ProviderContextError, "changed before launch"):
            context.verify_files()

    def test_a_package_replaced_during_the_check_does_not_launch(self):
        entry = self.codex_package(self.root / "p", version=FUTURE)
        describe = native_context.describe_install

        def replaced(*args):
            layout = describe(*args)
            self.manifest(self.root / "p" / "codex-package.json", **STANDALONE | {"version": FUTURE, "pathDir": "bin"})
            return layout

        with patch.object(native_context, "describe_install", side_effect=replaced):
            with self.assertRaisesRegex(ProviderContextError, "changed before launch"):
                self.capture(entry)

    def test_a_file_replaced_while_the_package_is_walked_does_not_launch(self):
        entry = self.codex_package(self.root / "p", version=FUTURE)
        describe = native_context.describe_install
        for name in ("bin/codex", "bin/codex-code-mode-host", "codex-resources/helper"):
            def replaced(*args):
                layout = describe(*args)
                self.executable(self.root / "new").replace(self.root / "p" / name)
                return layout

            context = self.capture(entry)
            with self.subTest(name=name), patch.object(native_context, "describe_install", side_effect=replaced), \
                    self.assertRaisesRegex(ProviderContextError, "changed before launch"):
                context.verify()

    def test_a_file_added_behind_the_walk_does_not_launch(self):
        entry = self.codex_package(self.root / "p", version=FUTURE)
        nested = self.root / "p" / "codex-resources" / "nested"
        nested.mkdir()
        describe = native_context.describe_install
        for directory in (nested, nested.parent, entry.parent):
            def added(*args):
                layout = describe(*args)
                (directory / "added").touch()
                return layout

            context = self.capture(entry)
            with self.subTest(directory=directory.name), patch.object(native_context, "describe_install", side_effect=added), \
                    self.assertRaisesRegex(ProviderContextError, "changed before launch"):
                context.verify()
            (directory / "added").unlink()

    def test_every_side_file_belongs_to_the_installation(self):
        entry = self.codex_package(self.root / "p", version=FUTURE)
        last = self.root / "p" / "codex-resources" / "z-last"
        for number in range(1100):
            last.with_name(f"file-{number:04}").touch()
        last.write_text("one")
        before = install_identity("codex", "one", entry)
        last.write_text("other")
        self.assertNotEqual(install_identity("codex", "one", entry).digest, before.digest)

    def test_npm_launchers_bind_the_native_executable(self):
        self.linux_x64()
        entry, native = self.codex_npm(version=FUTURE)
        alias = self.root / "bin" / "codex"
        alias.parent.mkdir()
        alias.symlink_to(entry)
        context = self.capture(alias)
        context.verify()
        account = context.account_context
        self.executable(native, "#!/bin/sh\nexit 3\n")
        with self.assertRaisesRegex(ProviderContextError, "changed before launch"):
            context.verify()
        # A billing acknowledgement binds the account and entry point, as before.
        self.assertEqual(self.capture(alias).account_context, account)
        native.unlink()  # The launcher itself is still there, but it could not start anything.
        with self.assertRaisesRegex(ProviderContextError, "requires an executable regular codex"):
            self.capture(alias)
        root = self.root / "lib" / "node_modules" / "@anthropic-ai" / "claude-code"
        manifest = self.manifest(root / "package.json", name="@anthropic-ai/claude-code", version="2.1.358")
        claude = self.capture(self.executable(root / "bin" / "claude.exe"), "claude")
        claude.verify()
        manifest.write_text(json.dumps({"name": "@anthropic-ai/claude-code", "version": "2.1.359"}))
        with self.assertRaisesRegex(ProviderContextError, "changed before launch"):
            claude.verify()

    def test_a_package_that_takes_precedence_stops_the_prepared_launch(self):
        self.linux_x64()
        entry, native = self.codex_npm(version=FUTURE)
        context = self.capture(entry)
        context.verify()
        nested = self.codex_npm(nested=True, version=FUTURE)[1]
        self.manifest(entry.parent.parent / "package.json", name="@openai/codex", version="0.180.0")
        self.assertNotEqual(nested, native)
        with self.assertRaisesRegex(ProviderContextError, "changed before launch"):
            context.verify()
        # Also when no file that was checked before has changed.
        shutil.rmtree(entry.parent.parent / "node_modules")
        context = self.capture(entry)
        added = entry.parent.parent / "node_modules" / "@openai" / "codex-linux-x64"
        shutil.copytree(native.parents[3], added)
        with self.assertRaisesRegex(ProviderContextError, "changed before launch"):
            context.verify()
        # And when it appears after the package was described again.
        shutil.rmtree(entry.parent.parent / "node_modules")
        describe = native_context.describe_install
        for place in (entry.parent, entry.parent.parent):
            context = self.capture(entry)

            def appears(*args):
                layout = describe(*args)
                shutil.copytree(native.parents[3], place / "node_modules" / "@openai" / "codex-linux-x64")
                return layout

            with self.subTest(place=place.name), patch.object(native_context, "describe_install", side_effect=appears), \
                    self.assertRaisesRegex(ProviderContextError, "changed before launch"):
                context.verify()
            shutil.rmtree(place / "node_modules")
        # A file with the name of such a directory only means that there is no package.
        (entry.parent / "node_modules").touch()
        self.capture(entry).verify()

    @unittest.skipUnless(sys.platform.startswith("linux"), "content pins are checked on Linux")
    def test_published_versions_are_checked_by_content(self):
        self.linux_x64()
        entry, native = self.codex_npm()
        with self.assertRaisesRegex(ProviderContextError, "cannot verify bin/codex"):
            self.capture(entry)  # A known version with other bytes.
        arm = self.codex_package(self.root / "arm", target="aarch64-unknown-linux-musl")
        with self.assertRaisesRegex(ProviderContextError, "cannot verify bin/codex"):
            self.capture(arm)
        package = native.parent.parent
        shutil.copy2(package / "codex-resources" / "helper", package / "codex-resources" / "bwrap")
        pins = {name: sha256((package / name).read_bytes()).hexdigest()
                for name in ("bin/codex", "bin/codex-code-mode-host", "codex-path/rg", "codex-resources/bwrap")}
        with patch.object(native_context, "_CODEX_PACKAGE_HASHES", {"0.180.0": pins | {"bin/codex-exec-server": "0" * 64}}):
            self.capture(entry).verify()  # The npm package has no exec server to check.
            helper = package / "codex-path/rg"
            program = helper.rename(self.root / "program")
            helper.symlink_to(program)
            with self.assertRaisesRegex(ProviderContextError, "cannot verify codex-path/rg"):
                self.capture(entry)  # A pinned file must be in the package, even with matching contents.
            helper.unlink()
            program.rename(helper)
            self.executable(native.with_name("codex-exec-server"))
            with self.assertRaisesRegex(ProviderContextError, "bin/codex-exec-server"):
                self.capture(entry)  # An undeclared extra executable is not ignored.

    def test_a_file_added_behind_the_walk_in_the_other_architecture_does_not_launch(self):
        self.linux_x64()
        describe = native_context.describe_install
        for nested in (False, True):
            entry, _ = self.codex_npm(nested=nested, version=FUTURE)
            holder = entry.parent.parent / "node_modules" if nested else self.root / "lib" / "node_modules"
            package = holder / "@openai" / "codex-linux-arm64"
            self.manifest(package / "package.json", name="@openai/codex", version="0.180.0-linux-arm64")
            other = self.codex_package(
                package / "vendor" / "aarch64-unknown-linux-musl", without=("execServer",), version=FUTURE)
            other_res = other.parent.parent / "codex-resources"
            other_sub = other_res / "nested"
            other_sub.mkdir()
            for mode in ("x64", "unclear"):
                with self.subTest(nested=nested, mode=mode):
                    if mode == "x64":
                        self.node.return_value = "x64"
                    else:
                        self.node.return_value = None
                        other.unlink()
                    context = self.capture(entry)
                    self.assertNotIn(other.parent, context.directories)
                    self.assertNotIn(other_sub, context.directories)
                    # A file added behind the walk in the other architecture stops the launch.
                    def added(*args):
                        layout = describe(*args)
                        (other_sub / "added").touch()
                        return layout

                    with patch.object(native_context, "describe_install", side_effect=added), \
                            self.assertRaisesRegex(ProviderContextError, "changed before launch"):
                        context.verify_files()
                    (other_sub / "added").unlink()
                    # A directory disappearing during the check raises ProviderContextError, not OSError.
                    context = self.capture(entry)

                    def removed(*args):
                        layout = describe(*args)
                        shutil.rmtree(other_sub)
                        return layout

                    with patch.object(native_context, "describe_install", side_effect=removed), \
                            self.assertRaisesRegex(ProviderContextError, "changed before launch"):
                        context.verify_files()
                    # A missing directory in the other architecture still allows a new capture and verify.
                    self.capture(entry).verify_files()
                    other_sub.mkdir()
                    if mode == "unclear":
                        self.executable(other)
            shutil.rmtree(self.root / "lib")


class InstallEvidenceTests(LayoutCase):
    def setUp(self):
        super().setUp()
        self.state = self.root / "state"
        get_platform().ensure_private_directory(self.state) if os.name == "nt" else self.state.mkdir(mode=0o700)
        self.evidence = InstallEvidence(self.state)
        self.binary = self.executable(self.root / "bin" / "fixture")

    def identity(self, profile="one", binary=None):
        return install_identity("fixture", profile, binary or self.binary)

    def replace(self, path, body):
        replacement = self.executable(path.with_name("replacement"), body)
        replacement.replace(path)

    def test_a_same_version_replacement_ends_only_the_affected_evidence(self):
        other = self.executable(self.root / "other" / "fixture")
        for profile, binary in (("one", self.binary), ("two", other)):
            self.evidence.record(profile, self.identity(profile, binary), "1.0", [MANAGED_RUN])
        self.assertEqual(self.evidence.report("one", self.identity(), "1.0")["evidence"], "current")
        self.replace(self.binary, self.binary.read_text())  # The same bytes and version in a new file.
        changed = self.evidence.report("one", self.identity(), "1.0")
        self.assertEqual((changed["evidence"], changed["proven"]), ("changed_same_version", []))
        self.assertEqual(self.evidence.proven("one", self.identity()), frozenset())
        self.assertEqual(self.evidence.report("two", self.identity("two", other), "1.0")["evidence"], "current")

    def test_a_record_without_a_valid_time_is_no_evidence(self):
        self.evidence.record("one", self.identity(), "1.0", [MANAGED_RUN])
        saved = json.loads(self.evidence.path.read_text())
        for value in ("", "yesterday", "2026-13-45T00:00:00Z", "2026-12-25", "2026-12-25T10:00:00",
                      "2026-12-25T10:00:00+00:00", "2026-12-25T10:00:00Z\n", 7, None):
            with self.subTest(value=value):
                saved["records"][0]["verified_at"] = value
                self.evidence.path.write_text(json.dumps(saved))
                self.assertEqual(self.evidence.report("one", self.identity(), "1.0")["evidence"], "none")
                self.assertEqual(self.evidence.proven("one", self.identity()), frozenset())

    def test_states_and_capabilities(self):
        report = lambda version: self.evidence.report("one", self.identity(), version)
        self.assertEqual(report("1.0")["evidence"], "none")
        self.evidence.record("one", self.identity(), "1.0", [MANAGED_RUN])
        self.evidence.record("one", self.identity(), "1.0", [SOURCE_READ_RECEIPT, "invented"])
        self.assertEqual(report("1.0")["proven"], [MANAGED_RUN, SOURCE_READ_RECEIPT])
        self.assertEqual(report(None)["evidence"], "current")  # The files decide, not a failed version probe.
        self.replace(self.binary, "#!/bin/sh\nexit 1\n")
        self.assertEqual(report("1.1")["evidence"], "updated")
        self.assertEqual(report("1.0")["evidence"], "changed_same_version")
        self.assertEqual(report(None)["evidence"], "version_unknown")
        self.evidence.record("one", self.identity(), "1.1", [MANAGED_RUN])
        self.assertEqual(report("1.1")["proven"], [MANAGED_RUN])  # Older proof does not carry over.
        self.assertIsNone(self.identity(binary=self.root / "missing"))
        self.assertEqual(self.evidence.report("one", None, None)["evidence"], "none")

    def test_the_file_is_private_names_no_path_and_ignores_damage(self):
        self.evidence.record("one", self.identity(), "1.0", [MANAGED_RUN])
        text = self.evidence.path.read_text()
        self.assertNotIn(str(self.root), text)
        self.assertNotIn("bin", text)
        if os.name != "nt":
            self.assertEqual(self.evidence.path.stat().st_mode & 0o777, 0o600)
        for damaged in ("", "[]", '{"version":1}', text.replace("managed_run", "root"),
                        text.replace('"version":1,', '"version":true,'), text.replace('"version":1,', '"version":1.0,'),
                        text.replace('"records":[', '"records":{},"records":['), text.replace('"kind":', '"extra":1,"kind":'),
                        text.replace('"profile":"one"', '"profile":["one"]')):
            self.assertNotEqual(damaged, text)
            self.evidence.path.write_text(damaged)
            self.assertEqual(self.evidence.report("one", self.identity(), "1.0")["evidence"], "none")
        self.evidence.record("one", self.identity(), "1.0", [MANAGED_RUN])
        self.assertEqual(self.evidence.report("one", self.identity(), "1.0")["evidence"], "current")

    def saved(self):
        return json.loads(self.evidence.path.read_text())["records"]

    def test_every_installation_keeps_its_own_record(self):
        first = self.identity()
        self.evidence.record("one", first, "1.0", [MANAGED_RUN])
        self.replace(self.binary, "#!/bin/sh\nexit 1\n")
        second = self.identity()
        self.evidence.record("one", second, "1.1", [MANAGED_RUN, SOURCE_READ_RECEIPT])
        # A run of the first installation that ends late changes nothing for the second one.
        self.evidence.record("one", first, "1.0", [SOURCE_READ_RECEIPT])
        self.assertEqual(self.evidence.report("one", second, "1.1")["evidence"], "current")
        self.assertEqual(self.evidence.proven("one", second), {MANAGED_RUN, SOURCE_READ_RECEIPT})
        self.assertEqual(self.evidence.proven("one", first), {MANAGED_RUN, SOURCE_READ_RECEIPT})
        self.assertEqual([entry["digest"] for entry in self.saved()], [second.digest, first.digest])
        self.replace(self.binary, "#!/bin/sh\nexit 2\n")  # Another one is compared with the last record.
        report = self.evidence.report("one", self.identity(), "1.0")
        self.assertEqual((report["evidence"], report["verified_version"]), ("changed_same_version", "1.0"))

    def test_an_unknown_record_is_kept(self):
        later = {"digest": "x", "added_later": True}
        self.evidence.record("one", self.identity(), "1.0", [MANAGED_RUN])
        self.evidence.path.write_text(json.dumps({"version": 1, "records": [later, 7]}))
        self.assertEqual(self.evidence.report("one", self.identity(), "1.0")["evidence"], "none")
        self.evidence.record("one", self.identity(), "1.0", [MANAGED_RUN])
        self.assertEqual(self.saved()[:2], [later, 7])
        self.assertEqual(self.saved()[2]["capabilities"], [MANAGED_RUN])

    def test_a_record_never_grows_beyond_what_can_be_read(self):
        names = lambda: [entry["profile"] for entry in self.saved()]
        self.evidence.record("old", self.identity("old"), "1.0", [MANAGED_RUN])
        self.evidence.record("new", self.identity("new"), "1.0", [MANAGED_RUN])
        old, new = self.saved()
        saved = {"version": 1, "records": [old, {"note": ""}, new]}
        saved["records"][1]["note"] = "x" * (self.evidence.max_bytes - len(json.dumps(saved, separators=(",", ":"))))
        self.evidence.path.write_text(json.dumps(saved, separators=(",", ":")))
        self.assertEqual(self.evidence.path.stat().st_size, self.evidence.max_bytes)
        self.assertEqual(self.evidence.report("old", self.identity("old"), "1.0")["evidence"], "current")
        self.evidence.record("one", self.identity(), "1.0", [MANAGED_RUN])
        self.assertEqual(names(), ["old", "new", "one"])
        # Without an unreadable record, the oldest one goes first.
        with patch.object(self.evidence, "max_bytes", self.evidence.path.stat().st_size):
            self.evidence.record("two", self.identity("two"), "1.0", [MANAGED_RUN])
            self.assertEqual(names(), ["new", "one", "two"])
        with patch("oksoko.install_evidence._MAX_RECORDS", 2):
            self.evidence.record("one", self.identity(), "1.0", [SOURCE_READ_RECEIPT])
            self.assertEqual(names(), ["two", "one"])
        before = self.evidence.path.read_bytes()
        with patch.object(self.evidence, "max_bytes", 10), self.assertRaisesRegex(ValueError, "size limit"):
            with self.evidence._directory() as directory:
                self.evidence._replace({"version": 1, "records": []}, directory)
        self.assertEqual(self.evidence.path.read_bytes(), before)

    def test_a_file_of_a_later_version_is_left_alone(self):
        self.evidence.record("one", self.identity(), "1.0", [MANAGED_RUN])
        later = '{"version":2,"records":[{}]}'
        self.evidence.path.write_text(later)
        with self.assertRaisesRegex(ValueError, "later Oksoko version"):
            self.evidence.record("one", self.identity(), "1.0", [MANAGED_RUN])
        self.assertEqual(self.evidence.path.read_text(), later)
        self.assertEqual(self.evidence.report("one", self.identity(), "1.0")["evidence"], "none")

    def test_a_held_lock_does_not_hold_up_the_result(self):
        self.evidence.record("one", self.identity(), "1.0", [MANAGED_RUN])
        before = self.evidence.path.read_bytes()
        other = InstallEvidence(self.evidence.path.parent)
        other.lock_seconds = 0.05
        with self.evidence._locked(), self.assertRaises(BlockingIOError):
            other.record("two", self.identity("two"), "1.0", [MANAGED_RUN])
        self.assertEqual(self.evidence.path.read_bytes(), before)
        other.record("two", self.identity("two"), "1.0", [MANAGED_RUN])
        with (self.evidence._locked(), patch("oksoko.private_state.time.sleep", side_effect=AssertionError("no waiting")),
              self.assertRaises(BlockingIOError)):
            InstallEvidence(self.state).record("one", self.identity(), "1.0", [MANAGED_RUN])
        with patch("oksoko.private_state.os.fsync", side_effect=AssertionError("no flush to the disk")):
            InstallEvidence(self.state).record("one", self.identity(), "1.0", [MANAGED_RUN])

    def test_nothing_is_written_before_the_new_file_is_verified(self):
        sizes = []

        def refuse(_name, info):
            sizes.append(info.st_size)
            raise OSError("unsafe")

        with patch.object(self.evidence, "_check_file", side_effect=refuse), self.assertRaisesRegex(OSError, "unsafe"):
            with self.evidence._directory() as directory:
                self.evidence._replace({}, directory)
        self.assertEqual(sizes, [0])
        self.assertEqual([path.name for path in self.evidence.path.parent.iterdir() if path.name.startswith(".install")], [])

    @unittest.skipIf(os.name == "nt", "Windows holds no descriptor of the directory")
    def test_a_durable_record_flushes_its_directory_after_the_exchange(self):
        calls = []
        fsync, replace = os.fsync, os.replace
        self.evidence.durable = True
        with self.evidence._directory() as directory:
            def flush(fd):
                calls.append("directory" if fd == directory else "file")
                if calls.count("directory") > 1:  # Some file systems cannot flush a directory.
                    raise OSError("unsupported")
                fsync(fd)

            def exchange(*args, **kwargs):
                calls.append("replace")
                replace(*args, **kwargs)

            with patch("oksoko.private_state.os.fsync", flush), patch("oksoko.private_state.os.replace", exchange):
                self.evidence._replace({"first": 1}, directory)
                # The new content is in place then, so no caller may take the record for lost.
                self.evidence._replace({"second": 2}, directory)
        self.assertEqual(calls, ["file", "replace", "directory"] * 2)
        self.assertEqual(json.loads(self.evidence.path.read_text()), {"second": 2})

    def test_windows_checks_the_directory_while_it_is_held(self):
        active = []

        @contextmanager
        def enter(name, path):
            self.assertEqual(path, self.state)
            active.append(name)
            try:
                yield
            finally:
                self.assertEqual(active.pop(), name)

        windows = SimpleNamespace(os_family="windows", hold_directory=lambda path: enter("hold", path),
                                  pin_directory=lambda path: enter("pin", path))
        with patch("oksoko.private_state.get_platform", return_value=windows):
            with self.evidence._directory() as directory:
                self.assertIsNone(directory)
                self.assertEqual(active, ["hold", "pin"])
        self.assertEqual(active, [])

    @unittest.skipUnless(os.name == "nt", "Windows keeps the directory itself from moving")
    def test_the_directory_cannot_move_during_a_record_on_windows(self):
        directory = self.evidence.path.parent
        with self.evidence._locked() as held:
            self.evidence._replace({"old": 1}, held)
            with self.assertRaises(OSError):
                directory.rename(directory.with_name("moved"))
            self.evidence._replace({"new": 2}, held)
            self.assertEqual(self.evidence._load(held), {"new": 2})
        self.assertTrue(directory.is_dir())

    @unittest.skipIf(os.name == "nt", "Windows pins no directory here")
    def test_an_exchanged_directory_does_not_redirect_a_record(self):
        self.evidence.record("one", self.identity(), "1.0", [MANAGED_RUN])
        saved = self.evidence.path.read_text()
        moved = self.root / "moved"
        with self.evidence._locked() as directory:
            self.state.rename(moved)
            self.state.mkdir(mode=0o700)
            self.evidence.path.write_text("{}")
            self.assertEqual(self.evidence._load(directory), json.loads(saved))
            self.evidence._replace({"new": 1}, directory)
        self.assertEqual(json.loads((moved / self.evidence.path.name).read_text()), {"new": 1})
        self.assertEqual(self.evidence.path.read_text(), "{}")
        self.assertEqual([path.name for path in self.state.iterdir()], [self.evidence.path.name])
        self.assertEqual({path.name for path in moved.iterdir()}, {"install-evidence.json", "install-evidence.lock"})
        self.state.rename(self.root / "third")
        self.state.symlink_to(moved)
        with self.assertRaises(OSError):
            self.evidence.record("one", self.identity(), "1.0", [MANAGED_RUN])

    @unittest.skipIf(os.name == "nt", "symlinks and modes differ")
    def test_unsafe_files_are_refused(self):
        target = self.root / "target"
        target.write_text("untouched")
        self.evidence.path.symlink_to(target)
        self.assertEqual(self.evidence.report("one", self.identity(), "1.0")["evidence"], "none")
        with self.assertRaises(OSError):
            self.evidence.record("one", self.identity(), "1.0", [MANAGED_RUN])
        self.assertEqual(target.read_text(), "untouched")

    def test_safe_discover_stores_a_version_only_when_the_installation_stays_the_same(self):
        adapter = ClaudeAdapter()
        registry = AdapterRegistry([adapter])
        self.enterContext(patch.object(adapter, "_find_binary", return_value=str(self.binary)))
        self.enterContext(patch.object(registry, "_install_compatibility_cache"))

        def ok_discovery(version):
            return adapter_base.AdapterDiscovery(
                provider="claude", installed=True, binary_path=str(self.binary), version=version,
                authenticated=True, auth_method="oauth", capabilities=adapter_base.AdapterCapabilities(), healthy=True,
            )

        # 1. Update lands during a successful discovery: store nothing under either identity.
        before = registry.install_identity("claude")
        self.assertIsNotNone(before)

        def discover_with_update(*_args, **_kwargs):
            self.replace(self.binary, "#!/bin/sh\nexit 1\n")
            return ok_discovery("2.2.0")

        with patch.object(adapter, "discover_for", side_effect=discover_with_update):
            disc = registry.safe_discover("claude")
        after = registry.install_identity("claude")
        self.assertTrue(disc.healthy)
        self.assertNotEqual(before, after)
        self.assertIsNone(registry.observed_version("claude", before))
        self.assertIsNone(registry.observed_version("claude", after))

        # An already recorded version for `after` stays intact when a later discovery sees an update.
        with patch.object(adapter, "discover_for", return_value=ok_discovery("2.2.0")):
            registry.safe_discover("claude")
        self.assertEqual(registry.observed_version("claude", after), ("2.2.0",))
        with patch.object(adapter, "discover_for", side_effect=discover_with_update):
            registry.safe_discover("claude")
        third = registry.install_identity("claude")
        self.assertEqual(registry.observed_version("claude", after), ("2.2.0",))
        self.assertIsNone(registry.observed_version("claude", third))

        # 2. Update lands during a refused-context discovery: store nothing under the old or new identity.
        def refused_with_update(*_args, **_kwargs):
            self.replace(self.binary, "#!/bin/sh\nexit 2\n")
            raise adapter_base.SourceReceiptVersionError("fixture", "9.9.9")

        with patch.object(adapter, "discover_for", side_effect=refused_with_update):
            refused = registry.safe_discover("claude")
        fourth = registry.install_identity("claude")
        self.assertFalse(refused.healthy)
        self.assertIsNone(registry.observed_version("claude", third))
        self.assertIsNone(registry.observed_version("claude", fourth))

        # 3. Error recomputing install_identity after discovery must not fail discovery or store a version.
        def refused_second(*_args, **_kwargs):
            raise adapter_base.SourceReceiptVersionError("fixture", "2.4.0")

        for behavior, expected_healthy in ((lambda *_a, **_k: ok_discovery("2.4.0"), True), (refused_second, False)):
            with (self.subTest(expected_healthy=expected_healthy),
                  patch.object(registry, "install_identity", side_effect=[fourth, OSError("gone")]),
                  patch.object(adapter, "discover_for", side_effect=behavior)):
                result = registry.safe_discover("claude")
            self.assertEqual(result.healthy, expected_healthy)
            self.assertIsNone(registry.observed_version("claude", fourth))

        # 4. First-run retry ("changed before launch") recomputes identity before and after attempt 2.
        attempts = [0]

        def retry_after_update(*_args, **_kwargs):
            attempts[0] += 1
            if attempts[0] == 1:
                self.replace(self.binary, "#!/bin/sh\nexit 3\n")
                raise ProviderContextError("Provider configuration or executable changed before launch")
            return ok_discovery("2.5.0")

        with patch.object(adapter, "discover_for", side_effect=retry_after_update):
            retried = registry.safe_discover("claude")
        fifth = registry.install_identity("claude")
        self.assertTrue(retried.healthy)
        self.assertIsNone(registry.observed_version("claude", fourth))
        self.assertEqual(registry.observed_version("claude", fifth), ("2.5.0",))

    def test_both_spellings_of_a_windows_installation_give_one_identity(self):
        stamp = (1, 2, 3, 4, 5, 6)

        def files(*paths):
            return InstalledFiles("codex", "npm", tuple((PureWindowsPath(path), stamp) for path in paths))

        # The walk found the files through the \\?\ prefix and a link. Path.resolve() named the real directory.
        walked = files(r"\\?\C:\Link\npm\codex.cmd", r"\\?\UNC\server\share\Tools\codex.js")
        resolved = files(r"c:\real\NPM\CODEX.cmd", r"\\SERVER\share\tools\codex.js")
        real = {"\\\\?\\C:\\Link\\npm": "\\\\?\\C:\\Real\\npm"}
        with patch.object(install_fingerprint, "_WINDOWS", True), \
                patch("ntpath.realpath", lambda path: real.get(path, path)):
            self.assertEqual(walked.identity("one"), resolved.identity("one"))
            self.assertNotEqual(walked.identity("one"), resolved.identity("two"))
        # POSIX hashes the text of each path as before.
        posix = InstalledFiles("codex", "npm", ((PurePosixPath("/opt/npm/codex"), stamp),
                                                  (PurePosixPath("/opt/npm/gone"), None)))
        payload = json.dumps([f"{os.name}:{sys.platform}", "codex", "one", "npm",
                              [("/opt/npm/codex", stamp[1:]), ("/opt/npm/gone", None)]], ensure_ascii=True)
        with patch.object(install_fingerprint, "_WINDOWS", False):
            self.assertEqual(posix.identity("one").digest, sha256(payload.encode("ascii")).hexdigest())


@unittest.skipIf(os.name == "nt", "the fixture CLIs are POSIX scripts")
class ManagedRunEvidenceTests(unittest.TestCase):
    """Only a verified managed run writes evidence, and an unchanged installation needs no other."""

    setUp = council_fixture.TwoFamilyCouncilTests.setUp
    git = council_fixture.TwoFamilyCouncilTests.git
    commit = council_fixture.TwoFamilyCouncilTests.commit
    run_council = council_fixture.TwoFamilyCouncilTests.run_council
    runs = council_fixture.TwoFamilyCouncilTests.runs

    def installation(self, name):
        return self.engine.inspect_adapter(name)["installation"]

    def test_a_council_proves_receipts_until_the_binary_changes(self):
        path = InstallEvidence(self.engine.paths.state_dir).path
        self.assertEqual(self.installation("claude")["evidence"], "none")
        self.assertFalse(path.exists())  # Looking does not write.
        self.run_council("claimed")
        self.assertEqual(self.installation("claude")["proven"], [MANAGED_RUN])
        self.run_council()
        for name in ("claude", "codex"):
            report = self.installation(name)
            self.assertEqual((report["evidence"], report["layout"]), ("current", "single_file"))
            self.assertEqual(report["proven"], [MANAGED_RUN, SOURCE_READ_RECEIPT])
        before, runs = path.read_bytes(), len(self.runs())
        self.assertEqual(self.installation("claude")["evidence"], "current")
        self.assertEqual((path.read_bytes(), len(self.runs())), (before, runs))
        binary = self.home / "bin" / "claude"
        replacement = self.home / "bin" / "new"
        shutil.copy2(binary, replacement)
        replacement.replace(binary)
        self.assertEqual(self.installation("claude")["evidence"], "changed_same_version")
        self.assertEqual(self.installation("codex")["evidence"], "current")
        self.assertEqual(len(self.runs()), runs)

    def test_an_update_during_the_inspection_is_not_the_same_version(self):
        self.engine.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="claude")
        self.assertEqual(self.installation("claude")["evidence"], "current")
        binary, discover, updates = self.home / "bin" / "claude", self.engine.registry.safe_discover, []

        def updated(name, **options):
            found = discover(name, **options)
            if len(updates) < limit:
                updates.append(name)
                new = self.home / "bin" / "new"
                new.write_text(binary.read_text().replace("2.1.", f"2.{len(updates) + 1}."))
                new.chmod(0o755)
                new.replace(binary)
            return found

        for limit, evidence in ((1, "updated"), (9, "version_unknown")):
            with self.subTest(limit=limit), patch.object(self.engine.registry, "safe_discover", side_effect=updated), \
                    patch.object(self.engine.registry, "validate_adapter", return_value={}):
                self.assertEqual(self.installation("claude")["evidence"], evidence)
        self.assertEqual(self.installation("claude")["evidence"], "updated")

    def test_an_update_during_discovery_retries_without_misattributing_the_version(self):
        self.engine.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="claude")
        self.assertEqual(self.installation("claude")["evidence"], "current")
        registry, binary = self.engine.registry, self.home / "bin" / "claude"
        before = registry.install_identity("claude")
        (before_version,) = registry.observed_version("claude", before)
        original = ClaudeAdapter.discover_for
        updated = [False]

        def discover_while_updating(adapter, *args, **kwargs):
            if not updated[0]:
                updated[0] = True
                new = self.home / "bin" / "new"
                new.write_text(binary.read_text().replace("2.1.", "2.9."))
                new.chmod(0o755)
                new.replace(binary)
            return original(adapter, *args, **kwargs)

        seen_after_first = []
        discover = registry.safe_discover

        def spy_discover(name, **options):
            found = discover(name, **options)
            if not seen_after_first:
                seen_after_first.append(registry.observed_version("claude", before))
            return found

        with (patch.object(ClaudeAdapter, "discover_for", discover_while_updating),
              patch.object(registry, "safe_discover", side_effect=spy_discover),
              patch.object(registry, "validate_adapter", return_value={})):
            report = self.installation("claude")
        self.assertEqual(report["evidence"], "updated")
        # The first discovery must not have overwritten the old installation with the new version.
        self.assertEqual(seen_after_first, [(before_version,)])

    def test_a_refused_context_keeps_the_version_that_was_read(self):
        registry = self.engine.registry
        self.assertTrue(registry.safe_discover("claude").version)
        identity = registry.install_identity("claude")
        (version,) = registry.observed_version("claude", identity)
        for error, expected in ((ProviderContextError("fixture"), version),
                                (adapter_base.SourceReceiptVersionError("fixture", "9.9.9"), "9.9.9")):
            with self.subTest(expected=expected), patch.object(ClaudeAdapter, "discover_for", side_effect=error):
                self.assertFalse(registry.safe_discover("claude").healthy)
                self.assertEqual(registry.observed_version("claude", identity), (expected,))

    def test_an_installation_that_proves_nothing_still_names_its_layout(self):
        find = type(self.engine.registry.get("codex"))._find_binary
        binary = self.root / "package" / "bin" / "codex"
        (binary.parent.parent / "codex-resources").mkdir(parents=True)
        binary.parent.mkdir()
        shutil.copy2(self.home / "bin" / "codex", binary)
        with patch.object(type(self.engine.registry.get("codex")), "_find_binary",
                          lambda adapter: str(binary) if adapter.name == "codex" else find(adapter)):
            report = self.installation("codex")
        self.assertEqual((report["layout"], report["evidence"], report["proven"]), ("unrecognized_package", "none", []))

    def test_recording_starts_no_cli_and_needs_a_version_from_this_installation(self):
        registry = self.engine.registry
        launched = registry.install_identity("claude")
        result = RunResult("claude", True, "done")
        with patch.object(registry, "safe_discover", side_effect=AssertionError("no probe after a run")):
            self.engine._record_install_evidence("claude", launched, "claude", result, {})
        self.assertEqual(self.installation("claude")["evidence"], "none")  # This call reads the version.
        with patch.object(registry, "safe_discover", side_effect=AssertionError("no probe after a run")):
            self.engine._record_install_evidence("claude", launched, "claude", result, {})
        report = self.installation("claude")
        self.assertEqual((report["evidence"], report["proven"]), ("current", [MANAGED_RUN]))
        self.assertIn("2.1.", report["verified_version"])
        # A reading of other bytes, or of some of the sources, proves no receipt.
        pinned = {"a.txt": "1" * 64, "b.txt": "2" * 64}
        reads = tuple(required_reads(pinned).values())
        other = tuple(required_reads({**pinned, "b.txt": "3" * 64}).values())
        for found, proven in ((None, False), ((), False), (reads[:1], False), (other, False), (reads, True)):
            with self.subTest(found=found):
                result = RunResult("claude", True, "done", raw_metadata={"source_reads": found})
                self.engine._record_install_evidence("claude", launched, "claude", result, pinned)
                self.assertEqual(SOURCE_READ_RECEIPT in self.installation("claude")["proven"], proven)
        binary = self.home / "bin" / "claude"
        shutil.copy2(binary, self.home / "bin" / "new")
        (self.home / "bin" / "new").replace(binary)
        self.assertIsNone(registry.observed_version("claude", registry.install_identity("claude")))

    def test_a_profile_that_is_registered_again_starts_without_evidence(self):
        run = lambda: self.engine.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="claude")
        ids = {"claude": "1" * 32}
        with patch.object(self.engine, "auth_profile_registration_id", ids.get):
            self.installation("claude")  # Reads the version.
            run()
            self.assertEqual(self.installation("claude")["evidence"], "current")
            for other in ("2" * 32, None):
                ids["claude"] = other
                with self.subTest(registration=other):
                    report = self.installation("claude")
                    self.assertEqual((report["evidence"], report["verified_version"], report["proven"]), ("none", None, []))
            ids["claude"] = "2" * 32
            run()
            self.assertEqual(self.installation("claude")["evidence"], "current")
            # A run of the removed registration can end later. It does not change the evidence of the present one.
            ids["claude"] = "1" * 32
            run()
            ids["claude"] = "2" * 32
            self.assertEqual(self.installation("claude")["evidence"], "current")

    def test_a_late_record_does_not_replace_the_evidence_of_a_newer_installation(self):
        registry, binary = self.engine.registry, self.home / "bin" / "claude"
        self.installation("claude")  # Reads the version.
        launched, locked = registry.install_identity("claude"), InstallEvidence._locked
        waiting = [True]

        def wait(evidence):
            if waiting:
                waiting.clear()
                shutil.copy2(binary, binary.with_name("new"))
                binary.with_name("new").replace(binary)
                self.installation("claude")
                self.engine.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="claude")
                self.assertEqual(self.installation("claude")["evidence"], "current")
            return locked(evidence)

        with patch.object(InstallEvidence, "_locked", wait):
            self.engine._record_install_evidence("claude", launched, "claude", RunResult("claude", True, "done"), {})
        self.assertEqual(waiting, [])
        self.assertEqual(self.installation("claude")["evidence"], "current")

    def test_evidence_belongs_to_the_installation_that_started(self):
        link = self.home / "bin" / "claude"
        first, second = self.home / "first", self.home / "second"
        script = link.read_text()
        first.write_text(script)
        back = f"os.symlink({str(first)!r}, {str(link)!r} + '.new'); os.replace({str(link)!r} + '.new', {str(link)!r}); sys.exit()\n"
        second.write_text(script.replace("        sys.exit()\n", "        " + back))
        for path in (first, second):
            path.chmod(0o755)
        link.unlink()
        link.symlink_to(first)
        self.assertEqual(self.installation("claude")["evidence"], "none")  # Reads the version of the first one.
        identify = self.engine._install_identity

        def switch(name):
            identity = identify(name)
            link.unlink()
            link.symlink_to(second)
            return identity

        with patch.object(self.engine, "_install_identity", side_effect=switch):
            result = self.engine.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="claude")
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(link.resolve(), first)
        self.assertEqual(self.installation("claude")["evidence"], "none")
        self.engine.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="claude")
        self.assertEqual(self.installation("claude")["evidence"], "current")

    def test_evidence_waits_for_the_verified_end_of_the_attempt(self):
        def run():
            return self.engine.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="claude")

        self.installation("claude")  # Reads the version.
        with patch.object(self.engine.store, "record_attempt_finish", side_effect=RuntimeError("the lease is lost")), \
                self.assertRaisesRegex(RuntimeError, "the lease is lost"):
            run()
        kept = self.engine._install_proofs, self.engine._verified_attempts
        self.assertEqual((self.installation("claude")["evidence"], *kept), ("none", {}, {}))
        release, record, order = self.engine.store.release_session, self.engine._record_install_evidence, []

        # The result does not wait for the ledger again, which another process can lock at any time.
        ledger = patch.object(self.engine.store, "_connect", side_effect=AssertionError("the ledger is opened again"))
        self.addCleanup(patch.stopall)

        def released(session_id, **options):
            result = release(session_id, **options)
            order.append(options["status"])
            order.append(self.engine.store.list_tasks(project_id=self.council.project.project_id, limit=1)[0].status)
            if options["status"] == "completed":  # Releasing again at the end of the run changes nothing.
                ledger.start()
            return result

        def recorded(*args):
            order.append("evidence")
            record(*args)
            ledger.stop()

        with patch.object(self.engine.store, "release_session", side_effect=released), \
                patch.object(self.engine, "_record_install_evidence", side_effect=recorded):
            run()
        self.assertEqual(order[:3], ["completed", TaskStatus.SUCCEEDED, "evidence"])
        self.assertEqual((self.installation("claude")["evidence"], *kept), ("current", {}, {}))

    def test_failed_runs_and_self_updating_clis_prove_nothing(self):
        binary = self.home / "bin" / "claude"
        script = binary.read_text()
        update = 'import shutil; shutil.copy2(sys.argv[0], sys.argv[0] + ".new"); os.replace(sys.argv[0] + ".new", sys.argv[0]); sys.exit()\n'
        silent = "sys.exit()\n"  # A clean exit whose result holds no answer.
        for tail, status in (("sys.exit(3)\n", TaskStatus.FAILED), (update, TaskStatus.SUCCEEDED), (silent, TaskStatus.FAILED)):
            with self.subTest(tail=tail):
                body = script.replace("        sys.exit()\n", "        " + tail)
                if tail is silent:
                    body = body.replace("result=text", "result=''")
                binary.write_text(body)
                result = self.engine.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="claude")
                self.assertEqual(result.task.status, status)
                self.assertEqual(self.installation("claude")["evidence"], "none")


if __name__ == "__main__":
    unittest.main()
