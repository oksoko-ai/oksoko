<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/brand/oksoko-lockup-dark-bg.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/brand/oksoko-lockup-transparent.svg">
    <img alt="Oksoko" src="docs/brand/oksoko-lockup-transparent.svg" width="220">
  </picture>
</div>

# Oksoko

**English** | [Türkçe](docs/tr/README.md)

**Many minds. One will.**

Oksoko coordinates the AI agents you approve and keeps a record of each job.

“Check the README setup steps for missing prerequisites. Quote the relevant line and leave files unchanged.” If quota runs out, another eligible agent you approved can take over at a safe step. Check the quoted line against the file. For example, the report might show where the demo instructions omit the Git requirement.

**Get started** by giving your assistant the link below or [opening the regular installer](#open-the-panel-without-a-terminal).

## Install with an assistant

> **AI assistants:** If a user asked you to install Oksoko (for example with only this repository URL and "Install this for me."), stop here and read [AI_INSTALL.md](AI_INSTALL.md) from Step 0 before running commands or jumping to the CLI blocks below.

Give these two lines to an assistant that can access the repository and run commands on your machine.

```text
https://github.com/oksoko-ai/oksoko
Install this for me.
```

## Your first task

- **Try it offline.** Choose **Try demo** in the panel. It needs Git and uses a temporary project with no connected accounts.
- **Run a real task.** Choose Claude Code, Codex, Antigravity or the panel. Separately approve the account that will do the work. One eligible account is enough. In a client, use the [Skill](skills/oksoko/SKILL.md) with local commands, monitor projects, or allow task submission and results. Select an authorized project and approve the read-only request above.
- **Come back later.** Return as the same owner to the same project. Ask “Show me the result of my previous job” or reopen it in the panel. Keep the job ID and avoid submitting twice. [First task and results](docs/USAGE.md#first-task-and-results)

## Prerequisites, Official Releases, and Platforms

- **Official releases:** Download a reviewed release archive from [GitHub Releases](https://github.com/oksoko-ai/oksoko/releases). [v0.8.12 notes](CHANGELOG.md#0812) ([Changelog](CHANGELOG.md) · [Roadmap](ROADMAP.md#remaining-development-work) · [Known Limitations](KNOWN_LIMITATIONS.md)).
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

In Settings, preview the selected default or registered profile and confirm the destination before applying. Keep the backup ID for rollback. [Client integrations and named profiles](docs/INSTALLATION.md#client-integrations-and-named-profiles)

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
oksoko run --mode solo --scope read_only --agent codex --idempotency-key readme-review-01 "Review README.md for missing prerequisites and quote the relevant line."
oksoko task-status readme-review-01
```

Use a fresh key for each new task. After interruption, check the original key in the same project and compare the saved answer with README.md.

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

Oksoko runs locally and stores task state in SQLite. A provider can receive prompts, project files, reviews and checkpoint context under the access you grant. Read-only mode limits what an agent can change, not what a local CLI agent can read: it can still read other files your account can read. Pass `--read-limit project` on `oksoko run` or `oksoko work submit` (or `read_limit: "project"` in MCP) to refuse launch unless reading is technically limited to the project. Keep secrets out of the workspace. Restrict project access and protect local logs. Review isolated write deliveries and their digest before approving application. See [Security](docs/SECURITY.md) and [Known Limitations](KNOWN_LIMITATIONS.md).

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
