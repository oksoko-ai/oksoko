# Hermes Agent MCP Bridge Evaluation

Status: evaluation only. No code in `src/oksoko/` depends on, imports, or
ships Hermes Agent. This document records the conditions under which an
optional bridge could exist.

## Purpose

Hermes Agent is a third-party orchestrator. Some operators may want it to read
Oksoko project state (jobs, quota, review status) through MCP. This document
evaluates a bridge that lets Hermes act as an MCP *client* of Oksoko without
changing how Oksoko itself works.

## Non-negotiable constraints

These follow from `AGENTS.md` and are not up for trade-off:

1. **Strict core independence.** `src/oksoko/` never gains a mandatory
   dependency on Hermes Agent, any provider SDK, a paid API key, or any other
   third-party orchestrator. Oksoko starts, routes, and passes its tests with
   Hermes absent.
2. **Zero runtime dependencies.** Any bridge code that lives in this
   repository is Python 3.11+ standard library only. Hermes-specific client
   code, if any, lives outside the repository or in an operator-installed
   package that Oksoko never imports.
3. **Optional by default-off.** The bridge is disabled unless the operator
   enables it explicitly. An absent, misconfigured, or crashing bridge
   changes nothing for the rest of Oksoko.
4. **No credential handling.** Oksoko does not scrape, copy, or forward
   cookies, OAuth tokens, or API keys to or from Hermes. It prints and stores
   none.
5. **No `shell=True`**, no silent changes to a dirty working tree.

## Proposed shape

```
Hermes Agent  --(MCP, stdio)-->  oksoko bridge entry point  -->  read-only project view
   (operator-installed)           (stdlib only, opt-in)           (one bound project)
```

- The bridge reuses Oksoko's existing MCP server surface rather than adding a
  second protocol implementation.
- Hermes connects over a local stdio transport that the operator starts. The
  bridge opens no network listener.

## Scope: project-bound and read-only

- **Project-bound.** A bridge session is bound to exactly one project root at
  start-up. It cannot be re-pointed, and requests that name another project or
  a path outside the root are refused.
- **Read-only.** The first version exposes only read tools: project status,
  job list and job detail, review state, and quota summaries.
- **No mutation.** Starting jobs, applying deliverables, approving reviews,
  changing configuration, enabling adapters, writing files, and publishing
  are not exposed. They stay with the operator and the Oksoko director.
- **Redacted output.** Everything returned passes through the same
  secret redaction (`redact_secrets`) as Oksoko's other outputs. Paths that
  match the sensitive-exclude list (`.env`, `*.pem`, `credentials.json`, and
  similar) are never returned.
- **Bounded.** Response sizes, list lengths, and request rates are capped.

## Fail-closed behaviour

The bridge refuses when anything is uncertain:

| Condition | Result |
| --- | --- |
| Bridge not explicitly enabled | Not started; no tools registered |
| Project root missing, ambiguous, or not a git/Oksoko project | Refuse to start |
| Unknown tool, unknown argument, or malformed request | Error response, no side effect |
| Request names another project or escapes the root | Refuse |
| Redaction or size-limit step fails | Return an error, not the raw data |
| Hermes disconnects or sends invalid frames | Close the session; Oksoko continues |
| Protocol version mismatch | Refuse the session |
| Any internal exception | Error response with a redacted message |

A write-capable tool is never enabled as a fallback. If a future version adds
one, it needs a separate design, explicit per-action operator approval, and
the same approval and audit path as other Oksoko connectors.

## Relationship to the Adapter and Connector SDKs

- The bridge is **not** an adapter. Oksoko does not route work *to* Hermes, so
  it does not need an `AgentAdapter`, and Hermes is not a provider in quota
  routing.
- If an operator wants Oksoko to *call* Hermes as a worker, that goes through
  the existing third-party path: a process-isolated adapter that passes
  `verify_adapter_contract()` (Adapter SDK 1.0) and is registered with
  explicit opt-in. That path needs no change to the core.
- Any future write action exposed to Hermes would be modelled as a Tool
  Connector (Connector SDK 1.0) with action ceilings and approval, not as an
  ad-hoc MCP tool.

## Evaluation criteria for go/no-go

Proceed to implementation only if all of these hold:

1. A bridge can be built with the standard library and the existing MCP
   server code, with no new dependency in `pyproject`.
2. The test suite passes unchanged with Hermes not installed, and bridge tests
   use a fake MCP client and no network.
3. Read-only and project-binding rules are enforced in code and covered by
   tests, including path escape, unknown tool, oversize, and disconnect cases.
4. No change is needed in routing, quota, or adapter registration for core
   behaviour.
5. The operator can disable the bridge with one setting, and doing so leaves
   no residual state.

If any criterion fails, the recommendation is to not ship a bridge in this
repository and to document a manual, operator-side integration instead.

## Open questions

- Which existing MCP tools already satisfy the read-only set, and which need a
  narrower read-only variant?
- Where should the opt-in flag live so that the operator's local config
  controls it, and a checked-in file cannot enable it?
- Does Hermes need subscriptions or notifications, or are polling reads enough?
  Polling is preferred because it needs no long-lived state.

## Decision

Defer implementation. Keep this document as the reference contract. Revisit
after Adapter SDK 1.0 and Connector SDK 1.0 have been used by external
authors.
