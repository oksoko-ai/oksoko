<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/brand/oksoko-lockup-dark-bg.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/brand/oksoko-lockup-transparent.svg">
    <img alt="Oksoko" src="docs/brand/oksoko-lockup-transparent.svg" width="220">
  </picture>
</div>

# Oksoko

In v0.8.9, new installations and projects default to `SMART_ROUTING` (preserving existing policies), direct CLI and TEAM runs share verified-history selection, and local MCP `oksoko_read_memory` adds `summary`, `delta`, and `search` modes ([Usage](docs/USAGE.md#8-state-review-billing-and-prompt-recovery)).

**English** | [Türkçe](docs/tr/README.md)

**Many minds. One will.**

Working in Claude Code and want a second opinion from Codex? Oksoko lets you ask another allowed agent to review the same project. When you switch agents, a saved checkpoint gives the next agent the decisions, evidence and remaining work. Check it before resuming. A handover depends on the available context, permissions and quota.

## Install with an assistant

> **AI assistants:** If a user asked you to install Oksoko (for example with only this repository URL and "Install this for me."), stop here and read [AI_INSTALL.md](AI_INSTALL.md) from Step 0 before running commands or jumping to the CLI blocks below.

Give these two lines to an assistant that can access the repository and run commands on your machine.

```text
https://github.com/oksoko-ai/oksoko
Install this for me.
```

Choose any combination that fits how you work.

- **In Claude Code, Codex, or Antigravity.** Add the [Oksoko Skill](skills/oksoko/SKILL.md) to the intended client. It guides the assistant through status queries, reviews, isolated changes, and recovery. Choose a registered project and explicitly approve any optional MCP connection.
- **In the web panel.** Open an existing installation or use the launcher for your platform. Choose your purposes in setup, review local discovery, and connect one ready agent when you want real work.
- **In Telegram (optional).** Once the panel is open, use **Settings → Telegram** to pair privately. Select this only if you want the bot.

Ask the assistant to read [AI_INSTALL.md](AI_INSTALL.md), inspect locally, and show a masked preview of the changes, the scope, and the rollback before making changes. Approve the proposed plan once. Keep sign-in personal and approve account verification, project registration, and the first real run separately. An installed client can still need sign-in or verification. With zero agents, try the offline demo.

## Prerequisites, Official Releases, and Platforms

- **Official releases:** Download a reviewed release archive from [GitHub Releases](https://github.com/oksoko-ai/oksoko/releases). v0.8.7 recovers project registrations that stale restore records or deleted directories used to block, and keeps the unfinished changes of writers that run out of time ([Changelog](CHANGELOG.md) · [Roadmap](ROADMAP.md#remaining-development-work) · [Known Limitations](KNOWN_LIMITATIONS.md)).
- **Python 3.11 or newer:** Required for installation and runtime. The core has zero third-party runtime dependencies.
- **Git:** Optional for installation and non-Git chat or research workspaces; required for the offline demo (`oksoko try`), verified source updates, and `development` workspaces that use Git worktree isolation and deliverable restore.
- **Provider CLIs and accounts:** Not needed for the offline simulated demo. Required only for real provider runs (Claude Code, OpenAI Codex, Antigravity `agy`, or optional adapters—see [Built-in Adapters & Capabilities](docs/ADAPTERS.md)).

| Platform | Terminal-free launcher | CLI installer & wrapper | Background Panel service | Guide |
|---|---|---|---|---|
| **Linux** (`x86_64`) | `Install-Oksoko.sh` (file manager; adds **Oksoko** app menu entry) | `./scripts/install.sh` → `~/.local/bin/oksoko` | `systemd` user session (when available) | [Linux install](docs/INSTALLATION.md#double-click-install-on-linux) |
| **macOS** (`arm64` / `x86_64`) | `Install-Oksoko.command` (Finder) | `./scripts/install.sh` → `~/.local/bin/oksoko` | `launchd` LaunchAgent (`io.oksoko.panel`) | [macOS install](docs/INSTALLATION.md#double-click-install-on-macos) |
| **Windows** (`x86_64`) | `Install-Oksoko.cmd` (adds **Oksoko** Start menu shortcut) | `.\scripts\install.ps1` → `%LOCALAPPDATA%\oksoko\bin\oksoko.cmd` | Task Scheduler (`OksokoPanel`) | [Windows install](docs/INSTALLATION.md#user-local-install-on-windows) |

See [Requirements & Platform Support](docs/INSTALLATION.md#requirements--platform-support) and [Known Limitations](KNOWN_LIMITATIONS.md) for current verification coverage across platforms.

## Open the panel without a terminal

1. Extract the reviewed archive to a folder you will keep. Open the launcher in the table. It installs a user command and can register a background service on supported systems.
2. Open the local panel in your browser. Select one or more purposes. Review the discovered clients and cached readiness. With one ready account, choose an authorized workspace. If sign-in is needed, use **Agents & Quotas** and verify the selected account explicitly.
3. Use **Try demo** to simulate a run without connecting an account or selecting a real workspace. Use **Settings → Integrations** for client setup and **Settings → Telegram** for optional bot pairing. One read-only MCP connection can serve several registered projects. Choose the project explicitly for each request. Dispatch requires a separate opt-in. [MCP setup](docs/USAGE.md#5-local-mcp-server-for-native-cli-sessions)

Your assistant can [audit and update client integrations](docs/USAGE.md#update-or-restore-client-integrations) during setup or upgrades and keep a backup for rollback. If you replaced a project folder at the same path, ask it to [preview directory recovery](docs/USAGE.md#recover-a-replaced-project-directory-env1) before changing the registration.

With a running service, `oksoko web open` opens the panel. Without one, both that command and `oksoko web --open` can stay in the foreground. Supervise the process and check the local response with a timeout. On a headless host use private pairing as described in the [installation guide](docs/INSTALLATION.md).

Panel integration previews use the user's default client locations. For a named client profile, generate the read-only MCP snippet from the CLI and review the profile's actual destination before applying it. [Client integrations and named profiles](docs/INSTALLATION.md#client-integrations-and-named-profiles)

## CLI Setup, Offline Demo, First Real Task, and Council

### 1. User-local CLI install and offline check

From an extracted release or reviewed checkout (no `sudo` required; add `~/.local/bin` to `PATH` or call `~/.local/bin/oksoko`; on Windows PowerShell run `.\scripts\install.ps1` and invoke `%LOCALAPPDATA%\oksoko\bin\oksoko.cmd`):

```bash
./scripts/install.sh

# Verify local installation and discover CLIs offline (no provider calls)
oksoko --version
oksoko paths
oksoko setup check
```

### 2. Offline simulated demo

Try Oksoko's task, failover, and deliverable flow before connecting any real provider. `oksoko try` requires Git, makes no provider CLI or network calls, runs fake providers (`demo-primary`, `demo-backup`, `demo-director`) in a disposable temporary checkout, and discards it on exit. `--apply` only touches that temporary checkout.

```bash
oksoko try
oksoko try --json
oksoko try --apply
```

### 3. First real read-only task

One verified and allowed profile is enough. In a clean Git project you are authorized to register and share with Codex, explicitly approve checking the selected account, then approve the real review. Replace the path and profile with your approved choices.

```bash
cd /path/to/your/project
oksoko init --allow codex
oksoko agents inspect codex --json
oksoko route explain --mode solo --scope read_only --json
oksoko run --mode solo --scope read_only --agent codex "Review the retry logic in src/"
```

For an existing project, review and preserve its allowlist before changing it. To switch directors, preview `oksoko handover --plan`. With approval, transfer to an eligible, project-allowed profile using `oksoko handover --to PROFILE`. Before an authorized project-wide `oksoko resume`, check `oksoko status` and the saved checkpoint. [Queue control](docs/USAGE.md#4-monitoring-handover--queue-control)

### 4. Council review with two eligible members

This example selects two profiles explicitly. By default, a council considers all project-allowed profiles. Check that both accounts are allowed, pass billing and quota checks and support the selected effort. This example launches real reviews and synthesis. Substitute the returned ID in the following queries.

```bash
oksoko council run "Review retry logic" --members codex@default:high,claude@default:high --rounds 2
oksoko council status COUNCIL_ID --json --strict
oksoko council show COUNCIL_ID
oksoko quota history COUNCIL_ID
```

Check participation, coverage and decision status separately. A finished command can leave unresolved findings. `--strict` signals incomplete results to automation. Quota changes can include other activity. See [usage](docs/USAGE.md) and [quota history](docs/QUOTA_AND_FAILOVER.md).

## Access, privacy and charges

Oksoko runs locally and stores task state in SQLite. A provider can receive prompts, project files, reviews and checkpoint context under the access you grant. Keep secrets out of the workspace. Restrict project access and protect local logs. Review isolated write deliveries and their digest before approving application. See [Security](docs/SECURITY.md).

Real work uses provider CLI sessions. Oksoko uses fail-closed eligibility checks and blocks paid API fallback. Check subscription terms, overage settings and any credit policy before confirming usage. Provider limits and charges still apply.

## Built with Oksoko

For v0.7.0, agents worked on separate assignments. A coordinator distributed and integrated the work, people decided scope and approvals, and a separate auditor profile reviewed the combined candidate.

## Documentation

- [Product Vision](docs/PRODUCT_VISION.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Universal Adapter SDK](docs/ADAPTER_SDK.md)
- [Built-in Adapters & Capabilities](docs/ADAPTERS.md)
- [Quota & Failover Semantics](docs/QUOTA_AND_FAILOVER.md)
- [Security & Threat Model](docs/SECURITY.md)
- [Installation & Rollback](docs/INSTALLATION.md)
- [Usage Guide](docs/USAGE.md)
- [AI-Assisted Installation](AI_INSTALL.md)
- [Known Limitations](KNOWN_LIMITATIONS.md)
- [Changelog](CHANGELOG.md)
- [Roadmap](ROADMAP.md#remaining-development-work)
- [Brand & Sources](docs/BRAND.md)
- [Release checklist and validation plan](docs/RELEASE_V1_CHECKLIST.md)
- [Archive](docs/archive/README.md)

## Feedback and contributions

Report a reproducible problem in [GitHub Issues](https://github.com/oksoko-ai/oksoko/issues) or submit a pull request using the [contribution guide](CONTRIBUTING.md). Include the Oksoko version, operating system, and relevant CLI version. Remove credentials, account identifiers, and private project content from shared logs.

## License

Copyright 2026 Oksoko Maintainers. Licensed under the [Elastic License 2.0 (ELv2)](LICENSE) (`Elastic-2.0`); see [NOTICE](NOTICE) for attribution details.

- Free to use, self-host, and modify for personal or internal company use.
- May not be offered to third parties as a hosted or managed service (SaaS).
- Copyright, licensing, and other licensor notices may not be altered, removed, or obscured.
