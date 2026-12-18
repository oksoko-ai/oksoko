"""Positive, cached quota evidence for an explicitly authorized campaign takeover."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.registry import AdapterRegistry, default_registry
from oksoko.auth_profiles import PROFILE_NAME_RE, AuthProfileError, AuthProfileSpec, validate_config_root
from oksoko.config import GlobalConfig, OksokoPaths, load_global_config
from oksoko.models import AgentProfile, Availability, ProjectRecord, QuotaSnapshot, parse_iso
from oksoko.quota import QuotaRouter, quota_identity, quota_pool_aliases
from oksoko.store import StoreError

_NATIVE_ACCOUNT = {
    "claude": re.compile(r"claude:(?:org|user):[0-9a-f]{64}"),
    "codex": re.compile(r"codex:[0-9a-f]{64}"),
    "agy": re.compile(r"agy:(?:workspace|account):[0-9a-f]{64}"),
}


def _config_stamp(paths: OksokoPaths) -> tuple[int, int, int, int] | None:
    try:
        info = paths.config_file.stat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns


def quota_registrations(
    conn: sqlite3.Connection, config: GlobalConfig, paths: OksokoPaths | None, registry: AdapterRegistry | None,
) -> tuple[GlobalConfig, AdapterRegistry, float | None]:
    """Read local registration and policy without launching a provider."""
    stamp = _config_stamp(paths) if paths is not None else None
    if paths is not None:
        config = load_global_config(paths)
        if stamp != _config_stamp(paths):
            raise StoreError("Campaign adapter configuration changed while being read")
    # Cached quota carries profile/model/pool labels but no auth-root identity.
    # On disk, require named observations from the current configuration era.
    named_since = max(stamp[2:]) / 1_000_000_000 if stamp is not None else None
    if registry is not None and paths is None:
        return config, registry, named_since

    if registry is None:
        registry = default_registry(
            disabled_names=set(config.disabled_adapters),
            enable_offline_process_adapter=config.enable_offline_process_adapter,
            local_adapter_configs=config.local_adapter_configs(),
            free_tier_adapter_configs=config.free_tier_adapter_configs(),
            api_adapter_configs=config.api_adapter_configs(),
            opencode_binary=config.opencode_binary,
        )
        for descriptor in config.registered_plugins.values():
            registry.register_process_plugin(descriptor, approved=lambda: False)
    else:
        # Keep injected runtime adapters outside the disk-backed auth namespace.
        # A removed named profile cannot reappear through an injected cache.
        enabled = set(registry.names(only_enabled=True))
        profiles = registry.profiles_map()
        current = AdapterRegistry(disabled_names=(set(profiles) - enabled) | set(config.disabled_adapters))
        for name, profile in profiles.items():
            adapter = registry.get(name)
            if adapter is not None and not PROFILE_NAME_RE.fullmatch(name):
                current.register(adapter, profile=profile, opt_in_approved=True)
        registry = current
    specs = [AuthProfileSpec(profile_id=name, **spec) for name, spec in config.auth_profiles.items()]
    if specs:
        state_roots = (paths.config_dir, paths.data_dir, paths.state_dir) if paths is not None else ()
        project_roots = [Path(row[0]) for row in conn.execute("SELECT canonical_path FROM projects")]
        for spec in specs:
            if registry.get(spec.profile_id) is not None:
                continue
            try:
                root = validate_config_root(spec, home=Path.home(), state_roots=state_roots,
                                            project_roots=project_roots, other_profiles=specs)
            except AuthProfileError:
                continue
            if spec.provider == "agy":
                adapter = AgyAdapter(config_root=root, auth_profile=spec.profile_id)
            else:
                kind = {"claude": ClaudeAdapter, "codex": CodexAdapter}[spec.provider]
                adapter = kind(config_root=root)
            registry.register(adapter, profile=AgentProfile(
                profile_id=spec.profile_id, agent=spec.provider, provider=spec.provider, auth_profile=spec.profile_id,
            ))
    return config, registry, named_since


def _verified_account(snapshot: QuotaSnapshot, profile: AgentProfile) -> bool:
    if quota_identity(snapshot) is None or snapshot.account_scope in {profile.auth_profile, profile.profile_id}:
        return False
    family = "claude" if snapshot.source == "claude_statusline" else profile.agent
    pattern = _NATIVE_ACCOUNT.get(family)
    return pattern is None or pattern.fullmatch(snapshot.account_scope) is not None


def _bound_observation(
    snapshot: QuotaSnapshot, profile: AgentProfile, *, native_agy: bool, agy_model: str, named_since: float | None,
) -> bool:
    model = agy_model if native_agy and profile.model == "default" else profile.model
    pool = snapshot.effective_quota_pool
    matching_pool = pool == profile.effective_quota_pool or (
        native_agy and pool in snapshot.model_pools and pool.startswith(f"agy:{profile.auth_profile}:")
    )
    observed = parse_iso(snapshot.observed_at)
    return (
        snapshot.provider == profile.profile_id and snapshot.auth_profile == profile.auth_profile
        and (model == "default" or snapshot.model_scope == model) and matching_pool
        and (named_since is None or (observed is not None and observed.timestamp() >= named_since))
    )


def _current_quota(snapshot: QuotaSnapshot | None, profile: AgentProfile, now: datetime) -> QuotaSnapshot:
    if (snapshot is None or not snapshot.has_occurred(now) or not snapshot.is_fresh(now)
            or snapshot.confidence not in {"high", "medium"} or not _verified_account(snapshot, profile)):
        raise StoreError("Campaign quota takeover requires fresh, account-bound observations for both profiles")
    current = snapshot.statusline_at(now)
    windows = tuple(
        window for window in current.windows
        if (window.reset_at is None or ((reset := parse_iso(window.reset_at)) is not None and reset > now))
        and (window.fresh_until is None or ((until := parse_iso(window.fresh_until)) is not None and until >= now))
    )
    # Status-line exhaustion is derived from absolute resets in statusline_at().
    # Its retry interval is relative to now, unlike a stored retry interval.
    if snapshot.source != "claude_statusline" and current.retry_after_seconds is not None:
        observed = parse_iso(current.observed_at)
        if observed is None or (now - observed).total_seconds() >= current.retry_after_seconds:
            raise StoreError("Campaign quota observation has reached its retry time")
    if current.availability == Availability.EXHAUSTED and current.windows and not windows:
        raise StoreError("Campaign quota observation has no active exhausted window")
    return replace(current, windows=windows)


def check_quota_takeover(
    router: QuotaRouter, snapshots: dict[str, QuotaSnapshot], source_profile: str, target_profile: str,
    projects: list[ProjectRecord], now: datetime, *, registry: AdapterRegistry, named_since: float | None = None,
) -> dict[str, Any]:
    if not all(project.auto_failover for project in projects):
        raise StoreError("A campaign project has disabled quota failover")
    if (not registry.is_enabled(target_profile) or target_profile in router.config.disabled_adapters
            or registry.managed_execution_block(target_profile)):
        raise StoreError("Campaign quota takeover target must be registered and enabled")
    profiles = registry.profiles_map()
    if source_profile not in profiles:
        raise StoreError("Campaign quota takeover source must be registered")

    native_agy = registry.native_agy_names()
    pools = {name: profile.effective_quota_pool for name, profile in profiles.items() if name not in native_agy}
    families = {name: profile.agent for name, profile in profiles.items()}
    observations = {}
    for name, snapshot in snapshots.items():
        registration = profiles.get(name)
        if registration is None:
            continue
        if not _bound_observation(
            snapshot, registration, native_agy=name in native_agy, agy_model=router.config.agy_model,
            named_since=named_since if name in router.config.auth_profiles else None,
        ):
            if name in (source_profile, target_profile):
                raise StoreError("Campaign quota observation does not match the current profile registration")
            continue
        if _verified_account(snapshot, registration):
            observations[name] = snapshot
        elif snapshot.has_provider_denial or snapshot.availability == Availability.EXHAUSTED:
            # A bound hold can still constrain its configured pool without identifying an account.
            observations[name] = replace(snapshot, account_scope="unknown")
    source = _current_quota(observations.get(source_profile), profiles[source_profile], now)
    target = _current_quota(observations.get(target_profile), profiles[target_profile], now)
    observations.update({source_profile: source, target_profile: target})
    aliases = quota_pool_aliases(observations, pools, now, families)
    source_pool = pools.get(source_profile, source.effective_quota_pool)
    target_pool = pools.get(target_profile, target.effective_quota_pool)
    if (source.account_scope == target.account_scope
            or aliases.get(source_pool, source_pool) == aliases.get(target_pool, target_pool)):
        raise StoreError("Quota takeover target shares the source account or quota pool")

    usable = {Availability.AVAILABLE, Availability.LIMITED}
    if target.availability not in usable or target.has_provider_denial or not target.windows or any(
        window.rejected or window.remaining_pct is None or not 0 < window.remaining_pct <= 100
        for window in target.windows
    ):
        raise StoreError("Quota takeover target lacks sufficient positive quota evidence")
    if source.availability not in usable | {Availability.EXHAUSTED}:
        raise StoreError("Quota takeover source is unavailable for a reason other than quota")
    if not (source.has_provider_denial or source.availability == Availability.EXHAUSTED or source.windows):
        raise StoreError("Quota takeover source lacks evidence of quota pressure")

    evidence = []
    for project in projects:
        routing = dict(snapshots=observations, quota_pools=pools, agent_families=families,
                       project_reserves=project.quota_reserves, now=now)
        old = router.evaluate_proactive_handover(source_profile, **routing)
        new = router.evaluate_proactive_handover(target_profile, **routing)
        if new.action not in {"ok", "warn", "soft_stop"}:
            raise StoreError("Quota takeover target is below a campaign project's quota threshold")
        evidence.append({"project_id": project.project_id, "source_limited": old.quota_limited,
                         "source_usable_pct": old.usable_pct, "target_usable_pct": new.usable_pct})
    if not any(project["source_limited"] for project in evidence):
        raise StoreError("Campaign owner has no qualifying quota pressure")
    return {"source_observed_at": source.observed_at, "target_observed_at": target.observed_at,
            "projects": evidence}
