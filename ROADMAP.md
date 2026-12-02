# Oksoko Roadmap

> **Many minds. One will.**
> *Your AI subscriptions. Your team. Your rules.*
> *Complexity is our responsibility, not the user's.*

This roadmap separates implemented capabilities from planned milestones. Features advance only when verified by real usage and tests. v0.1 shipped as a private personal-use release on 2026-11-30 by owner decision; the next independent technical audit is planned for v0.2, before any public release.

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
- **Dynamic Agent Delegation & `EXTERNAL_DIRECTOR`:**
  - Operator-started MCP or native `DIRECTOR` dynamically selects and delegates bounded tasks to authorized managed workers while preserving single-Director leasing, fencing tokens, scope ceilings, and quota/spend limits.
  - Before implementation, verify provider terms, external identity and authorization, project and session isolation, billing and quota, one Director per project, leases and fencing, worker scopes, MCP lifecycle, cancellation, timeout and process cleanup, disconnect recovery, replay prevention, operator consent and revocation, and audit-log integrity.
- **Native Orchestration Support ("Orchestrator of Orchestrators"):**
  - Leverage supported provider-native planner/executor capabilities (without hardcoding transient model names and without granting provider subagents automatic Oksoko `DIRECTOR`/`WORKER` or independent auditor status) harmoniously with `SOLO` and `TEAM`.
- **Automatic Model & Effort Selection (`SMART_ROUTING`) & Resource Policies** (intra-provider account failover is in v0.2 item 8):
  - Task-aware automatic selection of model tier and supported reasoning effort using current quota, effective cost, task complexity, model capabilities, role, permission scope, and latency (honoring explicit user overrides; visible rationale; zero fabricated performance scores).
  - Distinct `Model`, `Provider`, and `Quota Pool` modeling with **mandatory intra-provider model failover** (checking distinct usable capacity pools within the same provider before cross-provider failover) and joint multi-window (`5h`, `7d`, reserve) evaluation.
  - Declarative operator policy targets: `SUBSCRIPTION_ONLY` (default), `FREE_ONLY`, `LOCAL_ONLY`, `MAX_QUALITY`, and `AUTO` (plus explicitly approved `budget_capped_api` with strict spend caps and `PROVIDER_POLICY_GUARD`).
- **Expanded Providers, Local & Free Models, and Generic API Adapter:**
  - **Ollama and other local models:** local/self-hosted execution, hardware/VRAM concurrency awareness, offline operation, and zero-cost local capacity pools.
  - **Gemini API free tier, OpenCode, OpenRouter (`:free` vs paid credits), Free-Tier Catalog, and Generic OpenAI-Compatible HTTP API Adapter:** zero-dependency `urllib`/`http.client` adapter with default-off paid API protection unless authorized by policy.
- **Core Orchestration & Security Hardening Carryover:**
  - (Bounded parallel `TEAM` worker pool is in v0.2 item 7.)
  - Live mid-task handover protocol (`P2-10`), automated post-task `acceptance_criteria` verifier (`P1-07`), provenance-tagged memory (`P2-08`), external multi-profile auth binding (`P2-09`), and optional OS-level read-only sandbox wrappers (`bubblewrap`/`Landlock`/`sandbox-exec`, `P1-09`)
- **Conversations, Workspaces, Memory, Web UI & Telegram:**
  - General-purpose multi-turn `CHAT` mode, canonical provider-independent conversation history (`message_id`, `conversation_id`, `workspace_id`, model/effort attribution), and full non-coding Workspace workflows
  - 4-layer Memory (Personal, Workspace, Conversation, Operational State) with view/edit/export/delete controls and strict cross-workspace isolation
  - **Native Web UI (Optional, Localhost-First):** responsive UI with **Simple Mode** (default) and **Expert Mode**, light/dark themes, **English & Turkish** i18n, live quota/policy controls, approvals, and artifact browser
  - (Native Oksoko Telegram Bot is in v0.2 section B.)
  - Optional **Hermes Agent** MCP integration

## v0.3 — Out-of-Process Plugins, Specialized Adapters, Artifacts & Tool Connectors
- **Out-of-Process Plugin Host (`P1-10`):** subprocess-isolated execution host for untrusted third-party adapters (`requires_process_isolation=True`) and persistent CLI plugin discovery
- Additional specialized CLI adapters: Kimi Code CLI, DeepSeek CLI, Qwen Code, Gemini CLI, Aider
- **Tool Connector SDK** (distinct from Agent Adapter SDK): authorized connectors for GitHub, GitLab, web research, email/calendar, social channels, and custom MCP/APIs with per-workspace permissions and approval gates
- **General Artifact & Media Pipeline:** workspace-isolated handling for PDF, Word, Excel, image, audio, and video files via authorized agents + optional external tools (FFmpeg, Whisper, ImageMagick, Python) with size and resource caps
- Expanded async MCP (including `notifications/cancelled`) & ACP protocol bridges
- **Smart Context** (minimal secret-filtered context bundles) and **Failure Memory**

## v0.4 — Collective Intelligence
- **AI Court** (author, critic, independent evidence-backed judge)
- **AI Tournament** (isolated solutions evaluated against immutable acceptance tests with quota/policy caps)
- Read-only **Shadow Agent** risk alerts
- Enhanced **Council** mode
- Empirical performance-based routing separated by task type, model version, and effort level

## v0.5 — Automation, Onboarding & Portability
- **Setup Wizard:** terminal-free guided installation (system check, local/CLI/free-model detection, official sign-in, resource policy selection, first workspace/chat, optional Telegram setup)
- **Local Mode & Remote Mode** polish (authenticated remote access, Linux-first with verified macOS and Windows compatibility)
- General-purpose `AUTOPILOT` (bounded pre-authorized workflows) and scheduled tasks
- Dedicated **Social Media** and **Research** workspace workflows
- **Project Guardian** (opt-in health, dependency, and security checks)
- **AI Flight Recorder** and **AI Time Machine**
- Optional **Terminal UI (TUI)**

## v1.0 — Stable Universal AI Platform
- Stable, versioned **Universal Agent Adapter SDK** and **Tool Connector SDK** with compliance test kits
- End-to-end usability validation with both technical and non-technical users
- Mature security audit, kernel sandboxing, data retention controls, and user-controlled personal profiles
- Community plugin ecosystem, polished installation, PyPI distribution, and public open-source launch
