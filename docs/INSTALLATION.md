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

Oksoko v0.8.11 uses SQLite schema 9. See [Known Limitations](../KNOWN_LIMITATIONS.md#platform-and-verification-status-v0811) for current verification status and the [External Director pilot](design/EXTERNAL_DIRECTOR.md#linux-pilot-results) for historical evidence.

For multi-project workflows, an explicit `OKSOKO_WEB_PROJECT_ROOT` must match the operator's existing absolute directory exactly. Keep links out of this path. A client entry cannot authorize a root. Monitoring and managed workers do not accept this pin. When the launcher is outside PATH on Linux, use `"$HOME/.local/bin/oksoko" integrate --audit`.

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

Starting with v0.8.4, a foreground fallback install records explicit
`OKSOKO_HOME` and `XDG_*` state paths in `oksoko.desktop` as
`# OKSOKO-STATE-ENV=` metadata. Reinstalls reuse saved paths from the launcher
or the service when the installer shell omits them. On the default panel port,
`oksoko web open` honors the pinned state environment when the caller shell
supplies no explicit state path overrides. Use an absolute path to replace a
saved override. Pinned `OKSOKO_HOME` takes precedence over XDG for the Oksoko store. To change
`XDG_CONFIG_HOME` for an existing service or `XDG_DATA_HOME` for a pinned
foreground launcher, first uninstall the old registration using its original
XDG settings. If the user manager cannot locate a custom unit, rerun the
installer with the original `XDG_CONFIG_HOME`.

During Setup, you can review additional providers, including whether Oksoko
found the CLI or only the Antigravity desktop app. You can skip the optional
providers and start with the provider you have already verified.

## Client integrations and named profiles

Make three choices separately. Where will the user work? Which detected accounts may run tasks? What access may this client use? Offer existing options automatically, enable only approved ones and keep prior choices through sign-in, Settings and restart. One eligible account suffices. Preserve unrelated entries, blocked profiles and stronger existing connections unless the owner explicitly approves a change.

- **Skill only** (`skill_only`) leaves MCP unchanged. In a fresh session verify the Skill loads and run `oksoko --json setup check` through the local CLI.
- **Monitor projects** (`multi_project_readonly`) allows inspection. **Send tasks and receive results** (`multi_project_workflows`) requires separate approval. Neither grants file writes. Never expose control tools to managed workers.
- Multi-project setup works before registration. Keep a single-project connection if it fits. For each project operation select an authorized registered project explicitly. In a fresh session verify the Skill, live MCP connection and tool list. On multi-project MCP call `oksoko_projects`, then `oksoko_status` with the selected canonical `project_path`. Expect `oksoko_work_submit` and `oksoko_work_status` only for workflows. A configuration audit, remote check or panel probe alone leaves client discovery unverified (`client_session_verified: false`).

Give one next action. Offline users can try the demo. Without a ready account, sign in or verify the selected profile. With an account but no project, offer to register the intended folder. For workflows check that the authorized panel or `oksoko work serve` runner is active. With approved CLI or workflow access, offer one read-only task, “Quote the first heading in README.md.” On approval submit once, check the heading and return the answer here. After interruption recover the same job under the original owner and project. Acknowledge only after showing the result.

In setup, **Run first read-only task** submits in the panel. **Copy first task for the client** only copies a draft. Review and send it once in the selected client. Monitoring alone cannot submit.

In Settings or the CLI, preview the selected profile and access, approve the masked changes, keep the backup ID and preview rollback before confirming it.

**Settings → Integrations** previews changes for default and explicitly registered client profiles.

| Client | Skill directory | MCP configuration |
|---|---|---|
| Claude Code | `~/.claude/skills/oksoko/` | `~/.claude.json` |
| Codex | `~/.codex/skills/oksoko/` (Panel and CLI), `~/.agents/skills/oksoko/` | `~/.codex/config.toml` |
| Antigravity | `~/.gemini/config/skills/oksoko/` | `~/.gemini/config/mcp_config.json` |

Codex 0.179.0 discovered the Skill in the Panel location. For a named client
profile, resolve the native profile's actual configuration and Skill
directories.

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

Reinstalling the LaunchAgent preserves explicit `OKSOKO_HOME` and `XDG_*`
overrides when the installer shell omits them. On the default panel port,
`oksoko web open` also honors the pinned LaunchAgent state when the caller
shell supplies no explicit state path overrides.

In **Agents & Quotas**, choose **Install** on a missing Claude Code or Codex card
to review the Homebrew cask, publisher, and command before confirming. The panel
links to the provider's installation page when Homebrew is unavailable and for
Antigravity CLI. [Claude Code cask](https://formulae.brew.sh/cask/claude-code) ·
[Codex cask](https://formulae.brew.sh/cask/codex) · [Antigravity CLI](https://antigravity.google/download#antigravity-cli)

## User-Local Install (No `sudo` Required — Linux & macOS)

```bash
cd /path/to/oksoko
./scripts/install.sh
```

The base installer can be rerun safely and performs these actions.

- Creates a lightweight wrapper executable at `~/.local/bin/oksoko` pointing to `src/oksoko` and pinning the absolute Python 3.11+ interpreter.
- Creates OS-appropriate directories via `PlatformAdapter` (XDG on Linux, `~/Library/Application Support/oksoko` & `~/Library/Logs/oksoko` on macOS) with `0700` permissions for directories created by Oksoko. Existing directory permissions are preserved.
- Leaves client configuration, login services, Tailscale, and other projects untouched.

Use `./scripts/install.sh --linux-panel` on Linux to add the applications menu
launcher and register the systemd user service when available. Use
`./scripts/install.sh --macos-panel` on macOS to register and start the login
LaunchAgent. The double-click launchers use these flags and open the panel.

Verify the installation.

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
file, never a command line. In the panel, **Agents & Quotas** installs a missing
Claude Code, Codex, or Antigravity CLI from its official WinGet package
(`Anthropic.ClaudeCode`, `OpenAI.Codex`, `Google.AntigravityCLI`) per user after
you confirm the exact command, and **Add account** connects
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

The updater refuses `~`, `~/.local`, `~/.local/bin` and `~/.local/share` when
other accounts can write to them, because they could then replace the `oksoko`
command. The installer on Linux and macOS uses an existing directory as it is.
The installer prints the `chmod` command to run. `oksoko update check` prints
it only if the installation otherwise supports `update apply`. It omits the
command for installations with a Panel or bot service.
With `--json`, `apply_blocker` gives the reason why `update apply` cannot run
here, or `null`.

On Windows, make Git for Windows available on PATH and run through the installed
wrapper:

```powershell
$Oksoko = Join-Path $env:LOCALAPPDATA 'oksoko\bin\oksoko.cmd'
& $Oksoko update check --refresh
& $Oksoko update apply VERSION --confirm
& $Oksoko --version
```

If Task Scheduler starts the Panel or the bot (`Install-Oksoko.cmd`, `-OpenPanel` or
`-InstallServices`), `update apply` refuses, because these tasks would keep running the
old version. Run `scripts\uninstall.ps1 -RemoveServices` from the installed source and
then the installer of the new release. Your data stays.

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

Inspect a project-bound read-only MCP entry before registering it in the
selected native profile. The output labels show the default locations.

```bash
oksoko --project "$PROJECT" --json integrate --dry-run
```

On install or upgrade, audit the Skill and MCP entries for default and
registered profiles. Preview the changes with `--apply` before confirming.

```bash
oksoko integrate --audit
oksoko integrate --apply --profiles codex --mode multi_project_readonly
oksoko integrate --apply --profiles codex --mode multi_project_readonly --confirm
```

Use `--profiles` to select clients and `--mode` to choose `skill_only`,
`multi_project_readonly`, or `multi_project_workflows`. Defaults select all
discovered profiles and enable the owner-bound workflow mode. The default
apply behavior is fail-closed if a selected file is blocked. To proceed
with eligible profiles, preview `oksoko integrate --apply --profiles claude codex --mode multi_project_readonly --skip-blocked`
and confirm with `oksoko integrate --apply --profiles claude codex --mode multi_project_readonly --skip-blocked --confirm`. This
skips all updates for a profile with a blocked Skill or MCP file. A blocked
`owner_key` is never skipped. Keep the backup ID to preview
`oksoko integrate --rollback <id>` and confirm with
`oksoko integrate --rollback <id> --confirm`. Integration rollback restores
client settings and intentionally retains any existing shared external owner
key at its private path so unchanged references remain valid; recognized
active references or a missing/tampered owner key still block rollback.
Reconnect the client and verify discovery after applying changes.

<a name="upgrade-from-v075"></a>
<a name="upgrade-and-rollback-from-v03x"></a>
<a name="upgrade-and-rollback-from-v030"></a>
<a name="upgrade-and-rollback-from-v020"></a>
<a name="upgrade-and-rollback-from-v010"></a>

## Upgrade and rollback (schema migrations)

| Starting release | Main SQLite schema | First writable open in v0.8.11 |
|---|---|---|
| v0.1.0 | schema 1 | Migrates to schema 9 |
| v0.2.0 and v0.3.0 | schema 2 | Migrates to schema 9 |
| v0.3.1 | schema 5 | Migrates to schema 9 |
| v0.7.5 | schema 7 | Migrates to schema 9 |
| v0.7.6 | schema 8 | Migrates to schema 9 |
| v0.7.7–v0.8.11 | schema 9 | Keeps schema 9 |

1. **Back up.** Let active jobs settle and stop the Panel, bot, queue runners,
   and MCP and ACP sessions. Use the old `oksoko paths` to locate the
   configuration, data, and state roots. Keep the exact prior source or
   package. Back up the roots, including panel history, private memory,
   and retained deliveries. Use consistent SQLite backups, such as the
   SQLite backup API or a copy of each stopped database with its sidecars.
2. **Install and verify.** Install from a separate reviewed checkout or
   package and confirm that `oksoko --version` reports `0.8.11`. After the
   first writable open, check database integrity, project and task counts,
   recent history, and retained deliveries. Verify service health after
   restarting and before resuming work.
3. **Roll back.** Stop the newer processes and save their state separately
   for later review. Restore the matching pre-upgrade snapshot to the
   original roots, keeping the root directories and ownership markers in
   place. Reinstall the exact prior release and verify its version, project
   status, and task history. Earlier releases can refuse a newer schema, so
   restoring the wrapper alone cannot undo a migration.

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
