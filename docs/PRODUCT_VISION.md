# Oksoko — Product Vision

> **Oksoko — Many minds. One will.**
> *Your AI subscriptions. Your team. Your rules.*
> *Complexity is our responsibility, not the user's.*

## 1. Product Definition & Target Audience

**Oksoko is an open-source, self-hosted, provider-independent AI operating platform that unifies agents, conversations, memory, tools, and automation.**

Oksoko is built not only for software developers, but also for **non-technical everyday users**. Anyone should be able to use Oksoko for natural conversation, research, education, media editing, social media management, personal assistance, and general automation without needing to understand CLIs, MCP, APIs, tokens, directors, or workers.

Oksoko Core is completely independent of the type of work performed. Users can run:
- Everyday natural conversation (`CHAT`)
- Software engineering (`Development` workspaces)
- Research, education, and analysis (`Research` workspaces)
- Social media, content, and media workflows (`Social Media` / `Marketing` workspaces)
- Personal assistance, business workflows, scheduled tasks, and custom automations

## 2. Core Principles & Non-Commercial Ethos

- **Open-Source (Apache-2.0) & Non-Commercial Focus:** Oksoko exists to solve real user problems, reduce vendor lock-in, and build sustainable open-source infrastructure. Feature paywalls, usage throttling, mandatory cloud accounts, ads, and forced telemetry are explicitly out of scope.
- **Self-Hosted & Local-First:** Runs entirely on the user's own Linux server or workstation with zero mandatory cloud dependency.
- **Zero-Dependency Core:** Python 3.11+ standard library Core; optional adapters, connectors, interfaces, and integrations manage their own isolated optional dependencies.
- **Provider-, Model-, and Hermes-Independent:** v0.1 managed execution uses Claude Code and OpenAI Codex. Antigravity is discoverable with managed execution fail-closed. Hermes Agent is optional. Future providers and an external MCP Director remain roadmap research subject to operator approval and separate trust controls.
- **Quota-Aware & User-Controlled:** `MAX_QUOTA`, `SMART_ROUTING`, `Quota Reserve`, `Shared Quota Pools`, `Proactive Handover`, and `Automatic Failover` operate across both coding tasks and general conversations without silent paid API fallbacks.

## 3. Architectural Pillars (v0.1 → v1.0)

### A. General Workspace Model
`Development` repositories are a specialized `WorkspaceType`, not the only one. Supported workspace types include `development`, `general_chat`, `personal_assistant`, `research`, `social_media`, `marketing`, `business`, and `custom`.
- Git features (worktrees, diffs, branches, commits) and `devam.md` apply to `development` workspaces; non-development workspaces never require a Git repository.
- Every workspace enforces independent memory, agent/quota policies, tool permissions, and security boundaries.

### B. Canonical Conversation History (Planned v0.2)
Oksoko maintains a provider-independent canonical conversation history (`message_id`, `conversation_id`, `workspace_id`, `timestamp`, `role`, `agent`, `provider`, `model`, `content`, `attachments`, `related_task`, `tool_execution_refs`), alongside optional native provider session IDs.
- Users can switch active agents mid-conversation, ask another agent for a second opinion, pin a conversation to a chosen agent, or fail over seamlessly on quota exhaustion.
- **Transparency Note:** Transferring conversation context to a new agent supplies explicit curated history and workspace state — it does **not** clone a provider's private internal hidden state or chain-of-thought.

### C. Multi-Layered Memory (Strict Isolation)
1. **Personal Memory:** User preferences, communication style, explicitly approved personal facts (viewable, editable, exportable, deletable).
2. **Workspace Memory:** Workspace-specific decisions, completed/pending work, rules, failure memory (`devam.md` preserved for `development` workspaces; SQLite authoritative for structured state).
3. **Conversation Memory:** Canonical conversation history, summaries, and relevant message context.
4. **Operational State (SQLite Authoritative):** Active director leases, fencing tokens, task queue, checkpoints, quota pools, pending approvals.

Cross-workspace memory never leaks automatically; personal chats stay isolated from software projects.

### D. Two Distinct SDKs: Agent Adapters vs. Tool Connectors
- **Agent Adapter SDK (`v1.0` shipped in v0.1):** Answers *"Who performs the task?"* — separates Agent, Provider, Model, Auth Profile, Quota Pool, and Capabilities. See [ADAPTER_SDK.md](ADAPTER_SDK.md).
- **Tool Connector SDK (Planned v0.3):** Answers *"Which external capabilities can be used?"* — GitHub, GitLab, Telegram, Gmail, Calendar, Drive, Instagram, LinkedIn, X, WordPress, Web Research, Browser, SSH, custom MCP/APIs. Adding connectors requires zero Core edits, uses official auth only, scopes permissions per workspace/task, and gates external side effects (publishing, messaging, deployments) behind explicit approvals.

### E. Unified Interface Architecture, Native Web UI & Native Telegram Bot (Planned v0.2+)
All interfaces share one Core, one state store, one memory model, and one concurrency/lease boundary — and none of them require Hermes:
- **Native Web UI (Planned v0.2, Optional):** Lightweight, responsive, local-first web interface bound to `localhost` by default (never breaking Core's zero-dependency rule). Supports natural chat, history, workspaces, file/image/audio/video uploads and output downloads, automatic or manual agent selection, live quota visibility, task progress, simple approvals, memory management, light/dark themes, and an i18n-ready architecture starting with **English and Turkish**.
- **Simple Mode (Default) vs. Expert Mode:**
  - *Simple Mode* hides technical concepts (CLI, MCP, API, tokens, director/worker) behind a clean chat UI, automatic agent/mode selection, file uploads, readable error messages, and simple action approvals.
  - *Expert Mode* exposes manual director/agent controls, Quota Reserves, adapter & connector management, task delegation, automation rules, logs, performance analytics, and advanced security policies.
  - Both modes run on the exact same Core and session infrastructure.
- **Native Oksoko Telegram Bot (Planned v0.2, Optional):** Outbound long polling (no public webhook port required), strict user-ID allowlist, replay/callback verification, no unrestricted shell access, and explicit notice that Telegram chats are not E2EE.
- **CLI, TUI, Local API, MCP, ACP & Optional Hermes:** A managed session started in any interface (Web UI, terminal, or Telegram) can be monitored or continued seamlessly in another, with fencing leases preventing concurrent write conflicts.

### F. Accessibility, Setup Wizard & Deployment Modes
- **Setup Wizard (Long-Term UX Goal):** Enable non-technical users to complete installation without opening a terminal — automated system check, installed agent detection, safe optional dependency setup, official provider account sign-in, auth verification, first workspace/chat creation, optional Telegram setup, and clear troubleshooting. No central Oksoko cloud account is ever required.
- **Local Mode & Remote Mode:**
  - *Local Mode:* Run directly on a personal computer with no separate server required.
  - *Remote Mode:* Connect securely to a self-hosted Oksoko server with explicit authentication and network policy controls.
  - Platform priority: Linux first, with Windows and macOS compatibility on the long-term roadmap.

### G. General-Purpose File & Artifact Management
Oksoko is not limited to text and source code. Future workspaces will manage general artifacts — **PDF, Word, Excel, images, audio, and video** — with:
- Workspace-scoped artifact storage, strict upload size limits, path/symlink isolation, and resource caps.
- Authorized agents invoking optional external tools (e.g., **FFmpeg, Whisper, ImageMagick, Python**) rather than embedding bespoke media/document editors inside Oksoko Core.

### H. Operating Modes & Permission Boundaries
- `CHAT` (chat-only by default — no terminal, file writes, or system actions), `SOLO`, `TEAM`, `COUNCIL`, `COURT`, `TOURNAMENT`, `AUTOPILOT` (bounded pre-authorized tasks), and `AUTO` (deterministic routing by default without forcing an extra LLM call on simple prompts).
- Neither `AUTO` nor `AUTOPILOT` may silently escalate permissions. Permission categories (`chat_only`, `read_workspace`, `write_workspace`, `execute_commands`, `network_access`, `external_api`, `publish_content`, `send_messages`, `deploy`, `access_personal_memory`, `manage_scheduled_tasks`) are enforced in runtime code, never by prompt text alone.

## 4. Long-Term Usability Acceptance Criteria (Real-User Validation)

Future releases (v0.2+) will be validated against concrete end-user scenarios:
1. A non-technical user completes installation via Setup Wizard without opening a terminal.
2. Everyday natural conversation works cleanly in Simple Mode.
3. Switching agents (manual or quota failover) preserves conversation context transparently.
4. A user uploads a video and receives a processed MP4 artifact via an authorized tool workflow.
5. A user uploads a PDF or Excel file and receives a structured analysis.
6. A conversation started on desktop/Web UI continues seamlessly in Native Telegram Bot.
7. When an agent hits its quota limit, another eligible agent takes over safely.
8. Sensitive or externally visible actions always require clear user approval.
