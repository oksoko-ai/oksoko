# v0.4 to v1.0 release checklist

Use the v0.4 feature ledger and invariant tests to check the stabilized release candidate. File links identify automated coverage. Record the candidate commit and test results before the v1.0 release decision.

| v0.4 capability | Automated coverage |
| --- | --- |
| Social Media and Research presets, workspace-bound conversations, and verified Panel delivery previews | [Workspace workflows and delivery](../tests/test_v04_workspace_workflows_and_delivery.py), [Web conversations](../tests/test_web_conversations.py) |
| Four-layer memory with scoped data controls, plus Simple and Expert Panel modes in English and Turkish | [Memory](../tests/test_v04_four_layer_memory.py), [Panel modes and localization](../tests/test_v04_panel_i18n_modes.py) |
| Shared workflows across Panel, CLI, and MCP, with a read-only terminal viewer | [Shared workflows](../tests/test_work_panel.py), [Terminal snapshots](../tests/test_v04_tui_and_packaging.py) |
| Model and effort attribution, verified outcome evidence, and explainable routing policies | [Attribution](../tests/test_v04_model_attribution.py), [Effort](../tests/test_v04_model_effort.py), [Outcomes](../tests/test_v04_outcome_evidence.py), [Routing](../tests/test_v04_route_explain_and_policies.py) |
| Local OpenAI-compatible adapter, adapter compatibility kit, process-isolated plugins, and asynchronous MCP cancellation | [Local adapter](../tests/test_v04_local_openai_adapter.py), [Adapter kit](../tests/test_v04_adapter_kit.py), [Plugin registry](../tests/test_v04_plugin_registry.py), [Subprocess and MCP](../tests/test_v04_subprocess_plugin_and_mcp_cancel.py) |
| Connectors and artifact registry, verified delivery, and scoped context and failure memory | [Connectors and artifacts](../tests/test_v04_connectors_and_artifacts.py), [Execution controls](../tests/test_v04_execution_controls.py) |
| Flight Recorder, trace access, rerun planning, retention controls, and opt-in Guardian checks | [Flight Recorder](../tests/test_v04_observability.py), [Trace surfaces](../tests/test_v04_obs_mcp_and_metadata.py), [Reruns and retention](../tests/test_v04_rerun_and_retention.py), [Guardian](../tests/test_v04_guardian.py) |
| Windows path, state ownership, and platform guard coverage | [Windows platform](../tests/test_v04_windows_platform.py) |
| Offline packaging checks for the bundled symbol, importable adapter kit, and public-tree export exclusions | [Packaging](../tests/test_v04_tui_and_packaging.py) |

## Cross-cutting release invariants (R-2)

| Invariant | Enforcing tests |
| --- | --- |
| Admission checks project binding, operator context, quota, permission ceilings, and fencing at launch | [Permission parity](../tests/test_v04_permission_parity.py), [Store and leases](../tests/test_store_and_leases.py) |
| Explicit approval binds schedules, connector actions, and delivery application to their reviewed scope or digest | [Shared workflows](../tests/test_work_panel.py), [Connector approvals](../tests/test_v04_connectors_and_artifacts.py), [Delivery verification](../tests/test_v04_execution_controls.py) |
| Isolation confines write workers, enforces workspace boundaries, and guards subprocess plugin startup | [Permission parity](../tests/test_v04_permission_parity.py), [Memory isolation](../tests/test_v04_four_layer_memory.py), [Subprocess and MCP](../tests/test_v04_subprocess_plugin_and_mcp_cancel.py) |
| Billing authorization binds evidence to the actual profile and fails closed on paid or unverified access | [Billing rules](../tests/test_rc9_billing.py), [Profile binding](../tests/test_v02_auth_profile_binding.py), [Routing policies](../tests/test_v04_route_explain_and_policies.py) |
| Replay safety deduplicates requests and preserves persisted permissions, uncertain outcomes, and retained evidence | [Resume integrity](../tests/test_rc9_resume_integrity.py), [Release invariants](../tests/test_release_invariants.py), [Reruns and retention](../tests/test_v04_rerun_and_retention.py) |
| Observability keeps event emitters and the catalog in sync, redacts secrets, and scopes read surfaces | [Catalog and timelines](../tests/test_v04_observability.py), [Trace surfaces](../tests/test_v04_obs_mcp_and_metadata.py), [Terminal snapshots](../tests/test_v04_tui_and_packaging.py) |
| Trace, rerun, Guardian, route explain, memory, TUI, and ACP refuse both managed-worker markers and a worker identified through process ancestry. Project-bound tasks, workflow jobs, findings, routes, workspace memory, and ACP sessions stay scoped. | [Project release invariants](../tests/test_v04_release_invariants_v1.py), [ACP lifecycle](../tests/test_v04_acp_and_release_docs.py), [Terminal snapshots and packaging](../tests/test_v04_tui_and_packaging.py) |
| Confirmed reruns honor current quota reserves, allowlists, and billing evidence. Cancellation at the launch gate prevents execution. The original task, attempts, journal and checkpoint are preserved. | [Rerun release invariants](../tests/test_v04_release_invariants_v1.py), [Reruns and retention](../tests/test_v04_rerun_and_retention.py) |
| Explicit read-only MCP exposes exactly `oksoko_status`, `oksoko_quota`, `oksoko_read_memory`, `oksoko_trace`, and `oksoko_route_explain`. Hidden tools, malformed calls, notifications, and sibling-project requests leave state unchanged. | [Read-only MCP release invariants](../tests/test_v04_release_invariants_v1.py) |
| Registered `local-*`, `free-*`, and subprocess adapters reject paid admission and `workspace_write` before dispatch. Accepted text runs redact secrets from results, traces and persisted files. | [Adapter release invariants](../tests/test_v04_release_invariants_v1.py), [Free-tier paid holds](../tests/test_v04_spend_and_free_tier.py), [Subprocess plugins](../tests/test_v04_subprocess_plugin_and_mcp_cancel.py) |
| Schemas 2, 5 and 6 migrate to schema 7 while preserving existing rows and SQLite integrity. Schema 8 is refused without changing the database in writable, read-only and immutable modes. | [Schema release invariants](../tests/test_v04_release_invariants_v1.py) |

Run the focused regression pack offline and record the exit status and expected platform skips with the candidate SHA.

```bash
PYTHONPATH=src:tests python3 -B -W default -m unittest -v test_v04_release_invariants_v1 test_v04_tui_and_packaging test_v04_acp_and_release_docs test_v04_observability.EventCatalogTests
```

## Physical macOS evidence from v0.4.3

The December 5, 2026 field test on Apple Silicon (Darwin 27.2.0, Python 3.13.2) covered wrapper installation and update from v0.4.2 to v0.4.3 (`80ad3b0`), offline MCP discovery, migration from schema 1 to 7 with the project and checkpoint preserved, and a connected Claude Code read-only MCP entry. Claude Code, Codex with a separate profile, and Antigravity completed read-only Panel jobs. All three start-gate regression tests passed on that Mac.

The full macOS suite still needs a passing result on the release candidate. The earlier hosted run on `bd55c56` failed on all three Python versions. The candidate plan also covers wheel and lifecycle checks, write and handover flows, failover, model-group quota, Telegram, and ACP beyond this field test. [Hosted run](https://github.com/oksoko-ai/oksoko/actions/runs/47494812543) · [Validation plan](../LIVE_SMOKE_TEST_PLAN.md#v040--v10-consolidated-independent-validation-plan)

## Scheduled post-stabilization gates

- [ ] **Physical Windows walkthrough.** Deferred to dedicated Windows test session (offline CI active on `windows-latest`). Record installation, first-run setup, supported operations, and expected refusals.
- [ ] **Consolidated independent validation (R-4).** Record candidate evidence for the offline suite, installation and rollback, platform matrix, live provider and External Director checks, and local and continuity walkthroughs. [Independent validation plan](../LIVE_SMOKE_TEST_PLAN.md#v040--v10-consolidated-independent-validation-plan)
