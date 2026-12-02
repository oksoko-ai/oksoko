# Installation & Rollback

## Requirements & Platform Support

- **Python 3.11+** with zero external runtime dependencies
- `git` (optional; required only for `development` workspaces using Git worktree isolation)
- Managed execution supports Claude Code (`claude`), OpenAI Codex (`codex`), and Google Antigravity (`agy`) with official sign-in and billing admission. Antigravity requires an allowlisted profile, a Git project, and fail-closed native usage and credit checks. Paid API fallback is disabled.

| Platform | Architecture | v0.2 candidate verification | Native Paths / Service Manager |
|---|---|---|---|
| **Linux** (Ubuntu 24.04) | `x86_64` | Automated Linux fixtures exercise the candidate. The final export and advertised Python matrix require verification. | XDG (`~/.config`, `~/.local/share`, `~/.local/state`) / `systemd` |
| **macOS** (Apple Silicon) | `arm64` | Platform implementation exercised by mocks. Native v0.2 verification pending. | `~/Library/Application Support/oksoko`, `~/Library/Logs/oksoko` (or explicit `XDG_*`), `/opt/homebrew/bin` / `launchd` |
| **macOS** (Intel) | `x86_64` | Platform implementation exercised by mocks. Native v0.2 verification pending. | `~/Library/Application Support/oksoko`, `~/Library/Logs/oksoko` (or explicit `XDG_*`), `/usr/local/bin` / `launchd` |

Private v0.1 results do not establish support for the v0.2 publication tree. Live native provider behavior and the public installation and upgrade artifacts are separate verification targets.

For a deterministic bilingual workflow, see the [AI-Assisted Installation guide](../AI_INSTALL.md).

## User-Local Install (No `sudo` Required — Linux & macOS)

```bash
cd /path/to/oksoko
./scripts/install.sh
```

What `install.sh` does (idempotent):
- Creates a lightweight wrapper executable at `~/.local/bin/oksoko` pointing to `src/oksoko` and pinning the absolute Python 3.11+ interpreter.
- Creates OS-appropriate directories via `PlatformAdapter` (XDG on Linux, `~/Library/Application Support/oksoko` & `~/Library/Logs/oksoko` on macOS) with `0700` permissions for directories created by Oksoko. Existing directory permissions are preserved.
- Does **not** modify `~/.claude`, `~/.codex`, `~/.gemini`, systemd/launchd services, Tailscale, or any other project.

Verify installation:
```bash
oksoko --version
oksoko paths
```

## Non-Invasive Native CLI MCP Integration

Inspect the exact configuration snippet without modifying any CLI files:
```bash
oksoko integrate --dry-run
```

## Upgrade and Rollback from v0.1.0

Stop the bot, managed sessions, and local MCP servers before upgrading or restoring state. Use `oksoko paths` to locate the configuration, data, and state roots. Back up those roots, including retained deliverables, and keep the exact v0.1.0 checkout available. Take a consistent SQLite backup of `state.db` with the SQLite backup API, or copy the database and any sidecars together while Oksoko is stopped.

Install v0.2.0 from a separate, reviewed checkout. It upgrades the main database from schema 1 to schema 2. Confirm `oksoko --version` and check that existing projects, tasks, and deliverables are listed.

To roll back, stop v0.2.0 and save its state in a separate backup so that work created after the upgrade remains available for later review. Restore the pre-upgrade backup at the original paths, keeping the original state roots in place because their ownership markers bind to the directory identities. Restore the database as a consistent snapshot. Reinstall from the exact v0.1.0 checkout and verify the version and a registered project's status. v0.1.0 refuses the schema 2 database, so reinstalling the wrapper alone cannot roll back the migration.

## Uninstall

```bash
./scripts/uninstall.sh
```

This removes `~/.local/bin/oksoko`. Your projects, `devam.md` files, and existing AI CLI configurations remain untouched. After stopping sessions, run `oksoko paths` and `./scripts/uninstall.sh --purge-state --dry-run` to review the resolved removal plan. Explicit purge only removes state whose ownership and unused contents can be established. Existing or mixed roots, populated state and retained work survive.
