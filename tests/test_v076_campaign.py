"""Offline campaign ownership, charter and CLI tests."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase, skipUnless
from unittest.mock import patch

from oksoko.campaign import CampaignStore
from oksoko.cli import main
from oksoko.config import OksokoPaths
from oksoko.models import Mode, PermissionScope, Role
from oksoko.store import FencingTokenError, ProjectIdentityError, StateStore, StoreError


class CampaignFixture:
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.paths = OksokoPaths(self.root / "config", self.root / "data", self.root / "state")
        for directory_path in (self.paths.config_dir, self.paths.data_dir, self.paths.state_dir):
            directory_path.mkdir(mode=0o700)
        self.store = StateStore(self.paths.db_file)
        self.now = datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)
        self.owner_proof = b"a" * 32
        self.successor_proof = b"b" * 32
        self.successor_digest = hashlib.sha256(self.successor_proof).hexdigest()
        self.campaigns = self.restart()
        self.projects = []
        for name in ("app", "docs", "other"):
            path = self.root / name
            path.mkdir(mode=0o700)
            self.projects.append(self.store.register_project(path, allowed_providers=["primary", "standby"]))
        self.charter = {
            "goal": "Publish compatible changes",
            "scope": "Coordinate the application and documentation",
            "acceptance": ["Offline tests pass", "Review the candidate"],
            "authority": {"coordinators": ["primary", "standby"]},
            "projects": [{"project_id": project.project_id, "base_sha": sha * 40, "branch": "development/v0.7.6"}
                         for project, sha in zip(self.projects[:2], "ab")],
        }
        self.claim = {"owner": "director-a", "fence": 1}
        self.target = {"target": "director-b", "profile": "standby", "mode": "manual"}

    def restart(self, **kwargs):
        return CampaignStore(StateStore(self.paths.db_file, create=False), clock=lambda: self.now,
                             **{"holder_proof": self.owner_proof, **kwargs})

    def create(self, *, campaign_id="release", lease_seconds=90):
        return self.campaigns.create(campaign_id, self.charter, owner="director-a", profile="primary",
                                     lease_seconds=lease_seconds)

    def nominate(self, **kwargs):
        options = {**self.target, "successor_proof_digest": self.successor_digest, **kwargs}
        return self.campaigns.nominate("release", **self.claim, **options,
                                       reason="Continue after checkpoint", confirm=True)["sequence"]

    def task(self, project, scope=PermissionScope.READ_ONLY):
        session = self.store.create_director_session(project.project_id, "primary", Mode.SOLO, permission_scope=scope)
        task, _ = self.store.create_task(
            project_id=project.project_id, session_id=session.session_id, director_provider="primary",
            assigned_provider="primary", role=Role.DIRECTOR, mode=Mode.SOLO, description="Existing task",
            permission_scope=scope, working_dir=project.canonical_path,
        )
        return task, session


class CampaignTests(CampaignFixture, TestCase):
    def test_charter_versions_are_immutable_and_revision_fences_out_old_claim(self):
        self.charter["goal"] += " api_key=fixture-example-value"
        self.create()
        offer = self.nominate()
        stored = self.restart().show("release")
        self.assertNotIn("fixture-example-value", json.dumps(stored))
        revised = deepcopy(self.charter)
        revised["acceptance"].append("Record the independent audit")
        claim = self.restart().revise("release", revised, **self.claim, confirm=True)
        self.assertEqual((claim["charter_version"], claim["fence"], claim["offer_sequence"]), (2, 2, None))
        charters = self.restart().show("release")["charters"]
        self.assertEqual(charters[0], stored["charters"][0])
        self.assertNotEqual(charters[0]["sha256"], charters[1]["sha256"])
        with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable"), self.store.transaction() as tx:
            tx.execute("UPDATE campaign_charters SET charter_json = '{}' WHERE version = 1")
        with self.assertRaises(FencingTokenError):
            self.campaigns.check_takeover("release", **self.claim, **self.target, offer=offer)
        with self.assertRaisesRegex(StoreError, "expand authority"):
            revised["authority"]["max_scope"] = "workspace_write"
            self.restart().revise("release", revised, owner="director-a", fence=2, confirm=True)

    def test_invalid_charter_and_changed_project_pins_are_rejected(self):
        for key, value, error in (
            ("base_sha", "abbrev", "full Git commit SHA"),
            ("branch", "refs/heads/main", "Invalid Git branch"),
            ("branch", "bad/../branch", "Invalid Git branch"),
        ):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, error):
                charter = deepcopy(self.charter)
                charter["projects"][0][key] = value
                self.campaigns.create("release", charter, owner="director-a", profile="primary")
        self.create()
        revised = deepcopy(self.charter)
        revised["projects"][0]["base_sha"] = "e" * 40
        with self.assertRaisesRegex(StoreError, "cannot change project pins"):
            self.campaigns.revise("release", revised, **self.claim, confirm=True)
        self.assertEqual(self.campaigns.show("release")["charter_version"], 1)

    def test_registry_pin_and_task_scope_refuse_cross_project_evidence(self):
        unknown = deepcopy(self.charter)
        unknown["projects"][1]["project_id"] = "unknown-project"
        with self.assertRaises(ProjectIdentityError):
            self.campaigns.create("release", unknown, owner="director-a", profile="primary")
        self.create()
        third = self.projects[2]
        other_task, _ = self.task(third)
        write_task, _ = self.task(self.projects[0], scope=PermissionScope.WORKSPACE_WRITE)
        first = self.projects[0].project_id
        for project_id, task_id, match in (
            (third.project_id, other_task.task_id, "outside the campaign"),
            (first, other_task.task_id, "does not belong"),
            (first, write_task.task_id, "exceeds campaign authority"),
        ):
            with self.subTest(project_id=project_id, match=match), self.assertRaisesRegex(StoreError, match):
                self.campaigns.checkpoint("release", **self.claim, kind="worker", summary="Existing task",
                                          project_id=project_id, task_id=task_id)
        with self.assertRaisesRegex(StoreError, "Selected project"):
            self.restart(context_project_id=third.project_id).show("release")
        changed = Path(self.projects[1].canonical_path)
        changed.rename(changed.with_name("moved"))
        changed.mkdir(mode=0o700)
        with self.assertRaises(ProjectIdentityError):
            self.campaigns.renew("release", **self.claim)
        self.assertEqual(self.campaigns.show("release")["tracked_tasks"], [])

    def test_candidate_and_checkpoints_survive_restart_with_project_bound_references(self):
        self.create()
        first, second = (project.project_id for project in self.projects[:2])
        decision = self.campaigns.checkpoint("release", **self.claim, kind="decision", summary="Scope approved")
        test = self.campaigns.checkpoint("release", **self.claim, kind="test", summary="Tests passed", project_id=first)
        audit = self.campaigns.checkpoint("release", **self.claim, kind="audit", summary="Audit recorded")
        other = self.campaigns.checkpoint("release", **self.claim, kind="audit", summary="Other audit", project_id=second)
        self.create(campaign_id="another")
        foreign = self.campaigns.checkpoint("another", **self.claim, kind="test", summary="Other campaign test")
        for invalid in (decision["sequence"], other["sequence"], foreign["sequence"]):
            with self.assertRaisesRegex(StoreError, "Candidate evidence"):
                self.campaigns.checkpoint("release", **self.claim, kind="candidate", summary="Proposed revision",
                                          project_id=first, candidate_sha="c" * 40, evidence_sequences=(invalid,))
        candidate = self.restart().checkpoint("release", **self.claim, kind="candidate", summary="Proposed revision",
                                              project_id=first, candidate_sha="c" * 40,
                                              evidence_sequences=(test["sequence"], audit["sequence"]))
        stored, = self.restart().show("release", after=other["sequence"], limit=1)["journal"]
        self.assertEqual(stored, candidate)
        self.assertEqual(stored["payload"]["base_sha"], "a" * 40)
        self.assertEqual(stored["payload"]["branch"], "development/v0.7.6")

    def test_manual_target_offer_and_confirmation_are_checked_again_after_restart(self):
        self.create()
        old_offer = self.nominate()
        self.campaigns.withdraw("release", **self.claim, offer=old_offer)
        offer = self.nominate()
        restarted = self.restart(holder_proof=self.successor_proof)
        with self.assertRaisesRegex(FencingTokenError, "missing or stale"):
            restarted.check_takeover("release", **self.claim, **self.target, offer=old_offer)
        with self.assertRaisesRegex(FencingTokenError, "another target"):
            restarted.check_takeover("release", **self.claim, **{**self.target, "target": "other"}, offer=offer)
        with self.assertRaisesRegex(StoreError, "explicit confirmation"):
            restarted.takeover("release", **self.claim, **self.target, offer=offer, reason="Ready")
        self.assertTrue(restarted.check_takeover("release", **self.claim, **self.target, offer=offer)["eligible"])
        before = self.campaigns.show("release")
        self.assertNotIn(self.successor_digest, json.dumps(before))
        for label, proof in (("current holder", self.owner_proof), ("unrelated", b"c" * 32),
                             ("digest", bytes.fromhex(self.successor_digest))):
            with self.subTest(proof_kind=label), self.assertRaisesRegex(FencingTokenError, "does not match the handover offer"):
                self.restart(holder_proof=proof).takeover(
                    "release", **self.claim, **self.target, offer=offer, reason="Ready", confirm=True,
                )
        self.assertEqual(self.campaigns.show("release"), before)
        result = restarted.takeover("release", **self.claim, **self.target, offer=offer, reason="Ready", confirm=True)
        self.assertEqual((result["owner"], result["fence"], result["offer_sequence"]), ("director-b", 2, None))
        with self.assertRaises(FencingTokenError):
            self.campaigns.renew("release", **self.claim)
        with self.assertRaises(FencingTokenError):
            self.campaigns.renew("release", owner="competing-director", fence=2)
        with self.assertRaisesRegex(FencingTokenError, "holder proof"):
            self.campaigns.renew("release", owner="director-b", fence=2)
        self.assertEqual(restarted.renew("release", owner="director-b", fence=2)["fence"], 2)
        successor_claim = {"owner": "director-b", "fence": 2}
        return_target = {"target": "director-a", "profile": "primary", "mode": "manual"}
        with self.assertRaisesRegex(FencingTokenError, "new holder proof"):
            restarted.nominate("release", **successor_claim, **return_target, reason="Return", confirm=True,
                               successor_proof_digest=hashlib.sha256(self.owner_proof).hexdigest())

    def test_public_claim_cannot_authorize_owner_writes_from_an_independent_store(self):
        self.create()
        offer = self.nominate()
        duplicate = self.restart(holder_proof=None)
        state = duplicate.show("release")
        public_claim = {key: state[key] for key in ("owner", "fence")}
        self.assertEqual(public_claim, self.claim)
        for write, options in (
            (duplicate.renew, {}),
            (duplicate.checkpoint, {"kind": "decision", "summary": "Unproved write"}),
            (duplicate.nominate, {**self.target, "reason": "Unproved nomination", "confirm": True,
                                  "successor_proof_digest": self.successor_digest}),
            (duplicate.withdraw, {"offer": offer}),
            (duplicate.reconcile, {}),
            (duplicate.revise, {"charter": self.charter, "confirm": True}),
        ):
            with self.subTest(write=write.__name__), self.assertRaisesRegex(FencingTokenError, "holder proof"):
                write("release", **public_claim, **options)
        self.assertEqual(duplicate.show("release"), state)
        self.restart().renew("release", **public_claim)

    def test_takeover_rechecks_project_allowlist_and_rolls_back_if_journal_fails(self):
        self.create()
        offer = self.nominate()
        restarted = self.restart(holder_proof=self.successor_proof)
        args = {**self.claim, **self.target, "offer": offer, "reason": "Ready", "confirm": True}
        first = self.projects[0]
        self.store.register_project(Path(first.canonical_path), allowed_providers=["primary"])
        with self.assertRaisesRegex(StoreError, "outside campaign or project authority"):
            restarted.takeover("release", **args)
        self.store.register_project(Path(first.canonical_path), allowed_providers=["primary", "standby"])
        original = restarted._entry

        def fail_after_reconciliation(conn, row, now, kind, payload):
            if kind == "takeover":
                raise RuntimeError("simulated crash before committing")
            return original(conn, row, now, kind, payload)

        previous = self.campaigns.show("release")
        with patch.object(restarted, "_entry", side_effect=fail_after_reconciliation):
            with self.assertRaisesRegex(RuntimeError, "simulated crash"):
                restarted.takeover("release", **args)
        self.assertEqual(self.restart().show("release"), previous)
        self.campaigns.renew("release", **self.claim)
        self.assertEqual(restarted.takeover("release", **args)["fence"], 2)

    def test_manual_and_quota_offers_expire_and_recovery_clears_the_offer(self):
        self.charter["authority"]["allow_quota_takeover"] = True
        successor = self.restart(holder_proof=self.successor_proof)
        operator = self.restart(holder_proof=b"r" * 32)
        for mode in ("manual", "quota"):
            with self.subTest(mode=mode):
                self.create(campaign_id=mode, lease_seconds=10)
                target = {**self.target, "mode": mode}
                offer = self.campaigns.nominate(mode, **self.claim, **target, reason="Ready", confirm=True,
                                                successor_proof_digest=self.successor_digest)["sequence"]
                self.now += timedelta(seconds=10)
                with self.assertRaisesRegex(FencingTokenError, "expired"):
                    successor.check_takeover(mode, **self.claim, **target, offer=offer)
                with self.assertRaisesRegex(FencingTokenError, "expired"):
                    successor.takeover(mode, **self.claim, **target, offer=offer, reason="Ready", confirm=True)
                recovered = operator.takeover(mode, **self.claim, **{**target, "mode": "recovery"},
                                              reason="Expired lease", confirm=True)
                self.assertIsNone(recovered["offer_sequence"])

    def test_manual_offer_must_still_be_live_at_commit(self):
        self.create(lease_seconds=10)
        offer = self.nominate()
        before = self.campaigns.show("release")

        def inspect(_path, evidence):
            self.now += timedelta(seconds=10)
            return evidence

        with patch("oksoko.campaign.observe_spools", side_effect=inspect):
            with self.assertRaisesRegex(FencingTokenError, "expired"):
                self.restart(holder_proof=self.successor_proof).takeover(
                    "release", **self.claim, **self.target, offer=offer, reason="Ready", confirm=True,
                )
        self.assertEqual(self.campaigns.show("release"), before)

    def test_expired_claim_is_fenced_and_only_one_competing_recovery_wins(self):
        self.create(lease_seconds=15)
        recovery = {**self.target, "mode": "recovery"}
        with self.assertRaisesRegex(FencingTokenError, "still live"):
            self.restart().check_takeover("release", **self.claim, **recovery)
        self.now += timedelta(seconds=8)
        self.campaigns.renew("release", **self.claim)
        self.now += timedelta(seconds=15)
        with self.assertRaisesRegex(FencingTokenError, "expired"):
            self.campaigns.checkpoint("release", **self.claim, kind="decision", summary="Too late")

        barrier = Barrier(2, timeout=10)
        stores = [self.restart(holder_proof=bytes([index]) * 32) for index in (1, 2)]

        def inspect_together(_path, evidence):
            barrier.wait()
            return evidence

        def recover(index):
            try:
                return stores[index].takeover("release", **self.claim, **{**recovery, "target": f"recovery-{index}"},
                                              reason="Expired coordinator lease", confirm=True)
            except FencingTokenError:
                return None

        with patch("oksoko.campaign.observe_spools", side_effect=inspect_together), ThreadPoolExecutor(2) as pool:
            winner, = [result for result in pool.map(recover, range(2)) if result is not None]
        state = self.restart().show("release")
        self.assertEqual((state["owner"], state["fence"]), (winner["owner"], 2))
        self.assertEqual([entry["kind"] for entry in state["journal"]], ["created", "reconciliation", "takeover"])

    def test_existing_schema_seven_acquires_campaign_tables_only_on_write_open(self):
        with self.store.transaction() as tx:
            for table in ("campaign_offer_bindings", "campaign_journal", "campaign_tasks", "campaign_projects",
                          "campaign_charters", "campaign_holders", "campaigns"):
                tx.execute(f"DROP TABLE {table}")
        reader = StateStore.live_read(self.paths.db_file)
        with self.assertRaisesRegex(StoreError, "Campaign not found"):
            CampaignStore(reader).show("release")
        with reader.read_transaction() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_schema WHERE name = 'campaigns'").fetchone())
        self.campaigns = self.restart()
        self.create()
        self.assertEqual(CampaignStore(reader).show("release")["fence"], 1)

    def test_legacy_unbound_offer_remains_readable_and_requires_renomination(self):
        self.create()
        offer = self.nominate()
        with self.store.transaction() as tx:
            tx.execute("DROP TABLE campaign_offer_bindings")
        reader = CampaignStore(StateStore.live_read(self.paths.db_file), clock=lambda: self.now)
        self.assertEqual(reader.show("release")["offer_sequence"], offer)
        with self.assertRaisesRegex(FencingTokenError, "no successor proof binding"):
            reader.check_takeover("release", **self.claim, **self.target, offer=offer)
        successor = self.restart(holder_proof=self.successor_proof)
        with self.assertRaisesRegex(FencingTokenError, "no successor proof binding"):
            successor.takeover("release", **self.claim, **self.target, offer=offer, reason="Ready", confirm=True)
        offer = self.nominate()
        self.assertEqual(successor.takeover("release", **self.claim, **self.target, offer=offer,
                                            reason="Ready", confirm=True)["fence"], 2)

    def test_legacy_campaign_is_readable_and_requires_expiry_before_new_holder(self):
        self.create(lease_seconds=10)
        offer = self.nominate()
        with self.store.transaction() as tx:
            tx.execute("DROP TABLE campaign_holders")
        reader = CampaignStore(StateStore.live_read(self.paths.db_file), clock=lambda: self.now)
        self.assertEqual(reader.show("release")["offer_sequence"], offer)
        with self.assertRaisesRegex(FencingTokenError, "protected coordinator claim"):
            reader.check_takeover("release", **self.claim, **self.target, offer=offer)
        successor = self.restart(holder_proof=self.successor_proof)
        with self.assertRaisesRegex(FencingTokenError, "holder proof"):
            successor.renew("release", **self.claim)
        self.now += timedelta(seconds=10)
        recovered = successor.takeover("release", **self.claim, **{**self.target, "mode": "recovery"},
                                       reason="Legacy lease expired", confirm=True)
        self.assertIsNone(recovered["offer_sequence"])
        self.assertEqual(successor.renew("release", owner="director-b", fence=2)["fence"], 2)

    @skipUnless(os.name == "posix", "POSIX holder file permissions")
    def test_cli_routes_campaign_without_engine_dispatch_and_blocks_managed_workers(self):
        self.enterContext(patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "", "OKSOKO_MANAGED": ""}))
        charter_file = self.root / "charter.json"
        charter_file.write_text(json.dumps(self.charter), encoding="utf-8")
        holder = self.root / "director-a"
        successor = self.root / "director-b"
        issued_proof = b"q" * 32
        successor_proof = b"s" * 32

        def run(*argv):
            stdout, stderr = io.StringIO(), io.StringIO()
            with (
                patch("oksoko.cli.resolve_paths", return_value=self.paths),
                patch("oksoko.cli.OksokoEngine", side_effect=AssertionError("campaign launched the execution engine")),
                patch("oksoko.campaign_cli.secrets.token_bytes",
                      return_value=successor_proof if argv[:2] == ("campaign", "prepare-holder") else issued_proof),
                redirect_stdout(stdout), redirect_stderr(stderr),
            ):
                status = main([*argv, "--json"])
            output, errors = stdout.getvalue(), stderr.getvalue()
            for proof in (issued_proof, successor_proof):
                self.assertNotIn(proof.decode(), output + errors)
                self.assertNotIn(proof.hex(), output + errors)
            if argv[:2] != ("campaign", "prepare-holder"):
                self.assertNotIn("proof_digest", output + errors)
                self.assertNotIn(hashlib.sha256(successor_proof).hexdigest(), output + errors)
            return status, json.loads(output), errors

        code, created, errors = run("campaign", "create", "release", "--charter", str(charter_file),
                                    "--owner", "director-a", "--profile", "primary", "--holder-file", str(holder))
        self.assertEqual((code, created["fence"], errors), (0, 1, ""))
        self.assertEqual(holder.read_bytes(), issued_proof)
        self.assertEqual(holder.stat().st_mode & 0o777, 0o600)
        renew = ("campaign", "renew", "release", "--owner", "director-a", "--fence", "1", "--holder-file")
        self.assertEqual(run(*renew, str(holder))[0], 0)
        link = holder.with_name("linked-holder")
        link.symlink_to(holder)
        self.assertEqual(run(*renew, str(link))[0], 1)
        holder.chmod(0o644)
        self.assertEqual(run(*renew, str(holder))[0], 1)
        holder.chmod(0o600)
        code, shown, _ = run("campaign", "show", "release")
        self.assertEqual((code, shown["owner"]), (0, "director-a"))
        offer = ("release", "--owner", "director-a", "--fence", "1", "--target", "director-b", "--profile",
                 "standby", "--mode", "manual")
        prepare = ("campaign", "prepare-holder", "--holder-file", str(successor))
        code, prepared, _ = run(*prepare)
        self.assertEqual(code, 0)
        self.assertEqual(prepared, {"successor_proof_digest": hashlib.sha256(successor_proof).hexdigest()})
        self.assertEqual(run(*prepare)[0], 1)
        self.assertEqual(successor.stat().st_mode & 0o777, 0o600)
        code, nominated, _ = run("campaign", "nominate", *offer, "--holder-file", str(holder),
                                 "--successor-proof-digest", prepared["successor_proof_digest"],
                                 "--reason", "Shift approved", "--confirm")
        self.assertEqual(code, 0)
        accepted = (*offer, "--offer", str(nominated["sequence"]))
        self.assertEqual(run("campaign", "check-takeover", *accepted)[0], 0)
        missing = self.root / "missing-proof"
        self.assertEqual(run("campaign", "takeover", *accepted, "--holder-file", str(missing),
                             "--reason", "Shift accepted", "--confirm")[0], 1)
        self.assertFalse(missing.exists())
        code, updated, _ = run("campaign", "takeover", *accepted, "--holder-file", str(successor),
                               "--reason", "Shift accepted", "--confirm")
        self.assertEqual((code, updated["owner"], updated["fence"]), (0, "director-b", 2))
        self.assertEqual(successor.read_bytes(), successor_proof)
        new_claim = ("campaign", "renew", "release", "--owner", "director-b", "--fence", "2", "--holder-file")
        self.assertEqual(run(*new_claim, str(holder))[0], 1)
        self.assertEqual(run(*new_claim, str(successor))[0], 0)
        code, failure, _ = run("--project", self.projects[2].canonical_path, "campaign", "show", "release")
        self.assertEqual(code, 1)
        self.assertIn("outside the campaign", failure["error"])
        with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "worker"}):
            code, failure, _ = run("campaign", "show", "release")
        self.assertEqual(code, 1)
        self.assertIn("Managed workers", failure["error"])
