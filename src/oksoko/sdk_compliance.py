"""Offline host-contract checks for SDK 1.0 adapter and connector fixtures."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from unittest.mock import patch

from oksoko.adapter_kit import verify_adapter_contract
from oksoko.adapters.base import AdapterCapabilities, BaseAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.billing import BillingEvidence
from oksoko.config import PLUGIN_PERMISSIONS
from oksoko.connector_kit import verify_connector_contract
from oksoko.connectors import ToolConnector
from oksoko.models import CapabilitySupport
from oksoko.security import redact_data


@dataclass(frozen=True)
class ComplianceReport:
    """Stable CI result. Plugin-supplied strings never appear in the report."""

    checks: tuple[tuple[str, bool], ...]

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(passed for _, passed in self.checks)

    def to_dict(self) -> dict:
        return {"sdk_version": "1.0", "ok": self.ok, "checks": dict(self.checks)}


def verify_connector_compliance(connector: ToolConnector, *, expected_actions: Iterable[str] | None = None,
                                approval_action: str | None = None) -> ComplianceReport:
    try:
        report = verify_connector_contract(connector, expected_actions=expected_actions, approval_action=approval_action)
        checks = [(name, passed) for name, passed, _ in report.checks]
        checks.append(("approval_declarations", all(type(connector.requires_approval(action)) is bool
                                                    for action in connector.allowed_actions)))
    except Exception:
        return ComplianceReport((("connector_contract", False),))
    return ComplianceReport(tuple(checks))


def verify_adapter_compliance(adapter: BaseAdapter, *,
                              permission_ceiling: Iterable[str] = PLUGIN_PERMISSIONS) -> ComplianceReport:
    checks = []
    try:
        registry = AdapterRegistry([adapter], opt_in_approved=True)
        name = adapter.name
        manifest = registry.get_manifest(name)
        checks.append(("sdk_version", adapter.contract_version == manifest.contract_version == "1.0"))
        ceiling = PLUGIN_PERMISSIONS.intersection(permission_ceiling)
        checks.append(("declared_permissions", isinstance(manifest.declared_permissions, tuple)
                       and set(manifest.declared_permissions) <= ceiling))
        if not manifest.trusted and not registry.is_offline_process(name):
            observed = registry.safe_discover(name).to_dict()
            checks.append(("discovery_redaction", redact_data(observed) == observed))
            checks.extend((key, passed) for key, passed, _ in verify_adapter_contract(adapter).checks
                          if key != "sdk_version")
        caps = adapter.capabilities()
        checks.append(("capability_discovery", isinstance(caps, AdapterCapabilities)
                       and all(isinstance(value, CapabilitySupport) for value in vars(caps).values())
                       and registry.safe_capabilities(name) == caps))
        for mode in ("unknown", "paid_api"):
            denial = registry.billing_denial(name, BillingEvidence(mode), {})
            checks.append((f"denies_{mode}", denial is not None))

        canary = "sdk-offline-private-canary"
        method = "discover_for" if adapter.uses_native_context else "discover"
        with patch.object(adapter, method, side_effect=RuntimeError(f"Authorization: Bearer {canary}")):
            failure = registry.safe_discover(name)
        checks.append(("fault_isolation", not failure.healthy and "(isolated)" in failure.notes))
        checks.append(("secret_redaction", canary not in failure.notes))
    except Exception:
        checks.append(("adapter_contract", False))
    return ComplianceReport(tuple(checks))
