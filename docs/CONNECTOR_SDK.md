# Tool Connector SDK 1.0 compatibility checks

Use `oksoko.connector_kit.ConnectorContractChecks` in a standard-library `unittest` suite. Supply a fresh `ToolConnector` fixture, the expected connector ID and declared actions, and one declared action that requires operator confirmation.

```python
# tests/test_connector_contract.py
import unittest

from oksoko.connector_kit import ConnectorContractChecks

from my_connector import make_offline_connector


class MyConnectorContractTests(ConnectorContractChecks, unittest.TestCase):
    expected_connector_id = "my-connector"
    expected_actions = frozenset({"read", "update"})
    approval_action = "update"

    def make_connector(self):
        return make_offline_connector()
```

With Oksoko and your connector importable, run the checks from your project root.

```sh
python -m unittest discover -s tests -p 'test_connector_contract.py' -v
```

The kit uses a fresh, in-memory `ConnectorRegistry` for each test. It checks declared capability discovery, default denial and exact workspace/project grants, confirmation with the matching digest, rejection of a wrong digest or replay, and approval consumption when dispatch raises.

Keep fixture construction, metadata, and `requires_approval()` offline and free of authentication. The kit substitutes in-memory stubs for `dry_run()` and `execute()`. Test those handlers separately with an offline backend if you need to verify connector-specific behavior.
