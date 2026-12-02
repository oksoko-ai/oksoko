# Oksoko Architecture

> **Many minds. One will.**

## 1. Design Philosophy

Oksoko Core is a **deterministic, provider-independent, work-type-agnostic runtime** for a personal AI operating platform (see [PRODUCT_VISION.md](PRODUCT_VISION.md)). It makes no LLM calls of its own. Reasoning and planning belong to the active `DIRECTOR` agent; scheduling, role enforcement, fencing leases, quota routing, checkpointing, process supervision, and failover belong to deterministic Python code.

**Hermes Independence & Non-Coding Generalization:** Hermes Agent (or any other assistant) is never a required dependency, central director, or single point of failure. Likewise, Git repositories and `devam.md` are specialized capabilities of `development` workspaces — Core itself does not require Git to orchestrate general chat, research, social media, or automation workspaces.

## 2. Layered Architecture

Claude Code and OpenAI Codex are the two managed providers in v0.1. Either may be Director or Worker and may take over from the other under the existing gates. Antigravity discovery sits outside managed dispatch. MCP exposes project-bound read-only tools by default. A provider-independent external MCP Director remains v0.2 research with its own prospective trust model.

```text
  Native CLIs   Oksoko CLI   [v0.2: Native Web UI (Simple/Expert)]   [v0.2: Telegram Bot]   [Optional: Hermes]
       \            |                         |                              |                    /
        +-------------- Unified Interface Layer (Local MCP / IPC / Concurrency Guard) -----------+
                                          |
  ====================================== OKSOKO CORE =======================================
  - Workspace Registry & Policy (development, general_chat, research, social_media, custom)
  - Multi-Layer Memory Boundaries (Personal | Workspace | Conversation | Operational State)
  - Universal Agent Registry (Agent / Provider / Model / Auth Profile / Quota Pool)
  - Session & Leadership Manager (dynamic DIRECTOR/WORKER, single-writer lease + fencing)
  - Task State Machine & Queue (idempotency, retry/depth/concurrency limits, auto_resume)
  - Quota Router (MAX_QUOTA, Quota Reserve, Shared Pools, Proactive Handover, capabilities)
  - Failover & Handover Engine (graceful cancel -> lease transfer -> handover bundle)
  - Process Runner (shell=False, streaming, process groups, bounded logs, secret redaction)
  - Authoritative Operational Store (SQLite WAL + append-only Event Journal)
  ==========================================================================================
                         /                                           \
    Universal AgentAdapter SDK (v1.0)                     [v0.3] Tool Connector SDK
     ("Who performs the task?")                        ("Which external tools can run?")
   Claude | Codex | SDK extension points              GitHub | Telegram | Web | Social | MCP
```

## 2.1 Architectural Boundaries for Long-Term Extensibility

- **Workspace Generalization:** `WorkspaceType` separates `development` (Git inspection, worktree isolation, `devam.md`) from `general_chat`, `personal_assistant`, `research`, `social_media`, `marketing`, `business`, and `custom` workspaces. Non-development workspaces never require Git or `devam.md`.
- **Agent Adapter vs. Tool Connector:** Agent Adapters execute reasoning/tasks (and participate in quota routing/failover). Tool Connectors (planned v0.3) expose external capabilities with workspace/action-scoped permissions and explicit approval gates for external side effects.
- **Multi-Layer Memory Authoritative Sources:**
  - *Operational State* (leases, tasks, quotas, approvals) → SQLite authoritative.
  - *Workspace Memory* → SQLite structured records + optional human-editable `devam.md` for `development` workspaces.
  - *Conversation Memory* (v0.2) → provider-independent canonical message log in SQLite (native provider session IDs stored as optional references only).
  - *Personal Memory* (v0.2) → isolated user-editable store, never leaked across workspaces without policy approval.
- **Unified Interfaces, Simple/Expert UX & Concurrency:** Future interfaces (Native Web UI with Simple Mode default & Expert Mode, Native Telegram Bot via long polling, TUI, Local API) are strictly optional interface adapters speaking to the exact same Core and single-writer fencing lease, preventing cross-interface race conditions. Web UI defaults to `localhost` only (Local Mode), with authenticated Remote Mode opt-in.
- **Artifact & File Management Boundary:** General non-code artifacts (PDF, Word, Excel, images, audio, video) are managed per workspace with strict upload size limits, safe path validation, and resource bounds. Processing is delegated to authorized agents using optional external tools (e.g., FFmpeg, Whisper, ImageMagick, Python) rather than embedding heavy media engines inside Oksoko Core.
- **Six-Way Agent Separation & Fault Isolation:** `Agent`, `Provider`, `Model`, `Auth Profile`, `Quota Pool`, and `Capabilities` are modeled independently (`AgentProfile` in `src/oksoko/models.py`). Profiles sharing a `Quota Pool` never double-count capacity, and adapter crashes are isolated from Core.
- **Platform Portability (`PlatformAdapter`):** OS-specific filesystem paths (Linux XDG vs. macOS `~/Library`), binary discovery paths (including Apple Silicon `/opt/homebrew/bin` and Intel `/usr/local/bin`), advisory file locking, process-group termination, PID checks, and service manager metadata (`systemd` vs. `launchd`) are isolated in `src/oksoko/platform.py`. Core contains zero Linux-specific imports or syscalls.
- **Dependency Policy:** Core keeps zero external runtime dependencies (Python 3.11+ stdlib). Optional adapters, Tool Connectors, Telegram/Web interfaces, or Hermes bridges may carry isolated optional dependencies. See [ADAPTER_SDK.md](ADAPTER_SDK.md).

## 3. Managed Sessions vs. Native CLI Sessions

Managed coding CLIs (`claude`, `codex`) do not provide a supported API for an external orchestrator to intercept or freeze an already-running interactive TUI session. Oksoko is explicit about this boundary:

- **Managed Session (`oksoko run --agent <provider> ...`):** Oksoko owns the subprocess group, streams bounded logs, classifies quota/auth/network errors, enforces timeouts, stops the process before transferring the fencing lease, and guarantees automatic failover and checkpoint recovery.
- **Native CLI Integration (`oksoko mcp-serve`):** Native interactive CLI sessions connect to Oksoko as a local MCP server to read project context (`devam.md`), register sessions, record checkpoints, and delegate bounded `WORKER` subtasks. Unmanaged TUI sessions outside `oksoko run` cannot be forcibly halted by Oksoko if they hit a limit mid-turn; instead, checkpoints allow seamless continuation via `oksoko resume` or another CLI.

## 4. Authoritative State vs. Human Memory

- **SQLite (`~/.local/share/oksoko/state.db`):** Authoritative source of truth for projects, sessions, single-writer leases, fencing tokens, tasks, attempts, quota snapshots, checkpoints, and the event journal. Uses WAL mode and atomic transactions.
- **Markdown (`<project>/devam.md`):** Human-readable and human-editable project summary. Oksoko opens this literal regular file read-only. The memory view combines the notes with the latest committed SQLite checkpoint and replaces a legacy managed block only in the rendered view.
