# Panel API: project-bound v0.7.6 routes

> **Status.** These project-bound JSON routes were introduced in v0.7.6 and remain active in v0.8.x. In v0.8.4, the separate `GET /api/update` endpoint gained a read-only, counts-only `client_integrations` summary.

These JSON routes give the local panel quota history, two-round council evidence and decisions, campaign state and `verify-readonly` receipt summaries. They reuse the existing engine, council, campaign and quota reporting code. They add no new storage and no UI.

## Common rules

- **Authentication.** Every route needs the panel bearer token or a panel session cookie. With a session cookie, a `POST` must also send `X-Oksoko-CSRF` with the session's CSRF token.
- **Origin.** A `POST` must send exactly one `Origin` header that matches the panel origin. A `GET` that sends a foreign `Origin` is refused with `403`.
- **Project binding.** Every path starts with `/api/projects/{project_id}/`. On every request the server resolves the registered project and re-verifies its directory binding (`require_project` with the expected project ID). A moved or replaced directory returns `409` with code `project_binding_changed`. An invalid project ID returns `400`. An unregistered project returns `404`.
- **Control context.** A managed worker cannot call these routes (`403`). Operator actions also need a writable state store (`403` when the store is read-only).
- **Output.** Responses are redacted with `redact_data`. Path fields (`directory`, `canonical_path`, `repo_path`, `file`, …) are dropped. Known local roots that remain inside text are replaced with `[PATH]`. Raw council reports, receipt output tails and receipt command lines are never returned.
- **Strict input.** A JSON body must use `Content-Type: application/json` and contain exactly the documented keys with exact JSON types. `true` is not an integer. A query parameter that a route does not document returns `400`.
- **Errors.** An error body is `{"error": "<localized text>", "code": "<stable code>"}`. It can also contain a short, path-free `detail` string.

| Status | Codes |
|---|---|
| 400 | `invalid_fields`, `confirmation_required`, `invalid_path`, `invalid_run_id`, `invalid_council_id`, `invalid_finding_id`, `invalid_campaign_id`, `invalid_query`, `campaign_invalid`, `receipt_schema` |
| 404 | `run_missing`, `council_missing`, `finding_missing`, `campaign_missing`, `unknown_action` |
| 409 | `project_binding_changed`, `stale_revision`, `stale_claim`, `council_decision_rejected`, `council_state_unsafe`, `campaign_multi_project`, `campaign_project_changed`, `campaign_rejected`, `receipt_project_mismatch` |

## Quota history

`GET /api/projects/{project_id}/quota-history[?run_id=ID]`

This returns `quota_reporting.project_history` for the project. It is read-only and never runs a provider probe.

- Without `run_id`, it returns the project's latest 100 measurements.
- With `run_id`, give either a task ID of this project (`tsk-` followed by 12 hex characters) or a council ID of this project (32 hex characters).
- The response contains `project_id`, `run_id`, `attempts`, `measurement_count`, `missing_end`, `attribution` (always `pool_observation_only`), the aggregate fields and `breakdowns`.
- An unknown run returns `404 run_missing`.

## Councils

`GET /api/projects/{project_id}/councils`

This lists up to 50 of the project's councils, newest first. Each entry contains `council_id`, `status`, `phase`, `rounds`, `fix`, `synthesis_status`, `audit_status`, `resolution_revision`, `unresolved_count`, `finding_count` and `complete`. The response also contains `unreadable`, the count of council directories that failed validation, and `truncated`.

`GET /api/projects/{project_id}/councils/{council_id}`

This reads the council through `Council.read`, which derives synthesis, merge and split validity again on each read. The response contains:

- `outcome`: the value of `council_outcome`.
- `evidence.rounds.{n}.members`: provider, report ID, status, code, accessible reports, plus the Round 2 evaluated reports and per-part delivery and evaluation state.
- `evidence.rounds.{n}.reports`: report ID, provider, task ID and SHA-256. Report text is not included.
- `evidence.frozen_binding`, `evidence.round_1_snapshot`, `evidence.round_2_transfer` (the packet plan with byte ranges and digests), `evidence.round_2_complete` and `evidence.incomplete_reports`.
- `decisions.round_2`: the validated `DISSENT` and `CHANGED` decisions. `decisions.round_2_issues`: the rejected decision lines.
- `decisions.findings`: the finding tracking records, including split lineage and dissent references.
- `decisions.missing_findings`, `decisions.split_issues`, `decisions.unresolved_loss` and `decisions.history`.
- `resolution_revision`: the revision that operator actions must name.

### Operator decisions

`POST /api/projects/{project_id}/councils/{council_id}/findings/{finding_id}/resolve`

```json
{"action": "accept", "rationale": "Confirmed", "expected_revision": 0, "confirm": true}
```

- `action` is one of `accept`, `reject` or `merge`.
- `target` is optional and is used only for `merge`.
- `rationale` is optional. `Council.resolve` requires it for `reject` and for a claim with recorded Round 2 dissent.

`POST /api/projects/{project_id}/councils/{council_id}/findings/{finding_id}/split`

```json
{"spans": ["0:120", "120:240"], "expected_revision": 0, "confirm": true}
```

`rationale` is optional here too. URL-encode the finding ID (`alpha%3AF-01`).

Both actions behave as follows:

- They need `confirm: true`.
- `expected_revision` must equal the council's current `resolution_revision`. Otherwise the server returns `409 stale_revision` and changes nothing.
- A request that council validation rejects returns `409 council_decision_rejected` with a `detail`. Examples: the finding is already decided, a span leaves text uncovered, or a merge creates a cycle.
- On success the route returns the updated council view.

## Campaigns

The panel binds every request to one project. A campaign whose registry binding or current charter covers more than one project **fails closed**:

- It appears in the list as `{"campaign_id", "scope": "multi_project", "project_count", "detail_available": false}`.
- Every detail read and operator action for it returns `409 campaign_multi_project`.

Use `oksoko campaign` for multi-project campaigns. A campaign that is not bound to the requesting project returns `404 campaign_missing`.

`GET /api/projects/{project_id}/campaigns`

This lists up to 100 campaigns bound to the project. Single-project entries contain `owner`, `profile`, `fence`, `charter_version`, `expires_at`, `lease_live` and `offer_sequence`.

`GET /api/projects/{project_id}/campaigns/{campaign_id}[?after=N&limit=M]`

This returns `CampaignStore.show` for a single-project campaign:

- the claim header and `lease_live`
- every charter version with its SHA-256
- the journal after sequence `after` (default 0), with `limit` between 1 and 500 (default 100)
- `next_after`
- `tracked_tasks`

### Operator actions

`POST /api/projects/{project_id}/campaigns/{campaign_id}/{action}`

Each write also requires a private `holder_proof` in the authenticated JSON body. Encode the 32-byte campaign holder credential as 64 lowercase hex characters. Before a manual or quota nomination, the successor generates and retains a fresh random proof and gives the current holder only its SHA-256 digest, encoded as 64 lowercase hex characters. The current holder submits that digest as `successor_proof_digest` alongside their own `holder_proof`. The successor supplies the committed proof as `holder_proof` for takeover. For recovery after lease expiry, the operator supplies a new proof without an offer. Other writes require the current holder's proof. Keep the raw proof out of URLs, logs and shared records. Omit it for `check-takeover`.

The public claim fields and reviewed charter version are shown below. Supply the private field separately in the same body for writes.

```json
{"owner": "director-a", "fence": 1, "expected_charter_version": 1, "confirm": true}
```

| Action | Extra fields |
|---|---|
| `renew` | none |
| `reconcile` | none |
| `checkpoint` | `kind`, `summary`; optional `task_id`, `candidate_sha`, `evidence` (list of journal sequences) |
| `nominate` | `target`, `profile`, `mode` (`manual` or `quota`), `reason`, `successor_proof_digest` |
| `withdraw` | `offer` |
| `check-takeover` | `target`, `profile`, `mode`. Include `offer` for manual and quota previews. Omit `confirm` and `holder_proof`. |
| `takeover` | `target`, `profile`, `mode` (`manual`, `quota` or `recovery`), `reason`. Include `offer` for manual and quota takeovers. |

How the server handles an action:

- A checkpoint is always bound to the requesting project.
- The server compares `expected_charter_version` with the current version (`409 stale_revision`) and `owner` and `fence` with the current claim (`409 stale_claim`).
- The campaign store then applies its own fencing, lease, charter authority and project identity checks. A stale or foreign claim inside the store also returns `409 stale_claim`.
- Manual and quota takeovers verify the presented proof against the selected offer in the transaction. A proof mismatch or an older offer without a binding returns `409 stale_claim`. Reissue unbound offers through `nominate`. Responses and journal entries omit the digest. The preview checks eligibility without checking possession of the proof.
- Quota takeovers resolve file-backed registrations and quota policy from the same current configuration snapshot. The transaction repeats the check with current cached observations. A removed profile or a named observation older than the current configuration is rejected with `409 campaign_rejected`.
- `create` and `revise` are not available in the panel. Charter authoring stays in the CLI.

## verify-readonly receipt summaries

`POST /api/projects/{project_id}/receipts/verify-readonly`

```json
{"receipt": { "schema_version": "1", "...": "the complete JSON written by oksoko verify-readonly --receipt" }}
```

The server never reads a receipt from a path. The client sends the receipt JSON in the body (at most 256 KiB). The server stores nothing. It checks the receipt as follows:

1. The receipt must have exactly the schema-version-1 fields and types, and a matching isolation mode and enforcement pair. Otherwise it returns `400 receipt_schema`.
2. `repo_path` must equal the project's registered directory exactly. A receipt from a parent directory, a subdirectory or a separate checkout returns `409 receipt_project_mismatch`.
3. The server recomputes the canonical receipt digest and compares the recorded `ok` and `source_integrity_ok` values with the fields they derive from.
4. The server compares `head_sha` with the project's current Git HEAD, read locally and read-only.

The summary contains:

- `verified`: true only when the digest is valid, the fields are consistent and `ok` is true.
- `digest_valid`, `issues` (`digest_mismatch`, `inconsistent_fields`, `source_changed`, `command_failed`, `head_changed`, `head_unknown`), `head_sha` and `head_current`.
- The isolation fields, tree digests, exit status, duration, `command_sha256` and `command_argc`.
- `unittest`: the `Ran N tests` and `OK` or `FAILED (...)` result parsed from the output tail, or `null`.
- `persisted: false`.

The repository path, command line and output tails are not echoed.

## Known limitations

- Council decisions check `expected_revision` before calling `Council.resolve` or `Council.split`, and those calls take the council's operator lock. Two decisions that both pass the revision check at the same moment are still serialized by the lock. The second one fails if its finding was already decided. It is not refused purely because the revision changed.
- A campaign action checks the claim and charter version before the campaign store transaction. The store re-checks the claim inside its transaction, so a concurrent fence change still fails as `stale_claim`. A concurrent charter revision always changes the fence as well.
- Receipt summaries prove only that a receipt is internally consistent and bound to this project's directory. They do not prove that the receipt was produced on this machine.
