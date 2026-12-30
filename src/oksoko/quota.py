"""Quota normalization, shared Quota Pool deduplication, MAX_QUOTA routing with Quota Reserve, and Proactive Handover."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from itertools import combinations
from typing import Any, Iterator

from oksoko.adapters.base import AdapterCapabilities
from oksoko.config import GlobalConfig
from oksoko.smart_routing import CandidateEvidence, best_evidence
from oksoko.models import (
    Availability,
    ProactiveDecision,
    QuotaSnapshot,
    QuotaWindow,
    RoutingDecision,
    RoutingPolicy,
    TaskPriority,
    parse_iso,
)


def quota_identity(snapshot: QuotaSnapshot) -> tuple[str, str, str, str, str, str | None] | None:
    """Return an explicit account and registered profile scope suitable for recovery."""
    account = snapshot.account_scope
    if (
        account in ("", "default", "unknown") or not snapshot.auth_profile or snapshot.model_scope == "unknown"
        or (snapshot.source.startswith("codex_app_server:") and not account.startswith("codex:"))
    ):
        return None
    return (snapshot.provider, snapshot.auth_profile, account, snapshot.model_scope,
            snapshot.effective_quota_pool, snapshot.seat_scope)


def _quota_hold(snapshot: QuotaSnapshot) -> bool:
    return snapshot.availability == Availability.EXHAUSTED or snapshot.has_provider_denial


def _admission_observation(snapshot: QuotaSnapshot, now: datetime) -> bool:
    observed = parse_iso(snapshot.observed_at)
    return observed is not None and (
        observed <= now or _quota_hold(snapshot) or (snapshot.source == "claude_statusline" and snapshot.is_fresh(now))
    )


def observed_account(snapshot: QuotaSnapshot | None) -> str | None:
    if snapshot is None or snapshot.account_scope in {"", "default", "unknown"}:
        return None
    return snapshot.account_scope


def _pool_readings(
    snapshots: dict[str, QuotaSnapshot], pools: dict[str, str], now: datetime,
) -> Iterator[tuple[str, str, QuotaSnapshot]]:
    for name, snapshot in snapshots.items():
        yield name, pools.get(name) or snapshot.effective_quota_pool, snapshot
        if snapshot.source != "agy /usage" or snapshot.confidence != "high" or not snapshot.is_fresh(now):
            continue
        for pool, windows in snapshot.model_pools.items():
            if pool != snapshot.effective_quota_pool and windows:
                availability = (Availability.EXHAUSTED if any(w.remaining_pct == 0 for w in windows)
                                else Availability.AVAILABLE)
                yield name, pool, replace(snapshot, quota_pool=pool, windows=windows, availability=availability)


def _independent_seat_windows(left: QuotaSnapshot, right: QuotaSnapshot, now: datetime) -> bool:
    if (not left.seat_scope or not right.seat_scope or left.seat_scope == right.seat_scope
            or left.availability not in (Availability.AVAILABLE, Availability.EXHAUSTED)
            or right.availability not in (Availability.AVAILABLE, Availability.EXHAUSTED)
            or (left.has_provider_denial and not left.seat_scoped_denial)
            or (right.has_provider_denial and not right.seat_scoped_denial)
            or not left.is_fresh(now) or not right.is_fresh(now)):
        return False

    def active_resets(snapshot: QuotaSnapshot) -> dict[str, datetime]:
        counts = Counter(window.name for window in snapshot.windows)
        return {
            window.name: reset for window in snapshot.windows
            if counts[window.name] == 1 and type(window.remaining_pct) in (int, float)
            and 0 <= window.remaining_pct <= 100
            and (reset := parse_iso(window.reset_at)) is not None and reset > now
        }

    a, b = active_resets(left), active_resets(right)
    independent = {name for name in a.keys() & b.keys() if abs(a[name] - b[name]) > timedelta(minutes=1)}
    # Business included usage belongs to each member. Explicit provider permission
    # for included usage and a material difference in fresh weekly readings can
    # identify separate allowances even when their reset times nearly coincide.
    # This evidence cannot isolate a workspace or provider denial.
    if "7d" in a.keys() & b.keys() and all(
        snap.source == "codex_app_server:account/rateLimits/read"
        and snap.confidence == "high"
        and snap.subscription_plan in ("team", "business")
        and snap.codex_included_meter
        and snap.model_scope == "default"
        and snap.ordinary_usage_allowed is True
        and not snap.has_provider_denial
        for snap in (left, right)
    ):
        left_time, right_time = parse_iso(left.observed_at), parse_iso(right.observed_at)
        if left_time is not None and right_time is not None and abs(left_time - right_time) <= timedelta(minutes=1):
            weekly = [next(w.remaining_pct for w in snap.windows if w.name == "7d") for snap in (left, right)]
            if abs(weekly[0] - weekly[1]) >= 5.0:
                independent.add("7d")
    # A denial with no attributable exhausted window is ambiguous. A distinct weekly
    # reset also cannot isolate an exhaustion in a potentially shared five-hour window.
    for snapshot in (left, right):
        exhausted = {window.name for window in snapshot.windows if window.remaining_pct == 0}
        if snapshot.availability == Availability.EXHAUSTED and not exhausted:
            return False
        if exhausted - independent:
            return False
    return bool(independent)


def quota_pool_aliases(
    snapshots: dict[str, QuotaSnapshot], pools: dict[str, str], now: datetime,
    agent_families: dict[str, str] | None = None,
) -> dict[str, str]:
    """Coalesce configured pools within one agent family that share an observed account."""
    links: dict[str, str] = {}
    accounts: dict[tuple[str, str, str], list[tuple[str, QuotaSnapshot]]] = {}

    def root(pool: str) -> str:
        while pool in links:
            pool = links[pool]
        return pool

    for name, pool, snap in _pool_readings(snapshots, pools, now):
        account = observed_account(snap)
        if account is None or not _admission_observation(snap, now):
            continue
        family = (agent_families or {}).get(name) or pool.partition(":")[0]
        # Antigravity's model groups have independent counters within every account.
        group = ""
        if family == "agy" and snap.effective_quota_pool in snap.model_pools:
            group = snap.effective_quota_pool.split(":", 2)[-1]
        key = (family, account, group)
        accounts.setdefault(key, []).append((pool, snap.statusline_at(now)))
    for members in accounts.values():
        for (pool, snap), (other_pool, other) in combinations(members, 2):
            source, peer = sorted((root(pool), root(other_pool)))
            if source != peer and not _independent_seat_windows(snap, other, now):
                links[peer] = source
    return {pool: root(pool) for pool in links}


def history_quota_pool(
    probed_name: str, probed: QuotaSnapshot, snapshots: dict[str, QuotaSnapshot],
    pools: dict[str, str], now: datetime, agent_families: dict[str, str] | None = None,
) -> str:
    """Pool label for quota_history telemetry (never used for routing or admission).

    A stored peer snapshot that went stale cannot prove its window is shared, and a
    distinct non-empty seat_scope marks an independent seat. Such peers are excluded
    so a fresh seat reading is not attributed to a stale peer's pool. Peers with the
    same or a missing seat_scope, and fresh peers, keep the normal coalescing rules.
    """
    observations = {
        name: value for name, value in snapshots.items()
        if name == probed_name or not (
            probed.seat_scope and value.seat_scope and value.seat_scope != probed.seat_scope
            and not value.is_fresh(now)
        )
    }
    observations[probed_name] = probed
    aliases = quota_pool_aliases(observations, pools, now, agent_families)
    pool = probed.effective_quota_pool
    return aliases.get(pool, pool)


def stale_codex_seat_peers(
    exhausted_pools: set[str], snapshots: dict[str, QuotaSnapshot], pools: dict[str, str],
    now: datetime, agent_families: dict[str, str],
) -> list[str]:
    """Find stale Codex readings that may be masking independent seats."""
    aliases = quota_pool_aliases(snapshots, pools, now, agent_families)
    merged_exhausted = exhausted_pools.intersection(aliases.values())
    accounts: dict[tuple[str, str], list[tuple[str, QuotaSnapshot]]] = {}
    for name, snap in snapshots.items():
        if (agent_families.get(name) != "codex" or not snap.seat_scope
                or not (account := observed_account(snap)) or not _admission_observation(snap, now)):
            continue
        pool = pools.get(name) or snap.effective_quota_pool
        shared = aliases.get(pool, pool)
        if shared in merged_exhausted:
            accounts.setdefault((shared, account), []).append((name, snap))
    return sorted(
        name for members in accounts.values()
        if len({snap.seat_scope for _, snap in members}) > 1
        for name, snap in members if not snap.is_fresh(now)
    )


def _codex_conflict_windows(
    snapshots: dict[str, QuotaSnapshot], now: datetime, visible_profiles: set[str],
) -> list[dict[str, Any]]:
    """Compare active windows of the same name within each observed Codex account."""
    windows: dict[tuple[str, str], list[tuple[str, QuotaWindow]]] = {}
    for profile, snap in snapshots.items():
        counts = Counter(window.name for window in snap.windows)
        for window in snap.windows:
            if counts[window.name] != 1 or window.remaining_pct is None:
                continue
            reset = parse_iso(window.reset_at)
            if reset is not None and reset <= now:
                continue
            windows.setdefault((snap.account_scope, window.name), []).append((profile, window))

    conflicts = []
    for (_, name), readings in windows.items():
        if len(readings) < 2:
            continue
        percentages = [window.remaining_pct for _, window in readings]
        resets = [reset for _, window in readings if (reset := parse_iso(window.reset_at)) is not None]
        # Ignore rounding and short sampling drift. These thresholds affect reporting only.
        balance_differs = max(percentages) - min(percentages) >= 5.0
        reset_differs = len(resets) > 1 and max(resets) - min(resets) > timedelta(minutes=1)
        if not (balance_differs or reset_differs):
            continue
        evidence = [
            {"profile": profile, "remaining_pct": window.remaining_pct, "reset_at": window.reset_at}
            for profile, window in readings if profile in visible_profiles
        ]
        if evidence:
            conflict = {"name": name, "observations": evidence}
            seats = {snapshots[profile].seat_scope for profile, _ in readings}
            if len(seats - {None, ""}) > 1:
                conflict["seat_scope_unverified"] = True
            conflicts.append(conflict)
    return conflicts


def _no_eligible_reason(candidates: list[dict[str, Any]]) -> str:
    """Explain a refusal with the reason recorded for every allowed agent."""
    if not candidates:
        return "No eligible agent available: no agent is allowed for this project or task."
    details = "; ".join(
        f"{c['provider']}: {c.get('note') or c.get('status') or 'unknown'}" for c in candidates
    )
    return f"No eligible agent available ({details})."


def clock_skew_suspected(snapshots: list[QuotaSnapshot], now: datetime | None = None) -> bool:
    reference = now or datetime.now(timezone.utc)
    return any((timestamp - reference).total_seconds() > 300
               for snap in snapshots if (timestamp := parse_iso(snap.observed_at)) is not None)


def _runtime_hold_reset(snapshot: QuotaSnapshot) -> datetime | None:
    resets = [parse_iso(window.reset_at) for window in snapshot.windows if window.remaining_pct == 0]
    if resets and all(reset is not None for reset in resets):
        return max(reset for reset in resets if reset is not None)
    return None


def merge_quota_observation(
    current: QuotaSnapshot | None, probed: QuotaSnapshot, now: datetime,
) -> QuotaSnapshot:
    """Replace a hold only with evidence at least as authoritative as the hold."""
    observed = parse_iso(probed.observed_at)
    passive_probe = probed.source == "claude_statusline" and probed.is_fresh(now)
    if observed is None or (observed > now and not passive_probe):
        return current or QuotaSnapshot(probed.provider, Availability.UNKNOWN, source="invalid_probe")
    probed = probed.statusline_at(now)
    if current is None:
        return probed
    if (current.account_scope.startswith("codex:") and current.seat_scope
            and not observed_account(probed)
            and probed.availability in (Availability.UNKNOWN, Availability.OFFLINE, Availability.AUTH_REQUIRED)):
        # A failed probe cannot separate this seat from its previously observed workspace.
        # Without verified windows it also cannot establish seat independence.
        probed = replace(probed, account_scope=current.account_scope, seat_scope=current.seat_scope, windows=(),
                         auth_profile=probed.auth_profile or current.auth_profile)
    if current.source == "adapter_fault_isolated" and probed.source != "adapter_fault_isolated":
        # A probe fault carries no quota evidence; any working probe ends it, even one whose
        # passive reading predates the fault (otherwise the provider stays offline forever).
        return probed
    if current.source.startswith("claude_statusline"):
        # The latest file read or discovery failure supersedes passive data.
        if probed.source.startswith("claude_statusline") or probed.source in ("discovery", "adapter_fault_isolated"):
            if (probed.source == "claude_statusline" and current.observed_at == probed.observed_at
                    and current.account_scope.startswith("claude:")
                    and (current.account_scope, current.seat_scope) != (probed.account_scope, probed.seat_scope)):
                # A profile can reauthenticate while its previous session's reading is still on disk.
                return replace(probed, account_scope=current.account_scope, seat_scope=None)
            return probed
        if probed.source == "runtime_error_signal" and probed.availability == Availability.EXHAUSTED:
            return probed
    if (current.source == "runtime_error_signal" and current.availability == Availability.EXHAUSTED
            and not current.has_provider_denial and passive_probe
            and current.auth_profile == probed.auth_profile
            and current.effective_quota_pool == probed.effective_quota_pool
            and not probed.has_provider_denial
            and (reset := _runtime_hold_reset(current)) is not None and reset <= now):
        return probed
    current = current.statusline_at(now)
    current_observed = parse_iso(current.observed_at)
    if current_observed is None or (current_observed > now and not _quota_hold(current)):
        return probed
    registry_was_offline = current.source == "registry" and current.availability == Availability.OFFLINE
    if (current_observed <= now and observed < current_observed
            and not (registry_was_offline and probed.is_fresh(now))
            and not (current.source == "discovery" and probed.source == "claude_statusline")):
        return current
    if probed.source == "agy /usage" and not current.has_provider_denial:
        # Match holds by auth profile and group, or by the requested model when its group is unknown.
        if not _quota_hold(current):
            return probed
        groups_bound = (current.effective_quota_pool in current.model_pools
                        and probed.confidence == "high" and probed.effective_quota_pool in probed.model_pools)
        same_scope = (current.effective_quota_pool == probed.effective_quota_pool if groups_bound
                      else current.model_scope == probed.model_scope)
        if current.auth_profile != probed.auth_profile or not same_scope:
            return probed
        if ((observed_account(current) and observed_account(current) != observed_account(probed))
                or (current.seat_scope and current.seat_scope != probed.seat_scope)):
            return current
        if probed.availability == Availability.EXHAUSTED:
            return probed
        resets = [parse_iso(window.reset_at) for window in current.windows if window.remaining_pct == 0]
        if any(reset is not None and reset > now for reset in resets):
            return replace(current, model_scope=probed.model_scope)
        if (probed.availability == Availability.AVAILABLE
                or (current.source == "runtime_error_signal" and probed.availability == Availability.UNKNOWN
                    and resets and all(reset is not None and reset <= now for reset in resets))):
            return probed
        return current
    if _quota_hold(current):
        identity, new_identity = quota_identity(current), quota_identity(probed)
        same_identity = identity is not None and new_identity is not None and (
            identity == new_identity or (identity[-1] is None and identity[:-1] == new_identity[:-1])
        )
        same_source = current.source == probed.source
        if probed.has_provider_denial:
            if current.has_provider_denial:
                return probed if same_identity and same_source else current
            if same_identity:
                return probed
            # Preserve the prior hold's scope and the provider prohibition when
            # a single profile has conflicting identities.
            return replace(current, account_scope="unknown", seat_scope=None, seat_scoped_denial=False,
                           ordinary_usage_allowed=False, provider_denied=True)
        if probed.availability == Availability.EXHAUSTED:
            if (same_identity and not current.has_provider_denial
                    and current.source.startswith("codex_app_server:") and current.bottleneck_remaining_pct() == 0
                    and probed.source == "runtime_error_signal"):
                # Preserve the hold without treating its new timestamp as a new
                # reading of the included-usage counter.
                return replace(current, observed_at=probed.observed_at, codex_included_meter=False)
            # A newer rejection may extend a known hold. It cannot erase a stronger denial.
            if same_identity and not current.has_provider_denial and (
                same_source or probed.source == "runtime_error_signal"
            ):
                return probed
            return current
        affirmative = (
            same_identity and probed.confidence == "high" and probed.availability == Availability.AVAILABLE
            and probed.is_fresh(now) and (probed.bottleneck_remaining_pct() or 0) > 0
        )
        if (current.source == "runtime_error_signal" and probed.source.startswith("codex_app_server:")
                and current.auth_profile == probed.auth_profile
                and current.effective_quota_pool == probed.effective_quota_pool
                and observed_account(current) in (None, observed_account(probed))
                and current.seat_scope in (None, probed.seat_scope)
                and (reset := _runtime_hold_reset(current)) is not None and reset <= observed <= now
                and probed.confidence == "high" and probed.availability == Availability.AVAILABLE
                and probed.is_fresh(now) and (probed.bottleneck_remaining_pct() or 0) > 0
                and probed.ordinary_usage_allowed is True and not probed.has_provider_denial):
            # A runtime hold loses its account, or keeps a denial flag, when it merges with a
            # conflicting reading. Once it has reset, the provider's explicit permission for the
            # same profile and pool ends it.
            return probed
        if current.has_provider_denial:
            return probed if affirmative and same_source and probed.ordinary_usage_allowed is True else current
        if current.source.startswith("codex_app_server:"):
            affirmative = affirmative and same_source and (
                probed.ordinary_usage_allowed is True or current.bottleneck_remaining_pct() == 0
            )
        elif current.source == "runtime_error_signal":
            if probed.source.startswith("codex_app_server:"):
                # Personal Codex plans report no permission flag, so an elapsed hold ends on a fresh reading.
                reset = _runtime_hold_reset(current)
                elapsed = identity == new_identity and reset is not None and reset <= observed <= now
                personal = (probed.subscription_plan in ("free", "go", "plus", "pro")
                            and probed.seat_scope is None)
                affirmative = affirmative and (probed.ordinary_usage_allowed is True
                                               or (elapsed and personal and probed.ordinary_usage_allowed is None))
        else:
            affirmative = affirmative and same_source
        return probed if affirmative else current
    if (probed.availability == Availability.UNKNOWN and current.is_fresh(now)
            and current.bottleneck_remaining_pct() is not None):
        return current
    return probed


class QuotaRouter:
    """Deterministic, transparent, pool-aware and capability-aware quota router."""

    def __init__(self, config: GlobalConfig) -> None:
        self.config = config

    def effective_reserve_pct(
        self, provider: str, project_reserves: dict[str, float] | None = None
    ) -> float:
        if project_reserves and provider in project_reserves:
            return max(0.0, min(95.0, float(project_reserves[provider])))
        return max(0.0, min(95.0, float(self.config.quota_reserves.get(provider, 0.0))))

    @staticmethod
    def _pool_capacity(snapshots: dict[str, QuotaSnapshot], pool_map: dict[str, str],
                       aliases: dict[str, str], now: datetime, *,
                       active_windows_only: bool = False) -> tuple[set[str], dict[str, float]]:
        exhausted: set[str] = set()
        capacity: dict[str, float] = {}
        for _, base_pool, snap in _pool_readings(snapshots, pool_map, now):
            snap = snap.statusline_at(now)
            if not _admission_observation(snap, now):
                continue
            pool = aliases.get(base_pool, base_pool)
            if _quota_hold(snap):
                reported_pool = snap.effective_quota_pool
                exhausted.update((pool, aliases.get(reported_pool, reported_pool)))
            elif (snap.quota_pool is None or base_pool == snap.effective_quota_pool) and snap.is_fresh(now):
                if active_windows_only:
                    raw = min((window.remaining_pct for window in snap.windows
                               if type(window.remaining_pct) in (int, float)
                               and 0 <= window.remaining_pct <= 100
                               and (window.reset_at is None or (
                                   (reset := parse_iso(window.reset_at)) is not None and reset > now
                               ))), default=None)
                else:
                    raw = snap.bottleneck_remaining_pct()
                if raw is not None:
                    capacity[pool] = min(capacity.get(pool, raw), raw)
        return exhausted, capacity

    def _usable_capacity(self, raw: float | None, priority: TaskPriority, reserve: float) -> float | None:
        if raw is None or priority == TaskPriority.CRITICAL:
            return raw
        if self.config.hard_quota_threshold_pct is not None:
            # Preserve equality at a decimal cutoff after subtracting the reserve.
            return max(0.0, float(Decimal(str(raw)) - Decimal(str(reserve))))
        return max(0.0, raw - reserve)

    def _hard_threshold_denial(self, usable: float | None) -> tuple[str, str] | None:
        threshold = self.config.hard_quota_threshold_pct
        if threshold is None:
            return None
        if usable is None:
            return ("hard_quota_unknown", f"Hard quota threshold ({threshold:g}%) requires fresh quota telemetry")
        if usable < threshold:
            return ("hard_quota_threshold", f"Usable capacity {usable:g}% is below hard quota threshold {threshold:g}%")
        return None

    def compute_usable_pct(
        self, snapshot: QuotaSnapshot, *, priority: TaskPriority, reserve_pct: float, now: datetime | None = None,
    ) -> tuple[float | None, float | None, bool]:
        """Return (usable_pct, raw_bottleneck_pct, is_fresh_known)."""
        now = now or datetime.now(timezone.utc)
        snapshot = snapshot.statusline_at(now)
        raw = snapshot.bottleneck_remaining_pct() if snapshot.is_fresh(now) else None
        return self._usable_capacity(raw, priority, reserve_pct), raw, raw is not None

    def summarize_quota_pools(
        self,
        *,
        providers: list[str],
        snapshots: dict[str, QuotaSnapshot],
        quota_pools: dict[str, str] | None = None,
        agent_families: dict[str, str] | None = None,
        now: datetime | None = None,
        visible_profiles: set[str] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Deduplicate shared quota pools so sibling profiles never double-count capacity."""
        ref_now = now or datetime.now(timezone.utc)
        pool_map = quota_pools or {}
        aliases = quota_pool_aliases(snapshots, pool_map, ref_now, agent_families)
        exhausted_pools, capacity = self._pool_capacity(snapshots, pool_map, aliases, ref_now)
        pools: dict[str, dict[str, Any]] = {}
        codex_observations: dict[str, dict[str, QuotaSnapshot]] = {}
        if visible_profiles is None:
            visible_profiles = set(providers)

        def pool_entry(pool_id: str) -> dict[str, Any]:
            return pools.setdefault(pool_id, {
                "quota_pool": pool_id,
                "members": [],
                "availability": Availability.UNKNOWN.value,
                "bottleneck_remaining_pct": None,
                "fresh": False,
                "independent_capacity_units": 1,
            })

        for prov in providers:
            snap = snapshots.get(prov)
            if snap is not None:
                snap = snap.statusline_at(ref_now)
            base_pool = (
                pool_map.get(prov)
                or (snap.effective_quota_pool if snap else f"{prov}:default")
            )
            pool_id = aliases.get(base_pool, base_pool)
            entry = pool_entry(pool_id)
            entry["members"].append(prov)
            if snap is None or not _admission_observation(snap, ref_now):
                continue
            # Worst/tightest status wins within a shared pool (exhausted/auth/offline overrides available).
            rank = {
                Availability.EXHAUSTED.value: 5,
                Availability.AUTH_REQUIRED.value: 4,
                Availability.OFFLINE.value: 3,
                Availability.LIMITED.value: 2,
                Availability.AVAILABLE.value: 1,
                Availability.UNKNOWN.value: 0,
            }
            availability = Availability.EXHAUSTED if snap.has_provider_denial else snap.availability
            pool_matches = snap.quota_pool is None or base_pool == snap.effective_quota_pool
            fresh = snap.is_fresh(ref_now)
            if (pool_matches and fresh and snap.confidence == "high"
                    and snap.source == "codex_app_server:account/rateLimits/read"
                    and snap.account_scope.startswith("codex:")):
                codex_observations.setdefault(pool_id, {})[prov] = snap
            if availability == Availability.EXHAUSTED:
                entry["availability"] = Availability.EXHAUSTED.value
                entry["bottleneck_remaining_pct"] = 0.0
                continue
            if not pool_matches:
                continue
            if rank[availability.value] > rank[entry["availability"]]:
                entry["availability"] = availability.value
            if fresh:
                entry["fresh"] = True
                raw = snap.bottleneck_remaining_pct()
                if raw is not None:
                    cur = entry["bottleneck_remaining_pct"]
                    entry["bottleneck_remaining_pct"] = raw if cur is None else min(cur, raw)
        for prov, base_pool, snap in _pool_readings(snapshots, pool_map, ref_now):
            if prov not in visible_profiles or base_pool not in snap.model_pools:
                continue
            entry = pool_entry(aliases.get(base_pool, base_pool))
            if prov not in entry["members"]:
                entry["members"].append(prov)
        for pool_id, entry in pools.items():
            if pool_id in exhausted_pools:
                entry["availability"] = Availability.EXHAUSTED.value
                entry["bottleneck_remaining_pct"] = 0.0
            elif pool_id in capacity:
                entry["bottleneck_remaining_pct"] = capacity[pool_id]
                if entry["availability"] == Availability.UNKNOWN.value:
                    entry["availability"] = Availability.AVAILABLE.value
                entry["fresh"] = True
            if pool_id in codex_observations:
                conflicts = _codex_conflict_windows(codex_observations[pool_id], ref_now, visible_profiles)
                if conflicts:
                    seat_scope_unverified = any(window.get("seat_scope_unverified") for window in conflicts)
                    entry["observation_conflict"] = {
                        "message": (
                            "Codex quota observation conflict across distinct seats. "
                            "Separate quota pools could not be verified. "
                            "Routing groups the readings and applies reserves and quota holds."
                            if seat_scope_unverified else
                            "Codex quota observation conflict for the same observed account. "
                            "Routing uses the lowest shared reading, subject to reserves and quota holds."
                        ),
                        "windows": conflicts,
                    }
        return pools

    def evaluate_proactive_handover(
        self,
        provider: str,
        snapshot: QuotaSnapshot | None = None,
        *,
        snapshots: dict[str, QuotaSnapshot] | None = None,
        quota_pools: dict[str, str] | None = None,
        agent_families: dict[str, str] | None = None,
        priority: TaskPriority = TaskPriority.NORMAL,
        project_reserves: dict[str, float] | None = None,
        now: datetime | None = None,
    ) -> ProactiveDecision:
        """Evaluate the same pool capacity used by dispatch admission."""
        ref_now = now or datetime.now(timezone.utc)
        pool_map = quota_pools or {}
        observations = dict(snapshots or {})
        if snapshot is not None:
            observations[provider] = snapshot
        own = observations.get(provider)
        pool = pool_map.get(provider) or (own.effective_quota_pool if own else f"{provider}:default")
        aliases = quota_pool_aliases(observations, pool_map, ref_now, agent_families)
        pool = aliases.get(pool, pool)
        reserve = self.effective_reserve_pct(provider, project_reserves)
        exhausted, capacity = self._pool_capacity(
            observations, pool_map, aliases, ref_now,
            active_windows_only=self.config.hard_quota_threshold_pct is not None,
        )
        if pool in exhausted:
            return ProactiveDecision("unavailable", 0.0, 0.0, reserve, f"Quota pool {pool} is exhausted",
                                     quota_limited=True)
        if own and own.has_occurred(ref_now) and own.availability in (Availability.AUTH_REQUIRED, Availability.OFFLINE):
            return ProactiveDecision("unavailable", 0.0, 0.0, reserve, f"Provider {provider} is {own.availability.value}")

        raw = capacity.get(pool)
        usable = self._usable_capacity(raw, priority, reserve)
        if denial := self._hard_threshold_denial(usable):
            return ProactiveDecision("unavailable", usable, raw, reserve, denial[1], quota_limited=True)
        if usable is None:
            return ProactiveDecision(
                "unknown", None, None, reserve, "Quota telemetry is unknown or stale; using reactive checkpoint mode",
            )

        if usable <= self.config.proactive_handover_pct:
            return ProactiveDecision(
                action="prepare_handover",
                usable_pct=usable,
                raw_pct=raw,
                reserve_pct=reserve,
                reason=(
                    f"Usable capacity {usable:.1f}% (raw {raw:.1f}%, reserve {reserve:.1f}%) "
                    f"<= handover threshold {self.config.proactive_handover_pct:.1f}%"
                ),
                quota_limited=True,
            )
        if usable <= self.config.proactive_soft_stop_pct:
            return ProactiveDecision(
                action="soft_stop",
                usable_pct=usable,
                raw_pct=raw,
                reserve_pct=reserve,
                reason=(
                    f"Advisory low-quota warning: usable capacity {usable:.1f}% "
                    f"(raw {raw:.1f}%, reserve {reserve:.1f}%) reached the "
                    f"{self.config.proactive_soft_stop_pct:.1f}% warning threshold. "
                    "Quota reserves and holds govern admission."
                ),
            )
        if usable <= self.config.proactive_warn_pct:
            return ProactiveDecision(
                action="warn",
                usable_pct=usable,
                raw_pct=raw,
                reserve_pct=reserve,
                reason=(
                    f"Advisory quota warning: usable capacity {usable:.1f}% "
                    f"(raw {raw:.1f}%, reserve {reserve:.1f}%) reached the "
                    f"{self.config.proactive_warn_pct:.1f}% warning threshold."
                ),
            )
        return ProactiveDecision(
            action="ok",
            usable_pct=usable,
            raw_pct=raw,
            reserve_pct=reserve,
            reason=f"Usable capacity {usable:.1f}% is healthy",
        )

    def select_provider(
        self,
        *,
        allowed_providers: list[str],
        available_adapters: set[str],
        snapshots: dict[str, QuotaSnapshot],
        active_loads: dict[str, int] | None = None,
        preferred_providers: set[str] | None = None,
        saved_agent: str | None = None,
        priority: TaskPriority = TaskPriority.NORMAL,
        project_reserves: dict[str, float] | None = None,
        exclude_providers: set[str] | None = None,
        exclude_quota_pools: set[str] | None = None,
        quota_pools: dict[str, str] | None = None,
        capabilities_map: dict[str, AdapterCapabilities] | None = None,
        required_capabilities: set[str] | None = None,
        enabled_adapters: set[str] | None = None,
        discovery_only: dict[str, str] | None = None,
        billing_denials: dict[str, tuple[str, str]] | None = None,
        billing_classes: dict[str, str] | None = None,
        model_denials: dict[str, str] | None = None,
        selection_denials: dict[str, tuple[str, str]] | None = None,
        performance: dict[str, tuple[float, float, int]] | None = None,
        smart_choices: dict[str, CandidateEvidence] | None = None,
        agent_families: dict[str, str] | None = None,
        policy: RoutingPolicy = RoutingPolicy.MAX_QUOTA,
        now: datetime | None = None,
    ) -> RoutingDecision:
        """Select only among candidates that pass routing policy and admission."""
        policy = RoutingPolicy(policy)
        ref_now = now or datetime.now(timezone.utc)
        snapshots = {provider: snap.statusline_at(ref_now) for provider, snap in snapshots.items()
                     if _admission_observation(snap, ref_now)}
        loads = active_loads or {}
        excluded = exclude_providers or set()
        pool_map = quota_pools or {}
        aliases = quota_pool_aliases(snapshots, pool_map, ref_now, agent_families)
        excluded_pools = {aliases.get(pool, pool) for pool in (exclude_quota_pools or ())}
        caps_map = capabilities_map or {}
        req_caps = required_capabilities or set()
        priority_order = {p: idx for idx, p in enumerate(self.config.provider_priority)}

        exhausted_pools, pool_min_raw = self._pool_capacity(
            snapshots, pool_map, aliases, ref_now,
            active_windows_only=self.config.hard_quota_threshold_pct is not None,
        )

        known_candidates: list[dict[str, Any]] = []
        unknown_candidates: list[dict[str, Any]] = []
        report_candidates: list[dict[str, Any]] = []

        for provider in allowed_providers:
            snap = snapshots.get(provider)
            billing_class = (billing_classes or {}).get(provider, "unknown")
            pool_id = pool_map.get(provider) or (
                snap.effective_quota_pool if snap else f"{provider}:default"
            )
            pool_id = aliases.get(pool_id, pool_id)
            entry: dict[str, Any] = {
                "provider": provider,
                "billing_class": billing_class,
                "account_scope_hash": (
                    sha256(snap.account_scope.encode()).hexdigest()
                    if snap and snap.account_scope not in {"", "default", "unknown"} else None
                ),
                "model_effort_compatible": provider not in (model_denials or {}),
                "quota_pool": pool_id,
                "eligible": False,
                "usable_pct": None,
                "raw_pct": None,
                "reserve_pct": self.effective_reserve_pct(provider, project_reserves),
                "load": loads.get(provider, 0),
                "reset_at": None,
                "status": "unknown",
                "note": "",
            }
            if enabled_adapters is not None and provider not in enabled_adapters:
                entry["status"] = "disabled"
                entry["note"] = "adapter is disabled"
                report_candidates.append(entry)
                continue
            if model_denials and provider in model_denials:
                entry["status"] = "incompatible_model_effort"
                entry["note"] = model_denials[provider]
                report_candidates.append(entry)
                continue
            if billing_denials and provider in billing_denials and billing_denials[provider][0] == "paid_session":
                entry["status"], entry["note"] = billing_denials[provider]
                report_candidates.append(entry)
                continue
            if not policy.allows_billing_class(billing_class):
                entry["status"] = "policy_excluded"
                entry["note"] = f"{policy.value} does not allow billing class {billing_class}"
                report_candidates.append(entry)
                continue
            if selection_denials and provider in selection_denials:
                entry["status"], entry["note"] = selection_denials[provider]
                report_candidates.append(entry)
                continue
            if provider in excluded:
                entry["status"] = "excluded"
                entry["note"] = "explicitly excluded"
                report_candidates.append(entry)
                continue
            if pool_id in excluded_pools:
                entry["status"] = "shared_pool_excluded"
                entry["note"] = f"shares excluded quota pool {pool_id}"
                report_candidates.append(entry)
                continue
            if discovery_only and provider in discovery_only:
                entry["status"] = "discovery_only"
                entry["note"] = discovery_only[provider]
                report_candidates.append(entry)
                continue
            if provider not in available_adapters:
                entry["status"] = "not_installed"
                entry["note"] = "adapter not registered or unavailable"
                report_candidates.append(entry)
                continue

            if billing_denials and provider in billing_denials:
                entry["status"], entry["note"] = billing_denials[provider]
                report_candidates.append(entry)
                continue

            if req_caps:
                caps = caps_map.get(provider)
                missing_caps = [c for c in sorted(req_caps) if caps is None or not caps.supports(c)]
                if missing_caps:
                    entry["status"] = "unsupported_capability"
                    entry["note"] = f"missing required capabilities: {', '.join(missing_caps)}"
                    report_candidates.append(entry)
                    continue

            if pool_id in exhausted_pools:
                entry["status"] = "shared_pool_exhausted"
                entry["note"] = f"shared quota pool {pool_id} is exhausted"
                report_candidates.append(entry)
                continue

            earliest_reset = snap.earliest_reset_at() if snap else None
            entry["reset_at"] = earliest_reset.strftime("%Y-%m-%dT%H:%M:%SZ") if earliest_reset else None
            if snap and snap.availability in (Availability.AUTH_REQUIRED, Availability.OFFLINE):
                entry["status"] = snap.availability.value
                entry["note"] = f"unavailable ({snap.availability.value})"
                report_candidates.append(entry)
                continue

            raw = pool_min_raw.get(pool_id)
            usable = self._usable_capacity(raw, priority, entry["reserve_pct"])
            entry["usable_pct"] = usable
            entry["raw_pct"] = raw

            if usable is not None and usable <= 0.0:
                entry["status"] = "reserved_for_critical"
                entry["note"] = (
                    f"raw {raw:.1f}% held by {entry['reserve_pct']:.1f}% quota reserve "
                    f"for critical tasks"
                )
                report_candidates.append(entry)
                continue
            if denial := self._hard_threshold_denial(usable):
                entry["status"], entry["note"] = denial
                report_candidates.append(entry)
                continue

            if usable is not None:
                entry["eligible"] = True
                entry["status"] = "known_fresh"
                entry["note"] = (
                    f"usable={usable:.1f}% (raw={raw:.1f}%, reserve={entry['reserve_pct']:.1f}%, pool={pool_id})"
                )
                entry["_reset_dt"] = earliest_reset
                known_candidates.append(entry)
                report_candidates.append(entry)
            else:
                entry["eligible"] = True
                entry["status"] = "stale_or_unknown"
                entry["note"] = "quota telemetry unknown or stale (not treated as unlimited)"
                unknown_candidates.append(entry)
                report_candidates.append(entry)

        preferred = preferred_providers or set()
        use_preferred = any(c["eligible"] and c["provider"] in preferred for c in report_candidates)
        if use_preferred:
            known_candidates = [c for c in known_candidates if c["provider"] in preferred]
            unknown_candidates = [c for c in unknown_candidates if c["provider"] in preferred]

        # A saved default cannot opt into explicit-only routing or displace fresh telemetry with unknown quota.
        if saved_agent and not preferred:
            for candidate in known_candidates or unknown_candidates:
                if candidate["provider"] == saved_agent:
                    for item in report_candidates:
                        item.pop("_reset_dt", None)
                    return RoutingDecision(
                        selected_provider=saved_agent, policy=policy,
                        reason=f"Selected eligible saved agent {saved_agent} after quota and policy checks.",
                        estimated_comparison=False, confidence="normalized_known" if known_candidates else "unknown_fallback",
                        candidates=report_candidates,
                    )

        comparable = (known_candidates + unknown_candidates if policy == RoutingPolicy.MAX_QUALITY
                      else known_candidates or unknown_candidates)
        if (policy == RoutingPolicy.SMART_ROUTING and smart_choices
                and len({c["quota_pool"] for c in comparable}) > 1
                and all(c["provider"] in smart_choices and smart_choices[c["provider"]].status == "comparable"
                        for c in comparable)):
            # Only compare eligible profiles in the current quota and account tier.
            # Use the same latency, token and recency tie-breaks as model selection.
            best, _ = best_evidence([smart_choices[c["provider"]] for c in comparable])
            for candidate in report_candidates:
                candidate.pop("_reset_dt", None)
            return RoutingDecision(
                selected_provider=best.candidate[0], policy=policy,
                reason=f"Selected {best.candidate[0]} using {best.fresh_samples} comparable verified outcomes "
                       f"({best.pass_rate:.0%} passed), within quota and permission admission.",
                estimated_comparison=True, confidence="measured_performance", candidates=report_candidates,
            )
        if performance and len({c["quota_pool"] for c in comparable}) > 1 and all(
            c["provider"] in performance for c in comparable
        ):
            winner = max(comparable, key=lambda c: (
                performance[c["provider"]][0],
                -performance[c["provider"]][1],
                c["usable_pct"] or 0,
                -c["load"],
                -priority_order.get(c["provider"], 999),
            ))
            rate, _, count = performance[winner["provider"]]
            for c in report_candidates:
                c.pop("_reset_dt", None)
            return RoutingDecision(
                selected_provider=winner["provider"], policy=policy,
                reason=f"Selected {winner['provider']} using {count} comparable verified outcomes "
                       f"({rate:.0%} passed), within quota and permission admission.",
                estimated_comparison=True, confidence="measured_performance", candidates=report_candidates,
            )

        if known_candidates:
            known_candidates.sort(
                key=lambda c: (
                    -float(c["usable_pct"]),
                    0 if c["_reset_dt"] is not None else 1,
                    c["_reset_dt"].timestamp() if c["_reset_dt"] is not None else float("inf"),
                    int(c["load"]),
                    priority_order.get(c["provider"], 999),
                    c["provider"],
                )
            )
            winner = known_candidates[0]
            for c in report_candidates:
                c.pop("_reset_dt", None)
            distinct_pools = {c["quota_pool"] for c in known_candidates}
            selection_note = "within eligible accounts of the previous agent, " if use_preferred else ""
            return RoutingDecision(
                selected_provider=winner["provider"],
                policy=policy,
                reason=(
                    f"Selected {winner['provider']} (pool={winner['quota_pool']}) via {policy.value}: "
                    f"{selection_note}highest normalized usable capacity ({winner['usable_pct']:.1f}%, "
                    f"raw {winner['raw_pct']:.1f}%, reserve {winner['reserve_pct']:.1f}%, "
                    f"priority={priority.value}). Cross-provider percentages are normalized estimates."
                ),
                estimated_comparison=len(distinct_pools) > 1,
                confidence="normalized_known",
                candidates=report_candidates,
            )

        if unknown_candidates:
            for c in report_candidates:
                c.pop("_reset_dt", None)
            unknown_candidates.sort(
                key=lambda c: (
                    int(c["load"]),
                    priority_order.get(c["provider"], 999),
                    c["provider"],
                )
            )
            winner = unknown_candidates[0]
            telemetry_note = ("no eligible account of the previous agent had fresh known quota telemetry"
                              if use_preferred else "no agent had fresh known quota telemetry")
            return RoutingDecision(
                selected_provider=winner["provider"],
                policy=policy,
                reason=(
                    f"Selected {winner['provider']} via unknown-quota fallback "
                    f"({telemetry_note}; unknown capacity is not assumed unlimited)."
                ),
                estimated_comparison=True,
                confidence="unknown_fallback",
                candidates=report_candidates,
            )

        return RoutingDecision(
            selected_provider=None,
            policy=policy,
            reason=_no_eligible_reason(report_candidates),
            estimated_comparison=False,
            confidence="none",
            candidates=report_candidates,
        )

    @staticmethod
    def next_retry_at_iso(
        snapshots: dict[str, QuotaSnapshot],
        allowed_providers: list[str],
        default_backoff_seconds: int = 300,
        now: datetime | None = None,
    ) -> str:
        """Compute next bounded retry time from earliest reset_at or retry_after."""
        ref = now or datetime.now(timezone.utc)
        max_target = ref + timedelta(seconds=86400)
        candidates: list[datetime] = []
        for provider in allowed_providers:
            snap = snapshots.get(provider)
            if not snap or not _admission_observation(snap, ref):
                continue
            if snap.source == "claude_statusline":
                snap = snap.statusline_at(ref)
                if snap.retry_after_seconds:
                    candidates.append(min(ref + timedelta(seconds=snap.retry_after_seconds), max_target))
                continue
            reset = snap.earliest_reset_at(after=ref)
            if reset is not None:
                candidates.append(min(reset, max_target))
            elif snap.retry_after_seconds and snap.retry_after_seconds > 0:
                candidates.append(min(ref + timedelta(seconds=snap.retry_after_seconds), max_target))
        target = min(candidates) if candidates else (ref + timedelta(seconds=default_backoff_seconds))
        return target.strftime("%Y-%m-%dT%H:%M:%SZ")
