# Oksoko Roadmap

## Remaining development work

### Guided setup and platform validation

- Verify a first project job from Claude Code, Codex, and Antigravity on native clients. Cover missing and outdated Python, a restricted device, optional provider installation, and an Antigravity IDE installation without the CLI.
- Verify profile preflight deadlines across physical macOS suspend and resume. Improve hosted macOS redaction regression coverage.
- Walk through a native Panel write job from submission to diff review, digest approval, and application. Verify Telegram setup, the first job, and handoff on a phone.
- Complete the deferred physical Windows walkthrough and the current macOS walkthrough. Record provider billing, phone access, and recovery evidence.

### Job execution and continuity

- Test quota-driven switches with live providers. Check quota windows, model pools, reserves, and retention of completed work. Validate the advisory warnings and the optional hard admission threshold.
- Verify reconnect, cancellation, interruption recovery, and duplicate suppression across the CLI, Panel, and native MCP clients. Check how Codex reports partial output, provider completion, and process exit on connection errors.
- Verify attempt-level attribution in originating clients. Use a repeatable Arena benchmark to compare independent judging with a matched single-agent run.
- Extend conversation continuity across desktop, terminal, and Telegram. Verify the scope of shared history and job handoff.

### Providers and clients

- Validate Grok Build and Kimi Code on native accounts. Check account binding, plan allowance, quota and reset evidence where available, permissions, cancellation, and disabled overage. Evaluate Grok for broader TEAM use, automatic routing, and an External Director pilot.
- Validate the existing optional adapter paths on supported hosts. Extend provider coverage where official account, billing, and quota evidence permits it.
- Test loopback model endpoints on more hardware. Check memory and concurrency limits.
- Verify ACP and MCP submission, retrieval, and cancellation in additional native clients. Check Antigravity's interactive workspace MCP discovery. Evaluate an optional Hermes bridge.

### Connectors and files

- Expand connectors to email, calendars, social channels, and custom MCP tools. Validate permissions and approvals for external actions.
- Expand and validate workspace media workflows for PDF, Office documents, images, audio, and video. Check resource limits and approval of optional local tools.
- Validate the SDK compliance kits with third-party adapter and connector authors.

## Shipped

- The first public release was v0.2. Managed execution includes quota-aware routing, checkpoints, named profiles, and isolated write delivery.
- The Panel, Telegram bot, CLI, local MCP, and local ACP cover their respective job workflows. User-local installation and setup are available on Linux, macOS, and Windows.
- The adapter catalog, SDK compliance kits, scoped connectors, and media extraction are available with platform and admission limits.
- The Panel includes quota handoff cards, Proof and delivery review, worker reports, memory search and conflict review, saved fleets, and patch comparison. The offline demo and read-only warm Codex pilot are also available.
- v0.7.6 added campaign handover, bounded recovery, council claim tracking, quota breakdowns and isolated Linux OpenCode 2.5.1 workers.
- v0.7.7 introduced SQLite schema 9 and `oksoko forget` for archiving project registrations while keeping files on disk. v0.7.8 expanded native Apple Silicon OpenCode support and refined Codex weekly quota attribution. v0.7.9 hardened named-profile creation, verification, removal, and queued-job bindings.
- v0.7.10 added Claude subscription diagnostics and a bounded manual capacity check. v0.7.11–v0.7.12 strengthened general council quorum, Round 2 source evidence, and operator-authorized recovery.
- v0.8.0 reorganized Panel jobs, project context, and delivery review alongside Telegram Mini App status and quota monitoring. v0.8.1–v0.8.2 added explicit multi-project MCP selection, `oksoko integrate --audit` and `--apply`, and directory-identity recovery with `oksoko rebind` (ENV1).
- v0.8.3 added owner termination diagnostics (`HANDOVER-07`) and profile-scoped CLI and helper compatibility checks (`Q08`). v0.8.4 fixed managed-worker checks during concurrent database commits, expanded Claude quota diagnostics, and limited MCP rollback to the Oksoko entry (PR #32). It also added `--skip-blocked`, bounded memory conflict retention (`DB2`), and preserved panel state overrides on Linux and macOS reinstalls.
- v0.8.5 refreshed [AI-assisted installation](AI_INSTALL.md) and overhauled the English and Turkish documentation.
- v0.8.6 supports read-only multi-project MCP before the first project is registered and clarifies AI-assisted setup.
- v0.8.7 recovers blocked project registrations and captures unfinished changes from writers that time out.

See the [changelog](CHANGELOG.md) for release details.

## v1.0 release decision

- Finish usability, packaging, data controls, recovery, and security validation. Assess sandbox and community plugin coverage against the [release checklist](docs/RELEASE_V1_CHECKLIST.md).
- Repeat the live council with an explicit `Source files:` contract on macOS and Windows. On Linux, reviewers from two provider families completed one for v0.8.7 with verified receipts for every source.
- Complete consolidated independent technical and live validation. Review the findings and platform evidence before deciding on v1.0.
