"""Offline HTTP handler tests for panel localization and view preferences."""

from __future__ import annotations

import http.client
import http.server
import io
import json
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine
from oksoko.models import Availability, QuotaSnapshot, QuotaWindow
from oksoko.panel_i18n import check_catalogs, get_catalog, normalize_language, normalize_ui_mode
from oksoko.web import LOOPBACK, PanelServer, _PanelHandler
from oksoko.work import WorkService


PREFERENCES = "/api/ui/preferences"
CATALOG = "/api/ui/catalog"


class AssetMarkup(HTMLParser):
    def __init__(self, data: bytes) -> None:
        super().__init__()
        self.elements = []
        self.feed(data.decode())

    def handle_starttag(self, tag, attrs):
        self.elements.append(dict(attrs))


class PanelI18nModesTests(unittest.TestCase):
    def setUp(self):
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.adapter = FakeAdapter("fixture")
        self.engine = OksokoEngine(
            paths=resolve_paths(data),
            config=GlobalConfig(allowed_providers=[self.adapter.name], max_retries=0),
            registry=AdapterRegistry([self.adapter]),
        )
        # Exercise the real panel initialization and HTTP handler without sockets.
        def bind(server, address, handler):
            self.assertEqual(address, ("127.0.0.1", 0))
            self.assertIs(handler, _PanelHandler)
            server.server_port = 3100

        self.enterContext(patch.object(http.server.ThreadingHTTPServer, "__init__", bind))
        self.enterContext(patch.object(http.server.ThreadingHTTPServer, "server_close"))
        self.enterContext(patch("oksoko.web.WorkService", side_effect=lambda service: WorkService(service, start=False)))
        self.server = self.enterContext(PanelServer(self.engine))

    def request(self, method, path, body=None, *, auth=True, origin=True, host=None, client=LOOPBACK, lang=None):
        server = self.server
        headers = [f"{method} {path} HTTP/1.1", f"Host: {host or server.host}"]
        if auth:
            key = server.token if auth is True else auth
            headers.append(f"Authorization: Bearer {key}")
        if origin is not False and method == "POST":
            headers.append(f"Origin: {server.origin if origin is True else origin}")
        if lang:
            headers.append(f"Accept-Language: {lang}")
        data = b""
        if body is not None:
            data = json.dumps(body).encode()
            headers.extend(["Content-Type: application/json", f"Content-Length: {len(data)}"])
        handler = _PanelHandler.__new__(_PanelHandler)
        handler.server = server
        handler.client_address = (client, 12345)
        handler.rfile = io.BytesIO("\r\n".join(headers).encode() + b"\r\n\r\n" + data)
        handler.wfile = io.BytesIO()
        handler.handle_one_request()
        handler.wfile.seek(0)
        with http.client.HTTPResponse(SimpleNamespace(makefile=lambda *args: handler.wfile)) as response:
            response.begin()
            body = response.read()
            if response.headers["Content-Type"].startswith("application/json"):
                body = json.loads(body)
            return response.status, body, response.headers

    def test_catalogs_are_complete_and_have_turkish_defaults(self):
        tr, en = get_catalog("tr"), get_catalog("en")
        self.assertTrue(check_catalogs())
        self.assertEqual(tr.keys(), en.keys())
        for catalog in (tr, en):
            self.assertTrue(all(isinstance(value, str) and value.strip() for value in catalog.values()))
        self.assertFalse(check_catalogs({"tr": tr, "en": {**en, "ui.mode": " "}}))
        self.assertFalse(check_catalogs({"tr": tr, "en": {"ui.mode": en["ui.mode"]}}))
        self.assertEqual(get_catalog(None), tr)
        self.assertEqual(normalize_language(" EN "), "en")
        self.assertEqual(normalize_language("zz"), "tr")
        self.assertEqual(normalize_ui_mode(" Expert "), "expert")
        self.assertEqual(normalize_ui_mode([]), "simple")
        for lang in ("tr", "en"):
            code, payload, _ = self.request("GET", CATALOG + "?lang=" + lang)
            self.assertEqual((code, payload), (200, {"lang": lang, "catalog": get_catalog(lang)}))

    def test_preferences_validate_and_persist_in_private_state(self):
        status, default, _ = self.request("GET", PREFERENCES)
        self.assertEqual((status, default["lang"], default["mode"]), (200, "tr", "simple"))
        for bad in (
            {"lang": "de", "mode": "simple"}, {"lang": [], "mode": "expert"},
            {"lang": "tr", "mode": "advanced"}, {"lang": "en", "mode": None},
            {"mode": "expert"}, {"lang": "tr", "mode": "simple", "other": True},
        ):
            with self.subTest(bad=bad):
                self.assertEqual(self.request("POST", PREFERENCES, bad)[0], 400)
        self.assertEqual(self.request("GET", PREFERENCES)[1], default)
        for query in ("?lang=de", "?lang=", "?lang=tr&lang=en"):
            self.assertEqual(self.request("GET", CATALOG + query)[0], 400)
        status, selected, _ = self.request("POST", PREFERENCES, {"lang": "en", "mode": "expert"})
        self.assertEqual(status, 200)
        self.assertEqual(selected, {"lang": "en", "mode": "expert", "catalog": get_catalog("en")})
        with PanelServer(self.engine) as reopened:
            self.server, original = reopened, self.server
            try:
                self.assertEqual(self.request("GET", PREFERENCES)[1], selected)
            finally:
                self.server = original
        database = self.engine.paths.data_dir / "conversations" / "history.db"
        self.assertEqual(stat.S_IMODE(database.stat().st_mode), 0o600)

    def test_same_job_scope_and_digest_in_all_four_presentations(self):
        status, payload, _ = self.request("POST", "/api/work", {
            "text": "Compare two outlined approaches",
            "mode": "autopilot",
            "request_id": "scheduled-fixture",
            "run_at": (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
        })
        self.assertEqual(status, 202, payload)
        job = payload["job"]
        self.assertEqual(job["status"], "awaiting_approval")
        self.assertEqual(job["approval"]["scope"], "read_only")
        path = "/api/work/" + job["id"]
        self.server.work.progress(job["id"], "plan", "pending")
        job = self.server.work.get(job["id"])
        for lang, mode in product(("tr", "en"), ("simple", "expert")):
            with self.subTest(lang=lang, mode=mode):
                code, prefs, _ = self.request("POST", PREFERENCES, {"lang": lang, "mode": mode})
                self.assertEqual(code, 200)
                self.assertEqual(prefs["catalog"]["approval.confirm_schedule"], get_catalog(lang)["approval.confirm_schedule"])
                code, payload, _ = self.request("GET", path)
                self.assertEqual(code, 200, payload)
                inspected = payload["job"]
                self.assertEqual(inspected["id"], job["id"])
                self.assertEqual(inspected["chat_id"], job["chat_id"])
                self.assertEqual(inspected["approval"], job["approval"])
                self.assertEqual(inspected["steps"][0]["label"], get_catalog(lang)["phase.plan"])
                self.assertEqual(self.server.work.get(job["id"]), job)
        code, approved, _ = self.request("POST", path + "/approve", {"digest": job["approval"]["digest"]})
        self.assertEqual(code, 200, approved)
        self.assertEqual((approved["job"]["id"], approved["job"]["status"]), (job["id"], "scheduled"))
        self.assertEqual(self.adapter.calls, [])

    def test_expert_quota_details_use_saved_observations(self):
        self.engine._billing_observations[self.adapter.name] = self.adapter.discover().billing
        self.engine.store.save_quota_snapshot(QuotaSnapshot(
            provider=self.adapter.name, availability=Availability.AVAILABLE,
            windows=(QuotaWindow("five-hour", remaining_pct=82),),
        ))
        with patch.object(self.engine, "refresh_quotas", side_effect=AssertionError("Unexpected quota probe")):
            code, simple, _ = self.request("GET", "/api/quota")
            self.assertEqual(code, 200, simple)
            self.assertNotIn("expert", simple)
            self.assertEqual(self.request("POST", PREFERENCES, {"lang": "en", "mode": "expert"})[0], 200)
            code, expert, _ = self.request("GET", "/api/quota")
            self.assertEqual(code, 200, expert)
        self.assertEqual(expert["quotas"], simple["quotas"])
        self.assertEqual(expert["expert"]["routing_policy"], self.engine.config.routing_policy)
        self.assertEqual(expert["expert"]["eligible_agents"], [self.adapter.name])
        self.assertEqual(expert["expert"]["quota_pools"][0]["windows"], [
            {"name": "five-hour", "remaining_pct": 82, "reset_at": None},
        ])

    def test_security_guards_apply_to_preferences_and_catalog(self):
        update = {"lang": "en", "mode": "expert"}
        for method, path, body in (("GET", PREFERENCES, None), ("GET", CATALOG, None), ("POST", PREFERENCES, update)):
            with self.subTest(method=method, path=path):
                self.assertEqual(self.request(method, path, body, auth=False)[0], 401)
                self.assertEqual(self.request(method, path, body, auth="0" * 64)[0], 401)
                self.assertEqual(self.request(method, path, body, host="localhost:3100")[0], 403)
                self.assertEqual(self.request(method, path, body, client="192.0.2.1")[0], 403)
        for origin in (False, "null", "http://localhost:3100", "https://example.invalid"):
            self.assertEqual(self.request("POST", PREFERENCES, update, origin=origin)[0], 403)
        code, payload, headers = self.request("GET", PREFERENCES)
        self.assertEqual((code, payload["lang"], payload["mode"]), (200, "tr", "simple"))
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        _, payload, _ = self.request("POST", PREFERENCES, {"lang": "xx", "mode": "simple"}, lang="en")
        self.assertEqual(payload["error"], get_catalog("en")["error.invalid_language"])

    def test_both_assets_have_preference_controls_and_expert_elements(self):
        for path in ("/", "/projects"):
            with self.subTest(path=path):
                status, page, _ = self.request("GET", path, auth=False)
                self.assertEqual(status, 200)
                markup = AssetMarkup(page).elements
                self.assertIn({"lang": "tr"}, markup)
                self.assertIn({"src": "/panel-i18n.js", "defer": None}, markup)
                self.assertTrue({"panel-language", "panel-mode"} <= {attrs.get("id") for attrs in markup})
                self.assertTrue(any("data-expert" in attrs and "hidden" in attrs for attrs in markup))
                self.assertNotIn(b"{{", page)
