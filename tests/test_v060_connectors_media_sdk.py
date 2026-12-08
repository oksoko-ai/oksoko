"""Offline integration checks for scoped HTTPS, OOXML and SDK compliance."""

import io
import json
import socket
import tempfile
import unittest
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.kimi import KimiCodeAdapter
from oksoko.connector_scoped_api import CustomAPIConnector, GitLabConnector
from oksoko.connectors import ConnectorError, ConnectorRegistry, LocalEchoConnector, real_connectors
from oksoko.media_pipeline import MediaExtractor, MediaLimits, MediaPipelineError
from oksoko.sdk_compliance import verify_adapter_compliance, verify_connector_compliance


class Response(io.BytesIO):
    def __init__(self, data=b"{}", status=200, **headers):
        super().__init__(data)
        self.status = status
        self.headers = headers


class ScopedAPITests(unittest.TestCase):
    def setUp(self):
        self.opener = Mock()
        self.resolver = Mock(return_value=[(socket.AF_INET, 1, 0, "", ("8.8.8.8", 443))])
        self.options = dict(opener=self.opener, resolver=self.resolver, timeout=2, max_response_bytes=512)
        self.api = CustomAPIConnector(["api.example"], **self.options)
        self.url = "https://api.example/v1"
        self.gitlab = GitLabConnector(token="opaque-canary", **self.options)

    def test_gitlab_metadata_projection_and_pinning(self):
        for action, resource in (("read_issue", "issues"), ("read_merge_request", "merge_requests")):
            self.opener.return_value = Response(b'{"iid":4,"title":"opaque-canary","description":"omit"}')
            result = self.gitlab.execute(action, {"project": "group/repo", "iid": 4})
            self.assertEqual(result, {"iid": 4, "title": "[REDACTED]"})
            req, addresses = self.opener.call_args.args
            self.assertEqual(req.full_url, f"https://gitlab.com/api/v4/projects/group%2Frepo/{resource}/4")
            self.assertEqual(tuple(map(str, addresses)), ("8.8.8.8",))
            self.assertLessEqual(self.opener.call_args.kwargs["timeout"], 2)
        with self.assertRaises(ConnectorError):
            self.gitlab.execute("post", {})
        with self.assertRaises(ConnectorError):
            self.gitlab.execute("read_issue", {"project": "../admin", "iid": 4})

    def test_mixed_dns_rejected_before_open(self):
        for destination in ("127.0.0.1", "::1", "10.0.0.4", "169.254.169.254", "fd00::1"):
            with self.subTest(destination=destination):
                self.resolver.return_value = [(0, 0, 0, "", (ip, 443)) for ip in ("8.8.8.8", destination)]
                for connector, action, params in ((self.api, "get", {"url": self.url}),
                                                  (self.gitlab, "read_issue", {"project": "1", "iid": 1})):
                    with self.assertRaises(ConnectorError):
                        connector.execute(action, params)
        self.opener.assert_not_called()

    def test_allowlist_and_scheme(self):
        for hosts in ([], ["127.0.0.1"], ["169.254.169.254"], ["::1"]):
            with self.assertRaises((ConnectorError, ValueError)):
                CustomAPIConnector(hosts)
        for url in ("http://api.example/", "https://elsewhere.example/", "https://api.example:99/",
                    "https://user@api.example/", "https://api.example.attacker/"):
            with self.assertRaises(ConnectorError):
                self.api.execute("get", {"url": url})
        self.resolver.assert_not_called()

    def test_mutation_confirmation_and_redaction(self):
        registry = ConnectorRegistry([self.api])
        for action in ("post", "put", "patch", "delete"):
            scope = ("workspace", "project", "custom_api", action)
            params = {"url": self.url + "?api_key=hidden", "body": {"password": "hidden"}}
            registry.allow(*scope)
            for invoke in (lambda: self.api.execute(action, params), lambda: registry.execute(*scope, params)):
                with self.assertRaises(ConnectorError):
                    invoke()
            ticket = registry.prepare_approval(*scope, params)
            self.assertNotIn("hidden", repr(ticket.preview))
            self.opener.return_value = Response(b'{"nested":{"access_token":"hidden","echo":"hidden"}}')
            confirmation = {"approval_token": ticket.token, "approval_digest": ticket.digest}
            result = registry.execute(*scope, params, **confirmation)
            self.assertNotIn("hidden", repr(result))
            self.assertEqual(self.opener.call_args.args[0].get_method(), action.upper())
            with self.assertRaises(ConnectorError):
                registry.execute(*scope, params, **confirmation)
        self.assertEqual(self.opener.call_count, 4)

    def test_dns_timeout_prevents_dispatch(self):
        with patch("oksoko.connector_web_research.Future.result", side_effect=TimeoutError):
            with self.assertRaises(ConnectorError):
                self.api.execute("get", {"url": self.url})
        self.opener.assert_not_called()

    def test_response_bounds_redirects_and_errors(self):
        for response in (Response(b" " * 513), Response(**{"Content-Length": "513"}),
                         Response(status=307, Location="https://api.example/again"), Response(b"secret invalid json")):
            self.opener.reset_mock()
            self.opener.return_value = response
            with self.assertRaises(ConnectorError) as error:
                self.api.execute("get", {"url": self.url})
            self.assertNotIn("secret", str(error.exception))
            self.opener.assert_called_once()
        self.opener.side_effect = RuntimeError("opaque-canary")
        with self.assertRaises(ConnectorError) as error:
            self.gitlab.execute("read_issue", {"project": "1", "iid": 1})
        self.assertNotIn("opaque-canary", str(error.exception))


class OfficeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.extractor = MediaExtractor(self.root)

    def archive(self, suffix, parts):
        path = self.root / ("test." + suffix)
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, xml in parts.items():
                archive.writestr(name, xml)
        return path.name

    def test_docx_stream_and_unicode_truncation(self):
        path = self.archive("docx", {"word/document.xml":
                            '<w:p xmlns:w="word"><w:t>Hello</w:t><w:t> 🌍</w:t></w:p>'})
        self.assertEqual(self.extractor.extract_office_text(path), "Hello 🌍")
        small = MediaExtractor(self.root, limits=MediaLimits(max_output_bytes=8))
        self.assertEqual(small.extract_office_text(path), "Hello ")

    def test_pptx_numeric_order(self):
        path = self.archive("pptx", {f"ppt/slides/slide{i}.xml": f"<p><t>{i}</t></p>" for i in (10, 2)})
        self.assertEqual(self.extractor.extract_office_text(path), "2\n10")

    def test_xlsx_shared_inline_and_numeric_cells(self):
        path = self.archive("xlsx", {"xl/sharedStrings.xml": "<sst><si><t>North</t></si></sst>",
                            "xl/worksheets/sheet1.xml":
                            '<row><c t="s"><v>0</v></c><c><v>42</v></c><c><is><t>East</t></is></c></row>'})
        self.assertEqual(self.extractor.extract_office_text(path), "North\n42\nEast")

    def test_xml_and_archive_limits(self):
        for xml in ('<!DOCTYPE x [<!ENTITY a "boom">]><t>&a;</t>', "<t>invalid", "<t>" + "a" * 50000 + "</t>"):
            path = self.archive("docx", {"word/document.xml": xml})
            with self.assertRaises(MediaPipelineError):
                self.extractor.extract_office_text(path)
        path = self.archive("docx", {"word/document.xml": "<t>small</t>", "unused": "a" * 50})
        with self.assertRaises(MediaPipelineError):
            MediaExtractor(self.root, limits=MediaLimits(max_zip_uncompressed_bytes=32)).extract_office_text(path)
        self.assertFalse(list(self.root.glob(".oksoko-media-*")))

    def test_office_deadline_and_directory_cap(self):
        path = self.archive("docx", {"word/document.xml": "<p><t>Hello</t></p>"})
        with self.assertRaises(MediaPipelineError):
            MediaExtractor(self.root, limits=MediaLimits(max_zip_directory_bytes=32)).extract_office_text(path)
        now = 100.0
        parser = ET.XMLParser

        def delayed_parser(**options):
            nonlocal now
            now += self.extractor.limits.timeout_seconds + 1
            return parser(**options)

        with patch("oksoko.media_pipeline.time.monotonic", side_effect=lambda: now), \
                patch("oksoko.media_pipeline.ET.XMLParser", side_effect=delayed_parser):
            with self.assertRaises(MediaPipelineError) as failure:
                self.extractor.extract_office_text(path)
        self.assertEqual(failure.exception.code, "timeout")
        self.assertFalse(list(self.root.glob(".oksoko-media-*")))

    def test_category_size_caps_and_containment(self):
        for kind, filename, contents, method in (
                ("pdf", "a.pdf", b"%PDF-1", "extract_pdf_text"), ("image", "a.gif", b"GIF89a", "inspect_image"),
                ("audio", "a.mp3", b"ID3", "extract_audio"), ("video", "a.webm", b"\x1a\x45\xdf\xa3", "probe_media"),
                ("office", "a.docx", b"PK", "extract_office_text")):
            (self.root / filename).write_bytes(contents)
            extractor = MediaExtractor(self.root, limits=MediaLimits(max_bytes={kind: 1}))
            with self.assertRaisesRegex(MediaPipelineError, "size limit"):
                getattr(extractor, method)(filename)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "out.docx"
            target.touch()
            (self.root / "link.docx").symlink_to(target)
            with self.assertRaises(MediaPipelineError):
                self.extractor.extract_office_text("link.docx")


class ComplianceTests(unittest.TestCase):
    def test_builtin_and_external_reports(self):
        class External(FakeAdapter):
            pass
        for adapter in (FakeAdapter("demo"), External("external"), KimiCodeAdapter()):
            report = verify_adapter_compliance(adapter)
            self.assertTrue(report.ok, report)
            self.assertTrue(json.loads(json.dumps(report.to_dict()))["ok"])
        for connector in real_connectors(custom_api_hosts=["api.example"]):
            report = verify_connector_compliance(connector)
            self.assertTrue(report.ok, report)

    def test_author_supplied_ceilings_and_discovery_secret(self):
        class Leaky(FakeAdapter):
            def discover(self):
                state = super().discover()
                return replace(state, notes="Authorization: Bearer sdk-offline-private-canary")

        report = verify_adapter_compliance(Leaky("leaky"))
        self.assertFalse(report.to_dict()["checks"]["discovery_redaction"])
        self.assertNotIn("sdk-offline-private-canary", repr(report))
        self.assertFalse(verify_adapter_compliance(FakeAdapter("example"), permission_ceiling=()).ok)
        self.assertFalse(verify_connector_compliance(LocalEchoConnector(), approval_action="echo").ok)

    def test_broken_plugins_produce_safe_failures(self):
        class Broken(FakeAdapter):
            def capabilities(self):
                raise RuntimeError("private-value")

        class Ambiguous(LocalEchoConnector):
            def requires_approval(self, action):
                return None

        for plugin, verify in ((Broken("bad"), verify_adapter_compliance), (Ambiguous(), verify_connector_compliance),
                               (object(), verify_adapter_compliance), (object(), verify_connector_compliance)):
            report = verify(plugin)
            self.assertFalse(report.ok)
            self.assertNotIn("private-value", repr(report))
        for plugin, verify in ((FakeAdapter("bad"), verify_adapter_compliance),
                               (LocalEchoConnector(), verify_connector_compliance)):
            plugin.contract_version = "1.9"
            self.assertFalse(verify(plugin).ok)
