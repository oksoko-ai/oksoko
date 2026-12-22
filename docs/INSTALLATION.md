# Installation & Rollback

## Requirements & Platform Support

- **Python 3.11+** with zero external runtime dependencies
- `git` (optional for installation, required for verified source updates and `development` workspaces using Git worktree isolation)
- Managed execution supports Claude Code (`claude`), OpenAI Codex (`codex`), and Google Antigravity (`agy`) with official sign-in and billing admission. Antigravity requires an allowlisted profile, a Git project, and fail-closed native usage and credit checks. Paid API fallback is disabled.

| Platform | Architecture | Verification evidence and open checks | Native Paths / Service Manager |
|---|---|---|---|
| **Linux** (Ubuntu 24.04) | `x86_64` | Offline source, wrapper, and packaging checks. The prior External Director pilot exercised six routes on a Linux test host. | XDG (`~/.config`, `~/.local/share`, `~/.local/state`) / `systemd` |
| **macOS** (Apple Silicon) | `arm64` | Historical native preflight evidence is available. Native verification for the current release is pending. | `~/Library/Application Support/oksoko`, `~/Library/Logs/oksoko` (or explicit `XDG_*`), `/opt/homebrew/bin` / `launchd` |
| **macOS** (Intel) | `x86_64` | Platform behavior is covered by mock fixtures. Native verification is pending. | `~/Library/Application Support/oksoko`, `~/Library/Logs/oksoko` (or explicit `XDG_*`), `/usr/local/bin` / `launchd` |
| **Windows** | `x86_64` | Native Windows CI covers the user-local installer/uninstaller (including `-InstallDir` and Task Scheduler services), wrapper, setup, state ownership/ACLs, managed process supervision, crash recovery, WAL sidecars, Panel/Work/Memory/Telegram runtime, and Git delivery. The physical Windows walkthrough is deferred. | `%APPDATA%\oksoko\config` and `%LOCALAPPDATA%\oksoko` for data and state, or `OKSOKO_HOME` / Task Scheduler |

The [External Director pilot](design/EXTERNAL_DIRECTOR.md#linux-pilot-results) records historical evidence. [Known Limitations](../KNOWN_LIMITATIONS.md#v0710-verification-scope) describes the verification scope for v0.7.10. The v0.8.0 and v0.8.1 updates use SQLite schema 9. After upgrading, run `oksoko integrate --audit` to review Skill and MCP compatibility across registered client profiles and apply reversible updates with `oksoko integrate --apply --confirm`. Their verification scope is tracked in [Known Limitations](../KNOWN_LIMITATIONS.md#v0712-verification-scope). Consolidated independent validation is planned after feature development and stabilization.

For a deterministic bilingual workflow, see the [AI-Assisted Installation guide](../AI_INSTALL.md).

## Starting the panel without blocking installation

Before launching, check the configured port and existing service. The default is `127.0.0.1:8765`. Stop if another application owns the address. Use an independently supervised process for any server command. Poll `GET /` on loopback for HTTP 200 and the Oksoko page with a finite deadline (for example 45 seconds). Report a timeout or early exit. Keep the PID and private output for the user. Never start a second copy on timeout.

- **Installed service.** Reuse the existing service and port. On a desktop, `oksoko web open` can start the registered service. If unavailable, it can fall back to a foreground server.
- **Desktop without a service.** `oksoko web --open` starts a foreground server. Launch it as a separate job and explain how to stop that job. The basic POSIX wrapper installer does not enable login startup.
- **Headless host.** Use `oksoko web pair` for an existing panel or supervise `oksoko web --pair` for a new one. Use an approved private connection to loopback. Share only the short-lived pairing code privately with the owner. Never expose the port or access key.

After reinstalling, verify one service registration and one responding listener. Do not create a second service to recover a stalled launch.

## Double-click install on Linux

Extract a reviewed release or checkout to a folder you plan to keep. In your
file manager, double-click `Install-Oksoko.sh` and choose **Run** or **Run in
Terminal** if prompted. If the file opens in an editor, enable execution in
its file properties and use your file manager's run option.

The installer looks for Python 3.11 or newer on PATH and in
`~/.local/bin`. If Python is missing or too old, install a compatible
version through your distribution's software center and try again. On a
restricted machine, use an approved Python in your own home directory and
make its executable available in `~/.local/bin` or on PATH. You can also ask
your administrator for an approved interpreter. The Oksoko installer leaves
system packages alone.

Oksoko installs for your user and opens the panel in your browser already
signed in. Use **Oksoko** in the applications menu to reopen it. When
`systemctl --user` is available, the installer enables the Oksoko panel for
your login session and restarts it after a failure. The panel listens on
`127.0.0.1:8765`. When the user service is unavailable, the launcher serves the
panel locally. Keep the installer window open if it is serving that panel.

Reinstalling the Linux Panel reuses its saved `OKSOKO_HOME` and XDG path
overrides when those variables are absent from the installer shell. Use an
absolute path to replace a saved override. When `OKSOKO_HOME` is pinned, it
takes precedence over XDG for the Oksoko store. To change `XDG_CONFIG_HOME` for an
existing service, first uninstall the old registration using its original
XDG settings. For a custom unit the user manager cannot locate, rerun
with the original `XDG_CONFIG_HOME`. When the menu falls back to serving the
Panel in the foreground, it uses the launch environment. To serve a custom
store without the service, launch `oksoko web --open` with the intended state
variables.

During Setup, you can review additional providers, including whether Oksoko
found the CLI or only the Antigravity desktop app. You can skip the optional
providers and start with the provider you have already verified.

## Client integrations and named profiles

**Settings → Integrations** previews changes in the Panel user's default
client locations.

| Client | Skill directory | MCP configuration |
|---|---|---|
| Claude Code | `~/.claude/skills/oksoko/` | `~/.claude.json` |
| Codex | `~/.codex/skills/oksoko/` | `~/.codex/config.toml` |
| Antigravity | `~/.gemini/config/skills/oksoko/` | `~/.gemini/config/mcp_config.json` |

Codex 0.179.0 discovered the Skill in the Panel location. For a named client
profile, resolve the native profile's actual configuration and Skill
directories. Run `oksoko --project "$PROJECT" --json integrate --dry-run`
with the intended Oksoko state, then review the generated read-only MCP entry
and register it in the selected profile after approval. The CLI emits the
snippet for you to apply, and its output labels show default locations.

## Double-click install on macOS

Extract a reviewed release or checkout to a folder you plan to keep. In Finder,
double-click `Install-Oksoko.command` on either Apple Silicon or Intel. If the
archive lost its executable bit, run `chmod +x Install-Oksoko.command` from that
folder and double-click again.

The installer looks for Python 3.11 or newer on PATH, in the standard Homebrew
locations, and in the Python.org framework. If it needs Python and Homebrew is
available, it asks before running `brew install python@3.12`. If you still need
Python, download it and rerun the installer. [Python for macOS](https://www.python.org/downloads/macos/)

The launcher installs `~/.local/bin/oksoko` and registers
`~/Library/LaunchAgents/io.oksoko.panel.plist` for your login session without
administrator privileges. The service keeps the panel running on
`127.0.0.1:8765`, and the installer opens it in your browser already signed in.
Use `~/.local/bin/oksoko web open` to reopen it. The command starts the LaunchAgent
if needed and can serve a foreground panel when the service is unavailable.

In **Agents & Quota**, choose **Install** on a missing Claude Code or Codex card
to review the Homebrew cask, publisher, and command before confirming. The panel
links to the provider's installation page when Homebrew is unavailable and for
Antigravity CLI. [Claude Code cask](https://formulae.brew.sh/cask/claude-code) ·
[Codex cask](https://formulae.brew.sh/cask/codex) · [Antigravity CLI](https://antigravity.google/download#antigravity-cli)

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

## User-local install on Windows

### Without a terminal

Download a reviewed release or checkout as a ZIP, extract it to a folder that will
stay in place, and double-click `Install-Oksoko.cmd`. It runs
`scripts\install.ps1 -InstallPython -OpenPanel` for your Windows user only:

- installs Python 3.11+ for your user through WinGet only when none is found;
- installs the `oksoko.cmd` wrapper;
- registers only the `OksokoPanel` task, so the panel starts at each logon;
- adds an **Oksoko** Start menu shortcut that runs `oksoko web open`;
- opens the panel in your browser, already signed in.

`oksoko web open` opens the running panel signed in. When no panel answers, it
starts the `OksokoPanel` task, or serves a panel in the foreground when the task
is not installed. The access key reaches the browser through a private launcher
file, never a command line. In the panel, **Ajanlar & Kota** installs a missing
Claude Code, Codex, or Antigravity CLI from its official WinGet package
(`Anthropic.ClaudeCode`, `OpenAI.Codex`, `Google.AntigravityCLI`) per user after
you confirm the exact command, and **Hesap ekle** (Add account) connects
additional accounts. `uninstall.ps1` removes the shortcut it created.

### From PowerShell

From the root of a reviewed checkout or extracted release, run in PowerShell:

```powershell
.\scripts\install.ps1
$Oksoko = Join-Path $env:LOCALAPPDATA 'oksoko\bin\oksoko.cmd'
& $Oksoko --version
& $Oksoko paths
```

The wrapper pins the absolute Python executable and the release's `src`
directory. Keep the source there, and rerun the installer if Python or the
checkout moves. Use the absolute wrapper path in scripts. Optional flags:
`-InstallDir <dir>` installs the wrapper under a custom user directory (supported
by `install.ps1`, `uninstall.ps1`, and the updater), `-InstallServices` /
`-RemoveServices` manage user-scoped Windows Task Scheduler background services,
and `scripts\windows-python.ps1 -InstallPython` can assist with user-scoped
Python 3.11+ setup when approved. The installer leaves your PATH and system
Python unchanged. If it cannot find Python 3.11 or newer, install a compatible
Python for your Windows user, keep your existing Python, and reopen PowerShell
before retrying. [Official Python downloads for Windows](https://www.python.org/downloads/windows/)

## Update prompts and local source upgrades

Before a job is dispatched, the Panel and the initiating Claude Code, Codex, or
Antigravity client can show an available stable release. Continuing submits
the original job. Choosing an update leaves it undispatched while the owner
uses the supported installation method. The Panel checks in the background,
and an interactive terminal checks when its cache is empty. Automated callers
can continue when release information is absent.

For an owned Linux or macOS source wrapper:

```bash
oksoko update check --refresh
oksoko update apply VERSION --confirm
oksoko --version
```

Replace `VERSION` with the selected stable version. The update stages the
official Git tag at its verified commit in separate local storage. It checks
the package version and atomically switches the wrapper, retaining the previous
source and a copy of the previous wrapper. The command prints the backup
location. When rolling back, restore the saved wrapper atomically and use the
matching state backup if the newer release migrated the database.

On Windows, make Git for Windows available on PATH and run through the installed
wrapper:

```powershell
$Oksoko = Join-Path $env:LOCALAPPDATA 'oksoko\bin\oksoko.cmd'
& $Oksoko update check --refresh
& $Oksoko update apply VERSION --confirm
& $Oksoko --version
```

Update apply keeps the verified source and `previous-wrapper.cmd` under
`%LOCALAPPDATA%\oksoko\updates`. To restore a saved wrapper, stop Oksoko
sessions, keep the previous source available, and use the backup path printed
by update apply. Copy the backup beside the active wrapper and replace the
active wrapper in one operation:

```powershell
$Backup = 'C:\path\from\update-output\previous-wrapper.cmd'
$Staged = Join-Path (Split-Path $Oksoko) ([IO.Path]::GetRandomFileName())
[IO.File]::Copy($Backup, $Staged)
[IO.File]::Replace($Staged, $Oksoko, [NullString]::Value)
& $Oksoko --version
```

Use the owning package manager for package installations. Use the operator's
service deployment procedure for processes bound to a specific release directory.
Let active jobs settle, take a consistent state backup, and verify the service
after restarting it. For native MCP or ACP sessions, reconnect and confirm the
running version before sending the original request with the same request ID.

### First update from an older CLI

Use the helper from a reviewed official release checkout when the installed
`oksoko` predates the built-in updater. Keep the installed executable on PATH:

```bash
python3 -I -B /path/to/reviewed-release/scripts/update_from_legacy.py check
python3 -I -B /path/to/reviewed-release/scripts/update_from_legacy.py apply VERSION --confirm
```

The check compares the installed CLI, rather than the helper checkout, with the
official stable release. Apply is available for the owned user-local source
wrapper. The initiating client should ask for approval in the existing chat
before using apply and reconnect before handing over the pending job.

## Non-Invasive Native CLI MCP Integration

Inspect the exact configuration snippet without modifying any CLI files:
```bash
oksoko integrate --dry-run
```

## Upgrade from v0.7.5

Stop services and let active tasks finish. Back up the roots listed by `oksoko paths`,
including consistent SQLite backups of state and memory. Keep the previous release.
The first writable open migrates schema 7 to schema 9 for campaign records.
Check database integrity, project and task counts, and service health before resuming work.
To roll back, stop services, preserve the upgraded state separately, restore the
matching schema 7 backup and reinstall v0.7.5. Older builds reject schema 9.

## Upgrade and rollback from v0.3.x

1. Stop panel, bot, queue, MCP and ACP processes and let managed jobs settle.
   Use `oksoko paths` to locate the configuration, data, and state roots.
   Make a consistent backup of the main SQLite database and keep the panel
   history, private memory, and retained deliveries with the backup. Keep the
   exact prior source or package available.
2. Install v0.7.8 from a separate, reviewed checkout or package. Confirm
   `oksoko --version` reports `0.7.8`. The first writable state open migrates
   the main database from schema 2 (v0.3.0), schema 5 (v0.3.1), schema 7 (v0.7.5), or schema 8 (v0.7.6) to schema 9.
   Verify the registered projects, recent tasks, and retained deliveries before
   restarting services.
3. For rollback, stop v0.7.8 and retain a separate copy of its state. Restore
   the pre-upgrade snapshot to the original state roots, preserving the root
   directories and their ownership markers. Reinstall the exact v0.3.x version
   and verify its version, project status, and task history. The older version
   needs the matching pre-upgrade state because it refuses schema 9.

## Upgrade and rollback from v0.3.0

Stop Oksoko services, queue runners, and MCP processes. Use `oksoko paths` to locate the configuration, data, and state roots. Back up those roots, the panel history, and retained deliveries. Use a consistent SQLite backup for the main database and keep the exact v0.3.0 installation available.

Install v0.3.1 from a separate checkout. It migrates the main database from schema 2 to schema 5. Confirm the version and inspect your projects and recent tasks before resuming work. The local migration rehearsal preserved a registered project and two completed synthetic tasks across the upgrade and rollback.

To roll back, stop v0.3.1, retain its state separately, and restore the v0.3.0 backup in the original state roots. Reinstall v0.3.0 and check the project and task records. v0.3.0 detects schema 5 and refuses to open it, so the backup restore is part of the rollback.

## Upgrade and rollback from v0.2.0

Stop the running Oksoko services. Back up the existing configuration, data, and state roots, including retained deliverables. Use a consistent SQLite backup for the main database. Keep the exact v0.2.0 installation available.

Install v0.3.0 from a separate checkout or wheel and check `oksoko --version`. Confirm that your projects, recent tasks, and retained deliverables are still available. The main database uses schema 2 in both versions. The v0.3 panel stores its conversation and job history separately.

To roll back, stop v0.3.0 and save its state separately before restoring the pre-upgrade backup to the original paths. Reinstall v0.2.0 and confirm the restored project state. Restoring the earlier backup also restores the earlier view of the data.

## Upgrade and Rollback from v0.1.0

Stop the bot, managed sessions, and local MCP servers before upgrading or restoring state. Use `oksoko paths` to locate the configuration, data, and state roots. Back up those roots, including retained deliverables, and keep the exact v0.1.0 checkout available. Take a consistent SQLite backup of `state.db` with the SQLite backup API, or copy the database and any sidecars together while Oksoko is stopped.

Install v0.2.0 from a separate, reviewed checkout. It upgrades the main database from schema 1 to schema 2. Confirm `oksoko --version` and check that existing projects, tasks, and deliverables are listed.

To roll back, stop v0.2.0 and save its state in a separate backup so that work created after the upgrade remains available for later review. Restore the pre-upgrade backup at the original paths, keeping the original state roots in place because their ownership markers bind to the directory identities. Restore the database as a consistent snapshot. Reinstall from the exact v0.1.0 checkout and verify the version and a registered project's status. v0.1.0 refuses the schema 2 database, so reinstalling the wrapper alone cannot roll back the migration.

## Uninstall

```bash
./scripts/uninstall.sh
```

This removes `~/.local/bin/oksoko`. On Linux it removes the installed applications menu launcher and stops, disables, and removes the installed user panel service. On macOS it unloads and removes the Oksoko panel LaunchAgent if present. Your projects, `devam.md` files, and existing AI CLI configurations remain untouched. After stopping sessions, run `oksoko paths` and `./scripts/uninstall.sh --purge-state --dry-run` to review the resolved removal plan. Explicit purge only removes state whose ownership and unused contents can be established. Existing or mixed roots, populated state and retained work survive.

On Windows, run `.\scripts\uninstall.ps1` from a reviewed checkout to remove the
user-local wrapper. To review and then remove verified unused state, stop
sessions and run:

```powershell
.\scripts\uninstall.ps1 -PurgeState -DryRun
.\scripts\uninstall.ps1 -PurgeState
```

The dry run leaves the wrapper in place. Update sources and rollback copies are
retained separately from runtime state.
