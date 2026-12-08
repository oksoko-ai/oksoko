"""Offline HTTP coverage for panel connectors and workspace media extraction."""

from __future__ import annotations

import json
import os
import socket
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from email.message import Message
from http.cookies import SimpleCookie
from pathlib import Path
from unittest.mock import Mock, patch

if __package__:
    from . import test_v057_auth_flow_and_api as fixture
    from .test_v060_connectors_media_sdk import Response
else:
    import test_v057_auth_flow_and_api as fixture
    from test_v060_connectors_media_sdk import Response

from oksoko.connector_github import GitHubConnector
from oksoko.connector_scoped_api import CustomAPIConnector, GitLabConnector
from oksoko.connector_web_research import WebResearchConnector
from oksoko.connectors import ConnectorError, real_connectors
from oksoko.core import PolicyViolationError
from oksoko.media_pipeline import MEDIA_TOOLS, MediaLimits, ToolDiscovery
from oksoko.web import SESSION_COOKIE, PanelServer

API = "/api/connectors"
STATIC = Path(__file__).resolve().parents[1] / "src/oksoko/ui/static/js"
CANARY = "ghp_" + "x" * 30
OPAQUE = "request-credential-canary"


class ConnectorsAndMediaTests(fixture.LocalStateCase):
    def setUp(self):
        super().setUp()
        self.project_root = self.root / "project"
        other_root = self.root / "other"
        self.project_root.mkdir()
        other_root.mkdir()
        self.project = self.engine.init_project(self.project_root, allowed_providers=["fixture"]).project_id
        self.other = self.engine.init_project(other_root, allowed_providers=["fixture"]).project_id
        self.media = f"/api/projects/{self.project}/media/extract"
        self.server = self.run_server(PanelServer, remote_origin=fixture.REMOTE)

        self.github_runner = Mock(return_value=json.dumps({"title": CANARY}).encode())
        self.lookup_gh = self.enterContext(patch("oksoko.connector_github.find_executable_on_path",
                                                return_value="/offline/bin/gh"))
        self.enterContext(patch("oksoko.web.GitHubConnector", side_effect=self.github))
        self.resolver = Mock(side_effect=self.resolve)
        self.opener = Mock(side_effect=self.open)
        self.factory = self.enterContext(patch("oksoko.web.real_connectors", side_effect=lambda: [
            self.github(), GitLabConnector(resolver=self.resolver, opener=self.opener),
            WebResearchConnector(resolver=self.resolver, opener=self.opener, max_response_bytes=256),
        ]))
        self.enterContext(patch("oksoko.web.CustomAPIConnector", side_effect=self.custom))

    def github(self):
        return GitHubConnector(runner=self.github_runner)

    def custom(self, hosts, **kwargs):
        return CustomAPIConnector(hosts, resolver=self.resolver, opener=self.opener, **kwargs)

    @staticmethod
    def resolve(host, port, **kwargs):
        addresses = ["8.8.8.8"]
        if host == "mixed.example":
            addresses.append("192.168.1.1")
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (ip, port)) for ip in addresses]

    @staticmethod
    def open(request, addresses, *, timeout):
        if request.host == "gitlab.com":
            return Response(json.dumps({"iid": 7, "title": "Issue", "description": CANARY}).encode())
        if request.host == "research.example":
            html = (f"<title>Research</title><p>{CANARY}</p>" if "/big" not in request.full_url
                    else "<p>" + "x" * 300 + "</p>")
            response = Response(html.encode())
            response.headers = Message()
            response.headers["Content-Type"] = "text/html"
            return response
        return Response(json.dumps({"echo": OPAQUE, "authentication_token": CANARY, "ok": True}).encode())

    def request(self, method, path, expected=200, *, data=None, bearer=True, headers=None, cookie_out=None):
        outgoing = {"Origin": self.server.origin}
        if bearer:
            outgoing["Authorization"] = f"Bearer {self.server.token}"
        if data is not None:
            outgoing["Content-Type"] = "application/json"
        outgoing.update(headers or {})
        with closing(self.connection(*self.server.server_address, timeout=10)) as connection:
            connection.request(method, path, body=None if data is None else json.dumps(data), headers=outgoing)
            with connection.getresponse() as response:
                raw = response.read()
                statuses = expected if isinstance(expected, tuple) else (expected,)
                self.assertIn(response.status, statuses, raw)
                if cookie_out is not None:
                    cookie_out.load(response.getheader("Set-Cookie"))
                return json.loads(raw)

    def post(self, route, data, expected=200, **kwargs):
        return self.request("POST", API + route, expected, data=data, **kwargs)

    def status(self, project=None):
        return self.request("GET", API + "/status" + (f"?project_id={project}" if project else ""))

    def action(self, connector, action, **params):
        return {"project_id": self.project, "connector": connector, "action": action, "params": params}

    def grant(self, action, granted=True, **kwargs):
        scope = {key: action[key] for key in ("project_id", "connector", "action")}
        return self.post("/grant", {**scope, "granted": granted}, **kwargs)

    def test_status_is_lazy_and_grants_are_project_and_process_local(self):
        self.factory.assert_not_called()
        self.request("GET", API + "/status", 401, bearer=False)
        self.factory.assert_not_called()
        status = self.status()
        self.factory.assert_called_once_with()
        self.assertEqual(status["grant_lifetime"], "panel_process")
        self.assertEqual(status["custom_api_hosts_lifetime"], "panel_process")
        self.assertEqual(status["custom_api_hosts"], [])
        connectors = {item["connector_id"]: item for item in status["connectors"]}
        self.assertEqual(set(connectors), {item.connector_id for item in real_connectors(custom_api_hosts=["api.example"])})
        self.assertTrue(connectors["github"]["available"])
        self.assertTrue(connectors["github"]["authenticated"])
        self.assertEqual(self.github_runner.call_args.args[0],
                         ["/offline/bin/gh", "auth", "status", "--hostname", "github.com"])
        self.assertNotIn(CANARY, repr(status))
        self.assertEqual(connectors["gitlab"]["host"], "gitlab.com")
        self.assertTrue(connectors["gitlab"]["pinned"])
        action = self.action("github", "repo_info", repo="team/project")
        self.post("/preview", action, 400)
        self.grant(action)
        scopes = [self.status(project)["connectors"] for project in (self.project, self.other)]
        self.assertEqual([[a for item in scope for a in item["authorized_actions"]] for scope in scopes],
                         [["repo_info"], []])
        self.post("/execute", {**action, "project_id": self.other}, 400)
        self.grant(action, False)
        self.post("/execute", action, 400)
        self.grant({**action, "action": "unknown"}, expected=400)
        self.grant({**action, "project_id": "a" * 32}, expected=404)
        self.request("GET", API + "/status?project_id=x&project_id=y", 400)
        self.lookup_gh.return_value = None
        github = next(item for item in self.status()["connectors"] if item["connector_id"] == "github")
        self.assertFalse(github["available"])
        self.assertFalse(github["authenticated"])
        self.lookup_gh.return_value = "/offline/bin/gh"
        self.github_runner.side_effect = ConnectorError(CANARY)
        github = next(item for item in self.status()["connectors"] if item["connector_id"] == "github")
        self.assertTrue(github["available"])
        self.assertFalse(github["authenticated"])
        self.grant(action)
        self.post("/custom-api/hosts", {"hosts": ["api.example"]})
        self.server = self.run_server(PanelServer)
        restarted = self.status(self.project)
        self.assertEqual(restarted["custom_api_hosts"], [])
        self.assertTrue(all(not item["authorized_actions"] for item in restarted["connectors"]))

    def test_read_actions_and_github_writes_use_real_contracts(self):
        for action, params in (("repo_info", {}), ("list_issues", {"limit": 2}), ("get_issue", {"number": 1}),
                               ("list_pull_requests", {}), ("get_pull_request", {"number": 2})):
            with self.subTest(action=action):
                data = self.action("github", action, repo="team/project", **params)
                self.grant(data)
                preview = self.post("/preview", data)
                self.assertFalse(preview["requires_approval"])
                self.assertNotIn("approval_token", preview)
                result = {"title": CANARY}
                self.github_runner.return_value = json.dumps([result] if action.startswith("list") else result).encode()
                self.assertNotIn(CANARY, repr(self.post("/execute", data)["result"]))
        self.github_runner.return_value = b'{"number":7}'
        for action, params in (("create_issue", {"title": "Issue"}), ("comment_issue", {"number": 7, "body": "Hello"})):
            data = self.action("github", action, repo="team/project", **params)
            self.grant(data)
            self.post("/execute", data, 400)
            preview = self.post("/preview", data)
            self.assertTrue(preview["requires_approval"])
            confirm = {**data, "approval_token": preview["approval_token"]}
            self.assertEqual(self.post("/execute", confirm)["result"], {"number": 7})
            self.post("/execute", confirm, 400)
        for action, segment in (("read_issue", "issues"), ("read_merge_request", "merge_requests")):
            data = self.action("gitlab", action, project="team/project", iid=7)
            self.grant(data)
            self.assertEqual(self.post("/execute", data)["result"], {"iid": 7, "title": "Issue"})
            self.assertEqual(self.opener.call_args.args[0].full_url,
                             f"https://gitlab.com/api/v4/projects/team%2Fproject/{segment}/7")
        data = self.action("web_research", "fetch_page", url="https://research.example/page")
        self.grant(data)
        preview = self.post("/preview", {**data, "params": {"url": f"https://research.example/page?api_key={CANARY}"}})
        self.assertNotIn(CANARY, repr(preview))
        result = self.post("/execute", data)["result"]
        self.assertEqual(result["title"], "Research")
        self.assertEqual(result["citations"], ["https://research.example/page"])
        self.assertIn("REDACTED", result["text"])
        self.post("/execute", {**data, "params": {"url": "https://research.example/big"}}, 400)
        self.opener.reset_mock()
        with patch("oksoko.connector_web_research.Future.result", side_effect=TimeoutError):
            self.post("/execute", data, 400)
        self.opener.assert_not_called()

    def test_hosts_are_public_and_invalid_updates_are_atomic(self):
        hosts = "/custom-api/hosts"
        self.assertEqual(self.post(hosts, {"hosts": ["api.example"]})["lifetime"], "panel_process")
        for host in ("localhost", "sub.localhost", "api.local", "127.0.0.1", "10.0.0.1", "::1",
                     "169.254.169.254", "2130706433", "mixed.example", "https://api.example", "api.example:443",
                     "api.example/path", "bad host", "user@api.example", False):
            with self.subTest(host=host):
                self.post(hosts, {"hosts": ["api.example", host]}, 400)
        self.assertEqual(self.status()["custom_api_hosts"], ["api.example"])
        read = self.action("custom_api", "get", url=f"https://api.example/v1?api_key={OPAQUE}")
        self.grant(read)
        self.assertFalse(self.post("/preview", read)["requires_approval"])
        self.assertNotIn(OPAQUE, repr(self.post("/execute", read)))
        for target in ("http://api.example/v1", "https://api.example.attacker/v1",
                       "https://api.example:8443/v1", "https://api.example/v1#fragment"):
            self.post("/preview", {**read, "params": {"url": target}}, 400)
        self.post(hosts, {"hosts": []})
        self.post("/execute", read, 400)
        self.assertEqual(self.status()["custom_api_hosts"], [])

    def test_approval_binds_scope_parameters_and_configuration_and_is_single_use(self):
        hosts = "/custom-api/hosts"
        self.post(hosts, {"hosts": ["api.example"]})
        data = self.action("custom_api", "post", url=f"https://api.example/v1?api_key={OPAQUE}",
                           body={"password": OPAQUE})
        self.grant(data)
        self.grant({**data, "project_id": self.other})
        self.post("/execute", data, 400)

        def approval():
            review = self.post("/preview", data)
            self.assertTrue(review["requires_approval"])
            self.assertGreater(review["expires_in_seconds"], 0)
            self.assertNotIn(OPAQUE, repr(review))
            return {**data, "approval_token": review["approval_token"]}

        confirm = approval()
        self.post("/execute", {**confirm, "project_id": self.other}, 400)
        self.post("/execute", {**confirm, "params": {**data["params"], "body": {}}}, 400)
        self.opener.assert_not_called()
        # Either concurrent request may win, but only one may reach the transport.
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: self.post("/execute", confirm, (200, 400)), range(2)))
        self.opener.assert_called_once()
        [result] = [response["result"] for response in responses if "result" in response]
        self.assertTrue(result["ok"])
        self.assertNotIn(OPAQUE, repr(result))
        self.assertNotIn(CANARY, repr(result))
        self.post("/execute", confirm, 400)

        confirm = approval()
        self.grant(data, False)
        self.grant(data)
        self.post("/execute", confirm, 400)
        confirm = approval()
        self.post(hosts, {"hosts": ["api.example", "other.example"]})
        self.post("/execute", confirm, 400)
        self.assertEqual(self.opener.call_count, 1)
        self.assertTrue(self.post("/execute", approval())["result"]["ok"])
        confirm = approval()
        self.opener.side_effect = OSError(OPAQUE)
        failed = self.post("/execute", confirm, 400)
        self.assertNotIn(OPAQUE, repr(failed))
        self.opener.reset_mock()
        self.post("/execute", confirm, 400)
        self.opener.assert_not_called()

    def test_media_tools_discovery_and_office_extraction_stay_in_registered_root(self):
        tools = {name: ToolDiscovery(name, name == "ffprobe") for name in MEDIA_TOOLS}
        with patch("oksoko.web.discover_media_tools", return_value=tools) as discover:
            discovery = self.request("GET", "/api/media/tools")
        discover.assert_called_once_with()
        self.assertEqual(discovery["tools"], {**{name: {"available": tool.available} for name, tool in tools.items()},
                                              "office_xml": {"available": True}})
        self.assertEqual(discovery["limits"]["max_bytes"], MediaLimits().max_bytes)
        self.assertEqual(discovery["limits"]["timeout_seconds"], MediaLimits().timeout_seconds)
        file = self.project_root / "report.docx"
        with zipfile.ZipFile(file, "w") as archive:
            archive.writestr("word/document.xml", f"<p><t>Report {CANARY}</t></p>")
        outside = self.root / "outside.docx"
        outside.write_bytes(file.read_bytes())
        data = {"relative_path": file.name, "action": "office_text"}
        result = self.request("POST", self.media, data=data)
        self.assertEqual(result["text"], "Report [REDACTED_GH_TOKEN]")
        self.assertEqual(list(self.project_root.iterdir()), [file])
        for path in ("../outside.docx", str(outside), "docs/../report.docx", "report.docx/"):
            self.request("POST", self.media, 400, data={**data, "relative_path": path})
        self.request("POST", self.media, 400, data={**data, "action": "transcribe"})
        self.request("POST", self.media, 400, data={**data, "action": "media_info"})
        self.request("POST", self.media, 400, data={**data, "workspace_root": str(self.root)})
        self.request("POST", f"/api/projects/{self.other}/media/extract", 400, data=data)
        if os.name != "nt":
            (self.project_root / "link.docx").symlink_to(outside)
            (self.project_root / "linked-dir").symlink_to(self.root, target_is_directory=True)
            for path in ("link.docx", "linked-dir/outside.docx"):
                self.request("POST", self.media, 400, data={**data, "relative_path": path})

    def test_media_optional_actions_dispatch_and_redact_structured_results(self):
        for action, method, result_key, value in (
            ("pdf_text", "extract_pdf_text", "text", CANARY),
            ("image_info", "inspect_image", "metadata", {"access_token": CANARY, "width": 8}),
            ("media_info", "probe_media", "metadata", {"streams": [{"title": CANARY}]}),
        ):
            with self.subTest(action=action), patch(f"oksoko.web.MediaExtractor.{method}", return_value=value) as extract:
                response = self.request("POST", self.media, data={"relative_path": "fixture", "action": action})
                extract.assert_called_once_with("fixture")
                self.assertEqual(response["action"], action)
                self.assertIn("REDACTED", repr(response[result_key]))
                self.assertNotIn(CANARY, repr(response))

    def test_auth_exact_origin_csrf_and_writable_control_cover_all_posts(self):
        cookie = SimpleCookie()
        csrf = self.request("POST", "/api/auth/session", data={}, cookie_out=cookie)["csrf_token"]
        browser = {"Cookie": f"{SESSION_COOKIE}={cookie[SESSION_COOKIE].value}"}
        token = {"X-Oksoko-CSRF": csrf}
        action = self.action("github", "repo_info", repo="team/project")
        grant_data = {key: action[key] for key in ("project_id", "connector", "action")} | {"granted": True}
        endpoints = {
            API + "/grant": grant_data, API + "/custom-api/hosts": {"hosts": []},
            API + "/preview": action, API + "/execute": action,
            self.media: {"relative_path": "report.docx", "action": "office_text"},
        }
        for route, data in endpoints.items():
            with self.subTest(route=route):
                self.request("POST", route, 401, data=data, bearer=False)
                self.request("POST", route, 403, data=data, bearer=False, headers=browser)
                self.request("POST", route, 403, data=data, bearer=False,
                             headers={**browser, "X-Oksoko-CSRF": "invalid"})
                self.request("POST", route, 403, data=data, headers={"Origin": ""})
                self.request("POST", route, 403, data=data, headers={"Origin": fixture.REMOTE})
                self.request("POST", route, 403, data=data, bearer=False,
                             headers={**browser, **token, "Origin": "https://other.example"})
                with patch.object(self.engine.store, "_read_only", True):
                    self.request("POST", route, 403, data=data, bearer=False, headers={**browser, **token})
                with patch.object(self.engine, "require_control_context", side_effect=PolicyViolationError):
                    self.request("POST", route, 403, data=data, bearer=False, headers={**browser, **token})
        self.request("GET", "/api/media/tools", 401, bearer=False)
        self.request("GET", API + "/status", 200, bearer=False, headers=browser)
        self.assertTrue(self.request("POST", API + "/grant", data=grant_data, bearer=False,
                                     headers={**browser, **token})["granted"])


class PanelConnectorMediaUITests(unittest.TestCase):
    def test_controls_and_bilingual_copy_cover_every_action(self):
        settings = (STATIC / "views/settings.js").read_text(encoding="utf-8")
        projects = (STATIC / "views/projects.js").read_text(encoding="utf-8")
        copy = (STATIC / "i18n.js").read_text(encoding="utf-8")
        for route in ("/status", "/grant", "/custom-api/hosts", "/preview", "/execute"):
            self.assertIn(API + route, settings)
        for marker in ('"/api/media/tools"', '"/media/extract"', 't("mediaExtract")'):
            self.assertIn(marker, projects)
        self.assertIn("integrations, connectors, devices", settings)
        self.assertIn("review.approval_token", settings)
        self.assertIn("approval.checked", settings)
        self.assertNotIn("innerHTML", settings + projects)
        keys = {"connectors", "connectorApprove", "connectorProcessLifetime", "connectorHosts", "mediaExtract",
                "mediaToolsAndLimits", "media_office_text", "media_pdf_text", "media_image_info", "media_media_info"}
        for connector in real_connectors(custom_api_hosts=["api.example"]):
            keys.add("connector_" + connector.connector_id)
            keys.update("connectorAction_" + name for name in connector.allowed_actions)
        for key in keys:
            with self.subTest(key=key):
                self.assertRegex(copy, rf'(?m)^  {key}: \["[^"]+",\s*"[^"]+"')
