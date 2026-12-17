"""Durable campaign coordination. Campaign claims carry authority over campaign records only."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Any, Callable

from oksoko.adapters.registry import AdapterRegistry
from oksoko.campaign_charter import CampaignCharter, campaign_text, canonical_json, commit_sha, identifier
from oksoko.campaign_evidence import observe_spools, task_evidence
from oksoko.campaign_quota import check_quota_takeover, quota_registrations
from oksoko.campaign_schema import has_campaign_holders, has_campaign_ledger, has_campaign_offer_bindings
from oksoko.config import GlobalConfig, OksokoPaths, global_config_lock
from oksoko.models import MAX_SQLITE_INTEGER, PermissionScope, ProjectRecord, scope_allows
from oksoko.quota import QuotaRouter
from oksoko.security import redact_data
from oksoko.store import FencingTokenError, ProjectIdentityError, StateStore, StoreError

DEFAULT_LEASE_SECONDS = 900
CHECKPOINT_KINDS = ("worker", "decision", "test", "audit", "candidate")
TAKEOVER_MODES = ("manual", "quota", "recovery")
HOLDER_PROOF_BYTES = 32


def _counter(value: object, label: str) -> int:
    if type(value) is not int or not 1 <= value <= MAX_SQLITE_INTEGER:
        raise ValueError(f"Invalid {label}")
    return value


def _next(value: int) -> int:
    return _counter(value + 1, "campaign counter")


def _require_confirmation(confirm: bool) -> None:
    if confirm is not True:
        raise StoreError("Campaign operation requires explicit confirmation")


class CampaignStore:
    def __init__(
        self, store: StateStore, *, config: GlobalConfig | None = None, context_project_id: str | None = None,
        clock: Callable[[], datetime] | None = None, holder_proof: bytes | None = None,
        paths: OksokoPaths | None = None, registry: AdapterRegistry | None = None,
    ) -> None:
        self.store = store
        self.config = config if config is not None else GlobalConfig()
        self.paths = paths
        self.registry = registry
        if holder_proof is None:
            holder_proof = secrets.token_bytes(HOLDER_PROOF_BYTES)
        if type(holder_proof) is not bytes or len(holder_proof) != HOLDER_PROOF_BYTES:
            raise ValueError("Invalid campaign holder proof")
        self._proof_digest = hashlib.sha256(holder_proof).digest()
        self.context_project_id = context_project_id
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def _context(self, charter: CampaignCharter) -> None:
        if self.context_project_id is not None and not any(
            project.project_id == self.context_project_id for project in charter.projects
        ):
            raise StoreError("Selected project is outside the campaign charter")

    def _load(self, conn: sqlite3.Connection, campaign_id: str) -> tuple[sqlite3.Row, CampaignCharter]:
        identifier(campaign_id, "campaign ID")
        if not has_campaign_ledger(conn):
            raise StoreError("Campaign not found")
        row = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
        if row is None:
            raise StoreError("Campaign not found")
        charter_row = conn.execute(
            "SELECT charter_json, sha256 FROM campaign_charters WHERE campaign_id = ? AND version = ?",
            (campaign_id, row["charter_version"]),
        ).fetchone()
        if charter_row is None or (
            hashlib.sha256(charter_row["charter_json"].encode("utf-8")).hexdigest() != charter_row["sha256"]
        ):
            raise StoreError("Campaign charter failed its integrity check")
        charter = CampaignCharter.parse(json.loads(charter_row["charter_json"]))
        self._context(charter)
        return row, charter

    def _projects(
        self, conn: sqlite3.Connection, campaign_id: str, charter: CampaignCharter, *, initialize: bool = False,
    ) -> list[ProjectRecord]:
        projects = []
        for entry in charter.projects:
            row = conn.execute("SELECT * FROM projects WHERE project_id = ?", (entry.project_id,)).fetchone()
            if row is None:
                raise ProjectIdentityError("Campaign requires a registered project")
            path, identity = self.store._verify_project_identity_tx(conn, entry.project_id, record=False)
            if str(path) != row["canonical_path"]:
                raise ProjectIdentityError("Campaign project directory has changed")
            binding = (campaign_id, entry.project_id, str(path), identity)
            if initialize:
                conn.execute("INSERT INTO campaign_projects VALUES (?, ?, ?, ?)", binding)
            elif not conn.execute(
                """SELECT 1 FROM campaign_projects WHERE campaign_id = ? AND project_id = ?
                   AND canonical_path = ? AND directory_identity = ?""", binding,
            ).fetchone():
                raise ProjectIdentityError("Campaign project binding has changed")
            projects.append(self.store._row_to_project(row))
        return projects

    @staticmethod
    def _profile(profile: str, charter: CampaignCharter, projects: list[ProjectRecord]) -> None:
        identifier(profile, "coordinator profile")
        if profile not in charter.authority.coordinators or any(
            profile not in project.allowed_providers for project in projects
        ):
            raise StoreError("Coordinator profile is outside campaign or project authority")

    @staticmethod
    def _claim(row: sqlite3.Row, owner: str, fence: int) -> None:
        if row["owner"] != identifier(owner, "coordinator ID") or row["fence"] != _counter(fence, "campaign fence"):
            raise FencingTokenError("Campaign coordinator claim is stale or belongs to another owner")

    @staticmethod
    def _holder_digest(conn: sqlite3.Connection, campaign_id: str) -> bytes | None:
        if not has_campaign_holders(conn):
            return None
        holder = conn.execute(
            """SELECT proof_digest FROM campaign_holders WHERE campaign_id = ?
               ORDER BY bound_fence DESC LIMIT 1""", (campaign_id,),
        ).fetchone()
        return holder["proof_digest"] if holder else None

    def _bind_holder(self, conn: sqlite3.Connection, campaign_id: str, fence: int) -> None:
        inserted = conn.execute(
            """INSERT INTO campaign_holders (campaign_id, bound_fence, proof_digest) VALUES (?, ?, ?)
               ON CONFLICT(campaign_id, proof_digest) DO NOTHING""", (campaign_id, fence, self._proof_digest),
        )
        if inserted.rowcount != 1:
            raise FencingTokenError("Campaign takeover requires a new holder proof")

    def _owner(
        self, conn: sqlite3.Connection, campaign_id: str, owner: str, fence: int, now: datetime,
    ) -> tuple[sqlite3.Row, CampaignCharter, list[ProjectRecord]]:
        row, charter = self._load(conn, campaign_id)
        self._claim(row, owner, fence)
        if row["expires_at"] <= now.timestamp():
            raise FencingTokenError("Campaign coordinator lease has expired")
        digest = self._holder_digest(conn, campaign_id)
        if digest is None or not hmac.compare_digest(digest, self._proof_digest):
            raise FencingTokenError("Campaign coordinator holder proof does not match the live claim")
        projects = self._projects(conn, campaign_id, charter)
        self._profile(row["profile"], charter, projects)
        return row, charter, projects

    @staticmethod
    def _write_charter(conn: sqlite3.Connection, campaign_id: str, version: int, charter: CampaignCharter) -> None:
        payload, digest = charter.encode()
        conn.execute("INSERT INTO campaign_charters VALUES (?, ?, ?, ?)", (campaign_id, version, payload, digest))

    @staticmethod
    def _entry(
        conn: sqlite3.Connection, row: sqlite3.Row, now: datetime, kind: str, payload: dict[str, Any],
    ) -> dict[str, Any]:
        safe_payload = redact_data(payload)
        fields = {"campaign_id": row["campaign_id"], "charter_version": row["charter_version"], "fence": row["fence"],
                  "owner": row["owner"], "kind": kind, "created_at": now.isoformat(), "payload": safe_payload}
        cursor = conn.execute(
            """INSERT INTO campaign_journal (campaign_id, charter_version, fence, owner, kind, created_at, payload_json)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (fields["campaign_id"], fields["charter_version"], fields["fence"], fields["owner"], kind,
             fields["created_at"], canonical_json(safe_payload)),
        )
        return {"sequence": cursor.lastrowid, **fields}

    @staticmethod
    def _header(row: sqlite3.Row) -> dict[str, Any]:
        return {**dict(row), "expires_at": datetime.fromtimestamp(row["expires_at"], timezone.utc).isoformat()}

    def create(
        self, campaign_id: str, charter: object, *, owner: str, profile: str, lease_seconds: int = DEFAULT_LEASE_SECONDS,
    ) -> dict[str, Any]:
        identifier(campaign_id, "campaign ID")
        identifier(owner, "coordinator ID")
        identifier(profile, "coordinator profile")
        charter = CampaignCharter.parse(charter)
        self._context(charter)
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 3600:
            raise ValueError("Campaign lease must be between 1 and 3600 seconds")
        with self.store.transaction() as tx:
            now = self.clock()
            if tx.execute("SELECT 1 FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone():
                raise StoreError("Campaign already exists")
            tx.execute(
                """INSERT INTO campaigns (campaign_id, owner, profile, fence, charter_version, lease_seconds, expires_at)
                   VALUES (?, ?, ?, 1, 1, ?, ?)""",
                (campaign_id, owner, profile, lease_seconds, int(now.timestamp()) + lease_seconds),
            )
            self._bind_holder(tx, campaign_id, 1)
            projects = self._projects(tx, campaign_id, charter, initialize=True)
            if profile not in charter.authority.coordinators:
                raise StoreError("Initial profile is outside campaign authority")
            for nominee in charter.authority.coordinators:
                self._profile(nominee, charter, projects)
            self._write_charter(tx, campaign_id, 1, charter)
            row, _ = self._load(tx, campaign_id)
            self._entry(tx, row, now, "created", {"profile": profile, "charter_sha256": charter.encode()[1]})
            return self._header(row)

    def revise(self, campaign_id: str, charter: object, *, owner: str, fence: int, confirm: bool = False) -> dict[str, Any]:
        _require_confirmation(confirm)
        charter = CampaignCharter.parse(charter)
        with self.store.transaction() as tx:
            now = self.clock()
            row, current, _ = self._owner(tx, campaign_id, owner, fence, now)
            if charter.projects != current.projects or not current.authority.contains(charter.authority):
                raise StoreError("Charter revision cannot change project pins or expand authority")
            if row["profile"] not in charter.authority.coordinators:
                raise StoreError("Charter revision requires retaining the current coordinator profile")
            version = _next(row["charter_version"])
            self._write_charter(tx, campaign_id, version, charter)
            tx.execute("UPDATE campaigns SET charter_version = ?, fence = ?, offer_sequence = NULL WHERE campaign_id = ?",
                       (version, _next(fence), campaign_id))
            updated, _ = self._load(tx, campaign_id)
            self._entry(tx, updated, now, "charter_revised", {"charter_sha256": charter.encode()[1]})
            return self._header(updated)

    def renew(self, campaign_id: str, *, owner: str, fence: int) -> dict[str, Any]:
        with self.store.transaction() as tx:
            now = self.clock()
            row, _, _ = self._owner(tx, campaign_id, owner, fence, now)
            expires_at = max(row["expires_at"], int(now.timestamp()) + row["lease_seconds"])
            tx.execute("UPDATE campaigns SET expires_at = ? WHERE campaign_id = ?", (expires_at, campaign_id))
            return self._header(self._load(tx, campaign_id)[0])

    def checkpoint(
        self, campaign_id: str, *, owner: str, fence: int, kind: str, summary: str, project_id: str | None = None,
        task_id: str | None = None, candidate_sha: str | None = None, evidence_sequences: tuple[int, ...] = (),
    ) -> dict[str, Any]:
        if kind not in CHECKPOINT_KINDS:
            raise ValueError("Unknown campaign checkpoint kind")
        if (task_id is not None and kind != "worker") or (kind == "worker" and not (task_id and project_id)):
            raise ValueError("Worker checkpoints require a project and task ID")
        if kind == "candidate":
            if project_id is None:
                raise ValueError("A candidate checkpoint requires a project ID")
            candidate_sha = commit_sha(candidate_sha, "Candidate SHA")
        elif candidate_sha is not None or evidence_sequences:
            raise ValueError("Candidate SHA and evidence references require a candidate checkpoint")
        payload: dict[str, Any] = {"summary": campaign_text(summary, "Checkpoint summary")}
        with self.store.transaction() as tx:
            now = self.clock()
            row, charter, _ = self._owner(tx, campaign_id, owner, fence, now)
            project = next((entry for entry in charter.projects if entry.project_id == project_id), None)
            if project_id is not None:
                if project is None:
                    raise StoreError("Checkpoint project is outside the campaign charter")
                payload["project_id"] = project.project_id
            if task_id is not None:
                self._bind_task(tx, campaign_id, charter, project_id, identifier(task_id, "task ID"))
                payload["task_id"] = task_id
            if candidate_sha is not None and project is not None:
                payload.update({"candidate_sha": candidate_sha, "base_sha": project.base_sha, "branch": project.branch,
                                "evidence_sequences": self._candidate_evidence(tx, row, project.project_id,
                                                                               evidence_sequences)})
            return self._entry(tx, row, now, kind, payload)

    @staticmethod
    def _bind_task(
        tx: sqlite3.Connection, campaign_id: str, charter: CampaignCharter, project_id: str | None, task_id: str,
    ) -> None:
        task = tx.execute("SELECT permission_scope FROM tasks WHERE task_id = ? AND project_id = ?",
                          (task_id, project_id)).fetchone()
        if task is None:
            raise StoreError("Campaign task does not belong to the specified project")
        if not scope_allows(charter.authority.max_scope, PermissionScope(task["permission_scope"])):
            raise StoreError("Task permission scope exceeds campaign authority")
        tx.execute("INSERT INTO campaign_tasks VALUES (?, ?, ?) ON CONFLICT(campaign_id, task_id) DO NOTHING",
                   (campaign_id, project_id, task_id))

    @staticmethod
    def _candidate_evidence(
        tx: sqlite3.Connection, row: sqlite3.Row, project_id: str, sequences: tuple[int, ...],
    ) -> list[int]:
        references = sorted({_counter(value, "evidence sequence") for value in sequences})
        for sequence in references:
            entry = tx.execute(
                """SELECT payload_json FROM campaign_journal WHERE campaign_id = ? AND charter_version = ?
                   AND sequence = ? AND kind IN ('test', 'audit')""",
                (row["campaign_id"], row["charter_version"], sequence),
            ).fetchone()
            if entry is None or json.loads(entry["payload_json"]).get("project_id") not in (None, project_id):
                raise StoreError("Candidate evidence is outside the campaign charter version or project")
        return references

    def nominate(
        self, campaign_id: str, *, owner: str, fence: int, target: str, profile: str, mode: str, reason: str,
        successor_proof_digest: str, confirm: bool = False,
    ) -> dict[str, Any]:
        _require_confirmation(confirm)
        if mode not in ("manual", "quota"):
            raise ValueError("Nomination requires manual or quota mode")
        if type(successor_proof_digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", successor_proof_digest):
            raise ValueError("Campaign successor proof digest must be 64 lowercase hexadecimal characters")
        digest = bytes.fromhex(successor_proof_digest)
        payload = {"target_owner": identifier(target, "target coordinator ID"), "target_profile": profile,
                   "mode": mode, "reason": campaign_text(reason, "Nomination reason")}
        with self.store.transaction() as tx:
            now = self.clock()
            row, charter, projects = self._owner(tx, campaign_id, owner, fence, now)
            if target == owner:
                raise StoreError("Nomination requires a different coordinator ID")
            self._profile(profile, charter, projects)
            if mode == "quota" and (not charter.authority.allow_quota_takeover or profile == row["profile"]):
                raise StoreError("Quota nomination requires charter approval and a different profile")
            if tx.execute("SELECT 1 FROM campaign_holders WHERE campaign_id = ? AND proof_digest = ?",
                          (campaign_id, digest)).fetchone():
                raise FencingTokenError("Campaign nomination requires a new holder proof")
            offer = self._entry(tx, row, now, "handover_candidate", payload)
            tx.execute("INSERT INTO campaign_offer_bindings (sequence, proof_digest) VALUES (?, ?)",
                       (offer["sequence"], digest))
            tx.execute("UPDATE campaigns SET offer_sequence = ? WHERE campaign_id = ?", (offer["sequence"], campaign_id))
            return offer

    def withdraw(self, campaign_id: str, *, owner: str, fence: int, offer: int) -> dict[str, Any]:
        with self.store.transaction() as tx:
            now = self.clock()
            row, _, _ = self._owner(tx, campaign_id, owner, fence, now)
            if row["offer_sequence"] != _counter(offer, "offer sequence"):
                raise FencingTokenError("Campaign handover offer is stale")
            tx.execute("UPDATE campaigns SET offer_sequence = NULL WHERE campaign_id = ?", (campaign_id,))
            return self._entry(tx, row, now, "offer_withdrawn", {"offer_sequence": offer})

    def _check_takeover(
        self, conn: sqlite3.Connection, campaign_id: str, *, owner: str, fence: int, target: str, profile: str,
        mode: str, offer: int | None, now: datetime, verify_successor: bool = True,
    ) -> tuple[sqlite3.Row, CampaignCharter, dict[str, Any]]:
        row, charter = self._load(conn, campaign_id)
        self._claim(row, owner, fence)
        _next(fence)
        identifier(target, "target coordinator ID")
        if mode not in TAKEOVER_MODES:
            raise ValueError("Unknown campaign takeover mode")
        if mode == "recovery":
            if offer is not None:
                raise ValueError("Crash recovery uses the expired campaign claim")
            if row["expires_at"] > now.timestamp():
                raise FencingTokenError("Campaign coordinator lease is still live")
        else:
            if row["expires_at"] <= now.timestamp():
                raise FencingTokenError("Campaign coordinator lease has expired")
            if self._holder_digest(conn, campaign_id) is None:
                raise FencingTokenError("Campaign handover offer requires a protected coordinator claim")
            if offer is None or row["offer_sequence"] != _counter(offer, "offer sequence"):
                raise FencingTokenError("Campaign handover offer is missing or stale")
            entry = conn.execute(
                """SELECT payload_json FROM campaign_journal WHERE sequence = ? AND campaign_id = ?
                   AND charter_version = ? AND fence = ? AND owner = ? AND kind = 'handover_candidate'""",
                (offer, campaign_id, row["charter_version"], fence, owner),
            ).fetchone()
            nomination = json.loads(entry["payload_json"]) if entry else {}
            if (nomination.get("target_owner"), nomination.get("target_profile"), nomination.get("mode")) != (
                target, profile, mode,
            ):
                raise FencingTokenError("Campaign handover offer is bound to another target or mode")
            binding = conn.execute("SELECT proof_digest FROM campaign_offer_bindings WHERE sequence = ?",
                                   (offer,)).fetchone() if has_campaign_offer_bindings(conn) else None
            if binding is None:
                raise FencingTokenError("Campaign handover offer has no successor proof binding. Nominate again")
            if verify_successor and not hmac.compare_digest(binding["proof_digest"], self._proof_digest):
                raise FencingTokenError("Campaign successor holder proof does not match the handover offer")

        projects = self._projects(conn, campaign_id, charter)
        self._profile(profile, charter, projects)
        details: dict[str, Any] = {"mode": mode, "previous_owner": owner, "previous_profile": row["profile"],
                                   "previous_fence": fence, "target_owner": target, "target_profile": profile,
                                   "offer_sequence": offer}
        if mode == "quota":
            if not charter.authority.allow_quota_takeover or profile == row["profile"]:
                raise StoreError("Quota takeover requires charter approval and a different profile")
            config, registry, named_since = quota_registrations(conn, self.config, self.paths, self.registry)
            details["quota"] = check_quota_takeover(
                QuotaRouter(config), self.store.list_quota_snapshots(conn=conn), row["profile"], profile, projects, now,
                registry=registry, named_since=named_since,
            )
        return row, charter, details

    def check_takeover(
        self, campaign_id: str, *, owner: str, fence: int, target: str, profile: str, mode: str,
        offer: int | None = None,
    ) -> dict[str, Any]:
        with self.store.read_transaction() as conn:
            row, _, details = self._check_takeover(conn, campaign_id, owner=owner, fence=fence, target=target,
                                                  profile=profile, mode=mode, offer=offer, now=self.clock(),
                                                  verify_successor=False)
            return {"eligible": True, "campaign_id": campaign_id, "charter_version": row["charter_version"], **details}

    def takeover(
        self, campaign_id: str, *, owner: str, fence: int, target: str, profile: str, mode: str, reason: str,
        offer: int | None = None, confirm: bool = False,
    ) -> dict[str, Any]:
        _require_confirmation(confirm)
        reason = campaign_text(reason, "Takeover reason")
        claim = dict(owner=owner, fence=fence, target=target, profile=profile, mode=mode, offer=offer)
        with self.store.read_transaction() as conn:
            _, charter, _ = self._check_takeover(conn, campaign_id, now=self.clock(), **claim)
            before = task_evidence(conn, campaign_id, charter)
        observed = observe_spools(self.store.db_path.parent, before)
        policy_lock = global_config_lock(self.paths) if mode == "quota" and self.paths is not None else nullcontext()
        with policy_lock, self.store.transaction() as tx:
            now = self.clock()
            row, charter, details = self._check_takeover(tx, campaign_id, now=now, **claim)
            self._revalidate_tasks(tx, campaign_id, charter, before)
            new_fence = _next(fence)
            self._bind_holder(tx, campaign_id, new_fence)
            tx.execute(
                """UPDATE campaigns SET owner = ?, profile = ?, fence = ?, expires_at = ?, offer_sequence = NULL
                   WHERE campaign_id = ?""",
                (target, profile, new_fence, int(now.timestamp()) + row["lease_seconds"], campaign_id),
            )
            updated, _ = self._load(tx, campaign_id)
            evidence = self._entry(tx, updated, now, "reconciliation", {"tasks": observed})
            self._entry(tx, updated, now, "takeover", {**details, "reason": reason,
                                                       "reconciliation_sequence": evidence["sequence"]})
            return self._header(updated)

    @staticmethod
    def _revalidate_tasks(
        conn: sqlite3.Connection, campaign_id: str, charter: CampaignCharter, before: list[dict[str, Any]],
    ) -> None:
        if task_evidence(conn, campaign_id, charter) != before:
            raise StoreError("Campaign task evidence changed during reconciliation. Retry with fresh evidence")

    def reconcile(self, campaign_id: str, *, owner: str, fence: int) -> dict[str, Any]:
        with self.store.read_transaction() as conn:
            _, charter, _ = self._owner(conn, campaign_id, owner, fence, self.clock())
            before = task_evidence(conn, campaign_id, charter)
        observed = observe_spools(self.store.db_path.parent, before)
        with self.store.transaction() as tx:
            now = self.clock()
            row, charter, _ = self._owner(tx, campaign_id, owner, fence, now)
            self._revalidate_tasks(tx, campaign_id, charter, before)
            return self._entry(tx, row, now, "reconciliation", {"tasks": observed})

    def show(self, campaign_id: str, *, after: int = 0, limit: int = 100) -> dict[str, Any]:
        if type(after) is not int or not 0 <= after <= MAX_SQLITE_INTEGER:
            raise ValueError("Invalid campaign journal cursor")
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("Campaign journal limit must be between 1 and 500")
        with self.store.read_transaction() as conn:
            row, _ = self._load(conn, campaign_id)
            charters = [{"version": item["version"], "sha256": item["sha256"],
                         "charter": json.loads(item["charter_json"])} for item in conn.execute(
                "SELECT * FROM campaign_charters WHERE campaign_id = ? ORDER BY version", (campaign_id,),
            )]
            entries = []
            for item in conn.execute(
                """SELECT * FROM campaign_journal WHERE campaign_id = ? AND sequence > ?
                   ORDER BY sequence LIMIT ?""", (campaign_id, after, limit),
            ):
                entry = dict(item)
                entry["payload"] = json.loads(entry.pop("payload_json"))
                entries.append(entry)
            return {**self._header(row), "charters": charters, "journal": entries,
                    "tracked_tasks": [dict(task) for task in conn.execute(
                        """SELECT project_id, task_id FROM campaign_tasks WHERE campaign_id = ? ORDER BY project_id, task_id""",
                        (campaign_id,),
                    )]}
