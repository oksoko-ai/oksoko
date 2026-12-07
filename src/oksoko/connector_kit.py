"""Reusable offline unittest checks for Tool Connector SDK 1.0."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from unittest.mock import patch

from oksoko.connectors import ConnectorError, ConnectorRegistry, ToolConnector
from oksoko.security import redact_secrets

CONNECTOR_SDK_VERSION = "1.0"

__all__ = [
    "CONNECTOR_SDK_VERSION",
    "ConnectorContractChecks",
    "ConnectorContractReport",
    "ReferenceConnector",
    "reference_connectors",
    "verify_connector_contract",
]


class ConnectorContractChecks:
    """Mix into unittest.TestCase and supply a fresh offline connector fixture.

    Set expected_connector_id, expected_actions, and approval_action to the
    expected inventory and one action that requires operator confirmation.
    The kit reads metadata and calls the fixture's approval policy. It stubs
    dry_run and execute to exercise registry dispatch with in-memory data.
    """

    expected_connector_id: str
    expected_actions: frozenset[str]
    approval_action: str

    def make_connector(self) -> ToolConnector:
        """Return a fresh connector whose construction and policy work offline."""
        raise NotImplementedError("Override make_connector() to return an offline connector fixture")

    def _connector_contract_fixture(self):
        connector = self.make_connector()
        registry = ConnectorRegistry([connector])
        request = ("workspace", "project", self.expected_connector_id, self.approval_action)
        self.assertIn(self.approval_action, self.expected_actions)
        return connector, registry, request

    def test_connector_contract_discovery_and_grants(self) -> None:
        connector, registry, request = self._connector_contract_fixture()
        workspace, project, connector_id, action = request
        inventory = {
            "connector_id": connector_id,
            "contract_version": "1.0",
            "allowed_actions": sorted(self.expected_actions),
            "authorized_actions": [],
        }
        self.assertEqual(registry.list_connectors(workspace, project), [inventory])

        # An approval-exempt stub lets this test isolate the grant check on execute.
        with (
            patch.object(connector, "requires_approval", return_value=False),
            patch.object(connector, "dry_run") as preview,
            patch.object(connector, "execute", return_value={"status": "ok"}) as execute,
        ):
            operations = (registry.dry_run, registry.prepare_approval, registry.execute)
            for operation in operations:
                with self.subTest(operation=operation.__name__), self.assertRaises(ConnectorError):
                    operation(*request, {})

            for scope in (("", project), (workspace, "")):
                with self.subTest(scope=scope), self.assertRaises(ConnectorError):
                    registry.allow(*scope, connector_id, action)
            with self.assertRaises(ConnectorError):
                registry.allow(workspace, project, connector_id, "")

            registry.allow(*request)
            self.assertEqual(
                registry.list_connectors(workspace, project),
                [{**inventory, "authorized_actions": [action]}],
            )
            for scope in (("other-workspace", project), (workspace, "other-project")):
                self.assertEqual(registry.list_connectors(*scope), [inventory])
                for operation in operations:
                    with self.subTest(scope=scope, operation=operation.__name__), self.assertRaises(ConnectorError):
                        operation(*scope, connector_id, action, {})
            preview.assert_not_called()
            execute.assert_not_called()
            self.assertEqual(registry.execute(*request, {}), {"status": "ok"})
            execute.assert_called_once_with(action, {})

    def test_connector_contract_confirmation_and_replay(self) -> None:
        connector, registry, request = self._connector_contract_fixture()
        registry.allow(*request)
        parameters = {"message": "offline fixture"}
        with (
            patch.object(connector, "dry_run", return_value={"preview": "offline"}) as preview,
            patch.object(connector, "execute", return_value={"status": "ok"}) as execute,
        ):
            approval = registry.prepare_approval(*request, parameters)
            self.assertEqual(approval.preview, {"preview": "offline"})
            preview.assert_called_once_with(self.approval_action, parameters)
            with self.assertRaises(ConnectorError):
                registry.execute(*request, parameters)
            wrong_digest = "0" * 64 if approval.digest != "0" * 64 else "1" * 64
            with self.assertRaises(ConnectorError):
                registry.execute(*request, parameters, approval_token=approval.token, approval_digest=wrong_digest)
            execute.assert_not_called()

            confirmation = {"approval_token": approval.token, "approval_digest": approval.digest}
            self.assertEqual(registry.execute(*request, parameters, **confirmation), {"status": "ok"})
            with self.assertRaises(ConnectorError):
                registry.execute(*request, parameters, **confirmation)
            execute.assert_called_once_with(self.approval_action, parameters)

    def test_connector_contract_failure_consumes_approval(self) -> None:
        connector, registry, request = self._connector_contract_fixture()
        registry.allow(*request)
        failure = RuntimeError("offline connector execution failed")
        with (
            patch.object(connector, "dry_run", return_value={"preview": "offline"}),
            patch.object(connector, "execute", side_effect=failure) as execute,
        ):
            approval = registry.prepare_approval(*request, {})
            confirmation = {"approval_token": approval.token, "approval_digest": approval.digest}
            with self.assertRaises(RuntimeError) as raised:
                registry.execute(*request, {}, **confirmation)
            self.assertIs(raised.exception, failure)
            with self.assertRaises(ConnectorError):
                registry.execute(*request, {}, **confirmation)
            execute.assert_called_once_with(self.approval_action, {})


# ---------------------------------------------------------------------------
# Offline compatibility verifier
# ---------------------------------------------------------------------------

_PROBE_SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
_SCOPE = ("verifier-workspace", "verifier-project")


@dataclass(frozen=True)
class ConnectorContractReport:
    """Result of verify_connector_contract. Details never contain secrets."""

    connector_id: str
    sdk_version: str
    checks: tuple[tuple[str, bool, str], ...]

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(passed for _, passed, _ in self.checks)

    @property
    def failures(self) -> tuple[str, ...]:
        return tuple(name for name, passed, _ in self.checks if not passed)


def _raises(call: Any, error: type[BaseException] = ConnectorError) -> bool:
    try:
        call()
    except error:
        return True
    except Exception:  # noqa: BLE001 - a different failure is not the expected rejection
        return False
    return False


def _describe(exc: BaseException) -> str:
    return redact_secrets(f"{type(exc).__name__}: {exc}")[:200]


def verify_connector_contract(
    connector: ToolConnector,
    *,
    expected_actions: Iterable[str] | None = None,
    approval_action: str | None = None,
) -> ConnectorContractReport:
    """Verify a connector against Tool Connector SDK 1.0 without any I/O.

    Each check uses a fresh in-memory registry and replaces the instance's
    dry_run and execute with stubs, so connector handlers never run. Only
    metadata and requires_approval() are called. The function returns a report
    and does not raise for contract violations.

    With no explicit approval_action, a read-only connector is checked for
    tokenless execution and for single-use confirmation when supplied.
    """
    raw_id = getattr(connector, "connector_id", "")
    connector_id = raw_id if isinstance(raw_id, str) else ""
    checks: list[tuple[str, bool, str]] = []
    workspace, project = _SCOPE

    if getattr(connector, "contract_version", None) != CONNECTOR_SDK_VERSION:
        checks.append(("sdk_version", False, "contract_version is not " + CONNECTOR_SDK_VERSION))
        return ConnectorContractReport(connector_id, CONNECTOR_SDK_VERSION, tuple(checks))
    checks.append(("sdk_version", True, "ok"))

    try:
        ConnectorRegistry([connector])
        declared = sorted(connector.allowed_actions)
        action = approval_action
        if action is None:
            action = next((a for a in declared if connector.requires_approval(a) is not False), declared[0])
    except Exception as exc:  # noqa: BLE001
        checks.append(("registration", False, _describe(exc)))
        return ConnectorContractReport(connector_id, CONNECTOR_SDK_VERSION, tuple(checks))
    request = (workspace, project, connector_id, action)

    def discovery(registry: ConnectorRegistry) -> str | None:
        listed = registry.list_connectors(workspace, project)
        if len(listed) != 1 or listed[0]["connector_id"] != connector_id:
            return "connector is not discoverable"
        entry = listed[0]
        if entry["authorized_actions"]:
            return "discovery reports grants before any were made"
        if expected_actions is not None and set(entry["allowed_actions"]) != set(expected_actions):
            return "declared actions differ from the expected inventory"
        if action not in entry["allowed_actions"]:
            return "approval action is not declared"
        return None

    def ceiling(registry: ConnectorRegistry) -> str | None:
        with patch.object(connector, "dry_run", return_value={}), \
                patch.object(connector, "execute", return_value={}) as execute:
            for op in (registry.dry_run, registry.prepare_approval, registry.execute):
                if not _raises(lambda op=op: op(*request, {})):
                    return f"{op.__name__} ran without a grant"
            if not _raises(lambda: registry.allow(workspace, project, connector_id, "undeclared-action")):
                return "grant above the declared action ceiling was accepted"
            if not _raises(lambda: registry.allow("", project, connector_id, action)):
                return "grant without a workspace was accepted"
            if not _raises(lambda: registry.allow(workspace, "", connector_id, action)):
                return "grant without a project was accepted"
            registry.allow(*request)
            for scope in (("other-workspace", project), (workspace, "other-project")):
                if registry.list_connectors(*scope)[0]["authorized_actions"]:
                    return "grant leaked into another scope"
                if not _raises(lambda scope=scope: registry.dry_run(*scope, connector_id, action, {})):
                    return "grant usable from another scope"
            if execute.called:
                return "execute ran during the ceiling check"
        return None

    def approval(registry: ConnectorRegistry) -> str | None:
        requires_approval = connector.requires_approval(action) is not False
        if not requires_approval and approval_action is not None:
            return "approval action does not require approval"
        registry.allow(*request)
        params = {"probe": "approval"}
        with patch.object(connector, "dry_run", return_value={"preview": "offline"}), \
                patch.object(connector, "execute", return_value={"status": "ok"}) as execute:
            ticket = registry.prepare_approval(*request, params)
            if requires_approval:
                if not _raises(lambda: registry.execute(*request, params)):
                    return "executed without approval"
            else:
                if registry.execute(*request, params) != {"status": "ok"} or execute.call_count != 1:
                    return "read-only execution did not dispatch without approval"
                execute.reset_mock()
            wrong = "0" * 64 if ticket.digest != "0" * 64 else "1" * 64
            if not _raises(lambda: registry.execute(
                    *request, params, approval_token=ticket.token, approval_digest=wrong)):
                return "executed with a wrong digest"
            if not _raises(lambda: registry.execute(
                    *request, {"probe": "changed"}, approval_token=ticket.token, approval_digest=ticket.digest)):
                return "approval applied to different parameters"
            if execute.called:
                return "execute ran before a valid approval"
            confirm = {"approval_token": ticket.token, "approval_digest": ticket.digest}
            if registry.execute(*request, params, **confirm) != {"status": "ok"}:
                return "confirmed execution did not dispatch"
            if not _raises(lambda: registry.execute(*request, params, **confirm)):
                return "approval was reusable"
            if execute.call_count != 1:
                return "execute call count is wrong"
        return None

    def redaction(registry: ConnectorRegistry) -> str | None:
        probe = f"Authorization: Bearer {_PROBE_SECRET} token={_PROBE_SECRET}"
        if _PROBE_SECRET in redact_secrets(probe):
            return "secret redaction did not mask the probe credential"
        registry.allow(*request)
        failure = RuntimeError(f"upstream rejected token {_PROBE_SECRET}")
        params = {"token": _PROBE_SECRET}
        with patch.object(connector, "dry_run", return_value={"preview": "offline"}), \
                patch.object(connector, "execute", side_effect=failure):
            ticket = registry.prepare_approval(*request, params)
            text = repr(ticket)
            if _PROBE_SECRET in text or ticket.token in text:
                return "approval repr exposes secret material"
            if not _raises(lambda: registry.execute(
                    *request, params, approval_token=ticket.token, approval_digest=ticket.digest), RuntimeError):
                return "failure did not propagate"
            if connector.requires_approval(action) is not False:
                try:
                    registry.execute(*request, params)
                except ConnectorError as exc:
                    if _PROBE_SECRET in str(exc):
                        return "registry error exposes parameter secrets"
        return None

    def failure_handling(registry: ConnectorRegistry) -> str | None:
        registry.allow(*request)
        failure = RuntimeError("offline connector execution failed")
        with patch.object(connector, "dry_run", return_value={}), \
                patch.object(connector, "execute", side_effect=failure) as execute:
            ticket = registry.prepare_approval(*request, {})
            confirm = {"approval_token": ticket.token, "approval_digest": ticket.digest}
            try:
                registry.execute(*request, {}, **confirm)
            except RuntimeError as exc:
                if exc is not failure:
                    return "failure was replaced"
            else:
                return "failure was swallowed"
            if not _raises(lambda: registry.execute(*request, {}, **confirm)):
                return "approval survived a failed execution"
            if execute.call_count != 1:
                return "failed action was retried"
        return None

    for name, check in (
        ("capability_discovery", discovery),
        ("workspace_permission_ceiling", ceiling),
        ("single_use_approval", approval),
        ("secret_redaction", redaction),
        ("failure_handling", failure_handling),
    ):
        try:
            problem = check(ConnectorRegistry([connector]))
        except Exception as exc:  # noqa: BLE001 - report instead of raising
            problem = _describe(exc)
        checks.append((name, problem is None, problem or "ok"))
    return ConnectorContractReport(connector_id, CONNECTOR_SDK_VERSION, tuple(checks))


# ---------------------------------------------------------------------------
# Reference offline connector descriptors
# ---------------------------------------------------------------------------

# connector_id -> (read-only actions, side-effecting actions, scope description)
_REFERENCE_DESCRIPTORS: dict[str, tuple[frozenset[str], frozenset[str], str]] = {
    "github": (frozenset({"list_issues", "read_pull_request"}),
               frozenset({"comment", "create_issue"}), "repository"),
    "gitlab": (frozenset({"list_issues", "read_merge_request"}),
               frozenset({"comment", "create_issue"}), "project"),
    "web_research": (frozenset({"search", "fetch_page"}), frozenset({"save_note"}), "public-web"),
    "calendar": (frozenset({"list_events"}), frozenset({"create_event", "cancel_event"}), "calendar"),
    "social": (frozenset({"read_mentions"}), frozenset({"publish_post", "reply"}), "account"),
}


class ReferenceConnector(ToolConnector):
    """Descriptor-only connector. It never opens a socket or reads credentials.

    dry_run and execute return deterministic in-memory dictionaries so that
    operators can study the contract shape. A real connector replaces them.
    Read actions are approval-exempt; side-effecting actions need approval.
    """

    def __init__(self, connector_id: str) -> None:
        reads, writes, scope = _REFERENCE_DESCRIPTORS[connector_id]
        self.connector_id = connector_id
        self.read_actions = reads
        self.write_actions = writes
        self.scope = scope
        self.allowed_actions = reads | writes

    def descriptor(self) -> dict[str, Any]:
        return {
            "connector_id": self.connector_id,
            "contract_version": self.contract_version,
            "scope": self.scope,
            "read_actions": sorted(self.read_actions),
            "write_actions": sorted(self.write_actions),
            "network": False,
        }

    def requires_approval(self, action: str) -> bool:
        return action not in self.read_actions

    def dry_run(self, action: str, parameters: dict[str, Any]) -> dict[str, Any]:
        if action not in self.allowed_actions:
            raise ConnectorError("Unknown connector action")
        return {"connector": self.connector_id, "action": action, "offline": True,
                "parameter_keys": sorted(parameters)}

    def execute(self, action: str, parameters: dict[str, Any]) -> dict[str, Any]:
        return {**self.dry_run(action, parameters), "status": "offline-reference"}


def reference_connectors() -> list[ReferenceConnector]:
    """Fresh reference connectors for github, gitlab, web_research, calendar, social."""
    return [ReferenceConnector(connector_id) for connector_id in _REFERENCE_DESCRIPTORS]
