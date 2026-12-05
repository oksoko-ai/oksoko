# Oksoko Roadmap

> **Many minds. One will.**
> *Your AI subscriptions. Your team. Your rules.*
> *Complexity is our responsibility, not the user's.*

This roadmap records implemented capabilities and planned milestones. Features advance with real usage and tests. v0.1 shipped privately, and v0.2 was the first public release.

## Remaining development work

v0.4.5 points agent-setting refusals to separate agent profiles and documents the Antigravity login fallback. The v1.0 decision follows stabilization and the [release checklist](docs/RELEASE_V1_CHECKLIST.md).

## v0.4 — Implemented for 0.4.0

- **Onboarding and portability.** Offline setup discovery, guided panel onboarding, opt-in HTTPS remote-origin configuration, offline packaging checks, and Windows state, process supervision and Git delivery support covered by fixtures.
- **Workspaces and interfaces.** Social Media and Research workflows, English and Turkish Simple and Expert modes, scoped conversations, four private memory layers, Telegram shared-report continuity, and a read-only TUI.
- **Routing and execution.** Routing policies and explanations, model and effort selection and attribution, handover planning, Smart Context, Failure Memory, verified outcomes, a default-zero spend ledger, and local and free-tier provider controls.
- **Extensions and outputs.** Adapter compatibility kit and subprocess plugins, connector approval and scoped artifacts, MCP cancellation notifications, and a local ACP prompt, receipt and cancellation bridge.
- **Oversight and recovery.** Project Guardian, Flight Recorder, replay-aware rerun, journal export and pruning, panel crash reconciliation, digest-gated delivery apply, and an optional OS read-only sandbox.

## v0.1 — Foundation (`0.1.0` private personal-use release, 2026-11-30; independent audit and public release moved to v0.2)
- Deterministic, zero-dependency Python 3.11+ Core (`sqlite3` WAL store, monotonic fencing leases, start-gated process-group supervision, task state machine, redacted event journal)
- **Workspace-Ready Core:** `WorkspaceType` abstraction (`development`, `general_chat`, `personal_assistant`, `research`, `social_media`, `marketing`, `business`, `custom`); Git and `devam.md` scoped to `development` workspaces so Core is never locked to coding
- **Universal Agent Adapter SDK (`v1.0` contract):** dynamic registry, `Agent`/`Provider`/`Model`/`Auth Profile`/`Quota Pool` separation, 16-point Capability Discovery, enable/disable lifecycle, default-deny untrusted opt-in gate, and fault isolation
- **Two managed v0.1 providers:** Claude Code (`claude`) and OpenAI Codex (`codex`), with bidirectional quota-aware failover when eligible. Codex includes zero-model-call `account/rateLimits/read` telemetry and `-c mcp_servers={}` external user-MCP isolation during managed `exec`. Antigravity (`agy`) is discoverable, with managed execution fail-closed and outside the v0.1 release gates. FakeAdapter supports deterministic offline tests.
- Dynamic `DIRECTOR` / `WORKER` leadership (agent-agnostic, capability- and scope-ceiling-enforced) with anti-recursion and anti-spoofing enforcement
- Managed CLI execution (`oksoko run`), `CHAT` (`chat_only` enforced), `SOLO`, and sequential `TEAM` modes, read-only default workers, isolated Git worktrees with `os.fsync`-durable SHA-256 verified deliverable bundles for `workspace_write` workers
- `MAX_QUOTA` routing with **Shared Quota Pool** deduplication and exhaustion propagation, per-agent **Quota Reserve**, **Proactive Handover** readiness checks, unknown-quota honesty, non-idempotent/side-effect `needs_review` replay protection, and persistent queue (`paused_quota`) with project-level `auto_resume`
- Read-only `devam.md` human notes, SQLite checkpoints, and crash or reboot reconciliation of stale leases and orphan process groups
- Project-bound local MCP stdio server (`oksoko --project <path> mcp-serve [--read-only]`) and non-invasive integration dry-run helper
- Deterministic clean-environment suite (`FakeAdapter`, SQLite WAL, Git worktrees, POSIX process groups, protocol mocks)

## v0.2 — Multi-Job Control from the Phone (focused scope)

Owner decision (2026-11-30): v0.2 closes one gap — managing several AI jobs across projects, agents and accounts from Telegram — and ends with the independent audit and the first public release. The remaining items move to v0.3 and later (see the deferred list below). Items are listed in priority order.

**A. Groundwork**
1. Name the blocking path in provider-context refusals. A stray empty `/tmp/.codex` (an ancestor of every test fixture) made two tests fail with an unspecific "Provider project settings or MCP configuration are blocked" message, which was hard to diagnose.
2. Read Claude subscription limits through the official Claude Code status-line fields, so Claude routes with real `5h`/`7d` percentages instead of `unknown`.
3. Use Oksoko for its own development (TEAM work split across Codex Account 1, Codex Account 2 and Claude) and record what breaks.

**B. Telegram multi-job control** (design: [docs/design/TELEGRAM_MULTI_JOB_CONTROL.md](docs/design/TELEGRAM_MULTI_JOB_CONTROL.md))

4. **3a:** optional `oksoko bot` service with outbound long polling, user-ID allowlist, plain sentence → confirmation card → job start, finish/fail notifications, [Durdur], and status questions. No commands to memorize.
5. **3b:** parallel jobs across projects with per-project queueing, deliverable cards with [Uygula]/[Reddet] bound to the SHA-256, and quota/account prompts.
6. **3c:** read-mostly Mini App panel ("İşlerim") over the tailnet.

**C. Coordination that B depends on**

7. Bounded parallel `TEAM` worker pool respecting per-project and per-pool concurrency caps.
8. Intra-provider account failover (named auth profiles such as `codex-2` before cross-provider failover), evaluated over `5h`, `7d` and reserve windows. Named auth profiles are already on `main`.
9. Let every agent (Claude, Codex, and Antigravity once its adapter is enabled) run in projects that carry their own provider settings. Today a project `.claude` directory (for example `settings.json` with hooks), a project `.codex` directory or a project `.mcp.json` makes the matching adapter refuse, so such projects lose that agent. Options per provider: start the CLI without project settings, if the provider documents a supported way to do that, or allow project settings that hold only allowlisted entries (for example review-only hooks). Fail-closed stays the default; needs focused security tests for each provider.
10. Managed Antigravity (`agy`) with automatic quota-aware routing. Antigravity's terms (section 6) now permit running the unmodified harness as a subagent of another harness or through the headless CLI; using its OAuth tokens elsewhere, raw model proxying and shared entitlements stay forbidden. Evidence on `agy` 1.5.20: `agy --output-format json -p=/usage` returns per-model-group `5h` and weekly buckets (`remaining_fraction`, `reset_time`) without a model turn; `-p=/credits` returns `remaining_credits`; a headless `-p` turn returns `status`, `response`, `conversation_id` and token `usage`. Work: adapter argv and JSON parsing (uppercase `SUCCESS`/`ERROR`, exit codes), quota probe per model group bound to the auth profile (no stable account ID is exposed), fail-closed billing gate (no API-key or ADC environment, `useG1Credits` off, zero credits or explicit owner acknowledgement), read-only and write confinement in isolated worktrees (`--mode plan` has no effect together with `--disable-slash-commands`), configuration isolation shared with item 9, and replacing the RC11 discovery-only scope guard.

**D. Before the public release**

11. Independent technical audit (moved here from v0.1).
12. Clean Git history or start a fresh public repository (older commits contain the local `devam.md` handover with personal paths). `scripts/export_public_tree.py` exports a reviewed commit as a new single-commit repository, leaves out internal reports and audits of private builds, and stops if a kept file matches a personal-data pattern.
13. Final logo and brand assets. Release candidate in `docs/brand/`, waiting for owner approval.
14. Trademark search (WIPO, TÜRKPATENT, EUIPO; classes 9 and 42). Web search done (see `docs/BRAND.md`); the three registries need a manual browser search.
15. Public repository and release.

### Deferred from v0.2 (planned for v0.3 and later)
- **Conversations, Workspaces, Memory, Web UI & Telegram:**
  - Full non-coding Workspace workflows
  - 4-layer Memory (Personal, Workspace, Conversation, Operational State) with view/edit/export/delete controls and strict cross-workspace isolation
  - **Native Web UI (Optional, Localhost-First):** responsive UI with **Simple Mode** (default) and **Expert Mode**, light/dark themes, **English & Turkish** i18n, live quota/policy controls, approvals, and artifact browser
  - (Native Oksoko Telegram Bot is in v0.2 section B.)

## v0.3 — Agent Orchestration, Collaboration & Performance-Based Routing

### Shipped in v0.3.0

- The conversation panel runs read-only TEAM analysis from a plain-language request, with optional project context, progress tracking, and cancellation. CLI TEAM supports isolated write workers and digest-approved deliveries.
- Panel routing can use comparable verified outcomes and latency for eligible roles and task categories. Existing quota routing remains the fallback when there is insufficient comparable evidence.

### Agent modes and collaboration

- **`AUTO`** selects the appropriate execution mode, using deterministic routing for simple requests and respecting the permissions granted to the task.
- **`CHAT`** supports general-purpose multi-turn conversations with provider-independent message, conversation and workspace identifiers and model and effort attribution.
- **Council** collects independent agent perspectives and synthesizes them.
- **AI Court** uses author, critic, and independent evidence-backed judge roles to evaluate a result.
- **AI Tournament** compares isolated solutions against the same fixed acceptance tests under quota and policy limits.
- **Shadow Agent** monitors risk with read-only access and surfaces alerts.
- **`AUTOPILOT`** runs bounded, pre-authorized workflows, including scheduled agent tasks, within their assigned permissions and budgets.

### Agent execution, providers and oversight

- Extend panel TEAM to project-writing workflows. Extend performance-based routing to model tiers and reasoning effort by task type, model version, and effort level.
- Extend provider-native planning and execution while preserving Oksoko role and auditor requirements. The first External Director delivery is recorded in the v0.3.1 checkpoint below. The optional Hermes Agent MCP integration remains follow-up work.
- Expand **quota and resource policies** to evaluate model quota pools across the `5h` and `7d` windows and configured reserves. Check distinct pools within the same provider before switching providers. Support `SUBSCRIPTION_ONLY` by default, `FREE_ONLY`, `LOCAL_ONLY`, `MAX_QUALITY`, and `AUTO`, alongside explicitly approved paid API fallback with strict budgets.
- Add **providers and adapters** for Kimi Code CLI, DeepSeek CLI, Qwen Code, Gemini CLI, Aider, OpenCode, Ollama and other local models, Gemini API free tier, and OpenRouter. Include a free-tier catalog and a zero-dependency generic OpenAI-compatible HTTP adapter. Account for local hardware and concurrency limits and distinguish free access from paid credits.
- Implement the **Out-of-Process Plugin Host (`P1-10`)** for subprocess-isolated execution of untrusted third-party adapters (`requires_process_isolation=True`) and persistent CLI plugin discovery. Provide an initial Agent Adapter SDK compatibility test kit.
- Extend **agent execution controls** with live mid-task handover (`P2-10`), automated post-task verification against acceptance criteria (`P1-07`), provenance-tagged memory (`P2-08`), external multi-profile auth binding (`P2-09`), and optional OS-level read-only sandbox wrappers (`P1-09`).
- **Smart Context** (minimal secret-filtered context bundles) and **Failure Memory**.
- Add **agent observability and project oversight** through AI Flight Recorder, AI Time Machine, and opt-in Project Guardian health, dependency, and security checks.

### Other planned work

- **Tool Connector SDK** (distinct from Agent Adapter SDK): authorized connectors for GitHub, GitLab, web research, email/calendar, social channels, and custom MCP/APIs with per-workspace permissions and approval gates
- **General Artifact & Media Pipeline:** workspace-isolated handling for PDF, Word, Excel, image, audio, and video files via authorized agents + optional external tools (FFmpeg, Whisper, ImageMagick, Python) with size and resource caps
- Expanded async MCP (including `notifications/cancelled`) & ACP protocol bridges

## v0.3.1 checkpoint — Cross-provider account setup and delegation

### 1. Connect provider accounts and delegate from the current agent

- [x] **Guided account setup and reuse.** Guide official sign-in, show the local client configuration, and check the selected profile, quota observations, and project authorization. Reuse existing native sessions from fresh Oksoko state. First-time native sign-in on a new provider profile remains a user walkthrough.
- [x] **External Director over local MCP.** Authorize the originating client to submit a bounded job for one project. Apply subscription, quota and scope checks to the actual worker profile. Run under Oksoko ownership controls and return the job ID, status and source references to the initiating conversation. Support scoped status and cancellation, safe reconnect, and duplicate suppression. All six directions passed on the owner's Linux server. See the [design and pilot results](docs/design/EXTERNAL_DIRECTOR.md).
- [x] **Reusable Oksoko skill.** Guide account setup, approved submission, status, cancellation and result retrieval across supported clients. See [the Oksoko skill](skills/oksoko/SKILL.md).

The first engineering pilot is **Claude Code → Codex** using one local stdio connection, one registered project and one read-only worker. Verify Antigravity's supported local MCP client transport in parallel. Roll out **Codex → Claude Code**, then **Claude Code → Antigravity** and **Codex → Antigravity**, then **Antigravity → Claude Code** and **Antigravity → Codex**. The Linux owner-server pilot subsequently exercised all six directions.

Each route needs an actual client run with profile binding and project integrity checks, a result in the originating conversation, verified cancellation, and no duplicate provider call after reconnect. Remote MCP access and panel-driven project writes are later work. Use real user feedback and public issues or pull requests to tune the flows after release.

### 2. Run all panel workflows from the CLI and local MCP

- [x] Expose Analysis, Auto, Council, Court, Tournament, Shadow Agent, and Autopilot through both interfaces. Route submissions through the same job service the panel uses.
- [x] Keep input rules, project and account permissions, agent role requirements, quota checks, and result semantics consistent across entry points. Preserve explicit approval for Autopilot scheduling. Provide job status, result retrieval, and cancellation through each interface within the caller's authorized scope.
- [x] Verify each workflow through the CLI and local MCP after the first single-job External Director pilot. Compare the resulting behavior with the panel using the same inputs and fixture providers.

## Follow-up work

- Polish local and authenticated remote operation and verify native Windows and macOS workflows.
- Extend guided setup to official sign-in, provider and resource policy selection, and optional Telegram configuration.
- Broaden connector and media capabilities, provider coverage, and native client integration.

## v1.0 — Stable Universal AI Platform
- Stable, versioned **Universal Agent Adapter SDK** and **Tool Connector SDK** with compliance test kits
- End-to-end usability validation with both technical and non-technical users
- Mature security audit, kernel sandboxing, data retention controls, and user-controlled personal profiles
- Community plugin ecosystem, polished installation, PyPI distribution, and public open-source launch

### Stabilization and validation gates

- Finish the usability, packaging, data control, execution recovery, and security checks in the [v1.0 release checklist](docs/RELEASE_V1_CHECKLIST.md).
- Complete the deferred physical Windows walkthrough and record native macOS, provider, phone, and recovery evidence.
- Run consolidated independent technical and live validation after stabilization. Review its findings and the platform evidence before deciding whether to release v1.0.
