"""Run the public connector contract checks against an in-process fixture."""

import unittest

from oksoko.connector_kit import ConnectorContractChecks
from oksoko.connectors import ToolConnector


class OfflineConnector(ToolConnector):
    connector_id = "offline-example"
    allowed_actions = frozenset({"record", "read"})

    def requires_approval(self, action):
        return action != "read"

    def dry_run(self, action, parameters):
        raise AssertionError("The kit must stub the fixture's preview handler")

    def execute(self, action, parameters):
        raise AssertionError("The kit must stub the fixture's execution handler")


class OfflineConnectorContractTests(ConnectorContractChecks, unittest.TestCase):
    expected_connector_id = "offline-example"
    expected_actions = frozenset({"record", "read"})
    approval_action = "record"

    def make_connector(self):
        return OfflineConnector()
