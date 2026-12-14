<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/brand/oksoko-lockup-dark-bg.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/brand/oksoko-lockup-transparent.svg">
    <img alt="Oksoko" src="docs/brand/oksoko-lockup-transparent.svg" width="220">
  </picture>
</div>

# Oksoko

**English** | [Türkçe](docs/tr/README.md)

Oksoko is a self-hosted, provider-independent system for running and coordinating AI agents. Its Python core uses the standard library and stores task state in SQLite.

## Current features

- The local Web Panel supports chat, project work, provider setup, and delivery review. The optional Telegram bot supports project jobs and approvals. The CLI, local MCP server, and local ACP bridge cover additional operator and client workflows. [Usage guide](docs/USAGE.md)
- Managed jobs use allowlists, billing checks, quota reserves, and checkpointed failover where supported. Write workers use isolated Git worktrees. Applying their changes requires approval of the delivery digest. [Quota and failover](docs/QUOTA_AND_FAILOVER.md)
- Claude Code, OpenAI Codex, and Antigravity (`agy`) support managed routing when admitted. Antigravity uses fail-closed usage and credit checks. Other adapters have provider-specific setup and dispatch limits. Managed execution disables paid API fallback. [Adapter matrix](docs/ADAPTERS.md)
- Oksoko supports user-local installation on Linux, macOS, and Windows, with optional background Panel services. [Installation guide](docs/INSTALLATION.md)

The latest release is v0.7.0. See the [changelog](CHANGELOG.md) for release history and the [roadmap](ROADMAP.md#remaining-development-work) for open work.

## Quick Start

Installation requires Python 3.11 or newer. Git is required for verified source updates and development workspaces that use Git worktree isolation. To use the shell wrapper, put `~/.local/bin` on your `PATH` or call it by its full path. Run the installer from the extracted release or source checkout (on Windows PowerShell, run `.\scripts\install.ps1` and invoke `%LOCALAPPDATA%\oksoko\bin\oksoko.cmd` — see [Windows installation](docs/INSTALLATION.md#user-local-install-on-windows)). On Windows without a terminal, extract the release and double-click `Install-Oksoko.cmd`: it installs Oksoko for your user, starts the panel at logon, adds an **Oksoko** Start menu shortcut, and opens the panel, where missing provider CLIs and extra accounts can be added.

On macOS, extract the release to a folder you plan to keep and double-click `Install-Oksoko.command` in Finder. It installs for your user, starts the panel at login, and opens it already signed in. Reopen it with `~/.local/bin/oksoko web open`. The panel can install missing Claude Code and Codex CLIs through Homebrew after you confirm the command. [macOS installation](docs/INSTALLATION.md#double-click-install-on-macos)

On Linux, extract the release to a folder you plan to keep and run `Install-Oksoko.sh` from your file manager. It checks for Python 3.11 or newer, installs for your user, and opens the panel already signed in. Reopen it from the **Oksoko** applications menu entry. The panel starts at login when a systemd user session is available. [Linux installation](docs/INSTALLATION.md#double-click-install-on-linux)

### First five minutes

Try the offline simulated demo before connecting any provider, then run your first real read-only job:

```bash
# [SIMULATED — OFFLINE DEMO] No provider CLI or network calls; requires Git.
# Uses fake providers (demo-primary, demo-backup, demo-director) in a disposable
# temp directory and discards it afterwards. `--apply` only touches that temp checkout.
oksoko try
oksoko try --json
oksoko try --apply

# [REAL PROVIDER] Register your project and run a read-only SOLO review (default scope)
cd /path/to/your/project
oksoko init
oksoko agents
oksoko quota
oksoko run --agent codex "Summarize architecture risks in src/"

# [REAL PROVIDER] Handover, inspect what was saved, and run a configured council
oksoko handover --to claude
oksoko status
oksoko council run "Review retry logic" --members codex@default:highest,claude@sonnet:high --rounds 2
oksoko council status COUNCIL_ID --json   # inspect requested/sent/verified effort and skip/failure codes
oksoko council retry COUNCIL_ID           # retry only failed or skipped reviewers
```

See [Usage Guide](docs/USAGE.md#4-monitoring-handover--queue-control) for what handover saves, what reaches the next director prompt, and what `oksoko_read_memory` returns.

```bash
# Install the user-local CLI wrapper (no sudo required)
./scripts/install.sh

# Verify local installation without provider calls
oksoko --version
oksoko paths

# Run a managed TEAM task with automatic failover support and one or more --delegate options
oksoko run --agent codex --mode team \
  --delegate "claude:Review the authentication module's input validation" \
  "Review the authentication module and summarize risks"

# Resume from checkpoint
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
- [Release checklist and validation plan](docs/RELEASE_V1_CHECKLIST.md)
- [Archive](docs/archive/README.md)

## Feedback and contributions

Report a reproducible problem in [GitHub Issues](https://github.com/oksoko-ai/oksoko/issues) or submit a pull request using the [contribution guide](CONTRIBUTING.md). Include the Oksoko version, operating system, and relevant CLI version. Remove credentials, account identifiers, and private project content from shared logs.

## License

Copyright 2026 Oksoko Maintainers. Licensed under the [Elastic License 2.0 (ELv2)](LICENSE) (`Elastic-2.0`); see [NOTICE](NOTICE) for attribution details.

- Free to use, self-host, and modify for personal or internal company use.
- May not be offered to third parties as a hosted or managed service (SaaS).
- Copyright, licensing, and other licensor notices may not be altered, removed, or obscured.
