"""SIMULATION: provider status evidence through Oksoko's managed admission paths."""

import subprocess
import threading
import unittest
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import test_rc5_stabilization as fixtures
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.billing import BillingEvidence, claude_billing, codex_billing
from oksoko.config import load_global_config, set_billing_ack
from oksoko.core import OksokoEngine, PolicyViolationError, SubtaskSpec
from oksoko.models import TaskStatus


class BillingTests(unittest.TestCase):
    setUp = fixtures.RC5StabilizationTests.setUp
    git = fixtures.RC5StabilizationTests.git
    engine = fixtures.RC5StabilizationTests.engine

    def test_billing_rules_table_classification(self):
        """SIMULATION: Codex login status and Claude auth status."""
        for text, expected in (
            ("Logged in using an API key - fixture", "paid_api"),
            ("Logged in using ChatGPT\nLogged in using Console", "paid_api"),
            ("Logged in using ChatGPT", "subscription"),
            ("Logged in using ChatGPTunknown", "unknown"),
            ("Logged in using other", "unknown"),
        ):
            self.assertEqual(codex_billing(text, True).mode, expected)
        for status, expected in (
            ({"authMethod": "console", "loggedIn": True}, "paid_api"),
            ({"authMethod": "claude.ai", "billingType": "API key", "loggedIn": True}, "paid_api"),
            ({"authMethod": "claude.ai", "loggedIn": True}, "subscription"),
            ({"authMethod": "claude.ai", "loggedIn": "true"}, "unknown"),
            ({"authMethod": "other", "loggedIn": True}, "unknown"),
        ):
            self.assertEqual(claude_billing(status).mode, expected)

    def test_paid_session_refused_on_every_dispatch_path(self):
        """SIMULATION: a paid Codex instance as director, worker, fallback and resume candidate."""
        paid = FakeAdapter("paid", billing=BillingEvidence("paid_api"),
                           quota_snapshot=fixtures.quota("paid", 99))
        good = FakeAdapter("good", quota_snapshot=fixtures.quota("good", 75))
        engine = self.engine(paid, good)
        engine.init_project(self.repo, allowed_providers=["paid", "good"], auto_resume=True, auto_failover=True)
        args = dict(project_path=self.repo, prompt="fixture")
        with self.assertRaisesRegex(PolicyViolationError, "paid API or Console"):
            engine.run_managed_task(**args, director_provider="paid")
        with self.assertRaisesRegex(PolicyViolationError, "paid API or Console"):
            engine.run_managed_task(**args, director_provider="good", subtasks=[SubtaskSpec("Work", "paid")])
        with self.assertRaisesRegex(PolicyViolationError, "paid API or Console"):
            engine.handover(self.repo, "paid")
        with self.assertRaises(PolicyViolationError):
            engine.acknowledge_billing("paid", confirm=True, revoke=False)
        result = engine.run_managed_task(**args)
        self.assertEqual(result.director_provider, "good")
        self.assertEqual(next(row["status"] for row in result.routing_decision.candidates
                              if row["provider"] == "paid"), "paid_session")

        # A near-depleted director must not hand over to its paid peer.
        good.set_quota_snapshot(fixtures.quota("good", 2))
        near = engine.run_managed_task(**args, director_provider="good")
        self.assertEqual(near.director_provider, "good")
        good.set_quota_snapshot(fixtures.quota("good", 90))
        good.enqueue(FakeScriptStep(returncode=1, stderr="429 rate limit exceeded"))
        paused = engine.run_managed_task(**args, director_provider="good", idempotency_key="paused").task
        self.assertEqual(paused.status, TaskStatus.PAUSED_QUOTA)
        self.assertEqual(engine.resume_project(self.repo, force=True, preferred_provider="paid"), [])
        unavailable = fixtures.quota("good", 0)
        good.set_quota_snapshot(unavailable)
        engine.set_quota_snapshot(unavailable)
        self.assertEqual(engine.resume_project(self.repo, triggered_by_auto=True, force=True), [])
        self.assertFalse(paid.calls)

    def test_unknown_requires_scoped_confirmation_and_reauthorization(self):
        """SIMULATION: a third authentication method and reliable Claude account identity."""
        evidence = claude_billing({"authMethod": "other", "loggedIn": True, "accountId": "fixture-account-1"})
        encounter = FakeAdapter("local", billing=evidence)
        engine = self.engine(encounter)
        task = dict(project_path=self.repo, prompt="fixture", director_provider="local")
        with self.assertRaisesRegex(PolicyViolationError, "account-scoped"):
            engine.run_managed_task(**task)
        self.assertFalse(encounter.calls)
        ack = engine.acknowledge_billing("local", confirm=True, revoke=False)
        self.assertTrue(ack["billing_ack"])
        self.assertEqual(engine.run_managed_task(**task).task.status, TaskStatus.SUCCEEDED)
        encounter._billing = replace(evidence, account="changed-fixture-account")
        with self.assertRaises(PolicyViolationError):
            engine.run_managed_task(**task)
        encounter._billing = evidence
        self.assertFalse(load_global_config(engine.paths).billing_acks)
        with self.assertRaises(PolicyViolationError):
            engine.run_managed_task(**task)
        engine.acknowledge_billing("local", confirm=True, revoke=False)
        saved = load_global_config(engine.paths).billing_acks["local"]
        set_billing_ack(engine.paths, "local", {**saved, "confirmed_at": (
            datetime.now(timezone.utc) - timedelta(hours=25)
        ).isoformat()})
        with self.assertRaises(PolicyViolationError):
            engine.run_managed_task(**task)
        engine.acknowledge_billing("local", confirm=True, revoke=False)
        engine.acknowledge_billing("local", confirm=False, revoke=True)
        with self.assertRaises(PolicyViolationError):
            engine.run_managed_task(**task)
        self.assertEqual(len(encounter.calls), 1)

    def test_external_trust_and_unbound_evidence_cannot_authorize_billing(self):
        """SIMULATION: an embedding caller opts into an external adapter with unverified billing."""
        class External(FakeAdapter):
            pass

        fixture = External("external")
        default = self.engine(FakeAdapter("safe"), register=False)
        engine = OksokoEngine(paths=default.paths, registry=AdapterRegistry([fixture], opt_in_approved=True))
        engine.init_project(self.repo, allowed_providers=["external"])
        with self.assertRaises(PolicyViolationError):
            engine.acknowledge_billing("external", confirm=True, revoke=False)
        with self.assertRaises(PolicyViolationError):
            engine.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="external")
        auto = engine.run_managed_task(project_path=self.repo, prompt="queue safely")
        self.assertEqual(auto.task.status, TaskStatus.BLOCKED)
        self.assertFalse(fixture.calls)

    def test_billing_discovery_and_process_launch_are_outside_sqlite_writes(self):
        """SIMULATION: live-style admission followed by a local fixture subprocess."""
        adapter = FakeAdapter("local")
        engine = self.engine(adapter)
        writer = threading.local()
        inside_writer = []
        transaction = engine.store.transaction
        discover = adapter.discover
        popen = subprocess.Popen

        @contextmanager
        def tracked_transaction(**kwargs):
            with transaction(**kwargs) as conn:
                writer.active = True
                try:
                    yield conn
                finally:
                    writer.active = False

        def outside_writer(operation):
            def checked(*args, **kwargs):
                if getattr(writer, "active", False):
                    inside_writer.append(operation.__name__)
                return operation(*args, **kwargs)
            return checked

        with (
            patch.object(engine.store, "transaction", side_effect=tracked_transaction),
            patch.object(adapter, "discover", side_effect=outside_writer(discover)) as discovery,
            patch("subprocess.Popen", side_effect=outside_writer(popen)) as children,
        ):
            result = engine.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="local")

        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        self.assertGreaterEqual(discovery.call_count, 2)
        children.assert_called()
        self.assertEqual(len(adapter.calls), 1)
        self.assertEqual(inside_writer, [])
