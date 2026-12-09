<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/brand/oksoko-lockup-dark-bg.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/brand/oksoko-lockup-transparent.svg">
    <img alt="Oksoko" src="docs/brand/oksoko-lockup-transparent.svg" width="220">
  </picture>
</div>

# Oksoko — Multi-Agent Orchestration & AI Operating Platform

> **Many minds. One will.**
> *Your AI subscriptions. Your team. Your rules.*
> *Complexity is our responsibility, not the user's.*

**Oksoko** is an open-source, self-hosted, provider-independent AI operating platform that unifies agents, conversations, memory, tools, and automation — starting with a rock-solid, quota-aware multi-agent orchestration Core.

Oksoko is inspired by Öksökö, the mythical multi-headed eagle of Sakha epic tradition. Its many heads symbolize independent agents working toward a shared goal. Leadership can change, but the mission and project memory remain.

---

## Core Principles

- **Provider-Independent & Hermes-Free Core:** Oksoko Core is a deterministic Python 3.11+ runtime with zero external runtime dependencies. It does not depend on any single AI provider, paid API key, or external orchestrator (such as Hermes Agent).
- **Dynamic Leadership:** Whichever supported agent receives a user's task becomes the session's `DIRECTOR`. Other agents act as bounded `WORKER`s. No provider is permanently hardcoded as boss.
- **Quota-Aware Routing (`MAX_QUOTA`):** Routes and fails over to the authorized, capable agent with the highest normalized available capacity — supporting **Quota Reserve** for critical tasks, **Proactive Handover** thresholds, and honest handling of `unknown` quotas.
- **Safe Automatic Failover:** Stops the active process, advances a fencing/generation lease in SQLite, preserves dirty Git changes and checkpoints, and hands a structured bundle to the next leader.
- **Human-Readable Shared Memory (`devam.md`):** Reads human notes from the project and combines them with the latest committed SQLite checkpoint.
- **No Silent Paid Fallbacks:** Uses the official provider CLIs with subscription admission. Oksoko strips API keys and paid cloud routing variables, blocks known paid sessions, and disables paid API fallback.

## Implementation Status

Version 0.6.5 fixes Grok Build version-banner channel parsing (`[stable]`) and single-member UPG `~/.grok` directory checks (#19), exempts explicitly dispatched non-subscription adapters without percentage quota telemetry (`opencode`, `grok`, `kimi`, `ollama`) from `hard_quota_threshold_pct` unknown-telemetry denial while preserving exhausted holds and subscription fail-closed checks, and surfaces blocked worker error reasons in TEAM tasks (#20). Version 0.6.4 fixes one-click Panel sign-in under minimal macOS LaunchAgent / Linux `systemd` `PATH` environments (`AuthFlowService._resolve_binary()` + candidate bin dir `PATH` augmentation) and adds localized release download guidance on **Settings → Devices & Updates** for service-managed installations. Version 0.6.3 adds fail-closed default access probes, one-click Panel device-code sign-in, and restart-persistent account-scoped subscription confirmation (`billing-ack`) for **Grok Build** and **Kimi Code**, injects `--skip-trust` for **Gemini CLI** plan mode, allows explicit single-turn `SOLO` + `READ_ONLY` jobs on worker-capable optional adapters (`opencode`, `grok`, `kimi`), and ships 6 Web Panel fixes verified in a clean Chromium browser audit (DOM null/false hygiene, mobile header layout, Ollama `503` probe cache, topbar fade, and localhost access-key visibility). Version 0.6.2 completes full Web Panel parity for every shipped Oksoko capability without requiring a terminal: all 7 Shared Work workflow modes & actions, named profile removal & Ollama/optional-provider/API configuration, one-click Oksoko Skill & MCP client integration (`Settings → Integrations`), project settings/fleets/patch comparison/guardian/rerun/handover/artifacts/update apply, real Connectors (`github`, `gitlab`, `web_research`, `custom_api`) & workspace Media extraction, and 4-layer Memory/conflict-queue + searchable Journal/Logs & Paths maintenance. Version 0.6.0 (Feature Freeze) completes 3-OS zero-terminal double-click installation parity (Windows `Install-Oksoko.cmd`, macOS `Install-Oksoko.command` + LaunchAgent + Homebrew panel CLI install, Linux `Install-Oksoko.sh` + `systemd --user` + `.desktop` + optional setup provider offers), finishes the fail-closed provider matrix with Kimi Code, DeepSeek, and Gemini API free-tier adapters, adds SSRF-protected GitLab & Custom Scoped API connectors, pure-stdlib Office XML extraction with zip-bomb/media limits, and a third-party Adapter/Connector SDK 1.0 compliance kit (`sdk_compliance.py`). Version 0.5.9 adds live free-model OpenCode support plus fail-closed Gemini CLI, Qwen Code, OpenRouter (`:free` vs. budget-capped paid), and Aider adapters, Windows in-panel CLI install & Add Account flows, double-click `Install-Oksoko.cmd`, `oksoko web open`, Windows doctor/quota/folder-picker fixes (#17), and independent security audit hardening (`update_global_config` locking, fd/thread cleanup). Version 0.5.8 adds per-seat quota pool separation across Team/Business workspaces (Codex, Claude, Antigravity), quota handoff timeline cards, a read-only Proof (claim vs. evidence) view alongside delivery review, a strictly isolated Panel-first offline demo (`oksoko try`, `POST /api/demo/try`), attempt-bound mid-turn worker reports (`oksoko report`), a read-only warm `codex app-server` pilot with SQLite continuity receipts (`warm_codex.py`), workspace-scoped `sqlite3` FTS5 memory retrieval & owner-reviewed conflict queue, and saved roster presets (`fleets.py`) with approval-bound multi-worktree patch comparison. Version 0.5.7 ships the unified modern Web Panel SPA (`src/oksoko/ui/static/`) with Light/Dark theme switching, Zero-Terminal agent sign-in/billing-ack/clean-profile flows, 8-char device pairing & 7-day persistent sessions, in-panel runtime settings & agent pause/enable toggles, a QR-based Telegram pairing wizard & refreshed Mini App, 30-minute Claude statusLine freshness, and the Windows Issue #16 fix (`validate_config_root` Win32 ACL check + read-only `CodexSandboxUsers` ACE support). Version 0.5.6 fixes Antigravity (`agy`) `MAX_QUOTA` routing with `model=default` and epoch-0 placeholder pools plus stale Claude last-reading visibility in `oksoko quota` (#15), hardens Windows capability SID validation, shared-project vs. private-state file opening, 8.3 short-path sensitive-file filtering, `telegram_bot` PID checks, and custom `-InstallDir` updates/uninstalls, and completes OpenCode CLI `--agent plan --pure` JSONL stream parsing. Version 0.5.5 completes native Windows runtime portability for Panel, Work, Conversations, Memory, Artifacts, Outcomes, Telegram Bot, and Interactive Update (#10, #13, #14), fixes Windows crash recovery (#11) and intermittent WAL sidecar races (#12), supports Windows 11 AppContainer capability SIDs (`S-1-15-3-*`), WinGet Links discovery, and `install.ps1 -InstallDir`, applies independent security audit hardening (Claude probe isolation, POSIX `0o022` state-root check, uniform hard-quota admission, Telegram probe deadline lock, and POSIX WAL sidecar checks), and adds a fail-closed OpenCode CLI adapter (`opencode`). Version 0.5.4 (Feature Freeze) fixes Windows managed worker PID registration and SQLite WAL sidecar verification (#9), adds user-scoped Windows Task Scheduler background services (`windows_services.py`), Panel First-Run and Telegram Setup Wizards (EN/TR), loopback-only Ollama local model discovery and Panel model selection, workspace-isolated media extractors (`pdftotext`, `ffprobe`, `ffmpeg`, `whisper`, `magick`), approval-gated GitHub and SSRF-protected Web Research connectors, bounded `COUNCIL` / `COURT` / `AUTOPILOT` modes, a fixed-seed Arena Benchmark runner, and macOS CI portability fixes. Version 0.5.3 fixes Windows quota probing for Claude Code (#7) and OpenAI Codex (#8) so managed Windows runs admit both providers cleanly. Version 0.5.2 improves `route explain` (clear offline `billing_unprobed` status + opt-in `--probe`, #4; bounded retry when the Panel is running, #5) and distinguishes refused provider settings from missing CLIs in `doctor` / `agents list` (#6). Version 0.5.1 fixes two physical-Windows bugs: read-only MCP/state opening on checkpointed Windows databases (#2) and Claude Code verification when `C:\Users\<user>` is owned by `NT AUTHORITY\SYSTEM` (#3). Version 0.5.0 adds native Windows PowerShell installation, uninstallation, and verified `.cmd` wrapper updates (`scripts/install.ps1`, `scripts/uninstall.ps1`), evidence-based model and reasoning-effort selection (`smart_routing.py`), an optional opt-in hard quota admission threshold (`hard_quota_threshold_pct`), live mid-task handover execution (`handover_exec.py`), and an automated `shell=False` acceptance-criteria verifier (`acceptance.py`). Version 0.4.9 adds the expandable "Who did the work?" subtask attribution view (EN/TR), optional-provider IDE/CLI discovery, multi-candidate anonymous Arena runs, a fail-closed Grok Build adapter, local/Ollama RAM and concurrency guardrails, an extended provider catalog, versioned Adapter/Connector SDK 1.0 verifiers, and a workspace-isolated media validator. Version 0.4.8 adds update discovery before interactive jobs, with explicit confirmation for supported local source installations. Version 0.4.7 added a line-by-line diff preview for isolated write deliverables in the project Panel before digest-bound approval. It also adds bounded profile preflight, TEAM attempt attribution, and an offline [Tool Connector SDK compatibility kit](docs/CONNECTOR_SDK.md). See the [installation guide](docs/INSTALLATION.md) for platform coverage and schema 7 upgrade and rollback.

### New in v0.4

- Guided setup, Simple and Expert panel modes in English and Turkish, a read-only terminal dashboard, and Social Media and Research workspaces.
- Project-scoped private memory controls, Smart Context, Failure Memory, and Telegram continuity for shared reports.
- Model and effort selection, passive routing and handover previews, and verified outcomes. Flight Recorder, rerun previews, journal export and retention, and Project Guardian help inspect and manage existing work.
- Digest-verified adapter plugins, approved tool connectors, scoped artifacts, a loopback model adapter, and default-zero paid spend.
- Local ACP text prompts, status and cancellation through managed read-only jobs, plus MCP cancellation notifications. See the [usage guide](docs/USAGE.md#10-local-acp-bridge).

### New in v0.3.1

- Submit a bounded read-only job from an authorized Claude Code, Codex, or Antigravity session and retrieve the result after reconnecting. See [External Director](docs/design/EXTERNAL_DIRECTOR.md).
- Run the seven panel workflows through `oksoko work` or an opt-in local MCP connection. They share the queue and the explicit Autopilot approval step.
- Install the [Oksoko skill](skills/oksoko/SKILL.md) into the originating client's personal skills directory for guided setup and task submission.

### New in v0.3

- Run `oksoko web` to open a local panel with persistent conversations, read-only and reviewed write jobs, provider quota, and an optional server folder for project context.
- Choose Analysis, Auto, Council, Court, Tournament, Shadow Agent, or one-time Autopilot. Oksoko filters and snapshots the selected folder before passing its contents to the job.
- Eligible panel jobs can use comparable verified outcomes and elapsed time for agent selection. With insufficient evidence, Oksoko falls back to quota-based routing.
- CLI TEAM write deliveries report the worker's test outcome as unverified. Review the delivery digest and run your own checks before applying it.

### Implemented in v0.2
- Deterministic Core state machine and SQLite (WAL) authoritative state store with append-only event journal
- Project registration and cross-project isolation (canonical path + stable `project_id`)
- Dynamic `DIRECTOR` / `WORKER` role enforcement, single-writer project lease with fencing tokens, and delegation depth limits
- `MAX_QUOTA` routing policy with per-agent **Quota Reserve**, **Proactive Handover** readiness checks, and unknown/stale quota fallback
- Safe managed failover (`oksoko run --agent ...`), manual handover (`oksoko handover`), persistent quota queue (`paused_quota`), `pause`/`cancel`, and project-level persistent `auto_resume`
- Read-only project notes with fenced SQLite checkpoints and secret redaction
- Safe subprocess runner (`shell=False`, process groups, graceful cancel, timeouts, bounded output) and Git worktree isolation for parallel writes without touching dirty user working trees
- **Managed providers:** Claude Code (`claude`), OpenAI Codex (`codex`), and Google Antigravity (`agy`). Antigravity requires an allowlisted profile, an isolated Git worktree, and fail-closed usage and credit checks. See [provider setup and constraints](docs/USAGE.md#antigravity).
- Zero-dependency local MCP stdio server (`oksoko mcp-serve`, read-only by default) and non-invasive dry-run integration helper (`oksoko integrate --dry-run`)
- Explicit user-confirmed manual quota recovery (`oksoko quota recover <provider> --confirm`) and worker deliverable inspection and application with explicit digest-bound approval.
- Bounded parallel TEAM workers under global, project, and quota-pool limits.
- Optional [Telegram bot](docs/USAGE.md#9-telegram-bot-optional) for read-only and write jobs across projects, with deliverable approval and a tailnet Mini App for job and quota status.

### Planned (Roadmap)
- Expanded provider pilots (Grok Build, Kimi Code, DeepSeek, Qwen Code, Gemini CLI, Aider, OpenRouter, Gemini API free tier) and broader tool connectors are tracked in the roadmap.
- Physical Windows walkthrough and consolidated independent validation are planned ahead of the v1.0 release decision.
- See the [remaining development work](ROADMAP.md#remaining-development-work) and [release checklist](docs/RELEASE_V1_CHECKLIST.md) for details.


See [ROADMAP.md](ROADMAP.md) for full details.

## Quick Start

Prerequisites are Python 3.11+, Git, and `~/.local/bin` on your `PATH` (or another way to invoke the installed wrapper). Run the installer from the Oksoko checkout (on Windows PowerShell, run `.\scripts\install.ps1` and invoke `%LOCALAPPDATA%\oksoko\bin\oksoko.cmd` — see [Windows installation](docs/INSTALLATION.md#user-local-install-on-windows)). On Windows without a terminal, extract the release and double-click `Install-Oksoko.cmd`: it installs Oksoko for your user, starts the panel at logon, adds an **Oksoko** Start menu shortcut, and opens the panel, where missing provider CLIs and extra accounts can be added.

On macOS, extract the release to a folder you plan to keep and double-click `Install-Oksoko.command` in Finder. It installs for your user, starts the panel at login, and opens it already signed in. Reopen it with `~/.local/bin/oksoko web open`. The panel can install missing Claude Code and Codex CLIs through Homebrew after you confirm the command. [macOS installation](docs/INSTALLATION.md#double-click-install-on-macos)

On Linux, extract the release to a folder you plan to keep and run `Install-Oksoko.sh` from your file manager. It checks for Python 3.11 or newer, installs for your user, and opens the panel already signed in. Reopen it from the **Oksoko** applications menu entry. The panel starts at login when a systemd user session is available. [Linux installation](docs/INSTALLATION.md#double-click-install-on-linux)

```bash
# Install the user-local CLI wrapper (no sudo required)
./scripts/install.sh

# Verify local installation without provider calls
oksoko --version
oksoko paths

# Switch to your target project directory and register it
cd /path/to/your/project
oksoko init

# Inspect available agents and quota state (runs provider probes)
oksoko agents
oksoko quota

# Run a managed TEAM task with automatic failover support and one or more --delegate options
oksoko run --agent codex --mode team \
  --delegate "claude:Review the authentication module's input validation" \
  "Review the authentication module and summarize risks"

# Check status, resume from checkpoint, or manually transfer leadership
oksoko status
oksoko handover --to claude
oksoko resume
```

## AI-Assisted Installation

Give a terminal-enabled assistant (such as Claude Code, Codex, or Antigravity) this repository URL and ask it in plain language to install Oksoko and guide you. It follows the bilingual [AI installation guide](AI_INSTALL.md) to install, update, verify, or remove Oksoko on Linux, macOS, or Windows. The guide uses the user-local installer scripts (`scripts/install.sh` / `scripts/install.ps1`), detects supported CLIs locally, and proposes read-only MCP configuration for approval. Home and configured state paths may use symlinked ancestors.

Linux, macOS veya Windows’ta kurulum, güncelleme, doğrulama ve kaldırma için terminal erişimli bir yapay zekâ ajanına (Claude Code, Codex veya Antigravity) bu depo adresini verip sade Türkçe ile kurmasını ve sizi yönlendirmesini isteyebilirsiniz. Ajan [Türkçe kurulum kılavuzunu](AI_INSTALL.md#türkçe) izler, mevcut istemcileri yerel olarak saptar ve salt okunur MCP yapılandırmasını onayınıza sunar. Ev ve durum dizinlerine sembolik bağlantı içeren üst yollardan erişilebilir.

## Safe local operation

Use `oksoko paths` and `scripts/uninstall.sh --purge-state --dry-run` to inspect state before removal. Install from a reviewed commit in a separate checkout. Use the development checkout for direct writes, applying deliverables and running tests. Reinstall from a reviewed commit when updating the running source.

Known paid sessions are blocked. `oksoko agents billing-ack <provider> --confirm` requires a verified account and an explicit subscription and disabled-overage confirmation. Status and resume report blocked prompt reviews when stored text cannot authenticate the original request.

## Documentation

- [Product Vision](docs/PRODUCT_VISION.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Universal Adapter SDK](docs/ADAPTER_SDK.md)
- [Built-in Adapters & Capabilities](docs/ADAPTERS.md)
- [Quota & Failover Semantics](docs/QUOTA_AND_FAILOVER.md)
- [Security & Threat Model](docs/SECURITY.md)
- [Installation & Rollback](docs/INSTALLATION.md)
- [Usage Guide](docs/USAGE.md)
- [Brand & Sources](docs/BRAND.md)
- [v0.1 Release Acceptance](LIVE_SMOKE_TEST_PLAN.md#v01-release-acceptance)

## Feedback and contributions

Report a reproducible problem in [GitHub Issues](https://github.com/oksoko-ai/oksoko/issues) or submit a pull request using the [contribution guide](CONTRIBUTING.md). Include the Oksoko version, operating system, and relevant CLI version. Remove credentials, account identifiers, and private project content from shared logs.

## License

Licensed under the [Apache License 2.0](LICENSE).
