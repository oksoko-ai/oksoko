"""Offline HTTP handler tests for panel localization and view preferences."""

from __future__ import annotations

import http.client
import http.server
import io
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.billing import BillingEvidence
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationError, ConversationService
from oksoko.core import OksokoEngine
from oksoko.git_utils import _run_git
from oksoko.models import AgentProfile, Availability, PermissionScope, QuotaSnapshot, QuotaWindow
from oksoko.panel_i18n import check_catalogs, get_catalog, normalize_language, normalize_ui_mode, translate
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

    def project(self, name, **options):
        path = self.engine.paths.state_dir / name
        path.mkdir()
        return self.engine.init_project(path, **options)

    def test_update_status_is_authenticated_and_read_only(self):
        status = {
            "status": "available", "current_version": "0.4.8", "latest_version": "0.4.9",
            "release_url": "https://github.com/oksoko-ai/oksoko/releases/tag/v0.4.9", "apply_supported": False,
        }
        read_status = Mock(return_value=status)
        integration_summary = {"status": "needs_attention", "profile_count": 2, "needs_attention_count": 1,
                               "blocked_count": 1, "summary": {"skills": {"blocked": 1}, "mcp": {"current": 2}},
                               "recommended_command": "oksoko integrate --audit"}
        with patch.dict(sys.modules, {"oksoko.updates": SimpleNamespace(get_update_status=read_status)}), \
                patch("oksoko.client_integrations.summarize_upgrade_integrations", return_value=integration_summary):
            self.assertEqual(self.request("GET", "/api/update?refresh=1", auth=False)[0], 401)
            self.assertEqual(self.request("POST", "/api/update", {"apply": True})[0], 405)
            self.assertEqual(self.request("GET", "/api/update?refresh=1&refresh=1")[0], 400)
            read_status.assert_not_called()
            code, data, headers = self.request("GET", "/api/update")
            self.assertEqual((code, data), (200, {**status, "client_integrations": integration_summary}))
            self.assertEqual(set(data["client_integrations"]), {"status", "profile_count", "needs_attention_count",
                             "blocked_count", "summary", "recommended_command"})
            self.assertNotIn(str(self.engine.paths.state_dir), json.dumps(data))
            self.assertNotIn(str(self.engine.paths.config_dir), json.dumps(data))
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(self.request("GET", "/api/update?refresh=1")[:2],
                             (200, {**status, "client_integrations": integration_summary}))
            # A second caller reads the cache while another refresh owns the lock.
            with self.server.update_refresh:
                self.assertEqual(self.request("GET", "/api/update?refresh=1")[:2],
                                 (200, {**status, "client_integrations": integration_summary}))
            self.assertEqual(read_status.call_args_list, [
                call(self.engine.paths), call(self.engine.paths, refresh=True), call(self.engine.paths),
            ])

    def submit_project_refusal(self, project, *, provider=None):
        submission = {"project_id": project.project_id, "prompt": "Inspect the project"}
        if provider is not None:
            submission["provider"] = provider
        with patch("oksoko.web.utc_now_iso", return_value="2026-05-08T12:00:00Z"):
            status, payload, _ = self.request("POST", "/api/jobs", submission)
            self.assertEqual(status, 202, payload)
            jobs = self.server.jobs
            with jobs.changed:
                self.assertTrue(jobs.changed.wait_for(lambda: not jobs.active and not jobs.waiting, timeout=5))
        self.assertIsNone(self.engine.store.find_task_by_idempotency_key(project.project_id, payload["id"]))
        return payload["id"]

    def test_rejected_named_profile_has_timestamp_and_localized_reason(self):
        project = self.project("named-project")
        self.engine.registry.disable(self.adapter.name)
        job_id = self.submit_project_refusal(project, provider=self.adapter.name)
        for lang in ("tr", "en"):
            status, payload, _ = self.request("GET", f"/api/projects/{project.project_id}", lang=lang)
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["jobs"], [{
                "id": job_id, "title": "Inspect the project", "status": "failed", "scope": "read_only",
                "requested_provider": self.adapter.name, "updated_at": "2026-05-08T12:00:00Z",
                "error": get_catalog(lang)["error.project_provider_disabled"],
                "error_detail": None,
            }])
        self.assertEqual(self.adapter.calls, [])

    def test_write_submission_refuses_named_only_worker_routing(self):
        adapter = FakeAdapter("codex")
        name = "codex-2"
        self.engine.registry.register(adapter, profile=AgentProfile(name, "codex", "codex", auth_profile=name))
        project = self.project("named-only", allowed_providers=[name])
        body = {"project_id": project.project_id, "prompt": "Edit a file", "scope": "workspace_write"}
        with (
            patch.object(adapter, "discover", wraps=adapter.discover) as discover,
            patch.object(adapter, "probe_quota", wraps=adapter.probe_quota) as probe,
            patch.object(self.engine.store, "start_project_activity", wraps=self.engine.store.start_project_activity) as activity,
        ):
            for lang, provider in product(("en", "tr"), ({}, {"provider": name})):
                status, payload, _ = self.request("POST", "/api/jobs", body | provider, lang=lang)
                self.assertEqual(status, 409, payload)
                self.assertEqual(payload, {"error": get_catalog(lang)["error.project_worker_accounts_excluded"]})
            discover.assert_not_called()
            probe.assert_not_called()
            activity.assert_not_called()
        self.assertEqual(adapter.calls, [])

    def test_write_submission_dispatches_with_unknown_worker_quota(self):
        project = self.project("write-project")
        root = Path(project.canonical_path)
        self.assertEqual(_run_git(["init", "--template=", "-q"], root, isolated_config=True).returncode, 0)
        self.assertEqual(_run_git(
            ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
             "commit", "--allow-empty", "--no-gpg-sign", "-qm", "Fixture"],
            root, isolated_config=True,
        ).returncode, 0)
        self.assertEqual(self.engine.store.list_quota_snapshots(), {})
        self.adapter.enqueue(FakeScriptStep(write_file=("result.txt", "Worker edit\n")))
        status, queued, _ = self.request("POST", "/api/jobs", {
            "project_id": project.project_id, "prompt": "Add result.txt", "scope": "workspace_write",
        }, lang="en")
        self.assertEqual(status, 202, queued)
        jobs = self.server.jobs
        with jobs.changed:
            self.assertTrue(jobs.changed.wait_for(lambda: not jobs.write_active and not jobs.write_waiting, timeout=20))
        task = self.engine.store.find_task_by_idempotency_key(project.project_id, queued["id"])
        self.assertIsNotNone(task)
        self.assertEqual(task.status.value, "succeeded", task.error_message)
        self.assertEqual([req.permission_scope for req in self.adapter.calls],
                         [PermissionScope.WORKSPACE_WRITE, PermissionScope.READ_ONLY])
        self.assertFalse((root / "result.txt").exists())

    def test_project_panel_distinguishes_paid_and_unverified_sign_in(self):
        for mode, key in (("paid_api", "error.project_paid_session"),
                          ("unknown", "error.project_billing_unverified")):
            with self.subTest(mode=mode):
                adapter = FakeAdapter(mode, billing=BillingEvidence(mode, "Private provider status"))
                self.engine.registry.register(adapter)
                project = self.project(mode, allowed_providers=[mode])
                self.submit_project_refusal(project, provider=mode)
                _, payload, _ = self.request("GET", f"/api/projects/{project.project_id}", lang="en")
                self.assertEqual(payload["jobs"][0]["error"], get_catalog("en")[key])
                self.assertNotIn("Private provider status", json.dumps(payload))
                self.assertEqual(adapter.calls, [])

    def test_automatic_refusal_recency_and_queue_priority(self):
        project = self.project("automatic-project")
        other = self.project("other-project")
        path = Path(project.canonical_path)
        with patch("oksoko.store.utc_now_iso", return_value="2026-05-08T11:00:00Z"):
            older = self.engine.run_managed_task(project_path=path, prompt="Older task").task
        with patch.object(self.engine, "run_managed_task", side_effect=RuntimeError(
            "Provider settings contain an active billing or command override: /private/example"
        )):
            rejected = self.submit_project_refusal(project)
        with patch("oksoko.store.utc_now_iso", return_value="2026-05-08T13:00:00Z"):
            newer = self.engine.run_managed_task(project_path=path, prompt="Newer task").task

        path = f"/api/projects/{project.project_id}"
        launch = threading.Event()
        release = threading.Event()

        def block_dispatch(**kwargs):
            launch.set()
            release.wait(timeout=5)

        with patch.object(self.engine, "run_managed_task", side_effect=block_dispatch):
            try:
                status, starting, _ = self.request("POST", "/api/jobs", {
                    "project_id": project.project_id, "prompt": "Starting job",
                })
                self.assertEqual(status, 202)
                self.assertTrue(launch.wait(timeout=5))
                status, queued, _ = self.request("POST", "/api/jobs", {
                    "project_id": project.project_id, "prompt": "Queued job",
                })
                self.assertEqual(status, 202)
                status, payload, _ = self.request("GET", path, lang="en")
                self.assertEqual(status, 200, payload)
                self.assertEqual([(row["id"], row["status"]) for row in payload["jobs"]], [
                    (starting["id"], "starting"), (queued["id"], "queued"),
                    (newer.task_id, "succeeded"), (rejected, "failed"), (older.task_id, "succeeded"),
                ])
                refusal = payload["jobs"][3]
                self.assertIsNone(refusal["requested_provider"])
                self.assertEqual(refusal["updated_at"], "2026-05-08T12:00:00Z")
                self.assertEqual(refusal["error"], get_catalog("en")["error.project_failed"])
                self.assertEqual(self.request("GET", f"/api/projects/{other.project_id}")[1]["jobs"], [])
            finally:
                release.set()
                jobs = self.server.jobs
                with jobs.changed:
                    self.assertTrue(jobs.changed.wait_for(lambda: not jobs.active and not jobs.waiting, timeout=5))

    def test_codex_override_refusal_is_sanitized_and_blocks_discovery(self):
        config = self.engine.paths.state_dir / "private-codex-config"
        config.mkdir()
        (config / "config.toml").write_text(
            'notify = ["/private/custom-command", "private-account@example.invalid"]\n', encoding="utf-8",
        )
        binary = config / "fixture-codex"
        binary.touch(mode=0o700)
        adapter = CodexAdapter(config_root=config)
        profile = replace(adapter.default_profile(), profile_id="codex-fixture")
        self.engine.registry.register(adapter, profile=profile)
        project = self.project("codex-project", allowed_providers=[profile.profile_id])
        with patch.object(adapter, "_find_binary", return_value=str(binary)), patch.object(
            adapter, "discover_native", side_effect=AssertionError("The fixture binary must not be probed"),
        ) as discover:
            job_id = self.submit_project_refusal(project, provider=profile.profile_id)
        discover.assert_not_called()
        for lang in ("tr", "en"):
            status, payload, _ = self.request("GET", f"/api/projects/{project.project_id}", lang=lang)
            self.assertEqual(status, 200, payload)
            row, = payload["jobs"]
            self.assertEqual(row["id"], job_id)
            self.assertEqual(row["requested_provider"], profile.profile_id)
            self.assertEqual(row["error"], translate(lang, "error.project_provider_settings_named", settings="notify"))
            for private in ("CODEX_HOME", "/private/custom-command",
                            "private-account@example.invalid", str(config)):
                self.assertNotIn(private, json.dumps(row))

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

    def test_completed_team_attribution_uses_verified_attempts_through_panel(self):
        self.adapter.enqueue(FakeScriptStep(stdout=json.dumps({"steps": ["Compare cost", "Compare quality"]})))
        status, payload, _ = self.request("POST", "/api/work", {
            "text": "Compare two approaches", "mode": "analysis", "request_id": "attribution-fixture",
        })
        self.assertEqual(status, 202, payload)
        job_id = payload["job"]["id"]
        path = f"/api/work/{job_id}"
        detail = path + "?include=attribution"
        self.assertEqual(self.request("GET", detail)[1], {"attribution": []})
        self.assertEqual(self.request("GET", detail, auth=False)[0], 401)
        self.assertEqual(self.request("GET", "/api/work/" + "0" * 32 + "?include=attribution")[0], 404)
        work = self.server.work
        work._run(work._claim())
        ordinary = self.request("GET", path)[1]["job"]
        self.assertEqual(ordinary["status"], "succeeded", ordinary)
        self.assertNotIn("attribution", ordinary)
        self.assertNotIn("attribution", self.request("GET", "/api/work")[1]["jobs"][0])

        # Seed historical attempt evidence independently of the dispatch policy.
        stage = work.completed_stage(job_id, "team")
        first, second = (worker["task_id"] for worker in stage["worker_results"])
        with self.engine.store.transaction() as db:
            db.execute("""UPDATE attempts SET model = 'recorded-model', effort = 'high', attempt_number = 5
                          WHERE task_id = ?""", (first,))
            db.execute("UPDATE attempts SET model = 'private-account@example.invalid' WHERE task_id = ?", (second,))
            db.executemany("""INSERT INTO attempts (attempt_id, task_id, session_id, provider, attempt_number,
                               status, started_at, finished_at, model, effort, launch_authorized, launch_acknowledged)
                               SELECT ?, task_id, session_id, ?, ?, ?, started_at, finished_at,
                                      'earlier-model', 'low', ?, ?
                               FROM attempts WHERE task_id = ? AND attempt_number = 5""", [
                ("gate-refusal", "never-launched", 1, "not_started", 0, 0, first),
                ("first-launch", "previous-profile", 2, "failed", 1, 1, first),
                ("same-profile-retry", "previous-profile", 3, "failed", 1, 1, first),
                ("unconfirmed-launch", "uncertain-profile", 4, "launch_uncertain", 1, 0, first),
            ])

        with work.conversations._database() as db:
            db.execute("UPDATE panel_work_metrics SET tokens = 0 WHERE work_id = ? AND task_id = ?", (job_id, first))
            db.executemany("""INSERT INTO panel_work_metrics (attempt_id, work_id, stage, task_id, category,
                               role, provider, duration_seconds, tokens, created_at)
                               VALUES (?, ?, 'team', ?, 'analysis', 'worker', 'previous-profile', 1, ?, ?)""", [
                ("first-launch", job_id, first, 137, "2026-05-08T10:00:00Z"),
                ("same-profile-retry", job_id, second, 999, "2026-05-08T10:00:00Z"),
            ])
        now = datetime(2026, 5, 8, 12, tzinfo=timezone.utc)
        fresh = (now - timedelta(minutes=1)).isoformat()
        old = (now - timedelta(hours=1)).isoformat()
        reset = (now + timedelta(hours=1)).isoformat()
        for profile, observed, windows in (
            ("fixture", fresh, (QuotaWindow("five-hour", remaining_pct=82, reset_at=reset),
                                QuotaWindow("earlier-window", remaining_pct=40, reset_at=old))),
            ("previous-profile", old, (QuotaWindow("weekly"),)),
        ):
            self.engine.store.save_quota_snapshot(QuotaSnapshot(
                profile, Availability.AVAILABLE, observed_at=observed, windows=windows,
            ))
        ordinary = self.request("GET", path)[1]["job"]

        with (
            patch("oksoko.work.datetime", wraps=datetime) as clock,
            patch.object(self.engine, "refresh_quotas", side_effect=AssertionError("Unexpected quota refresh")),
            patch.object(self.adapter, "discover", side_effect=AssertionError("Unexpected discovery")),
            patch.object(self.adapter, "probe_quota", side_effect=AssertionError("Unexpected quota probe")),
        ):
            clock.now.return_value = now
            status, payload, _ = self.request("GET", detail)
        self.assertEqual(status, 200, payload)
        rows = payload["attribution"]
        self.assertEqual([{key: row[key] for key in ("subtask", "profile", "model", "effort", "tokens")}
                          for row in rows], [
            {"subtask": 0, "profile": "fixture", "model": None, "effort": None, "tokens": None},
            {"subtask": 1, "profile": "fixture", "model": "recorded-model", "effort": "high", "tokens": 0},
            {"subtask": 2, "profile": "fixture", "model": None, "effort": None, "tokens": None},
        ])
        self.assertEqual(rows[1]["attempts"], [
            {"number": 2, "profile": "previous-profile", "model": "earlier-model", "effort": "low", "tokens": 137,
             "status": "failed", "retry": False, "provider_switch": False, "error_kind": "none"},
            {"number": 3, "profile": "previous-profile", "model": "earlier-model", "effort": "low", "tokens": None,
             "status": "failed", "retry": True, "provider_switch": False, "error_kind": "none"},
            {"number": 5, "profile": "fixture", "model": "recorded-model", "effort": "high", "tokens": 0,
             "status": "succeeded", "retry": True, "provider_switch": True, "error_kind": "none"},
        ])
        self.assertIsNone(rows[2]["attempts"][0]["model"])
        self.assertIsNone(rows[2]["attempts"][0]["tokens"])
        self.assertEqual(rows[1]["account_quota"], [
            {"profile": "previous-profile", "observed_at": old, "windows": [
                {"name": "weekly", "remaining_pct": None, "reset_at": None, "stale": True},
            ]},
            {"profile": "fixture", "observed_at": fresh, "windows": [
                {"name": "five-hour", "remaining_pct": 82, "reset_at": reset, "stale": False},
                {"name": "earlier-window", "remaining_pct": 40, "reset_at": old, "stale": True},
            ]},
        ])
        self.assertEqual(self.request("GET", path)[1]["job"], ordinary)

    def test_existing_attribution_without_metrics_or_quota_is_read_only_and_scoped(self):
        self.adapter.enqueue(FakeScriptStep(stdout=json.dumps({"steps": ["Compare cost", "Compare quality"]})))
        work = self.server.work
        folder_root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"OKSOKO_WEB_PROJECT_ROOT": str(folder_root)}))
        work.folders.root = folder_root
        source = folder_root / "owner-project"
        source.mkdir()
        (source / "README.md").write_text("Project fixture.", encoding="utf-8")
        project = self.engine.init_project(source)
        job = work.submit(None, {"text": "Compare approaches", "mode": "analysis", "request_id": "old-history",
                                 "folder": source.name},
                          owner_scope="owner", owner_project_id=project.project_id)
        work._run(work._claim())
        latest = work.get(job["id"])
        self.assertEqual(latest["status"], "succeeded", latest)
        stage = work.completed_stage(job["id"], "team")
        with self.engine.store.transaction() as db:
            db.execute("DELETE FROM quota_snapshots")
            db.execute("DELETE FROM attempts WHERE task_id = ?", (stage["worker_results"][1]["task_id"],))
        with work.conversations._database() as db:
            db.execute("DROP TABLE panel_work_metrics")

        reader = OksokoEngine(paths=self.engine.paths, config=self.engine.config,
                              registry=self.engine.registry, read_only=True)
        work_reader = WorkService(ConversationService(reader, read_only=True))
        self.addCleanup(work_reader.close)
        detail = f"/api/work/{job['id']}?include=attribution"
        with (
            patch.object(self.server, "work", work_reader),
            patch.object(reader, "refresh_quotas", side_effect=AssertionError("Unexpected quota refresh")),
            patch.object(self.adapter, "probe_quota", side_effect=AssertionError("Unexpected quota probe")),
        ):
            status, payload, _ = self.request("GET", detail)
            self.assertEqual(status, 200, payload)
            for scope in ({"owner_scope": "another-owner"}, {"project_id": "another-project"}):
                with self.subTest(scope=scope), self.assertRaises(ConversationError) as error:
                    work_reader.get(job["id"], include_attribution=True, **scope)
                self.assertEqual(error.exception.status, 404)
            self.assertEqual(work_reader.get(job["id"], owner_scope="owner", project_id=project.project_id,
                                             include_attribution=True)["attribution"], payload["attribution"])

        director, first, second = payload["attribution"]
        for row in (director, first):
            attempt, = row["attempts"]
            self.assertEqual(attempt["profile"], "fixture")
            self.assertIsNone(attempt["tokens"])
            self.assertEqual(row["account_quota"], [{"profile": "fixture", "observed_at": None, "windows": []}])
        self.assertEqual(second, {"subtask": 2, "profile": None, "model": None, "effort": None, "tokens": None,
                                  "attempts": [], "account_quota": []})
        with work_reader.conversations._read_database() as db:
            self.assertEqual(work_reader._columns(db, "panel_work_metrics"), set())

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

    def test_expert_quota_surfaces_the_codex_conflict_without_an_extra_probe(self):
        self.assertEqual(self.request("POST", PREFERENCES, {"lang": "en", "mode": "expert"})[0], 200)
        summary = {"codex:shared": {"members": [self.adapter.name], "observation_conflict": {
            "windows": [{"name": "7d", "seat_scope_unverified": True}],
        }}}
        with patch.object(self.engine.router, "summarize_quota_pools", return_value=summary), patch.object(
            self.engine, "refresh_quotas", side_effect=AssertionError("Unexpected quota probe"),
        ):
            status, payload, _ = self.request("GET", "/api/quota")
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["expert"]["codex_quota_conflict"])
        self.assertTrue(payload["expert"]["codex_quota_seat_scope_unverified"])
        for lang in ("en", "tr"):
            self.assertIn("panel.codex_quota_conflict", get_catalog(lang))
            self.assertIn("panel.codex_quota_seat_scope_unverified", get_catalog(lang))

    def test_agents_status_surfaces_codex_conflict_flags_without_a_quota_probe(self):
        with (
            patch.object(self.engine, "refresh_quotas", side_effect=AssertionError("Unexpected quota refresh")),
            patch.object(self.adapter, "probe_quota", side_effect=AssertionError("Unexpected quota probe")),
            patch.object(self.engine.router, "summarize_quota_pools") as summarize,
        ):
            for conflict, seat_scope_unverified in ((False, False), (True, False), (True, True)):
                with self.subTest(conflict=conflict, seat_scope_unverified=seat_scope_unverified):
                    pool = {"members": ["codex"]}
                    if conflict:
                        pool["observation_conflict"] = {"windows": [{
                            "name": "7d", "seat_scope_unverified": seat_scope_unverified,
                        }]}
                    summarize.return_value = {"codex:shared": pool}
                    status, payload, _ = self.request("GET", "/api/agents/status")
                    self.assertEqual(status, 200, payload)
                    self.assertIs(payload["codex_quota_conflict"], conflict)
                    self.assertIs(payload["codex_quota_seat_scope_unverified"], seat_scope_unverified)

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

    def test_both_panel_routes_serve_the_localized_modular_shell(self):
        for path, lang in product(("/", "/projects"), ("en", "tr")):
            with self.subTest(path=path, lang=lang):
                status, page, headers = self.request("GET", path, auth=False, lang=lang)
                self.assertEqual(status, 200)
                self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
                markup = AssetMarkup(page).elements
                self.assertIn({"lang": lang}, markup)
                self.assertIn({"type": "module", "src": "/app/js/app.js"}, markup)
                self.assertIn({"id": "app"}, markup)
                self.assertNotIn(b"{{", page)

    def test_modular_settings_expose_and_save_view_preferences(self):
        status, app, _ = self.request("GET", "/app/js/app.js", auth=False)
        self.assertEqual(status, 200)
        self.assertIn(b'from "./views/settings.js"', app)
        self.assertIn(b'post("/api/ui/preferences", values)', app)
        status, settings, _ = self.request("GET", "/app/js/views/settings.js", auth=False)
        self.assertEqual(status, 200)
        self.assertIn(b'field(t("language"), lang), field(t("mode"), mode)', settings)
        for value in (b"en", b"tr", b"simple", b"expert"):
            self.assertIn(b'h("option", {value: "' + value + b'"', settings)
        self.assertIn(b"ctx.preferences({lang: lang.value, mode: mode.value})", settings)
        self.assertIn(b'locale.mode === "expert" ? tabNames : common', settings)
