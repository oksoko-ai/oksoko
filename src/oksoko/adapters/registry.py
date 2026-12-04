"""Dynamic, fault-isolated Agent & Adapter Registry with Profile and Quota Pool support."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.base import (
    ADAPTER_CONTRACT_MAJOR,
    ADAPTER_CONTRACT_VERSION,
    AdapterCapabilities,
    AdapterDiscovery,
    AdapterManifest,
    BaseAdapter,
)
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.context import ProviderContextError
from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.process_host import OfflineProcessAdapter
from oksoko.billing import BillingEvidence
from oksoko.models import AgentProfile, Availability, QuotaModelType, QuotaSnapshot, utc_now_iso
from oksoko.security import SecurityError, redact_secrets


class AdapterContractError(Exception):
    """Raised when an adapter violates the versioned Oksoko Adapter SDK contract."""


_SHIPPED_ADAPTER_TYPES = (ClaudeAdapter, CodexAdapter, AgyAdapter, FakeAdapter)


class AdapterRegistry:
    """Holds provider-independent adapters and profiles with dynamic registration & fault isolation.

    Adding a new provider/agent requires zero Core source modifications.
    """

    def __init__(
        self,
        adapters: list[BaseAdapter] | None = None,
        *,
        disabled_names: set[str] | None = None,
        opt_in_approved: bool = False,
    ) -> None:
        self._adapters: dict[str, BaseAdapter] = {}
        self._profiles: dict[str, AgentProfile] = {}
        self._manifests: dict[str, AdapterManifest] = {}
        self._disabled: set[str] = set(disabled_names or set())
        self._operator_disabled: Callable[[], set[str]] = set
        self._expected_state_roots: Callable[[], tuple[Path, Path, Path] | None] = lambda: None
        for adapter in adapters or []:
            self.register(adapter, opt_in_approved=opt_in_approved)

    @staticmethod
    def validate_contract_version(version_str: str) -> None:
        parts = str(version_str).strip().split(".")
        if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
            raise AdapterContractError(
                f"Invalid adapter contract_version {version_str!r}; expected MAJOR.MINOR"
            )
        if int(parts[0]) != ADAPTER_CONTRACT_MAJOR:
            raise AdapterContractError(
                f"Incompatible adapter contract major version {version_str!r} "
                f"(Core expects {ADAPTER_CONTRACT_MAJOR}.x)"
            )

    def register(
        self,
        adapter: BaseAdapter,
        *,
        profile: AgentProfile | None = None,
        manifest: AdapterManifest | None = None,
        opt_in_approved: bool = False,
    ) -> AgentProfile:
        """Dynamically register an adapter/profile with version, default-deny trust, and isolation enforcement (P1-10)."""
        adapter_type = type(adapter)
        if not any(base is BaseAdapter for base in type.mro(adapter_type)):
            raise AdapterContractError("Adapter must inherit from BaseAdapter / AgentAdapter")
        shipped = any(adapter_type is shipped_type for shipped_type in _SHIPPED_ADAPTER_TYPES)
        if not shipped and opt_in_approved is not True:
            raise SecurityError("Refusing to load an untrusted third-party adapter without explicit opt-in")
        reg_name = profile.profile_id if profile is not None else adapter.name
        if not reg_name:
            raise AdapterContractError("Adapter or profile must have a non-empty name/profile_id")

        self.validate_contract_version(adapter.contract_version)
        declared_manifest = adapter.manifest()
        eff_manifest = manifest or declared_manifest
        self.validate_contract_version(eff_manifest.contract_version)

        if adapter_type is OfflineProcessAdapter:
            if manifest is not None:
                raise SecurityError("The shipped process proxy uses its fixed host manifest")
        elif eff_manifest.requires_process_isolation or declared_manifest.requires_process_isolation:
            raise SecurityError(
                f"Refusing to load adapter {reg_name!r} in-process: manifest requires process isolation "
                "(no compatible host proxy is registered)"
            )
        if shipped and manifest is None:
            eff_manifest = replace(eff_manifest, source="builtin", trusted=True)
        if not shipped and adapter_type is not OfflineProcessAdapter:
            eff_manifest = replace(
                eff_manifest, source="external" if eff_manifest.source == "builtin" else eff_manifest.source,
                trusted=False,
            )
        if (not eff_manifest.trusted or eff_manifest.source != "builtin") and opt_in_approved is not True:
            raise SecurityError(
                f"Refusing to load untrusted third-party adapter {reg_name!r} without explicit opt_in_approved=True"
            )

        eff_profile = profile or adapter.default_profile()
        self._adapters[reg_name] = adapter
        self._profiles[reg_name] = eff_profile
        self._manifests[reg_name] = eff_manifest
        if not eff_profile.enabled:
            self._disabled.add(reg_name)
        return eff_profile

    def unregister(self, name: str) -> bool:
        existed = name in self._adapters
        self._adapters.pop(name, None)
        self._profiles.pop(name, None)
        self._manifests.pop(name, None)
        self._disabled.discard(name)
        return existed

    def enable(self, name: str) -> None:
        if name not in self._adapters:
            raise KeyError(f"Unknown agent/adapter: {name}")
        self._disabled.discard(name)
        prof = self._profiles[name]
        self._profiles[name] = AgentProfile(
            profile_id=prof.profile_id,
            agent=prof.agent,
            provider=prof.provider,
            model=prof.model,
            auth_profile=prof.auth_profile,
            quota_pool=prof.quota_pool,
            enabled=True,
            adapter_config=prof.adapter_config,
        )

    def disable(self, name: str) -> None:
        if name not in self._adapters:
            raise KeyError(f"Unknown agent/adapter: {name}")
        self._disabled.add(name)
        prof = self._profiles[name]
        self._profiles[name] = AgentProfile(
            profile_id=prof.profile_id,
            agent=prof.agent,
            provider=prof.provider,
            model=prof.model,
            auth_profile=prof.auth_profile,
            quota_pool=prof.quota_pool,
            enabled=False,
            adapter_config=prof.adapter_config,
        )

    def is_enabled(self, name: str) -> bool:
        return name in self._adapters and name not in (self._disabled | self._operator_disabled())

    def bind_operator_policy(self, disabled: Callable[[], set[str]]) -> None:
        self._operator_disabled = disabled

    def bind_state_roots(self, roots: Callable[[], tuple[Path, Path, Path] | None]) -> None:
        self._expected_state_roots = roots

    def get(self, name: str) -> BaseAdapter | None:
        return self._adapters.get(name)

    def explicit_dispatch_only(self, name: str | None) -> bool:
        return name is not None and bool(getattr(self._adapters.get(name), "explicit_dispatch_only", False))

    def is_native_agy(self, name: str | None) -> bool:
        return name is not None and type(self._adapters.get(name)) is AgyAdapter

    def is_offline_process(self, name: str) -> bool:
        return type(self._adapters.get(name)) is OfflineProcessAdapter

    def requires_explicit_selection(self, name: str | None) -> bool:
        return name is not None and (self.is_offline_process(name) or self.explicit_dispatch_only(name))

    def native_agy_names(self) -> set[str]:
        """Registered Antigravity adapters: the default account and any named auth profiles."""
        return {name for name, adapter in self._adapters.items() if type(adapter) is AgyAdapter}

    def managed_execution_block(self, name: str) -> str | None:
        adapter = self._adapters.get(name)
        return adapter.managed_execution_block if adapter is not None else None

    def get_profile(self, name: str) -> AgentProfile | None:
        profile = self._profiles.get(name)
        return replace(profile, enabled=self.is_enabled(name)) if profile else None

    def get_manifest(self, name: str) -> AdapterManifest | None:
        return self._manifests.get(name)

    def names(self, *, only_enabled: bool = False) -> list[str]:
        if only_enabled:
            disabled = self._disabled | self._operator_disabled()
            return [n for n in self._adapters if n not in disabled]
        return list(self._adapters.keys())

    def all(self, *, only_enabled: bool = False) -> list[BaseAdapter]:
        return [self._adapters[n] for n in self.names(only_enabled=only_enabled)]

    def profiles_map(self) -> dict[str, AgentProfile]:
        return dict(self._profiles)

    def quota_pool_for(self, name: str) -> str:
        prof = self._profiles.get(name)
        if prof is not None:
            return prof.effective_quota_pool
        return f"{name}:default"

    def profiles_in_pool(self, quota_pool: str) -> list[str]:
        return [
            name for name, prof in self._profiles.items() if prof.effective_quota_pool == quota_pool
        ]

    # --- Fault-Isolated Adapter Invocation (a broken adapter NEVER crashes Core) ---

    def safe_capabilities(self, name: str) -> AdapterCapabilities:
        adapter = self._adapters.get(name)
        if adapter is None:
            return AdapterCapabilities()
        try:
            caps = adapter.capabilities()
            return caps if isinstance(caps, AdapterCapabilities) else AdapterCapabilities()
        except Exception:
            return AdapterCapabilities()

    def billing_evidence(self, name: str, discovery: AdapterDiscovery) -> BillingEvidence:
        evidence = discovery.billing
        if not isinstance(evidence, BillingEvidence):
            return BillingEvidence(provenance="invalid adapter evidence")
        if (evidence.mode == "paid_api" or self.is_offline_process(name)
                or type(self._adapters.get(name)) in _SHIPPED_ADAPTER_TYPES):
            return evidence.for_executable(discovery.binary_path, discovery.version)
        return BillingEvidence(provenance="unverified external adapter")

    def safe_discover(
        self, name: str, *, cwd: Path | None = None, project_root: Path | None = None
    ) -> AdapterDiscovery:
        adapter = self._adapters.get(name)
        prof = self.get_profile(name)
        if adapter is None:
            return AdapterDiscovery(
                provider=name,
                installed=False,
                binary_path=None,
                version=None,
                authenticated=False,
                auth_method=None,
                capabilities=AdapterCapabilities(),
                notes="Adapter not registered",
                healthy=False,
                profile=prof,
                managed_execution_block=self.managed_execution_block(name),
            )
        try:
            state_roots = self._expected_state_roots()
            if adapter.uses_native_context:
                disc = adapter.discover_for(
                    cwd if cwd is not None else Path("/"),
                    project_root=project_root,
                    expected_state_roots=state_roots,
                )
            else:
                disc = adapter.discover_for(cwd) if cwd is not None else adapter.discover()
            return AdapterDiscovery(
                provider=name,
                installed=disc.installed,
                binary_path=disc.binary_path,
                version=disc.version,
                authenticated=disc.authenticated,
                auth_method=disc.auth_method,
                capabilities=disc.capabilities,
                billing=self.billing_evidence(name, disc),
                notes=disc.notes,
                healthy=disc.healthy and self.is_enabled(name),
                contract_version=adapter.contract_version,
                profile=prof,
                managed_execution_block=self.managed_execution_block(name),
                project_context_blocked=disc.project_context_blocked,
            )
        except Exception as exc:
            return AdapterDiscovery(
                provider=name,
                installed=False,
                binary_path=None,
                version=None,
                authenticated=False,
                auth_method=None,
                capabilities=AdapterCapabilities(),
                notes=f"Adapter discover error (isolated): {redact_secrets(str(exc))}",
                healthy=False,
                contract_version=getattr(adapter, "contract_version", ADAPTER_CONTRACT_VERSION),
                profile=prof,
                managed_execution_block=self.managed_execution_block(name),
                project_context_blocked=isinstance(exc, ProviderContextError) and exc.project_scoped,
            )

    def bind_quota_observation(self, name: str, snap: QuotaSnapshot) -> QuotaSnapshot:
        profile = self._profiles.get(name)
        adapter = self._adapters.get(name)
        if profile is None or adapter is None:
            return snap
        pool = profile.effective_quota_pool
        if type(adapter) is AgyAdapter and snap.quota_pool in snap.model_pools:
            pool = snap.effective_quota_pool
        model = profile.model if snap.model_scope == "default" else snap.model_scope
        conflict = (
            snap.provider not in (name, adapter.name)
            or (snap.auth_profile is not None and snap.auth_profile != profile.auth_profile)
            or (snap.quota_pool is not None and snap.quota_pool != pool
                and (snap.auth_profile is not None or snap.quota_pool != adapter.default_profile().effective_quota_pool))
            or (profile.model != "default" and model != profile.model)
            or model == "unknown"
        )
        if conflict and not (snap.has_provider_denial or snap.availability == Availability.EXHAUSTED):
            return QuotaSnapshot(name, Availability.UNKNOWN, source="scope_mismatch", confidence="unknown",
                                 quota_pool=pool, auth_profile=profile.auth_profile, model_scope=profile.model)
        return replace(snap, provider=name, quota_pool=pool, auth_profile=profile.auth_profile,
                       account_scope="unknown" if conflict else snap.account_scope,
                       model_scope="unknown" if conflict else model)

    def safe_probe_quota(self, name: str, *, model: str | None = None) -> QuotaSnapshot:
        adapter = self._adapters.get(name)
        pool = self.quota_pool_for(name)
        blocked = self.managed_execution_block(name)
        if adapter is None or blocked or not self.is_enabled(name):
            return QuotaSnapshot(
                provider=name,
                availability=Availability.OFFLINE,
                observed_at=utc_now_iso(),
                source="registry",
                confidence="high",
                quota_pool=pool,
                quota_model=QuotaModelType.UNKNOWN,
                error_message=blocked or "Adapter disabled or not registered",
            )
        try:
            profile = self._profiles[name]
            if type(adapter) is AgyAdapter and model is not None:
                profile = replace(profile, model=model)
            if type(adapter) in (ClaudeAdapter, AgyAdapter):
                snap = adapter.probe_quota_for(
                    expected_state_roots=self._expected_state_roots(), profile=profile,
                )
            elif adapter.uses_native_context:
                snap = adapter.probe_quota_for(expected_state_roots=self._expected_state_roots())
            else:
                snap = adapter.probe_quota()
            return self.bind_quota_observation(name, snap)
        except Exception as exc:
            return QuotaSnapshot(
                provider=name,
                availability=Availability.OFFLINE,
                observed_at=utc_now_iso(),
                source="adapter_fault_isolated",
                confidence="high",
                quota_pool=pool,
                quota_model=QuotaModelType.UNKNOWN,
                error_message=f"Adapter quota probe error (isolated): {redact_secrets(str(exc))}",
            )

    def validate_adapter(self, name: str) -> dict[str, Any]:
        """Validate that a registered adapter complies with the versioned SDK contract."""
        adapter = self._adapters.get(name)
        if adapter is None:
            return {"adapter": name, "valid": False, "errors": ["Adapter not registered"]}
        errors: list[str] = []
        try:
            self.validate_contract_version(adapter.contract_version)
        except AdapterContractError as exc:
            errors.append(str(exc))
        manifest = self._manifests.get(name)
        if manifest is None:
            errors.append("Missing adapter manifest")
        disc = self.safe_discover(name)
        if not disc.healthy and "isolated" in disc.notes:
            errors.append(disc.notes)
        profile = self.get_profile(name)
        return {
            "adapter": name,
            "valid": len(errors) == 0,
            "enabled": self.is_enabled(name),
            "contract_version": adapter.contract_version,
            "manifest": manifest.to_dict() if manifest else None,
            "profile": profile.to_dict() if profile else None,
            "errors": errors,
        }


def default_registry(
    disabled_names: set[str] | None = None, *, enable_offline_process_adapter: bool = False,
) -> AdapterRegistry:
    registry = AdapterRegistry(
        [ClaudeAdapter(), CodexAdapter(), AgyAdapter()],
        disabled_names=disabled_names,
    )
    if enable_offline_process_adapter is True:
        registry.register(OfflineProcessAdapter(), opt_in_approved=True)
    return registry
