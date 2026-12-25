"""Dynamic, fault-isolated Agent & Adapter Registry with Profile and Quota Pool support."""

from __future__ import annotations

import re
from contextlib import suppress
from copy import copy
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.base import (
    ADAPTER_CONTRACT_MAJOR,
    ADAPTER_CONTRACT_VERSION,
    AdapterCapabilities,
    AdapterDiscovery,
    AdapterManifest,
    BaseAdapter,
    SOURCE_RECEIPT_REFUSED,
    SourceReceiptVersionError,
)
from oksoko.adapters.aider import AiderAdapter
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.context import (
    ProviderContextError, ProviderSettingsOverrideError, capture_profile_install_fingerprint,
    verify_profile_install_fingerprint,
)
from oksoko.adapters.install_fingerprint import (
    InstallCompatibilityCache, InstallIdentity, install_identity, install_kind,
)
from oksoko.adapters.install_layout import describe_install
from oksoko.adapters.deepseek import DeepSeekAdapter
from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.gemini_api import GeminiAPIAdapter
from oksoko.adapters.gemini_cli import GeminiCLIAdapter
from oksoko.adapters.grok import GrokAdapter
from oksoko.adapters.kimi import KimiCodeAdapter
from oksoko.adapters.opencode import OpenCodeAdapter
from oksoko.adapters.openai_compat import OpenAICompatFreeTierAdapter, OpenAICompatLocalAdapter
from oksoko.adapters.openrouter import OpenRouterAdapter
from oksoko.adapters.process_host import (
    OfflineProcessAdapter, ProcessExecutableError, executable_digest,
)
from oksoko.adapters.provider_catalog import ProviderDiscovery, discover_providers
from oksoko.adapters.qwen import QwenCodeAdapter
from oksoko.billing import BillingEvidence, valid_ack
from oksoko.free_tier import protect_credential_env
from oksoko.models import AgentProfile, Availability, QuotaModelType, QuotaSnapshot, utc_now_iso
from oksoko.security import SecurityError, redact_secrets

if TYPE_CHECKING:
    from oksoko.config import GlobalConfig


class AdapterContractError(Exception):
    """Raised when an adapter violates the versioned Oksoko Adapter SDK contract."""


_IN_PROCESS_HTTP_TYPES = (
    OpenAICompatLocalAdapter, OpenAICompatFreeTierAdapter, OpenRouterAdapter, DeepSeekAdapter, GeminiAPIAdapter,
)
_SHIPPED_ADAPTER_TYPES = (
    ClaudeAdapter, CodexAdapter, AgyAdapter, GrokAdapter, OpenCodeAdapter, GeminiCLIAdapter, QwenCodeAdapter,
    AiderAdapter, KimiCodeAdapter, FakeAdapter, *_IN_PROCESS_HTTP_TYPES,
)
_BUILTIN_ADAPTER_NAMES = frozenset(
    adapter.name for adapter in (
        ClaudeAdapter, CodexAdapter, AgyAdapter, GrokAdapter, OpenCodeAdapter, GeminiCLIAdapter, QwenCodeAdapter,
        AiderAdapter, KimiCodeAdapter, OpenRouterAdapter, DeepSeekAdapter, GeminiAPIAdapter, OfflineProcessAdapter,
    )
)
API_ADAPTERS = {adapter.name: adapter for adapter in (OpenRouterAdapter, GeminiAPIAdapter, DeepSeekAdapter)}
OPTIONAL_CLI_ADAPTERS = (GrokAdapter, OpenCodeAdapter, GeminiCLIAdapter, QwenCodeAdapter, AiderAdapter, KimiCodeAdapter)


def api_adapter_settings(name: str, settings: dict[str, Any]) -> dict[str, str]:
    adapter = API_ADAPTERS[name]
    model = settings.get("model", adapter.default_model)
    env = settings.get("api_key_env", adapter.credential_env)
    if (settings.keys() - {"model", "api_key_env"} or not isinstance(model, str)
            or redact_secrets(model) != model or not isinstance(env, str)
            or not re.fullmatch(r"[A-Z_][A-Z0-9_]{0,127}", env) or redact_secrets(env) != env):
        raise ValueError("Invalid API adapter settings")
    adapter(model=model)
    return {"model": model, "api_key_env": env}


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
        self._opencode_binary: str | None = None
        self._install_compatibility_cache = InstallCompatibilityCache()
        self._observed_versions: dict[str, tuple[InstallIdentity, str | None]] = {}
        self._expected_state_roots: Callable[[], tuple[Path, Path, Path] | None] = lambda: None
        for adapter in adapters or []:
            self.register(adapter, opt_in_approved=opt_in_approved)

    @staticmethod
    def extended_provider_catalog() -> tuple[ProviderDiscovery, ...]:
        """Report offline provider candidates without registering adapters or profiles."""
        return discover_providers()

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

    def describe_external_plugin(
        self, name: str, *, executable: Path, contract_version: str, declared_permissions: list[str],
    ) -> dict[str, Any]:
        """Capture the local file identity and operator declarations without loading the adapter."""
        if name in _BUILTIN_ADAPTER_NAMES or name in self._adapters:
            raise AdapterContractError(f"An adapter named {name!r} already exists")
        self.validate_contract_version(contract_version)
        try:
            digest = executable_digest(executable)
        except ProcessExecutableError as exc:
            raise AdapterContractError(str(exc)) from exc
        return {
            "name": name,
            "executable": str(executable),
            "sha256": digest,
            "contract_version": contract_version,
            "declared_permissions": list(declared_permissions),
            "registered_at": utc_now_iso(),
        }

    @staticmethod
    def list_external_plugins(plugins: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        """Report persisted descriptors and check their approved file digests."""
        items = []
        for name, descriptor in sorted(plugins.items()):
            try:
                verified = executable_digest(Path(descriptor["executable"])) == descriptor["sha256"]
            except ProcessExecutableError:
                verified = False
            items.append({"adapter": name, **descriptor, "digest_verified": verified})
        return items

    def register_process_plugin(self, descriptor: dict[str, Any], approved: Callable[[], bool]) -> None:
        """Register the host proxy without importing or executing the peer."""
        name = descriptor["name"]
        if name in _BUILTIN_ADAPTER_NAMES or name in self._adapters:
            raise AdapterContractError(f"An adapter named {name!r} already exists")
        self.register(OfflineProcessAdapter(descriptor, approved=approved), opt_in_approved=True)

    def is_registered_process_plugin(self, name: str | None) -> bool:
        adapter = self._adapters.get(name)
        return type(adapter) is OfflineProcessAdapter and adapter.registered_plugin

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
                raise SecurityError("The process proxy uses its fixed host manifest")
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
        self._observed_versions.pop(name, None)
        self._manifests.pop(name, None)
        self._disabled.discard(name)
        return existed

    def configure_opencode_binary(self, path: str | None) -> None:
        self._opencode_binary = path
        adapter = self.get("opencode")
        if type(adapter) is OpenCodeAdapter:
            adapter.binary_override = path
        elif adapter is None and path is not None:
            adapter = OpenCodeAdapter()
            adapter.binary_override = path
            self.register(adapter)

    def discover_optional_clis(self) -> None:
        """Register newly installed built-ins without replacing configured adapters."""
        for kind in OPTIONAL_CLI_ADAPTERS:
            if self.get(kind.name) is not None:
                continue
            adapter = kind()
            if kind is OpenCodeAdapter:
                adapter.binary_override = self._opencode_binary
            if adapter.is_installed():
                self.register(adapter)

    def configure_builtin_api(self, name: str, settings: dict[str, str]) -> None:
        kind = API_ADAPTERS[name]
        previous = self.get(name)
        if previous is not None and type(previous) is not kind:
            raise ValueError("Cannot replace a custom adapter")
        # Keep the existing request lock, hold, and billing policy across model changes.
        adapter = copy(previous) if previous is not None else kind()
        adapter.default_model = settings["model"]
        adapter.credential_env = settings["api_key_env"]
        protect_credential_env(adapter.credential_env)
        self.register(adapter)

    def refresh_configured_adapters(self, previous: GlobalConfig, current: GlobalConfig) -> None:
        """Apply changed endpoint settings while retaining capacity and billing holds."""
        for kind, old, new in (
            (OpenAICompatLocalAdapter, previous.local_adapter_configs(), current.local_adapter_configs()),
            (OpenAICompatFreeTierAdapter, previous.free_tier_adapter_configs(), current.free_tier_adapter_configs()),
        ):
            for name in old.keys() | new.keys():
                if old.get(name) == new.get(name):
                    continue
                adapter = self.get(name)
                if adapter is not None and type(adapter) is not kind:
                    raise ValueError("Cannot replace a custom adapter")
                if name in new:
                    self.register(adapter.with_settings(**new[name]) if adapter else kind(name, **new[name]))
                elif adapter is not None:
                    self.unregister(name)
        old_api, new_api = previous.api_adapter_configs(), current.api_adapter_configs()
        for name in old_api.keys() | new_api.keys():
            if old_api.get(name) != new_api.get(name):
                self.configure_builtin_api(name, new_api.get(name) or api_adapter_settings(name, {}))

    def enable(self, name: str) -> None:
        if name not in self._adapters:
            raise KeyError(f"Unknown agent/adapter: {name}")
        self._disabled.discard(name)
        if self.is_free_tier(name):
            self._adapters[name].clear_paid_hold()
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

    def is_local_openai(self, name: str) -> bool:
        return type(self._adapters.get(name)) is OpenAICompatLocalAdapter

    def is_free_tier(self, name: str | None) -> bool:
        adapter = self._adapters.get(name)
        return type(adapter) is OpenAICompatFreeTierAdapter or bool(getattr(adapter, "supports_free_tier", False))

    def is_in_process_openai(self, name: str | None) -> bool:
        return type(self._adapters.get(name)) in _IN_PROCESS_HTTP_TYPES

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

    def billing_denial(self, provider: str, evidence: BillingEvidence,
                       acks: dict[str, dict[str, str]]) -> tuple[str, str] | None:
        """Apply managed billing admission to the observed account and registration."""
        if evidence.mode in ("paid", "paid_api"):
            return "paid_session", f"Provider {provider!r} reports paid API or Console billing"
        if evidence.transient:
            return "billing_unverified", evidence.summary
        if evidence.mode in ("subscription", "free", "local") or (
            evidence.mode == "offline" and self.is_offline_process(provider)
        ):
            return None
        if self.is_native_agy(provider) or self.explicit_dispatch_only(provider):
            if not evidence.profile_only or not valid_ack(evidence, self.get_profile(provider), acks.get(provider)):
                return "billing_unverified", evidence.summary
            return None
        if valid_ack(evidence, self.get_profile(provider), acks.get(provider)):
            return None
        return "billing_unverified", (
            f"Provider {provider!r} requires a current, account-scoped subscription and overage acknowledgement"
        )

    def passive_routing_discovery(
        self, name: str, project_root: Path,
    ) -> tuple[bool, BillingEvidence | None, str | None]:
        """Inspect adapter registration without running provider discovery or quota probes."""
        adapter = self.get(name)
        if type(adapter) in (FakeAdapter, *_IN_PROCESS_HTTP_TYPES):
            discovery = self.safe_discover(name)
            return discovery.installed and discovery.healthy, discovery.billing, None
        if type(adapter) in (ClaudeAdapter, CodexAdapter, AgyAdapter):
            try:
                context = adapter.native_context(
                    project_root, project_root=project_root, expected_state_roots=self._expected_state_roots(),
                )
            except ProviderContextError as exc:
                return False, None, redact_secrets(str(exc))
            return context is not None, None, None
        return adapter is not None, None, None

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
        # The first probe of a provider that has never run can initialise its own configuration files,
        # which makes the next probe's pre-launch verification report a change. Re-snapshot once so a
        # self-inflicted first-run change does not hide an installed provider. A change that persists
        # (or any other error) is still reported.
        for attempt in (1, 2):
            try:
                identity = self._identity_or_none(name)
                state_roots = self._expected_state_roots()
                if adapter.uses_native_context:
                    disc = adapter.discover_for(
                        cwd if cwd is not None else Path("/"),
                        project_root=project_root,
                        expected_state_roots=state_roots,
                    )
                else:
                    disc = adapter.discover_for(cwd) if cwd is not None else adapter.discover()
                if adapter.uses_native_context and disc.installed and disc.binary_path and prof is not None:
                    try:
                        entry = Path(disc.binary_path).resolve(strict=True)
                    except OSError:
                        entry = Path(disc.binary_path)
                    helpers = describe_install(adapter.name, entry).required
                    fingerprint = capture_profile_install_fingerprint(
                        getattr(adapter, "provider_name", None) or adapter.name, prof.profile_id, disc.binary_path,
                        declared_version=disc.version, required_helpers=helpers,
                        verified_capabilities=tuple(key for key, value in disc.capabilities.to_dict().items()
                                                    if value == "supported"),
                        hash_helpers=False,
                    )
                    if self._install_compatibility_cache.get(fingerprint) is None:
                        verify_profile_install_fingerprint(fingerprint)
                        self._install_compatibility_cache.put(fingerprint)
                # An update during the discovery leaves open from which installation the version was read.
                if identity is not None and self._identity_or_none(name) == identity:
                    self._observed_versions[name] = (identity, disc.version)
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
                    settings_override_blocked=disc.settings_override_blocked,
                    settings_override_names=disc.settings_override_names,
                )
            except Exception as exc:
                if attempt == 1 and isinstance(exc, ProviderContextError) and "changed before launch" in str(exc):
                    continue
                context_refused = isinstance(exc, ProviderContextError) and adapter.uses_native_context
                binary = None
                if context_refused:
                    with suppress(Exception):
                        binary = adapter._find_binary()
                    version = getattr(exc, "version", None)
                    if (identity is not None and (version or self.observed_version(name, identity) is None)
                            and self._identity_or_none(name) == identity):
                        self._observed_versions[name] = (identity, version)
                return AdapterDiscovery(
                    provider=name,
                    installed=binary is not None,
                    binary_path=binary,
                    version=getattr(exc, "version", None) if context_refused else None,
                    authenticated=None if binary is not None else False,
                    auth_method=None,
                    capabilities=self.safe_capabilities(name) if binary is not None else AdapterCapabilities(),
                    notes=f"Adapter discover error (isolated): {redact_secrets(str(exc))}",
                    healthy=False,
                    contract_version=getattr(adapter, "contract_version", ADAPTER_CONTRACT_VERSION),
                    profile=prof,
                    managed_execution_block=self.managed_execution_block(name),
                    project_context_blocked=isinstance(exc, ProviderContextError) and exc.project_scoped,
                    settings_override_blocked=isinstance(exc, ProviderSettingsOverrideError),
                    settings_override_names=getattr(exc, "settings", ()),
                )

    def cli_version(self, name: str, *, cwd: Path) -> str | None:
        """Read the version of a native CLI, and nothing about its account. None means that it is unknown."""
        adapter = self._adapters.get(name)
        if adapter is None or not adapter.uses_native_context:
            return None
        # The first start of a CLI can create its own settings files, which ends one attempt.
        for _ in range(2):
            try:
                context = adapter.native_context(
                    cwd, project_root=cwd, expected_state_roots=self._expected_state_roots())
                return adapter.native_version(context) if context else None
            except (ProviderContextError, OSError, RuntimeError):
                continue
        return None

    def native_context_block(self, name: str, *, cwd: Path) -> str | None:
        """Return ``missing`` or ``blocked`` if a native CLI cannot start for a local reason. Nothing is started."""
        adapter = self._adapters.get(name)
        if adapter is None or not adapter.uses_native_context:
            return None
        for _ in range(2):  # Another run of the CLI can write its settings meanwhile.
            try:
                context = adapter.native_context(
                    cwd, project_root=cwd, expected_state_roots=self._expected_state_roots())
                return None if context is not None else "missing"
            except ProviderContextError as exc:
                if "changed before launch" not in str(exc):
                    break
        return "blocked"

    def install_identity(self, name: str) -> InstallIdentity | None:
        """Identify the installed CLI of a profile from file metadata. Nothing is started."""
        binary = self._installed_binary(name)
        return install_identity(self._adapters[name].name, name, binary) if binary else None

    def _identity_or_none(self, name: str) -> InstallIdentity | None:
        """Identify the installation without an error, because only the advisory evidence depends on it."""
        try:
            return self.install_identity(name)
        except Exception:
            return None

    def install_kind(self, name: str) -> str | None:
        """Name the layout of the installed CLI, also if its files do not identify it."""
        binary = self._installed_binary(name)
        return install_kind(self._adapters[name].name, binary) if binary else None

    def _installed_binary(self, name: str) -> str | None:
        adapter = self._adapters.get(name)
        if adapter is None or not adapter.binary_name or self.is_registered_process_plugin(name):
            return None
        return adapter._find_binary()

    def observed_version(self, name: str, identity: InstallIdentity) -> tuple[str | None] | None:
        """Return the version discovery already read from this installation, or None if it read none."""
        seen = self._observed_versions.get(name)
        return (seen[1],) if seen is not None and seen[0] == identity else None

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
                       seat_scope=None if conflict else snap.seat_scope,
                       seat_scoped_denial=not conflict and snap.seat_scoped_denial,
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
        except SourceReceiptVersionError as exc:
            # The account was not asked, so nothing is known about its quota.
            return QuotaSnapshot(
                provider=name, availability=Availability.OFFLINE, observed_at=utc_now_iso(), source=SOURCE_RECEIPT_REFUSED,
                confidence="high", quota_pool=pool, quota_model=QuotaModelType.UNKNOWN, error_message=str(exc),
            )
        except Exception as exc:
            # A settings refusal keeps the fault source and offline availability so admission stays
            # refused and the next working probe replaces it; only the report names the refusal.
            if isinstance(exc, ProviderSettingsOverrideError) and type(adapter) is ClaudeAdapter:
                message = adapter.settings_refusal_message()
            else:
                message = f"Adapter quota probe error (isolated): {redact_secrets(str(exc))}"
            return QuotaSnapshot(
                provider=name,
                availability=Availability.OFFLINE,
                observed_at=utc_now_iso(),
                source="adapter_fault_isolated",
                confidence="high",
                quota_pool=pool,
                quota_model=QuotaModelType.UNKNOWN,
                error_message=message,
            )

    def describe_adapter(self, name: str) -> dict[str, Any]:
        """Report SDK metadata for an in-memory adapter without invoking discovery."""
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

    def validate_adapter(self, name: str) -> dict[str, Any]:
        """Validate an in-memory SDK registration and probe adapter discovery."""
        result = self.describe_adapter(name)
        if name in self._adapters:
            disc = self.safe_discover(name)
            if not disc.healthy and "isolated" in disc.notes:
                result["errors"].append(disc.notes)
                result["valid"] = False
        return result


def default_registry(
    disabled_names: set[str] | None = None, *, enable_offline_process_adapter: bool = False,
    opencode_binary: str | None = None,
    local_adapter_configs: dict[str, dict[str, Any]] | None = None,
    free_tier_adapter_configs: dict[str, dict[str, Any]] | None = None,
    api_adapter_configs: dict[str, dict[str, str]] | None = None,
) -> AdapterRegistry:
    registry = AdapterRegistry(
        [ClaudeAdapter(), CodexAdapter(), AgyAdapter()],
        disabled_names=disabled_names,
    )
    registry.configure_opencode_binary(opencode_binary)
    registry.discover_optional_clis()
    for name, kind in API_ADAPTERS.items():
        adapter = kind()
        if api_adapter_configs and name in api_adapter_configs:
            registry.configure_builtin_api(name, api_adapter_configs[name])
        elif adapter.is_installed():
            registry.register(adapter)
    if enable_offline_process_adapter is True:
        registry.register(OfflineProcessAdapter(), opt_in_approved=True)
    for name, settings in (local_adapter_configs or {}).items():
        registry.register(OpenAICompatLocalAdapter(name, **settings))
    for name, settings in (free_tier_adapter_configs or {}).items():
        registry.register(OpenAICompatFreeTierAdapter(name, **settings))
    return registry
