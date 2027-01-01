"""Core domain models, enums, and state machine transitions for Oksoko."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from graphlib import CycleError, TopologicalSorter
from typing import Any


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(ts: str | None) -> datetime | None:
    """Parse an ISO-8601 UTC timestamp safely."""
    if not isinstance(ts, str) or not ts:
        return None
    try:
        cleaned = ts.replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


class Role(str, Enum):
    DIRECTOR = "director"
    WORKER = "worker"


class Mode(str, Enum):
    CHAT = "chat"
    SOLO = "solo"
    TEAM = "team"


class WorkspaceType(str, Enum):
    DEVELOPMENT = "development"
    GENERAL_CHAT = "general_chat"
    PERSONAL_ASSISTANT = "personal_assistant"
    RESEARCH = "research"
    SOCIAL_MEDIA = "social_media"
    MARKETING = "marketing"
    BUSINESS = "business"
    CUSTOM = "custom"


class TaskPriority(str, Enum):
    LOW = "low"
    NORMAL = "normal"
    CRITICAL = "critical"


class PermissionScope(str, Enum):
    CHAT_ONLY = "chat_only"
    READ_ONLY = "read_only"
    WORKSPACE_WRITE = "workspace_write"


class ReadLimit(str, Enum):
    PROJECT = "project"


def normalize_read_limit(value: ReadLimit | str | None) -> ReadLimit | None:
    if value is None:
        return None
    if isinstance(value, ReadLimit):
        return value
    if isinstance(value, str):
        try:
            return ReadLimit(value)
        except ValueError:
            pass
    raise ValueError("read_limit must be 'project' when specified")


def scope_allows(parent: PermissionScope, child: PermissionScope) -> bool:
    scopes = (PermissionScope.CHAT_ONLY, PermissionScope.READ_ONLY, PermissionScope.WORKSPACE_WRITE)
    return scopes.index(child) <= scopes.index(parent)


class TaskStatus(str, Enum):
    PENDING = "pending"
    LEASED = "leased"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELED = "canceled"
    PAUSED_QUOTA = "paused_quota"
    BLOCKED = "blocked"
    NEEDS_REVIEW = "needs_review"


VALID_TASK_TRANSITIONS: dict[TaskStatus, set[TaskStatus]] = {
    TaskStatus.PENDING: {
        TaskStatus.LEASED,
        TaskStatus.RUNNING,
        TaskStatus.PAUSED_QUOTA,
        TaskStatus.BLOCKED,
        TaskStatus.CANCELED,
        TaskStatus.FAILED,
    },
    TaskStatus.LEASED: {
        TaskStatus.RUNNING,
        TaskStatus.PAUSED_QUOTA,
        TaskStatus.BLOCKED,
        TaskStatus.CANCELED,
        TaskStatus.FAILED,
        TaskStatus.PENDING,
    },
    TaskStatus.RUNNING: {
        TaskStatus.SUCCEEDED,
        TaskStatus.FAILED,
        TaskStatus.CANCELED,
        TaskStatus.PAUSED_QUOTA,
        TaskStatus.BLOCKED,
        TaskStatus.NEEDS_REVIEW,
        TaskStatus.PENDING,
    },
    TaskStatus.PAUSED_QUOTA: {
        TaskStatus.PENDING,
        TaskStatus.LEASED,
        TaskStatus.RUNNING,
        TaskStatus.CANCELED,
        TaskStatus.BLOCKED,
    },
    TaskStatus.BLOCKED: {
        TaskStatus.PENDING,
        TaskStatus.PAUSED_QUOTA,
        TaskStatus.CANCELED,
        TaskStatus.FAILED,
    },
    TaskStatus.NEEDS_REVIEW: {
        TaskStatus.FAILED,
        TaskStatus.CANCELED,
    },
    TaskStatus.SUCCEEDED: set(),
    TaskStatus.FAILED: set(),
    TaskStatus.CANCELED: set(),
}


def team_worker_gate(status: TaskStatus, *, mandatory: bool, retained: bool = False) -> TaskStatus | None:
    """Return the parent disposition imposed by a child that cannot be accepted."""
    if status == TaskStatus.SUCCEEDED:
        return None
    if status == TaskStatus.NEEDS_REVIEW or (retained and status == TaskStatus.PAUSED_QUOTA):
        return TaskStatus.NEEDS_REVIEW
    if not (mandatory or retained) and status in (
        TaskStatus.PAUSED_QUOTA, TaskStatus.CANCELED, TaskStatus.FAILED, TaskStatus.BLOCKED,
    ):
        return None
    if status in (TaskStatus.CANCELED, TaskStatus.FAILED, TaskStatus.PAUSED_QUOTA, TaskStatus.BLOCKED):
        return status
    return TaskStatus.NEEDS_REVIEW


MAX_SQLITE_INTEGER = 2**63 - 1


def validate_worker_limit(value: int, name: str) -> None:
    if type(value) is not int or not 1 <= value <= 8:
        raise ValueError(f"{name} must be an integer from 1 to 8")


def validate_task_timeout(value: int | None) -> None:
    if value is not None and (type(value) is not int or not 0 < value <= MAX_SQLITE_INTEGER):
        raise ValueError("timeout_seconds must be a positive integer supported by SQLite")


def team_worker_key(task_id: str, index: int, explicit: str | None) -> str:
    return explicit or f"{task_id}:sub:{index}"


def normalize_subtask_dependencies(value: object) -> tuple[str, ...]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise ValueError("depends_on must be a sequence of subtask IDs")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError("depends_on IDs must be non-blank strings")
    if len(set(value)) != len(value):
        raise ValueError("depends_on contains duplicate dependency IDs")
    return tuple(value)


def team_dependencies(plan: list[dict[str, Any]]) -> dict[int, tuple[int, ...]]:
    """Resolve recipe-local IDs to indices and return the DAG in topological order."""
    references = [normalize_subtask_dependencies(item.get("depends_on", ())) for item in plan]
    has_dependencies = any(references)
    named = {}
    for index, item in enumerate(plan):
        name = item.get("subtask_id")
        if name is not None and (not isinstance(name, str) or not name.strip()):
            raise ValueError("subtask_id must be a non-blank string")
        if name is None and has_dependencies:
            name = item.get("idempotency_key")
            if not isinstance(name, str) or not name.strip():
                continue
        if name is not None:
            if name in named:
                raise ValueError(f"Duplicate TEAM subtask ID {name!r}")
            named[name] = index
    if not has_dependencies:
        return {}

    dependencies = {}
    for index, names in enumerate(references):
        for name in names:
            if name not in named:
                raise ValueError(f"Unknown dependency ID {name!r} for TEAM subtask at index {index}")
            if named[name] == index:
                raise ValueError(f"TEAM subtask {name!r} cannot depend on itself ({name} -> {name})")
        dependencies[index] = tuple(named[name] for name in names)
    # The sorter visits successors in insertion order and reports an actual cycle.
    try:
        return {index: dependencies[index] for index in TopologicalSorter(dependencies).static_order()}
    except CycleError as exc:
        labels = {index: name for name, index in named.items()}
        cycle = " -> ".join(labels[index] for index in reversed(exc.args[1]))
        raise ValueError(f"TEAM dependency cycle: {cycle}") from None


def team_recipe(spec: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    """Read v1 provider defaults and v2 plans with optional smart worker overrides."""
    if not isinstance(spec, dict):
        return None
    version = spec.get("version", 1)
    if type(version) is not int or version not in (1, 2):
        return None
    plan = spec.get("subtasks")
    if (not isinstance(plan, list)
            or spec.get("read_limit") not in (None, *(limit.value for limit in ReadLimit))
            or any(type(spec.get(flag)) is not bool for flag in
                   ("idempotent", "has_external_side_effects", "allow_paid_api_fallback"))):
        return None
    for item in plan:
        if (not isinstance(item, dict) or not isinstance(item.get("description"), str)
                or item.get("permission_scope") not in tuple(scope.value for scope in PermissionScope)
                or item.get("read_limit") not in (None, *(limit.value for limit in ReadLimit))
                or any(type(item.get(flag)) is not bool for flag in
                       ("mandatory", "idempotent", "has_external_side_effects"))
                or any(item.get(field) is not None and not isinstance(item[field], str)
                       for field in ("provider", "idempotency_key", "acceptance_criteria", "model", "effort"))
                or type(item.get("default_effort", False)) is not bool
                or (item.get("default_effort") and item.get("effort") is not None)
                or (item.get("timeout_seconds") is not None
                    and (type(item["timeout_seconds"]) is not int or not 0 < item["timeout_seconds"] <= MAX_SQLITE_INTEGER))):
            return None
        if version == 1 and ("model" in item or "default_effort" in item):
            return None
    try:
        team_dependencies(plan)
    except ValueError:
        return None
    return plan


class Availability(str, Enum):
    AVAILABLE = "available"
    LIMITED = "limited"
    EXHAUSTED = "exhausted"
    UNKNOWN = "unknown"
    AUTH_REQUIRED = "auth_required"
    OFFLINE = "offline"


class ErrorKind(str, Enum):
    NONE = "none"
    NO_CHANGES = "no_changes"
    QUOTA_EXHAUSTED = "quota_exhausted"
    POLICY_REFUSAL = "policy_refusal"
    PAID_API = "paid_api"
    AUTH_REQUIRED = "auth_required"
    NETWORK_ERROR = "network_error"
    TIMEOUT = "timeout"
    TOOL_ERROR = "tool_error"
    PROCESS_ERROR = "process_error"
    CANCELED = "canceled"


class ReplayBlockReason(str, Enum):
    QUOTA_AFTER_RESULT = "quota_after_result"


class CapabilitySupport(str, Enum):
    SUPPORTED = "supported"
    PARTIAL = "partial"
    UNSUPPORTED = "unsupported"


class RoutingPolicy(str, Enum):
    MAX_QUOTA = "MAX_QUOTA"
    SMART_ROUTING = "SMART_ROUTING"
    SUBSCRIPTION_ONLY = "SUBSCRIPTION_ONLY"
    FREE_ONLY = "FREE_ONLY"
    LOCAL_ONLY = "LOCAL_ONLY"
    MAX_QUALITY = "MAX_QUALITY"
    AUTO = "AUTO"

    def allows_billing_class(self, billing_class: str) -> bool:
        allowed = {
            RoutingPolicy.SUBSCRIPTION_ONLY: {"subscription"},
            RoutingPolicy.FREE_ONLY: {"free", "local"},
            RoutingPolicy.LOCAL_ONLY: {"local"},
            RoutingPolicy.AUTO: {"subscription", "free", "local"},
        }.get(self)
        return billing_class not in {"paid", "paid_api"} and (allowed is None or billing_class in allowed)


class QuotaModelType(str, Enum):
    SUBSCRIPTION = "subscription"
    SHORT_WINDOW = "short_window"
    WEEKLY_MONTHLY = "weekly_monthly"
    MODEL_BASED = "model_based"
    SHARED_POOL = "shared_pool"
    API_BUDGET = "api_budget"
    TOKEN_BASED = "token_based"
    LOCAL_CAPACITY = "local_capacity"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class AgentProfile:
    """Separates Agent (CLI/app), Provider, Model, Auth Profile, and shared Quota Pool."""

    profile_id: str
    agent: str
    provider: str
    model: str = "default"
    auth_profile: str = "default"
    quota_pool: str | None = None
    enabled: bool = True
    adapter_config: dict[str, Any] = field(default_factory=dict)

    @property
    def effective_quota_pool(self) -> str:
        """Default pool groups by provider + auth_profile unless explicitly overridden."""
        return self.quota_pool or f"{self.provider}:{self.auth_profile}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "agent": self.agent,
            "provider": self.provider,
            "model": self.model,
            "auth_profile": self.auth_profile,
            "quota_pool": self.effective_quota_pool,
            "enabled": self.enabled,
            "adapter_config": dict(self.adapter_config),
        }


@dataclass(frozen=True)
class QuotaWindow:
    name: str
    remaining_pct: float | None = None
    used: float | None = None
    limit: float | None = None
    unit: str = "percent"
    reset_at: str | None = None
    rejected: bool = False
    fresh_until: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "remaining_pct": self.remaining_pct,
            "used": self.used,
            "limit": self.limit,
            "unit": self.unit,
            "reset_at": self.reset_at,
            **({"rejected": True} if self.rejected else {}),
            **({"fresh_until": self.fresh_until} if self.fresh_until is not None else {}),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> QuotaWindow:
        if not isinstance(data.get("name"), str) or not isinstance(data.get("unit", "percent"), str):
            raise ValueError("Invalid quota window labels")
        for field_name in ("remaining_pct", "used", "limit"):
            value = data.get(field_name)
            if value is not None and (type(value) not in (int, float) or not math.isfinite(value)
                                      or value < 0 or (field_name == "remaining_pct" and value > 100)):
                raise ValueError("Invalid quota window value")
        if data.get("reset_at") is not None and parse_iso(data["reset_at"]) is None:
            raise ValueError("Invalid quota window reset")
        if type(data.get("rejected", False)) is not bool:
            raise ValueError("Invalid quota window rejection")
        if data.get("fresh_until") is not None and parse_iso(data["fresh_until"]) is None:
            raise ValueError("Invalid quota window freshness deadline")
        return cls(
            name=str(data["name"]),
            remaining_pct=data.get("remaining_pct"),
            used=data.get("used"),
            limit=data.get("limit"),
            unit=str(data.get("unit", "percent")),
            reset_at=data.get("reset_at"),
            rejected=data.get("rejected", False),
            fresh_until=data.get("fresh_until"),
        )


@dataclass(frozen=True)
class QuotaSnapshot:
    provider: str
    availability: Availability
    observed_at: str = field(default_factory=utc_now_iso)
    ttl_seconds: int = 300
    source: str = "probe"
    confidence: str = "low"  # high | medium | low | unknown
    account_scope: str = "default"
    model_scope: str = "default"
    quota_pool: str | None = None
    quota_model: QuotaModelType = QuotaModelType.UNKNOWN
    windows: tuple[QuotaWindow, ...] = ()
    retry_after_seconds: int | None = None
    error_message: str | None = None
    ordinary_usage_allowed: bool | None = None
    provider_denied: bool | None = None
    auth_profile: str | None = None
    subscription_plan: str | None = None
    fresh_until: str | None = None
    model_pools: dict[str, tuple[QuotaWindow, ...]] = field(default_factory=dict)
    seat_scope: str | None = field(default=None, repr=False)
    seat_scoped_denial: bool = field(default=False, repr=False)
    codex_included_meter: bool = field(default=False, repr=False)

    @property
    def has_provider_denial(self) -> bool:
        return self.ordinary_usage_allowed is False or self.provider_denied is True or (
            self.source.startswith("codex_app_server:") and self.availability == Availability.EXHAUSTED
            and bool(self.error_message)
        )

    @property
    def effective_quota_pool(self) -> str:
        return self.quota_pool or f"{self.provider}:{self.account_scope}"

    def is_fresh(self, now: datetime | None = None) -> bool:
        obs = parse_iso(self.observed_at)
        if obs is None:
            return False
        ref = now or datetime.now(timezone.utc)
        if self.source == "claude_statusline" and (deadline := parse_iso(self.fresh_until)) is not None:
            return (ref - obs).total_seconds() >= -60 and ref <= deadline
        return 0 <= (ref - obs).total_seconds() <= self.ttl_seconds

    def statusline_at(self, now: datetime) -> QuotaSnapshot:
        """Reevaluate cached passive observations as their windows expire."""
        if self.source != "claude_statusline":
            return self
        if not self.is_fresh(now):
            return replace(self, availability=Availability.UNKNOWN, confidence="unknown",
                           windows=(), retry_after_seconds=None)
        active = [(window, reset) for window in self.windows
                  if (reset := parse_iso(window.reset_at)) is not None and reset > now
                  and (window.fresh_until is None or (until := parse_iso(window.fresh_until)) is not None and now <= until)]
        exhausted_until = max((reset for window, reset in active if window.rejected or window.remaining_pct == 0),
                              default=None)
        availability = Availability.AVAILABLE if active else Availability.UNKNOWN
        retry = None
        if exhausted_until is not None:
            availability = Availability.EXHAUSTED
            retry = math.ceil((exhausted_until - now).total_seconds())
        confidence = ("unknown", "low", "medium")[min(len(active), 2)]
        return replace(self, availability=availability, windows=tuple(window for window, _ in active),
                       confidence=confidence, retry_after_seconds=retry)

    def has_occurred(self, now: datetime) -> bool:
        observed = parse_iso(self.observed_at)
        return observed is not None and observed <= now

    def bottleneck_remaining_pct(self) -> float | None:
        """Return the tightest known remaining percentage across active windows."""
        known = [w.remaining_pct for w in self.windows if w.remaining_pct is not None]
        if not known:
            return None
        return max(0.0, min(100.0, min(known)))

    def earliest_reset_at(self, *, after: datetime | None = None) -> datetime | None:
        times = [parse_iso(w.reset_at) for w in self.windows if w.reset_at]
        valid = [t for t in times if t is not None and (after is None or t > after)]
        return min(valid) if valid else None

    def to_dict(self, *, include_seat_scope: bool = False) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "availability": self.availability.value,
            "observed_at": self.observed_at,
            "ttl_seconds": self.ttl_seconds,
            "source": self.source,
            "confidence": self.confidence,
            "account_scope": self.account_scope,
            "model_scope": self.model_scope,
            "quota_pool": self.effective_quota_pool,
            "quota_model": self.quota_model.value,
            "windows": [w.to_dict() for w in self.windows],
            "retry_after_seconds": self.retry_after_seconds,
            "ordinary_usage_allowed": self.ordinary_usage_allowed,
            "provider_denied": self.provider_denied,
            "auth_profile": self.auth_profile,
            "subscription_plan": self.subscription_plan,
            "error_message": self.error_message,
            **({"seat_scope": self.seat_scope} if include_seat_scope and self.seat_scope is not None else {}),
            **({"seat_scoped_denial": True} if include_seat_scope and self.seat_scoped_denial else {}),
            **({"codex_included_meter": True} if include_seat_scope and self.codex_included_meter else {}),
            **({"fresh_until": self.fresh_until} if self.fresh_until is not None else {}),
            **({"model_pools": {key: [w.to_dict() for w in windows] for key, windows in self.model_pools.items()}}
               if self.model_pools else {}),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> QuotaSnapshot:
        observed = data.get("observed_at", utc_now_iso())
        ttl = data.get("ttl_seconds", 300)
        retry_after = data.get("retry_after_seconds")
        ordinary = data.get("ordinary_usage_allowed")
        denial = data.get("provider_denied")
        pool = data.get("quota_pool")
        deadline = data.get("fresh_until")
        seat_scope = data.get("seat_scope")
        seat_scoped_denial = data.get("seat_scoped_denial", False)
        codex_included_meter = data.get("codex_included_meter", False)
        model_pools = data.get("model_pools", {})
        if (parse_iso(observed) is None or (deadline is not None and parse_iso(deadline) is None)
                or type(ttl) is not int or ttl < 0
                or (retry_after is not None and (type(retry_after) is not int or retry_after < 0))
                or (ordinary is not None and type(ordinary) is not bool)
                or (denial is not None and type(denial) is not bool)
                or (pool is not None and not isinstance(pool, str))
                or type(seat_scoped_denial) is not bool or type(codex_included_meter) is not bool
                or (seat_scope is not None and (
                    not isinstance(seat_scope, str) or len(seat_scope) != 64
                    or any(c not in "0123456789abcdef" for c in seat_scope)
                ))
                or any(value is not None and (not isinstance(value, str) or not value)
                       for value in (data.get("auth_profile"), data.get("subscription_plan")))
                or any(not isinstance(data.get(key, "default"), str) or not data.get(key, "default")
                       for key in ("account_scope", "model_scope"))
                or not isinstance(data.get("windows", []), list)
                or not isinstance(model_pools, dict) or any(
                    not isinstance(windows, list) for windows in model_pools.values()
                )):
            raise ValueError("Invalid quota snapshot metadata")
        qm_raw = data.get("quota_model", QuotaModelType.UNKNOWN.value)
        try:
            qm = QuotaModelType(qm_raw)
        except ValueError:
            qm = QuotaModelType.UNKNOWN
        return cls(
            provider=str(data["provider"]),
            availability=Availability(data["availability"]),
            observed_at=observed,
            ttl_seconds=ttl,
            source=str(data.get("source", "probe")),
            confidence=str(data.get("confidence", "low")),
            account_scope=str(data.get("account_scope", "default")),
            model_scope=str(data.get("model_scope", "default")),
            quota_pool=data.get("quota_pool"),
            quota_model=qm,
            windows=tuple(QuotaWindow.from_dict(w) for w in data.get("windows", [])),
            retry_after_seconds=retry_after,
            ordinary_usage_allowed=ordinary,
            provider_denied=denial,
            auth_profile=data.get("auth_profile"),
            subscription_plan=data.get("subscription_plan"),
            fresh_until=deadline,
            model_pools={key: tuple(QuotaWindow.from_dict(w) for w in windows)
                         for key, windows in model_pools.items()},
            error_message=data.get("error_message"),
            seat_scope=seat_scope,
            seat_scoped_denial=seat_scoped_denial,
            codex_included_meter=codex_included_meter,
        )


@dataclass(frozen=True)
class ProactiveDecision:
    action: str  # unknown | ok | warn | soft_stop | prepare_handover | unavailable
    usable_pct: float | None
    raw_pct: float | None
    reserve_pct: float
    reason: str
    quota_limited: bool = False


@dataclass(frozen=True)
class RoutingDecision:
    selected_provider: str | None
    policy: RoutingPolicy
    reason: str
    estimated_comparison: bool
    confidence: str
    candidates: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class GitSnapshot:
    is_git_repo: bool
    repo_root: str | None = None
    branch: str | None = None
    head_sha: str | None = None
    is_dirty: bool = False
    dirty_files: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "is_git_repo": self.is_git_repo,
            "repo_root": self.repo_root,
            "branch": self.branch,
            "head_sha": self.head_sha,
            "is_dirty": self.is_dirty,
            "dirty_files": list(self.dirty_files),
        }


@dataclass
class ProjectRecord:
    project_id: str
    name: str
    canonical_path: str
    allowed_providers: list[str]
    auto_failover: bool
    auto_resume: bool
    routing_policy: str
    quota_reserves: dict[str, float]
    created_at: str
    updated_at: str
    workspace_type: WorkspaceType = WorkspaceType.DEVELOPMENT
    max_parallel_workers: int | None = None
    guardian_enabled: bool = False
    internal_workspace: bool = False
    provider_grants: dict[str, str] = field(default_factory=dict, repr=False)


@dataclass
class SessionRecord:
    session_id: str
    project_id: str
    provider: str
    role: Role
    mode: Mode
    parent_session_id: str | None
    delegation_depth: int
    fencing_token: int
    status: str  # active | handed_over | completed | failed | canceled
    pid: int | None
    created_at: str
    updated_at: str
    permission_scope: PermissionScope = PermissionScope.READ_ONLY


@dataclass
class LeaseRecord:
    project_id: str
    session_id: str
    provider: str
    fencing_token: int
    pid: int | None
    acquired_at: str
    expires_at: str | None
    active: bool
    owner_pid: int | None = None
    owner_start_id: str | None = None
    child_pid: int | None = None
    heartbeat_at: str | None = None


@dataclass
class TaskRecord:
    task_id: str
    project_id: str
    session_id: str
    parent_task_id: str | None
    director_provider: str
    assigned_provider: str
    role: Role
    mode: Mode
    priority: TaskPriority
    permission_scope: PermissionScope
    description: str
    acceptance_criteria: str
    working_dir: str
    status: TaskStatus
    idempotency_key: str
    timeout_seconds: int
    retry_budget: int
    retry_count: int
    has_external_side_effects: bool
    next_retry_at: str | None
    result_summary: str | None
    error_kind: ErrorKind
    error_message: str | None
    worktree_path: str | None
    created_at: str
    updated_at: str
    cancel_requested: bool = False
    execution_spec: dict[str, Any] | None = None
    idempotent: bool = False
    mandatory: bool = True
    deliverable_path: str | None = None
    account_switch: dict[str, str] | None = None


@dataclass
class CheckpointRecord:
    checkpoint_id: str
    project_id: str
    session_id: str
    task_id: str | None
    director_provider: str
    workers: list[str]
    summary: str
    completed_items: list[str]
    pending_items: list[str]
    decisions: list[str]
    test_evidence: list[str]
    failed_attempts: list[str]
    open_issues: list[str]
    next_step: str
    git_snapshot: dict[str, Any]
    created_at: str
