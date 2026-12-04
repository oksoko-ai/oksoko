# External Director

## First development milestone

Start with Claude Code over local MCP, one registered Git project, one Codex
subscription profile, and one read-only request. Validate Antigravity's supported
local MCP client setup in parallel. The first pilot establishes the shared
workflow. All six client-to-worker routes are part of v0.4 acceptance.

## Authorization and delivery

- Bind the local MCP server to one project and an operator-selected worker
  profile for the first pilot. The client supplies the request and its request
  identifier. The operator binding fixes the worker, read-only scope, and
  normal priority.
- Separate permission to request an Oksoko job from permission to read project
  files. Treat the originating client as an authorized requester. The managed
  worker profile supplies the provider identity for subscription and quota
  admission.
- Keep project leases, fencing, cancellation, worker isolation and billing
  admission in Oksoko. Reuse managed execution rather than adding a second
  provider launch path. Preserve the current MCP director registration rules.
- Persist the owner, project, worker profile, normalized request and job ID
  before dispatch. Reuse the existing SQLite task identity and cancellation
  mechanisms where they meet the contract. The project and a generic director
  label are insufficient to authorize access to another client's job.
- A repeated request from the authorized owner returns the same job ID. A
  changed payload with the same request identity is refused. An interrupted
  request with uncertain dispatch evidence stays available for review. The MCP
  transport must remain responsive while a managed worker is active.
- A client can reconnect and retrieve or cancel its own job, even when its
  stdio session changed. Authenticate that access with a durable owner binding.
  Scope every action to the original project and job. Show cancellation as
  complete only after process exit is verified.

## Local connection and job ownership

The opt-in `mcp-serve --external-worker <profile>` preflight binds the project
and profile without starting a provider process. It shows whether a local quota
observation is present and fresh. The existing default MCP tool list stays
available without the opt-in. The managed dispatch path performs the final
authentication, quota, scope and billing checks before launch.

An experimental local connection can reserve and retrieve a durable receipt by
setting `--external-owner-key-file <path>` alongside `--external-worker <profile>`.
The operator places a purpose-specific, randomly generated 32-byte key encoded
as 64 lowercase hex characters in a private file outside the project. The
client reconnects using the same operator key file. SQLite stores only the key
fingerprint and the normalized description's digest. Reserving a receipt starts
no provider and enables no legacy MCP write tools.

To authorize execution for that project and profile, the operator adds
`--external-dispatch` on the local MCP server. The client reserves a job, then
calls `oksoko_external_job_start` with its job ID and matching description.
One supervisor can claim the job. It dispatches one managed read-only worker at
normal priority through the existing admission and startup gate. Within this
pilot the worker has no automatic failover. The local supervisor runs in a
separate process, acknowledges the claim before dispatch, and keeps running
when the client closes stdio. An interrupted claim with uncertain execution
stays available for review without starting again.

`oksoko_external_job_receipt` returns the state, job identity, linked task and
authorized launch count when available, and the bounded result on completion.
`oksoko_external_job_cancel` cancels a reservation before worker creation or
uses managed cancellation after task binding. The latter verifies process-group
exit before reporting cancellation. The same owner can open a new connection
to retrieve the result or cancel the job.

The current development database uses schema 5. Rehearse with
disposable state or a copy of existing state. A rollback to v0.3.0 requires
restoring a consistent schema-2 backup.

## Linux owner-server pilot results

The first live attempt reached the receipt tools in Claude Code 2.1.334. The
stdio process ended before the worker started. The pending receipt needed
review with zero authorized launches. This exposed a process lifetime
dependency, and the isolated project's stale lease was reconciled.

After detaching the supervisor, Claude Code 2.1.334 started a read-only job
with Codex CLI 0.172.0 and the configured `codex-4` subscription profile. The
preflight observed 99% remaining Codex quota against a 20% reserve. The client
closed its first turn while the job was pending. The resumed Claude
conversation retrieved the completed result with its README reference, the
actual profile and the quota pool. An explicit replay left exactly one
authorized worker launch. The public README fixture, Git index and HEAD were
unchanged, and no active project lease remained.

All six directions completed a read-only request using native clients on the
owner's Linux server. The originating conversation received the result. The
fixture's tracked content, Git index, HEAD and clean status were unchanged.
Each replay from another MCP connection returned the original receipt with
one authorized worker launch.

| Originating client | Managed worker | Completed receipt | Canceled receipt |
|---|---|---|---|
| Claude Code | `codex-4` | `ext-74b15fc086e04fc18ca72ad7ce7bdc7d` | `ext-c03701c8eb9248f490beb4f45ce07105` |
| Claude Code | `agy-2` | `ext-0625904be3ff49228185ccff3b31f8fe` | `ext-22e815e79e704035a6841eb88fa9be69` |
| Codex | `claude` | `ext-7c299a63ed8d4f11ab8c315a73452ae9` | `ext-106a642375d24a00a4f20ffae8a4b13c` |
| Codex | `agy-2` | `ext-7749ed2e083f406489f7e77d8c7bd699` | `ext-e0e5c0eb076d4b54ab3c5f42448cfb08` |
| Antigravity ACP | `claude` | `ext-7427a6e0ae824edca51bc692d4ce4d5f` | `ext-1f320ba213c646a28366c21a4bd2747d` |
| Antigravity ACP | `codex-4` | `ext-3fe24c43eda64d4e83816af2d91e8708` | `ext-d10e8b8e155e4503ab115afcb7b4f19b` |

For each cancellation, an authorized connection requested cancellation
after observing a running worker process group. The group exited before the
connection returned `canceled`. The originating conversation retrieved the
terminal state. Repeating dispatch retained one authorized launch. Each
fixture retained its original contents and released its project lease.

The runs used fresh Oksoko state linked to existing native subscription
sessions. Claude worker quota telemetry was unavailable in those fixtures and
was reported as unknown. The pilot preserved the existing admission policy
and used normal priority. In the initial Codex client tests its tool approval
policy stopped the calls before reservation. The passing runs approved only
the required Oksoko MCP tools in the individual client session.

## Antigravity client check

Antigravity CLI 1.5.24 registered the generated local stdio entry through
`agy mcp add` in a disposable profile. `agy mcp list` found it in that
profile's `.gemini/config/mcp_config.json`. The earlier workspace-file probe
did not list the entry. The live Antigravity-originated calls used the native
`agy acp` transport, with Oksoko's stdio server passed on `session/new` and
approval restricted to the three job tools used by the pilot. Interactive
workspace-file discovery remains unverified.

[Antigravity MCP configuration](https://antigravity.google/docs/cli/mcp/) ·
[Antigravity ACP transport](https://antigravity.google/docs/cli/acp/)

## Shared workflow entry points

The CLI and local MCP invoke the panel's job service for Analysis, Auto,
Council, Court, Tournament, Shadow Agent, and Autopilot. They share mode
validation, project and account permissions, quota checks, cancellation, and
result handling. Every Autopilot schedule requires explicit digest approval.
The end-to-end fixture submitted and completed every mode through the panel,
CLI and MCP. For each mode, the three interfaces returned the same result and
execution phases using the same inputs and fixture providers.
