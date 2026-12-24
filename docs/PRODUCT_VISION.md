# Oksoko Product Vision

## 1. Product definition and audience

Oksoko is an source-available, self-hosted system for coordinating AI agents.
It supports software projects, general chat, research, and other workspace
types. The goal is to make setup and everyday work accessible to people
who are unfamiliar with terminals and provider configuration.

## 2. Core Principles & Non-Commercial Ethos

- **Elastic License 2.0 (ELv2) & Non-Commercial Focus:** Oksoko is licensed under the Elastic License 2.0 (`Elastic-2.0`) and exists to solve real user problems, reduce vendor lock-in, and build sustainable self-hosted infrastructure. Feature paywalls, usage throttling, mandatory cloud accounts, ads, and forced telemetry are explicitly out of scope.
- **Self-Hosted & Local-First:** Runs on a local workstation or self-hosted server. The core requires no Oksoko cloud account.
- **Zero-Dependency Core:** Python 3.11+ standard library Core; optional adapters, connectors, interfaces, and integrations manage their own isolated optional dependencies.
- **Provider independence.** Managed routing supports eligible Claude Code, Codex, and Antigravity profiles. Other adapters have individual admission requirements. Hermes remains an optional integration proposal. [Adapter matrix](ADAPTERS.md)
- **Quota-Aware & User-Controlled:** `MAX_QUOTA`, `SMART_ROUTING`, `Quota Reserve`, `Shared Quota Pools`, `Proactive Handover`, and `Automatic Failover` operate across both coding tasks and general conversations without silent paid API fallbacks.

## 3. Architectural Pillars

### A. General Workspace Model
`Development` repositories are a specialized `WorkspaceType`, not the only one. Supported workspace types include `development`, `general_chat`, `personal_assistant`, `research`, `social_media`, `marketing`, `business`, and `custom`.
- Git features (worktrees, diffs, branches, commits) and `devam.md` apply to `development` workspaces; non-development workspaces never require a Git repository.
- Every workspace enforces independent memory, agent/quota policies, tool permissions, and security boundaries.

### B. Conversation history

The Panel stores provider-independent conversation history. Project-free
chats support messages and follow-ups. The workspace selector scopes chat
history and lets chats read a filtered copy of the registered project's files.
Switching agents with curated context and continuing a
conversation across interfaces remain goals. [Current chat behavior](USAGE.md#local-conversation-and-projects)

### C. Multi-Layered Memory (Strict Isolation)
1. **Personal Memory:** User preferences, communication style, explicitly approved personal facts (viewable, editable, exportable, deletable).
2. **Workspace Memory:** Workspace-specific decisions, completed/pending work, rules, failure memory (`devam.md` preserved for `development` workspaces; SQLite authoritative for structured state).
3. **Conversation Memory:** Canonical conversation history, summaries, and relevant message context.
4. **Operational State (SQLite Authoritative):** Active director leases, fencing tokens, task queue, checkpoints, quota pools, pending approvals.

Cross-workspace memory never leaks automatically; personal chats stay isolated from software projects.

### D. Agent adapters and tool connectors

The Agent Adapter SDK describes how agents run. The Tool Connector SDK
defines scoped actions and approval requirements for external tools.
GitHub, GitLab, Web Research, and scoped custom APIs are available.
Email, calendars, cloud drives, social channels, WordPress, browser, SSH,
and broader MCP connectors remain goals. [Adapter SDK](ADAPTER_SDK.md) · [Connector SDK](CONNECTOR_SDK.md)

### E. Interfaces

- The loopback Web Panel supports chat, workspace history, jobs, approved
  write delivery, quota, memory, and settings. It offers Simple and Expert
  modes in English and Turkish.
- The optional Telegram bot uses outbound polling. It supports jobs, status,
  deliverable review, and approval in allowlisted private chats. The optional
  Mini App shows job and quota status for the owner.
- The CLI, read-only TUI, local API, MCP, and local ACP bridge each expose
  a supported subset of job or state operations. The Panel, CLI, and local
  MCP share the workflow service. Telegram supports follow-ups to its job
  results and can receive shared Panel reports.

### F. Setup and deployment

User-local installation and Panel setup are available on Linux, macOS, and
Windows. The setup flow can detect local providers, guide supported sign-in
and verification, and pair Telegram. Platform and provider coverage vary.
The goal is to complete installation and the first job without a terminal,
including on devices with missing prerequisites. Authenticated remote access
is available for self-hosted deployments. [Installation and platform evidence](INSTALLATION.md)

### G. General-Purpose File & Artifact Management
The goal is to extend existing workspace file handling to support a wider range of workflows for general artifacts — **PDF, Word, Excel, images, audio, and video** — with:
- Workspace-scoped artifact storage, strict upload size limits, path/symlink isolation, and resource caps.
- Authorized agents invoking optional external tools (e.g., **FFmpeg, Whisper, ImageMagick, Python**) rather than embedding bespoke media/document editors inside Oksoko Core.

### H. Operating Modes & Permission Boundaries
- `CHAT` (chat-only by default — no terminal, file writes, or system actions), `SOLO`, `TEAM`, `COUNCIL`, `COURT`, `TOURNAMENT`, `AUTOPILOT` (bounded pre-authorized tasks), and `AUTO` (deterministic routing by default without forcing an extra LLM call on simple prompts).
- Neither `AUTO` nor `AUTOPILOT` may silently escalate permissions. Permission categories (`chat_only`, `read_workspace`, `write_workspace`, `execute_commands`, `network_access`, `external_api`, `publish_content`, `send_messages`, `deploy`, `access_personal_memory`, `manage_scheduled_tasks`) are enforced in runtime code, never by prompt text alone.

## 4. Long-Term Usability Acceptance Criteria (Real-User Validation)

Validate releases against these end-user scenarios:
1. A non-technical user completes installation via Setup Wizard without opening a terminal.
2. Everyday natural conversation works cleanly in Simple Mode.
3. Switching agents (manual or quota failover) preserves conversation context transparently.
4. A user uploads a video and receives a processed MP4 artifact via an authorized tool workflow.
5. A user uploads a PDF or Excel file and receives a structured analysis.
6. A conversation started on desktop/Web UI continues seamlessly in Native Telegram Bot.
7. When an agent hits its quota limit, another eligible agent takes over safely.
8. Sensitive or externally visible actions always require clear user approval.
