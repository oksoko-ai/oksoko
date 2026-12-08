"""Offline HTTP coverage for operator memory, journal and maintenance controls."""

import json
import re
from contextlib import closing
from http.cookies import SimpleCookie
from pathlib import Path
from unittest.mock import patch

if __package__:
    from . import test_v057_auth_flow_and_api as fixture
else:
    import test_v057_auth_flow_and_api as fixture

from oksoko.core import PolicyViolationError
from oksoko.models import Mode, Role
from oksoko.web import SESSION_COOKIE, PanelServer


class MaintenanceTests(fixture.LocalStateCase):
    def setUp(self):
        super().setUp()
        self.projects = []
        for name in ("alpha", "beta"):
            path = self.root / name
            path.mkdir()
            self.projects.append(self.engine.init_project(path, allowed_providers=["fixture"]).project_id)
        self.project, self.other = self.projects
        self.scope = "?project_id=" + self.project
        self.server = self.run_server(PanelServer, remote_origin=fixture.REMOTE)

    def request(self, method, path, data=None, expected=200, *, bearer=True, headers=None):
        outgoing = {"Origin": self.server.origin}
        if bearer:
            outgoing["Authorization"] = "Bearer " + self.server.token
        if data is not None:
            outgoing["Content-Type"] = "application/json"
        with closing(self.connection(*self.server.server_address)) as connection:
            connection.request(method, path, None if data is None else json.dumps(data), outgoing | (headers or {}))
            with connection.getresponse() as response:
                raw = response.read()
                self.assertEqual(response.status, expected, raw)
                self.headers = response.headers
                if response.headers.get_content_type() == "application/x-ndjson":
                    return [json.loads(line) for line in raw.splitlines()]
                return json.loads(raw)

    def save(self, key, value, expected=200, **kwargs):
        body = {"project_id": self.project, "layer": "workspace", "key": key, "value": value}
        return self.request("POST", "/api/memory", body | kwargs, expected)

    def test_memory_versions_redaction_isolation_and_deletion(self):
        entry = self.save("a/b", "orchid")["entry"]
        self.save("a/b", "overwrite", 409)
        update = self.save("a/b", "orchid field", expected_version=entry["version"])["entry"]
        self.assertNotEqual(entry["version"], update["version"])
        self.save("a/b", "stale", 409, expected_version=entry["version"])
        secret = self.save("password", "fixture-sensitive", layer="personal")["entry"]
        self.assertEqual(secret["value"], "[REDACTED]")
        self.assertEqual(self.engine.get_memory("personal", "password")["value"], "[REDACTED]")
        hits = self.request("GET", "/api/memory" + self.scope + "&query=orchid")["results"]
        self.assertEqual([(row["source_ref"], row["snippet"]) for row in hits],
                         [("memory.db:workspace:a/b", "orchid field")])
        self.assertEqual(self.request("GET", "/api/memory?project_id=" + self.other + "&query=orchid")["results"], [])
        self.assertEqual(self.request("GET", "/api/memory" + self.scope + "&query=password")["results"], [])
        self.server.conversations.create_chat(workspace_id=self.project)
        listing = self.request("GET", "/api/memory" + self.scope)
        self.assertEqual({item["layer"] for item in listing["entries"]},
                         {"workspace", "personal", "conversation", "operational"})
        self.assertEqual(self.request("GET", "/api/memory/export" + self.scope), listing)
        self.assertIn("attachment", self.headers["Content-Disposition"])
        path = "/api/memory/a%2Fb" + self.scope + "&layer=workspace"
        self.request("DELETE", path, expected=400)
        self.request("DELETE", path, {"confirmed": "true"}, 400)
        self.request("DELETE", path + "&confirmed=1")
        self.request("DELETE", path, {"confirmed": True}, 404)
        self.request("DELETE", "/api/memory/password?layer=personal", {"confirmed": True})
        self.save("state", "value", 400, layer="operational")

    def test_conflict_review_and_stale_decisions(self):
        self.save("left", "equal")
        self.save("right", "equal")
        path = "/api/memory/conflicts"
        item, = self.request("GET", path + self.scope)["conflicts"]
        resolve = path + "/" + item["conflict_id"] + "/resolve"
        body = {"project_id": self.project, "action": "keep_right"}
        self.request("POST", resolve, body | {"project_id": self.other}, 404)
        result = self.request("POST", resolve, body)["conflict"]
        self.assertEqual((result["status"], result["reviewed_by"]), ("resolved", "owner"))
        self.assertEqual(self.request("GET", path + self.scope + "&status=resolved")["conflicts"], [result])
        self.request("POST", resolve, body, 409)
        self.assertEqual(self.request("GET", path + self.scope)["conflicts"], [])
        self.assertEqual([row["id"] for row in self.request("GET", "/api/memory" + self.scope +
                                                           "&layer=workspace")["entries"]], ["right"])

    def test_legacy_conflicts_are_read_only_until_review(self):
        memory = self.engine._private_memory
        with memory._database(write=True) as db:
            db.executemany("INSERT INTO entries VALUES ('workspace', ?, ?, 'shared', ?)",
                           [(self.project, key, key) for key in ("left", "right")])
        path = "/api/memory/conflicts"
        item, = self.request("GET", path + self.scope)["conflicts"]
        with memory._database() as db:
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_schema WHERE name='memory_conflicts'").fetchone())
        result = self.request("POST", path + "/" + item["conflict_id"] + "/resolve",
                              {"project_id": self.project, "action": "dismiss"})
        self.assertEqual(self.request("GET", path + self.scope + "&status=dismissed")["conflicts"], [result["conflict"]])

    def test_per_chat_confirmation_and_scope(self):
        service = self.server.conversations
        self.enterContext(patch.object(service, "status", return_value={"status": "ready"}))
        for scope in (self.project, None):
            chat = service.create_chat(workspace_id=scope)["id"]
            with service._database() as db:
                db.execute("INSERT INTO turns(chat_id, request_key, user_text, assistant_text) VALUES (?, 'turn', 'ask', 'answer')",
                           (chat,))
                db.execute("UPDATE chats SET title='Remember this' WHERE id=?", (chat,))
            path = f"/api/chats/{chat}/clear-memory"
            self.request("POST", path, {"confirmed": False}, 400)
            self.request("POST", path, {"confirmed": True, "project_id": self.other}, 404)
            self.assertEqual(service.get_chat(chat, workspace_id=scope)["title"], "Remember this")
            self.request("POST", path, {"confirmed": True})
            cleared = service.get_chat(chat, workspace_id=scope)
            self.assertEqual((cleared["title"], cleared["messages"]), ("New chat", []))

    def test_journal_filters_paging_export_and_prune(self):
        store = self.engine.store
        session = store.create_director_session(self.project, "fixture", Mode.SOLO)
        task, _ = store.create_task(project_id=self.project, session_id=session.session_id, director_provider="fixture",
                                    assigned_provider="fixture", role=Role.DIRECTOR, mode=Mode.SOLO,
                                    description="fixture", working_dir=str(self.root / "alpha"))
        with store.transaction() as db:
            db.execute("UPDATE tasks SET status='succeeded' WHERE task_id=?", (task.task_id,))
            ids = [store.append_event("fixture.event", "fixture", project_id=self.project, task_id=task.task_id, conn=db)
                   for _ in range(2)]
            db.execute("UPDATE events SET created_at='2000-01-01', payload_json=? WHERE event_type='fixture.event'",
                       (json.dumps({"password": "journal-secret"}),))
            store.append_event("fixture.event", "fixture", project_id=self.other, conn=db)
        path = "/api/logs" + self.scope + "&type=fixture.event&task_id=" + task.task_id
        page = self.request("GET", path + "&limit=1")
        self.assertEqual(page["next_after_id"], ids[0])
        self.assertEqual(self.request("GET", path + "&after_id=" + str(ids[0]))["events"][0]["event_id"], ids[1])
        self.assertNotIn("journal-secret", repr(page))
        self.assertEqual(len(self.request("GET", "/api/logs?all_projects=1&type=fixture.event")["events"]), 3)
        self.request("GET", "/api/logs?all_projects=1" + self.scope.replace("?", "&"), expected=400)
        export = "/api/logs/export" + self.scope + "&task_id=" + task.task_id
        lines = self.request("GET", export)
        self.assertIn("attachment", self.headers["Content-Disposition"])
        self.assertNotIn("journal-secret", repr(lines))
        with store.transaction() as db:
            db.execute("UPDATE events SET payload_json='[NaN]' WHERE event_id=?", (ids[1],))
        corrupt = self.request("GET", path + "&after_id=" + str(ids[0]))["events"][0]
        self.assertEqual(corrupt["payload"], {"_corrupt_payload_quarantined": True})
        self.assertTrue(set(ids) <= {event["event_id"] for event in lines})
        self.assertEqual(self.request("GET", export + "&since=2099-01-01"), [])
        body = {"project_id": self.project, "before": "2001-01-01", "confirm": False}
        for confirm in (False, True):
            result = self.request("POST", "/api/logs/prune", body | {"confirm": confirm})
            self.assertEqual(result, {"dry_run": not confirm, "count": 2})
            self.assertEqual(len(self.request("GET", path)["events"]), 0 if confirm else 2)
        self.request("POST", "/api/logs/prune", body | {"before": "invalid"}, 400)

    def test_system_paths_and_runtime_settings(self):
        report = self.request("GET", "/api/system/paths")
        self.assertEqual(report["paths"], self.engine.paths.describe())
        self.assertTrue({"backup", "restore", "uninstall"} <= report["guidance"].keys())
        body = {"max_parallel_workers": 8, "max_parallel_workers_per_pool": 8,
                "route_named_accounts": True, "cross_account_failover": False}
        result = self.request("POST", "/api/settings/runtime", body)
        self.assertEqual({key: result[key] for key in body}, body)
        for bad in ({"max_parallel_workers": 7}, {"max_parallel_workers_per_pool": 9}):
            self.request("POST", "/api/settings/runtime", bad, 400)

    def test_operator_guards(self):
        session = self.request("POST", "/api/auth/session", {})
        cookie = SimpleCookie(self.headers["Set-Cookie"])
        browser = {"Cookie": SESSION_COOKIE + "=" + cookie[SESSION_COOKIE].value}
        for path in ("/api/memory", "/api/memory/export", "/api/memory/conflicts", "/api/logs",
                     "/api/logs/export", "/api/system/paths"):
            self.request("GET", path, expected=401, bearer=False)
        for method, path in (("POST", "/api/memory"), ("DELETE", "/api/memory/key"),
                             ("POST", "/api/memory/conflicts/id/resolve"), ("POST", "/api/logs/prune"),
                             ("POST", "/api/chats/" + "a" * 32 + "/clear-memory")):
            with self.subTest(path=path):
                self.request(method, path, {}, 401, bearer=False)
                self.request(method, path, {}, 403, headers={"Origin": fixture.REMOTE})
                self.request(method, path, {}, 403, bearer=False, headers=browser)
                with patch.object(self.engine.store, "_read_only", True):
                    self.request(method, path, {}, 403, bearer=False,
                                 headers=browser | {"X-Oksoko-CSRF": session["csrf_token"]})
                with patch.object(self.engine, "require_control_context", side_effect=PolicyViolationError):
                    self.request(method, path, {}, 403)

    def test_settings_actions_have_bilingual_copy(self):
        root = Path(__file__).resolve().parents[1] / "src/oksoko/ui/static/js"
        js = (root / "views/settings.js").read_text()
        catalog = (root / "i18n.js").read_text()
        self.assertNotIn("innerHTML", js)
        for route in ("/api/memory/export", "/api/memory/conflicts", "/clear-memory", "/api/logs/export",
                      "/api/logs/prune", "/api/system/paths"):
            self.assertIn(route, js)
        for key in ("memory", "journal", "route_named_accounts", "cross_account_failover", "review_keep_left",
                    "review_keep_right", "review_keep_both", "review_dismiss", "journalConfirm", "memConfirm"):
            self.assertRegex(catalog, re.compile(r'^  ' + key + r': \["[^"]+", "[^"]+"\]', re.M))
