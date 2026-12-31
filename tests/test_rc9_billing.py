"""SIMULATION: provider status evidence through Oksoko's managed admission paths."""

import re
import subprocess
import threading
import unittest
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import test_rc5_stabilization as fixtures
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.billing import BillingEvidence, claude_billing, codex_billing, valid_ack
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

    def test_claude_subscription_preserves_hashed_account_identity(self):
        """SIMULATION: supported Claude subscription auth status shapes retain opaque identity for pinning."""
        sha256_hex = re.compile(r"[0-9a-f]{64}\Z")
        profile = ClaudeAdapter().default_profile()

        acct_only = claude_billing({"loggedIn": True, "authMethod": "claude.ai", "accountId": "acct-sub-1"})
        acct_with_null_user = claude_billing({
            "loggedIn": True, "authMethod": "claude.ai", "accountId": "acct-sub-1", "userId": None,
        })
        user_only = claude_billing({"loggedIn": True, "authMethod": "claude.ai", "userId": "user-sub-1"})
        both = claude_billing({
            "loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
            "apiKeySource": "none", "subscriptionType": "max",
            "accountId": "acct-sub-1", "userId": "user-sub-1",
        })
        other_acct = claude_billing({
            "loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
            "apiKeySource": "none", "subscriptionType": "max",
            "accountId": "acct-sub-2", "userId": "user-sub-1",
        })
        other_user = claude_billing({
            "loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
            "apiKeySource": "none", "subscriptionType": "max",
            "accountId": "acct-sub-1", "userId": "user-sub-2",
        })

        for label, evidence in (
            ("acct_only", acct_only),
            ("acct_with_null_user", acct_with_null_user),
            ("user_only", user_only),
            ("both", both),
            ("other_acct", other_acct),
            ("other_user", other_user),
        ):
            with self.subTest(shape=label):
                self.assertEqual(evidence.mode, "subscription")
                self.assertFalse(evidence.profile_only)
                self.assertFalse(evidence.transient)
                self.assertIsNotNone(evidence.account)
                self.assertIsNotNone(evidence.account_evidence)
                self.assertRegex(evidence.account, sha256_hex)
                self.assertRegex(evidence.account_evidence, sha256_hex)
                # Raw account/user identifiers must never be retained or exposed.
                rendered = repr(evidence)
                self.assertNotIn("acct-sub-1", rendered)
                self.assertNotIn("acct-sub-2", rendered)
                self.assertNotIn("user-sub-1", rendered)
                self.assertNotIn("user-sub-2", rendered)
                pin = evidence.verified_account_binding(profile)
                self.assertIsNotNone(pin)
                self.assertRegex(pin, sha256_hex)
                self.assertFalse(valid_ack(
                    evidence, profile,
                    {"binding": evidence.binding(profile), "confirmed_at": datetime.now(timezone.utc).isoformat()},
                ))

        self.assertEqual(acct_only.account, acct_with_null_user.account)
        self.assertEqual(
            acct_only.verified_account_binding(profile),
            acct_with_null_user.verified_account_binding(profile),
        )
        pins = {
            acct_only.verified_account_binding(profile),
            user_only.verified_account_binding(profile),
            both.verified_account_binding(profile),
            other_acct.verified_account_binding(profile),
            other_user.verified_account_binding(profile),
        }
        self.assertEqual(len(pins), 5)

        ctx_a = both.for_context("context-a")
        ctx_b = both.for_context("context-b")
        self.assertRegex(ctx_a.account_evidence, sha256_hex)
        self.assertNotEqual(ctx_a.verified_account_binding(profile), ctx_b.verified_account_binding(profile))

    def test_claude_identity_free_ambiguous_and_paid_statuses_fail_closed(self):
        """SIMULATION: identity-free, malformed/ambiguous, and paid statuses stay ineligible for pinning."""
        claude_profile = ClaudeAdapter().default_profile()
        codex_profile = CodexAdapter().default_profile()

        # Identity-free subscription statuses keep subscription billing authority but remain ineligible for pinning.
        for payload in (
            {"loggedIn": True, "authMethod": "claude.ai"},
            {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "email": "u@example.invalid"},
        ):
            with self.subTest(identity_free=payload):
                evidence = claude_billing(payload)
                self.assertEqual(evidence.mode, "subscription")
                self.assertIsNone(evidence.account)
                self.assertIsNone(evidence.account_evidence)
                self.assertIsNone(evidence.verified_account_binding(claude_profile))

        codex_sub = codex_billing("Logged in using ChatGPT", True)
        self.assertEqual(codex_sub.mode, "subscription")
        self.assertIsNone(codex_sub.account)
        self.assertIsNone(codex_sub.verified_account_binding(codex_profile))

        # Ambiguous or malformed accountId/userId must not be silently accepted, without changing billing authority.
        ambiguous_fields = (
            {"accountId": "acct-sub-1", "userId": ["u1", "u2"]},
            {"accountId": "acct-sub-1", "userId": ""},
            {"accountId": "acct-sub-1", "userId": "bad space"},
            {"accountId": "acct-sub-1", "userId": 12345},
            {"accountId": "unknown", "userId": "user-sub-1"},
            {"accountId": "default"},
            {"accountId": "none"},
            {"accountId": "null"},
            {"accountId": "ab"},
            {"userId": {"nested": "user-1"}},
        )
        for fields in ambiguous_fields:
            with self.subTest(subscription_ambiguous=fields):
                sub = claude_billing({"loggedIn": True, "authMethod": "claude.ai", **fields})
                self.assertEqual(sub.mode, "subscription")
                self.assertIsNone(sub.account)
                self.assertIsNone(sub.account_evidence)
                self.assertIsNone(sub.verified_account_binding(claude_profile))
            with self.subTest(unknown_ambiguous=fields):
                unk = claude_billing({"loggedIn": True, "authMethod": "other", **fields})
                self.assertEqual(unk.mode, "unknown")
                self.assertIsNone(unk.account)
                self.assertIsNone(unk.account_evidence)
                self.assertIsNone(unk.binding(claude_profile))
                self.assertIsNone(unk.verified_account_binding(claude_profile))

        # Paid indicators still override subscription markers and never produce an account pin.
        for payload in (
            {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "bedrock",
             "accountId": "acct-sub-1", "userId": "user-sub-1"},
            {"loggedIn": True, "authMethod": "claude.ai", "apiKeySource": "ANTHROPIC_API_KEY",
             "accountId": "acct-sub-1"},
        ):
            with self.subTest(paid=payload):
                paid = claude_billing(payload)
                self.assertEqual(paid.mode, "paid_api")
                self.assertIsNone(paid.account)
                self.assertIsNone(paid.account_evidence)
                self.assertIsNone(paid.verified_account_binding(claude_profile))

    def test_claude_subscription_identity_supports_first_task_pinning_and_cache(self):
        """SIMULATION: Claude subscription evidence with accountId/userId pins first-task launch and survives cache."""
        import time
        from oksoko.core import WorkerUnavailable
        from oksoko.models import Mode, PermissionScope
        from oksoko.onboarding import OnboardingService, Verification

        evidence = claude_billing({
            "loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
            "accountId": "acct-pin-1", "userId": "user-pin-1",
        })
        adapter = FakeAdapter("claude", billing=evidence)
        engine = self.engine(adapter)
        profile = engine.registry.get_profile("claude")
        discovered = engine.registry.billing_evidence("claude", adapter.discover())
        pin = discovered.verified_account_binding(profile)
        self.assertIsNotNone(pin)

        onboarding = OnboardingService(engine, None)
        onboarding._verified = {
            "claude": Verification(
                checked_at=time.monotonic(),
                profile_digest=onboarding._profile_digest(profile),
                reason=None,
                evidence=discovered,
                authenticated=True,
                installed=True,
            )
        }
        self.assertEqual(onboarding.verified_account_binding("claude"), pin)
        onboarding._save_verified_cache()
        reloaded = OnboardingService(engine, None)
        self.assertEqual(reloaded.verified_account_binding("claude"), pin)

        registration = engine.registration_binding("claude")
        result = engine.run_managed_task(
            project_path=self.repo,
            director_provider="claude",
            prompt="inspect fixture",
            mode=Mode.SOLO,
            permission_scope=PermissionScope.READ_ONLY,
            first_registration=registration,
            first_account_binding=pin,
            idempotency_key="claude-first-pin",
        )
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(len(adapter.calls), 1)

        # Switching accountId invalidates the pin and refuses launch.
        adapter._billing = claude_billing({
            "loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
            "accountId": "acct-pin-2", "userId": "user-pin-1",
        })
        with self.assertRaises(WorkerUnavailable):
            engine.run_managed_task(
                project_path=self.repo,
                director_provider="claude",
                prompt="inspect fixture",
                mode=Mode.SOLO,
                permission_scope=PermissionScope.READ_ONLY,
                first_registration=registration,
                first_account_binding=pin,
                idempotency_key="claude-first-pin-switched",
            )
        self.assertEqual(len(adapter.calls), 1)
