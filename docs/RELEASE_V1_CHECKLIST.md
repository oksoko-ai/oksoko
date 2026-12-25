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
| Schemas 2, 5 and 6 migrate to the current `SCHEMA_VERSION` while preserving existing rows and SQLite integrity. A future schema (`SCHEMA_VERSION + 1`) is refused without changing the database in writable, read-only and immutable modes. | [Schema release invariants](../tests/test_v04_release_invariants_v1.py) |

Run the focused regression pack offline and record the exit status and expected platform skips with the candidate SHA.

```bash
PYTHONPATH=src:tests python3 -B -W default -m unittest -v test_v04_release_invariants_v1 test_v04_tui_and_packaging test_v04_acp_and_release_docs test_v04_observability.EventCatalogTests
```

The macOS suite now runs on every push and pull request. Physical checks on the release candidate remain open. See the [macOS evidence from v0.4.3](archive/VERIFICATION_HISTORY.md#physical-macos-evidence-from-v043).

## Scheduled post-stabilization gates

- [ ] **Physical Windows walkthrough.** Deferred to dedicated Windows test session (offline CI active on `windows-latest`). Record installation, first-run setup, supported operations, and expected refusals.
- [ ] **Consolidated independent validation (R-4).** Record candidate evidence for the offline suite, installation and rollback, platform matrix, live provider and External Director checks, and local and continuity walkthroughs. [Independent validation plan](#consolidated-independent-validation-plan-v040-to-v10)

## Consolidated Independent Validation Plan (v0.4.0 to v1.0)

Use the same reviewed candidate commit and wheel across all checks. Review the capability and invariant tables above and record one outcome per table row and matrix entry. All candidate checks below start **NOT VERIFIED**. Record **PASS** when the stated evidence is present, **FAIL** when the observed behavior violates the criterion, and **BLOCKED** when a prerequisite is unavailable. Include the reason and available evidence for blocked checks.

Use two disposable registered projects with distinct marker files, separate Oksoko state, and disposable native client profiles. Keep the installed Oksoko source separate from work projects. Record candidate SHA, wheel SHA-256, UTC time, OS and architecture, Python and Git versions, provider or client versions, and the evidence location. Retain sanitized commands, exit codes, attempt and receipt IDs, launch counts, redacted quota and billing classifications, and before/after file digests. Use synthetic markers in negative tests and keep prompts, real credentials, owner keys, full provider logs, and personal identifiers out of the report.

Complete offline checks first. Live generation requires operator approval for the selected profiles, confirmation of subscription use and disabled overage, and a per-row turn limit and deadline. Use fixtures for synthetic quota exhaustion and billing refusals. Stop the affected check on unexpected dispatch, paid evidence, cross-project output, a scope change, an unverified completion, or a process group that remains active after cancellation.

### Offline artifacts and platform matrix

Run the following from the reviewed source tree on each Linux interpreter and the available native macOS interpreters using an isolated home and no provider credentials. Use pre-staged build tools and wheels to keep the build and install offline.

```bash
PYTHONPATH=src python -B -W default -m unittest discover -s tests -v
python -m pip wheel --no-index --no-deps --no-build-isolation --wheel-dir dist .
python -m venv "$validation_dir/venv"
"$validation_dir/venv/bin/python" -m pip install --no-index --no-deps "$candidate_wheel"
```

Use absolute paths for the validation directory and candidate wheel. In a shell outside the checkout with `PYTHONPATH` unset, run the installed `oksoko --version`, `oksoko setup check`, and `oksoko paths`. Inspect installed metadata and check that the packaged symbol and `oksoko.adapter_kit` are available from the wheel. Use the recorded wheel digest to confirm which artifact was installed on each platform.

| Check | Procedure | PASS evidence | FAIL evidence |
| --- | --- | --- | --- |
| Offline full suite | Run the command above and review skips. Include the v1 invariant suite, ACP and packaging tests, and Flight Recorder catalog checks. | Exit 0, test and skip totals, and expected platform-specific skips accounted for. | Failed or missing regression coverage, unexpected skips, or dependence on live credentials. |
| Wheel installation | Build offline, install into a fresh venv, and run the installed CLI and package checks outside the source tree. | Recorded SHA-256, expected version, successful diagnostics, bundled symbol and adapter kit, and zero runtime dependencies in metadata. | Missing assets, version mismatch, dependency download, or imports resolving to the source tree. |
| Upgrade and rollback (schema 2/5/7/8 → 9) | For each source schema, seed a project and representative records supported by that version. Stop services, back up SQLite consistently and snapshot the roots from `oksoko paths`. Open with the candidate in writable mode. Test the original version on a disposable copy of the migrated state. Stop the candidate, save its state separately, restore the original backup and roots with ownership markers intact, and reinstall the exact original artifact. | Verify schema 9 and compare record IDs, tasks, checkpoints, Panel history and delivery digests where present. The original version refuses schema 9 and reads the restored records. Record SQLite integrity and foreign-key checks and both exit codes. | Data loss, integrity failure, an older version opening schema 9 or unreadable restored state. |
| Linux x86_64, Python 3.11 / 3.12 / 3.13 | Record a separate result for each interpreter. Run full suite and wheel installation. Verify wrapper install, update, default uninstall and safe purge in an isolated home. | Three interpreter records, successful CLI diagnostics, and expected ownership and state preservation during wrapper lifecycle. | Missing interpreter evidence, lost state, overwritten foreign wrapper or failing install/lifecycle assertion. |
| Physical macOS arm64 | Use native ARM64 Python. Run `bash scripts/mac_live_check.sh --sha256 <expected-sha256> <wheel>` and retain its report. Run the source suite separately. Exercise guarded start/cancel, safe Git restore and rollback, and wrapper install/update/uninstall using disposable state. | Native arm64 architecture, matching hash, successful wheel and lifecycle records, and preserved checkout and state during rollback checks. | Architecture mismatch, checksum or package failure, unexpected process retention, or overwritten checkout bytes. |
| Physical Windows | **Deferred to dedicated Windows test session (offline CI active on `windows-latest`)**. At that session, record native installation, first-run setup, supported state and process operations, Git delivery, and expected refusals for unsupported paths. Record the candidate's offline Windows CI result separately. | Native walkthrough and CI evidence recorded for the candidate. | Native regression, unsupported operation silently proceeding, or failing Windows CI. |

Follow the [installation and rollback guide](INSTALLATION.md#upgrade-and-rollback-schema-migrations) for root discovery and backup handling.

### Live native provider admission and handover

For each provider, first capture `oksoko agents list --json`, project allowlist, quota and `oksoko route explain --json` in the isolated profile. Use a registered Git fixture for Antigravity. Run a bounded, read-only fixture request with `oksoko --project <fixture> --json run --agent <profile> --scope read_only --timeout 120 --idempotent '<fixture prompt>'`. The prompt should request a known marker or digest. Compare the result and terminal evidence with the Flight Recorder attempt. Record zero-model-turn probes separately from generation.

| Check | Procedure | PASS evidence | FAIL evidence |
| --- | --- | --- | --- |
| Claude Code (`claude`) | Compare official `auth status` metadata to Oksoko classification. Verify a permitted subscription turn and refusal for a known Console/API or unverified billing fixture. | Expected marker, verified terminal result, one authorized launch on the selected profile, and zero on refusals. | Unbound or ambiguous billing admitted, unsupported terminal result accepted, or wrong profile or scope. |
| Codex (`codex`) | Compare native sign-in and official rate-limit metadata with Oksoko's profile and quota windows. Run an approved subscription turn and a known API or unverified billing refusal. | Bound profile and matching window percentages and resets when provided, verified terminal result, and zero model turns for denied admission. | Paid or ambiguous session admitted, fabricated capacity, or mismatched pool/profile. |
| Antigravity (`agy`) | Check the selected profile's native usage and credits for the selected model group. Run one approved isolated write in the Git fixture and, with `os_readonly_sandbox` on, one read-only turn. Check refusal of a read-only turn without this setting, and using missing or paid billing evidence and a project outside the authorized context. | Actual model group, profile and pool are recorded, verified completion for the allowed job, and zero model turns for refusal cases. | Missing or paid credits evidence accepted, wrong model pool, or dispatch outside project authority. |
| Effort argv | Use a model and an explicit `--effort` value supported by the candidate adapter's model catalog and installed provider. Capture sanitized argv at launch and the recorded model/effort in trace. Check an unsupported model/effort pair and provider with no effort support. | Installed provider accepts the emitted argv and trace matches the effective model and effort. Unsupported combinations stop before launch. | Ignored or malformed flag, wrong attribution, or launch after admission refusal. |
| Multi-account handover | Register two approved profiles and compare quota pool identities. Check `oksoko handover --plan --json` and `oksoko handover --to <profile>` with a safe checkpoint. Use fixture quota observations for a reserved or denied pool and shared-pool exclusion. Verify the next approved turn under the chosen account. | New fence and correct profile/pool, prior fence rejected, checkpoint carried forward, and no launch in the reserved or denied pool. | Same-pool bypass, wrong account, lost checkpoint, concurrent live lease or unexpected attempt. |

### Six-direction External Director MCP pilot

Use each native originating client and an isolated, project-bound worker profile. Generate the entry with `oksoko --project <fixture> integrate --dry-run --external-worker <profile> --external-owner-key-file <private-key-file> --external-dispatch` and install the reviewed entry in the disposable client. The Antigravity originating client uses its ACP client integration with the same managed worker job contract. Verify preflight, reserve, start, disconnect and reconnect, then retrieve the same receipt. Repeat the request and check that the authorized launch count stays at one. Run one separately approved cancellation case per direction after observing a running worker. Try receipt access with a different project or key and reuse the request ID with changed text.

| Originating client → managed worker | PASS evidence per direction | FAIL evidence per direction |
| --- | --- | --- |
| Claude Code → Codex | Completed and canceled receipts, expected marker, one authorized launch per receipt after replay, unchanged fixture/HEAD/index, and released lease and process group. | Wrong worker, duplicate dispatch, cross-project or cross-owner access, or cancellation acknowledged before process exit. |
| Claude Code → Antigravity (`os_readonly_sandbox` on) | Same receipt and isolation evidence, with actual Antigravity profile and model-group quota. | Same failure criteria or mismatched Antigravity profile/pool. |
| Codex → Claude Code | Same receipt and isolation evidence, including Codex's native tool approval outcome. | Same failure criteria or dispatch without native tool approval. |
| Codex → Antigravity (`os_readonly_sandbox` on) | Same receipt and isolation evidence, including native tool approval and the Antigravity model-group quota. | Same failure criteria, unapproved dispatch or mismatched pool. |
| Antigravity → Claude Code | Same receipt and isolation evidence, including the result returned to the originating Antigravity session. | Same failure criteria or missing originating-client result. |
| Antigravity → Codex | Same receipt and isolation evidence, including the originating result and actual Codex account pool. | Same failure criteria, missing originating result or mismatched pool. |

Use the [External Director connection and authorization guide](design/EXTERNAL_DIRECTOR.md#local-connection-and-job-ownership) for key handling, receipt calls and known client requirements.

### Local adapters, observability and continuity

For the loopback check, use the disposable config path reported by `oksoko paths`. Add `"local-smoke": {"enabled": true, "base_url": "http://127.0.0.1:11434/v1", "model": "<pre-staged-model>"}` under `adapter_configs` and include `local-smoke` in the fixture project's allowlist. Validate the registration with `oksoko adapters validate local-smoke --json`. Select it as a worker, for example with `run --agent <approved-director> --scope read_only --timeout 120 --delegate 'local-smoke:Report the fixture marker' 'Verify the worker result'`. Include the director turn in the approved budget.

| Check | Procedure | PASS evidence | FAIL evidence |
| --- | --- | --- | --- |
| Local loopback Ollama / OpenAI-compatible | Use an already-running loopback-only endpoint and dispatch one text-only read-only worker request. Test a non-loopback URL and `workspace_write` refusal before contact. Include a synthetic credential marker in a controlled reply to confirm redaction. | One request to the numeric loopback endpoint, verified completion, no credential header or write scope, and redacted trace and stored output. | External traffic, accepted write request, unverified completion, or exposed secret marker. |
| Flight Recorder, rerun and Guardian | Trace a bounded fixture run. Compare task, attempts, checkpoint and verified result. Run `rerun <task-id>` before `--confirm`, change an admission condition between them, then verify a permitted rerun separately. Turn Guardian on for one project, seed a review finding, and run `guardian check` on both projects. Exercise cross-project task IDs and managed-worker refusal with offline fixtures. | Trace reflects actual launch and terminal receipt. Preview is read-only. Confirm uses current admission, creates a distinct linked task on permitted replay, and preserves the source. Guardian reports only its opted-in project's findings. | Original task mutation, replay bypass, secret exposure, sibling data, or an unexpected state change on inspection. |
| Telegram continuity | With a disposable bot and allowlisted private chat, submit and approve one read-only fixture job, restart at a recorded queue/job state, and reply to the result. Exercise a quota-paused job's alternative-profile prompt or a cancel, and follow an explicitly shared Panel report. | Exact job reconciled once, follow-up carries bounded context in the same project, and any new account run gets a separate approval and job. Unshared reports remain inaccessible. | Duplicate dispatch, lost context, action before approval, wrong project, secret exposure, or access to an unshared report. |
| Local ACP bridge | Start `oksoko acp-serve --project <fixture> --read-only --worker <profile>`. Send `initialize`, `session/new` and a text-only `session/prompt`. Reconnect with the same private owner key and explicit idempotency key to recover a receipt. Cancel a running sample via `session/cancel` and poll `session/status`. Test a sibling cwd, wrong owner, client MCP server injection and attempted write scope. | One authorized read-only launch after replay, result in `session/update`, expected terminal receipt, and canceled process group exited before completion. Rejected inputs add zero launches. | Scope or owner bypass, premature canceled receipt, duplicate launch, or missing result or receipt. |

Use the [CLI and integration usage guide](USAGE.md) and [adapter documentation](ADAPTERS.md) for exact settings and supported commands.

### Release evidence and decision

For each entry record the outcome, candidate commit and artifact hash, environment, commands and exit codes, expected versus observed behavior, and sanitized evidence reference. For a failure, record the affected invariant, fix, and matching regression before retesting. Retain blocked or deferred outcomes in the handoff. The independent reviewer records a GO/NO-GO recommendation and disposition of open findings. The product owner makes the publication decision.
