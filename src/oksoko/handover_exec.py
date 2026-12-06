"""Live mid-task handover execution with fail-closed target admission.

``execute_handover`` is a pure, dependency-injected function: it takes plain data
(stage records, a checkpoint, candidate target accounts and a policy) and returns a
structured, JSON-serializable :class:`HandoverReceipt`. It never contacts a provider.
The optional ``commit`` callback is the only side effect and runs only after every
admission check has passed.

Guarantees:
- Completed stages and subtasks are preserved verbatim (with their evidence digests)
  and are never listed for replay. Interrupted work is listed as pending.
- A target is admitted only with positive evidence: known availability, known quota
  windows above the limiting threshold plus reserve, a distinct quota pool from an
  exhausted source, and every required permission. Unknown means refuse.
- Paid or unknown billing is never used without an explicit, sufficient budget approval.
- Secrets are redacted from everything stored in the receipt.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from oksoko.models import utc_now_iso
from oksoko.security import redact_data, redact_secrets

RECEIPT_SCHEMA = "oksoko.handover_receipt/1"

STATUS_COMPLETED = "completed"
STATUS_PENDING = "pending"
STATUS_RUNNING = "running"
STATUS_FAILED = "failed"
_STAGE_STATUSES = frozenset({STATUS_COMPLETED, STATUS_PENDING, STATUS_RUNNING, STATUS_FAILED})

BILLING_FREE = "free"
BILLING_SUBSCRIPTION = "subscription"
BILLING_LOCAL = "local"
BILLING_PAID_API = "paid_api"
_NO_COST_BILLING = frozenset({BILLING_FREE, BILLING_SUBSCRIPTION, BILLING_LOCAL})

_USABLE_AVAILABILITY = frozenset({"available", "limited"})
_SHA256_HEX = frozenset("0123456789abcdef")


class HandoverError(ValueError):
    """Raised for malformed handover input (as opposed to a refused handover)."""


@dataclass(frozen=True)
class SubtaskRecord:
    subtask_id: str
    status: str = STATUS_PENDING
    evidence_sha256: str | None = None
    summary: str = ""


@dataclass(frozen=True)
class StageRecord:
    stage_id: str
    status: str = STATUS_PENDING
    evidence_sha256: str | None = None
    summary: str = ""
    subtasks: tuple[SubtaskRecord, ...] = ()


@dataclass(frozen=True)
class QuotaWindowState:
    name: str
    remaining_pct: float | None  # None = unknown


@dataclass(frozen=True)
class TargetCandidate:
    provider: str
    account_scope: str | None = None  # shared quota pool / account identity
    availability: str = "unknown"
    billing_mode: str = "unknown"
    windows: tuple[QuotaWindowState, ...] = ()
    permissions: frozenset[str] = frozenset()
    estimated_cost_usd: float = 0.0


@dataclass(frozen=True)
class SourceState:
    provider: str
    account_scope: str | None = None
    availability: str = "unknown"


@dataclass(frozen=True)
class BudgetApproval:
    approved_by: str
    max_usd: float


@dataclass(frozen=True)
class HandoverPolicy:
    min_remaining_pct: float = 10.0  # a window at or below this is limiting
    reserve_pct: float = 5.0  # extra headroom kept on top of the threshold
    required_permissions: frozenset[str] = frozenset()
    require_stage_evidence: bool = True
    paid_budget_approval: BudgetApproval | None = None


@dataclass(frozen=True)
class TargetDecision:
    provider: str
    eligible: bool
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"provider": self.provider, "eligible": self.eligible, "reasons": list(self.reasons)}


@dataclass(frozen=True)
class HandoverReceipt:
    status: str  # "completed" | "refused"
    reason: str
    from_provider: str
    to_provider: str | None
    created_at: str
    completed_stages: tuple[dict[str, Any], ...]
    pending_stages: tuple[dict[str, Any], ...]
    replay_stage_ids: tuple[str, ...]  # always empty; asserted by tests and verifiers
    checkpoint: dict[str, Any]
    snapshot_sha256: str
    decisions: tuple[TargetDecision, ...]
    refusal_reasons: tuple[str, ...]
    paid_fallback_used: bool = False
    schema: str = RECEIPT_SCHEMA
    digest: str = field(default="", compare=False)

    @property
    def ok(self) -> bool:
        return self.status == "completed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema, "status": self.status, "reason": self.reason,
            "from_provider": self.from_provider, "to_provider": self.to_provider,
            "created_at": self.created_at,
            "completed_stages": copy.deepcopy(list(self.completed_stages)),
            "pending_stages": copy.deepcopy(list(self.pending_stages)),
            "replay_stage_ids": list(self.replay_stage_ids),
            "checkpoint": copy.deepcopy(self.checkpoint),
            "snapshot_sha256": self.snapshot_sha256,
            "decisions": [d.to_dict() for d in self.decisions],
            "refusal_reasons": list(self.refusal_reasons),
            "paid_fallback_used": self.paid_fallback_used,
            "digest": self.digest,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _canonical_sha256(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def receipt_digest(receipt: HandoverReceipt | Mapping[str, Any]) -> str:
    """Digest of a receipt's content, excluding the digest field and the timestamp."""
    data = receipt.to_dict() if isinstance(receipt, HandoverReceipt) else dict(receipt)
    data.pop("digest", None)
    data.pop("created_at", None)
    return _canonical_sha256(data)


def _valid_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and set(value) <= _SHA256_HEX


def _require_id(value: object, what: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise HandoverError(f"{what} must be a non-empty string")
    return value


def _subtask(raw: SubtaskRecord | Mapping[str, Any]) -> SubtaskRecord:
    if isinstance(raw, SubtaskRecord):
        item = raw
    elif isinstance(raw, Mapping):
        item = SubtaskRecord(
            subtask_id=raw.get("subtask_id", raw.get("id")), status=raw.get("status", STATUS_PENDING),
            evidence_sha256=raw.get("evidence_sha256"), summary=raw.get("summary", ""),
        )
    else:
        raise HandoverError("subtask must be a SubtaskRecord or mapping")
    _require_id(item.subtask_id, "subtask id")
    if item.status not in _STAGE_STATUSES:
        raise HandoverError(f"unknown subtask status {item.status!r}")
    return item


def _stage(raw: StageRecord | Mapping[str, Any]) -> StageRecord:
    if isinstance(raw, StageRecord):
        item = raw
    elif isinstance(raw, Mapping):
        subs = raw.get("subtasks") or ()
        if not isinstance(subs, (list, tuple)):
            raise HandoverError("subtasks must be a list")
        item = StageRecord(
            stage_id=raw.get("stage_id", raw.get("id")), status=raw.get("status", STATUS_PENDING),
            evidence_sha256=raw.get("evidence_sha256"), summary=raw.get("summary", ""),
            subtasks=tuple(subs),
        )
    else:
        raise HandoverError("stage must be a StageRecord or mapping")
    _require_id(item.stage_id, "stage id")
    if item.status not in _STAGE_STATUSES:
        raise HandoverError(f"unknown stage status {item.status!r}")
    subtasks = tuple(_subtask(s) for s in item.subtasks)
    seen: set[str] = set()
    for sub in subtasks:
        if sub.subtask_id in seen:
            raise HandoverError(f"duplicate subtask id {sub.subtask_id!r} in stage {item.stage_id!r}")
        seen.add(sub.subtask_id)
    return StageRecord(item.stage_id, item.status, item.evidence_sha256, str(item.summary or ""), subtasks)


def _normalize_stages(stages: Iterable[StageRecord | Mapping[str, Any]]) -> list[StageRecord]:
    if isinstance(stages, (str, bytes, Mapping)):
        raise HandoverError("stages must be a sequence of stage records")
    result = [_stage(s) for s in stages]
    seen: set[str] = set()
    for stage in result:
        if stage.stage_id in seen:
            raise HandoverError(f"duplicate stage id {stage.stage_id!r}")
        seen.add(stage.stage_id)
    return result


def _evidence_problems(stages: Sequence[StageRecord], *, require: bool) -> list[str]:
    problems: list[str] = []
    for stage in stages:
        if stage.status == STATUS_COMPLETED:
            # A completed stage's subtasks must not be left open: that would be a lie to replay-free resume.
            for sub in stage.subtasks:
                if sub.status != STATUS_COMPLETED:
                    problems.append(f"stage {stage.stage_id} is completed but subtask {sub.subtask_id} is {sub.status}")
            if require and not _valid_sha256(stage.evidence_sha256):
                problems.append(f"completed stage {stage.stage_id} lacks a valid evidence digest")
        for sub in stage.subtasks:
            if sub.status == STATUS_COMPLETED and require and not _valid_sha256(sub.evidence_sha256):
                problems.append(f"completed subtask {stage.stage_id}/{sub.subtask_id} lacks a valid evidence digest")
    return problems


def _stage_view(stage: StageRecord) -> dict[str, Any]:
    return redact_data({
        "stage_id": stage.stage_id, "status": stage.status,
        "evidence_sha256": stage.evidence_sha256, "summary": stage.summary,
        "subtasks": [
            {"subtask_id": s.subtask_id, "status": s.status, "evidence_sha256": s.evidence_sha256, "summary": s.summary}
            for s in stage.subtasks
        ],
    })  # type: ignore[return-value]


def _split(stages: Sequence[StageRecord]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Completed work is kept as-is. Anything not completed is pending, with finished subtasks kept."""
    done: list[dict[str, Any]] = []
    todo: list[dict[str, Any]] = []
    for stage in stages:
        view = _stage_view(stage)
        if stage.status == STATUS_COMPLETED:
            done.append(view)
            continue
        finished = [s["subtask_id"] for s in view["subtasks"] if s["status"] == STATUS_COMPLETED]
        view["completed_subtask_ids"] = finished
        view["pending_subtask_ids"] = [s["subtask_id"] for s in view["subtasks"] if s["status"] != STATUS_COMPLETED]
        if stage.status in (STATUS_RUNNING, STATUS_FAILED):
            view["interrupted"] = True
        todo.append(view)
    return done, todo


def _finite_pct(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def evaluate_target(
    target: TargetCandidate, source: SourceState, policy: HandoverPolicy,
) -> TargetDecision:
    """Admit ``target`` only on positive evidence. Every unknown is a refusal."""
    reasons: list[str] = []
    if not isinstance(target.provider, str) or not target.provider.strip():
        return TargetDecision(str(target.provider), False, ("invalid_provider",))

    if target.provider == source.provider:
        reasons.append("same_provider_as_source")
    if target.availability not in _USABLE_AVAILABILITY:
        reasons.append(f"target_unavailable:{target.availability}")
    # A shared account/pool means the target's capacity is the source's capacity.
    if target.account_scope is None:
        reasons.append("account_scope_unknown")
    elif target.account_scope == source.account_scope and source.availability != "available":
        reasons.append("shares_quota_pool_with_source")

    threshold = _finite_pct(policy.min_remaining_pct) or 0.0
    reserve = _finite_pct(policy.reserve_pct) or 0.0
    floor = threshold + reserve
    if not target.windows:
        reasons.append("quota_windows_unknown")
    for window in target.windows:
        remaining = _finite_pct(window.remaining_pct)
        if remaining is None:
            reasons.append(f"quota_window_unknown:{window.name}")
        elif remaining <= floor:
            reasons.append(f"quota_window_limiting:{window.name}")

    missing = sorted(set(policy.required_permissions) - set(target.permissions))
    if missing:
        reasons.append("missing_permissions:" + ",".join(missing))

    if target.billing_mode in _NO_COST_BILLING:
        pass
    elif target.billing_mode == BILLING_PAID_API:
        approval = policy.paid_budget_approval
        cost = _finite_pct(target.estimated_cost_usd)
        limit = _finite_pct(approval.max_usd) if approval else None
        if approval is None or not approval.approved_by or not limit or limit <= 0:
            reasons.append("paid_billing_without_budget_approval")
        elif cost is None or cost < 0 or cost > limit:
            reasons.append("paid_cost_exceeds_budget_approval")
    else:
        reasons.append("billing_mode_unknown")

    return TargetDecision(target.provider, not reasons, tuple(reasons))


def _make_receipt(**fields: Any) -> HandoverReceipt:
    receipt = HandoverReceipt(created_at=utc_now_iso(), **fields)
    return _with_digest(receipt)


def _with_digest(receipt: HandoverReceipt) -> HandoverReceipt:
    return replace(receipt, digest=receipt_digest(receipt))


def execute_handover(
    *,
    source: SourceState,
    targets: Sequence[TargetCandidate],
    stages: Iterable[StageRecord | Mapping[str, Any]],
    checkpoint: Mapping[str, Any] | None = None,
    policy: HandoverPolicy | None = None,
    reason: str = "manual_handover",
    commit: Callable[[HandoverReceipt], None] | None = None,
) -> HandoverReceipt:
    """Snapshot completed work, admit the first eligible target, and return a receipt.

    Malformed input raises :class:`HandoverError`. A well-formed request that cannot be
    satisfied returns a ``refused`` receipt (fail closed) instead of raising. If ``commit``
    is given it is called once with the admitted receipt; a commit failure turns the result
    into a refusal and the exception text is redacted.
    """
    policy = policy or HandoverPolicy()
    if not isinstance(source, SourceState):
        raise HandoverError("source must be a SourceState")
    _require_id(source.provider, "source provider")
    if isinstance(targets, (str, bytes, Mapping)):
        raise HandoverError("targets must be a sequence of TargetCandidate")
    for target in targets:
        if not isinstance(target, TargetCandidate):
            raise HandoverError("targets must contain TargetCandidate instances")
    if checkpoint is not None and not isinstance(checkpoint, Mapping):
        raise HandoverError("checkpoint must be a mapping")

    normalized = _normalize_stages(stages)
    done, todo = _split(normalized)
    safe_checkpoint = redact_data(copy.deepcopy(dict(checkpoint or {})))
    safe_reason = redact_secrets(str(reason))[:500]
    snapshot_sha256 = _canonical_sha256({"completed": done, "pending": todo, "checkpoint": safe_checkpoint})

    def refuse(reasons: Sequence[str], decisions: Sequence[TargetDecision]) -> HandoverReceipt:
        return _make_receipt(
            status="refused", reason=safe_reason, from_provider=source.provider, to_provider=None,
            completed_stages=tuple(done), pending_stages=tuple(todo), replay_stage_ids=(),
            checkpoint=safe_checkpoint, snapshot_sha256=snapshot_sha256,
            decisions=tuple(decisions), refusal_reasons=tuple(reasons),
        )

    problems = _evidence_problems(normalized, require=policy.require_stage_evidence)
    if problems:
        return refuse(["snapshot_invalid"] + [redact_secrets(p) for p in problems], [])
    if not todo:
        return refuse(["nothing_to_hand_over"], [])

    decisions = [evaluate_target(t, source, policy) for t in targets]
    chosen = next((t for t, d in zip(targets, decisions) if d.eligible), None)
    if chosen is None:
        return refuse(["no_eligible_target"] if decisions else ["no_targets_supplied"], decisions)

    paid = chosen.billing_mode == BILLING_PAID_API
    receipt = _make_receipt(
        status="completed", reason=safe_reason, from_provider=source.provider, to_provider=chosen.provider,
        completed_stages=tuple(done), pending_stages=tuple(todo), replay_stage_ids=(),
        checkpoint=safe_checkpoint, snapshot_sha256=snapshot_sha256,
        decisions=tuple(decisions), refusal_reasons=(), paid_fallback_used=paid,
    )
    if commit is not None:
        try:
            commit(receipt)
        except Exception as exc:  # noqa: BLE001 - any commit failure must fail closed
            return refuse(["commit_failed:" + redact_secrets(f"{type(exc).__name__}: {exc}")[:300]], decisions)
    return receipt
