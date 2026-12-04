"""Offline tests for atomic spend admission and configured free-tier routing."""

import json
import os
import sqlite3
import stat
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.base import RunRequest
from oksoko.adapters.openai_compat import OpenAICompatFreeTierAdapter
from oksoko.config import GlobalConfig, resolve_paths, save_global_config
from oksoko.core import OksokoEngine, QuotaAdmissionDenied, SubtaskSpec, WorkerUnavailable
from oksoko.models import ErrorKind, Mode, PermissionScope, TaskStatus
from oksoko.runner import build_sanitized_env
from oksoko.spend_ledger import SpendCapExceeded, SpendCaps, SpendLedger


class SpendLedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data_dir = Path(tmp.name) / "data"

    def test_zero_defaults_and_private_wal(self):
        ledger = SpendLedger(self.data_dir, "project-a")
        with self.assertRaises(SpendCapExceeded):
            ledger.reserve("task", 0.000000001)
        ledger.settle(ledger.reserve("task", 0))
        self.assertEqual(ledger.summary().settled, 0)
        self.assertEqual(stat.S_IMODE(ledger.path.stat().st_mode), 0o600)
        with closing(sqlite3.connect(ledger.path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            db.execute("BEGIN")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM spend_entries").fetchone()[0], 2)
            for suffix in ("-wal", "-shm"):
                self.assertEqual(stat.S_IMODE(Path(str(ledger.path) + suffix).stat().st_mode), 0o600)

    def test_concurrent_reservations_respect_each_cap(self):
        for scope, caps in (
            ("task", SpendCaps(0.3, 2, 2)),
            ("day", SpendCaps(2, 0.3, 2)),
            ("project", SpendCaps(2, 2, 0.3)),
        ):
            with self.subTest(scope=scope):
                ledger = SpendLedger(self.data_dir, scope, caps=caps)
                start = threading.Barrier(12, timeout=5)

                def reserve(index):
                    start.wait()
                    try:
                        return ledger.reserve("shared" if scope == "task" else f"task-{index}", 0.1)
                    except SpendCapExceeded as exc:
                        self.assertIn(scope, str(exc))
                        return None

                with ThreadPoolExecutor(max_workers=12) as pool:
                    accepted = [result for result in pool.map(reserve, range(12)) if result]
                self.assertEqual(len(accepted), 3)
                self.assertEqual(ledger.summary().reserved, Decimal("0.3"))

    def test_stale_release_and_settlement_are_append_only_and_project_scoped(self):
        caps = SpendCaps(2, 2, 2)
        ledger = SpendLedger(self.data_dir, "project-a", caps=caps, paid_fallback_acknowledged=True)
        other = SpendLedger(self.data_dir, "project-b", caps=caps)
        canary = "opaque ledger identifier must stay private"
        with patch("oksoko.spend_ledger.time.time", return_value=100):
            stale = ledger.reserve(canary, 0.5)
            launched = ledger.reserve(canary, 1.5)
            ledger.mark_launched(launched)
            other.reserve(canary, 1)
        with patch("oksoko.spend_ledger.time.time", return_value=200):
            self.assertEqual(ledger.release_stale(60), 1)
            self.assertEqual(ledger.release_stale(60), 0)
            self.assertEqual(other.summary().reserved, 1)
            with self.assertRaises(ValueError):
                ledger.mark_launched(stale)
            with self.assertRaises(ValueError):
                other.settle(launched)
            self.assertEqual(ledger.settle(launched), Decimal("1.5"))
            self.assertEqual(ledger.settle(launched), Decimal("1.5"))
            replacement = ledger.reserve(canary, 0.5)
            self.assertEqual(ledger.settle(replacement, 0.2), Decimal("0.2"))
        self.assertEqual(ledger.summary().settled, Decimal("1.7"))
        self.assertEqual(ledger.summary().reserved, 0)
        with closing(sqlite3.connect(ledger.path)) as db:
            self.assertEqual(
                db.execute("SELECT kind, COUNT(*) FROM spend_entries GROUP BY kind ORDER BY kind").fetchall(),
                [("launch", 1), ("release", 1), ("reserve", 4), ("settle", 2)],
            )
            self.assertNotIn(canary, "\n".join(db.iterdump()))

    def test_positive_launch_requires_caps_and_operator_acknowledgement(self):
        caps = SpendCaps(1, 1, 1)
        ledger = SpendLedger(self.data_dir, "project-a", caps=caps)
        reservation = ledger.reserve("task", 1)
        with self.assertRaisesRegex(ValueError, "operator acknowledgement"):
            ledger.mark_launched(reservation)
        with self.assertRaisesRegex(SpendCapExceeded, "configured caps"):
            SpendLedger(self.data_dir, "project-a", paid_fallback_acknowledged=True).mark_launched(reservation)
        approved = SpendLedger(self.data_dir, "project-a", caps=caps, paid_fallback_acknowledged=True)
        approved.mark_launched(reservation)
        with self.assertRaises(ValueError):
            approved.mark_launched(reservation)

    def test_pending_maximum_counts_across_utc_midnight(self):
        ledger = SpendLedger(self.data_dir, "project-a", caps=SpendCaps(2, 1, 2), paid_fallback_acknowledged=True)
        with patch("oksoko.spend_ledger.time.time", return_value=86399):
            reservation = ledger.reserve("first", 1)
            ledger.mark_launched(reservation)
        with patch("oksoko.spend_ledger.time.time", return_value=86400):
            with self.assertRaisesRegex(SpendCapExceeded, "day"):
                ledger.reserve("second", 1)
            ledger.settle(reservation)
            self.assertEqual(ledger.summary().day_committed, 0)
            ledger.reserve("second", 1)


class FreeTierTests(unittest.TestCase):
    name = "free-test"
    url = "https://provider.invalid/v1"
    credential_env = "OKSOKO_TEST_FREE_TIER_TOKEN"
    secret = "opaque-fixture-credential"

    def settings(self, **overrides):
        return {"enabled": True, "base_url": self.url, "model": "free-model",
                "credential_env": self.credential_env, **overrides}

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            self.credential_env: self.secret, "OKSOKO_MANAGED_ROLE": "",
        }))
        # Every transport boundary is stubbed. The adapter still parses an HTTP
        # response and runs its real request, billing and launch admission logic.
        self.dns = self.enterContext(patch("oksoko.adapters.openai_compat.socket.getaddrinfo",
                                           return_value=[(2, 1, 6, "", ("192.0.2.1", 443))]))
        self.socket = self.enterContext(patch("oksoko.adapters.openai_compat.socket.socket"))
        self.tls = self.enterContext(patch("oksoko.adapters.openai_compat.ssl.SSLContext"))
        self.connection = self.enterContext(patch("oksoko.adapters.openai_compat.http.client.HTTPConnection"))
        self.response = self.connection.return_value.getresponse.return_value.__enter__.return_value

    def respond(self, status, document=None, **headers):
        data = json.dumps(document or {}).encode()
        self.response.status = status
        self.response.length = len(data)
        self.response.read.return_value = data
        self.response.getheader.side_effect = lambda name, default=None: headers.get(name, default)

    def adapter(self):
        options = self.settings()
        del options["enabled"]
        return OpenAICompatFreeTierAdapter(self.name, **options)

    @staticmethod
    def request():
        return RunRequest("A text request", Path("."), permission_scope=PermissionScope.READ_ONLY)

    def make_dispatch(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        project_dir = root / "project"
        project_dir.mkdir()
        paths = resolve_paths(root / "state")
        save_global_config(paths, GlobalConfig(adapter_configs={self.name: self.settings()}))
        engine = OksokoEngine(paths=paths)
        project = engine.init_project(project_dir, allowed_providers=[self.name], auto_failover=True)
        parent = engine.store.create_director_session(
            project.project_id, "fixture-director", Mode.TEAM, permission_scope=PermissionScope.WORKSPACE_WRITE,
        )
        self.addCleanup(engine.store.release_session, parent.session_id)

        def dispatch():
            return engine.delegate_subtask(
                project_path=project_dir, parent_session_id=parent.session_id,
                parent_fencing_token=parent.fencing_token, parent_task_id=None,
                spec=SubtaskSpec(description="A text request", provider=self.name, timeout_seconds=3),
            )

        return engine, project, dispatch

    def test_catalog_rejects_insecure_endpoints_and_raw_keys_without_network(self):
        for overrides in (
            {"base_url": "http://provider.invalid/v1"},
            {"base_url": "https://user:pass@provider.invalid/v1"},
            {"base_url": "https://provider.invalid/v1?key=anything"},
            {"api_key": self.secret},
            {"credential_env": "unusable=name"},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError) as error:
                GlobalConfig(adapter_configs={self.name: self.settings(**overrides)})
            self.assertNotIn(self.secret, str(error.exception))
        self.assertEqual(GlobalConfig(adapter_configs={self.name: self.settings(enabled=False)}
                                      ).free_tier_adapter_configs(), {})
        self.dns.assert_not_called()
        self.socket.assert_not_called()

    def test_https_only_credential_and_redaction_in_managed_output(self):
        engine, _, dispatch = self.make_dispatch()
        self.respond(200, {"choices": [{"message": {"role": "assistant", "content": self.secret}}]})
        result = dispatch()
        self.assertEqual(result["status"], TaskStatus.SUCCEEDED.value, result)
        self.assertEqual(result["output"], "[REDACTED]")
        self.assertEqual(self.tls.return_value.wrap_socket.call_args.kwargs["server_hostname"], "provider.invalid")
        headers = self.connection.return_value.request.call_args.kwargs["headers"]
        self.assertEqual(headers["Authorization"], f"Bearer {self.secret}")
        self.assertNotIn(self.credential_env, build_sanitized_env(
            allow_env_keys=(self.credential_env,), env_overrides={self.credential_env: self.secret},
        ))
        for path in engine.paths.data_dir.glob("state.db*"):
            self.assertNotIn(self.secret.encode(), path.read_bytes())
        self.assertNotIn(self.secret, engine.paths.config_file.read_text())
        self.assertNotIn(self.secret, repr(engine.store.list_events()))

    def test_402_persists_hold_and_blocks_work_without_failover(self):
        engine, project, dispatch = self.make_dispatch()
        self.respond(402, {"error": self.secret})
        result = dispatch()
        self.assertEqual(result["status"], TaskStatus.BLOCKED.value, result)
        self.assertEqual(result["error_kind"], "paid_api")
        self.assertEqual(result["failovers"], [])
        self.assertEqual(engine.store.get_task(result["task_id"]).error_kind, ErrorKind.PAID_API)
        self.assertFalse(engine.registry.is_enabled(self.name))
        self.assertFalse(OksokoEngine(paths=engine.paths).registry.is_enabled(self.name))
        event, = engine.store.list_events(project_id=project.project_id, event_type="adapter.paid_hold")
        self.assertEqual(event["payload"], {"adapter": self.name, "error_kind": "paid_api"})
        self.response.read.assert_not_called()
        with self.assertRaises(WorkerUnavailable):
            dispatch()
        self.connection.return_value.request.assert_called_once()

    def test_paid_evidence_blocks_success_and_subsequent_calls(self):
        for document, headers in (
            ({"usage": {"cost": 0.01}}, {}),
            ({}, {"X-Billing-Mode": "paid_api"}),
        ):
            with self.subTest(document=document, headers=headers):
                adapter = self.adapter()
                self.respond(200, document, **headers)
                self.connection.reset_mock()
                self.assertEqual(adapter.execute(self.request(), None).error_kind, ErrorKind.PAID_API)
                self.assertEqual(adapter.execute(self.request(), None).error_kind, ErrorKind.PAID_API)
                self.assertEqual(adapter.discover().billing.mode, "paid_api")
                self.connection.return_value.request.assert_called_once()

    def test_429_pauses_for_provider_retry_after(self):
        engine, _, dispatch = self.make_dispatch()
        self.respond(429, {"error": self.secret}, **{"Retry-After": "47"})
        result = dispatch()
        self.assertEqual(result["status"], TaskStatus.PAUSED_QUOTA.value, result)
        self.assertEqual(result["error_kind"], "quota_exhausted")
        self.assertEqual(result["retry_after_seconds"], 47)
        self.assertIsNotNone(engine.store.get_task(result["task_id"]).next_retry_at)
        self.assertTrue(engine.registry.is_enabled(self.name))
        with self.assertRaises(QuotaAdmissionDenied):
            dispatch()
        self.connection.return_value.request.assert_called_once()
        self.response.read.assert_not_called()

    def test_missing_credential_never_contacts_endpoint(self):
        adapter = self.adapter()
        with patch.dict(os.environ, {self.credential_env: "", "OPENAI_API_KEY": "unrelated"}):
            self.assertEqual(adapter.execute(self.request(), None).error_kind, ErrorKind.AUTH_REQUIRED)
        self.dns.assert_not_called()
