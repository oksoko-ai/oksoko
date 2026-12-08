# Oksoko Usage Guide

## 1. Diagnostics & Discovery

Run `oksoko setup check` to report the platform, Python version, and local
provider executables without contacting providers or creating state.

```bash
oksoko doctor      # Verify Python, Git, XDG store, CLI versions & auth status
oksoko agents      # Show registered adapters, capabilities, and availability
oksoko quota       # Show normalized quota snapshots, reserves, and freshness
oksoko setup verify PROFILE --request-id CHECK_ID  # Refresh one profile's sign-in and billing evidence
```

### Local conversation and projects

On a desktop with a browser, run `oksoko web --open`. On a headless machine, run `oksoko web`, use the loopback address with your local browser or a trusted port forward, and enter the access key from the private file shown by the command. Use `--port` to choose another port.

The Turkish home screen opens a new conversation. Write a question, continue with a follow-up, or reopen a conversation from the sidebar. No project registration is required. Oksoko routes chat-only requests using the local configuration and the existing provider admission checks. Configure the provider using its supported native sign-in. In **Ayarlar**, check which providers are configured and refresh the status if setup changes. Login and billing are checked before inference. Antigravity is eligible for project-free work through a private temporary Git workspace. Ordinary chat uses providers that can run without a Git checkout.

The authenticated loopback API supports workspace-scoped conversation history.
Use the registered `id` from `GET /api/projects` as `workspace_id`. To create a
scoped chat, send `{"workspace_id":"<id>"}` to `POST /api/chats`. For
`GET /api/chats` and `GET /api/chats/<chat-id>`, pass `?workspace_id=<id>`
(URL-encoded). Scoped responses include `workspace_id`. A chat ID outside the
selected scope returns `404`, just like an unknown chat ID. The empty creation
body `{}` and reads without a selector use project-free history, including
existing conversations migrated in place.

The workspace ID labels history only and confers no access to project files.
Scoped chats currently support creation, listing, and retrieval. Message and
workflow submissions for these chats are rejected, including requests that omit
the workspace selector.

Conversation history is stored under the private data directory. A bounded number of recent turns and the most recent completed report can supply context for a follow-up.

### Work with an optional server folder

Choose **İş ver** from a conversation or **Yeni iş** from **İşler**. Describe the outcome in your own words. **Analiz ekibi** plans two bounded subtasks, runs them through managed `TEAM`, and synthesizes the report. Follow the stages in the conversation or **İşler**. These workflows use the chat-only scope, the existing quota and billing gates, and isolated internal workspaces. They do not write to user projects. An attached UTF-8 text file (up to 20 KB) is available to participating agents. Attaching a PNG, JPEG, or WebP image (up to 2 MB) requires an eligible image-capable provider. That provider's visual observations supply context for the remaining stages.

Every work mode can optionally use a folder selected in **Proje veya klasör**. The panel browses the server's `~/projects` directory by default. Set `OKSOKO_WEB_PROJECT_ROOT` to an absolute directory to choose a different browsing root. Oksoko prepares one private copy of eligible text and source files for the job and makes the same context available to its stages. A registered project supplies the provider allowlist and quota reserves for its folder and descendants. The copy excludes hidden paths, links, common dependency and export directories, provider instruction files, and detected secrets. Choose a smaller folder if the context exceeds the copy limits. Leaving the selector empty works for everyday questions and analyses.

For a new job that directly asks agents to inspect named local files, select their folder or attach the source text. Folder work allows up to five minutes per attempt, within the configured task timeout. A Tournament can finish with feedback and no winner when neither answer meets both scope and grounding.

- **Oksoko seçsin** picks a direct summary for simple summarization requests and a team analysis for other requests.
- **Council** uses two distinct agent families and quota pools to gather different perspectives. **Court** uses separate author, critic, and judge agents. **Tournament** uses two distinct candidates and a separate judge, and compares the candidates against the same criteria. Court and Tournament require three eligible agents. Multiple profiles of the same agent do not count as separate agents.
- **Shadow Agent** reviews available context for risks when invoked. **Autopilot** schedules one read-only workflow for an explicitly approved time, up to 30 days ahead. It runs the approved input using the configured quota and billing policy. If the panel is closed at the scheduled time, it runs when the panel next opens. Scheduled, queued, and completed jobs are retained across restarts. A worker interrupted by a restart is shown as interrupted. A quota-paused job can be resumed without rerunning its completed stages.

The job details show launched agents, elapsed time, reported tokens when available, and comparable account quota changes observed around a stage. Account quota changes can include concurrent use. Selection uses available quota and permissions as eligibility conditions. With at least three comparable verified jobs for each competing eligible profile in the last 60 days, Oksoko compares the verified outcomes within the same task category and role. Report reviews use an agent outside the producing roles when available. You can also mark an eligible report as suitable or incomplete. With insufficient comparable evidence, Oksoko uses existing quota routing.

To share a completed result in Telegram, configure the bot in the same Oksoko installation, preview the exact text and destination, then confirm. Sharing is limited to the configured bot owner. An ambiguous delivery is retained for review and is never sent again automatically.

Choose **Projeler** in settings to open the project panel. Select a registered project to view active and recent tasks, inspect results, and see the latest saved provider quota, with stale and unknown readings labeled. Choose Automatic or an allowed starting provider for a new job. To try the optional offline pilot, [enable it for the project](ADAPTER_SDK.md#7-offline-process-pilot) and select `offline-process` explicitly. The panel dispatches one read-only SOLO job at a time with a two-minute timeout per provider attempt. Choose **Değişiklik yapsın** (Make changes) for a write job. It runs as a TEAM with one worker in an isolated Git worktree and a read-only coordinator that summarizes the result, with a 30-minute limit. Write jobs wait in their own lane, so they never hold up read-only jobs. The project files stay unchanged until you apply the change. **Bekleyen değişiklikler** (Pending changes) lists verified deliverables from Panel, Telegram, and CLI write jobs with their files. **Projeye uygula** (Apply to project) asks for confirmation and applies the deliverable with its manifest digest, and the checkout must have no conflicting local changes. Each lane holds up to eight submissions in memory. Once admitted, tasks appear in normal Oksoko state. Ctrl+C discards waiting submissions and lets the active jobs finish.

### Optional Claude subscription quota

This integration is available on Linux and macOS only. On Windows, `oksoko doctor` prints no snippet and Claude quota stays unknown: managed Claude refuses any `statusLine` in Claude settings there, so adding one takes Claude offline instead of reporting its quota.

Run `oksoko doctor` and copy the `statusLine` snippet for your Claude auth profile (`default` for the built-in profile). Add the entry to your Claude user settings (`~/.claude/settings.json` by default), or save the snippet as a standalone JSON file and start Claude with `claude --settings /path/to/statusline.json`. Use the matching Claude profile and the same Oksoko state environment (including `OKSOKO_HOME`, if set) for Claude and `oksoko quota`.

The snippet uses the resolved absolute path of the installed `oksoko` wrapper when it is on `PATH`. If the snippet starts with bare `oksoko`, replace it with the absolute wrapper path before adding it to your user settings. Managed discovery and runs accept the exact command with an optional trailing `--passthrough` and optional integer `padding` from 0 to 99. The wrapper must be owned by your user, with group and other write permissions disabled. To pipe the original input to another status-line script, add `--passthrough` and configure the pipeline in the standalone settings file used only by the interactive session.

After the first response on a supported Claude subscription, `oksoko quota` can report the active 5-hour and 7-day windows. The snapshot expires after 300 seconds by default. Set `OKSOKO_CLAUDE_STATUSLINE_TTL_SECONDS` to an integer from 60 to 1800 in the environment running Oksoko to change the TTL.

Oksoko stores the snapshot at `<state_dir>/telemetry/claude/<profile>.json`. To stop collection, remove the user settings entry or start Claude without the interactive settings override, depending on where you enabled it. Remove the snapshot file to clear the local telemetry.

When the web panel and Telegram bot have separate Oksoko state directories and both use the same default Claude login, set `OKSOKO_CLAUDE_DEFAULT_STATUSLINE_STATE_DIR` in the web panel service to the absolute Oksoko state directory that receives the status-line snapshots. The panel can read the latest usable default-profile measurement from that directory. It labels expired measurements with unreset windows as stale and only uses fresh measurements for routing. Named or overridden Claude profiles keep their own readings.

## 2. Project Registration & Configuration
```bash
cd /path/to/your/project
oksoko init --allow claude,codex --auto-resume off

# Register a non-Git general chat or research workspace
oksoko init --workspace-type general_chat --allow claude,codex

# Configure Quota Reserve (e.g., reserve 20% of Claude for critical tasks)
oksoko config --reserve claude=20 --reserve codex=10

# Enable persistent project-level auto-resume (preserved across subsequent `oksoko init`)
oksoko config --auto-resume on
```

### Separate agent profiles

The built-in `codex` profile uses `.codex` under your platform's normal user home directory. An inherited `CODEX_HOME` from an interactive Codex session has no effect on that profile. Register a named profile to use a different root. Oksoko uses that registered root for quota probes, login and billing checks, and managed runs.

Oksoko refuses to launch an agent whose own settings contain a command-bearing or billing override. Examples are Codex `notify`, `hooks`, `profiles` or `shell_environment_policy` in `~/.codex/config.toml`, or Claude `hooks`, `env` or `apiKeyHelper` in its user settings. The refusal is intentional and stays in place. Keep your interactive settings and give Oksoko a separate configuration root with its own official login:

```bash
# Codex: a separate CODEX_HOME
mkdir -m 700 ~/.codex-oksoko
CODEX_HOME=~/.codex-oksoko codex login          # or: codex login --device-auth
oksoko agents profile-add codex-oksoko --provider codex --config-root ~/.codex-oksoko --label "Oksoko" --confirm
oksoko config --allow claude,codex-oksoko

# Claude Code: a separate CLAUDE_CONFIG_DIR
mkdir -m 700 ~/.claude-oksoko
CLAUDE_CONFIG_DIR=~/.claude-oksoko claude       # sign in with /login, then exit
oksoko agents profile-add claude-oksoko --provider claude --config-root ~/.claude-oksoko --confirm
```

Copy only settings you want Oksoko to use into the new root; leave out the command-bearing keys. `oksoko agents profile-list` shows each profile's root status, and `oksoko agents inspect <name>` its sign-in and billing evidence. The CLI and Panel refusals point here. Antigravity profiles use `HOME` as their root; see the Antigravity section.

Run `oksoko --project /path/to/your/project quota` to refresh quota for the project's allowed profiles and see each reading under its registered name. Outside a registered project, `oksoko quota` checks all enabled profiles. For example, allow `codex` and `codex-oksoko` on the project to compare their observations. Profiles that report the same account can share a routing pool, even when their roots or percentages differ.

Use `oksoko config --route-named-accounts on` to let `MAX_QUOTA` consider named auth profiles such as `codex-2` when automatically selecting the initial director or an unpinned worker for a new task. Add the profile to the project's allowlist first. The setting is global and defaults to `off`.

Use `oksoko config --cross-account-failover on` to prefer another account of the same agent when a managed launch is denied for quota or a running attempt exhausts its quota. For example, an eligible `codex-2` takes priority over Claude after `codex` runs out. Both accounts must be allowed by the project. The same preference applies when Oksoko prepares a quota handover or selects an account to resume a quota-paused task.

Oksoko applies `MAX_QUOTA` within the preferred accounts using the tightest known 5-hour or 7-day window and the configured reserves. An account sharing the denied quota pool cannot take over for that denial. If no account of the same agent is eligible, Oksoko considers the other agents. Automatic failover during a run requires project-level `--auto-failover on`. A launched task with possible side effects still requires manual review. `oksoko status` shows the most recent account switch, and the event journal records each switch with the source and target profile IDs.

The global setting defaults to `off`. With it disabled, automatic failover, proactive handover, retry, and resume exclude named profiles and cannot switch a task from a named profile to that provider's default account. Use `oksoko resume --agent <profile>` to explicitly select an eligible director profile for queued work.

### Private memory, artifacts and extensions

- Use `oksoko memory list <layer>` or `oksoko memory view <layer> [entry-id]`
  to inspect `personal`, `workspace`, `conversation`, or `operational` memory.
  Use `memory set` for explicit personal and workspace entries, with
  `--expected-version` when editing, `memory export` for redacted JSON, or
  `memory delete --help` for confirmed deletion. Select a registered workspace
  with the global `--project` flag.
- Use `oksoko --project PATH memory search QUERY --json` to find all query
  words in workspace entries, published checkpoints, workspace chats, and
  operational state. Development workspaces also include their project notes.
  Each result has a source reference, a redacted snippet, and an advisory rank.
- Use `oksoko --project PATH memory conflicts` to list potential conflicts
  between saved workspace entries. Inspect the referenced entries with
  `memory view workspace ENTRY_ID`, then run `memory resolve CONFLICT_ID --action ACTION`
  in the same scope. `keep_left` and `keep_right` remove the other entry if both
  versions still match. `keep_both` resolves the conflict and `dismiss` dismisses
  it, with both entries preserved. Use `memory conflicts --status all --json`
  to see pending items and recorded reviews.
- Use `oksoko artifacts list` to inspect the project's registered files.
  `oksoko artifacts add PATH` validates and registers a local file.
  `oksoko artifacts remove ID` removes its registry entry.
- Use `oksoko connectors list` to inspect project connector registrations and
  availability. Connector calls require the applicable approval and project scope.
- Use `oksoko adapters register NAME --executable /absolute/path --confirm` to
  register a local subprocess adapter and pin its executable digest. Use
  `oksoko adapters unregister NAME --confirm` to remove the registration.
  See the [adapter SDK](ADAPTER_SDK.md) for adapter permissions and compatibility.

## 3. Managed Execution (`oksoko run`)
Managed sessions guarantee process supervision, checkpointing, and automatic failover:
```bash
# Default mode (SOLO for simple tasks, TEAM for multi-step/delegation, CHAT for read-only Q&A)
oksoko run --agent codex --mode solo "Summarize architecture risks in src/"
oksoko run --mode chat "Explain the quota pool routing rules"
oksoko run --agent claude --mode team --delegate 'codex:Review security boundaries' "Review the project"

# Critical priority task (allowed to consume reserved quota buffer)
oksoko run --agent claude --priority critical "Hotfix authentication validation"
```

CLI-delegated workers receive the run's scope, idempotency and external-effect flags. The task's scope bounds all workers. In a TEAM run with workers and `--scope workspace_write`, the director runs read-only, including during failover and resume. Workers write in isolated worktrees, and their changes reach the registered checkout only through confirmed deliverable application. A write-worker package containing excluded paths pauses for review and retains the original worktree.

TEAM runs can execute independent workers concurrently. The global default is two workers across the projects that share an Oksoko state directory. Each project inherits the global cap unless it sets its own cap. The lower cap applies. Each configured account quota pool allows one active worker attempt by default, including attempts made during failover. All three settings accept integers from 1 to 8.

```bash
oksoko config --max-parallel-workers 2 --max-parallel-workers-per-pool 1
oksoko --project /path/to/project config --project-max-parallel-workers 1
oksoko --project /path/to/project config --project-max-parallel-workers default
```

The director receives results in delegation order. In parallel mode, a worker failure leaves siblings free to finish, and required workers still gate director execution. Canceling the parent stops its running worker process groups and skips pending workers. Every attempt rechecks quota before launch. Set the global worker cap to `1` for legacy sequential dispatch, which stops at the first worker result that gates the director.

Claude and Codex can serve as Director or Worker. When automatic failover is enabled, an eligible Codex run may take over from Claude and an eligible Claude run may take over from Codex. The side-effect, quota and billing gates still apply.

The opt-in `offline-process` pilot runs a bundled peer through managed dispatch and returns a fixed result without contacting a provider. See the [offline process pilot setup and commands](ADAPTER_SDK.md#7-offline-process-pilot).

### Antigravity

Install the native `agy` CLI (the headless interface is based on 1.5.20), sign in to an Antigravity subscription, and add `agy` to the project's provider allowlist. The project needs a Git checkout with at least one commit. The allowlist opts the project into automatic selection and makes Antigravity eligible for failover, handover, and resume under the project's existing policies. You can also pin a run or name a worker.

```bash
oksoko config --agy-model gemini-4-neon
oksoko run "Review this project"
oksoko run --agent agy "Review this project with Antigravity"
oksoko run --agent claude --delegate 'agy:Review the change' "Review this project together"
oksoko quota
```

Oksoko strips API-key, endpoint and Google cloud credential environment variables. Before each launch, it requires successful headless `/usage` and `/credits` responses from the native CLI and sets `useG1Credits` to false for the prompt. API-key and unverified sessions are blocked. For a positive credit balance, the owner must run `oksoko agents billing-ack agy --confirm`. This acknowledgement binds to the Oksoko auth profile and executable context for up to 24 hours. Antigravity exposes no account ID for verifying account continuity. Revoke the acknowledgement with `--revoke` before switching the native account within the same profile. Oksoko does not read Antigravity credentials. The automated checks use synthetic provider output and verify the requested CLI settings. Effective native billing and overage behavior still require live verification.

Antigravity runs from an isolated worktree based on committed files. Read-only uses plan mode and rejects prompts beginning with a slash after whitespace. A change in that worktree fails the task and retains the checkout for review. Workspace writes use accept-edits mode with slash expansion disabled and produce a verified deliverable for explicit application. Antigravity refuses project customization paths such as `.agents`, `.gemini`, `.agy`, or `.mcp.json` and names the blocking path. An empty, owner-controlled settings directory above the project is allowed and rechecked before launch. Plain rule files such as `AGENTS.md` and `GEMINI.md` are allowed.

`oksoko config --agy-model NAME` sets the model Oksoko passes to `agy --model`. A model that matches exactly one `/usage` group uses that group's active 5-hour and weekly windows for routing and reserves. An exhausted group is ineligible until it resets. `oksoko config --agy-model default` lets the CLI choose. The default and models without a unique match have unknown capacity and rank behind eligible providers with known quota. A run's `--model` overrides the global setting for its director. `oksoko quota` reports each group as a separate pool per Antigravity auth profile, for example `agy:default:Gemini Models` and `agy:agy-2:Gemini Models`.

A resumed or handed-over task starts a fresh Antigravity turn with the Oksoko checkpoint. MCP director registration remains unavailable, also for named Antigravity profiles.

A second Antigravity account is a named auth profile such as `agy-2`. `agy` has no configuration-directory variable, so the profile's config root is the `HOME` the CLI runs with. The account's state then lives under `<root>/.gemini`. Log in once with the CLI's own flow, then register the root:

```bash
mkdir -m 700 ~/agy-2
HOME=~/agy-2 agy            # official login for the second account
oksoko agents profile-add agy-2 --provider agy --config-root ~/agy-2 --label "Second Google account" --confirm
oksoko config --allow claude,codex,agy,agy-2
oksoko run --agent agy-2 "Review this project with the second account"
```

If the Antigravity login opens a browser page and then asks for a code, finish it in a system terminal when pasting into an app terminal (for example a Panel, IDE or phone terminal) is awkward. Open Terminal, a desktop terminal or an SSH session on the Oksoko host, run the same command (`HOME=~/agy-2 agy`), open the printed URL in any browser, sign in, copy the code and paste it into that terminal. Then exit the CLI and continue with `profile-add` from any terminal. The login state stays under `~/agy-2/.gemini`, so it does not matter which terminal completed it.

The root must be a private directory that does not contain your home directory, a registered project or Oksoko state, and does not overlap `~/.gemini`. Oksoko runs discovery, `/usage` and `/credits` probes and managed turns with `HOME` set to the root and drops explicit `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_STATE_HOME` and `XDG_CACHE_HOME`, so the CLI derives them from the profile home. Your own `~/.gitconfig` and other dotfiles are not visible to that run. A positive credit balance needs its own `oksoko agents billing-ack agy-2 --confirm`.

## 4. Monitoring, Handover & Queue Control
```bash
oksoko status                    # Active project, director lease, tasks, queue
oksoko handover --plan           # Inspect handover targets without transferring ownership
oksoko handover --to codex       # Record a fenced checkpoint for this eligible provider
oksoko resume                    # Resume paused/queued task with best available agent
oksoko pause                     # Disable auto-resume and pause queued work
oksoko cancel <task-id>          # Gracefully cancel a running or queued task
oksoko logs --limit 30           # Filtered, secret-redacted event journal
oksoko trace <task-id> [--json]  # Read-only Flight Recorder for a run
oksoko rerun <task-id>           # Preview a re-run with current routing
oksoko logs export --out journal.jsonl
oksoko logs prune --before 2026-01-01T00:00:00Z
```

`oksoko logs` shows the current registered project's events newest first. Use
`--project` to select another registered project or `logs --all-projects` to
read across projects. `--type`, `--task`, and `--session` match exact values and
can be combined. `--limit` defaults to 30 and is clamped to 1–500 events per page.

For incremental reads, start at `--after-id 0` or resume from a saved event ID.
For example, this reads the first page of events for a specific task:

```bash
oksoko --json logs --task "$task_id" --after-id 0 --limit 30
```

With `--after-id`, events whose `event_id` is greater than the cursor are
returned in increasing ID order. After processing a page, use its last
`event_id` for the next request with the same project scope and filters. Keep
the cursor when a page is empty so you can poll again later. Starting from
zero with a fixed scope and filters lets you drain older matching events
even when the backlog exceeds the page limit.

Use `oksoko trace <task-id>` to view the director and TEAM worker lanes,
attempts, checkpoints, and journal entries in chronological order. Add
`--json` for structured output, or use `oksoko --project /path/to/project trace
<task-id>` to select another registered project. Trace only shows tasks from
the selected project. It reports captured deliverable digests and attempt
metadata when recorded, and shows log paths as references.

`oksoko rerun <task-id> [--from-checkpoint ID]` previews the effective scope,
current provider candidates, and replay risks for a stored director task.
The optional checkpoint must be published and belong to the original task.
It supplies context for the new run, which uses the current checkout.
Add `--confirm` to submit a new task with a fresh idempotency key and a
`task.rerun_of` journal entry. Repeat `--ack-replay-risk` for every displayed
risk (`has_external_side_effects`, `non_idempotent`, `prompt_blocked`, or
`uncertain_launch`). A task whose prompt was redacted needs a fresh submission
with the original prompt. Workspace-write re-runs capture new deliverables
whose manifest digest is required before applying them.

`oksoko logs export [--task ID] [--since ISO] --out FILE` creates a new
`0600` JSONL file with redacted journal entries in event ID order.
`oksoko logs prune --before ISO` counts eligible entries and `--confirm`
deletes them. Pruning applies to events older than the cutoff for succeeded,
failed, or canceled tasks. It preserves apply receipts, checkpoint review
events, and deliverable digest records. Both commands operate on the selected
project by default and accept `--all-projects`.

Use `oksoko tui --once` for a read-only terminal snapshot, or run `oksoko tui`
in a terminal for the dashboard. Add `--json` for structured output, or select
a specific record with `--job ID` or `--task ID`. The dashboard reads the
registered project and its local state.

After manual handover, the next automatic dispatch uses the current quota policy. Select a specific eligible provider with `oksoko run --agent <provider>` when that is the intended route.

### Project Guardian

Enable local oversight for the current registered project with
`oksoko config --guardian on` and disable it with `oksoko config --guardian off`.
Run `oksoko guardian check` for a human-readable report or
`oksoko guardian check --json` for structured findings. Use the global
`--project /path/to/project` flag to select another registration.

Guardian reports stale leases, orphan process groups, quota queue age,
retained worktrees, pending reviews and deliveries, provider project-path
blockers, and dirty paths compared with the latest Git checkpoint. The Git
comparison covers path names and dirty state. The manifest inventory lists
recognized filenames without opening them or contacting a vulnerability
database. Guardian needs checkpointed local SQLite state, so retry if the
database is busy. Git checks skip submodule worktree changes and report
when configured external clean or process filters prevent safe inspection.

## 5. Local MCP Server (For Native CLI Sessions)
```bash
oksoko --project /path/to/project mcp-serve --read-only
oksoko integrate --dry-run       # Preview a project-bound read-only MCP entry for a compatible client
```

On a build that supports External Director, an operator can preview an explicit
worker binding for a Claude Code, Codex, or Antigravity originating session.
Use the native provider's official sign-in on the Oksoko host. Named profiles
can be registered with `oksoko agents profile-add`. Verify the profile and
project allowlist before granting execution.

```bash
oksoko --project /path/to/registered/project integrate --dry-run \
  --external-worker codex-4 --external-owner-key-file /private/oksoko-owner.key \
  --external-dispatch
```

The dry run prints client configuration without installing it. The private
operator-owned key file contains 64 lowercase hexadecimal characters and
belongs outside the project. Use `--external-workflows` with the owner key
to preview workflow tools. The standard dry run provides the project's
read-only MCP tools.

External worker preflight includes cached release metadata under `update`.
An opted-in worker or shared-workflow connection can explicitly refresh it
by calling `oksoko_update_check` with an empty arguments object. Both results
provide `status`, `current_version`, `latest_version`, `release_url`, and
`apply_supported`. Follow the originating agent's update procedure before
reserving or submitting work. [Oksoko skill](../skills/oksoko/SKILL.md#check-for-updates-before-forwarding-work)

Call `oksoko_trace` with a `task_id` from the bound project to read its
redacted Flight Recorder timeline. The local panel exposes the same timeline
at `GET /api/projects/<project_id>/tasks/<task_id>/trace` with the panel's
bearer token. The Telegram Mini App's `GET /api/state` includes
`jobs_with_task_ids`, the count of displayed jobs linked to an Oksoko task.

For Antigravity CLI, use the preview's `mcpServers.oksoko` entry in the
intended profile's MCP configuration. The native `agy mcp add` command is
another registration path. Pass its environment flags before the server name
and preserve the preview's program and argument order. `agy mcp list` checks
the registration. An ACP host can also supply the local stdio server at
session creation. See the [Antigravity MCP configuration guide](https://antigravity.google/docs/cli/mcp/)
and [Antigravity ACP reference](https://antigravity.google/docs/cli/acp/).

### Add the Oksoko skill to an originating client

Copy the [Oksoko skill directory](../skills/oksoko) into the intended
originating client's personal skills folder. Keep the directory name `oksoko`.
Use the personal folder for projects that Oksoko also runs through its
managed providers, because those adapters check project customization paths.

| Client | Personal destination |
|---|---|
| Claude Code | `~/.claude/skills/oksoko/` · [Claude Code skills](https://code.claude.com/docs/en/skills) |
| Codex | `~/.agents/skills/oksoko/` · [Codex skill locations](https://learn.chatgpt.com/docs/build-skills) |
| Antigravity | `~/.gemini/config/skills/oksoko/` · [Antigravity skills](https://antigravity.google/docs/skills) |

In a new session, ask the client to use the Oksoko skill for setup or managed
delegation. The MCP connection can then use the project's approved scope
and worker profile. The operator completes provider sign-in in the native client.

### Shared work modes from a terminal or MCP

Analysis, Auto, Council, Court, Tournament, Shadow Agent, and Autopilot use
the shared job service. Start one foreground runner with `oksoko work serve`
when the web service is closed. A running web service can process the same
persistent queue.

```bash
oksoko work serve
oksoko --project /path/to/registered/project work submit --mode tournament \
  --request-id compare-two-plans "Compare the two proposals and show the evidence."
oksoko work status JOB_ID
oksoko work cancel JOB_ID
```

Use `work submit --folder` with a folder relative to the configured workflow
root, or use a registered `--project` within that root. Without either, the
work starts without a project folder. MCP workflow requests use the project
bound to the server and the operator's owner key. Its `oksoko_work_*` tools
support submission, status, cancellation, quota resume, listing, and schedule
approval for that owner and project. Use `oksoko work status JOB_ID --attribution` or
pass `include_attribution: true` to `oksoko_work_status` to see recorded TEAM
attempts and cached account quota. When using a custom `OKSOKO_WEB_PROJECT_ROOT`,
set it to the absolute directory containing the projects in the queue runner
and the integration preview environment.

For Autopilot, submit with `--run-at` and a time that includes a UTC offset.
Present the returned schedule and approval digest to the operator. After
explicit approval, pass that digest to `oksoko work approve JOB_ID --digest DIGEST`
or the matching MCP tool. The runner observes the schedule when it is active.

## 6. Manual Quota Recovery & Deliverable Application
```bash
# Explicitly recover a runtime-exhausted provider without live telemetry (requires --confirm)
oksoko quota recover claude --confirm --reason "Verified plan window reset"

# List, inspect, and apply verified write-worker deliverables
oksoko deliverables list
oksoko deliverables inspect <task-id>
oksoko deliverables apply <task-id> --confirm --expect-manifest-sha256 <approved-hex>
```

Apply requires `--confirm` and the approved `manifest_sha256` from `deliverables inspect` (64 lowercase hexadecimal characters). An approved digest can be applied once per project and task, even if the affected files are later restored to their base contents.

Successful write workers report a test outcome to the TEAM director as `passed`, `failed`, `not_run`, or `unknown`. Oksoko keeps this worker-reported status with its execution diagnostics so the director can read it after a restart. Test verification requires running the checks on the delivered changes.

### Saved fleets and patch comparison

```bash
oksoko agents fleet-save review --member codex@MODEL:EFFORT --member claude
oksoko agents fleet-list --json
oksoko agents fleet-preview review --json
oksoko deliverables compare --fleet review --prompt "Implement the issue" --checks checks.json --json
oksoko agents fleet-remove review
```

Members use a registered adapter or auth profile name, with optional model and effort.
The preview checks each member against project admission rules and cached quota. Use
`fleet-preview --probe` to query live quota without saving those observations.

Run comparisons from a clean development checkout. Use a fleet or repeat
`--candidate SPEC` for at least two candidates. Each worker starts from the same
commit in its own worktree. The response lists the task ID, manifest digest, diff
statistics, and any acceptance results for each captured patch. The optional
`--checks` file contains a JSON array of explicit argument-vector checks, for example
`[{"id":"tests","argv":["python3","-m","unittest","discover"]}]`. Checks run on
disposable copies of the captured patches. Review a candidate with
`deliverables inspect`, then use the existing `deliverables apply` command with
`--confirm` and that candidate's approved manifest digest.

## 7. MCP Server Permission Modes
```bash
# Default: read-only (safe for Codex Remote Control / mobile / native CLI inspection)
oksoko --project /path/to/project mcp-serve

# Opt-in write tools (session registration, checkpoints, read-only worker delegation)
oksoko --project /path/to/project mcp-serve --allow-write

# Opt-in workspace_write delegation over MCP (explicit server authorization required)
oksoko --project /path/to/project mcp-serve --allow-write --allow-workspace-write
```

## 8. State review, billing and prompt recovery

Use `oksoko config --routing-policy POLICY` to set a project's policy. `MAX_QUOTA` ranks eligible providers by usable quota. `SUBSCRIPTION_ONLY` admits subscription providers, `FREE_ONLY` admits free and local providers, and `LOCAL_ONLY` admits local providers. `AUTO` ranks eligible subscription, free, and local providers by quota. `MAX_QUALITY` uses comparable verified outcomes for the same work category, role, model, and effort when available, with quota ranking as the fallback. Project permissions, billing checks, and quota reserves apply to every policy.

Quota reserves protect capacity for critical tasks. Provider holds and exhausted pools
block admission at every priority. The proactive quota warnings at 20% and 10%
usable capacity are advisory by default. The 10% warning uses the existing
`quota.proactive_soft_stop` event. At the default 5% handover threshold, Oksoko
attempts a checkpointed handover when an eligible peer is available.

`oksoko route explain --json` previews the initial director selection for the current project. Use `--policy`, `--mode`, `--scope`, `--model`, `--effort`, or `--prompt` to inspect a specific request. The read-only MCP tool `oksoko_route_explain` previews the same selection for its bound project. The preview uses cached evidence and can report unverifiable billing for a provider that would require live discovery. The CLI requires checkpointed state to avoid creating SQLite sidecars.

Use `oksoko --json paths` to inspect resolved locations without creating state. Review an uninstall plan with `scripts/uninstall.sh --purge-state --dry-run`.

`oksoko agents --json` reports billing evidence and acknowledgement state. Only use `oksoko agents billing-ack <provider> --confirm` after confirming subscription use and disabled overage for the verified account. Revoke it with `--revoke`. Known paid sessions (including API key, Console, Bedrock, Vertex, and Foundry) and unverified sessions remain blocked. See the Antigravity section for its profile-bound credit acknowledgement.

An acknowledgement expires after 24 hours. A failed authoritative status probe can clear the acknowledgement, even if the failure was temporary, whereas a project-scoped context block on one project leaves global acknowledgements intact for clean projects. Check that the account is reachable and still subscription-only before confirming again. A change in the account, profile, executable or inspected settings can also require a fresh acknowledgement.

Managed Claude and Codex dispatch requires a clean provider project context. Verified read-only Oksoko MCP entries matching the exact `oksoko --project <project> integrate --dry-run` proposal for the active project and state (in `~/.claude.json`, `.mcp.json`, or `~/.codex/config.toml`) are accepted alongside managed runs, while foreign, writable, tampered, or cross-project MCP entries and active provider billing, hook, plugin, or command overrides remain fail-closed blocked. Keep native integration settings under operator control; the dry-run integration command only previews a proposal.

Managed Claude starts with `--setting-sources user --strict-mcp-config --mcp-config '{"mcpServers":{}}'`. Claude then loads neither project nor local settings files and no MCP servers, so a project may carry its own Claude setup:

- `.claude/settings.json` and `.claude/settings.local.json` are allowed, including hooks, permissions and a status line. Keys that pick credentials or billing still block (`env`, `apiKeyHelper`, `apiKey`, `primaryApiKey`, `awsAuthRefresh`, `awsCredentialExport`, `gcpAuthRefresh`, `otelHeadersHelper`, `forceLoginGatewayUrl`, `allowedProviders`, `modelOverrides`, or a non-subscription `forceLoginMethod`). The discovery probes run in the project without these flags. An unreadable settings file also blocks.
- `.claude/hooks/`, `.claude/launch.json`, `.claude/CLAUDE.md` and a project `.mcp.json` are allowed. Their contents are not loaded.
- `.claude/skills/`, `.claude/commands/` and `.claude/rules/` are allowed as instruction text. Each `SKILL.md`, command and rule file may only use the frontmatter keys `name`, `description`, `when_to_use`, `argument-hint`, `disable-model-invocation`, `user-invocable`, `version`, `license`, `metadata`, `paths` and `compatibility`. It must not contain shell injection (`` !`command` `` or a ```` ```! ```` block). Keys such as `allowed-tools`, `model` or `hooks` block. Commands and rules must be `.md` files.
- Anything else under `.claude` blocks, for example `agents/`, `output-styles/`, a symlink, or an unknown file. The refusal names the path.

User-level Claude settings, `~/.claude.json` and managed settings keep their existing checks.

Codex checks project and ancestor `.codex` directories. Antigravity checks `.agent`, `.agents`, `.gemini`, `.agy`, `.antigravity`, and `.mcp.json` as described above. Refusals name the blocking path.

CLI and MCP status include `idempotency_key` and `requires_original_prompt`. Resume lists pending prompt reviews in the JSON `requires_original_prompt` array and exits with code 2 when review is required. Status and quota report `clock_skew_suspected` when relevant persisted observations appear more than five minutes ahead. When storage altered the prompt, automatic resume and idempotent resubmission remain blocked. Review attempts, effects and completed workers before taking any manual recovery action.

Keep the installed source and development checkout separate. Apply confirmed deliveries and run write-capable directors in the development checkout.

## 9. Telegram bot (optional)

Manage read-only and write jobs from your phone. The bot is optional: Oksoko works the same without it.

1. In Telegram, create a separate bot with @BotFather (`/newbot`). Do not reuse a bot that another tool (for example Hermes) already polls.
2. On the server, in an interactive terminal: `oksoko bot setup`. Paste the token (it stays hidden), then send any message to your bot. Confirm that this Telegram account is the only one allowed. The token is stored in `<config>/telegram.json` with mode `0600`.
3. Start the bot: `oksoko bot run` (or as a systemd user service). `oksoko bot status` shows the configuration (never the token) and recent jobs.

Write plain sentences such as "oksoko'da README'yi incele". The bot recognises the project by name, folder or an alias from `telegram.json` (`"aliases": {"Kırmızı Kalem": "/home/me/projects/kalem"}`). Use [Başlat · sadece oku] to start a read-only `oksoko run`. Results are redacted and size-capped, and local paths are shortened. "durum" lists jobs, and "#3 dur" or [Durdur] stops a job. Jobs for the same project queue. At most two jobs run at once.

To continue a job, reply to its result message with Telegram's reply. The bot shows a card for the same project, and the new job's prompt includes the earlier requests and answers of that thread (up to four, bounded in size), so any agent can pick it up. If you send a message without replying and it names no project, the project picker also offers the most recent answered job from the last six hours as [↩️ #N işinin devamı]. Long answers arrive as up to four messages.

You can also send a photo or document with a caption describing the request (photos and documents without a caption are not queued; voice, audio, video, animation and sticker messages remain unsupported). The confirmation card shows `📎 <filename>`. The bot downloads the attachment only after you tap a start button, refuses files whose size is missing or above the 20 MB Bot API limit, and stores it privately under `<state>/telegram/inbox/<job_id>/` (never inside a project checkout) before passing its read-only path to the job. The job becomes launchable after the attachment and its metadata are durable. Inbox directories are removed 24 hours after the job finishes (and stale or unknown directories are swept on startup).

A final answer can offer up to four files from the project's checkout. Tap a [📎 filename] button to upload the file as a Telegram document. The bot recognizes absolute paths, local `file://` links, and project-relative paths in backticks. Only non-empty regular files up to 50 MB qualify. Git metadata, sensitive paths, known private-key contents, hard-linked files, and links outside the project are excluded. The button names the project-relative path and approves the bytes present when it was created. Before upload, the bot rechecks the registered directory, path, and file digest. If the file changes, request a new button.

When a job pauses for quota, [Başka hesapla yeni iş seçenekleri] checks for an allowed profile with fresh, usable quota from the same provider. For Antigravity, this check uses the quota pool for the resolved model group of the candidate profile. The confirmation shows the starting profile and role, completed workers, and retained work. Normal routing applies to the other roles. Configured failover can choose another profile or provider during the run. A change to the native CLI login within the same profile can cause the job to run under a different account. If confirmed, the new job repeats the request from the beginning and carries the previous conversation context and any retained attachment. The original job stays paused with its work. [Reset'i bekle] continues waiting for quota.

Use [Başlat · değişiklik] to start a TEAM write job with an isolated worker and a read-only director. The bot sends the director's summary first and the approval card under it. A job cannot start a server that stays running, so ask for code changes and open the app yourself after applying them. When a verified deliverable is ready, use [Değişikliği göster] to preview it, [Uygula] to apply the approved package, or [Reddet] to reject it.

If a file changed since the job's base commit, the bot names the conflicting file and closes the approval card. The rerun button queues the original request with the same project and scope against the current checkout. Any new deliverable needs its own approval. Failed apply commands are recorded in `<state>/telegram/bot.log` with redacted diagnostics.

The bot answers only the allowlisted user in a private chat, ignores forwarded messages, refuses requests that look like secrets, and uses single-use buttons that expire after 24 hours. Telegram chats are not end-to-end encrypted: do not send secrets.

### Optional Telegram Mini App panel ("İşlerim")

To view running/queued jobs, per-project queues, recent finished jobs, and provider/profile quotas from a phone-first read-only panel:

1. Add `"miniapp_port"` (for example `8765`) to `<config>/telegram.json` (mode `0600`). When set, `oksoko bot run` starts a local HTTP server bound strictly to `127.0.0.1:<port>` in a background daemon thread.
2. Expose the loopback port privately over your Tailscale tailnet:
   ```bash
   tailscale serve --bg --https=443 http://127.0.0.1:<port>
   ```
3. Store the resulting HTTPS URL as `"miniapp_url"` (for example `"https://<node>.<tailnet>.ts.net"`) in `<config>/telegram.json` and restart `oksoko bot run`.

When `"miniapp_url"` is configured, the bot adds an **[İşlerim]** button to greeting (`/start`, `/help`, `yardım`) and status (`durum`) replies. The panel refreshes every 10 seconds while visible. All job actions remain in chat. An authenticated panel request can start a background quota refresh at most once every 180 seconds. That refresh can probe the native provider CLIs and store new quota observations. Every `/api/state` request requires valid Telegram WebApp `initData` (HMAC-SHA256 verified against the bot token, `auth_date` within 24 hours, and `user.id` matching the allowlisted owner), uses no cookies, rejects unexpected `Host` headers and non-`GET` methods, and never logs `initData` or the bot token.

## 10. Local ACP bridge

Configure a local Agent Client Protocol (ACP) client to start the following
stdio command for one existing, registered project.

```bash
oksoko acp-serve --project /absolute/path/to/project --read-only
```

Both the default and `--read-only` restrict the worker to read-only project
access. Submitting and canceling prompts records job state in the existing
Oksoko database. The bridge requires an operator control context and refuses
managed workers. The detached job supervisor currently requires Linux or macOS.
Use `--worker PROFILE` to pin an allowlisted profile. Without a pin, prompt
dispatch requires exactly one enabled, allowlisted profile eligible for
automatic selection. Normal quota, billing, lease and worker admission apply.

The bridge exchanges UTF-8 JSON-RPC 2.0 messages, one per line.

1. Send `initialize` with `protocolVersion: 1`, then `session/new` with
   `cwd` set to the bound absolute project directory and `mcpServers: []`.
   The `initialize` response includes cached release metadata in
   `_meta.oksokoUpdate`. An interactive originating agent can use this before
   forwarding a prompt. Unattended clients continue without interaction.
2. Send `session/prompt` with the returned `sessionId` and a `prompt` array
   containing text blocks such as `{"type":"text","text":"Summarize the README"}`.
   Each prompt is a standalone job. The final text arrives in a
   `session/update` message before the prompt response. The prompt response
   contains `stopReason` and the job receipt in `_meta.receipt`.
3. Use the Oksoko extension `session/status` with `sessionId` to read the last
   receipt while the prompt runs or after it returns. Include `jobId` to look
   up a specific owned receipt. The receipt contains the job state and, when
   available, the managed task ID, authorized launch count, and result.
4. Send a `session/cancel` notification with `sessionId` to cancel the current
   job. Include `jobId` to cancel an exact owned job. Use `session/status` to
   confirm the resulting state. A canceled prompt returns `stopReason: "cancelled"`
   after Oksoko settles cancellation.

By default ownership lasts for one ACP session. Reuse the same JSON-RPC request
ID in that session, or supply a stable `_meta.idempotencyKey` on the prompt.
Reusing the same identity with different text is refused. For reconnect, supply
`--owner-key-file /absolute/path/outside/the/project` on both server launches.
Use a private owner-owned file containing a random 32-byte key as 64 lowercase
hex characters. Create a new ACP session and pass the prior `jobId` for status
or cancellation. For prompt replay across sessions, reuse the same explicit
idempotency key, profile, and text. The local supervisor can finish an
acknowledged job after the ACP connection closes.
