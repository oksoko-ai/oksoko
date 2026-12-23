"""Offline task, spool and cached quota evidence for campaign handover."""

import hashlib
import json
import os
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest import TestCase, skipUnless
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.attempt_spool import prepare_attempt_spool
from oksoko.campaign_evidence import observe_spools
from oksoko.config import edit_auth_profiles, set_adapter_enabled
from oksoko.models import AgentProfile, Availability, QuotaSnapshot, QuotaWindow, TaskStatus
from oksoko.store import FencingTokenError, StoreError
from test_v076_campaign import CampaignFixture


class CampaignQuotaTests(CampaignFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.registry = AdapterRegistry()
        for name in ("primary", "standby"):
            self.register_quota_profile(name)
        self.campaigns = self.restart()

    def restart(self, **kwargs):
        return super().restart(**{"registry": getattr(self, "registry", None), **kwargs})

    def register_quota_profile(self, name, **options):
        profile = AgentProfile(**{"profile_id": name, "agent": "fake", "provider": "fake", "auth_profile": name,
                                  "quota_pool": f"pool:{name}", **options})
        self.registry.register(FakeAdapter(name), profile=profile, opt_in_approved=True)

    def quota_offer(self):
        self.charter["authority"]["allow_quota_takeover"] = True
        self.create()
        return {**self.claim, **self.target, "mode": "quota", "offer": self.nominate(mode="quota")}

    def snapshot(self, profile, percent, **overrides):
        return QuotaSnapshot(**{
            "provider": profile, "availability": Availability.AVAILABLE, "observed_at": self.now.isoformat(),
            "confidence": "high", "account_scope": f"acct:{profile}", "auth_profile": profile,
            "quota_pool": f"pool:{profile}", "windows": (QuotaWindow("window", remaining_pct=percent),),
            **overrides,
        })

    def test_quota_opt_in_and_each_project_policy_are_required(self):
        self.create()
        with self.assertRaisesRegex(StoreError, "charter approval"):
            self.nominate(mode="quota")
        self.charter["authority"]["allow_quota_takeover"] = True
        self.create(campaign_id="eligible")
        target = {**self.target, "mode": "quota"}
        offer = self.campaigns.nominate("eligible", **self.claim, **target, reason="Use cached quota", confirm=True,
                                        successor_proof_digest=self.successor_digest)
        kwargs = {**self.claim, **target, "offer": offer["sequence"]}
        self.store.save_quota_snapshot(self.snapshot("primary", 2))
        self.store.save_quota_snapshot(self.snapshot("standby", 60))
        second = self.projects[1]
        self.store.register_project(Path(second.canonical_path), allowed_providers=["primary", "standby"],
                                    auto_failover=False)
        with self.assertRaisesRegex(StoreError, "disabled quota failover"):
            self.campaigns.check_takeover("eligible", **kwargs)
        self.store.register_project(Path(second.canonical_path), allowed_providers=["primary", "standby"],
                                    quota_reserves={"standby": 55})
        with self.assertRaisesRegex(StoreError, "below a campaign project's quota threshold"):
            self.campaigns.check_takeover("eligible", **kwargs)
        self.store.save_quota_snapshot(self.snapshot("standby", 90))
        decision = self.campaigns.check_takeover("eligible", **kwargs)
        self.assertEqual({p["target_usable_pct"] for p in decision["quota"]["projects"]}, {35.0, 90.0})
        self.assertEqual(self.campaigns.show("eligible")["fence"], 1)
        with self.assertRaisesRegex(FencingTokenError, "does not match the handover offer"):
            self.restart(holder_proof=b"c" * 32).takeover("eligible", **kwargs, reason="Ready", confirm=True)
        self.assertEqual(self.campaigns.show("eligible")["offer_sequence"], offer["sequence"])
        receipt = self.restart(holder_proof=self.successor_proof).takeover(
            "eligible", **kwargs, reason="Capacity confirmed", confirm=True,
        )
        self.assertEqual((receipt["fence"], receipt["profile"]), (2, "standby"))
        saved = self.restart().show("eligible")["journal"][-1]["payload"]
        self.assertEqual(saved["quota"], decision["quota"])
        self.assertNotIn("acct:", json.dumps(saved))

    def test_uncertain_shared_and_changed_quota_remain_fenced(self):
        self.charter["authority"]["allow_quota_takeover"] = True
        self.create()
        target = {**self.target, "mode": "quota"}
        claims = {**self.claim, **target, "offer": self.nominate(mode="quota")}
        self.store.save_quota_snapshot(self.snapshot("primary", 2))
        good = self.snapshot("standby", 80)
        for snapshot, reason in (
            (replace(good, account_scope="default"), "account-bound"),
            (replace(good, account_scope="acct:primary"), "shares the source"),
            (replace(good, quota_pool="pool:primary"), "current profile registration"),
            (replace(good, auth_profile="previous-auth"), "current profile registration"),
            (replace(good, observed_at=(self.now - timedelta(minutes=6)).isoformat()), "fresh"),
            (replace(good, observed_at=(self.now + timedelta(seconds=2)).isoformat()), "fresh"),
            (replace(good, provider_denied=True), "positive quota evidence"),
            (replace(good, windows=()), "positive quota evidence"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(StoreError, reason):
                self.store.save_quota_snapshot(snapshot)
                self.campaigns.check_takeover("release", **claims)
        self.store.save_quota_snapshot(good)

        def restore_source(path, evidence):
            self.store.save_quota_snapshot(self.snapshot("primary", 90))
            return observe_spools(path, evidence)

        with patch("oksoko.campaign.observe_spools", side_effect=restore_source):
            with self.assertRaisesRegex(StoreError, "no qualifying quota pressure"):
                self.restart(holder_proof=self.successor_proof).takeover(
                    "release", **claims, reason="Capacity checked", confirm=True,
                )
        self.assertEqual(self.campaigns.show("release")["fence"], 1)

    def test_disabled_or_removed_target_and_changed_registration_fail_at_commit(self):
        claim = self.quota_offer()
        self.store.save_quota_snapshot(self.snapshot("primary", 2))
        self.store.save_quota_snapshot(self.snapshot("standby", 80))
        successor = self.restart(holder_proof=self.successor_proof, paths=self.paths)
        set_adapter_enabled(self.paths, "standby", False)
        with self.assertRaisesRegex(StoreError, "registered and enabled"):
            successor.check_takeover("release", **claim)
        set_adapter_enabled(self.paths, "standby", True)
        self.assertTrue(successor.check_takeover("release", **claim)["eligible"])
        before = self.campaigns.show("release")

        for change, error in (
            (lambda: set_adapter_enabled(self.paths, "standby", False), "registered and enabled"),
            (lambda: self.registry.unregister("standby"), "registered and enabled"),
            (lambda: self.register_quota_profile("standby", model="new-model"), "current profile registration"),
        ):
            def inspect(_path, evidence):
                change()
                return evidence

            with self.subTest(error=error), patch("oksoko.campaign.observe_spools", side_effect=inspect):
                with self.assertRaisesRegex(StoreError, error):
                    successor.takeover("release", **claim, reason="Capacity checked", confirm=True)
            self.assertEqual(self.campaigns.show("release"), before)
            self.register_quota_profile("standby")
            set_adapter_enabled(self.paths, "standby", True)
        self.assertEqual(successor.takeover("release", **claim, reason="Capacity checked", confirm=True)["fence"], 2)

    def test_canonical_pool_alias_blocks_moves_and_constrains_both_decisions(self):
        claim = self.quota_offer()
        path = Path(self.projects[0].canonical_path)
        self.store.register_project(path, allowed_providers=["primary", "standby"], quota_reserves={"primary": 4})
        self.store.save_quota_snapshot(self.snapshot("primary", 8))
        self.store.save_quota_snapshot(self.snapshot("standby", 80))
        self.assertTrue(self.campaigns.check_takeover("release", **claim)["eligible"])
        self.register_quota_profile("bridge", quota_pool="pool:standby")
        self.store.save_quota_snapshot(self.snapshot("bridge", 8, account_scope="acct:primary", quota_pool="pool:standby"))
        with self.assertRaisesRegex(StoreError, "shares the source account or quota pool"):
            self.campaigns.check_takeover("release", **claim)

        self.register_quota_profile("bridge")
        self.store.save_quota_snapshot(self.snapshot("primary", 75))
        self.store.save_quota_snapshot(self.snapshot("bridge", 8, account_scope="acct:primary"))
        decision = self.campaigns.check_takeover("release", **claim)
        self.assertEqual({p["source_usable_pct"] for p in decision["quota"]["projects"]}, {4.0, 8.0})
        self.assertEqual({p["target_usable_pct"] for p in decision["quota"]["projects"]}, {80.0})

    def test_named_claude_requires_verified_account_and_honors_active_absolute_reset(self):
        source, target = "claude-source", "claude-target"
        self.paths.ensure_all()
        with edit_auth_profiles(self.paths) as profiles:
            for name in (source, target):
                root = self.root / name
                root.mkdir(mode=0o700)
                root.chmod(0o700)
                profiles[name] = {"provider": "claude", "config_root": str(root)}
        # Anchor the fixture to the actual registration time. All subsequent
        # observation ages and reset times are advanced by the fake clock.
        stamp = self.paths.config_file.stat()
        self.now = self.now.fromtimestamp(max(stamp.st_mtime, stamp.st_ctime), self.now.tzinfo) + timedelta(seconds=1)
        self.campaigns = self.restart(paths=self.paths, registry=None)
        self.target["profile"] = target
        self.charter["authority"] = {"coordinators": [source, target], "allow_quota_takeover": True}
        for project in self.projects[:2]:
            self.store.register_project(Path(project.canonical_path), allowed_providers=[source, target])
        self.campaigns.create("release", self.charter, owner=self.claim["owner"], profile=source, lease_seconds=200)
        claim = {**self.claim, **self.target, "mode": "quota", "offer": self.nominate(mode="quota")}
        start = self.now
        reset = (start + timedelta(seconds=100)).isoformat()
        longer = (start + timedelta(seconds=200)).isoformat()

        def statusline(name, account, percent, **kwargs):
            return self.snapshot(name, percent, account_scope=account, quota_pool=f"claude:{name}",
                                 source="claude_statusline", observed_at=start.isoformat(), fresh_until=longer,
                                 windows=(QuotaWindow("short", percent, reset_at=reset),
                                          QuotaWindow("long", 80, reset_at=longer)), **kwargs)

        with (
            patch("oksoko.campaign_quota.default_registry", side_effect=lambda **_: AdapterRegistry()),
            patch("oksoko.adapters.claude.ClaudeAdapter.probe_quota_for", side_effect=AssertionError("live probe")),
        ):
            self.store.save_quota_snapshot(statusline(source, source, 2))
            self.store.save_quota_snapshot(statusline(target, target, 80))
            with self.assertRaisesRegex(StoreError, "account-bound"):
                self.campaigns.check_takeover("release", **claim)
            account = "claude:org:" + "a" * 64
            self.store.save_quota_snapshot(statusline(source, account, 0, retry_after_seconds=100))
            with self.assertRaisesRegex(StoreError, "account-bound"):
                self.campaigns.check_takeover("release", **claim)
            self.store.save_quota_snapshot(statusline(target, account, 80))
            with self.assertRaisesRegex(StoreError, "shares the source"):
                self.campaigns.check_takeover("release", **claim)
            verified_target = statusline(target, "claude:org:" + "b" * 64, 80)
            self.store.save_quota_snapshot(replace(verified_target, observed_at=(start - timedelta(seconds=2)).isoformat()))
            with self.assertRaisesRegex(StoreError, "current profile registration"):
                self.campaigns.check_takeover("release", **claim)
            self.store.save_quota_snapshot(verified_target)
            self.now = start + timedelta(seconds=51)
            self.assertTrue(self.campaigns.check_takeover("release", **claim)["eligible"])
            self.now = start + timedelta(seconds=100)
            with self.assertRaisesRegex(StoreError, "no qualifying quota pressure"):
                self.campaigns.check_takeover("release", **claim)


@skipUnless(os.name == "posix", "POSIX private spool fixtures")
class CampaignSpoolTests(CampaignFixture, TestCase):
    def running_attempt(self, *, bind=True, receipt_changes=None):
        project = self.projects[0]
        task, session = self.task(project)
        self.store.transition_task(task.task_id, TaskStatus.RUNNING, expected_session_id=session.session_id,
                                   expected_fencing_token=session.fencing_token)
        pgid = 2_000_000_001
        attempt_id = self.store.record_attempt_start(task.task_id, session.session_id, "primary", 1, pgid)
        with self.store.transaction() as tx:
            tx.execute("UPDATE attempts SET launch_authorized = 1, process_start_id = ? WHERE attempt_id = ?",
                       ("fixture:100", attempt_id))
        spool = prepare_attempt_spool(self.paths.db_file.parent, attempt_id, task.task_id, session.fencing_token)
        stdout = b"fixture output kept in the original attempt spool"
        payload = {
            "attempt_id": attempt_id, "task_id": task.task_id, "fencing_token": session.fencing_token,
            "process_start_id": "fixture:100", "pgid": pgid, "returncode": 0,
            "stdout_sha256": hashlib.sha256(stdout).hexdigest(), "stderr_sha256": hashlib.sha256(b"").hexdigest(),
            **(receipt_changes or {}),
        }
        encoded = json.dumps(payload).encode("utf-8")
        for name, content in (("stdout.log", stdout), ("stderr.log", b""), ("exit.json", encoded)):
            path = spool.spool_dir / name
            path.write_bytes(content)
            path.chmod(0o600)
        if bind:
            self.campaigns.checkpoint("release", **self.claim, kind="worker", summary="Existing attempt",
                                      project_id=project.project_id, task_id=task.task_id)
        return task, session, attempt_id, hashlib.sha256(encoded).hexdigest()

    def test_recovery_reconciles_verified_spool_without_promoting_or_rebinding_task(self):
        self.create(lease_seconds=10)
        task, session, attempt, digest = self.running_attempt()
        other, _ = self.task(self.projects[1])
        before = (self.store.get_task(task.task_id), self.store.list_attempts(task.task_id),
                  self.store.get_lease(task.project_id), self.store.get_session(session.session_id))
        self.now += timedelta(seconds=11)
        updated = self.restart(holder_proof=self.successor_proof).takeover(
            "release", **self.claim, **{**self.target, "mode": "recovery"}, reason="Recover after shutdown", confirm=True,
        )
        self.assertEqual(updated["fence"], 2)
        rows = self.restart().show("release")["journal"]
        reconciliation, takeover = rows[-2:]
        self.assertEqual(takeover["payload"]["reconciliation_sequence"], reconciliation["sequence"])
        observed, = reconciliation["payload"]["tasks"]
        self.assertEqual(observed["task_id"], task.task_id)
        self.assertEqual(observed["status"], "running")
        self.assertFalse(observed["verified_completion"])
        evidence, = observed["attempts"]
        self.assertEqual(evidence["attempt_id"], attempt)
        self.assertEqual(evidence["launch_acknowledged"], 0)
        self.assertEqual(evidence["spool"], {"status": "verified", "receipt_sha256": digest, "returncode": 0})
        self.assertNotIn("fixture output", json.dumps(rows))
        self.assertEqual(before, (self.store.get_task(task.task_id), self.store.list_attempts(task.task_id),
                                  self.store.get_lease(task.project_id), self.store.get_session(session.session_id)))
        self.assertEqual(self.store.list_attempts(other.task_id), [])

    def test_mismatched_spool_is_a_diagnostic_and_task_race_discards_observation(self):
        self.create()
        task, _, _, _ = self.running_attempt(receipt_changes={"task_id": "other-task"})
        result = self.campaigns.reconcile("release", **self.claim)
        observed, = result["payload"]["tasks"]
        attempt, = observed["attempts"]
        self.assertEqual(attempt["spool"], {"status": "invalid", "reason": "task_id_mismatch"})
        before = self.campaigns.show("release")

        def change_task(path, evidence):
            self.store.request_task_cancel(task.task_id, project_id=task.project_id)
            return observe_spools(path, evidence)

        with patch("oksoko.campaign.observe_spools", side_effect=change_task):
            with self.assertRaisesRegex(StoreError, "task evidence changed"):
                self.restart().reconcile("release", **self.claim)
        self.assertEqual(self.campaigns.show("release"), before)
        self.assertTrue(self.store.get_task(task.task_id).cancel_requested)
