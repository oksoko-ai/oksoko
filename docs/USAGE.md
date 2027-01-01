# Oksoko Usage Guide

## First task and results

Choose an approved account and a registered project containing README.md. In **Work**, ask “Quote the first heading in README.md without editing files.” Check the proposed scope and possible calls before sending. Compare the answer with the file. Analysis can plan, call a worker for each step, synthesize and request reviews even with one profile. A simple Auto summary may use one author. Exact consumption is unknown in advance.

For edits, SOLO direct writing changes the working folder immediately. TEAM writing produces an isolated copy for review. Check the diff and tests before approving application. On a phone open the same job to inspect delivery and request a revision before applying.

Keep the idempotency key for a direct CLI task. In the original project, `oksoko task-status TASK_ID_OR_KEY --receipt` shows recorded launches, checks and delivery state for the task and its children. For direct writes, `observed_in_project` can include concurrent edits by others.

Use `oksoko status --json` for retained checkouts and deliveries, including copies kept after application or discard. Shared job status reports `private_copy_bytes` and `older_copy_bytes` when copies remain. A `null` size means unknown.

For a panel task, open its entry in Jobs. The shared workflow commands below apply to jobs submitted through the shared queue.

For shared workflows, keep one request ID and the returned job ID. Show the plan and selection reason. Follow `oksoko_work_status` (`follow_seconds: 20`) or `oksoko work status JOB_ID --follow 20 --attribution` while connected. On reconnect, confirm the original project and owner in the same interface. Recheck pending IDs and read `oksoko_work_missed` or `oksoko work missed`. Show matching results from `jobs` once, including failures and cancellations. Only after delivery, acknowledge each terminal job with `oksoko_work_ack` or `oksoko work ack JOB_ID`. Report `attention` items separately (`paused_quota`, `blocked`, `needs_review`, `interrupted`). Never acknowledge them. Reading either list leaves jobs unchanged. Avoid duplicate Telegram notifications. A closed client may need to reconnect before it can show results.

A quota pause permits handover only at a safe unfinished step with an eligible authorized account. Check saved evidence first. Never repeat completed work or an uncertain write or external action. A disconnect calls for a status check, a denial requires permission and cancellation stops the work.

Report the answer, changed files, checks and application status separately. For each role distinguish requested, recommended, sent and provider-reported profile, model and effort. Give elapsed time and recorded handovers. List provider-reported input, output and cached tokens separately without double counting. Mark absent values unknown. Account quota observations have a time, window and reset. Shared pool changes cannot be charged to one job.

### What the checks establish

A clean exit, an answer, a complete deliverable, verification and application are separate facts. Flag missing folders, denied reads, truncated output and unsupported counts. Compare any claimed inventory with the requested folder. An agent saying “tests passed” supplies no command record. If evidence conflicts or is incomplete, report uncertainty and preserve any confirmed failure.

Oksoko recognizes Python and Node tests as well as `php artisan test`, `vendor/bin/phpunit` and `composer test`. Classification never launches a command. PHP evidence needs a completed command, exit status and recognizable nonempty suite output such as `OK (2 tests, 3 assertions)`. Help, dry runs, listings, empty suites and a Composer script that merely exits zero do not qualify. Never try an unknown command to classify it. Bind fixed checks to the same task, attempt and delivery manifest digest. **Patch comparison acceptance checks remain disabled** in production. Recognition gives no launch permission.

### How selection learns

Oksoko classifies the main request locally in English or Turkish. “Review and fix login” remains a fix. A review alone stays read-only. Words grant no permissions. “Fix README typo” and “Migrate DB data” have equal length. Data risk, uncertainty, dependencies, breadth and affected areas can raise effort.

`SMART_ROUTING` filters by project, role, scope, capabilities, supported models, account pool and quota first. With fewer than three comparable verified jobs in 60 days, use quota and supported difficulty-based effort where available. Never invent a success rate. Explicit choices, saved preferences and `MAX_QUOTA` still apply. Eligible fixed checks or verified independent reviews can inform later comparable choices automatically. Keep the owner's verdict and stronger evidence ahead of weaker reports. A second profile in the same family cannot independently verify a result. Retries and reconnects add no samples. Quota or session interruptions alone say nothing about quality.

## Checking results

```bash
oksoko task-status TASK_ID
oksoko council status COUNCIL_ID --strict --json
oksoko council show COUNCIL_ID
oksoko council retry COUNCIL_ID
oksoko quota history COUNCIL_ID
oksoko verify-readonly --check-tempdir --provider codex --json
oksoko verify-readonly --path . --pythonpath src:tests --receipt /tmp/verify.json -- python3 -B -m unittest discover -s tests -v
```

Use the actual `tsk-…` identifier or the original idempotency key in the registered project. For a council, inspect `outcome` to distinguish execution, requested and reporting members, evidence delivery, decisions and audit. Default command exit codes still describe execution. For example, a completed run with unresolved decisions returns 0, a stopped run returns 1, and `--strict` on an otherwise successful but incomplete result returns 3. A fix awaiting review still needs owner approval. A retry can leave synthesis stale.

Large frozen reports travel in indexed, digest-bound parts. A reviewer must evaluate the supplied part. Missing evaluation, changed input or an uncertain launch can require manual review. Treat dissent and changed opinions as review records. Only a valid source-qualified chair disposition can authorize inclusion in a proposed fix. For a changed project directory, confirm the original path and restore the expected folder or separately register a new reviewed copy. Global diagnostics do not rebind it.

Default `oksoko council retry ID` retries eligible failed or skipped reviewers and resumes planned Round 2 work. If the profile of a Round 1 reviewer has changed since, no Round 2 request is sent, because the chair cannot use the reports then. Oksoko checks this before every Round 2 request and every request to the chair, so a later change stops the remaining ones. Inspect `round_members` and `round_2_parts` to find a held reviewer's missing evaluation. On the original, unchanged checkout, `oksoko council retry ID --retry-held MEMBER --part PART_ID` requests that eligible evaluation only. Omit `--part` to include the held reviewer's remaining pending parts. For a council with `Source files:`, `--retry-held MEMBER` without `--part` also lets a Round 1 reviewer with unverified source readings read again, as long as Round 2 is not planned and every other reviewer that still has to read is available. The new report takes its place in the review, and the first one stays saved under `replaced_reports`. An unverified delivery needs reconciliation before retry. If Oksoko is stopped while a Round 1 reviewer may already be working, that reviewer is held with `interrupted_result` and is not asked again, because its request may already have been answered. A council with `Source files:` needs every reviewer, so start a new one then. Reviewer retries may consume quota and can invalidate a previous synthesis. Use `oksoko council retry ID --resume-chair` as a separate authorization for at most one new read-only chair dispatch on the same run. A member or part retry never grants it. Continuation first reconciles saved receipts. It requires complete member coverage, the saved chair registration and selection, an unchanged checkout and synthesis input, and current admission. A possible launch without a verified receipt waits for review. Inspect `chair_continuation` for the result. The continuation does not run a writer or auditor.

### Source review evidence

For K01, first inspect `source_preflight` for missing files and the effective byte limit, which can be lower for a selected reviewer. Resolve missing paths or agree on separate smaller reviews. Only switch to an ordinary review without receipts with the owner’s agreement. A report quoting a truncation marker alone does not establish a cut. Check the actual tool and output records.

For a review that requires tracked sources, put a line such as `Source files: src/example.py, docs/guide.md` in the operator brief. Use one declaration with up to 24 distinct project-relative regular files at a clean, pinned commit. Use nonempty UTF-8 text files of at most 36,864 bytes (36 KB) each. Oksoko refuses larger files before any call. Spaces and tabs around the label and colon are allowed. Malformed, repeated, or empty declarations stop before dispatch. Every selected reviewer must support source-read receipts and be available, or the roster is held before any member starts. Codex 0.172.0 or later on Linux and macOS and Claude Code 2.1.332 or later support them. Git must check out the files unchanged, without converting line endings. A file that contains what looks like a credential is refused, because the reviewers receive the exact text. With a Claude reviewer, use files with LF line endings and no byte order mark. The read contract expects completed tool events that expose the entire bounded file, `cat -- PATH` in Codex or the Read tool in Claude Code, and a `SOURCE_REVIEW` JSON line tying that path to an observation. Claude may read a long file in several parts. Reads by a subagent do not count. Use exactly the `type`, `path`, and `observation` keys. Include counts or other details in the observation string. Oksoko matches content against the pinned Git blob and records the project, task, attempt, and scope. Missing tool evidence is visible in `source_review` even after a valid process exit. The report remains saved. Text-only briefs need no file reads.

#### What a receipt proves

A `verified` source review means, for each declared file:

- The provider CLI's own record of this attempt holds completed tool results that show the whole file, byte for byte equal to the pinned Git blob.
- The model received that text in the reviewer's own conversation and answered afterwards.
- The report names the file in a `SOURCE_REVIEW` line with an observation.

A receipt does not prove that the model understood the file, still remembered it when it wrote the report, or that its findings are correct or complete. It says nothing about other files. It relies on the records of the provider CLI on your computer, so it does not protect against a manipulated CLI or against another program of the same user account that forges them. Read the findings as those of any other reviewer and check them against the code.

A council needs two provider families, and only Codex and Claude Code give receipts. The limit reflects how much text Codex passes on per file. To review larger files, leave out the `Source files:` line and name the files in the brief. Such a council has no size limit of this kind and gives no receipts.

### Close unresolved council findings

Use `council status COUNCIL_ID --json` to inspect `missing_findings.unresolved` and each finding's `decision_issue` in `finding_tracking`. Use `council show COUNCIL_ID` to read the reports and chair synthesis.

```bash
oksoko council resolve COUNCIL_ID r1-4:F-06 --action accept --json
oksoko council resolve COUNCIL_ID r1-5:F-05 --action reject --rationale "Outside the agreed scope"
oksoko council resolve COUNCIL_ID r1-6:F-03 --action merge --target r1-4:F-06
```

Resolve each delivered and addressed finding once, after the council stops running. Operator merges require a source finding in the same council with an accepted decision or a valid merge. Chair merges can also name a unique top-level synthesis label such as `- **R2-F-07 · Finding title**`. Each operator decision is recorded in `operator_resolutions` and `finding_decision_history`. A fix council still requires a valid audit.

### Round 2 `DISSENT` and `CHANGED` JSON format

During Round 2 cross-review, state disagreements or revised conclusions as single-line JSON objects referencing **Round 1 report IDs** (such as `"r1-2"` from the frozen Round 1 index, not inner finding IDs like `"r1-2:F-01"`):

```json
{"type":"DISSENT","sources":["r1-2"],"rationale":"The retry path already preserves completed Round 2 evaluations when --retry-held is not passed."}
{"type":"CHANGED","sources":["r1-1","r1-3"],"rationale":"Verified the race condition in runner.py; upgrading my initial severity assessment from P2 to P1."}
```

For a version 7 or 8 plan, return one `ROUND_2_EVALUATION` JSON line with the supplied `part`, a map of exact source quotes in `evidence`, and an `assessments` map keyed by the same source IDs. Oksoko verifies the saved packet and dispatch binding. The reviewer does not copy a SHA-256 digest.

```json
{"type":"ROUND_2_EVALUATION","part":"all","evidence":{"r1-1":"The panel shows three buttons."},"assessments":{"r1-1":{"status":"no_findings","criterion":"Control count","observation":"three buttons","reason":"The count matches the brief."},"r1-2":{"status":"unresolved","missing":"The required setup acceptance specification."}}}
```

A `findings` assessment supplies `location` (text in the source), `observation`, and `finding`. A `no_findings` assessment supplies `criterion`, `observation`, and `reason`. Copy the observation verbatim from within that source’s verified evidence quote. For a whitespace-only extent, use the whole quote. Explain the reason or finding separately. A plain-text observation with only a sentence-ending punctuation change supplies no separate basis. The structural checks establish what text was cited. Assessing the accuracy of the explanation still requires review. Use `unresolved` with `missing` for the evidence needed. Its quote may be omitted when unavailable. A quote has 12–320 characters, or the whole source when shorter. It must be absent from the other supplied sources unless they contain the entire cited text. Per-source acceptance remains visible even when a sibling assessment is absent, invalid, or unresolved. The packet remains incomplete until all required sources pass.

A version 7 or 8 retry request states the target and preserved source IDs in a `ROUND_2_RETRY` header. Evaluate the targets and omit preserved assessments unless correcting or withdrawing one explicitly. Oksoko revalidates the receipts, binds the target list to the retry task, and checks the complete request byte budget. The frozen packet and revision request have separate digests. A malformed or missing evaluation leaves prior effective coverage visible and is recorded separately in `last_source_assessments`. An explicit replacement that changes the assessment or quote, withdraws the assessment, or makes it invalid leaves the source in conflict for owner review. The original and replacement receipts remain available. A member retry grants no chair dispatch.

Frozen v1–v6 prompts and accepted receipts use their original contracts. Legacy single-line `DISSENT r1-2: explanation` and `CHANGED r1-2: explanation` remain supported for unpartitioned packets.

### Isolated read-only verification for independent audits (`TD-02`)

Because provider read-only sandboxes (`claude --permission-mode plan`, `codex -s read-only`) independently block writing to temporary directories during `unittest` runs, use `oksoko verify-readonly` instead of loosening provider permissions. On Linux, Oksoko runs the command under `bwrap` with `--ro-bind / /`, `--unshare-net`, and a private `0700` RAM-backed `--tmpfs /tmp`; on other platforms it uses a private `0700` `TMPDIR` and fails closed if pre/post source tree SHA-256 digests differ. Pass `--check-tempdir` to pre-check temporary-directory capability before starting an audit.

## 1. Diagnostics & Discovery

Run `oksoko setup check` to report the platform, Python version, and local
provider executables without contacting providers or creating state.

```bash
oksoko doctor      # Verify Python, Git, XDG store, CLI versions & auth status
oksoko agents      # Show registered adapters, capabilities, and availability
oksoko quota       # Show normalized quota snapshots, reserves, and freshness
oksoko setup verify PROFILE --request-id CHECK_ID  # Refresh one profile's sign-in and billing evidence
```

In **Agents**, review the blockers and suggested action for each profile.
A signed-in profile may still need billing confirmation, project allowlisting,
or a change to its local settings before it can run.

The global `--json` flag works before or after a subcommand. For `oksoko --json run`, CLI errors also produce `{"status":"failed","error":"…"}` on stdout. The error text stays on stderr. Other subcommands do not share this error format.

### Local conversation and projects

On a desktop with a browser, use `oksoko web open` to start or reopen the Panel and sign in. Use `oksoko web --open` to start a foreground Panel and open its browser page. On a headless machine, run `oksoko web`, use the loopback address with your local browser or a trusted port forward, and enter the access key from the private file shown by the command. Use `--port` to choose another port.

The Turkish home screen opens a new conversation. Write a question, continue with a follow-up, or reopen a conversation from the sidebar. No project registration is required. Oksoko routes chat-only requests using the local configuration and the existing provider admission checks. To sign in, open **Agents & Quotas** in the paired Panel, select the account, and choose **One-click Sign In ↗**. `oksoko auth signin start` returns `panel_required`. Complete any device or return-code step in the Panel. In **Ayarlar**, check which providers are configured and refresh the status if setup changes. Login and billing are checked before inference. Antigravity is eligible for project-free work through a private temporary Git workspace. Ordinary chat uses providers that can run without a Git checkout.

Use the **Chat workspace** selector to start or reopen a chat in a registered
workspace. Each turn uses a fresh, filtered, read-only copy of the project's
eligible text and source files. Oksoko holds a shared project read lease while
copying and removes the copy after inference stops. It also cleans up abandoned
copies during recovery and removes legacy copies when you clear the chat.
The copy skips separately registered projects within the tree and excludes
provider settings and credential paths, including paths under configured
environment roots such as OpenCode's XDG directories.
The project supplies the provider allowlist, routing and failover settings, and
quota reserves. Oksoko checks the source project policy again at launch. If
final authorization is already in progress, a policy update waits for the
provider to start or for startup to fail. If the copy is unavailable, including
while a project write holds the lease, the chat can still answer from
conversation history and adds a short note to the reply.
Choose **Project-free chats** to chat without project files.

The authenticated loopback API also supports workspace-scoped conversation history.
Use the registered `id` from `GET /api/projects` as `workspace_id`. To create a
scoped chat, send `{"workspace_id":"<id>"}` to `POST /api/chats`. Add a
`chat_id` of 32 random lowercase hexadecimal characters to repeat the request
safely if its reply is lost. For
`GET /api/chats` and `GET /api/chats/<chat-id>`, pass `?workspace_id=<id>`
(URL-encoded). Scoped responses include `workspace_id`. A chat ID outside the
selected scope returns `404`, just like an unknown chat ID. The empty creation
body `{}` and reads without a selector use project-free history, including
existing conversations migrated in place.

Include `workspace_id` in the body when posting a message or assigning work
from a scoped chat. If **Assign Work** is your first action, `POST /api/work`
with `workspace_id` creates the scoped chat and its first job together. The
panel preselects the project's folder when it is available under the configured
folder root. You can clear the selection or choose a folder in the same project.
A selected folder must exclude any separately registered projects inside it.
Every stage uses the chat project's provider policy, including jobs without a
folder. Work that uses a registered project's folder follows that project's
policy when the chat has no project. In both cases, the same launch check and
policy update ordering apply to each provider start, including TEAM members.
To request file changes, use **Projects → Project jobs → Assign Work → Write**.

Conversation history is stored under the private data directory. A bounded number of recent turns and the most recent completed report can supply context for a follow-up.

### Work with an optional server folder

Choose **İş ver** from a conversation or **Yeni iş** from **Tüm işler**. Describe the outcome in your own words. **Analiz ekibi** plans two bounded subtasks, runs them through managed `TEAM`, and synthesizes the report. Follow the stages in the conversation or **Tüm işler**. These workflows use the chat-only scope, the existing quota and billing gates, and isolated internal workspaces. They do not write to user projects. An attached UTF-8 text file (up to 20 KB) is available to participating agents. Attaching a PNG, JPEG, or WebP image (up to 2 MB) requires an eligible image-capable provider. That provider's visual observations supply context for the remaining stages.

Every work mode can optionally use a folder selected in **Proje veya klasör**. The panel browses the server's `~/projects` directory by default. Set `OKSOKO_WEB_PROJECT_ROOT` to an absolute directory to choose a different browsing root. Oksoko prepares one private copy of eligible text and source files for the job and makes the same context available to its stages. Antigravity takes no part in shared jobs with a folder in v0.8.7. The copy tells the agents where to look, but it does not stop them from reading elsewhere ([Known Limitations](../KNOWN_LIMITATIONS.md)). When the job ends, Oksoko removes the whole private copy if it can verify the job's directory. If a verified copy cannot be deleted, Oksoko retries with the next job and on restart. When a finished job still shows a private copy, use **Remove** in its details. Oksoko does not delete a checkout that v0.8.6 left elsewhere for such a job. A job that has ended, is blocked or awaits review shows the path of that checkout. If the job is blocked or awaiting review, Oksoko keeps the copy until you cancel that job. The innermost registered project containing the selected folder supplies the provider allowlist and quota reserves. Oksoko refuses the selection if the folder falls under a different project's policy at copy time. The copy skips separately registered project subtrees, hidden paths, links, common dependency and export directories, and detected secrets. It also skips provider settings and credential paths, including those resolved from the environment. Choose a smaller folder if the context exceeds the copy limits. Leaving the selector empty works for everyday questions and analyses.

For a new job that directly asks agents to inspect named local files, select their folder or attach the source text. Folder work allows up to five minutes per attempt, within the configured task timeout. A Tournament can finish with feedback and no winner when no answer meets both scope and grounding.

- **Oksoko seçsin** picks a direct summary for simple summarization requests and a team analysis for other requests.
- **Council** uses two distinct agent families and quota pools to gather different perspectives. **Court** uses separate author, critic, and judge agents. **Tournament** uses two to four distinct candidates and a separate judge. It compares candidates against the same criteria. Court requires three eligible agents. Tournament requires one eligible agent per candidate plus the judge. Multiple profiles of the same agent do not count as separate agents.

If a member runs out of quota before returning a result, automatic failover can reassign its step. Council workers, Court roles, and Tournament candidates and judge keep their separate agent families and quota pools during reassignment. Folder work also follows the registered project's automatic failover setting.
- **Shadow Agent** reviews available context for risks when invoked. **Autopilot** schedules one read-only workflow for an explicitly approved time, up to 30 days ahead. It runs the approved input using the configured quota and billing policy. If the panel is closed at the scheduled time, it runs when the panel next opens. Scheduled, queued, and completed jobs are retained across restarts. A worker interrupted by a restart is shown as interrupted. A quota-paused job can be resumed without rerunning its completed stages.

The job details show launched agents, elapsed time, reported tokens when available, and comparable account quota changes observed around a stage. Account quota changes can include concurrent use. Selection uses available quota and permissions as eligibility conditions. With at least three comparable verified jobs for each competing eligible profile in the last 60 days, Oksoko compares the verified outcomes within the same task category and role. Report reviews use an agent outside the producing roles when available. You can also mark an eligible report as suitable or incomplete. With insufficient comparable evidence, Oksoko uses existing quota routing.

To share a completed result in Telegram, configure the bot in the same Oksoko installation, preview the exact text and destination, then confirm. Sharing is limited to the configured bot owner. An ambiguous delivery is retained for review and is never sent again automatically.

Choose **Projeler** in settings to open the project panel. Select a registered project to view active and recent tasks, inspect results, and see the latest saved provider quota, with stale and unknown readings labeled. Choose Automatic or an allowed starting provider for a new job. To try the optional offline pilot, [enable it for the project](ADAPTER_SDK.md#7-offline-process-pilot) and select `offline-process` explicitly. The panel dispatches one read-only SOLO job at a time with a two-minute timeout per provider attempt. Choose **Değişiklik yapsın** (Make changes) for a write job. It runs as a TEAM with one worker in an isolated Git worktree and a read-only coordinator that summarizes the result, with a 30-minute limit. Write jobs wait in their own lane, so they never hold up read-only jobs. The project files stay unchanged until you apply the change. **Bekleyen değişiklikler** (Pending changes) lists verified deliverables from Panel, Telegram, and CLI write jobs with their files. **Projeye uygula** (Apply to project) asks for confirmation and applies the deliverable with its manifest digest, and the checkout must have no conflicting local changes. Each lane holds up to eight submissions in memory. Once admitted, tasks appear in normal Oksoko state. Ctrl+C discards waiting submissions and lets the active jobs finish.

### Optional Claude subscription quota

This integration is available on Linux and macOS only. On Windows, `oksoko doctor` prints no snippet and Claude quota stays unknown: managed Claude refuses any `statusLine` in Claude settings there, so adding one takes Claude offline instead of reporting its quota.

Run `oksoko doctor` and copy the `statusLine` snippet for your Claude auth profile (`default` for the built-in profile). Add the entry to your Claude user settings (`~/.claude/settings.json` by default), or save the snippet as a standalone JSON file and start Claude with `claude --settings /path/to/statusline.json`. Use the matching Claude profile and the same Oksoko state environment (including `OKSOKO_HOME`, if set) for Claude and `oksoko quota`.

The snippet uses the resolved absolute path of the installed `oksoko` wrapper when it is on `PATH`. If the snippet starts with bare `oksoko`, replace it with the absolute wrapper path before adding it to your user settings. Managed discovery and runs accept the exact command with an optional trailing `--passthrough` and optional integer `padding` from 0 to 99. The wrapper must be owned by your user, with group and other write permissions disabled. To pipe the original input to another status-line script, add `--passthrough` and configure the pipeline in the standalone settings file used only by the interactive session.

After the first response on a supported Claude subscription, `oksoko quota` can report the active 5-hour and 7-day windows. The snapshot expires after 30 minutes by default. Set `OKSOKO_CLAUDE_STATUSLINE_TTL_SECONDS` to an integer from 60 to 1800 in the environment running Oksoko to change the TTL.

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
  in the same scope. `keep_left` and `keep_right` keep the chosen entry active
  and suppress the other from active lists while preserving it in history (without
  creating a `supersedes` relation; explicit deletion uses `memory delete`).
  `keep_both` resolves the conflict and `dismiss` dismisses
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

### Saved project preferences

From a registered project, save defaults explicitly for future local `oksoko run` commands.
Use `oksoko --project PATH preferences show --json` to inspect another registration.
The owner’s local state database holds these settings. Checking out a repository
or reading its instructions cannot set them.

```bash
oksoko preferences show
oksoko preferences set agent codex
oksoko preferences set effort medium
oksoko preferences set quota 25
oksoko preferences set reporting brief
oksoko preferences set work-mode solo
oksoko preferences change effort high
oksoko run "Review the tests"
oksoko run --agent claude --effort low --reporting full "SOLO: Review again"
oksoko preferences forget agent
oksoko preferences forget all
```

`set` creates a new value and `change` replaces an existing one. Forgetting a
project clears its preferences. Existing task records keep the execution defaults
used for replay. A new idempotency key starts a new request with current defaults.

| Setting | Effect when omitted from the request |
| --- | --- |
| `agent` | Prefer this already allowed profile for initial automatic director selection if eligible. Fresh quota evidence takes precedence over unknown capacity. Explicit-only profiles still require `--agent`. |
| `effort` | Use `low`, `medium`, `high`, `xhigh` or `max` where supported. Normal model compatibility checks apply. `--delegate-effort` takes precedence for workers. |
| `quota` | During initial automatic director selection, reserve at least this integer percentage (0–95), keeping higher configured reserves. Explicit agent selection, critical priority, unknown telemetry, workers and failover retain their normal quota rules. |
| `reporting` | `brief` omits selection, quota and effort details from human output. `full` includes them. JSON results keep all fields. |
| `work-mode` | `chat`, `solo` or `team`. An explicit mode, `SOLO:` or `TEAM:` prefix, or delegation takes precedence. An explicit file scope overrides saved chat mode. |

Preferences cannot grant write access, create subtasks, approve side effects,
change billing, enable paid fallback or mark work idempotent. The panel, bot,
MCP and direct engine calls do not inherit local CLI defaults.

## 3. Managed Execution (`oksoko run`)
Managed sessions supervise processes, record checkpoints, and can fail over
when an eligible peer is available. Without a saved mode, mode prefix or `--mode`, runs
default to SOLO and switch to TEAM when you pass `--delegate`. Select CHAT
explicitly with `--mode chat`.
```bash
# SOLO when no mode or delegation is specified
oksoko run --agent codex "Summarize architecture risks in src/"
oksoko run --mode chat "Explain the quota pool routing rules"
oksoko run --agent claude --mode team --delegate 'codex:Review security boundaries' "Review the project"

# Critical priority task (allowed to consume reserved quota buffer)
oksoko run --agent claude --priority critical "Review the authentication hotfix"
```

CLI-delegated workers receive the run's scope, effort, idempotency and external-effect flags. Use `--delegate-effort` to give the workers a different effort, or `--delegate-effort default` for the provider default. The run output, `who_did_the_work` and MCP evidence keep the requested, planned and reported effort apart and show when a provider default applied. An unsupported effort is refused before launch. The task's scope bounds all workers. In a TEAM run with workers and `--scope workspace_write`, the director runs read-only, including during failover and resume. Workers write in isolated worktrees, and their changes reach the registered checkout only through confirmed deliverable application. Oksoko applies a delivery to the working tree and leaves the commit to you. A SOLO run with `--scope workspace_write` has no worker: Claude and Codex then edit the registered folder directly. Use `--delegate` or a Panel write job when you want a separate copy to review. The copy starts from the last commit, so it does not contain uncommitted changes. A write-worker package containing excluded paths pauses for review and retains the original worktree.

If an agent runs out of quota after producing a result, the task moves to `needs_review`. A TEAM task also moves to review when this happens to one of its workers. Oksoko skips failover and leaves these tasks out of the `oksoko resume` queue. Claude and Antigravity can report a standalone quota diagnostic in the answer field of a failed run. Oksoko treats a recognized standalone diagnostic as a quota stop before a result. Separately reported or ambiguous answer text still requires review.

A run that exits cleanly but returns no usable answer does not succeed. This covers a missing Codex final message and a blank reply from any agent. Read-only and chat runs end in `failed` with “The agent finished without returning a usable answer.” A write run can still succeed on verified file changes alone. Otherwise it ends in `needs_review`. Council members without an answer keep their `missing_report` status.

A write run or worker that exits successfully without changing project files ends in `needs_review` with reason code `no_changes`. The CLI, Panel, and Telegram report “The agent finished without changing any file.” Oksoko compares the registered project's files before and after a direct write or checks an isolated worktree against its starting commit. Oksoko state and handover notes do not count toward completion. Existing delivery safety checks still apply. If the requested work may legitimately leave all files unchanged, pass `oksoko run --allow-no-changes`. The option also applies to the run's TEAM workers. Read-only and chat runs can succeed without file changes.

TEAM runs can execute independent workers concurrently. The global default is two workers across the projects that share an Oksoko state directory. Each project inherits the global cap unless it sets its own cap. The lower cap applies. Each configured account quota pool allows one active worker attempt by default, including attempts made during failover. All three settings accept integers from 1 to 8.

```bash
oksoko config --max-parallel-workers 2 --max-parallel-workers-per-pool 1
oksoko --project /path/to/project config --project-max-parallel-workers 1
oksoko --project /path/to/project config --project-max-parallel-workers default
```

The director receives results in delegation order. In parallel mode, a worker failure leaves siblings free to finish, and required workers still gate director execution. Canceling the parent stops its running worker process groups and skips pending workers. Every attempt rechecks quota before launch. Set the global worker cap to `1` for legacy sequential dispatch, which stops at the first worker result that gates the director.

Claude and Codex can serve as Director or Worker. When automatic failover is enabled, an eligible Codex run may take over from Claude and an eligible Claude run may take over from Codex. The side-effect, quota and billing gates still apply.

The opt-in `offline-process` pilot runs a bundled peer through managed dispatch and returns a fixed result without contacting a provider. See the [offline process pilot setup and commands](ADAPTER_SDK.md#7-offline-process-pilot).

### Compare managed options with Arena

Run these commands as the local owner in a registered project, or put `--project PATH` before the command. Arena and Warm Codex require `--confirm` because they use real provider quota. Both default to `chat_only`. Use `--scope read_only` for project inspection. Both reject writes, use normal-priority managed admission for each request, and disable retries and provider failover. The default per-request timeout is 120 seconds. Ordinary `oksoko run` jobs never start these workflows.

```bash
oksoko arena "Give two ways to prevent duplicate deliveries" \
  --candidate codex@gpt-5.4:high --baseline claude \
  --require "idempotency" --require "receipt" --seed 42 --confirm --json
```

Choose one to four `--candidate` options and one distinct `--baseline`. An option is a profile, `profile@model` or `profile@model:effort`. Each invocation requests one fresh answer per option. All receive the same task and literal, case-sensitive requirements. The evaluator sees only each bounded, redacted answer and passes it if it contains every required string. The report numbers the requirements in command-line order. Factual accuracy still needs review. The optional seed reproduces label assignment and request order for the same roster.

The anonymous report includes elapsed seconds, reported token usage (`null` when unavailable), execution status, acceptance and head-to-head results. The winner and leaders refer to candidates. The baseline is scored separately against each candidate. The report omits prompts, answers and the profile mapping. Local managed task history still identifies each worker. A complete comparison exits 0 even when an answer misses a requirement. A blocked, missing or failed attempt makes the comparison incomplete and exits 1.

### Send two requests to a warm Codex session

```bash
oksoko warm-codex "List three release risks" "Rank those risks by impact" \
  --profile codex --idempotency-key release-review-01 --idle-ttl 60 --confirm --json
```

If the platform lacks nonblocking pipe support, `warm-codex` stops before provider checks or turn receipts. Use an allowed, enabled native Codex profile with a verified ChatGPT subscription. Both turns share a single live app-server process and thread. Each turn rechecks project and profile registration, account identity, billing, quota and sandbox policy. Separate metadata probes may run. The server must confirm read-only access, no sandbox network access and no interactive approvals. The command refuses projects requiring the additional OS read-only sandbox because this transport cannot supply it.

The idle limit defaults to 60 seconds and accepts positive values up to 3600 seconds. Expiry, a lost process, changed binding, refusal or uncertain outcome stops the pair. The pool closes on exit. A unique key identifies the entire pair across CLI restarts. Once a receipt exists, repeating the key is blocked. Check the returned receipt states and review any `outcome_unknown` before considering another submission. A new key requests fresh work.

### Simulate metered spending offline

```bash
oksoko spend simulate "café" --task example --idempotency-key example-01 \
  --unit-price 0.01 --task-cap 0.05 --day-cap 0.50 --project-cap 2 --json
```

This local simulation reserves one unit per UTF-8 byte and settles one unit per Unicode code point. The example reserves 0.05 and settles 0.04. Amounts use a single simulated currency with up to nine decimal places. All three caps default to zero on every invocation. A positive reservation must fit the cumulative task, project UTC-day and lifetime project limits before the meter runs. A refusal exits 1 without metering.

The private ledger lives under the Oksoko data directory in `simulated-spend/spend.db`. It stores digests of the request and identifiers. Concurrent or later calls with the same project, key, task, text and price share one settlement. Repeats return the original amounts with `replayed` set to true. Changing the request under that key fails. This command never contacts a provider, charges subscription usage, changes billing approvals or enables paid calls.

### Antigravity

Install the native `agy` CLI (the headless interface is based on 1.5.20), sign in to an Antigravity subscription, and add `agy` to the project's provider allowlist. The project needs a Git checkout with at least one commit. The allowlist opts the project into automatic selection and makes Antigravity eligible for failover, handover, and resume of work it may take under the project's existing policies. You can also pin a run or name a worker.

```bash
oksoko config --agy-model gemini-4-neon
oksoko run --agent agy --mode solo --scope workspace_write "Fix the failing test in an isolated worktree"
oksoko run --agent claude --mode team --scope workspace_write --delegate 'agy:Fix the failing test' "Fix it together"
oksoko quota
```

Oksoko strips API-key, endpoint and Google cloud credential environment variables. Before each launch, it requires successful headless `/usage` and `/credits` responses from the native CLI and sets `useG1Credits` to false for the prompt. API-key and unverified sessions are blocked. For a positive credit balance, the owner must run `oksoko agents billing-ack agy --confirm`. This acknowledgement binds to the Oksoko auth profile and executable context for up to 24 hours. Antigravity exposes no account ID for verifying account continuity. Revoke the acknowledgement with `--revoke` before switching the native account within the same profile. Oksoko does not read Antigravity credentials. The automated checks use synthetic provider output and verify the requested CLI settings. Effective native billing and overage behavior still require live verification.

Antigravity runs from an isolated worktree based on committed files. Oksoko gives Antigravity read-only and chat-only work only if `os_readonly_sandbox` is on, because plan mode does not reliably stop a profile that runs tools without asking from writing outside the worktree ([Known Limitations](../KNOWN_LIMITATIONS.md)). Without the setting, automatic selection and failover choose another allowed agent, and a run with `--agent agy` is refused with a message. Read-only uses plan mode and rejects prompts beginning with a slash after whitespace. A change in that worktree fails the task and retains the checkout for review. Workspace writes use accept-edits mode with slash expansion disabled and produce a verified deliverable for explicit application. Antigravity refuses project customization paths such as `.agents`, `.gemini`, `.agy`, or `.mcp.json`. The CLI can report a project settings blocker without a path. An empty, owner-controlled settings directory above the project is allowed and rechecked before launch. Plain rule files such as `AGENTS.md` and `GEMINI.md` are allowed.

`oksoko config --agy-model NAME` sets the model Oksoko passes to `agy --model`. A model that matches exactly one `/usage` group uses that group's active 5-hour and weekly windows for routing and reserves. An exhausted group is ineligible until it resets. `oksoko config --agy-model default` lets the CLI choose. With `default`, Oksoko omits the model flag and uses the lowest remaining capacity across the reported usage groups when available. Capacity stays unknown when there is no usable reading or a named model has no unique group match. A run's `--model` overrides the global setting for its director. `oksoko quota` reports each group as a separate pool per Antigravity auth profile, for example `agy:default:Gemini Models` and `agy:agy-2:Gemini Models`.

A resumed or handed-over task starts a fresh Antigravity turn with the Oksoko checkpoint. MCP director registration remains unavailable, also for named Antigravity profiles.

A second Antigravity account is a named auth profile such as `agy-2`. `agy` has no configuration-directory variable, so the profile's config root is the `HOME` the CLI runs with. The account's state then lives under `<root>/.gemini`. Log in once with the CLI's own flow, then register the root:

```bash
mkdir -m 700 ~/agy-2
HOME=~/agy-2 agy            # official login for the second account
oksoko agents profile-add agy-2 --provider agy --config-root ~/agy-2 --label "Second Google account" --confirm
oksoko config --allow claude,codex,agy,agy-2
oksoko run --agent agy-2 --mode solo --scope workspace_write "Fix the failing test with the second account"
```

The example above signs in directly with the native `agy` CLI. If it asks for a return code, enter the code in that CLI session. For a profile already registered with Oksoko, you can instead choose **One-click Sign In ↗** on its account in the paired Panel.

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

For a task timeline, use `oksoko trace <task-id>`. Use `oksoko logs` for
the event journal and its export and prune commands.

Trace shows the director and TEAM worker lanes,
attempts, checkpoints, and journal entries in chronological order. Add
`--json` for structured output, or use `oksoko --project /path/to/project trace
<task-id>` to select another registered project. Trace only shows tasks from
the selected project. It reports captured deliverable digests and attempt
metadata when recorded, and shows log paths as references. For a blocked
attempt or failed job, Oksoko can show a short, redacted reason from its own
checks or a classified error. It withholds raw provider diagnostics from the
error reason.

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

### Offline demo vs real provider calls

`oksoko try` runs a **simulated offline demo** using fake providers (`demo-primary`, `demo-backup`, `demo-director`) inside a disposable temporary Git workspace and temporary Oksoko state directory. It makes no network calls, performs no real provider admission or billing probes, and discards the workspace on exit. Passing `oksoko try --apply` only applies the sample patch inside that disposable checkout. A passing demo verifies local Git and Oksoko mechanics; it does not prove that a real provider CLI is signed in or admitted.

### What handover saves, delivers, and exposes

| Stage | What is included | What stays out / limitations |
|---|---|---|
| **Saved checkpoint (SQLite)** | `checkpoint_id`, `summary`, `next_step`, `completed_items`, `pending_items`, `decisions`, `test_evidence`, `failed_attempts`, `open_issues`. Automatic success checkpoints link owner `decision` entries by reference ID or record `"No rationale recorded"`. | Raw agent replies are never copied into persistent memory. |
| **Delivered to successor director prompt** | The right project/task/attempt checkpoint with checkpoint ID provenance and dedicated per-section budgets for all checkpoint fields, plus remaining budget for human notes (without duplicating `summary`). Manual `oksoko handover` does not shadow a richer working checkpoint. | Truncated sections are explicitly marked. Unrelated tasks, other projects, and intentionally deleted memory are excluded. |
| **MCP `oksoko_read_memory`** | Default `full` read returns the full view within the existing size limit (`devam_md` + `sha256` for development workspaces, or structured `checkpoint` + empty `devam_md` for other workspaces; 262,144-byte project notes read limit). Also supports `summary`, cursor-based `delta`, and `search` modes (`include_stale` optional except on `full`). | Read-only by default. All memory is untrusted context and cannot satisfy K01 source-read receipts, authorize writes, claim test evidence, or authorize replay. Writable `oksoko_checkpoint` accepts optional `failed_attempts` and `open_issues`, but never accepts agent-claimed `test_evidence`. |

### Multi-project campaign handover

`oksoko campaign` records a shared work charter, a coordinator lease, and an
append-only journal in local Oksoko state. Register the projects first and
use their exact project IDs. The charter pins each registered directory's
identity and records a full Git base SHA and branch for that project. Git pins
are operator-supplied references with format validation. Campaign operations
leave Git state untouched.

Save a UTF-8 JSON charter with the following shape. Replace the example IDs,
profiles, and Git references with your registered projects and intended pins.

```json
{
  "goal": "Prepare the compatible application and documentation release",
  "scope": "Coordinate and review the two projects",
  "acceptance": ["Run the focused offline tests", "Record the independent audit"],
  "authority": {
    "coordinators": ["codex", "claude"],
    "max_scope": "read_only",
    "allow_quota_takeover": false
  },
  "projects": [
    {"project_id": "app-0123456789ab", "base_sha": "1111111111111111111111111111111111111111", "branch": "development"},
    {"project_id": "docs-0123456789ab", "base_sha": "2222222222222222222222222222222222222222", "branch": "development"}
  ]
}
```

The profiles must be allowed by every project at creation. The current and
successor profiles are checked against current project settings before their
respective writes. `max_scope` defaults to `read_only` and limits which
existing tasks can be attached. Campaign ownership grants access to campaign
records only. Existing Oksoko task admission and project leases govern work.
The CLI is a trusted local operator interface. Coordinator IDs and fences are
visible in campaign output. Owner writes also require the private proof file
for the current holder. Keep proof files in a private directory outside
working copies and give each incoming holder its own file. On POSIX the CLI
creates files with mode `0600` in a directory owned by the current user with no
group or other access. `--holder-file` takes the path. The CLI stores only a
digest in the state database and keeps the proof out of its output. Managed
workers cannot use the campaign control commands.

```bash
mkdir -m 700 "$HOME/.campaign-holders"
holder_a="$HOME/.campaign-holders/release-a"
holder_b="$HOME/.campaign-holders/release-b"
oksoko campaign create release --charter charter.json --owner director-a --profile codex \
  --holder-file "$holder_a"
oksoko campaign show release
oksoko campaign renew release --owner director-a --fence 1 --holder-file "$holder_a"
oksoko campaign checkpoint release --owner director-a --fence 1 \
  --holder-file "$holder_a" \
  --kind worker --project-id app-0123456789ab --task-id "$task_id" --summary 'Review already assigned'
oksoko campaign checkpoint release --owner director-a --fence 1 \
  --holder-file "$holder_a" \
  --kind test --project-id app-0123456789ab --summary 'Focused offline tests passed'
oksoko campaign reconcile release --owner director-a --fence 1 --holder-file "$holder_a"
```

Use `decision`, `test`, and `audit` checkpoints to record rationale, test
results, and review findings. A `candidate` checkpoint requires `--project-id`
and `--candidate-sha`. Repeat `--evidence SEQUENCE` to reference relevant test
or audit entries from the same charter version. A candidate is a proposal for
review. Use `show --after SEQUENCE` to page through the journal. Global
`--project PATH`, when supplied, requires that the selected registry entry
belongs to the campaign.

Reconciliation observes tasks explicitly attached through a `worker`
checkpoint. It records task status, worker report references, launch and
completion flags, and verified exit receipt metadata. Completion depends on
verified task state in SQLite. A spool receipt alone supplies process exit
evidence. Missing, mismatched, or unbound receipts are visible as diagnostics.
Use existing task commands to review and act on execution state.

For a manual transfer, the successor first creates a private proof file.
They give its `successor_proof_digest` to the current holder over a trusted
channel and retain the file for takeover. The current holder nominates the
exact successor, profile, and digest. Use the returned journal `sequence` as
the offer. The offer expires with the current lease. A later nomination,
withdrawal, or charter revision also invalidates it. Reissue offers created
before successor proof binding was introduced.

```bash
oksoko campaign prepare-holder --holder-file "$holder_b"
oksoko campaign nominate release --owner director-a --fence 1 \
  --holder-file "$holder_a" --successor-proof-digest "$digest" \
  --target director-b --profile claude --mode manual --reason 'Shift handover' --confirm
oksoko campaign check-takeover release --owner director-a --fence 1 \
  --target director-b --profile claude --mode manual --offer "$offer"
oksoko campaign takeover release --owner director-a --fence 1 \
  --holder-file "$holder_b" \
  --target director-b --profile claude --mode manual --offer "$offer" --reason 'Accepted' --confirm
```

Quota takeover uses the same flow with `--mode quota`. It requires charter
opt-in, enabled quota failover across the campaign, an enabled target
registration, and fresh observations bound to both current profiles. It
requires quota pressure on the source and capacity above each project's
thresholds on a distinct account and canonical quota pool. Claude readings
must identify the provider account through a verified account ID. An active
status-line exhaustion lasts until its window resets or the evidence expires.
With file-backed named profiles, refresh the cached observations after changing
the global configuration because the cached measurements carry no auth-root
identity. Oksoko resolves file-backed registrations and quota policy from the
same current configuration snapshot and rechecks them with cached evidence
inside the takeover transaction. A removed profile is ineligible immediately.
`check-takeover` previews eligibility without proof. A successful takeover verifies the prepared
proof, advances the fence, binds the new holder and saves reconciliation
evidence in one transaction. If task evidence changes while its spool is being
read, retry to collect a fresh observation.

After a crash, use `show` to recover the last committed owner and fence. Once
the lease expires, an operator can check and confirm `--mode recovery` with
those values and an allowed successor profile. Recovery can reuse the same
logical coordinator ID. It takes no offer. The lease defaults to 15 minutes
and can be renewed while live. Recovery clears any outstanding offer. Use
recovery after expiry if the old proof file was lost or the campaign predates
holder proofs. `create`, `prepare-holder`, and `takeover --mode recovery` each
require a new proof file path. Manual and quota takeovers use the existing
prepared file. If a command fails after creating its file, confirm ownership
with `show` before removing an unused file or retrying with a fresh path. Use
the new fence and holder file for subsequent writes.
`revise --charter FILE --confirm` appends a new charter version and advances
the fence for the current holder. Revisions keep project
pins fixed and can narrow authority. Start a separate campaign for different
project pins or broader authority.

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

For assisted setup, tell the assistant which clients and projects to use. It can run these checks and explain proposed changes in chat.

For several registered projects, preview the entry with `oksoko integrate --dry-run --multi-project`. The client starts `oksoko mcp-serve --multi-project` in read-only mode by default. If the target is ambiguous, call `oksoko_projects` and ask the user to select a canonical path. Pass that path as `project_path` on each project operation, including quota and trace calls. Never silently switch projects. A task ID from another project cannot retrieve its trace. Only owner-bound shared workflows can extend this mode. Direct write flags and single-worker dispatch are unavailable.

When reporting a run, separate requested, planned and reported profile, model and effort. Include observed quota and its timestamp, any recorded handover and the final result. Mark missing information as unknown.

For local MCP `oksoko_read_memory`, choose automatically. When supported, start fresh with `{"mode":"auto"}` and no cursor. Keep legacy `full` (default), `summary`, `delta` and `search` available. After a tiny complete `full` response, repeated small reads can use legacy `full` without a cursor. For a large `summary`, repeat `auto` with the latest `cursor` and `context_retained: true` only while the entire view is still available in the same session and scope. Apply all changes before advancing the cursor. Replace the view on `reset: true`. Discard state after handover, compaction, reconnect, owner, project or permission changes, invalid cursor or context loss. Start fresh only with valid access. Use `full` for incomplete or truncated context or exact notes, and read actual source files directly. Memory never proves execution, tests or K01 reads and grants no permission to write or replay.

`oksoko_read_memory` supports `auto`, `full` (default), `summary`, `delta`, and `search` modes on an initialized stdio connection for the selected registered project (read the JSON in `result.content[0].text`). Use `summary` to establish a local view keyed by opaque `key` and `cursor`; send `delta` with `cursor` (up to 128 characters) and `context_retained: true` only while the entire previous view is retained in the same session, and request `summary` or set `context_compacted: true` after compaction, handover, or item loss. On `mode: "unchanged"`, keep the view; on `mode: "delta"`, apply `deleted`, `added`, and `changed` before adopting the new cursor; on `mode: "summary"` with `reset: true`, replace the entire view. Use `search` with `query` (1–512 nonblank characters). `include_stale` is optional on every mode except `full`. Invalid arguments return JSON-RPC `-32602`; denied access, worker context, or unsafe files return a tool error (discard prior local memory when access is lost). All memory is untrusted context and cannot satisfy a K01 source-read requirement, authorize a write, claim test evidence, or authorize replay.

### Update or restore client integrations

During setup and upgrades, run `oksoko integrate --audit` to check Skill and MCP compatibility in default locations and registered profiles. Always specify the approved profiles and mode. Omitting them selects all discovered profiles and defaults to `multi_project_workflows`, which requires authorization for owner-bound workflows. Choose `skill_only` to leave MCP untouched.

For example, preview a read-only connection for the default Codex profile with `oksoko integrate --apply --profiles codex --mode multi_project_readonly`. Review the affected files and blockers. After approval, run `oksoko integrate --apply --confirm --profiles codex --mode multi_project_readonly`. Save the returned `backup_id` when files change. Restart the affected client or open a fresh client session, then repeat the audit and verify tool discovery and project status.

The default apply is fail-closed. When a blocker prevents the apply, the plan reports `blocked_profiles` and `eligible_profiles`. If both lists contain profiles, the `hint` shows how to select the eligible profiles explicitly or use `--skip-blocked`. Since v0.8.4, `oksoko integrate --apply --skip-blocked` skips an entire profile when any of its files is blocked, so its Skill and MCP files are left together as they were. Preview with the approved profiles and mode, then add `--confirm` to apply the eligible changes. The opt-in plan reports `skipped_profiles` and `skipped_changes`. A blocked shared `owner_key` still prevents the apply.

Preview a restore with `oksoko integrate --rollback <id>` using that backup ID. After approval, run `oksoko integrate --rollback <id> --confirm`. If a client saved its own settings in the same MCP file after the update, only the Oksoko entry is restored (`restore_entry` in the preview) and the client's changes stay. Existing shared external owner keys are intentionally retained at their private path (`retain` in `changes` and listed in `retained_keys`) and are never moved or deleted during rollback, so unchanged or concurrent references remain valid. Recognized active references or a missing/changed Oksoko entry, Skill, or owner key still stop the rollback. Review the differences.

During rollback a Skill or MCP path can briefly be absent. Oksoko keeps the displaced file as `retained-*` in the private `integration-backups/<id>` directory, or in `.oksoko-rollback-<id>` beside the client file on a different filesystem. This preserves writes through open file handles. If a conflict or interruption leaves a `pending-*` file, the CLI reports its path and blocks retries. Stop the client, preserve both versions, reconcile the client file, then move the pending file to a private archive and preview again.

### Recover a replaced project directory (ENV1)

If a checkout was replaced at its registered path, run `oksoko --project /path/to/project rebind` for a read-only preview. Verify the project ID, path, old and new identities and history counts. `waiting_tasks_count` is the number of tasks that `resume` would run in the new directory. `running_tasks_count` is the number of tasks recorded as running. If their process is gone, confirming the rebind makes them ready to resume or marks them for review. `reserved_jobs_count` is the number of reserved External Director jobs that were not started; confirming the rebind cancels them. Resolve any blockers first. `panel_job`, `work_job` (a shared job) and `telegram_job` mean that such a job of the project waits, is paused for quota or runs. `work_job` also stands for a shared job that was interrupted or whose last step Oksoko still has to verify. Start the Panel, which continues or ends it. `external_job` means that an External Director job runs, and `chat_job` that a chat is being answered, also in another project. Wait for it or cancel it. `active_lease` means that a running process holds the project. The lease of a process that is gone does not count, and confirming releases it. Only if `can_rebind` is true and the user confirms the replacement belongs to this project, run `oksoko --project /path/to/project rebind --confirm`. The identity change and audit event commit together. The project ID, tasks, checkpoints and uncommitted changes remain intact. Repeat the preview to verify `ok`.

If a registered directory was deleted, `oksoko forget PROJECT_ID --confirm` archives its registration. It first releases leases whose owner process is gone, and cancels External Director jobs that were only reserved. Jobs that block it have the same names as above, but an interrupted shared job does not block it. `lease` means that a running process holds the project. `queued_task`, `running_task`, `leased_task`, `paused_quota_task` and `blocked_task` stand for tasks that run or wait, `deliverable` for a pending delivery, and `unverified_deliverable` for one whose captured files cannot be verified. A `work_job` that carries chat history blocks `forget` of every project, because that text can belong to it. Cancel any remaining queued, quota-paused or blocked task with `oksoko --project /path/to/project cancel TASK_ID`, which also works after the directory is gone or replaced. `retained_checkout` means that a write task needs review, failed or was canceled, and that its changes, if there are any, exist only in the listed checkout. Save what you need from it and remove it with `git worktree remove`, or add `--discard-deliverables` to archive the project and leave the checkout where it is. That option also discards pending deliveries. If checkouts remain, `forget` reports their directory.

An apply that was interrupted while it changed files leaves a journal in the Git directory of its checkout, and `forget` and `rebind` wait until you complete it there with `oksoko deliverables apply`. If that checkout no longer exists, `oksoko forget PROJECT_ID --confirm --abandon-restore` gives the restore up and archives the project. Then register the directory again with `oksoko init`. Use the option only if the original checkout is gone, because a journal that still exists elsewhere cannot be completed afterwards. It is refused while the registered directory contains a journal, also when its files are complete and only the entry in the database is missing. In that case, repeat `oksoko deliverables apply` there. It is also refused while the directory is still at the registered path and only the journal cannot be found, for example because the `.git` directory was moved away. Put the `.git` directory back, or move or rename the project directory if the restore no longer needs anything in it. If the project was a subdirectory and only that is gone, the journal is still in the Git directory of the checkout. `forget` then names it. Move it to another place first, because it holds the original files. The option does not bypass the other blockers.

### External Director preview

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
Finished jobs also carry their redacted answer.

For Antigravity CLI, use the preview's `mcpServers.oksoko` entry in the
intended profile's MCP configuration. The native `agy mcp add` command is
another registration path. Pass its environment flags before the server name
and preserve the preview's program and argument order. `agy mcp list` checks
the registration. An ACP host can also supply the local stdio server at
session creation. See the [Antigravity MCP configuration guide](https://antigravity.google/docs/cli/mcp/)
and [Antigravity ACP reference](https://antigravity.google/docs/cli/acp/).

### Add the Oksoko skill to an originating client

In the Panel, open **Settings → Integrations**. Choose a supported client
to preview, apply, or remove its Oksoko Skill or MCP configuration. Select a
registered project for the read-only MCP entry and check the preview before
applying it.

For manual installation, copy the [Oksoko skill directory](../skills/oksoko) into the intended
originating client's personal skills folder. Keep the directory name `oksoko`.
Use the personal folder for projects that Oksoko also runs through its
managed providers, because those adapters check project customization paths.

| Client | Personal destination |
|---|---|
| Claude Code | `~/.claude/skills/oksoko/` · [Claude Code skills](https://code.claude.com/docs/en/skills) |
| Codex | `~/.codex/skills/oksoko/` (Panel default, discovered by Codex 0.179.0) or `~/.agents/skills/oksoko/` · [Codex skill locations](https://learn.chatgpt.com/docs/build-skills) |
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
set it to the absolute directory containing the projects in the queue runner.
Only multi-project workflow entries carry it, so use `--multi-project` in the
integration preview, or start the client with this variable set.

For Autopilot, submit with `--run-at` and a time that includes a UTC offset.
Present the returned schedule and approval digest to the operator. After
explicit approval, pass that digest to `oksoko work approve JOB_ID --digest DIGEST`
or the matching MCP tool. The runner observes the schedule when it is active.

### Follow a workflow across sessions

For a standalone request such as `Add 8 and 15. Return only the result.`, AUTO can ask one agent and check the answer locally. A wrong or empty answer fails. Keep existing plans, files, prior context and explicit reviews on their managed paths.

Read `reported_tokens` and `reported_cache` for each acknowledged attempt. Codex cache reads are included in input. Separate reads and writes from Claude are additional counters. Missing evidence stays unknown. Reopening a receipt does not consume another turn. Account quota windows can include other jobs.

Use `work submit --mode auto --effort low "Summarize the supplied notes"` with a supported effort. You can also pass `--model`. The MCP submission fields are `model` and `effort`. Omit them to allow automatic selection. A simple summary can use one author. For multi-step requests, dependent steps receive verified prior results. An invalid plan stops the job. Claude Code can choose a different model in plan mode.

Keep the returned job ID. Use `work status JOB_ID --follow 20 --attribution` for a bounded wait. Confirm the original project and owner. On reconnect, `work missed` separates terminal results in `jobs` from `attention`. If a job waits, `wait_reason` says why. `review_summary` separates the answer from missing or failed reviews. If the runner stopped during a read-only step, `work resume JOB_ID` shows what was interrupted and what is finished, and `--confirm` restarts only this step. Use `work ack JOB_ID` only after delivering a terminal result. MCP clients use `oksoko_work_status` with `follow_seconds`, `oksoko_work_missed` and `oksoko_work_ack`. Missing provider measurements remain unknown. A quota change can include other work on the account.

To bound a scheduled Autopilot run, add `--max-steps 3 --max-duration 300 --max-repairs 1 --verification both` to the submission. The MCP equivalents are fields in `autopilot`, with `max_duration_seconds` for duration. Both checks require an eligible independent reviewer in addition to deterministic validation. Optional `--max-tokens` and `--max-quota-points` are stop thresholds checked between calls using observed usage. They cannot cap an in-flight provider response. Missing measurements stop the job. Account changes cannot establish per-task quota usage, so a quota-point limit stops after the first unmeasured attempt. No command or write permission is granted. The original schedule behavior remains available by omitting these options.

### Run a project council

From a registered project, run a read-only review or add `--fix` to prepare a change for approval.

```bash
oksoko council run "Review the retry logic for duplicate writes"
oksoko council run "Review and fix duplicate writes" --project /path/to/project \
  --members claude@sonnet:high,codex@default:highest,agy --chair claude --auditor codex --fix --timeout 600 --json
oksoko council run "Review retry behavior" --members codex@default:highest,claude@sonnet:high --rounds 2
oksoko council status ID --project /path/to/project --json
oksoko council show ID --project /path/to/project
oksoko council retry ID --project /path/to/project
```

Use `profile`, `profile@model`, or `profile@model:effort` in `--members`, `--chair`, and `--auditor` (`:highest` requests the highest supported effort; explicit effort values fail pre-launch if unsupported). Per-run selections do not modify persistent global or profile config. `council status ID --json` records requested, planned, sent, and runtime-verified model/effort (`UNKNOWN` when unverified), deduplicated quota pools, source-qualified finding tracking (`finding_tracking`, `missing_findings`, `unresolved_loss`), and distinct failure codes (`spawn_error`, `timeout`, `nonzero_exit`, `eligibility_denied`, `parse_error`, `missing_report`, `truncated_output`, `quota_wait`, `cancelled`). Use `oksoko council retry ID` to retry eligible failed or skipped reviewers and resume planned Round 2 work. Completed reports are preserved, and a changed report set can invalidate the prior synthesis. `oksoko council retry ID --retry-held <member>` is an explicit operator opt-in that re-runs a held member's safe read-only Round 2 missing evaluations, or the review of a Round 1 member with unverified source readings; without it, `held` protection stays intact. `oksoko quota history` reads at most 10,000 rows from the local history and shows the latest 100 project attempts. To diagnose why a profile was skipped or failed, combine `oksoko council status ID --json`, `oksoko route explain --json`, `oksoko agents inspect NAME --json`, `oksoko logs --limit 30`, and `oksoko trace TASK_ID --json`.

By default, every automatically routable project agent with fresh capacity above its reserve reviews the brief. Use `--members` to name reviewers explicitly, including an explicit-selection agent. Named agents still pass the project's allowlist, quota, billing and provider checks. Each task stays with its assigned agent. The summary records skipped agents and their reasons. Synthesis requires reports from at least two distinct agent families with separate quota pools. The chair can be a reviewer. If you omit `--chair`, the first reviewer able to synthesize the reports produces numbered findings with severity.

With `--fix`, the council requires a clean Git checkout. After acquiring the project lease it records the commit SHA as `base_commit` in the summary. Each reviewer, the chair, the writer and the auditor get separate worktrees at that commit. One reviewer makes the fixes. Before audit, the council checks that the verified delivery manifest names the same commit. A mismatch stops the run and leaves the delivery available for manual review.

An auditor from a different agent family and quota pool reviews the verified diff read-only. By default the auditor comes from the successful reviewers. `--auditor` can also select another allowed agent. If the chair or auditor refuses the request under its safety policy or exhausts its quota after producing a result, the council stops without assigning the phase to another provider. The summary records the provider and task ID in `skipped`. For quota after a result, the entry includes `replay_blocked_reason: quota_after_result` and the task stays in `needs_review`. Any captured writer delivery remains available for review. The command runs sequentially, and `--timeout` applies to each agent task.

Use the ID from the run with `status` for progress or `show` for the reports, findings and audit. All three commands accept `--json`. The summary contains the directory under `state/councils/<project-id>/<id>/` and the `deliverable_task_ids`, including captures awaiting a manual audit. A completed fix stays in `needs_review`. In the registered project, run `oksoko deliverables inspect TASK_ID`, review the patch with `oksoko deliverables preview TASK_ID`, then use the digest-bound apply command below if you approve.

## 6. Manual Quota Recovery & Deliverable Application
```bash
# Explicitly recover a runtime-exhausted provider without live telemetry (requires --confirm)
oksoko quota recover claude --confirm --reason "Verified plan window reset"

# List, inspect, and apply or reject verified write-worker deliverables
oksoko deliverables list
oksoko deliverables inspect <task-id>
oksoko deliverables apply <task-id> --confirm --expect-manifest-sha256 <approved-hex>
oksoko deliverables discard <task-id> --confirm --expect-manifest-sha256 <reviewed-hex>
```

Apply requires `--confirm` and the approved `manifest_sha256` from `deliverables inspect` (64 lowercase hexadecimal characters). An approved digest can be applied once per project and task, even if the affected files are later restored to their base contents. The preview warns about unrelated staged changes. They do not block apply. Changes that overlap delivery paths can block it.

Oksoko keeps isolated project checkouts and branches, including those of read-only runs, councils with `Source files:` and patch comparison candidates. `oksoko status` shows their directory, count, size and which may be in use. See [known limitations](../KNOWN_LIMITATIONS.md) for how to remove old copies.

When a writer in an isolated worktree runs out of time, Oksoko captures its changes once the process has stopped. The task stays in `needs_review`, and `list`, `inspect` and the panel mark the delivery as unfinished (`"unfinished": true`). Review it closely, then apply or reject it as usual. This does not cover the writer of `council --fix` or of a patch comparison: their changes stay in the kept worktree without a delivery.

To reject a pending delivery, use `deliverables discard` with `--confirm` and the reviewed `manifest_sha256`, or **Reject** in the panel preview. A rejected delivery leaves the pending list and cannot be applied afterwards. The project checkout, the captured files and the task record stay unchanged. Oksoko refuses to reject a delivery that is already applied, is being applied, or has changed since the review. The panel uses `POST /api/projects/<id>/deliverables/<task-id>/discard` with `{"confirm": true, "manifest_sha256": "<hex>"}`.

Successful write workers report a test outcome to the TEAM director as `passed`, `failed`, `not_run`, or `unknown`. Oksoko keeps this worker-reported status with its execution diagnostics so the director can read it after a restart. Test verification requires running the checks on the delivered changes.

### Completed restore backups

Applying a deliverable can retain original files in a private restore backup.
Use the Git checkout root even if the registered project is a subdirectory.

```bash
oksoko restore-backups --root /path/to/checkout --json
oksoko restore-backups --root /path/to/checkout --remove BACKUP_NAME --confirm
```

The list shows names and sizes for completed backups and directories left by an
interrupted apply (`cleanup-…`, the older `cleanup` name, and `retired-…`). Oksoko
leaves set-aside journals in place when it cannot attribute them to the current
apply. The command lists `retired-…` directories but cannot remove them. The next
apply from the same installation finishes the rollback. Use `--remove NAME --confirm`
to delete other backups permanently. Repeat `--remove` to select several names.
Active recovery journals stay in place.

### Saved fleets and patch comparison

```bash
oksoko agents fleet-save review --member codex@MODEL:EFFORT --member claude
oksoko agents fleet-list --json
oksoko agents fleet-preview review --json
oksoko deliverables compare --fleet review --prompt "Implement the issue" --json
oksoko agents fleet-remove review
```

Members use a registered adapter or auth profile name, with optional model and effort.
The preview checks each member against project admission rules and cached quota. Use
`fleet-preview --probe` to query live quota without saving those observations.

Run comparisons from a clean development checkout. Use a fleet or repeat
`--candidate SPEC` for at least two candidates. Each worker starts from the same
commit in its own worktree. The response lists the task ID, manifest digest, diff
statistics, and the candidate checkout (`kept_checkout`) for each captured patch.
The `--checks` option is switched off in this version. Review a candidate with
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

`SMART_ROUTING` is the clean factory default for new installations and new projects; existing explicit policies remain unchanged. Use `oksoko config --global-routing-policy POLICY` to set the default policy for new projects, and `oksoko config --routing-policy POLICY` to set the current project's policy. Under `SMART_ROUTING`, direct CLI and TEAM runs use the same verified-history rule as `AUTO` for compatible models and efforts per role, while explicit flags and saved project preferences take precedence. When fewer than 3 comparable verified outcomes exist in the last 60 days, routing falls back to quota and supported difficulty-based effort; planned and reported selections remain distinct. `MAX_QUOTA` ranks eligible providers by usable quota. `SUBSCRIPTION_ONLY` admits subscription providers, `FREE_ONLY` admits free and local providers, and `LOCAL_ONLY` admits local providers. `AUTO` ranks eligible subscription, free, and local providers by quota. `MAX_QUALITY` uses comparable verified outcomes for the same work category, role, model, and effort when available, with quota ranking as the fallback. Project permissions, billing checks, and quota reserves apply to every policy.

After reviewing a direct run, use `oksoko verdict TASK_ID pass --confirm` in the project directory. Use `fail` if the result was unsatisfactory. Only the local owner can record a verdict. Review the TEAM director and each worker separately using `task_id` and `worker_results[].task_id` from `oksoko --json run`. A successful exit alone earns no credit. Oksoko binds the review to the recorded completed attempt. The latest verdict replaces the previous one, and a TEAM job counts once per selection.

Routing compares only the same work kind, role and effective permission scope. In a TEAM write, the director runs with `read_only` and the editing worker with `workspace_write`. Shared chat outcomes count only for `chat_only`. With fewer than three distinct verified jobs in 60 days, routing uses quota and supported difficulty-based effort.

Use `oksoko config --show` to inspect global settings (including `global_routing_policy` and `project_routing_policy`), or
`oksoko config --show --json` for structured output. The global provider
allowlist supplies defaults for new projects. Each existing project keeps
its own allowlist. The running Panel reloads file-backed runtime settings
when they change. New routing and admission checks use the updated values
without a restart.

Set global defaults with `--default-agents LIST`, `--provider-priority LIST`, `--timeout SECONDS`, and `--retries N`. Both lists are comma-separated. Set the proactive quota percentages with `--proactive-warn PCT`, `--proactive-soft-stop PCT`, and `--proactive-handover PCT`. Use these `oksoko config` options separately from project settings.

The `--timeout` option sets `default_timeout_seconds`. Standard adapters use it directly as the default hard timeout. Progress-aware adapters such as Codex also enforce an idle timeout and may cap the default hard timeout lower depending on permission scope and effort, never exceeding `default_timeout_seconds`. Verified progress resets the idle window, and the hard limit still caps the total runtime.

Quota reserves protect capacity for critical tasks. Provider holds and exhausted pools
block admission at every priority. The proactive quota warnings at 20% and 10%
usable capacity are advisory by default. The 10% warning uses the existing
`quota.proactive_soft_stop` event. At the default 5% handover threshold, Oksoko
attempts a checkpointed handover when an eligible peer is available.

Use `oksoko config --hard-quota-threshold PCT` on its own to set a global
admission threshold from 0 to 100. It blocks an account at or below the
threshold. A missing or stale percentage also blocks admission where the
check applies. Explicit runs on non-subscription adapters without percentage
telemetry, such as OpenCode or Ollama, can still pass this check. Provider
holds and billing checks still apply. Use
`oksoko config --hard-quota-threshold off` to disable the threshold.

`oksoko route explain --json` previews the initial director selection for the current project. Use `--policy`, `--mode`, `--scope`, `--model`, `--effort`, or `--prompt` to inspect a specific request. The read-only MCP tool `oksoko_route_explain` previews the same selection for its bound project. By default, the preview uses cached evidence and may report unverified billing. Run `oksoko route explain --probe` to refresh provider evidence. Probing can contact the providers but does not start a managed job. The CLI opens SQLite in read-only mode and can read committed state while the Panel is running, including changes in an existing WAL.

Use `oksoko --json paths` to inspect resolved locations without creating state. Review an uninstall plan with `scripts/uninstall.sh --purge-state --dry-run`.

`oksoko agents --json` reports billing evidence and acknowledgement state. Only use `oksoko agents billing-ack <provider> --confirm` after confirming subscription use and disabled overage for the verified account. Revoke it with `--revoke`. Known paid sessions (including API key, Console, Bedrock, Vertex, and Foundry) and unverified sessions remain blocked. See the Antigravity section for its profile-bound credit acknowledgement.

An acknowledgement expires after 24 hours. A failed authoritative status probe can clear the acknowledgement, even if the failure was temporary, whereas a project-scoped context block on one project leaves global acknowledgements intact for clean projects. Check that the account is reachable and still subscription-only before confirming again. A change in the account, profile, executable or inspected settings can also require a fresh acknowledgement.

Codex user sessions can keep active MCP servers in the user profile's `config.toml`. `NativeContext` validates the Oksoko entry and still rejects unsupported write options, project or system MCP overrides, and unsafe billing or hook settings fail-closed. Managed Codex workers launch with `-c mcp_servers={}`, disabling all user MCP servers. Claude has separate settings checks.

Managed Claude starts with `--setting-sources user --strict-mcp-config --mcp-config '{"mcpServers":{}}'`. Claude then loads neither project nor local settings files and no MCP servers, so a project may carry its own Claude setup:

- `.claude/settings.json` and `.claude/settings.local.json` are allowed, including hooks, permissions and a status line. Keys that pick credentials or billing still block (`env`, `apiKeyHelper`, `apiKey`, `primaryApiKey`, `awsAuthRefresh`, `awsCredentialExport`, `gcpAuthRefresh`, `otelHeadersHelper`, `forceLoginGatewayUrl`, `allowedProviders`, `modelOverrides`, or a non-subscription `forceLoginMethod`). The discovery probes run in the project without these flags. An unreadable settings file also blocks.
- `.claude/hooks/`, `.claude/launch.json`, `.claude/CLAUDE.md` and a project `.mcp.json` are allowed. Their contents are not loaded.
- `.claude/skills/`, `.claude/commands/` and `.claude/rules/` are allowed as instruction text. Each `SKILL.md`, command and rule file may only use the frontmatter keys `name`, `description`, `when_to_use`, `argument-hint`, `disable-model-invocation`, `user-invocable`, `version`, `license`, `metadata`, `paths` and `compatibility`. It must not contain shell injection (`` !`command` `` or a ```` ```! ```` block). Keys such as `allowed-tools`, `model` or `hooks` block. Commands and rules must be `.md` files.
- Anything else under `.claude` blocks, for example `agents/`, `output-styles/`, a symlink, or an unknown file.

User-level Claude settings, `~/.claude.json` and managed settings keep their existing checks.

Codex checks project and ancestor `.codex` directories. Antigravity checks `.agent`, `.agents`, `.gemini`, `.agy`, `.antigravity`, and `.mcp.json` as described above.

CLI and MCP status include `idempotency_key` and `requires_original_prompt`. Resume lists pending prompt reviews in the JSON `requires_original_prompt` array and exits with code 2 when review is required. Status and quota report `clock_skew_suspected` when relevant persisted observations appear more than five minutes ahead. When storage altered the prompt, automatic resume and idempotent resubmission remain blocked. Review attempts, effects and completed workers before taking any manual recovery action.

Keep the installed source and development checkout separate. Apply confirmed deliveries and run write-capable directors in the development checkout.

## 9. Telegram bot (optional)

The optional bot manages read-only and write jobs from your phone.

1. Create a dedicated bot with Telegram's @BotFather using `/newbot`.
2. Open **Settings → Telegram** in the Panel. Enter the token in the private token field and verify it. Keep it out of chat.
3. Scan the QR code or open the pairing link in Telegram. Then approve the displayed account in the Panel. Use the service controls to start the bot if needed.
4. To allow another private-chat member, start a new pairing in the same Panel section and approve that member. Mini App access is reserved for the owner.

Terminal operators can use `oksoko bot setup` for interactive owner setup
and `oksoko bot run` to start the bot. Use `oksoko --json bot status` to
check configuration and recent job status. `oksoko bot status` shows the PID when available. Status omits the token. List allowed Telegram user IDs with `oksoko bot member list`. Remove one with `oksoko bot member remove ID`.

Write plain sentences such as "oksoko'da README'yi incele". The bot recognises the project by name, folder or an alias from `telegram.json` (`"aliases": {"Project A": "/path/to/project-a"}`). It accepts common Turkish case and possessive endings with or without an apostrophe. The longest matching name wins, so `telegram-deneme` selects that project even if `telegram` is also registered. If projects tie for the longest match, the bot asks you to choose.

Use [Başlat · sadece oku] to start a read-only `oksoko run`. Results are redacted and size-capped, and local paths are shortened. "durum" lists jobs, and "#3 dur" or [Durdur] stops a job. Jobs for the same project queue. At most two jobs run at once.

To continue a job, reply to its result message with Telegram's reply. The bot shows a card for the same project, and the new job's prompt includes the earlier requests and answers of that thread (up to four, bounded in size), so any agent can pick it up. If you send a message without replying and it names no project, the project picker also offers the most recent answered job from the last six hours as [↩️ #N işinin devamı]. Long answers arrive as up to four messages.

You can also send a photo or document with a caption describing the request (photos and documents without a caption are not queued; voice, audio, video, animation and sticker messages remain unsupported). The confirmation card shows `📎 <filename>`. The bot downloads the attachment only after you tap a start button, refuses files whose size is missing or above the 20 MB Bot API limit, and stores it privately under `<state>/telegram/inbox/<job_id>/` (never inside a project checkout) before passing its read-only path to the job. The job becomes launchable after the attachment and its metadata are durable. Inbox directories are removed 24 hours after the job finishes (and stale or unknown directories are swept on startup).

A final answer can offer up to four files from the project's checkout. Tap a [📎 filename] button to upload the file as a Telegram document. The bot recognizes absolute paths, local `file://` links, and project-relative paths in backticks. Only non-empty regular files up to 50 MB qualify. Git metadata, sensitive paths, known private-key contents, hard-linked files, and links outside the project are excluded. The button names the project-relative path and approves the bytes present when it was created. Before upload, the bot rechecks the registered directory, path, and file digest. If the file changes, request a new button.

When a job pauses for quota, [Başka hesapla yeni iş seçenekleri] checks for an allowed profile with fresh, usable quota from the same provider. For Antigravity, this check uses the quota pool for the resolved model group of the candidate profile. The confirmation shows the starting profile and role, completed workers, and retained work. Normal routing applies to the other roles. Configured failover can choose another profile or provider during the run. A change to the native CLI login within the same profile can cause the job to run under a different account. If confirmed, the new job repeats the request from the beginning and carries the previous conversation context and any retained attachment. The original job stays paused with its work. [Reset'i bekle] continues waiting for quota.

Use [Başlat · değişiklik] to start a TEAM write job with an isolated worker and a read-only director. The director summarises which files changed and how, using the verified delivery. The bot sends this summary followed by the approval card. If the worker finishes without changing any file, the bot explains the review reason and suggests sending the task again with a clearer description of the intended change. A job cannot start a server that stays running, so ask for code changes and open the app yourself after applying them. When a verified deliverable is ready, use [Değişikliği göster] to preview it, [Uygula] to apply the approved package, or [Reddet] to reject it.

If a file changed since the job's base commit, the bot names the conflicting file and closes the approval card. The rerun button asks for a second confirmation, because the earlier job may already have made changes, then queues the original request with the same project and scope against the current checkout. A job whose outcome is uncertain has no rerun button: review it first. Any new deliverable needs its own approval. Failed apply commands are recorded in `<state>/telegram/bot.log` with redacted diagnostics.

The bot answers only allowlisted members in private chats, ignores forwarded messages, refuses requests that look like secrets, and uses single-use buttons that expire after 24 hours. Telegram chats are not end-to-end encrypted: do not send secrets.

### Optional Telegram Mini App panel ("İşlerim")

To view running/queued jobs, per-project queues, recent finished jobs, and provider/profile quotas from a phone-first read-only panel:

1. Run `oksoko bot miniapp port 8766` to set the port (1–65535). Use `oksoko bot miniapp port off` to clear it. The setters save `miniapp_port` and `miniapp_url` in `<config>/telegram.json` (mode `0600`). When set, `oksoko bot run` starts a local HTTP server bound strictly to `127.0.0.1:<port>` in a background daemon thread.
2. Expose the loopback port privately over your Tailscale tailnet:
   ```bash
   tailscale serve --bg --https=443 http://127.0.0.1:<port>
   ```
3. Run `oksoko bot miniapp url https://node.example.ts.net` with the resulting HTTPS URL and restart `oksoko bot run`. Use `oksoko bot miniapp url off` to clear it.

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

## OpenCode 2.5.1 workers on Linux

Oksoko checks the exact CLI version and run flags before listing models. OpenCode
1.19.6 uses `run --pure`. For 2.5.1 install the system Bubblewrap package and
enable unprivileged user namespaces. The CLI must support a private server and
the host must allow local listening sockets. Other releases without verified
isolation, unsupported hosts and failed catalog probes block dispatch.

Each 2.5.1 catalog query and worker starts its own `--standalone` server inside
Bubblewrap. The server sees a temporary home, system runtime files and no
inherited account or project configuration. Only the worker sees the isolated worktree (or the task
directory when no worktree exists) at `/work`. Nested tasks start in the corresponding subdirectory. Read-only tasks use the plan agent and a
read-only mount. Writes require an isolated worktree. The worker shares the host network, including loopback.
Require authentication on local services. For untrusted tasks use a separate host
or a VM with outbound network controls. Tools installed only in the user's home and Git
metadata outside the task directory are unavailable.

Only listed `opencode/*-free` models qualify. A successful catalog check gives
no evidence of remaining quota. A provider limit can still stop the task.
