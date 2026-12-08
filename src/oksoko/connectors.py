"""Operator-side SDK for trusted tool connectors and scoped action approval."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Iterable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from oksoko.security import SecurityError

CONNECTOR_CONTRACT_VERSION = "1.0"


class ConnectorError(SecurityError):
    """A connector contract, authorization, or confirmation was rejected."""


class ToolConnector(ABC):
    """Trusted connector code. Dry runs must be free of side effects."""

    connector_id: str
    contract_version = CONNECTOR_CONTRACT_VERSION
    allowed_actions: frozenset[str]

    def requires_approval(self, action: str) -> bool:
        """Return False only for actions that cannot have side effects."""
        return True

    @abstractmethod
    def dry_run(self, action: str, parameters: dict[str, Any]) -> Any:
        """Describe the effect of executing these parameters."""

    @abstractmethod
    def execute(self, action: str, parameters: dict[str, Any]) -> Any:
        """Perform the action. Operators should dispatch via ConnectorRegistry."""


_verified_request: ContextVar[tuple[ToolConnector, str, dict[str, Any], str] | None] = ContextVar(
    "_verified_request", default=None,
)


def _consume_verified_approval(connector: ToolConnector, action: str, parameters: dict[str, Any]) -> None:
    """Require a verified registry dispatch for this exact request snapshot."""
    request = _verified_request.get()
    if request is None or request[0] is not connector or request[1] != action or request[2] is not parameters:
        raise ConnectorError("A verified registry approval is required")
    _verified_request.set(None)
    try:
        serialized = json.dumps(parameters, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ConnectorError("Connector parameters changed after approval") from None
    if serialized != request[3]:
        raise ConnectorError("Connector parameters changed after approval")


class LocalEchoConnector(ToolConnector):
    """Offline reference connector that echoes JSON parameters."""

    connector_id = "local-echo"
    allowed_actions = frozenset({"echo"})

    def requires_approval(self, action: str) -> bool:
        return action != "echo"

    def dry_run(self, action: str, parameters: dict[str, Any]) -> dict[str, Any]:
        return {"action": action, "parameters": parameters}

    def execute(self, action: str, parameters: dict[str, Any]) -> dict[str, Any]:
        return self.dry_run(action, parameters)


@dataclass(frozen=True)
class ConnectorApproval:
    """An operator preview paired with a short-lived confirmation credential."""

    preview: Any = field(repr=False)
    digest: str
    token: str = field(repr=False)
    expires_in_seconds: float


def _json_value(value: Any) -> bool:
    kind = type(value)
    if kind is dict:
        return all(type(key) is str and _json_value(item) for key, item in value.items())
    if kind is list:
        return all(_json_value(item) for item in value)
    return value is None or kind in (str, int, float, bool)


class ConnectorRegistry:
    """Process-local allowlist and approvals for exact workspace/project pairs.

    Use this registry from trusted operator code. Connector registration grants
    no action permissions, including for previews. Pending approvals are lost
    when this registry is discarded.
    """

    def __init__(self, connectors: Iterable[ToolConnector] = (), *, approval_ttl_seconds: float = 300) -> None:
        if not math.isfinite(approval_ttl_seconds) or approval_ttl_seconds <= 0:
            raise ValueError("Connector approval lifetime must be positive and finite")
        self._ttl = approval_ttl_seconds
        self._connectors: dict[str, ToolConnector] = {}
        self._grants: dict[tuple[str, str, str], set[str]] = {}
        self._pending: dict[str, tuple[tuple[str, str, str, str], str, float]] = {}
        self._lock = threading.Lock()
        for connector in connectors:
            self.register(connector)

    def register(self, connector: ToolConnector, *, replace: bool = False) -> None:
        if (not isinstance(connector, ToolConnector)
                or connector.contract_version != CONNECTOR_CONTRACT_VERSION
                or not isinstance(connector.connector_id, str) or not connector.connector_id
                or not isinstance(connector.allowed_actions, frozenset) or not connector.allowed_actions
                or not all(isinstance(action, str) and action for action in connector.allowed_actions)):
            raise ConnectorError("Invalid tool connector contract")
        with self._lock:
            previous = self._connectors.get(connector.connector_id)
            if previous is not None:
                if not replace or previous.allowed_actions != connector.allowed_actions:
                    raise ConnectorError("Tool connector ID is already registered")
                self._pending = {key: entry for key, entry in self._pending.items()
                                 if entry[0][2] != connector.connector_id}
            self._connectors[connector.connector_id] = connector

    def allow(self, workspace_id: str, project_id: str, connector_id: str, action: str) -> None:
        """Allow one declared action for an exact scope."""
        if not workspace_id or not project_id:
            raise ConnectorError("Connector grants require both a workspace and a project")
        with self._lock:
            connector = self._connectors.get(connector_id)
            if connector is None or action not in connector.allowed_actions:
                raise ConnectorError("Unknown tool connector or action")
            self._grants.setdefault((workspace_id, project_id, connector_id), set()).add(action)

    def revoke(self, workspace_id: str, project_id: str, connector_id: str, action: str) -> None:
        """Remove an action grant and invalidate approvals issued under it."""
        scope = (workspace_id, project_id, connector_id, action)
        grant = (workspace_id, project_id, connector_id)
        with self._lock:
            connector = self._connectors.get(connector_id)
            if connector is None or action not in connector.allowed_actions:
                raise ConnectorError("Unknown tool connector or action")
            actions = self._grants.get(grant)
            if actions is not None:
                actions.discard(action)
                if not actions:
                    del self._grants[grant]
            self._pending = {key: entry for key, entry in self._pending.items() if entry[0] != scope}

    def list_connectors(self, workspace_id: str, project_id: str) -> list[dict[str, Any]]:
        """Describe registered connectors and the actions granted in this scope."""
        with self._lock:
            return [
                {
                    "connector_id": connector_id,
                    "contract_version": connector.contract_version,
                    "allowed_actions": sorted(connector.allowed_actions),
                    "authorized_actions": sorted(
                        connector.allowed_actions.intersection(
                            self._grants.get((workspace_id, project_id, connector_id), ())
                        )
                    ),
                }
                for connector_id, connector in sorted(self._connectors.items())
            ]

    def _request(
        self, workspace_id: str, project_id: str, connector_id: str, action: str, parameters: dict[str, Any],
    ) -> tuple[ToolConnector, str, dict[str, Any]]:
        with self._lock:
            connector = self._connectors.get(connector_id)
            if (connector is None or action not in connector.allowed_actions
                    or action not in self._grants.get((workspace_id, project_id, connector_id), ())):
                raise ConnectorError("Tool connector action is not authorized in this workspace and project")
        try:
            if type(parameters) is not dict or not _json_value(parameters):
                raise ValueError
            serialized = json.dumps(parameters, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (ValueError, TypeError, RecursionError) as exc:
            raise ConnectorError("Connector parameters must be a finite JSON object") from exc
        binding = json.dumps([workspace_id, project_id, connector_id, connector.contract_version, action, serialized])
        return connector, hashlib.sha256(binding.encode("ascii")).hexdigest(), json.loads(serialized)

    def dry_run(
        self, workspace_id: str, project_id: str, connector_id: str, action: str, parameters: dict[str, Any],
    ) -> Any:
        connector, _, snapshot = self._request(workspace_id, project_id, connector_id, action, parameters)
        return connector.dry_run(action, snapshot)

    def preview(
        self, workspace_id: str, project_id: str, connector_id: str, action: str, parameters: dict[str, Any],
    ) -> tuple[Any, ConnectorApproval | None]:
        """Preview a granted action and issue an approval only when required."""
        scope = (workspace_id, project_id, connector_id, action)
        connector, digest, snapshot = self._request(*scope, parameters)
        preview = connector.dry_run(action, snapshot)
        approval = None
        if connector.requires_approval(action) is not False:
            approval = self._issue_approval(scope, connector, digest, preview)
        return preview, approval

    def _discard_expired(self, now: float) -> None:
        self._pending = {key: entry for key, entry in self._pending.items() if entry[2] > now}

    def prepare_approval(
        self, workspace_id: str, project_id: str, connector_id: str, action: str, parameters: dict[str, Any],
    ) -> ConnectorApproval:
        """Preview an action and issue a token for an operator to confirm."""
        scope = (workspace_id, project_id, connector_id, action)
        connector, digest, snapshot = self._request(*scope, parameters)
        preview = connector.dry_run(action, snapshot)
        return self._issue_approval(scope, connector, digest, preview)

    def _issue_approval(
        self, scope: tuple[str, str, str, str], connector: ToolConnector, digest: str, preview: Any,
    ) -> ConnectorApproval:
        workspace_id, project_id, connector_id, action = scope
        token = secrets.token_hex(32)
        key = hashlib.sha256(token.encode("ascii")).hexdigest()
        with self._lock:
            if (self._connectors.get(connector_id) is not connector
                    or action not in self._grants.get((workspace_id, project_id, connector_id), ())):
                raise ConnectorError("Tool connector authorization changed during preview")
            now = time.monotonic()
            self._discard_expired(now)
            self._pending[key] = (scope, digest, now + self._ttl)
        return ConnectorApproval(preview, digest, token, self._ttl)

    def execute(
        self, workspace_id: str, project_id: str, connector_id: str, action: str, parameters: dict[str, Any],
        *, approval_token: str | None = None, approval_digest: str | None = None,
    ) -> Any:
        """Execute an authorized action. Presenting its token and digest confirms it."""
        connector, digest, snapshot = self._request(workspace_id, project_id, connector_id, action, parameters)
        confirmation_supplied = approval_token is not None or approval_digest is not None
        verified = None
        if connector.requires_approval(action) is not False or confirmation_supplied:
            if (not isinstance(approval_token, str) or len(approval_token) != 64 or not approval_token.isascii()
                    or not isinstance(approval_digest, str) or not approval_digest.isascii()
                    or not hmac.compare_digest(approval_digest, digest)):
                raise ConnectorError("Connector approval is missing or does not match the action")
            key = hashlib.sha256(approval_token.encode("ascii")).hexdigest()
            with self._lock:
                self._discard_expired(time.monotonic())
                pending = self._pending.get(key)
                if pending is None or not hmac.compare_digest(pending[1], digest):
                    raise ConnectorError("Connector approval is expired, already used, or does not match the action")
                # Consume before dispatch, even if the connector later fails.
                del self._pending[key]
            verified = (connector, action, snapshot, json.dumps(snapshot, sort_keys=True, allow_nan=False))
        context_token = _verified_request.set(verified)
        try:
            return connector.execute(action, snapshot)
        finally:
            _verified_request.reset(context_token)


def real_connectors(*, custom_api_hosts: Iterable[str] | None = None) -> list[ToolConnector]:
    """Create the opt-in real connectors. Registration and grants remain explicit."""
    from oksoko.connector_github import GitHubConnector
    from oksoko.connector_web_research import WebResearchConnector

    from oksoko.connector_scoped_api import CustomAPIConnector, GitLabConnector

    connectors = [GitHubConnector(), WebResearchConnector(), GitLabConnector()]
    if custom_api_hosts is not None:
        connectors.append(CustomAPIConnector(custom_api_hosts))
    return connectors
