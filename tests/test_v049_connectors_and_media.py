"""Offline tests for the v0.4.9 connector verifier and media pipeline."""

import io
import os
import socket
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from oksoko.connector_kit import (
    CONNECTOR_SDK_VERSION,
    ReferenceConnector,
    reference_connectors,
    verify_connector_contract,
)
from oksoko.connectors import ConnectorRegistry, ToolConnector
from oksoko.media_pipeline import (
    MEDIA_TOOLS,
    MediaLimits,
    MediaPipelineError,
    discover_media_tools,
    validate_media_file,
)


def _no_network(*args, **kwargs):
    raise AssertionError("network access attempted")


def _no_exec(*args, **kwargs):
    raise AssertionError("process execution attempted")


class _OfflineGuard(unittest.TestCase):
    def setUp(self):
        for target in ("socket.socket", "socket.create_connection", "socket.getaddrinfo",
                       "subprocess.Popen", "subprocess.run", "os.system"):
            patcher = patch(target, side_effect=_no_network if target.startswith("socket") else _no_exec)
            patcher.start()
            self.addCleanup(patcher.stop)


class ConnectorVerifierTests(_OfflineGuard):
    def test_sdk_version_is_explicit(self):
        self.assertEqual(CONNECTOR_SDK_VERSION, "1.0")

    def test_reference_inventory(self):
        connectors = reference_connectors()
        self.assertEqual([c.connector_id for c in connectors],
                         ["github", "gitlab", "web_research", "calendar", "social"])
        for connector in connectors:
            descriptor = connector.descriptor()
            self.assertFalse(descriptor["network"])
            self.assertEqual(descriptor["contract_version"], CONNECTOR_SDK_VERSION)
        ConnectorRegistry(connectors)  # IDs are unique and contracts valid

    def test_reference_connectors_pass_verifier(self):
        for connector in reference_connectors():
            with self.subTest(connector=connector.connector_id):
                report = verify_connector_contract(connector, expected_actions=connector.allowed_actions)
                self.assertTrue(report.ok, report.checks)
                self.assertEqual(
                    [name for name, _, _ in report.checks],
                    ["sdk_version", "capability_discovery", "workspace_permission_ceiling",
                     "single_use_approval", "secret_redaction", "failure_handling"],
                )

    def test_reference_read_actions_skip_approval_and_writes_require_it(self):
        github = ReferenceConnector("github")
        self.assertFalse(github.requires_approval("list_issues"))
        self.assertTrue(github.requires_approval("comment"))
        registry = ConnectorRegistry([github])
        registry.allow("w", "p", "github", "list_issues")
        result = registry.execute("w", "p", "github", "list_issues", {"repo": "x"})
        self.assertEqual(result["status"], "offline-reference")

    def test_verifier_reports_wrong_version(self):
        connector = ReferenceConnector("github")
        connector.contract_version = "0.9"
        report = verify_connector_contract(connector)
        self.assertFalse(report.ok)
        self.assertEqual(report.failures, ("sdk_version",))

    def test_verifier_reports_expected_inventory_mismatch(self):
        report = verify_connector_contract(ReferenceConnector("calendar"), expected_actions={"list_events"})
        self.assertEqual(report.failures, ("capability_discovery",))

    def test_verifier_flags_approval_exempt_action(self):
        report = verify_connector_contract(ReferenceConnector("github"), approval_action="list_issues")
        self.assertEqual(report.failures, ("single_use_approval",))

    def test_verifier_does_not_run_connector_handlers(self):
        class Tripwire(ToolConnector):
            connector_id = "tripwire"
            allowed_actions = frozenset({"act"})

            def dry_run(self, action, parameters):
                raise AssertionError("handler ran")

            def execute(self, action, parameters):
                raise AssertionError("handler ran")

        self.assertTrue(verify_connector_contract(Tripwire()).ok)

    def test_verifier_reports_invalid_connector_without_raising(self):
        class Empty(ToolConnector):
            connector_id = "empty"
            allowed_actions = frozenset()

            def dry_run(self, action, parameters):
                return {}

            def execute(self, action, parameters):
                return {}

        report = verify_connector_contract(Empty())
        self.assertFalse(report.ok)
        self.assertIn("registration", report.failures)

    def test_report_details_never_contain_probe_secret(self):
        report = verify_connector_contract(ReferenceConnector("social"))
        self.assertNotIn("ghp_", repr(report))


class MediaFixture(_OfflineGuard):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.root = base / "workspace"
        self.root.mkdir()
        self.outside = base / "outside"
        self.outside.mkdir()

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return name

    @staticmethod
    def zip_bytes(entries):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, data in entries.items():
                archive.writestr(name, data)
        return buffer.getvalue()


class MediaValidationTests(MediaFixture):
    def test_accepts_each_kind(self):
        samples = {
            "a.pdf": (b"%PDF-1.7\n%%EOF", "pdf"),
            "a.docx": (self.zip_bytes({"[Content_Types].xml": "<x/>"}), "office"),
            "a.doc": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 32, "office"),
            "a.png": (b"\x89PNG\r\n\x1a\n" + b"\0" * 16, "image"),
            "a.jpg": (b"\xff\xd8\xff\xe0" + b"\0" * 16, "image"),
            "a.webp": (b"RIFF\x10\0\0\0WEBPVP8 ", "image"),
            "a.wav": (b"RIFF\x10\0\0\0WAVEfmt ", "audio"),
            "a.mp3": (b"ID3\x03\0\0\0\0\0\0", "audio"),
            "a.flac": (b"fLaC\0\0\0\0", "audio"),
            "dir/a.mp4": (b"\0\0\0\x18ftypisom\0\0\0\0", "video"),
            "a.webm": (b"\x1a\x45\xdf\xa3\x01\0\0\0", "video"),
            "a.avi": (b"RIFF\x10\0\0\0AVI LIST", "video"),
        }
        for name, (data, kind) in samples.items():
            with self.subTest(name=name):
                self.write(name, data)
                report = validate_media_file(self.root, name)
                self.assertEqual((report.kind, report.size_bytes, report.relative_path), (kind, len(data), name))
                self.assertEqual(len(report.sha256), 64)

    def test_rejects_traversal_and_absolute_paths(self):
        (self.outside / "x.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        self.write("ok.png", b"\x89PNG\r\n\x1a\n")
        for bad in ("../outside/x.png", "a/../ok.png", "./ok.png", "ok.png/", "//ok.png",
                    str(self.outside / "x.png"), "", "a\\b.png", "ok\x00.png"):
            with self.subTest(path=bad), self.assertRaises(MediaPipelineError):
                validate_media_file(self.root, bad)

    def test_rejects_symlinks(self):
        target = self.outside / "x.png"
        target.write_bytes(b"\x89PNG\r\n\x1a\n")
        (self.root / "link.png").symlink_to(target)
        (self.root / "dirlink").symlink_to(self.outside, target_is_directory=True)
        self.write("real.png", b"\x89PNG\r\n\x1a\n")
        (self.root / "inner.png").symlink_to(self.root / "real.png")
        for bad in ("link.png", "dirlink/x.png", "inner.png"):
            with self.subTest(path=bad), self.assertRaises(MediaPipelineError):
                validate_media_file(self.root, bad)

    def test_rejects_symlinked_workspace_root(self):
        self.write("ok.png", b"\x89PNG\r\n\x1a\n")
        alias = self.outside / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(MediaPipelineError):
            validate_media_file(alias, "ok.png")

    def test_rejects_non_regular_and_missing_files(self):
        (self.root / "folder.png").mkdir()
        for bad in ("folder.png", "missing.png"):
            with self.subTest(path=bad), self.assertRaises(MediaPipelineError):
                validate_media_file(self.root, bad)
        if hasattr(os, "mkfifo"):
            os.mkfifo(self.root / "pipe.png")
            with self.assertRaises(MediaPipelineError):
                validate_media_file(self.root, "pipe.png")

    def test_rejects_extension_and_magic_mismatch(self):
        self.write("fake.png", b"%PDF-1.7")
        self.write("fake.pdf", b"\x89PNG\r\n\x1a\n")
        self.write("notes.txt", b"hello")
        self.write("fake.docx", b"not a zip at all")
        self.write("empty.png", b"")
        for bad in ("fake.png", "fake.pdf", "notes.txt", "fake.docx", "empty.png"):
            with self.subTest(path=bad), self.assertRaises(MediaPipelineError):
                validate_media_file(self.root, bad)

    def test_size_limits_are_per_kind(self):
        self.write("big.png", b"\x89PNG\r\n\x1a\n" + b"\0" * 100)
        self.write("ok.pdf", b"%PDF-1.7" + b"\0" * 100)
        limits = MediaLimits(max_bytes={"image": 50})
        with self.assertRaises(MediaPipelineError):
            validate_media_file(self.root, "big.png", limits=limits)
        self.assertEqual(validate_media_file(self.root, "ok.pdf", limits=limits).kind, "pdf")

    def test_corrupt_office_zip_is_rejected(self):
        self.write("bad.docx", b"PK\x03\x04garbage-garbage-garbage")
        with self.assertRaises(MediaPipelineError):
            validate_media_file(self.root, "bad.docx")

    def test_office_zip_caps(self):
        self.write("many.xlsx", self.zip_bytes({f"f{i}": "x" for i in range(5)}))
        with self.assertRaises(MediaPipelineError):
            validate_media_file(self.root, "many.xlsx", limits=MediaLimits(max_zip_entries=3))
        self.write("bomb.docx", self.zip_bytes({"a": "0" * 200_000}))
        with self.assertRaises(MediaPipelineError):
            validate_media_file(self.root, "bomb.docx")  # ratio cap
        with self.assertRaises(MediaPipelineError):
            validate_media_file(self.root, "bomb.docx", limits=MediaLimits(max_zip_ratio=10**9,
                                                                         max_zip_uncompressed_bytes=1000))
        self.write("evil.pptx", self.zip_bytes({"../escape.xml": "x"}))
        with self.assertRaises(MediaPipelineError):
            validate_media_file(self.root, "evil.pptx")

    def test_timeout_cap_uses_injected_clock(self):
        self.write("a.png", b"\x89PNG\r\n\x1a\n" + b"\0" * 16)
        ticks = iter([0.0, 100.0, 100.0, 100.0])
        with self.assertRaises(MediaPipelineError):
            validate_media_file(self.root, "a.png", limits=MediaLimits(timeout_seconds=1),
                                clock=lambda: next(ticks))


class ToolDiscoveryTests(MediaFixture):
    def make_tool(self, directory, name, mode=0o755):
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        path.write_text("#!/bin/sh\nexit 99\n")
        path.chmod(mode)
        return path

    def test_discovers_without_executing(self):
        bin_dir = self.outside / "bin"
        self.make_tool(bin_dir, "ffmpeg")
        self.make_tool(bin_dir, "pdftotext")
        bin_dir.chmod(0o755)
        found = discover_media_tools(str(bin_dir))
        self.assertEqual(tuple(found), MEDIA_TOOLS)
        self.assertTrue(found["ffmpeg"].available)
        self.assertEqual(found["ffmpeg"].path, str(bin_dir / "ffmpeg"))
        self.assertTrue(found["pdftotext"].available)
        for missing in ("ffprobe", "magick", "whisper"):
            self.assertFalse(found[missing].available)

    def test_missing_tools_are_not_an_error(self):
        found = discover_media_tools(str(self.outside / "empty"))
        self.assertFalse(any(tool.available for tool in found.values()))

    def test_ignores_workspace_relative_and_writable_locations(self):
        inside = self.root / "bin"
        self.make_tool(inside, "ffmpeg")
        writable = self.outside / "writable"
        self.make_tool(writable, "ffprobe")
        writable.chmod(0o777)
        self.addCleanup(writable.chmod, 0o755)
        non_executable = self.outside / "plain"
        self.make_tool(non_executable, "magick", mode=0o644)
        found = discover_media_tools(
            os.pathsep.join(["relative/bin", str(inside), str(writable), str(non_executable)]),
            workspace_root=self.root,
        )
        self.assertFalse(any(tool.available for tool in found.values()))
        self.assertIn("workspace", found["ffmpeg"].reason)
        self.assertIn("writable", found["ffprobe"].reason)

    def test_discovery_does_not_run_anything(self):
        # _OfflineGuard makes subprocess and os.system raise if touched.
        discover_media_tools()


if __name__ == "__main__":
    unittest.main()
