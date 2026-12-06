"""Reusable offline unittest checks for Tool Connector SDK 1.0."""

from __future__ import annotations

from unittest.mock import patch

from oksoko.connectors import ConnectorError, ConnectorRegistry, ToolConnector

__all__ = ["ConnectorContractChecks"]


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
