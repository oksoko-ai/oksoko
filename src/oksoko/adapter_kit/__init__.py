"""Offline compatibility checks for third-party Oksoko adapters.

This is the documented extension point for adapter authors. Mix
``AdapterContractChecks`` into a standard-library ``unittest.TestCase`` and
return a fresh instance of your adapter from ``make_adapter()``::

    import unittest
    from oksoko.adapter_kit import AdapterContractChecks

    class MyAdapterContract(AdapterContractChecks, unittest.TestCase):
        def make_adapter(self):
            return MyAdapter()

The checks drive the real ``AdapterRegistry`` so they apply the same major
version, explicit opt-in, capability and fault-isolation rules that Oksoko
uses at runtime. They never call ``execute()`` or ``build_command()``, never
start processes, and never contact a provider. Your adapter's ``discover()``
and ``capabilities()`` must therefore be offline and deterministic when
invoked from your test fixture.

Oksoko's runtime never imports this package.
"""

from __future__ import annotations

from typing import Any, Iterable, NamedTuple

from oksoko.adapters.base import (
    ADAPTER_CONTRACT_MAJOR,
    AdapterCapabilities,
    AdapterDiscovery,
    BaseAdapter,
    RunRequest,
    RunResult,
)
from oksoko.adapters.registry import AdapterContractError, AdapterRegistry
from oksoko.models import CapabilitySupport, QuotaSnapshot
from oksoko.runner import ProcessResult
from oksoko.config import PLUGIN_PERMISSIONS
from oksoko.security import SecurityError, redact_secrets

ADAPTER_SDK_VERSION = "1.0"

__all__ = [
    "ADAPTER_SDK_VERSION",
    "AdapterContractChecks",
    "AdapterContractReport",
    "FailingDiscoveryFixture",
    "EXECUTION_METHODS",
    "verify_adapter_contract",
]

# Adapter methods that perform discovery or work. A refused registration must not reach any of them.
EXECUTION_METHODS = (
    "capabilities", "discover", "discover_for", "discover_native", "health_check",
    "probe_quota", "probe_quota_for", "build_command", "parse_output", "execute",
)


class FailingDiscoveryFixture(BaseAdapter):
    """Independent fixture whose discovery and probes always raise.

    The contract checks register it next to the adapter under test to show
    that one failing adapter does not disable or hide another.
    """

    name = "oksoko-kit-failing-discovery"
    binary_name = "oksoko-kit-failing-discovery"

    def capabilities(self) -> AdapterCapabilities:
        raise RuntimeError("fixture capabilities failure")

    def discover(self) -> AdapterDiscovery:
        raise RuntimeError("fixture discovery failure")

    def probe_quota(self) -> QuotaSnapshot:
        raise RuntimeError("fixture quota failure")

    def build_command(self, request: RunRequest) -> list[str]:
        raise RuntimeError("fixture must never be executed")

    def parse_output(self, proc: ProcessResult) -> RunResult:
        raise RuntimeError("fixture must never be executed")


class AdapterContractChecks:
    """unittest mixin with offline compatibility checks for one adapter.

    Subclasses must also inherit ``unittest.TestCase`` and override
    ``make_adapter()``. Each call must return a new instance.
    """

    def make_adapter(self) -> BaseAdapter:
        raise NotImplementedError("Override make_adapter() to return a fresh adapter instance")

    # --- helpers -------------------------------------------------------------

    def _fresh_adapter(self) -> BaseAdapter:
        adapter = self.make_adapter()
        self.assertIsInstance(adapter, BaseAdapter, "make_adapter() must return an AgentAdapter/BaseAdapter")
        self.assertTrue(adapter.name, "Adapter must define a non-empty name")
        self.assertNotEqual(adapter.name, FailingDiscoveryFixture.name, "Adapter name is reserved by the kit")
        return adapter

    def _register(self, registry: AdapterRegistry, adapter: BaseAdapter) -> str:
        try:
            registry.register(adapter, opt_in_approved=True)
        except (AdapterContractError, SecurityError) as exc:
            self.fail(f"Registry refused adapter {adapter.name!r} with explicit opt-in: {exc}")
        return adapter.name

    def _install_spies(self, adapter: BaseAdapter) -> list[str]:
        """Record calls to discovery and execution methods on this instance only."""
        calls: list[str] = []
        for method_name in EXECUTION_METHODS:
            original = getattr(adapter, method_name, None)
            if original is None:
                continue

            def spy(*args: Any, _name: str = method_name, _original: Any = original, **kwargs: Any) -> Any:
                calls.append(_name)
                return _original(*args, **kwargs)

            setattr(adapter, method_name, spy)
        return calls

    # --- checks --------------------------------------------------------------

    def test_contract_registers_with_explicit_opt_in(self) -> None:
        adapter = self._fresh_adapter()
        registry = AdapterRegistry()
        name = self._register(registry, adapter)
        self.assertIs(registry.get(name), adapter)
        manifest = registry.get_manifest(name)
        self.assertIsNotNone(manifest)
        self.assertFalse(manifest.trusted, "Third-party adapters are never trusted as built-in")
        self.assertNotEqual(manifest.source, "builtin")
        self.assertTrue(registry.is_enabled(name), "Adapter default profile must be enabled")

    def test_contract_missing_opt_in_is_blocked_before_execution(self) -> None:
        adapter = self._fresh_adapter()
        calls = self._install_spies(adapter)
        registry = AdapterRegistry()
        with self.assertRaises(SecurityError):
            registry.register(adapter)
        self.assertEqual(registry.names(), [])
        self.assertEqual(calls, [], "Adapter code ran before the opt-in refusal")

    def test_contract_incompatible_major_is_blocked_before_execution(self) -> None:
        adapter = self._fresh_adapter()
        try:
            adapter.contract_version = f"{ADAPTER_CONTRACT_MAJOR + 1}.0"
        except (AttributeError, TypeError) as exc:
            self.fail(f"contract_version must be a plain class attribute: {exc}")
        calls = self._install_spies(adapter)
        registry = AdapterRegistry()
        with self.assertRaises(AdapterContractError):
            registry.register(adapter, opt_in_approved=True)
        self.assertEqual(registry.names(), [])
        self.assertEqual(calls, [], "Adapter code ran before the contract version refusal")

    def test_contract_declared_versions_are_compatible(self) -> None:
        adapter = self._fresh_adapter()
        AdapterRegistry.validate_contract_version(adapter.contract_version)
        AdapterRegistry.validate_contract_version(adapter.manifest().contract_version)

    def test_contract_capabilities_are_explicit(self) -> None:
        adapter = self._fresh_adapter()
        # safe_capabilities() hides faults, so call the adapter directly first for a useful message.
        caps = adapter.capabilities()
        self.assertIsInstance(caps, AdapterCapabilities)
        for key, value in vars(caps).items():
            self.assertIsInstance(value, CapabilitySupport, f"Capability {key!r} must be a CapabilitySupport")
        registry = AdapterRegistry()
        name = self._register(registry, adapter)
        self.assertEqual(registry.safe_capabilities(name), caps)

    def test_contract_discovery_passes_registry_validation(self) -> None:
        adapter = self._fresh_adapter()
        registry = AdapterRegistry()
        name = self._register(registry, adapter)
        report = registry.validate_adapter(name)
        self.assertTrue(report["valid"], f"Registry validation failed: {report['errors']}")
        discovery = registry.safe_discover(name)
        self.assertNotIn("(isolated)", discovery.notes)
        self.assertEqual(discovery.provider, name)

    def test_contract_failing_neighbour_does_not_disable_adapter(self) -> None:
        adapter = self._fresh_adapter()
        registry = AdapterRegistry()
        registry.register(FailingDiscoveryFixture(), opt_in_approved=True)
        name = self._register(registry, adapter)

        failing = registry.safe_discover(FailingDiscoveryFixture.name)
        self.assertFalse(failing.healthy)
        self.assertIn("(isolated)", failing.notes)

        self.assertTrue(registry.is_enabled(name))
        self.assertIn(name, registry.names(only_enabled=True))
        report = registry.validate_adapter(name)
        self.assertTrue(report["valid"], f"Registry validation failed next to a failing adapter: {report['errors']}")
        self.assertNotIn("(isolated)", registry.safe_discover(name).notes)


# ---------------------------------------------------------------------------
# Offline programmatic verifier
# ---------------------------------------------------------------------------

# Permissions an in-process third-party adapter must not declare: they need a process-isolated host.
_ISOLATION_PERMISSIONS = frozenset({"workspace_write", "network"})
_MISSING = object()


class AdapterContractReport(NamedTuple):
    """Result of verify_adapter_contract. Details are redacted and never contain secrets."""

    adapter_name: str
    sdk_version: str
    checks: tuple[tuple[str, bool, str], ...]

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(passed for _, passed, _ in self.checks)

    @property
    def failures(self) -> tuple[str, ...]:
        return tuple(name for name, passed, _ in self.checks if not passed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "adapter_name": self.adapter_name,
            "sdk_version": self.sdk_version,
            "ok": self.ok,
            "checks": [{"name": n, "passed": p, "detail": d} for n, p, d in self.checks],
        }


def _describe(exc: BaseException) -> str:
    return redact_secrets(f"{type(exc).__name__}: {exc}")[:200]


class _spied:
    """Record calls to adapter methods on this instance and always restore it."""

    def __init__(self, adapter: BaseAdapter) -> None:
        self._adapter = adapter
        self._calls: list[str] = []
        self._saved: dict[str, Any] = {}

    def __enter__(self) -> list[str]:
        for method_name in EXECUTION_METHODS:
            original = getattr(self._adapter, method_name, None)
            if original is None:
                continue
            self._saved[method_name] = self._adapter.__dict__.get(method_name, _MISSING)

            def spy(
                *args: Any,
                _name: str = method_name,
                _original: Any = original,
                _calls: list[str] = self._calls,
                **kwargs: Any,
            ) -> Any:
                _calls.append(_name)
                return _original(*args, **kwargs)

            setattr(self._adapter, method_name, spy)
        return self._calls

    def __exit__(self, *_exc: Any) -> None:
        for method_name, previous in self._saved.items():
            if previous is _MISSING:
                self._adapter.__dict__.pop(method_name, None)
            else:
                self._adapter.__dict__[method_name] = previous


class _contract_version_override:
    def __init__(self, adapter: BaseAdapter, version: str) -> None:
        self._adapter = adapter
        self._version = version
        self._previous: Any = _MISSING

    def __enter__(self) -> None:
        self._previous = self._adapter.__dict__.get("contract_version", _MISSING)
        self._adapter.contract_version = self._version

    def __exit__(self, *_exc: Any) -> None:
        if self._previous is _MISSING:
            self._adapter.__dict__.pop("contract_version", None)
        else:
            self._adapter.__dict__["contract_version"] = self._previous


def verify_adapter_contract(
    adapter: BaseAdapter,
    *,
    permission_ceiling: Iterable[str] | None = None,
) -> AdapterContractReport:
    """Verify an adapter against Adapter SDK 1.0 without processes or network.

    The adapter is registered only in fresh in-memory registries. Only
    ``manifest()``, ``capabilities()`` and ``discover()`` are called, so your
    fixture must keep those offline. ``build_command()``, ``parse_output()``
    and ``execute()`` are never called. The function returns a report and does
    not raise for contract violations, including adapters whose methods raise.

    ``permission_ceiling`` limits the declared permissions (default: every
    permission Oksoko knows). An in-process third-party adapter may not declare
    ``workspace_write`` or ``network``: such adapters must declare
    ``requires_process_isolation`` and run through the process host, which the
    in-process registry refuses to load directly.
    """
    raw_name = getattr(adapter, "name", "")
    name = raw_name if isinstance(raw_name, str) else ""
    checks: list[tuple[str, bool, str]] = []

    def finish() -> AdapterContractReport:
        return AdapterContractReport(name, ADAPTER_SDK_VERSION, tuple(checks))

    def record(check: str, passed: bool = True, detail: str = "") -> bool:
        checks.append((check, passed, "ok" if passed else detail))
        return passed

    try:
        return _verify(adapter, name, permission_ceiling, record, finish)
    except Exception as exc:  # noqa: BLE001 - the verifier never raises on contract violations
        record("verifier", False, _describe(exc))
        return finish()


def _verify(adapter: Any, name: str, permission_ceiling: Iterable[str] | None, record: Any, finish: Any) -> Any:
    # 1. SDK contract_version and identity
    if getattr(adapter, "contract_version", None) != ADAPTER_SDK_VERSION:
        record("sdk_version", False, f"contract_version is not {ADAPTER_SDK_VERSION}")
        return finish()
    record("sdk_version")
    if not isinstance(adapter, BaseAdapter) or not name or name == FailingDiscoveryFixture.name:
        record("identity", False, "adapter must be a BaseAdapter with a unique non-empty string name")
        return finish()
    record("identity")

    # 2. Manifest, permission ceiling and isolation requirement
    try:
        manifest = adapter.manifest()
        AdapterRegistry.validate_contract_version(manifest.contract_version)
        permissions = tuple(manifest.declared_permissions)
        requires_isolation = manifest.requires_process_isolation is True
    except Exception as exc:  # noqa: BLE001
        record("manifest", False, _describe(exc))
        return finish()
    record("manifest")

    ceiling = frozenset(PLUGIN_PERMISSIONS if permission_ceiling is None else permission_ceiling)
    unknown = sorted(str(p) for p in permissions if not isinstance(p, str) or p not in PLUGIN_PERMISSIONS)
    over = sorted(str(p) for p in permissions if p not in ceiling)
    record("permission_ceiling", not unknown and not over, f"unknown={unknown} above_ceiling={over}")
    risky = sorted(_ISOLATION_PERMISSIONS.intersection(permissions))
    record("isolation_requirement", not (risky and not requires_isolation),
           f"in-process adapter declares {risky} without requires_process_isolation")

    # 3. Registry gates. Adapter code must not run before a refusal.
    with _spied(adapter) as calls:
        registry = AdapterRegistry()
        try:
            registry.register(adapter)
            refused = False
        except SecurityError:
            refused = True
        record("opt_in_required", refused and registry.names() == [] and calls == [],
               "adapter registered or ran without explicit opt-in")

        registry = AdapterRegistry()
        with _contract_version_override(adapter, f"{ADAPTER_CONTRACT_MAJOR + 1}.0"):
            try:
                registry.register(adapter, opt_in_approved=True)
                refused = False
            except AdapterContractError:
                refused = True
        record("incompatible_major_refused", refused and registry.names() == [] and calls == [],
               "incompatible major was accepted or adapter code ran first")

        registry = AdapterRegistry()
        try:
            registry.register(adapter, opt_in_approved=True)
        except SecurityError as exc:
            if requires_isolation:
                record("isolation_enforced", calls == [], "adapter code ran before the isolation refusal")
            else:
                record("registration", False, _describe(exc))
            return finish()
        except Exception as exc:  # noqa: BLE001
            record("registration", False, _describe(exc))
            return finish()
        if requires_isolation:
            record("isolation_enforced", False, "process-isolated adapter was loaded in-process")
            return finish()
        record("registration")
        record("no_calls_during_registration", calls == [], f"adapter code ran during registration: {calls}")
    entry = registry.get_manifest(name)
    record("untrusted_third_party", entry is not None and not entry.trusted and entry.source != "builtin",
           "third-party adapter was recorded as trusted/builtin")

    # 4. Capability discovery and discovery validation
    try:
        caps = adapter.capabilities()
        if not isinstance(caps, AdapterCapabilities):
            raise TypeError("capabilities() must return AdapterCapabilities")
        bad = sorted(k for k, v in vars(caps).items() if not isinstance(v, CapabilitySupport))
        if bad:
            raise TypeError(f"capabilities are not CapabilitySupport: {bad}")
        record("capabilities", registry.safe_capabilities(name) == caps, "registry capabilities differ")
    except Exception as exc:  # noqa: BLE001
        record("capabilities", False, _describe(exc))
    try:
        validation = registry.validate_adapter(name)
        record("discovery", bool(validation["valid"]), f"registry validation: {validation['errors']}")
        discovery = registry.safe_discover(name)
        record("discovery_not_isolated", "(isolated)" not in discovery.notes and discovery.provider == name,
               "discover() raised or reported another provider")
    except Exception as exc:  # noqa: BLE001
        record("discovery", False, _describe(exc))

    # 5. Failure handling: a failing neighbour is isolated and does not disable this adapter.
    neighbour = AdapterRegistry()
    neighbour.register(FailingDiscoveryFixture(), opt_in_approved=True)
    neighbour.register(adapter, opt_in_approved=True)
    failing = neighbour.safe_discover(FailingDiscoveryFixture.name)
    isolated = (not failing.healthy) and "(isolated)" in failing.notes
    still = neighbour.is_enabled(name) and "(isolated)" not in neighbour.safe_discover(name).notes
    record("failure_isolation", isolated and still, "failing neighbour was not isolated or disabled this adapter")
    return finish()
