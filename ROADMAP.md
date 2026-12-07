# Oksoko Roadmap

> **Many minds. One will.**
> *Your AI subscriptions. Your team. Your rules.*
> *Complexity is our responsibility, not the user's.*

This roadmap records implemented capabilities and planned milestones. Features advance with real usage and tests. v0.1 shipped privately, and v0.2 was the first public release.

## Remaining development work

Version 0.5.6 fixes Antigravity (`agy`) `MAX_QUOTA` routing with `model=default` and epoch-0 placeholder pools plus stale Claude last-reading visibility (#15), hardens Windows capability SID validation, shared-project vs. private-state reads, 8.3 short-path sensitive-file filtering, `telegram_bot` PID checks, and custom `-InstallDir` updates/uninstalls, and completes OpenCode CLI `--agent plan --pure` JSONL stream parsing. Version 0.5.5 completes native Windows runtime portability for Panel, Work, Conversations, Memory, Artifacts, Outcomes, Telegram Bot, and Interactive Update (#10, #13, #14), fixes Windows crash recovery (#11) and WAL sidecar races (#12), applies independent v0.5.4 security audit hardening, and adds the fail-closed OpenCode CLI adapter (`opencode`). Version 0.5.4 (Feature Freeze) fixes Windows managed worker PID registration and WAL sidecars (#9), adds user-scoped Windows Task Scheduler background services, Panel First-Run and Telegram Setup Wizards (EN/TR), loopback Ollama discovery and workspace-isolated media extractors, approval-gated GitHub and SSRF-protected Web Research connectors, bounded `COUNCIL` / `COURT` / `AUTOPILOT` modes, and a fixed-seed Arena Benchmark runner. Version 0.5.0–0.5.3 add native Windows PowerShell installation/uninstallation and `.cmd` wrapper updates, Windows Claude/Codex quota probing (#7, #8), evidence-based model/effort selection, an optional hard quota admission threshold, live mid-task handover execution, and an automated acceptance-criteria runner. Version 0.4.8–0.4.9 add opt-in release discovery/updater, the expandable "Who did the work?" attribution view, optional-provider IDE/CLI discovery, multi-candidate Arena runs, a fail-closed Grok Build adapter, local/Ollama RAM and concurrency limits, an extended provider catalog, Adapter/Connector SDK 1.0 verifiers, and a workspace-isolated media validator.

v0.4.6 lets the project Panel start write jobs and apply their reviewed deliverables. The v1.0 decision follows stabilization and the [release checklist](docs/RELEASE_V1_CHECKLIST.md).

## Next release — Development and verification backlog

Target v0.5.x stabilization and v1.0 release readiness. Verify existing implementations against these acceptance checks before extending them.

### Guided setup and first job

- [ ] **AI-assisted setup without technical knowledge.** Start from a plain-language install request in Claude Code, Codex, or Antigravity. Guide official sign-in and account selection, reuse approved local subscriptions, and show progress and actionable explanations in plain language. Verify that a first project result returns to the originating conversation without requiring the user to run terminal commands, choose a Python version, or edit a configuration file.
- [ ] **Handle missing or unsupported Python before installation.** Detect the OS and find any compatible installed Python. If none is available, guide or perform a supported user-scoped installation where possible, preserve the existing system Python, and request authorization for any system package change. Resume setup automatically after the prerequisite is available. Test both missing and outdated Python on Linux and in native macOS and Windows walkthroughs, including a restricted computer where installation is blocked.
- [ ] **Discover and offer existing provider clients.** Identify the initiating client and detect other supported local clients without launching them or reading credentials. Offer to connect each discovered client in plain language. Apply only the user's selections, guide official sign-in when needed, and verify the intended profile before enabling it for managed jobs.
- [ ] **Offer optional providers even when their clients are missing.** During AI-assisted setup, ask once whether the user wants to connect any other supported accounts, including when only the initiating client is installed. Keep the first job available if the user skips this step. For a selected provider, detect whether its supported client is present and distinguish an IDE-only installation from a usable CLI. Offer to install any missing client through a provider-supported path for the current OS, then perform the approved installation, guide official sign-in, and verify the intended profile. If the platform or device policy blocks installation, explain the blocker and continue with the initiating client. Verify the same-chat setup with Claude Code alone, a Codex account without its CLI, and Antigravity installed as an IDE only or present with no active sign-in.
- [ ] Reverify live project-writing jobs in the Panel, including a line-by-line diff preview, scope review, explicit digest approval, and application of only the approved changes.
- [ ] Bound preflight time and show request ID, elapsed time, stage, and refusal reason in the CLI and Panel. Allow profile-scoped billing refresh after a restart, including profiles pending approval, while retaining account binding and evidence freshness. Verify deadlines across physical macOS suspend and resume and make hosted macOS redaction regression coverage reliable.
- [ ] Guide optional Telegram setup and verify the first job and handoff on a phone.

### Job execution and continuity

- [ ] Select agents, model tiers, and reasoning effort using verified quality, latency, and quota or token usage on comparable tasks. Record the actual model and reported input/output tokens per attempt, and preserve quota-based routing when evidence is insufficient.
- [ ] Show an expandable "Who did the work?" section with each delegated subtask result in the Panel and the initiating agent's conversation. Show the agent profile, actual model and reasoning effort, and per-task usage when the provider reports it. Separately show remaining account quota by window and reset time when available. Label before-and-after account readings as observations, since shared account activity can affect the difference. Show missing values as unknown and attribute retries or provider switches to the attempts that ran.
- [ ] Exercise quota-driven switching to an eligible account. Check the limiting quota windows, eligible model pools, permissions, and configured reserves before switching. Preserve completed work and keep paid fallback subject to explicit authorization and a strict budget. Explain the advisory low-quota warning and evaluate a separately configured admission threshold.
- [ ] Verify safe reconnect, cancellation, interruption recovery, and duplicate suppression on retry across the CLI, Panel, and MCP. Preserve available Codex output on connection errors and distinguish output availability, provider completion, and subprocess exit.
- [ ] Develop Arena in stages, starting with anonymous artifact handoff and rubric-based score aggregation, then configurable multi-candidate runs. Validate with a repeatable benchmark and independent judging against a matched single-agent control.

### Providers and clients

- [ ] **Grok Build as the first new-provider pilot.** Start with an official Free account and try Plus if the Free allowance is insufficient. Submit a scoped read-only project job from Claude Code or Codex, run the Grok Build CLI non-interactively, and return the result to the originating chat. Verify account binding, usage against the correct plan allowance, remaining quota and reset reporting, and that the job uses no paid overage.
- [ ] Add Grok to TEAM and automatic routing once the worker pilot passes quota, permissions, and cancellation checks. Separately pilot Grok Build as an External Director that can delegate to other approved providers.
- [ ] Add Kimi Code, DeepSeek, Qwen Code, Gemini CLI, Aider, OpenCode, OpenRouter, and Gemini API free-tier coverage incrementally. Verify official sign-in or credentials, account binding, quota and billing policy, project permissions, and the first job before enabling each path.
- [ ] Extend the existing loopback OpenAI-compatible support for Ollama and other local models. Validate hardware and concurrency limits, and keep local, free, subscription, and explicitly approved paid access distinct.
- [ ] Extend authenticated remote access, MCP, and the ACP bridge. Verify job submission, results, and cancellation in native clients, including External Director account and project scope. Evaluate Hermes Agent as an optional bridge.

### Connectors, files, and plugins

- [ ] Expand scoped connectors for GitHub, GitLab, web research, email, calendars, social channels, and custom MCP/API tools. Verify workspace permissions and approvals for external actions.
- [ ] Expand workspace-isolated handling for PDF, Office documents, images, audio, and video, with file size and resource limits and optional local processing tools.
- [ ] Version the Agent Adapter SDK and Tool Connector SDK and add third-party compatibility checks for capability discovery, permissions, process isolation, and failure handling.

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
13. Final logo and brand assets. Approved (`v3` clearly separated copper quill base) in `docs/brand/` and packaged in `src/oksoko/assets/`.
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

### Planned UX, Visibility & Workflow Enhancements (Post-v0.5.6 Backlog)

#### High-value quick wins
- [ ] **Quota handoff timeline cards:** Surface existing SQLite routing and failover decisions directly in the job/chat timeline (which provider stopped, why the successor qualified, which checkpoint transferred, and whether reset timing was observed, estimated, or unknown). Preserve missing usage/cost values instead of inventing zeros.
- [ ] **Panel-first offline demo (`oksoko try`):** Reuse `FakeAdapter` in a dedicated disposable workspace reachable from the Panel or AI-guided setup, scripting one end-to-end job showing live progress, a quota pause/handoff, and a digest-bound patch awaiting approval—strictly isolated from real quota/state and clearly labeled as simulated.
- [ ] **Attempt-bound mid-turn worker reports (`oksoko report`):** Persist bounded, redacted `checkpoint`, `needs_input`, and `stuck` updates scoped to the active `project + task + attempt` with coalesced director notifications. Keep `done` reports advisory only; completion and checkpoint authority remain with Oksoko's managed lifecycle.
- [ ] **Proof (claim vs. evidence) view alongside delivery review:** Display a read-only `verified` / `contradicted` / `unverified` summary linking final-message test/build/lint claims to recorded command evidence and `acceptance.py` results. Keep any rerun bound to explicit `argv`, `shell=False`, bounded output, and the reviewed delivery digest.
- [ ] **Per-seat quota pool separation across Team/Business workspaces (Codex, Claude, Antigravity):** Distinguish independent seats that share a workspace/organization account ID when provider evidence shows distinct user/seat identity and independent quota windows (`reset_at` / remaining limits), so one exhausted seat does not conservatively mark healthy sibling seats in the same workspace as exhausted. Audit the same shared-org/workspace pooling behavior for **Claude Code** and **Antigravity** alongside **Codex**, while keeping fail-closed merging whenever seat independence cannot be proven.

#### Medium-term strategic ideas
- [ ] **Warm Codex session pilot with continuity receipts:** Pilot stdlib JSON-RPC warm `codex app-server` sessions for narrowly scoped interactive/read-only runs, bound to verified profile, workspace, and scope, with an idle reaper, resume cursor, delta/reconstruction handling, and explicit `prepared → submitting → accepted → outcome_unknown` receipts that block automatic replay until reconciled.
- [ ] **Reviewed memory retrieval and conflict queue:** Add workspace-scoped lexical search with source references in `sqlite3` (FTS with deterministic fallback) and an owner-reviewed queue for potential memory contradictions or duplicates, keeping ranking strictly advisory.
- [ ] **Saved roster presets (fleets) and approval-bound patch comparison:** Support reusable `profile@model:effort` presets with pre-dispatch eligibility previews, plus a coding-oriented multi-worktree comparison mode from a shared base commit that surfaces verified diffs and acceptance results through the existing digest-bound delivery approval flow.

## v1.0 — Stable Universal AI Platform
- Stable, versioned **Universal Agent Adapter SDK** and **Tool Connector SDK** with compliance test kits
- End-to-end usability validation with both technical and non-technical users
- Mature security audit, kernel sandboxing, data retention controls, and user-controlled personal profiles
- Community plugin ecosystem, polished installation, PyPI distribution, and public open-source launch

### Stabilization and validation gates

- Finish the usability, packaging, data control, execution recovery, and security checks in the [v1.0 release checklist](docs/RELEASE_V1_CHECKLIST.md).
- Complete the deferred physical Windows walkthrough and record native macOS, provider, phone, and recovery evidence.
- Run consolidated independent technical and live validation after stabilization. Review its findings and the platform evidence before deciding whether to release v1.0.
