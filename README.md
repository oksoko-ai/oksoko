<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/brand/oksoko-lockup-dark-bg.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/brand/oksoko-lockup-transparent.svg">
    <img alt="Oksoko" src="docs/brand/oksoko-lockup-transparent.svg" width="220">
  </picture>
</div>

# Oksoko

**English** | [Türkçe](docs/tr/README.md)

Working in Claude Code and want a second opinion from Codex? Oksoko lets you ask another allowed agent to review the same project. When you switch agents, a saved checkpoint gives the next agent the decisions, evidence and remaining work. Check it before resuming. A handover depends on the available context, permissions and quota.

## Install with an assistant

Give these two lines to an assistant that can access the repository and run commands on your machine.

```text
https://github.com/oksoko-ai/oksoko
Install this for me.
```

For guided setup, ask “Read [AI_INSTALL.md](AI_INSTALL.md), inspect my system without making changes, then show me the install location, what persists and what starts automatically.” Approve that local plan once. Keep sign-in personal. Decide separately on extra software, accounts, subscription declarations, charges, MCP settings, project import and the first real task.

## Prerequisites, Official Releases, and Platforms

- **Official releases:** Download a reviewed release archive from [GitHub Releases](https://github.com/oksoko-ai/oksoko/releases). This checkout contains the `v0.7.12` maintenance changes ([Changelog](CHANGELOG.md) · [Roadmap](ROADMAP.md#remaining-development-work) · [Known Limitations](KNOWN_LIMITATIONS.md)).
- **Python 3.11 or newer:** Required for installation and runtime. The core has zero third-party runtime dependencies.
- **Git:** Optional for installation and non-Git chat or research workspaces; required for the offline demo (`oksoko try`), verified source updates, and `development` workspaces that use Git worktree isolation and deliverable restore.
- **Provider CLIs and accounts:** Not needed for the offline simulated demo. Required only for real provider runs (Claude Code, OpenAI Codex, Antigravity `agy`, or optional adapters—see [Built-in Adapters & Capabilities](docs/ADAPTERS.md)).

| Platform | Terminal-free launcher | CLI installer & wrapper | Background Panel service | Guide |
|---|---|---|---|---|
| **Linux** (`x86_64`) | `Install-Oksoko.sh` (file manager; adds **Oksoko** app menu entry) | `./scripts/install.sh` → `~/.local/bin/oksoko` | `systemd` user session (when available) | [Linux install](docs/INSTALLATION.md#double-click-install-on-linux) |
| **macOS** (`arm64` / `x86_64`) | `Install-Oksoko.command` (Finder) | `./scripts/install.sh` → `~/.local/bin/oksoko` | `launchd` LaunchAgent (`io.oksoko.panel`) | [macOS install](docs/INSTALLATION.md#double-click-install-on-macos) |
| **Windows** (`x86_64`) | `Install-Oksoko.cmd` (adds **Oksoko** Start menu shortcut) | `.\scripts\install.ps1` → `%LOCALAPPDATA%\oksoko\bin\oksoko.cmd` | Task Scheduler (`OksokoPanel`) | [Windows install](docs/INSTALLATION.md#user-local-install-on-windows) |

See [Requirements & Platform Support](docs/INSTALLATION.md#requirements--platform-support) and [Known Limitations](KNOWN_LIMITATIONS.md#v078-verification-scope) for current verification coverage across platforms.

## Open the panel without a terminal

1. Extract the reviewed archive to a folder you will keep. Open the launcher in the table. It installs a user command and can register a background service on supported systems.
2. Open the local panel in your browser. Check **Agents & Quota**. With a ready account, choose an authorized project and profile. If an account is missing, check the CLI, sign in yourself and verify the account before starting work.
3. Use the **CLI** below for the handover and council examples. For delegation inside Claude Code, configure the optional [local MCP connection](docs/USAGE.md) and allow scoped delegation. Read-only MCP alone does not dispatch workers.

With a running service, `oksoko web open` opens the panel. Without one, both that command and `oksoko web --open` can stay in the foreground. Supervise the process and check the local response with a timeout. On a headless host use private pairing as described in the [installation guide](docs/INSTALLATION.md).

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

In a clean Git project you may share with both agents, check the accounts and quota before authorizing the last command. Replace the path with your project.

```bash
cd /path/to/your/project
oksoko init --allow codex,claude
oksoko agents
oksoko quota
oksoko run --scope read_only --agent codex "Review the retry logic in src/"
```

To switch directors, preview `oksoko handover --plan`. If Claude is eligible and you want to transfer control, run `oksoko handover --to claude`. Check `oksoko status` and the [checkpoint](docs/USAGE.md#4-monitoring-handover--queue-control) before using `oksoko resume`.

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
