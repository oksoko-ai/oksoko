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

## Scoped HTTPS connectors

`real_connectors()` includes GitLab alongside GitHub and Web Research. To include
`custom_api`, pass `custom_api_hosts=["api.example.com"]`. Register and grant
each action for an exact workspace and project before dispatch.

| Connector | Action | Parameters |
| --- | --- | --- |
| gitlab | read_issue, read_merge_request | project (numeric ID as a string or namespace/project), iid (positive integer) |
| custom_api | get | url |
| custom_api | post, put, patch, delete | url and optional JSON body |

GitLab returns selected issue or merge request metadata from gitlab.com. For private
projects, construct `GitLabConnector(token=...)` from `oksoko.connector_scoped_api`
with an operator-supplied credential. The custom connector accepts JSON endpoints,
including HTTP-hosted MCP API requests. Use the registry's prepare/confirm flow
for every non-GET request, including read operations carried over POST. Review the
method, destination and body before confirming. Only grant GET for endpoints whose
GET semantics are read-only. Configure exact lowercase hosts serving HTTPS on port
443. All DNS answers must be public, and the socket connects directly to a validated
address with TLS hostname verification. Redirects are refused. The default request
deadline is 10 seconds and the default response cap is 1 MiB. Responses are JSON,
with sensitive fields and recognizable credentials masked.

Call `oksoko.sdk_compliance.verify_connector_compliance(connector)` on a fresh
offline fixture. Its `.ok` flag and JSON-compatible `.to_dict()` cover SDK version,
actions, grants, approval declaration types, confirmation, redaction and fault
handling through the registry. The registry tests stub action handlers. Test
the semantics, outputs and transport of individual handlers separately.
