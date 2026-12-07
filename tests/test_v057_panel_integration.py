"""Live loopback tests for the unified panel and Telegram control API."""

import json
import queue
import time
from contextlib import closing
from unittest.mock import Mock, patch

from oksoko.core import PolicyViolationError
from oksoko.telegram_bot import BotConfig, config_path, load_config, save_config
from oksoko.ui.assets import ASSET_PATHS, load_asset, render_index_html
from oksoko.web import PanelServer
from test_v057_auth_flow_and_api import LocalStateCase, TCPConnection


API = "/api/telegram/"
BOT_TOKEN = "12345678:" + "AbCd" * 9
BOT_USERNAME = "oksoko_fixture_bot"
USER_ID = 900000001
PAIRING = API + "pairings/" + "p" * 24
MEMBER = API + "members/" + "a" * 64


class PanelIntegrationTests(LocalStateCase):
    def setUp(self):
        super().setUp()
        self.paths = self.engine.paths
        self.updates = queue.Queue()
        self.messages = queue.Queue()
        self.get_me = self.enterContext(patch("oksoko.telegram_pairing.telegram_get_me", return_value={
            "username": BOT_USERNAME, "first_name": "Oksoko " + BOT_TOKEN,
        }))
        self.enterContext(patch("oksoko.telegram_pairing.telegram_request", side_effect=self.telegram_request))
        self.server = self.run_server(PanelServer)

    def telegram_request(self, token, method, request_timeout, **fields):
        if token != BOT_TOKEN:
            raise ValueError("Unexpected fixture credential")
        if method == "getUpdates":
            try:
                return [self.updates.get(timeout=0.05)]
            except queue.Empty:
                return []
        if method == "sendMessage":
            self.messages.put(fields)
            return {"message_id": 123, "text": BOT_TOKEN}
        raise ValueError("Unexpected Telegram method")

    def request(self, method, path, expected=200, *, body=None, raw=None, bearer=True, headers=None):
        outgoing = {}
        if bearer:
            outgoing["Authorization"] = f"Bearer {self.server.token}"
        if method in {"POST", "DELETE"}:
            outgoing["Origin"] = self.server.origin
        if body is not None or raw is not None:
            outgoing["Content-Type"] = "application/json"
        outgoing.update(headers or {})
        with closing(self.connection(*self.server.server_address, timeout=5)) as connection:
            connection.request(method, path, raw if body is None else json.dumps(body), outgoing)
            response = connection.getresponse()
            content = response.read()
            self.assertNotIn(BOT_TOKEN.encode(), content)
            self.assertNotIn(BOT_TOKEN, str(response.headers))
            self.assertNotIn(self.server.token.encode(), content)
            self.assertEqual(response.status, expected, content)
            if response.headers["Content-Type"].startswith("application/json"):
                content = json.loads(content)
            return content, response.headers

    def test_localized_spa_and_exact_asset_allowlist(self):
        for url in ("/", "/projects"):
            for language, tag in (("tr", "tr-TR"), ("en", "en-US")):
                with self.subTest(url=url, language=language):
                    page, headers = self.request("GET", url, bearer=False, headers={"Accept-Language": tag})
                    self.assertEqual(page, render_index_html(tag))
                    self.assertIn(f'lang="{language}"'.encode(), page)
                    self.assertIn(b'src="/app/js/app.js"', page)
                    self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
                    self.assert_security_headers(headers)
        for url in ASSET_PATHS:
            with self.subTest(url=url):
                data, headers = self.request("GET", url, bearer=False)
                self.assertEqual((data, headers["Content-Type"]), load_asset(url))
                self.assert_security_headers(headers)
        for url in ("/app/../web.py", "/app/%2e%2e/web.py", "/app%2f../web.py",
                    "/app/js/app.js?version=1", "/app//js/app.js", "/app/index.html"):
            with self.subTest(url=url):
                self.request("GET", url, 404, bearer=False)
        for alias in ("theme.css", "panel.css", "panel.js", "chat.css", "chat.js",
                      "panel-i18n.js", "work-attribution.js"):
            with self.subTest(alias=alias):
                self.request("GET", "/" + alias, bearer=False)

    def assert_security_headers(self, headers):
        self.assertEqual(headers["Cache-Control"], "no-store")
        directives = headers["Content-Security-Policy"].split("; ")
        self.assertIn("default-src 'none'", directives)
        self.assertIn("script-src 'self'", directives)
        self.assertIn("style-src 'self'", directives)
        self.assertIn("frame-ancestors 'none'", directives)

    def test_token_pairing_test_message_and_member_removal(self):
        status, _ = self.request("GET", API + "status")
        self.assertEqual(status["members"], [])
        self.assertFalse(status["configured"])
        self.assertFalse(status["end_to_end_encrypted"])
        self.request("POST", API + "pairings", 409, body={})
        self.get_me.side_effect = RuntimeError("Transport error " + BOT_TOKEN)
        self.assertFalse(self.request("POST", API + "token", 502, body={"token": BOT_TOKEN})[0]["ok"])
        self.get_me.side_effect = None
        identity, _ = self.request("POST", API + "token", body={"token": BOT_TOKEN})
        self.assertEqual(set(identity), {"ok", "bot_username", "bot_name"})
        self.assertEqual(identity["bot_username"], BOT_USERNAME)
        self.assertTrue(identity["ok"])
        self.assertFalse(config_path(self.paths).exists())

        pair, _ = self.request("POST", API + "pairings", 201, body={})
        path = API + "pairings/" + pair["id"]
        self.assertEqual(set(pair), {"id", "code", "deep_link", "expires_at", "state"})
        self.assertEqual(pair["deep_link"], f"https://t.me/{BOT_USERNAME}?start={pair['code']}")
        waiting, _ = self.request("GET", path)
        self.assertEqual(waiting, {"id": pair["id"], "expires_at": pair["expires_at"], "state": "waiting"})
        self.updates.put({"update_id": 1, "message": {
            "chat": {"type": "private", "id": USER_ID},
            "from": {"id": USER_ID, "first_name": "Alice " + BOT_TOKEN, "username": "alice"},
            "text": "/start " + pair["code"],
        }})
        deadline = time.monotonic() + 4
        while True:
            candidate, _ = self.request("GET", path)
            if candidate["state"] != "waiting" or time.monotonic() >= deadline:
                break
            time.sleep(0.02)
        self.assertEqual(candidate["state"], "candidate")
        self.assertEqual(candidate["candidate"]["username"], "alice")
        self.assertNotIn("user_id", candidate["candidate"])
        self.assertEqual(self.messages.get(timeout=2)["chat_id"], USER_ID)
        self.request("POST", path + "/confirm", 409, body={"approve": True, "acknowledged": False})
        self.assertFalse(config_path(self.paths).exists())
        confirmed, _ = self.request("POST", path + "/confirm", body={"approve": True, "acknowledged": True})
        self.assertEqual(confirmed["state"], "configured")
        self.assertEqual(load_config(self.paths).allowed_user_ids, (USER_ID,))

        status, _ = self.request("GET", API + "status")
        self.assertTrue(status["configured"])
        member, = status["members"]
        self.assertEqual(set(member), {"slot_id"})
        self.assertEqual(self.request("POST", API + "test", body={})[0], {"ok": True})
        self.assertEqual(self.messages.get(timeout=2)["chat_id"], USER_ID)
        self.assertEqual(self.request("DELETE", API + "members/" + member["slot_id"])[0], {"ok": True})
        self.assertEqual(self.request("GET", API + "status")[0]["members"], [])
        pair, _ = self.request("POST", API + "pairings", 201, body={})
        self.assertEqual(self.request("DELETE", API + "pairings/" + pair["id"])[0]["state"], "cancelled")
        self.request("GET", PAIRING, 404)

    def test_service_endpoints_and_server_shutdown(self):
        save_config(self.paths, BotConfig(BOT_TOKEN, USER_ID))
        proc = Mock(pid=12345)
        owner = (False, None, "process")

        def spawn(*args, **kwargs):
            nonlocal owner
            self.assertIs(kwargs["shell"], False)
            owner = (True, proc.pid, "process")
            return proc

        def wait(*, timeout):
            nonlocal owner
            owner = (False, None, "process")

        proc.poll.return_value = None
        proc.wait.side_effect = wait
        platform = Mock()
        platform.terminate_process_group.return_value = True
        self.enterContext(patch("oksoko.telegram_pairing._lock_owner", side_effect=lambda paths: owner))
        launcher = self.enterContext(patch("oksoko.telegram_pairing._launch_process", side_effect=spawn))
        self.enterContext(patch("oksoko.telegram_pairing.get_platform", return_value=platform))
        # Close the server before the process fakes are removed.
        self.addCleanup(self.server.server_close)
        if self.connection is TCPConnection:
            self.addCleanup(self.server.shutdown)
        path = API + "service"
        self.assertEqual(self.request("GET", path)[0]["state"], "stopped")
        for body, state in (({"action": "start"}, "running"), ({"action": "restart"}, "running"),
                            ({"action": "stop"}, "stopped"), ({"enabled": True}, "running"),
                            ({"enabled": False}, "stopped"), ({"action": "start"}, "running")):
            with self.subTest(body=body):
                self.assertEqual(self.request("POST", path, body=body)[0]["state"], state)
                self.assertEqual(self.request("GET", path)[0]["state"], state)
        self.assertEqual(launcher.call_count, 4)
        if self.connection is TCPConnection:
            self.server.shutdown()
        self.server.server_close()
        self.assertEqual(owner, (False, None, "process"))
        self.assertEqual(platform.terminate_process_group.call_count, 4)

    def test_auth_csrf_read_only_and_control_context(self):
        session, headers = self.request("POST", "/api/auth/session", body={})
        cookie = {"Cookie": headers["Set-Cookie"].split(";", 1)[0]}
        csrf = {**cookie, "X-Oksoko-CSRF": session["csrf_token"]}
        mutations = [
            ("POST", API + "token", {"token": BOT_TOKEN}), ("POST", API + "pairings", {}),
            ("POST", PAIRING + "/confirm", {"approve": False}), ("DELETE", PAIRING, None),
            ("DELETE", MEMBER, None), ("POST", API + "test", {}), ("POST", API + "service", {"enabled": False}),
        ]
        for path in (API + "status", PAIRING, API + "service"):
            self.request("GET", path, 401, bearer=False)
            with patch.object(self.engine.store, "_read_only", True):
                self.request("GET", path, 404 if path == PAIRING else 200, bearer=False, headers=cookie)
            self.request("GET", path, 403, headers={"Origin": "https://foreign.invalid"})
        for method, path, body in mutations:
            with self.subTest(method=method, path=path):
                self.request(method, path, 401, body=body, bearer=False)
                self.request(method, path, 403, body=body, bearer=False, headers=cookie)
                self.request(method, path, 403, body=body, headers={"Origin": "https://foreign.invalid"})
                self.request(method, path, 403, body=body, headers={"Host": "foreign.invalid"})
                with patch.object(self.engine.store, "_read_only", True):
                    self.request(method, path, 403, body=body, bearer=False, headers=csrf)
                with patch.object(self.engine, "require_control_context", side_effect=PolicyViolationError):
                    self.request(method, path, 403, body=body)
        self.get_me.assert_not_called()
        self.assertFalse(config_path(self.paths).exists())
        self.request("POST", API + "token", body={"token": BOT_TOKEN}, bearer=False, headers=csrf)

    def test_strict_json_schema(self):
        for method, path, raw in (
            ("POST", API + "token", '{"token":12}'), ("POST", API + "token", '{"token":"bad"}'),
            ("POST", API + "pairings", '[]'), ("POST", API + "pairings", '{"token":"unexpected"}'),
            ("POST", PAIRING + "/confirm", '{"approve":1}'), ("POST", PAIRING + "/confirm", '{"acknowledged":true}'),
            ("POST", PAIRING + "/confirm", '{"approve":true,"acknowledged":"true"}'),
            ("DELETE", MEMBER, '{"extra":true}'), ("DELETE", PAIRING, '{"extra":true}'),
            ("POST", API + "test", '{"user_id":123}'), ("POST", API + "service", '{}'),
            ("POST", API + "service", '{"enabled":1}'), ("POST", API + "service", '{"enabled":NaN}'),
            ("POST", API + "service", '{"enabled":true,"enabled":false}'),
            ("POST", API + "service", '{"enabled":true,"action":"stop"}'),
            ("POST", API + "service", '{"action":"toggle"}'),
        ):
            with self.subTest(method=method, path=path, raw=raw):
                self.request(method, path, 400, raw=raw)
        self.request("GET", API + "status?extra=1", 400)
        self.request("GET", API + "token", 405)
        self.request("POST", API + "members/not-a-slot", 404, body={})
        self.get_me.assert_not_called()
