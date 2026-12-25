# Oksoko Architecture

> **Many minds. One will.**

## 1. Design Philosophy

Oksoko Core is a **deterministic, provider-independent, work-type-agnostic runtime** for a personal AI operating platform (see [PRODUCT_VISION.md](PRODUCT_VISION.md)). It makes no LLM calls of its own. Reasoning and planning belong to the active `DIRECTOR` agent; scheduling, role enforcement, fencing leases, quota routing, checkpointing, process supervision, and failover belong to deterministic Python code.

**Hermes Independence & Non-Coding Generalization:** Hermes Agent (or any other assistant) is never a required dependency, central director, or single point of failure. Likewise, Git repositories and `devam.md` are specialized capabilities of `development` workspaces — Core itself does not require Git to orchestrate general chat, research, social media, or automation workspaces.

## 2. Layered Architecture

Claude Code (`claude`), OpenAI Codex (`codex`), and Google Antigravity (`agy`) are the built-in managed providers. Any eligible provider may be Director or Worker and may take over from another under the admission and quota gates. Antigravity takes read-only work, including the TEAM director role, only with `os_readonly_sandbox` on. Explicitly selected fail-closed adapters (`opencode`, `grok`) and loopback `local-*` / Ollama adapters extend execution without altering the zero-paid-fallback default. One read-only MCP connection can serve multiple registered projects. Each request selects a project explicitly. Dispatch requires separate opt-in. [Adapter matrix](ADAPTERS.md)

```text
  Native CLIs   Oksoko CLI   Native Web UI (Simple/Expert)   Telegram Bot & Mini App   [Proposed: Hermes]
       \            |                         |                              |                    /
        +-------------- Unified Interface Layer (Local MCP / ACP / Concurrency Guard) -----------+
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
    Universal AgentAdapter SDK (v1.0)                     Tool Connector SDK (v1.0)
     ("Who performs the task?")                        ("Which external tools can run?")
   Claude | Codex | Agy | Grok | OpenCode | Local             GitHub | GitLab | Web Research | API
```

## 2.1 Architectural Boundaries for Long-Term Extensibility

- **Workspace Generalization:** `WorkspaceType` separates `development` (Git inspection, worktree isolation, `devam.md`) from `general_chat`, `personal_assistant`, `research`, `social_media`, `marketing`, `business`, and `custom` workspaces. Non-development workspaces never require Git or `devam.md`.
- **Isolated checkouts.** Oksoko keeps the checkout, Git registration and branch for isolated runs in your projects. Retries choose an unused name, and `oksoko status` lists the directories on disk, including those in use.
- **Agent Adapter vs. Tool Connector:** Agent Adapters execute reasoning/tasks (and participate in quota routing/failover). Tool Connectors (SDK `1.0`, including approval-gated GitHub and SSRF-protected Web Research) expose external capabilities with workspace/action-scoped permissions and explicit approval gates for external side effects.
- **Multi-Layer Memory Authoritative Sources:**
  - *Operational State* (leases, tasks, quotas, approvals) → SQLite authoritative.
  - *Workspace Memory* → SQLite structured records + optional human-editable `devam.md` for `development` workspaces.
  - *Conversation Memory* → provider-independent canonical message log in SQLite (native provider session IDs stored as optional references only).
  - *Personal Memory* → isolated user-editable store, never leaked across workspaces without policy approval.
- **Unified Interfaces, Simple/Expert UX & Concurrency:** Optional interfaces (Native Web UI with Simple Mode default & Expert Mode in EN/TR, Native Telegram Bot via long polling + Mini App, read-only TUI, Local MCP/ACP) are strictly optional interface adapters speaking to the exact same Core and single-writer fencing lease, preventing cross-interface race conditions. Web UI defaults to `localhost` only (Local Mode), with authenticated Remote Mode opt-in.
- **Artifact & File Management Boundary:** General non-code artifacts (PDF, Word, Excel, images, audio, video) are managed per workspace with strict upload size limits, safe path validation, and resource bounds. Processing uses workspace-isolated `shell=False` local extractors (`pdftotext`, `ffprobe`, `ffmpeg`, `whisper`, `magick`) rather than embedding heavy media engines inside Oksoko Core.
- **Six-Way Agent Separation & Fault Isolation:** `Agent`, `Provider`, `Model`, `Auth Profile`, `Quota Pool`, and `Capabilities` are modeled independently (`AgentProfile` in `src/oksoko/models.py`). Profiles sharing a `Quota Pool` never double-count capacity, and adapter crashes are isolated from Core.
- **Platform Portability (`PlatformAdapter`):** OS-specific filesystem paths (Linux XDG, macOS `~/Library`, Windows `%APPDATA%`/`%LOCALAPPDATA%`), binary discovery paths (including Apple Silicon `/opt/homebrew/bin`, Intel `/usr/local/bin`, and Windows WinGet Links), advisory file locking, Win32 ACL / 8.3 short-path checks, process-group / Job Object termination, PID checks, and service manager metadata (`systemd`, `launchd`, Windows Task Scheduler) are isolated in `src/oksoko/platform.py` and `src/oksoko/_windows.py`. Core contains zero OS-specific syscall bypasses.
- **Dependency Policy:** Core keeps zero external runtime dependencies (Python 3.11+ stdlib). Optional adapters, Tool Connectors, Telegram/Web interfaces, or Hermes bridges may carry isolated optional dependencies. See [ADAPTER_SDK.md](ADAPTER_SDK.md).

## 3. Managed Sessions vs. Native CLI Sessions

Managed coding CLIs (`claude`, `codex`, `agy`) do not provide a supported API for an external orchestrator to intercept or freeze an already-running interactive TUI session. Oksoko is explicit about this boundary:

- **Managed Session (`oksoko run --agent <provider> ...`):** Oksoko owns the subprocess group, streams bounded logs, classifies quota/auth/network errors, enforces timeouts, stops the process before transferring the fencing lease, and supports checkpoint recovery and automatic failover to an eligible profile.
- **Native CLI Integration (`oksoko mcp-serve`):** Native interactive CLI sessions connect to Oksoko as a local MCP server to read project context (`devam.md`), and, when dispatch is enabled, delegate bounded `WORKER` subtasks. Unmanaged TUI sessions outside `oksoko run` cannot be forcibly halted by Oksoko if they hit a limit mid-turn; instead, checkpoints allow seamless continuation via `oksoko resume` or another CLI.

## 4. Authoritative State vs. Human Memory

- **SQLite (`~/.local/share/oksoko/state.db`):** Authoritative source of truth for projects, sessions, single-writer leases, fencing tokens, tasks, attempts, quota snapshots, checkpoints, and the event journal. Uses WAL mode and atomic transactions.
- **Markdown (`<project>/devam.md`):** Human-readable and human-editable project summary. Oksoko opens this literal regular file read-only. The memory view combines the notes with the latest committed SQLite checkpoint and replaces a legacy managed block only in the rendered view.
