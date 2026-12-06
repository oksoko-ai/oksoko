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

## Programmatic verifier and reference descriptors

The SDK exposes `CONNECTOR_SDK_VERSION` (`"1.0"`) and `verify_connector_contract(connector, *, expected_actions=None, approval_action=None)` for programmatic offline checks outside `unittest`:

- **SDK version:** verifies `connector.contract_version == CONNECTOR_SDK_VERSION`.
- **Capability discovery:** verifies declared actions are listed without pre-authorized grants.
- **Workspace permission ceilings:** verifies default denial, rejection of undeclared actions or empty scopes, and isolation across workspace/project pairs.
- **Single-use approval gates:** verifies approval requirement, digest/parameter binding, and replay rejection.
- **Secret redaction & failure handling:** verifies probe secrets are redacted and failed dispatches consume their approval without retrying.

`reference_connectors()` returns five offline reference descriptors (`github`, `gitlab`, `web_research`, `calendar`, and `social`) whose read actions skip approval while side-effect actions require explicit operator confirmation and make no network calls.
