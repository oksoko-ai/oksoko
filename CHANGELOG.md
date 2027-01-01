# Changelog

Notable changes to Oksoko are documented here.

## [0.8.12]

- Tell a failed read from content that an answer reports. Incident summaries, missing-bracket findings and conditional plan steps no longer count as a refusal. An answer that only says it could not read the requested file no longer counts as success, and “does this file exist?” can be answered with no.
- Show the models that Claude Code reports for each attempt and warn if they differ from the selected model. Nothing is started again.
- Name the action that a client refused, for example in Antigravity, instead of reporting that no file changed. Partial changes are kept for review and permissions are not widened.
- State what an agent can read and write when you choose a project or send a job. `--read-limit project`, or `read_limit` in MCP, refuses the launch unless reading is technically limited to the project. No local CLI agent can meet this today.
- Separate the answer, the check of each worker and the final review in shared work, each with its real reason. A failed sign-in check no longer reads as signed out. Court and Tournament jobs need review if a mandatory review cannot be verified, and keep the answers.
- Preview an interrupted read-only step with `oksoko work resume ID` and restart only this step with `--confirm`. Finished steps are not repeated. MCP confirmation needs the digest of the preview.
- Show why a shared job waits and its place in the queue, without details of other owners' jobs.
- List only projects that you registered. Name supported efforts, the fields that differ for a reused request key, and the next step where logs omit output.
- Keep an edit that an editor saved while an interrupted apply was rolled back, and recover restore journals from before v0.7.7 only inside the registered project.
- Accept unaccented Turkish in simple sums. Offer the preview of unfinished deliveries on the job card. Discover media tools behind links, keep the mode of the installed wrapper on updates, leave messages that arrive during pairing unconfirmed for the bot, and list a project with a damaged record instead of failing.

## [0.8.11]

- AUTO checks supported standalone arithmetic and exact text answers after a single agent turn.
- CLI, MCP and Panel distinguish cache reads from input and output for each recorded attempt.
- The Linux installer prints a usable audit command even when the wrapper directory is outside PATH.
- Multi-project workflow registrations validate custom roots against the installation setting.

## [0.8.10]

- Separate client setup, account selection and access. Check the selected client in a fresh session. Follow a shared job by ID and retrieve missed results before acknowledging delivery.
- Recover launch, check and delivery evidence with `task-status --receipt`. Direct writes can include concurrent edits. Project and job status show retained copies and their sizes.
- Confirm the original project and owner on reconnect. CLI and MCP missed results separate `attention` from terminal `jobs`. Acknowledge only after delivery.
- Check nonblocking pipe support before `warm-codex` probes providers or creates turn receipts.
- Classify English and Turkish requests locally. Use scope and data risk for effort recommendations. Eligible independent reviews and bound checks can inform later routing. Keep recommendations, adapter inputs and provider reports distinct.
- Distinguish incomplete answers and test claims from verified delivery. Recognize Laravel, PHPUnit and Composer test records only with execution evidence. Patch comparison checks remain disabled.
- Add opt-in `auto` memory reads for small notes and retained summaries. Legacy reads still default to `full`.

## [0.8.9]

- Make `SMART_ROUTING` the clean factory default for new installations and new projects while preserving existing explicit routing policies. Add `oksoko config --global-routing-policy POLICY` for new-project defaults, keep `--routing-policy POLICY` for the current project, and show both `global_routing_policy` and `project_routing_policy` in `oksoko config --show`.
- Apply the same verified-history selection rule as `AUTO` to direct CLI and TEAM runs for compatible models and efforts per role, while keeping explicit flags and saved project preferences first. Fall back to quota and defaults when fewer than 3 comparable verified outcomes exist in the last 60 days, and keep planned and reported selections distinct.
- Extend local MCP `oksoko_read_memory` with `summary`, cursor-based `delta` (`context_retained`, `context_compacted`, and automatic `summary` resets), and `search` modes alongside the existing default `full` read, with optional `include_stale` on non-`full` modes. Memory remains untrusted context and cannot satisfy K01 source-read receipts, authorize writes, claim test evidence, or authorize replay.
- The verifier accepts a narrow set of standalone English definitions of `[truncated]`. Ambiguous quotations and incomplete answers still require review.

## [0.8.8]

- Add opt-in Arena comparisons, paired read-only Codex requests and an offline spend simulation with zero default caps.

- Carry supported model and effort choices into shared work. Compare verified outcomes for the same role and type of work under SMART_ROUTING.
- Run dependent analysis steps using verified predecessor reports. Invalid plans stop with a reason.
- Follow a job from the submitting client, recover missed results and acknowledge delivery. Show requested, planned and reported usage separately.
- Check exhaustive file inventories and support bounded Autopilot steps, verification and repairs.
- Count distinct failed tasks per project and carry verified recovery information into relevant follow-up work.

- Save project preferences for local CLI runs with `oksoko preferences`. Existing task keys retain their original execution defaults.
- Preserve a successful read-only worker's structured answer during TEAM handover when stdout is empty.

## [0.8.7]

- Switch off acceptance checks for patch comparisons in v0.8.7. An earlier check could create a link that takes a later check outside its checkout. Patch comparisons still run without checks.
- Stop finished restores from blocking `oksoko rebind` and `oksoko forget`. Restores recorded before v0.7.7 had no completion marker, so a replaced or deleted directory reported `pending_restore_journal` even though nothing was pending. A completed restore now settles itself and every earlier one. A refused or rolled back apply is settled when it fails, and it settles no older one. A restore whose outcome cannot be proven still blocks, and `rebind` reports it as `unverified_restore_history`. An apply interrupted before it publishes its plan does not block. The next apply sets that journal aside for explicit removal with `oksoko restore-backups`. If another directory takes the place of the project during an apply, the apply stops and changes no project file there. Put the original directory back and apply the delivery again. Before publishing any delivery, Oksoko checks the staged files, their modes and directories against the approved changes. If the checkout of an interrupted restore is gone, `oksoko forget PROJECT_ID --confirm --abandon-restore` gives it up, also while another project in the same repository has an interrupted restore of its own. Such a registration could not be removed before.
- Release the leases of dead owner processes before `oksoko forget` checks for active work, and let `oksoko cancel ID` and `oksoko task-status ID_OR_KEY` reach the tasks of a deleted or replaced project directory, also for a paused Telegram job. Previously such a registration could not be removed. The task of a chat or of a shared step that was killed before its agent started no longer blocks `forget` either. `forget` now also waits for tasks that are paused for quota or blocked, because an archived project cannot resume them, and prints the cancel command and the ID of every task of the project that blocks it, also of a worker task that a stopped External Director left before its lease. If cancellation was interrupted, run `oksoko cancel ID` again. If a write task that needs review, failed or was canceled left a checkout that no delivery covers, `forget` names that checkout and asks for `--discard-deliverables`, which leaves the files in place. `rebind --confirm` releases the leases of dead owner processes too. The `rebind` preview counts resumable tasks in `waiting_tasks_count` and tasks recorded as running in `running_tasks_count`. `rebind` is also refused while a panel, shared, Telegram or External Director job of the project waits, is paused for quota or runs, a shared job was interrupted or its last step is not verified yet, or a chat is being answered, so that a job approved for the old directory cannot run in the new one. If a rebind completes while a direct request is still preparing to start, the request stops before it acquires a lease. If the directory binding changes during `forget`, the registration stays active. If another directory takes the place of the project while `rebind --confirm` waits, the command is refused. External Director jobs that are only reserved are canceled by `rebind --confirm`, and the preview counts them in `reserved_jobs_count`.
- Capture the changes of a writer that runs out of time in an isolated worktree. The task stays in `needs_review` and the delivery is marked `unfinished` in the CLI and the panel, also after the task is canceled. Applying it still needs confirmation and the reviewed digest. If the changes cannot be captured, the task needs review too. The writers of `council --fix` and of a patch comparison are not covered.
- Continue the same chat when the first message of a new chat is sent again after the panel locks or the reply to its creation is lost, instead of creating a second chat and a second request. This ends when you open the chat or choose **New chat**. If the server refuses a shared work request, the next attempt uses a new request ID. If it only answers that the chat is busy, the request keeps its ID, so the next attempt does not start a second job. If a reply arrives while the chat database is busy, send the same message again. Oksoko saves and shows the reply without making a second request. If the provider was refused before it started or failed, the Panel says so at once, also while the database is busy. After a restart, the task record must contain enough of the original request to verify the message and either the complete reply or proof that the provider failed. The record holds up to 4,096 characters of the reply. A chat task that paused for quota counts as failed, because nothing resumes it.
- If the server received a shared work request but can no longer verify its folder or project, the Panel keeps the request ID so a retry cannot start a second job. This also applies if another folder has taken its place. If the chat database was too busy to save the result or a step, Oksoko continues the job from its saved steps without waiting for a restart or calling a provider again. Before clearing a chat, you can now use **Cancel** in the Panel or `oksoko work cancel ID` for an interrupted job that will resume on restart or a job in review whose step is still running. If a finished job's folder copy remains, you can see its path and remove it in the Panel. `oksoko work cancel` leaves the copy in place if Oksoko cannot verify that it belongs to the job. Oksoko retries on restart and after the next job if it can verify the directory. On restart, Oksoko replaces partial image attachments in verified job directories before dispatch. Oksoko refuses folder copies with symbolic or hard links, including when a paused step resumes. Oksoko refuses such links in the whole private directory of a step, before each agent of the step starts and before its result is used.
- Stop using Antigravity for read-only and chat-only work, such as project reviews, council seats, the TEAM director role, External Director jobs and shared jobs, unless the `os_readonly_sandbox` setting is on. Its plan mode does not reliably stop writes outside the isolated checkout when the profile runs tools without asking. Automatic selection and failover use another allowed agent, and a run that names Antigravity is refused with a message. Shared jobs with a selected folder no longer use it at all, and a paused job whose next step belongs to it ends with a message, so start that job again with another agent. A paused TEAM task that needs it for a read-only step is blocked and shows the reason. If you turn the setting on and resume, the task continues and keeps its completed steps. Work with `workspace_write` in an isolated worktree is unchanged.
- Shared jobs and project chats now include subfolders that reuse the directory number of a deleted workspace or a forgotten project. Once you forget a project, its eligible files can be included when you select a parent folder. If a folder matches the number of a moved or deleted registered project and no intact registration accounts for that number, the job stops with a message and project chat adds a note to its reply. Renew the registration with `oksoko rebind` or remove it with `oksoko forget`. If a retained copy from an earlier version may have skipped a folder, start a new job.
- Document that the read-only modes of Codex and Claude Code limit what an agent changes, not what it reads, and that Oksoko's path checks and sensitive-file filters cover only what Oksoko itself uses, copies or sends.
- Show a running job once per profile in the Telegram Mini App instead of on every quota pool of that profile. A job that finishes while the list loads also appears only once.
- A council fix review stays open if no patch excerpt verifies a required fix or any excerpt leaves it unresolved.
- Give two projects with the same name in different directories their own queue in the Telegram Mini App, told apart by a number instead of their paths. They shared one queue, although the bot runs them independently.
- Keep the last state of the Telegram Mini App when the bot database is busy or, with Python 3.14, when its directory cannot be searched. It showed no jobs then.
- Refuse in `scripts/install.sh` to overwrite a program that another installation put at `~/.local/bin/oksoko` while the installer ran. Only an Oksoko wrapper is replaced. A directory at that path is refused too, and an interrupted installer no longer leaves the wrapper with a second name that `oksoko update` refuses.
- In council fix reviews, a judgment with a repeated JSON key leaves every finding it names open. New reviews become `stale` if their saved report is missing or has changed.
- Translate the synthesis and audit state on council cards in the Turkish Panel.
- Create installer directories without group or other write access, also under a `0002` umask or a shared default ACL. The updater refuses such directories, so a fresh install on those hosts could not run `oksoko update apply`. For existing directories, the installer now names the `chmod` command to run or the directories another account owns. When the installation otherwise supports `update apply`, `oksoko update check` and `apply` give the same guidance. This excludes installations with a Panel or bot service. The commands also report missing Git. With `--json`, see `apply_blocker`. Oksoko does not change directory permissions itself.
- Block in-place updates when the macOS Panel service or a Windows Task Scheduler task of Oksoko is installed, also if Task Scheduler gives no answer. Otherwise the service could keep running the old source after an update. The message names the steps on Windows. On Linux, the Panel unit is now also found when the update runs with another `XDG_CONFIG_HOME` or `XDG_DATA_HOME` than the installation.
- Print the errors of shared work in English in the CLI. They were in Turkish.
- Let a council continue after `oksoko council retry` replaced the cut-off answer of a reviewer. The reviewer stayed marked as incomplete, which blocked the chair for good. A cut-off answer of the chair no longer marks the chair's own review as incomplete. A council whose chair has answered after `oksoko council retry ID --resume-chair` is no longer left as stopped when only decisions of the owner are open. It is complete once they are resolved.
- Keep shared work running when the saved record of one job is damaged. Damaged steps show as none, and a job with other damaged values needs review instead of stopping every job. A job that waits for its time or its quota can now be canceled from Telegram even if it is older than the 20 jobs shown there. After a kill, Oksoko tries to remove the folder copy if the job succeeded, failed, was canceled or stopped before its first step, and tries to remove the attached image once the job has ended, is paused or waits for a person. A restored copy or the copy of a job of an older release stays until you remove it. If such a job continues after the upgrade and Oksoko recognizes its original directory, it removes the copy when the job ends. A job that is queued again keeps its image until it runs. If the history database is busy while the Panel starts, the Panel starts shared work on its own a few seconds later instead of answering 503 until a restart.
- Show every shared job, also the job itself, when the saved checks or folder of one job are damaged. The job then shows no checks or no folder. A job with a damaged folder is left out of the job list of a project and fails instead of running without its folder.
- Put a shared job in review if a finished step could not be saved, for example because the chat database was too busy, and the records do not hold its complete text. This is the case if the answer of the step or of one of its workers is longer than the 4,096 characters that the records keep. Before, the shortened text counted as the complete result. For a step that an earlier version started, the job also goes to review if the report of a worker was cut or would not have fit in the frame that the earlier version gave the director, or if nothing shows that the answer is complete. In the team step of a shared job, the director now receives the answer of a worker without its progress notes, which could push the answer out of the report. A worker's answer over 16,000 characters, which the director cannot receive completely, puts the job in review.
- Refuse a launch with a clear error if the saved recipe of its task is damaged, because the recipe could name a source project whose policy counts. Such a task no longer makes `oksoko forget` or `oksoko rebind` of another project fail with an internal error: `forget` names it as `damaged_task_recipe:PROJECT_ID:TASK_ID`, and `rebind` counts the lease of its project. A damaged saved quota snapshot of an unused profile no longer blocks every launch.
- Accept source-read receipts from Claude Code for councils with a `Source files:` line (`K01`), so Codex and Claude reviewers can form the required pair of provider families. A receipt needs the structured result and the text shown to the model to agree for the whole file, in the reviewer's own conversation, and the model must have answered after the reading. Claude Code 2.1.332 or later is required. Older versions, and sources that Claude cannot read byte for byte, are held before any member starts. A declared source that contains what looks like a credential, such as an API token, is refused for every reviewer, because it would have to be passed on unmasked. This is a safeguard against an accident with limits that `KNOWN_LIMITATIONS.md` describes. Before, only private keys were refused. So is a source that Git changes on checkout, for example its line endings, or that a local replacement ref changes, and a Codex reviewer under `os_readonly_sandbox`, where Codex cannot write the session record that proves a reading. Declared sources are checked, also in one trial checkout, before any provider CLI starts, as are the routing policy and the provider settings for every reviewer. Oksoko keeps the trial checkout. In addition, the CLI version is checked again before every account or quota request for a reviewer and when it starts. The files in the isolated checkout of a reviewer are compared with the pinned sources when it is created and again right before its CLI process starts to work. A retry checks the same for the reviewers that still have to read. A Round 1 reviewer whose readings stayed unverified can read again with `oksoko council retry ID --retry-held MEMBER`, as long as Round 2 is not planned. The first report stays saved. Before every Round 2 request and every request to the chair, also in a retry, the council stops if the profile of a Round 1 reviewer has changed, because the chair cannot use the reports then. The version check ends at the first reviewer whose CLI is too old. If a reviewer refuses the task or ends in another way that rules out a second call, the remaining reviewers are not called. The same applies, as long as no reviewer has started, to a reviewer that is refused before its CLI starts, for example because its checkout does not match the pinned sources. Saved councils keep the reading instructions they started with.
- Grant Codex source-read receipts only for content that the model was shown. Codex passes at most about 10,000 tokens of a tool result to its model, but the receipt was based on the complete command output, so a long file could count as read when the model had seen a part of it. Oksoko now fixes that limit for source reviews and counts a reading only if the session record of the run shows the command, its complete output and the passed-on text within one tool call, in a result that fits the limit. A damaged or ambiguous record gives no receipt, and neither does one that another account could change. Codex 0.172.0 or later is required. Sources above 36,864 bytes are held before dispatch when a Codex reviewer is selected, and so is Codex on Windows, where PowerShell changes the text of a file. Oksoko rejects a turn if an answer or the end of the turn names a different thread.
- Explain the Round 2 request of a council (plan version 8). It showed empty quote fields without saying that the reviewer fills them, and in a live council reviewers from two providers left every evaluation missing or invalid. The request now describes each field, says how to quote the characters that it shows escaped, and contains a template. The template's placeholder does not count as an answer. From version 8, an evaluation record also counts if JSON escapes hide its type, so a second one in the same response is noticed. Earlier plans keep their original request and evaluation rules.
- Check the installed package of Codex, Claude Code and Antigravity before launch on every platform (`Q08`), for the Codex standalone archives, the `@openai/codex` and `@anthropic-ai/claude-code` npm packages and single executables. A missing required helper stops the launch, also when a package manifest is damaged or lost or when the npm package lacks the native executable or the platform package for the architecture of the installed Node. If a version manager puts a small program of its own in the place of Node, one installed platform package is enough. So does a package file that changes between the check and the launch, or a new package that the launcher would now choose. An attempt that the last check before the start refuses is recorded as not started, no longer as uncertain. Codex 0.180.0 joins the versions with pinned content on Linux, now also for `aarch64`. The npm packages of Codex, which come without an exec server, are accepted, also when their npm directory is a link to a checkout elsewhere. There, too, a damaged manifest does not hide a missing native executable. On Windows, managed jobs cannot start the `.cmd` launcher of an npm package. Oksoko now prefers an installed `.exe` to such a launcher, also when the launcher comes first on `PATH` or in an installation directory. Adapters, setup and onboarding search the same places on every platform, now including the default directories of Antigravity on Windows and of Grok. A directory on `PATH` that cannot be read no longer hides a CLI in a later one. Setup reports a launcher alone as `launcher_only` and recommends the native release.
- Oksoko keeps every isolated checkout of your projects, its Git registration and its branch. In v0.8.6 it deleted checkouts after a successful delivery or an unchanged read-only run. `oksoko status` shows the checkout directory, count, size and which copies may be in use.
- Accept the `oksoko` command of a panel installation without a service manager in the MCP configuration of Codex and Claude Code. Its wrapper notes the data directory of the panel in an additional line. Oksoko took it for a foreign program and refused to start those clients.
- Accept Codex runs that search the web. Codex writes the key `id` twice in the record of a web search, so every such run failed with `duplicate_json_key at $.item.id` although it had completed. Oksoko reads nothing from these records. Every other key repeated directly in a Codex item is still refused.
- Explain the failure of a Claude Code or Codex process only from its error records, its error output and plain lines. When a process was killed, words in the project files that it had read, such as `usage policy` or `401`, could count as a refusal by the provider or a missing sign-in.
- Remember per profile, for every provider CLI, which installation completed a verified run, and show it under `installation` in `oksoko agents inspect NAME --json`. The record is written after the task was saved as completed. A new link to the same entry executable keeps the evidence. Replacing a binary, a helper or a link inside the package on the way to a required helper counts as a different installation, even at the same version. A new link to the directory of a whole npm package, as `npm link` makes it, does not. It needs a run of its own, and the evidence of other installations and profiles stays. Oksoko starts no provider to collect it. Discovery no longer reads the large Codex helpers a second time for a separate fingerprint. Each process still hashes the pinned Linux packages once and then reuses the result.
- Add `tests/test_v087_debt_cleanup.py`, `tests/test_v087_source_receipts.py` and `tests/test_v087_install_compatibility.py`, cover a multi-project MCP server whose process tree becomes a managed worker, and make `test_setup_check` independent of the PID namespace.

## [0.8.6]

- Allow `oksoko mcp-serve --multi-project --read-only` to start on freshly initialized state roots with verified ownership before `state.db` exists. `oksoko_projects` returns `{"projects": []}` without writing to disk. After project registration, the server opens the database on demand, using `lstat` to reject symlinks and hard links before opening it read-only. Missing or unowned roots, single-project MCP, write and workflow modes, and `acp-serve` still fail closed without valid state.
- Update both languages in `AI_INSTALL.md` after a fresh installation test with no prior AI memory. Fetch `README.md` and `AI_INSTALL.md` directly, leave no clone in `/tmp`, and verify 5 single-project or 6 multi-project read-only MCP tools (including `oksoko_projects`).
- Add `tests/test_v086_multiproject_mcp_empty_state.py` to the regression suite and Windows CI.

## [0.8.5]

- Overhaul `README.md`, `docs/tr/README.md`, and `AI_INSTALL.md` into a deterministic, symmetric EN/TR AI-assisted installation playbook: explicit AI-assistant callout before CLI snippets, Step 0 read-only inspection and default persistent clone directory (`~/oksoko` / `%USERPROFILE%\oksoko`), latest-stable-tag guidance, purpose-to-installer command matrix (`--linux-panel`, `--macos-panel`, `-OpenPanel` / `-InstallServices`), single canonical `oksoko integrate --audit` / `--apply --skip-blocked` / `--confirm` flow, AI-client-only temporary Panel sign-in flow, absolute wrapper path note, and fresh-session restart verification.
- Align `skills/oksoko/SKILL.md`, its packaged copy, and `docs/tr/skills/oksoko/SKILL.tr.md` (single-language clean Turkish mirror) with `--skip-blocked`, entry-only MCP rollback (`restore_entry`), fresh-session restart guidance, and accurate live UI sign-in button labels (`One-click Sign In ↗` / `Tek Tıkla Oturum Aç ↗`).
- Bring `docs/tr/docs/USAGE.md`, `docs/tr/docs/INSTALLATION.md`, `docs/tr/KNOWN_LIMITATIONS.md`, `docs/tr/docs/ADAPTERS.md`, `docs/tr/ROADMAP.md`, and `docs/tr/docs/SECURITY.md` to full parity with English docs; consolidate legacy schema-migration sections in `docs/INSTALLATION.md` and version-by-version sections in `KNOWN_LIMITATIONS.md`.
- Clean stale version qualifiers and broken anchors across active Markdown documentation (`AGENTS.md`, `CONTRIBUTING.md`, `docs/BRAND.md`, `docs/PRODUCT_VISION.md`, `docs/QUOTA_AND_FAILOVER.md`, `docs/RELEASE_V1_CHECKLIST.md`, `docs/CLAUDE_DIAGNOSTICS.md`, `docs/PANEL_API_V076.md`, `docs/ARCHITECTURE.md`, `docs/design/EXTERNAL_DIRECTOR.md`, and Turkish mirrors).
- Add `tests/test_v085_docs_and_ai_install.py` verifying active Markdown relative links, GitHub-compatible anchors, AI-install playbook completeness, Skill parity, and EN/TR version alignment.

## [0.8.4]

- Retry the managed worker check when the panel commits at the same moment, instead of refusing the command with `Cannot verify managed worker status`. A database that does not settle within one second is still refused. Fail closed immediately without sleeping if `state.db` is non-regular, aliased (`st_nlink != 1`), or fails `lstat`.
- Recognize Claude Code's Opus, Sonnet, Fable, usage credit, monthly and organization limits as `quota_exhausted`, including notices that end with a hint or `progress saved`. Read `api_error_status` 429 as well.
- Roll back an MCP update after the client saved its own settings in the same file. `oksoko integrate --rollback` restores only the Oksoko entry and still refuses if that entry changed.
- Add opt-in `oksoko integrate --apply --skip-blocked` to skip client profiles with blocked files atomically while keeping default fail-closed behavior and never skipping a blocked owner key. Report `blocked_profiles`, `eligible_profiles`, and an actionable hint when blocked profiles block default apply.
- Include the read-only, counts-only `client_integrations` summary in `GET /api/update` and show pre-update Skill/MCP review and blocked-file notices (EN/TR) in Panel Settings, including for current and service-managed installations.
- Preserve explicit `OKSOKO_HOME` and `XDG_*` state paths across Linux foreground fallback installs (`oksoko.desktop`) and macOS LaunchAgent reinstalls, honor pinned panel state in `oksoko web open` when the caller shell omits it, and keep `update_install.py` compatible with optional `# OKSOKO-DESKTOP-DATA=` wrapper metadata.
- Bound workspace memory conflict detection and retention (`DB2`) with deterministic per-entry and per-project caps, stale-first pending eviction, highest-priority legacy projection parity, and guaranteed protection for active `keep_left`/`keep_right` suppression records.

## [0.8.3]

- **Panel & quota diagnostics.** Sync `explain_route` top-level `reason` when `seat_scope_unverified` quota conflicts leave no eligible candidate, expose cached `codex_quota_conflict` and `codex_quota_seat_scope_unverified` flags on `/api/agents/status`, and display the conflict warning banner in the v0.8 Agents view.
- **`v0.8.2` audit follow-ups.** Fall back to `stderr` `Retry-After` on Claude JSON quota rejections lacking it (`P2-1`); narrow `signInAllowRouting` in `agents.js` to `flow.code === "not_allowed"` so `paid_session` keeps its billing message (`P2-2`); exclude `OWNER_RIGHTS_SID` from shared-directory allowed owners in `_windows.py` (`Low-3`); remove unused `remove_provider_from_project_allowlists()` from `store.py` (`Low-4`); enforce `0o700` fixture directories in `test_v076_campaign*` for `umask 0002` hosts.
- **Safe client integrations & upgrade checks.** Treat unreadable or symlinked Skill, MCP, and owner-key paths as fail-closed `blocked` entries in `client_integrations._prepare()` (matching `--audit`). Add read-only `summarize_upgrade_integrations()` and show advisory `oksoko integrate --audit` notices after upgrades in `update_install`, CLI `update apply`, `interactive_update`, `scripts/install.sh`, and the Settings update UI.
- **Owner termination diagnostics (`HANDOVER-07`).** Add bounded, redacted `recovery.owner_termination_diagnostic` events (staying on SQLite schema 9) keeping owner liveness and exit evidence separate from adapter spool receipts, and surface `owner_diagnostics` in `StateStore.get_task_owner_diagnostics()` and `OksokoEngine.get_task_status()`.
- **Profile-scoped CLI & helper compatibility (`Q08`).** Add `src/oksoko/adapters/install_fingerprint.py` with stat-only binary/helper identity checks (`O_NOFOLLOW`/`O_NONBLOCK`/`O_BINARY`), masked diagnostics, and a bounded LRU `InstallCompatibilityCache`. Bind `AdapterRegistry` discovery so missing/non-executable mandatory Codex helpers fail closed before dispatch and same-version binary or helper swaps invalidate only the affected profile.

## [0.8.2]

- Complete `oksoko integrate --audit` on Windows when `SYSTEM` or `Administrators` owns the home directory. Files owned by another user are still refused, and the audit reports a refused client file on its own row with a reason.
- Keep the Windows panel access key in the private Oksoko state directory. `oksoko web pair` now states why it skipped a key file and works cleanly while the live panel holds `state.db` open in WAL mode (while still blocking managed workers).
- Stop reporting success for runs without a usable answer. Read-only runs fail and write runs without verified changes need review.
- Pass the selected effort to workers. Add `run --delegate-effort` and show requested, planned and reported effort, including provider defaults.
- Name conflicting provider settings such as `notify` without showing their values. Clarify in the panel, CLI help and Skill that separate copies use TEAM workers, that SOLO writes to the registered folder, and that agents make no local commits on their own.
- Reject a pending delivery with `oksoko deliverables discard` or **Reject** in the panel preview. Project and captured files stay unchanged.
- Rename the main menu entry to **All jobs** and the project tab to **Project jobs**.
- Prune deleted auth profile IDs from global `allowed_providers` on removal and ignore stale saved IDs during routing updates instead of blocking valid provider approvals. Show a clear allow-routing guidance message in the sign-in dialog for newly signed-in profiles that are not yet enabled for routing.
- Classify native Claude rate-limit and spend-limit terminal rejections as `quota_exhausted` (with or without structured error codes) while preserving auth/policy precedence, review requirements for started writes, and unknown numerical quota (`TD-07`).
- Harden `oksoko integrate` and `oksoko rebind`: enforce mutually exclusive mode flags, use an absolute pinned launcher when `oksoko` is absent from `PATH`, align owner key permissions (`0o600`), and handle self-referential symlink loops cleanly.

## [0.8.1]

- Add `oksoko mcp-serve --multi-project` and `oksoko_projects` discovery. Require explicit project selection, isolate traces by project and distinguish requested, planned and reported execution details. Missing evidence stays unknown.
- Recover changed directory identities (ENV1) with `oksoko rebind [--confirm]`. The preview is read-only. Confirmation updates the identity and records an audit event atomically, preserving `project_id`, tasks, checkpoints and dirty working trees.
- Allow active MCP servers in Codex user sessions through `NativeContext`. Managed Codex workers still launch with `-c mcp_servers={}`.
- Discover client profiles and check Skill and MCP compatibility with `oksoko integrate --audit`. Back up changes with `--apply --confirm` and restore them with `--rollback <id> --confirm`.
- Hide broken Trace links in the panel for transient `web-...` IDs when submission fails before task admission.

## [0.8.0]

- Reorganize the panel into Work, Jobs, Projects, Agents, and Settings. Work keeps requests and drafts with their selected context. Project review and change preparation display their scope before submission.
- Give Jobs project and task filters, typed links, and distinct work, delivery, and council evidence. Council operator controls require the current decision revision. Delivery apply continues to require the reviewed manifest.
- Guide the user through setup by purpose, with account checks and project registration as explicit choices. Update the personal Skill and local MCP setup instructions for claimed capabilities, permissions, and recovery.
- Expose requested, planned, and reported task evidence in authorized MCP responses. Report available quota observations with their times and preserve unknown values.

## [0.7.12]

Maintenance update. Existing v0.7.11 databases retain schema 9. See [council, provider, and runtime boundaries](KNOWN_LIMITATIONS.md#council-provider-and-runtime-boundaries) for evidence and platform limits.

- Validate declared Round 1 sources and roster receipt support before member dispatch. Bind source reviews to observed reads in the same pinned worker attempt.
- Anchor Round 2 observations in exact source quotes. Version 7 retries identify open and preserved sources and retain verified coverage through malformed or missing replies. Explicit conflicts require owner review. Existing frozen protocols retain their original interpretation.
- Recheck independent reviewer quorum and policy holds on retry. Bind persisted source evidence to durable worker attempts and reject contradictory replay records. Exclude messages after Codex turn completion from read evidence.
- Reconcile interrupted chair dispatches and quota-driven rotation against durable attempts, pre-admission denials and packet coverage. Preserve contradictory records for operator review. A separately authorized, bounded read-only continuation preserves verified packet coverage.
- Validate the bundled tool host and check pinned SHA-256 hashes of five executables and helpers in recognized standalone Linux Codex packages before launch.
- Serialize private-memory SQLite writes per database within a process and across cooperating Linux processes with bounded advisory file-lock acquisition.

## [0.7.11]

Local maintenance candidate. Existing v0.7.10 databases use schema 9.

- **Council review.** New Round 2 requests pack adjacent reports within the worker byte budget and require a verifiable citation from each supplied source. Incomplete evaluation stops before chair synthesis. Targeted recovery checks the prior response and preserves the original frozen transfer plan.
- **Quota history.** Pool reporting checks intermediate observations for scope changes and discontinuities. Invalid observations remain visible as missing evidence while other records remain readable.
- **Documentation.** Updated targeted recovery and schema migration guidance in English and Turkish.

## [0.7.10]

Claude subscription diagnostics release. Upgrades from v0.7.9 keep SQLite schema 9.

- **Manual Claude capacity check.** `oksoko quota check-claude <profile> --json` runs one bounded subscription request from an empty temporary directory. It reports acceptance, a quota rejection, or an unverified result and includes structured rate-limit evidence when Claude returns it. The check respects existing quota holds and leaves stored quota and routing unchanged. See [Claude diagnostics](docs/CLAUDE_DIAGNOSTICS.md#manual-capacity-check).
- **Offline verification.** Coverage includes shared-account holds, account changes, contradictory terminal output, and credential isolation through a disposable executable.

## [0.7.9]

Core maintenance release. An upgrade from v0.7.8 uses the existing SQLite schema 9.

- **Named Claude, Codex and Antigravity profiles.** Recreating a profile invalidates prior verification and queued registration bindings even when its name and configuration directory are reused. Panel and CLI sign-in verification refresh registrations. Removing a profile preserves native credentials and completed task history.
- **Panel write admission and delivery recovery.** The Panel rejects a write request before queueing when account policy excludes every automatic worker. A regression test covers coordinator quota exhaustion after worker completion and verifies that the saved delivery survives restart without rerunning the worker.
- **OpenCode.** A disabled adapter no longer probes the free-model catalog from the Panel. Windows CI exercises profile lifecycle and offline OpenCode setup, selection and admission.

## [0.7.8]

Maintenance release for optional provider coverage and quota accuracy. Upgrades from v0.7.7 keep SQLite schema 9.

- **Native Apple Silicon OpenCode 2.4.6 and 2.5.1.** On Apple Silicon, Oksoko runs native ARM64 OpenCode 2.4.6 and 2.5.1 through `/usr/bin/sandbox-exec` (Seatbelt) with a private server (`--standalone`), separate temporary homes for capability probes, the free-model catalog and each worker, and workspace-only write access inside an isolated worktree. Project OpenCode settings, plugins and Git metadata remain blocked. Scripts, Intel builds and other unverified 2.x versions remain unsupported; a separate CLI whose `run --help` lists `--pure` (verified with 1.19.6) can still be selected with `opencode_binary`. Offline checks cover capability and launch-profile construction and a local model fixture; physical Apple Silicon validation for this release remains pending.
- **Codex weekly included allowances for distinct Team/Business seats.** Oksoko can keep separate weekly (7-day) included allowances for distinct Team and Business seats in the same workspace when fresh, contemporaneous Codex app-server readings of the standard included-usage counter explicitly allow ordinary usage, report no provider denial, have high confidence, and differ materially (at least 5 percentage points) in weekly remaining quota. Weekly allowances remain distinct even when their reset times nearly coincide. Missing, stale, ambiguous, non-Team/Business or denied readings, explicit shared pools, and other windows still coalesce fail-closed; shared billing and provider holds remain in force across seats. Verified by deterministic offline quota and routing tests; live workspace billing behavior remains pending consolidated independent validation.

## [0.7.7]

- **Registered project cleanup (`oksoko forget`).** Archive a registered project without touching files on disk (`oksoko forget <project_id_or_path> --confirm`, with optional `--discard-deliverables`). Blocks active tasks, leases, reservations, unverifiable claims, and digestless packages. Re-registering starts a fresh binding; forgotten and unresolved legacy work history stays out of new prompts even if `OKSOKO_WEB_PROJECT_ROOT` changes. Panel cleanup retries failed activity deletions with a bounded shutdown wait. Telegram rejection and discard decisions bind to the exact deliverable digest.
- **Approved excluded-file inclusion.** Opt-in CLI and Panel workflow to include approved excluded files in a deliverable using server-generated approval digests bound to the final staged bytes and modes, unified journal-driven restore receipts across plain and include modes, shared protected-blob and credential/provider path checks across both checkouts, combined delivery acceptance checks, and a pinned Windows safe reader.
- **TEAM DAG dependencies (`SubtaskSpec.depends_on`).** Cycle-checked dependency graphs for TEAM subtasks with deterministic topological validation before launch, bounded parallel execution of ready branches, and automatic blocking of downstream dependents on upstream failure, cancellation, or `needs_review`.
- **Codex JSONL observer hardening.** Tolerate benign duplicate JSON keys in non-protocol nested payloads while keeping strict fail-closed rejection (`duplicate_json_key`) for the event envelope and protocol-critical subtrees, with safe key-path diagnostics that never leak values or secrets.
- **Upgrade.** Back up state before upgrading. The first writable open migrates schema 8 to schema 9. Restore the matching backup before rolling back.

## [0.7.6]

- **Recovery and handover.** Coordinators can record campaign scope, decisions and checkpoints across projects. Ownership checks protect handover. After heartbeat loss, Oksoko checks saved results and process evidence before a bounded retry. Uncertain work stays available for review.
- **Councils.** Split a finding into traceable claims or request one targeted clarification from its original reviewer. Decisions retain their revision history.
- **Quota and Panel.** Inspect missing measurements, shared pools and breakdowns by project, profile, provider and model. [Project APIs](docs/PANEL_API_V076.md) expose quota history, council decisions, campaign state and verification receipts.
- **Claude.** The Panel accepts Claude’s `code#state` input and keeps submission errors visible. [Quota diagnostics](docs/CLAUDE_DIAGNOSTICS.md) distinguish refused settings from missing measurements.
- **OpenCode.** Linux workers can run 2.5.1 with trusted Bubblewrap and a private server. The 1.19.6 path keeps `--pure`. Both require verified isolation and a listed free model for free routing.
- **Upgrade.** [Back up state before upgrading](docs/INSTALLATION.md#upgrade-and-rollback-schema-migrations). The first writable open migrates schema 7 to schema 8. Restore the matching backup before rolling back.

## [0.7.5]

Council operator closure, field reliability fixes, Claude quota compatibility and TD-07 signals, and built-in OpenCode free-model routing.

- **Council operator resolution (`TD-03` / `RESEARCH-02` P-02).** Chair `merged` targets now accept any unique top-level synthesis label declared in the saved synthesis, including labels from later packets and retries; unknown, duplicate, self-referential, and cyclic targets stay unresolved. Added `oksoko council resolve COUNCIL_ID FINDING --action accept|reject|merge [--target TARGET] [--rationale TEXT]` with revisioned operator audit records (`operator_resolutions`, `finding_decision_history`) and one-time closure of delivered findings while preserving raw reports and history. Missing evidence and missing `--fix` audits still block completion.
- **SQLite write-lock contention (`FIELD-V073-01`).** `StateStore.transaction()` now retries only connection setup, `PRAGMA busy_timeout`, and `BEGIN IMMEDIATE` acquisition on SQLite contention with bounded jittered exponential backoff (30 s budget by default; floor 2 s for explicit heartbeat timeouts). The transaction body is never replayed, rollback errors never mask the original failure, and connections are closed before sleeping.
- **Owner `HOME` and XDG resolution (`FIELD-V073-02`).** The managed POSIX wrapper continues to record the installation owner; when a child shell changes or unsets `HOME`, `resolve_paths()` restores the recorded owner home with a one-time stderr warning, while explicit `OKSOKO_HOME` or `XDG_*` overrides always win. Linux MCP integration snippets now pin the owner's absolute XDG roots so clients that reset `HOME` keep the same state.
- **Flexible Claude status-line quota.** `oksoko claude-statusline` accepts `utilization` as a fallback for `used_percentage`, accepts timezone-aware ISO 8601 `resets_at` values and normalizes them to the schema-1 epoch format, rejects naive or absurd timestamps, and parses each window independently so one malformed sibling no longer discards a valid window. `used_percentage` wins when both fields are valid.
- **Passive Claude `rate_limit_event` pilot (`RESEARCH-02` R2-F-04).** Added a strict pure parser and bounded observer for Claude `stream-json` `rate_limit_event` records (`allowed`, `allowed_warning`, `rejected`; known `5h`/`7d` windows; optional explicit usage and reset only, never invented). Setting `OKSOKO_CLAUDE_STREAM_JSON_PILOT=1` opts managed Claude runs into `--output-format stream-json --verbose`; the observer extracts the terminal result and records normalized observations into the existing private atomic status-line snapshot for the matching profile. The default invocation remains `--output-format json`; no OAuth/Keychain access or usage network calls are added.
- **TD-07 quota admission buffer and mid-turn signals.** Write and high-effort launches emit an advisory `quota.acceptance_buffer_warning` event when usable quota is inside the visible acceptance margin, without changing existing hard-threshold denial. The heartbeat thread now evaluates cached or stored quota snapshots and emits `quota.mid_turn_warning`, `quota.mid_turn_soft_stop`, and `quota.mid_turn_threshold` once per threshold per attempt. A mid-turn hard-threshold crossing records `stopped: false` and does not terminate the active provider turn; provider limits still apply.
- **OpenCode live free-model catalog, routing, pin, and panel status (`FEAT-03`).** The stock `opencode` adapter discovers the live free model list (`opencode models`), routes automatically as Director, Worker, or council member when the project allows it, and supports a global `opencode_model` pin (`default` or a listed `opencode/*-free` model). Automatic selection ranks models by private verified history for task category and role (`opencode-model-history.json`, at most 512 entries) and performs at most one early structured fallback to another verified free model before tool use or assistant text; it never selects a paid model, never retries an explicitly requested model, and never retries after work starts. Added the Panel `/api/agents/opencode/models` GET/POST endpoint and **Agents** card status/pin controls with cached status probes. README and ADAPTERS documentation were updated.

## [0.7.4]

Durable per-attempt output spooling and orphaned process reconciliation (`TD-05` / `HANDOVER-02/07`), plus `v0.7.3` live field fixes.

- **Durable per-attempt spool & orphan recovery (`TD-05` / `HANDOVER-02/07`).** Added `src/oksoko/attempt_spool.py` and extended `_START_GATE`, `_WINDOWS_START_GATE`, `ProcessRunner`, and `StateStore.reconcile_stale_leases()` so managed subprocess attempts write `stdout.log` and `stderr.log` directly to a private `0700` per-attempt spool directory opened outside `bwrap` and emit an atomic `exit.json` receipt (`fsync` + `os.replace`) on process-group drain. `ProcessRunner` tails spool files with guaranteed final EOF drain on normal completion and closes all reader handles before spool cleanup. On supervisor crash, `reconcile_stale_leases()` verifies receipt fencing/identity and bounded digests outside the SQLite write lock, redacts secrets before bounding output, and transitions recovered tasks fail-closed to `needs_review` (`oversized` or tampered spools fail closed to `launch_uncertain`).
- **`oksoko quota history` changed-inode global fallback (`BUG-V070-05` parity).** `oksoko quota history` now catches `ProjectDirectoryChangedError` and falls back to read-only global history with `_warn_global_only()`, matching `oksoko quota` and `oksoko doctor`.
- **Bounded transient `agy` auth-probe retry.** `AgyAdapter._probe()` performs at most one bounded retry (with `context.verify()`) strictly for transient IPC/timeout/parse failures, never retrying `paid_api` (`rc=2`) or explicit sign-in/auth errors and preserving fail-closed behavior.
- **Documentation.** Updated `KNOWN_LIMITATIONS.md` (EN/TR) to clarify that `verify-readonly` falls back to `end_state_tree_hash_only` with `network_isolated=false` whenever trusted Linux `bwrap` is unavailable or OS sandbox is not used.

## [0.7.3]

Read-only independent audit isolation (`TD-02`), auditor temp-dir pre-checks, and Round 2 `DISSENT`/`CHANGED` JSON documentation (`DOC-V072-01`).

- **Isolated read-only verification (`TD-02`).** Extended `ProcessRunner` (`os_readonly_sandbox=True`) with optional private `0700` RAM-backed `--tmpfs /tmp` (`sandbox_writable_tmpfs`) and `--unshare-net` (`sandbox_unshare_net`), plus automatic read-only re-bind when `cwd` resides under `/tmp`. Added `oksoko verify-readonly` (`src/oksoko/verify_readonly.py`) to run offline test commands against a read-only source tree without loosening provider CLI sandboxes, emitting a tamper-evident JSON receipt (`head_sha`, `pre_tree_sha256 == post_tree_sha256`, redacted output tail, `receipt_sha256`) and failing closed (`exit 2`) if any source mutation occurs.
- **Auditor temp-dir capability pre-check.** Added `oksoko verify-readonly --check-tempdir [--provider NAME]` to test real `tempfile.TemporaryDirectory()` + file write behavior and surface known provider sandbox policies (`claude --permission-mode plan`, `codex -s read-only`) before launching an audit.
- **Documentation (`DOC-V072-01`).** Added complete, verified Round 2 `DISSENT` and `CHANGED` JSON examples (`sources: ["r1-2"]` report IDs) and `oksoko verify-readonly` guidance to `docs/USAGE.md` and `docs/tr/docs/USAGE.md`, and updated `KNOWN_LIMITATIONS.md` (EN/TR).

## [0.7.2]

Live field reliability, test stability and operational resilience fixes.

- **Live field reliability.** Hardened `CodexTurnEvidence` JSONL parsing with safe, secret-free parse diagnostics (`V072-RUNTIME-001`). Chair synthesis now stops after 2 consecutive `parse_error` results, preserves partial decisions and blocks `--fix` (`V072-RUNTIME-002`). `FEAT-01` `quota_history` attributes usage to independent seat pools instead of aliasing a stale peer seat (`V072-QUOTA-001`). Retention pruning protects rows with `outcome='running'` (`V072-QUOTA-002`).
- **Test stability and CI.** Paired median warmup stabilizes the linear redaction test (`V072-TEST-001`). The probe timeout test uses a deterministic atomic pgid publish (`V072-TEST-002`). `_trusted_tool_path` emits safe diagnostic messages and is covered by 4-mode (`0700`/`1777`/`0775`/`0777`) tests (`V072-SEC-002`). GitHub Actions moved to Node 24 (`actions/checkout@v7`, `actions/setup-python@v7`) with a Windows test-slice coverage guard that preserves the 7/7 CI matrix (`V072-CI-001`).
- **Operational resilience.** `oksoko council retry --retry-held <member>` is an explicit operator opt-in for safe read-only Round 2 missing evaluations; default `held` protection is unchanged (`V072-RUNTIME-003`). Heartbeat contention deadline exhaustion now fails closed as `lease_lost` (`V072-RUNTIME-004`). Read-only worker prompts omit the unusable `oksoko report` hint (`V072-RUNTIME-005`).
- **Documentation.** Documented TD-02 (read-only auditor constraints and the recommended independent verification evidence), `--retry-held`, and `quota history` limits.

## [0.7.1]

Local release candidate for reliability and documentation. Adds project-scoped quota history, explicit council completeness and strict validation, indexed second-round review, provider diagnostics, task-ID lookup and bilingual installation guidance. Panel design and quota visualization are deferred to v0.8.0.

## [0.7.0]

Reliability and continuity release. Multiple agent profiles implemented the changes in isolated slices; an independent auditor profile that contributed no code audited the combined candidate.

- **Handover continuity (P-01, P-07).** Successor director prompts now receive the right project/task/attempt checkpoint with dedicated per-section budgets and checkpoint ID provenance for `summary`, `next_step`, `completed_items`, `pending_items`, `decisions`, `test_evidence`, `failed_attempts`, and `open_issues`, without duplicating `summary` or letting long human notes displace structured fields. Manual `oksoko handover` no longer shadows a richer working checkpoint, and `rerun --from-checkpoint` followed by quota failover delivers the latest valid progress from the current attempt. Added an offline final-prompt regression suite (`tests/test_v070_handover_continuity.py`).
- **Lossless council finding tracking (P-02).** Council framing measures real UTF-8 byte sizes including framing tags and HTML escaping. Findings are indexed with source-namespaced IDs, delivered index-first with bounded chunking when needed, and tracked per disposition (`accepted`, `rejected`, `merged`, `unaddressed`) with bounded reprocessing of missing items. Incomplete coverage or truncated upstream reports are surfaced explicitly in `summary.json` and block automatic `--fix` or positive audit completion.
- **Council configuration, diagnostics, retry, and 2-round flow (P-16).** `oksoko council run` supports per-member `profile@model:effort` and `:highest` overrides without mutating persistent config, distinguishes requested/sent/runtime-verified values (`UNKNOWN` when unverified), deduplicates shared quota pools, records distinct masked failure codes (`spawn_error`, `timeout`, `nonzero_exit`, `eligibility_denied`, `parse_error`, `missing_report`, `truncated_output`, `quota_wait`, `cancelled`), adds `oksoko council retry ID` to re-run only failed/skipped reviewers while preserving completed reports and invalidating stale synthesis, and adds optional bounded `--rounds 2` with frozen Round 1 sources and cited dissent.
- **Decision lifecycle and non-destructive history (P-04).** Added a separate decision relation table that preserves five-column `entries` compatibility for legacy writers. Explicit owner actions record `supersede` and `reject` separately from intentional deletion without turning conflict resolution (`keep_left`/`keep_right`) into automatic supersession. Active decisions rank ahead of superseded/rejected entries in default search and handover context while authorized history views preserve full old text and provenance.
- **Auto-success rationale and MCP checkpoint scope (P-08, P-03).** Automatic success checkpoints record explicit owner decision references by ID or `"No rationale recorded"` without copying raw agent replies or resurrecting deleted private entries. `oksoko_checkpoint` accepts optional bounded `failed_attempts` and `open_issues` while keeping `test_evidence` closed to agent claims and preserving read-only mode.
- **Turkish search and technical redaction accuracy (P-05a, P-06).** Fixed `İ`/`I`/`ı` and NFC/NFD normalization in workspace memory search so Turkish words (`İstanbul`, `ŞEHİR`, `IĞDIR`) no longer split mid-word or diverge between FTS5 and fallback paths, with matched-term snippet windowing and unmodified stored text. Narrowed `redact_secrets` to allow exact harmless technical assignments (`tokenize='ascii'`, `max_tokens=4096`, `token_budget: 3000`, `tokenizer=bpe`) while keeping synthetic secrets and secret keys fail-closed.
- **Documentation and first five minutes (P-09).** Added verified `oksoko try` (clearly marked simulated offline demo) and first read-only real-provider examples to `README.md` and `docs/tr/README.md`, plus handover saved-vs-delivered-vs-`oksoko_read_memory` and council diagnostics tables in `docs/USAGE.md`.

## [0.6.9]

Fixes from the first live Telegram test of 0.6.8. Agents wrote the changes; an agent that wrote none of them audited them.

- **Telegram project names.** Only real Turkish suffixes count after a project name, so a short name such as "DEN" no longer matches "deneme". A longer name wins only when the matches overlap; independent names still bring up the project picker.
- **Telegram review messages.** A write job reported as `no_changes` no longer carries the warning that running it again could repeat a change; it suggests sending the task again with clearer instructions.
- **Telegram summaries.** The agent that summarizes a write job now also receives the original request. It is asked to report the verified changes and any part of the request that was not done, and to leave out remarks about its own access.

## [0.6.8]

Agents wrote the changes in separate checkouts. An agent that wrote none of them audited the result twice.

- **Project chats.** With a project selected, the chat composer stays available. The first message files the chat under that project. When possible, each turn reads a fresh, filtered, read-only copy of the project, taken under a read lease. Hidden paths, provider settings, credentials, links and separately registered projects inside it are left out, and the copy is removed after the turn. If the copy is unavailable, the chat answers without it and says so. Project chats follow the project's providers, routing policy and failover setting. Assign work from a project chat follows the project's policy and preselects its folder when the folder is under the work-folder root.
- **Council command.** `oksoko council run BRIEF` runs read-only reviews with the available agents, has a chair merge the findings, and with `--fix` has one writer prepare an isolated change and a separate agent audit it. The change waits for your approval. A safety refusal, or a quota stop after a result, ends that phase and keeps any prepared change for review. `council status` and `council show` read the results.
- **Member failover.** When quota stops a member before it produces a result, an eligible agent can take over that stage if automatic failover is on. Otherwise Oksoko says that another agent could take it. Provider safety-policy refusals are recognized and are never handed to another agent. Quota that runs out after a result sends the task to review instead of running it again.
- **Writes that changed nothing.** A write task that ends without changing a file goes to review with the reason `no_changes` instead of succeeding. `--allow-no-changes` keeps the old result for intentional no-op runs.
- **OpenCode.** The free-model check works again with the current model list, runs once per attempt, and the reply is the full final message.
- **Codex errors.** A structured terminal error stays the primary reason, so unrelated stderr text cannot trigger quota failover.
- **Project policy changes.** Changes to a project's allowed providers or routing policy are serialized with launch, so a revoked provider cannot start a chat or job afterwards.
- **Turkish text.** Telegram, the Mini App and the panel address the user with "siz". Buttons and titles keep their short form.

## [0.6.7]

- **Stale Codex holds.** A runtime quota hold on a Codex profile ends after its reset time when the Codex app server reports available quota for the same profile and pool and explicitly allows ordinary use. Before, a hold that had lost its account identity in a conflicting merge stayed until manual cleanup, and `quota recover` refused it.

## [0.6.6]

A council of agents reviewed Oksoko end to end, and an agent that wrote none of the changes audited them.

- **Clear reasons and next steps.** Failed and blocked jobs show why they stopped and what to do next, in the Panel, CLI, Telegram, and Mini App. Agent cards use the same checks as dispatch, so "Ready" means the agent can take work. `status`, `doctor`, `quota`, `config`, `try`, and `bot status` accept a trailing `--json`.
- **Grok chat (#21).** Oksoko refuses Grok `chat_only` runs before launch and explains why: Grok loads the operator's global rules into every session, and Oksoko has no verified way to turn that off.
- **Telegram.** Jobs are called failed only when the task ledger confirms it. Uncertain results go to review, and every rerun needs a second confirmation. Results and approval cards survive network failures. A removed member cannot return during setup. The Mini App shows full answers with host paths shortened.
- **Quota and routing.** Stale readings from one Codex seat no longer block its siblings. Personal Codex holds end after their reset time. Status pages never probe providers. Codex model lists come from the live catalog.
- **Deliveries.** Unrelated local changes and unused Git filters no longer block apply. Excluded files are reported before Apply. Linked worktrees use a recovery journal that older versions refuse to overwrite. See [Known Limitations](KNOWN_LIMITATIONS.md#current-limits) before downgrading.
- **Panel.** Simpler first run, phone layout, agent selection, sign-in, and quota pages, with consistent Turkish wording. An agent can be allowed for a project in one step.
- **Docs and CI.** All user documentation is available in Turkish under [`docs/tr`](docs/tr/README.md). Completed design notes and older verification records moved to the [archive](docs/archive/README.md), and the smoke test plan is now part of the [release checklist](docs/RELEASE_V1_CHECKLIST.md). The macOS test suite runs on every push and pull request.

## [0.6.5]

- **Grok Build & OpenCode Field Bug Fixes (#19, #20):**
  - **Grok Version Channel & `~/.grok` UPG Permissions (#19, `src/oksoko/adapters/grok.py`):** Extended `_GROK_VERSION` to accept trailing release-channel tags (e.g. `grok 1.0.106 (f5c6f2a85b5a) [stable]`) and accepted owner-only User Private Group (`0775`, single-member group) `~/.grok` directories while rejecting world-writable/shared-group/symlinked directories and keeping `~/.grok/auth.json` strictly `0600`.
  - **No-Telemetry Explicit Worker Admission Under `hard_quota_threshold_pct` & Blocked Reason Surfacing (#20, `src/oksoko/core.py`):** Exempted explicitly dispatched non-`SUBSCRIPTION` adapters without percentage quota telemetry (`quota_telemetry == UNSUPPORTED`, e.g. `opencode`, `grok`, `kimi`, `ollama`) from `hard_quota_unknown` denial while still enforcing exhausted/429 holds and keeping `hard_quota_threshold_pct` strictly fail-closed for all `SUBSCRIPTION` adapters; surfaced `w_res["error_message"]` on `BLOCKED` TEAM worker subtasks (`tests/test_v065_grok_and_opencode_issues.py`).

## [0.6.4]

- **macOS LaunchAgent / Linux `systemd` One-Click Sign-In & Service-Managed Update Guidance:**
  - **Sign-In CLI Resolution & `PATH` Augmentation (`src/oksoko/auth_flow.py`):** Added `AuthFlowService._resolve_binary()` to resolve official sign-in CLIs (`kimi`, `grok`, `claude`, `codex`, `agy`) via adapter `_find_binary()` and `PlatformAdapter.candidate_bin_dirs()` (such as `~/.local/bin` and `/opt/homebrew/bin`), and prepended the resolved binary directory plus existing candidate bin directories to the spawned sign-in subprocess `PATH` so one-click sign-in works under minimal macOS LaunchAgent and Linux `systemd --user` environments (`tests/test_v064_signin_path_and_update_ui.py`).
  - **Service-Managed Update Guidance (`src/oksoko/ui/static/js/views/settings.js`, `i18n.js`):** When a newer Oksoko release is available on a service-managed installation (`apply_supported: false`), **Settings → Devices & Updates** now displays localized guidance (`updateManualHint`) and a verified GitHub Release download button (`openRelease`) instead of leaving the card blank.

## [0.6.3]

- **Optional CLI Panel Sign-In, Billing-Ack & Worker-Only Solo Jobs:**
  - **Grok Build (`1.0.106+`) & Kimi Code (`2.9.1+`) Fail-Closed Probes & Panel Sign-In:** Added fail-closed default access probes for Grok (`~/.grok/auth.json` OIDC key, rejecting API-key mode as `paid_api`) and Kimi Code (`~/.kimi-code/credentials/kimi-code-env-<hex>.json` + `device_id`, read-only `bwrap` bind-mounting, short-lived access + refresh token support), wired one-click device-code sign-in (`grok login --device-auth`, `kimi login --region global`) and account-scoped `billing-ack` into `auth_flow.py`, `onboarding.py`, `panel_i18n.py`, and `agents.js` while keeping named/clean profiles restricted to native adapters (`claude`, `codex`, `agy`).
  - **Gemini CLI `--skip-trust`:** Injected `--skip-trust` into `GeminiCLIAdapter._launch_command` so untrusted workspaces do not silently downgrade `--approval-mode plan`.
  - **Worker-Only `SOLO` + `READ_ONLY` Explicit Dispatch:** Allowed explicit single-turn `Mode.SOLO` + `PermissionScope.READ_ONLY` jobs on `explicit_dispatch_only` worker-capable adapters (e.g. `opencode`, `grok`, `kimi`) via `solo_read_worker_only` in `core.py` while keeping `TEAM`, `WORKSPACE_WRITE`, `CHAT_ONLY`, automatic routing, failover, and resume strictly `director_capable` (`tests/test_v063_optional_auth_and_panel_jobs.py`).
- **Clean-Environment Browser Audit Fixes:**
  - **Billing-Ack Restart Persistence:** Persisted `account` digest and `profile_only` in `panel_verified_agents.json` (`onboarding.py`) so Grok/Kimi subscription confirmations survive Panel restarts.
  - **DOM Hygiene & Mobile/Localhost UX:** Filtered falsy values before DOM insertion in `settings.js` and `setup-modal.js` (eliminating literal `"null"`/`"false"`), fixed `< 640px` mobile header overlap and added topbar right-edge fade mask (`views.css`), cached absent Ollama reachability per session to stop repeated `503` probes (`agents.js`), and expanded the access-key `<details>` by default on `127.0.0.1`/`localhost` (`app.js`).
- **Independent Audit (`GO`):** Audited via OpenCode (`opencode/deepseek-v4.1-flash-free`, `--agent plan --pure`, `0 Critical / 0 High`): remediated Medium Kimi billing-ack scoping (bound Kimi account identity to credential `user_id`/JWT `sub` + `device_id` and fail-closed on multiple credential files) plus Low hardening (`grok.py` `.grok` dir `lstat`/`0o022` check & surrogate-safe hashing, `onboarding.py` 64-hex verification-cache validation).

## [0.6.2]

- **Panel Provider Installs & Agents UI Bug Fixes:**
  - **Real In-Panel Package Installs:** Added approval-gated package installs in `provider_install.py` for **OpenCode** (WinGet `Anomaly.OpenCode` / Homebrew formula `opencode`), **Gemini CLI** (`npm install -g @google/gemini-cli`), **Qwen Code** (`npm install -g @qwen-code/qwen-code`), and **Aider** (`uv tool install --force aider-chat` with manual fallback when `uv` is unavailable). Manual-only links (`kimi`, `grok`, or missing package manager) now display **"Install Guide" / "İndirme Sayfası"** instead of **"Install" / "Kur"** so users are never misled (`tests/test_v062_provider_installs_and_agents_ui.py`).
  - **Top Bar Overflow Fix:** Filtered uninstalled optional providers out of the top health bar (`app.js`), falling back to core providers only when none are installed yet.
  - **Agents & Quota Clarity:** Added `Grok` display name, switched unconfigured API providers (`OpenRouter`, `Gemini API`, `DeepSeek`) from *"Not Installed"* to **"Not Configured" / "Yapılandırılmadı"**, and split the `Agents & Quota` page into **installed/active agents** on top and **Optional Providers & Local Models** below.
  - **Antigravity (`agy`) Panel Sign-In Fix:** Fixed `SIGN_IN["agy"]` to launch `agy --print "Reply OK."` (instead of the non-existent `agy auth login` subcommand) and updated `_INPUT_CODE` / UI `maxlength` to accept Google OAuth authorization codes containing `/` (e.g. `4/0A...`).
  - **Issue #18 Fixes (Stale Negative Verification Cache & Source-Install Auth Broker):** Stopped persisting negative (`authenticated != True` / `installed == False`) verifications in `panel_verified_agents.json` for 24h (`onboarding.py`), kept the **Verify now** button alongside **One-click sign-in** on sign-in-required cards (`agents.js`), and propagated `PYTHONPATH` when spawning `oksoko.auth_broker` (`auth_broker.py`) so source-installed wrappers/LaunchAgents can always start the local sign-in broker.

## [0.6.1]

- **Complete Web Panel Parity (Zero-Terminal Coverage of All Core Features):**
  - **Shared Work 7-Mode UI:** Expose all 7 workflow modes (`analysis`, `auto`, `council`, `court`, `tournament` 2–4 candidates, `shadow`, `autopilot` schedule & digest approval), folder/file/image attachments, full *"Who did the work?"* attribution, Cancel/Resume/Review/Telegram-share actions, and workspace-scoped chats (`tests/test_v061_panel_shared_work_ui.py`).
  - **Agents, Profile Removal, Diagnostics & Expanded Installs:** Add named profile removal (`DELETE /api/agents/profiles/<name>`), custom `name`/`label` on Add Account, `billing-revoke`, read-only `doctor` diagnostics, Ollama (WinGet/Homebrew) & optional provider install plans, and locked `adapter-config` UI for local Ollama & API providers without storing raw secrets (`tests/test_v061_panel_agents_and_installs.py`).
  - **One-Click Oksoko Skill & MCP Client Integration:** Package canonical `SKILL.md` (`src/oksoko/assets/skills/oksoko/SKILL.md`), add `src/oksoko/integrations.py` for symlink-safe Skill and MCP preview/diff/apply/remove across Claude Code, Codex, and Antigravity, and wire **Settings → Integrations** (`tests/test_v061_skills_and_mcp_integrations.py`).
  - **Projects Ops, Fleets, Reports, Guardian, Rerun, Handover, Artifacts & Update Apply:** Expose all 8 workspace types, project-scoped settings/pause, controlled job options, `route-explain`, `guardian`, `reports`, `rerun` preview/confirm, `handover`, `artifacts`, saved `fleets` + multi-worktree patch comparison, disposable demo apply, and guarded `update apply` (`tests/test_v061_panel_projects_ops_and_fleets.py`).
  - **Real Connectors & Workspace Media in Panel:** Expose `github`, `gitlab`, `web_research`, and `custom_api` connectors with project-scoped process-local grants, HTTPS host allowlist, preview, and single-use approval tokens, plus `MediaExtractor` tool discovery and workspace-confined extraction (`tests/test_v061_panel_connectors_and_media.py`).
  - **Memory Browser/Conflicts, Searchable Journal & System Maintenance:** Expose 4-layer Memory browser/search/edit/delete/export, owner-reviewed conflict queue (`keep_left`/`keep_right`/`keep_both`/`dismiss`), per-chat memory clear, searchable/exportable/prunable journal logs, and read-only system paths & ownership report (`tests/test_v061_panel_memory_logs_and_maintenance.py`).
- **Independent Audit (`GO`):** Audited via OpenCode (`subq-savant-1.4-free`, read-only): **GO** (`0 Critical / 0 High / 0 Medium`); fixed both Low items (`L1` streaming journal disconnect guard, `L2` reserved env var rejection in `validate_credential_env`).

## [0.6.0]

- **3-OS Zero-Terminal Double-Click Installers & Panel CLI Install Parity:**
  - Add macOS double-click installer (`Install-Oksoko.command`), user-scoped LaunchAgent (`io.oksoko.panel.plist`), Homebrew in-panel CLI installation (`provider_install.py` for `claude` and `codex`, fail-closed manual fallback for `agy`), and `oksoko web open` macOS LaunchAgent support (`tests/test_v060_macos_panel_install.py`).
  - Add Linux double-click installer (`Install-Oksoko.sh`), user-scoped `systemd --user` panel service + `.desktop` launcher entry, `oksoko web open` Linux systemd support, missing/outdated Python 3.11+ refusal without touching system packages, and Setup modal optional provider offers with IDE-only vs. CLI distinction (`tests/test_v060_zero_terminal_install_parity.py`).
  - Refine Panel account status (`Not enabled` + `Open routing` link instead of `Settings conflict`), refresh `/api/quota` from agent cards, and surface plan-approval progress copy (`planApplying`).
- **Complete Provider Adapter Matrix (Fail-Closed):**
  - Add **Kimi Code CLI** (`src/oksoko/adapters/kimi.py`), **DeepSeek** (`src/oksoko/adapters/deepseek.py`), and **Gemini API free-tier** (`src/oksoko/adapters/gemini_api.py`) with shared pinned-HTTPS TLS (`_pinned_https.py`) and verified-API billing guards (`_verified_api.py`), plus capability-based free-tier paid-hold persistence (`tests/test_v060_remaining_providers.py`).
- **Scoped Connectors, Office/Media Limits & SDK 1.0 Compliance Kit:**
  - Add SSRF-protected, approval-gated **GitLab** and **Custom Scoped HTTP/MCP-API** connectors (`src/oksoko/connector_scoped_api.py`).
  - Add pure-stdlib Office XML extraction (`.docx`, `.pptx`, `.xlsx` with zip-bomb/XML/deadline caps) and per-category media size/resource limits in `src/oksoko/media_pipeline.py`.
  - Add third-party **Adapter SDK 1.0** and **Connector SDK 1.0** compliance runner (`src/oksoko/sdk_compliance.py`) (`tests/test_v060_connectors_media_sdk.py`).
- **Independent Audit (`GO`):**
  - Audited via OpenCode (`opencode/subq-savant-1.4-free`, `--agent plan --pure`): **GO** (`0 Critical / 0 High / 0 Medium`); fixed Low findings (`_text` pre-decode `max_text_bytes`, Windows `:` filename skip in Kimi probe, capability-based `is_free_tier`).

## [0.5.9]

- **Live OpenCode & New Fail-Closed Provider Adapters:**
  - Upgrade `OpenCodeAdapter` (`src/oksoko/adapters/opencode.py`) with safe default free-model discovery (`opencode models` → verified `opencode/*-free` models, `~/.opencode/bin` lookup) and isolated-worktree `workspace_write` support while keeping paid API keys fail-closed (`tests/test_v059_opencode_live_adapter.py`).
  - Add fail-closed, stdlib-only adapters for **Gemini CLI** (`src/oksoko/adapters/gemini_cli.py`), **Qwen Code** (`src/oksoko/adapters/qwen.py`), **OpenRouter** (`src/oksoko/adapters/openrouter.py` with strict `:free` vs. budget-capped opt-in paid separation and pinned HTTPS TLS), and **Aider** (`src/oksoko/adapters/aider.py` with isolated-worktree write safety and loopback-only local model checks) (`tests/test_v059_gemini_and_qwen_adapters.py`, `tests/test_v059_openrouter_and_aider_adapters.py`).
- **Windows Panel CLI Install, Accounts & Double-Click Installer (PR #17):**
  - Add approval-gated missing-CLI installation from the Web Panel (`src/oksoko/provider_install.py`, `GET/POST /api/agents/<provider>/install` with official pinned WinGet packages and `--scope user`), in-panel **Add account** creation, double-click `Install-Oksoko.cmd` (`scripts/install.ps1 -InstallPython -OpenPanel` + Start menu shortcut + `uninstall.ps1` cleanup), and `oksoko web open` private launcher (`tests/test_windows_panel_fixes.py`).
  - Fix Windows `doctor` Claude `statusLine` guidance, clear `adapter_fault_isolated` quota records when a working probe returns, and surface `missing_root` explanations in the Panel folder picker.
- **Independent Audit Hardening (`M1`, `L1`, `L2`, `L3`):**
  - Add locked read-modify-write `update_global_config()` (`src/oksoko/config.py`) for Panel toggle/runtime-settings handlers (`M1`), eliminate fd double-close on corrupt private panel JSON files (`L1`), clean up child processes/fds/locks if `AuthFlowService` thread start fails (`L2`), and wire safe fail-closed default probes for Gemini/Qwen/Aider (`L3`) (`tests/test_v059_audit_remediation.py`).

## [0.5.8]

- **Per-Seat Quota Pool Separation (Codex, Claude, Antigravity):**
  - Distinguish independent Team/Business seats sharing an organization/workspace account ID via hashed `seat_scope` and independent active quota window resets (`_independent_seat_windows()`), including seat-scoped handling of `workspace_owner_credits_depleted` when the seat's own window is exhausted (`spendControlReached=False`), while keeping fail-closed merging whenever seat independence cannot be proven (`tests/test_v058_per_seat_quota_pools.py`).
- **Quota Handoff Timeline Cards & Proof (Claim vs. Evidence) View:**
  - Surface structured SQLite failover/handover decisions (`src/oksoko/timeline.py`) in the Panel timeline API and UI (stopped provider, qualification reason, checkpoint, `observed`/`estimated`/`unknown` reset timing, never inventing zeros for unobserved usage/cost).
  - Add read-only claim-vs-evidence verification (`src/oksoko/proof.py`) classifying final-message test/build/lint claims as `verified`, `contradicted`, or `unverified` alongside delivery review, with digest-bound rerun guards (`tests/test_v058_handoff_cards_and_proof.py`).
- **Panel-First Offline Demo (`oksoko try`) & Mid-Turn Worker Reports (`oksoko report`):**
  - Add strictly isolated disposable `FakeAdapter` demo (`src/oksoko/demo.py`, `oksoko try`, `POST /api/demo/try`) demonstrating live progress, simulated quota failover, and digest-bound patch approval without touching real state (`tests/test_v058_offline_demo.py`).
  - Add attempt-bound, secret-redacted, bounded mid-turn worker reports (`oksoko report` for `checkpoint`, `needs_input`, `stuck`, and advisory-only `done`) with coalesced director notifications (`tests/test_v058_worker_reports.py`).
- **Warm Codex Pilot, Reviewed Memory Retrieval & Saved Roster Presets:**
  - Add stdlib JSON-RPC warm `codex app-server` pilot (`src/oksoko/warm_codex.py`) strictly limited to `chat_only`/`read_only` scopes with profile/workspace/account binding, idle process-group reaper, cursor/delta reconstruction, and SQLite `prepared -> submitting -> accepted -> outcome_unknown` replay-blocking continuity receipts (`tests/test_v058_warm_codex_pilot.py`).
  - Add workspace-scoped `sqlite3` FTS5 (with deterministic fallback) memory retrieval with source references and an owner-reviewed conflict queue (`oksoko memory search|conflicts|resolve`, `tests/test_v058_memory_search_and_conflicts.py`).
  - Add saved roster presets (`src/oksoko/fleets.py`, `oksoko agents fleet-save|fleet-list|fleet-preview|fleet-remove`) and approval-bound multi-worktree patch comparison from a shared base commit (`tests/test_v058_fleets_and_patch_comparison.py`).

## [0.5.7]

- **Unified Modern Web Panel & Zero-Terminal Experience:**
  - Replace the split `/` + `/projects` UIs with a single modular, zero-dependency ES-module SPA (`src/oksoko/ui/static/`) featuring the "Oksoko Warm Command" Petrol/Cream/Copper design system, explicit Light/Dark theme switcher (WCAG AA >= 4.5:1 verified), clean sans-serif typography, integrated left-rail Recent Chats, first-class Agent & Quota cards with circular SVG quota rings, 3-step First-Run Setup modal, and mobile bottom navigation.
  - Enforce the **Zero-Terminal Rule** across both AI-chat onboarding (`AI_INSTALL.md`, `skills/oksoko/SKILL.md`) and the Web Panel (`src/oksoko/auth_flow.py`, `src/oksoko/auth_broker.py`): one-click official CLI OAuth sign-in relay (domain-pinned HTTPS URL + device code), one-click 24h billing acknowledgement (`paid_api` fail-closed), one-click isolated `0700` clean profile creation, 8-char single-use device pairing codes (`oksoko web --pair` & `oksoko web pair`), 7-day hashed persistent panel sessions, and 24-hour persistent agent verification.
  - Add in-panel **Runtime Settings** (`GET/POST /api/settings/runtime`: `auto_failover`, `auto_resume_default`, cross-account failover, hard quota guard, reserves, timeouts, parallel workers, `agy_model`), per-agent **Pause / Enable** toggles, task **Cancel / Resume** routes, `PanelServer.allow_reuse_address = True`, and 30-minute default Claude `statusLine` freshness (`1800s`).
- **Zero-Friction Telegram Pairing & Refreshed Mini App:**
  - Replace the manual numeric-ID Telegram form with a guided `@BotFather` + QR / `t.me/<bot>?start=<code>` pairing wizard (`src/oksoko/telegram_pairing.py`), live test message ping, single-poller lock coordination, and bot service controls; refresh the Telegram Mini App (`src/oksoko/telegram_miniapp.py`) with Oksoko tokens, filter tabs (`Tümü` / `Kotalar` / `İşler`), and color-coded quota bars.
- **Windows Issue #16 Fix:**
  - Replace the POSIX-only `st_mode` write-bit check in `auth_profiles.validate_config_root` with Win32 ACL verification on Windows so `oksoko agents profile-add` and panel clean-profile creation work natively on Windows, accept strictly read-only ACEs for the machine-local `CodexSandboxUsers` group (verified via `LookupAccountNameW` + `EqualSid`), and read non-secret provider config files with `private=False` integrity checks (`tests/test_v057_windows_issue16.py` wired into Windows CI) (#16).

## [0.5.6]

- Fix Antigravity (`agy`) quota routing when `model=default` and epoch-0 (`1970-01-01T00:00:00Z`) placeholder pools appear, so `MAX_QUOTA` uses real `agy` pool telemetry rather than falling back to provider priority, and display the last stale Claude statusLine reading with age in `oksoko quota` while keeping routing fail-closed (#15).
- Harden Windows runtime security and UX: narrow Windows 11 AppContainer capability SID allowance to derived `S-1-15-3-*` SIDs (rejecting short well-known `S-1-15-3-1..16`), add `private=False` for shared project file reads (`memory.py`, `context_bundle.py`, `work_folders.py`) while keeping state/config strictly private, expand Windows 8.3 short paths (`GetLongPathNameW`) before sensitive-file filtering, replace `os.kill(pid, 0)` in `telegram_bot.py` with `PlatformAdapter.is_pid_alive`, and support custom `-InstallDir` across `uninstall.ps1`, `windows_install.py`, `update_install.py`, and `interactive_update.py`.
- Finalize the fail-closed OpenCode CLI adapter (`src/oksoko/adapters/opencode.py`) with `--agent plan --pure` read-only flags, real multi-line JSONL stream parsing, and pre-truncation secret redaction.

## [0.5.5]

- Port Windows runtime paths (`memory_layers.py`, `memory.py`, `conversation.py`, `work.py`, `outcomes.py`, `artifacts.py`, `context_bundle.py`, `telegram_bot.py`, `work_folders.py`, `interactive_update.py`) to `PlatformAdapter` so Panel, Work, Conversations, Memory, Artifacts, Outcomes, Telegram Bot, and Interactive Update work natively on Windows without POSIX-only `os.getuid` / `os.O_DIRECTORY` / `os.O_NOFOLLOW` calls (#10, #13, #14; Audit H-1, L-2), and add operational Windows runtime tests to Windows CI (Audit M-3).
- Fix Windows crash/interrupt recovery (`WindowsPlatform.verify_or_stop_attempt`) so dead or recycled PIDs from a terminated supervisor process recover cleanly instead of blocking `cancel` and new runs with `"Cannot verify shutdown of Windows process group"` (#11).
- Harden Windows SQLite `-wal`/`-shm`/`-journal` sidecar verification against transient Win32 sharing/delete-pending races while immediately failing closed on `UnsafePathError` (#12), and extend SQLite sidecar ownership/mode checks to POSIX (Audit L-4).
- Allow inherited Windows 11 AppContainer Capability SIDs (`S-1-15-3-*`) on verified-owner ancestors/leaves while continuing to reject untrusted principals with offending path and SID diagnostics, add `%LOCALAPPDATA%\Microsoft\WinGet\Links` to `WindowsPlatform.candidate_bin_dirs()`, add `-InstallDir` to `scripts/install.ps1`, and include redacted diagnostic detail in `NativeContext.capture` errors.
- Apply independent security audit hardening: isolate Claude discovery probes (`claude --version`, `claude auth status`) in a neutral working directory (Audit M-1), reject group/world-writable POSIX state roots (`st_mode & 0o022`, Audit M-2), apply `hard_quota_threshold_pct` uniformly to explicit-dispatch-only providers (Audit L-1), enforce total deadline & lock release on Telegram setup probes (Audit L-5), and update `docs/SECURITY.md` and `KNOWN_LIMITATIONS.md` (Audit L-3).
- Add the fail-closed, explicitly selected OpenCode CLI adapter (`src/oksoko/adapters/opencode.py`) with zero-overage billing guards and Adapter SDK `1.0` validation.

## [0.5.4]

- Fix Windows managed worker PID registration (`StateStore.update_attempt_pid` using `PlatformAdapter.is_managed_process_group` instead of POSIX-only `os.getsid`) and Windows SQLite `-wal`/`-shm`/`-journal` sidecar verification with leaf-only `FILE_SHARE_DELETE` and bounded transient-unlink retry (#9).
- Add user-scoped Windows Task Scheduler background service management (`src/oksoko/windows_services.py`, `-InstallServices` / `-RemoveServices` in `scripts/install.ps1` and `scripts/uninstall.ps1`, `-InstallPython` bootstrap in `scripts/windows-python.ps1`) and PyPI/wheel packaging metadata updates.
- Add the Panel First-Run Setup Wizard and Step-by-Step Telegram Setup Wizard (`src/oksoko/setup_wizard.py`, `src/oksoko/web.py`, `src/oksoko/web_ui.py`, `src/oksoko/panel_i18n.py`) with English and Turkish localization, masked token handling, and explicit E2EE guidance.
- Add loopback-only Ollama local model discovery (`/api/tags`, `/v1/models`) with RAM-fit checks and Panel model selection, plus workspace-isolated local media and document extractors (`pdftotext`, `ffprobe`, `ffmpeg`, `whisper`, `magick`) in `src/oksoko/media_pipeline.py`.
- Add approval-gated GitHub (`src/oksoko/connector_github.py`) and SSRF/DNS-pinning-protected Web Research (`src/oksoko/connector_web_research.py`) connectors, bounded permission-safe `COUNCIL` / `COURT` / `AUTOPILOT` orchestrators (`src/oksoko/modes_advanced.py`), and a fixed-seed Arena Benchmark runner with matched single-agent control (`src/oksoko/arena_benchmark.py`).
- Fix macOS CI test portability (`test_mcp_and_cli.py` temp symlink resolution and `test_v053_windows_codex_quota.py` `/bin/ps` subprocess passthrough).

## [0.5.3]

- Fix Windows Claude quota probing failing with `AttributeError: module 'os' has no attribute 'O_DIRECTORY'` in `src/oksoko/claude_statusline.py`, using pinned directories, verified ACLs, and atomic updates on Windows while preserving POSIX descriptor-relative checks (#7).
- Fix Windows Codex quota probing failing with `AttributeError: module 'os' has no attribute 'getpgid'` in `src/oksoko/adapters/codex.py`, using Windows process creation flags, Windows-compatible stdout reads, and `PlatformAdapter` process-group termination (#8).

## [0.5.2]

- Distinguish unprobed offline dry-runs (`billing_unprobed` with cached `usable_pct` and clear `--probe` guidance) from real billing refusals in `oksoko route explain`, and add an opt-in read-only `--probe` flag to verify live sign-in and billing evidence before previewing routing (#4).
- Add bounded retry waiting (`wait_seconds` in `StateStore.checkpointed_read` and a 2.5s bounded retry loop in `oksoko route explain`) so read-only route explanations ride out transient WAL activity while `oksoko web` is running (#5).
- Report refused providers in `oksoko doctor` and `oksoko agents list` as `refused (settings override)` / `refused (project context)` (and expose `settings_override_blocked`, `project_context_blocked`, and `refusal_reason` in JSON) instead of displaying them as `missing` / `installed=False` (#6).

## [0.5.1]

- Fix Windows `mcp-serve --read-only` (and other read-only state commands) failing on checkpointed SQLite databases by automatically using `mode=ro&immutable=1` when no `-wal` sidecar is present, while keeping the fail-closed WAL guard for explicit immutable views (#2).
- Fix Windows Claude Code verification failing on domain-joined PCs where `C:\Users\<user>` is owned by `NT AUTHORITY\SYSTEM` by verifying `path.parent` as an ancestor directory in `open_verified_file()`, while keeping strict leaf ownership and private DACL verification on `.claude.json` itself (#3).

## [0.5.0]

- Add native Windows PowerShell installation and uninstallation (`scripts/install.ps1`, `scripts/uninstall.ps1`, `scripts/windows-python.ps1`) creating an owned user-local `%LOCALAPPDATA%\oksoko\bin\oksoko.cmd` wrapper pinned to a verified Python 3.11+ interpreter, refusing foreign files and reparse points, and supporting `-PurgeState` / `-DryRun` via existing state ownership checks.
- Extend verified source updates (`update_install.py`) to recognize owned user-local Windows `.cmd` wrappers alongside POSIX wrappers with atomic replacement and `previous-wrapper.cmd` rollback retention.
- Add deterministic evidence-based `(provider, model, effort)` selection (`smart_routing.py`) using verified outcome pass rate, latency, token usage, and recency with automatic fallback to quota routing when comparable evidence is insufficient, plus an optional opt-in `hard_quota_threshold_pct` fail-closed admission cutoff alongside the existing advisory low-quota warning.
- Add live mid-task handover execution (`handover_exec.py`) preserving completed stage/subtask evidence without replay under strict quota, reserve, permission, and billing gates, plus an automated post-task `acceptance_criteria` runner (`acceptance.py`, strictly `shell=False`, workspace-confined, timeout/output bounded, secret-redacted, SHA-256 digest-bindable).

## [0.4.9]

- Add an expandable "Who did the work?" ("İşi kim yaptı?") delegated subtask attribution summary across Panel (EN/TR), CLI, and MCP work output, reporting per-subtask profile, actual model, reasoning effort, token counts, retry/provider-switch attribution, and labeled before/after account quota window observations without extra probes.
- Add optional-provider discovery distinguishing Antigravity IDE-only installations from usable CLIs with OS-specific guidance and policy-blocker fallbacks, plus configurable 2–4 candidate anonymous Arena/Tournament runs with fixed-rubric score aggregation.
- Add a fail-closed, fixture-first Grok Build adapter (discoverable when installed, read-only default, zero-overage guard, outside automatic routing), host RAM and concurrency guardrails (`max_concurrent_requests`, `max_model_memory_gb`) for local OpenAI-compatible/Ollama models, and a fail-closed extended provider catalog (Kimi Code, DeepSeek, Qwen Code, Gemini CLI, Aider, OpenCode, OpenRouter, Gemini API free-tier).
- Version the Agent Adapter SDK (`1.0`) and Tool Connector SDK (`1.0`) with programmatic offline verifiers (`verify_adapter_contract`, `verify_connector_contract`), five offline reference connector descriptors, a workspace-isolated media/document validator (`media_pipeline.py`), and the Hermes Agent MCP bridge evaluation note.

## [0.4.8]

- Offer the latest stable update before interactive Panel and terminal requests. Submissions remain available when the release service is unavailable.
- Report release status before native MCP and ACP dispatch. Preserve a pending request through the operator's confirmation and reconnect.
- Add explicit, verified updates for user-local Linux and macOS source wrappers, including a legacy bootstrap helper and a retained rollback wrapper.
- Guide packaged and service-managed installations through their existing deployment procedures.

## [0.4.7]

- Preview a redacted, size-limited line diff of a verified isolated-worktree deliverable in the project Panel. Applying changes still requires explicit approval tied to the manifest digest.
- Bound profile verification with a shared deadline and report the request ID, elapsed time, stage, and refusal reason in the Panel and CLI. Refresh sign-in and billing evidence for a selected profile, including one pending approval after a restart.
- Show TEAM attempt attribution in the Panel and on request in CLI and MCP job status. Include recorded profile, model, effort, and token counts when available, flag retries and provider switches, and display cached account quota observations separately from per-attempt usage.
- Add an offline Tool Connector SDK 1.0 compatibility kit covering capability discovery, project and workspace grants, digest-bound confirmation, replay rejection, and approval consumption when dispatch fails.
- Find supported Python versions during installation and distinguish the Antigravity IDE from its CLI during macOS setup. The assisted installation guide covers optional client discovery, account selection, and official sign-in.
- Keep the built-in Codex profile bound to the standard user home and report conflicting quota observations for the same account. Low-quota warnings are advisory. Reserves and holds still govern admission.
- Retain partial Codex replies for conversation work on certain connection failures and record redacted Antigravity prelaunch refusal reasons. Hide agent metadata from Tournament judges and validate their rubric responses against the candidate answer.

## [0.4.6]

- The project Panel can start write jobs. A write job runs as a TEAM with one worker in an isolated Git worktree and a read-only coordinator, with a 30-minute limit, in its own queue lane. The new "Pending changes" section lists verified deliverables from Panel, Telegram and CLI write jobs, shows their files and applies one after explicit confirmation with its manifest digest.

## [0.4.5]

- Refusals for agent settings with command-bearing or billing overrides (for example Codex `notify`) now point to a separate configuration root registered with `oksoko agents profile-add`, in the CLI and the Panel. The refusal itself is unchanged. The usage guide has a new "Separate agent profiles" section for Codex (`CODEX_HOME`) and Claude Code (`CLAUDE_CONFIG_DIR`).
- Documented how to finish Antigravity's browser-code login in a system terminal when pasting into an app terminal is awkward.

## [0.4.4]

- Verify selected provider profiles before approving Panel setup, including profiles outside the current allowlist. Verification checks native session metadata and can be repeated after a Panel restart. Approval rechecks the selected accounts and billing eligibility.
- Show the requested provider profile, timestamp, and a localized reason when the project Panel refuses a job before launch.
- Align the English and Turkish installation guides with the five read-only MCP tools.
- Fix macOS test fixtures that assumed temporary paths had no aliases and isolate the terminal viewer test's clock mock. SQLite remains on schema 7.

## [0.4.3]

- Fixed a macOS-only failure of every managed task after the agent CLI exited: the process start gate, which runs as its own `python -I -c` interpreter, called `strip_free_tier_credentials`, a name that exists only in `oksoko.platform`. Its `/bin/ps` group check now gets a minimal explicit environment (`PATH=/usr/bin:/bin`, `LC_ALL=C`), so no credentials reach the child. A new test checks every separate-interpreter code string for undefined names and runs the gate's macOS branch on Linux.
- Added bounded concurrent read-only execution on the same project (`SHARED_READ_DIRECTOR = "shared_read_pool"`) for both CLI `oksoko run --scope read_only` / `chat_only` and MCP External Director read-only jobs, preserving strict mutual exclusion with `workspace_write` / `deliverable-restore` / exclusive directors and keeping SQLite at schema 7.
- Added headless read-only and chat-only prompt guidance for native Antigravity (`agy`) runs so `--sandbox --mode plan` uses built-in read-only file/search tools instead of requesting interactive shell commands, without loosening sandbox flags or mutating stored task descriptions.

## [0.4.2]

- Windows deliverable restore staging preserves inherited repository DACLs on Python 3.12+.
- Updated Windows ACL validation (`_windows._private_acl`) to accept `OWNER RIGHTS` (`S-1-3-4`) ACEs on leaf and ancestor paths after verifying the object's owner, supporting Python 3.12+ `0o700` private directories on Windows while continuing to reject `S-1-3-4` as an object owner and reject all unverified principals.

## [0.4.1]

- Isolated system and global Git configuration (`GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=os.devnull`) during read-only `inspect_git(..., local_only=True)` checks so global filters such as `git-lfs` do not block Project Guardian, while repo-local clean/process filters still fail closed.
- Added read-only-aware recursive cleanup for temporary Git object directories and restore staging areas so Windows deliverable capture and restore succeed on read-only `.git/objects` files.
- Updated Windows ACL verification to accept the current process token's `TokenOwner` (supporting elevated Administrator shells) and to accept `NT SERVICE\TrustedInstaller` on system root ancestors only, while keeping strict foreign-principal rejection intact.
- Updated Windows Job Object termination and PID liveness checks to query `JobObjectBasicProcessIdList` during teardown and fall back to `PROCESS_QUERY_LIMITED_INFORMATION` + `GetExitCodeProcess` when `SYNCHRONIZE` returns `ERROR_ACCESS_DENIED`.

## [0.4.0]

- Added `oksoko setup check` for offline platform and provider executable discovery.
- Shared workflows keep review-required outcomes visible and terminal across the panel, CLI, and local MCP.
- Added `oksoko.adapter_kit`, offline `unittest` compatibility checks for third-party adapters, with a fake adapter example. See `docs/ADAPTER_SDK.md`.
- Added task and session filters and an incremental cursor for the redacted event journal.

- Added guided panel onboarding, explicit HTTPS remote-origin configuration, and Linux, macOS and Windows platform coverage. Windows fixtures cover state, process supervision and Git delivery. The physical Windows walkthrough is deferred.
- Added Simple and Expert panel modes, English and Turkish localization, a read-only terminal dashboard, Social Media and Research workflows, and Telegram follow-up for explicitly shared panel reports.
- Scoped conversation history by workspace and added owner-scoped Personal, Workspace, Conversation and Operational State memory, with consent and data controls. Added Smart Context bundles and scoped Failure Memory.
- Added model and effort catalogs and run attribution, routing policy modes and passive route explanations, an offline handover plan, and verified outcome evidence with independent verifier precedence.
- Aligned execution permissions across entry points. Added panel crash reconciliation, retained delivery preview and digest-gated apply, and an optional OS-level read-only sandbox.
- Added the AI Flight Recorder across CLI, MCP and panel, task rerun previews and replay checks, redacted journal export and pruning, and opt-in local Project Guardian checks.
- Added digest-verified, subprocess-isolated adapter registration, an approved Tool Connector SDK, and a project-scoped artifact registry. Added a loopback OpenAI-compatible adapter and an HTTPS free-tier path with a default-zero spend ledger.
- Added MCP cancellation notifications and a project-bound ACP stdio bridge for text prompts, owner-scoped job receipts, duplicate suppression, and cancellation through the managed read-only job lifecycle.
- Updated package metadata and offline packaging checks. The main SQLite database uses schema 7. See [upgrade and rollback](docs/INSTALLATION.md#upgrade-and-rollback-schema-migrations) and the [v1.0 validation gates](docs/RELEASE_V1_CHECKLIST.md).

## [0.3.1]

- Added opt-in local External Director over MCP. Claude Code, Codex, and Antigravity can submit a project-bound read-only job to an approved worker profile and retrieve or cancel its receipt after reconnecting. Request replay retains one authorized launch.
- Added the `oksoko work` CLI and owner-scoped MCP access to all seven panel workflows. The shared queue preserves permission and quota checks and requires digest approval for Autopilot schedules.
- Added the reusable Oksoko skill and client configuration previews for Claude Code, Codex, and Antigravity.
- The main SQLite database migrates from schema 2 to schema 5. Back up existing state before upgrading. Restore the schema-2 backup before reopening it with v0.3.0. See [Installation and Rollback](docs/INSTALLATION.md#upgrade-and-rollback-schema-migrations).

## [0.3.0]

- Added a localhost conversation panel with persistent chat, project and quota views, and read-only managed jobs. A job may take an optional server-folder snapshot or a supported attachment.
- Added Analysis, Auto, Council, Court, Tournament, Shadow Agent, and one-time Autopilot workflows.
- Panel routing can use comparable verified results and latency for eligible roles and categories. Quota-based selection remains the fallback when evidence is insufficient.
- Added verified worker-reported status transport to CLI TEAM write runs. The director receives the normalized test outcome as unverified, including after a restart that reuses the worker receipt.
- The provider panel can read compatible shared Claude quota observations, labels stale readings, and displays Antigravity model-group quotas.
- Added an opt-in offline process adapter pilot. See the installation guide for platform and live-provider verification scope.

## [0.2.0]

- First public release.
- Telegram quota alternatives use Antigravity model-group capacity for the selected starting role. The confirmation describes configured failover and changes to the native account within a profile. Telegram closes SQLite connections on setup and shutdown.

- Named auth profiles support Antigravity. `oksoko agents profile-add agy-2 --provider agy --config-root ~/agy-2 --confirm` registers a second account whose root is the `HOME` that `agy` runs with (state in `<root>/.gemini`; `~/.gemini` stays reserved). Discovery, `/usage` and `/credits` probes and managed runs use that `HOME` without explicit XDG data roots, quota pools are keyed `agy:agy-2:<group>`, and launch-time quota observations are recorded under the profile instead of the default `agy` row. The default account's `~/.gemini` in the user's home no longer blocks the profile's context check. Slash-prompt exclusions and MCP director refusal cover every Antigravity profile.
- Telegram write jobs show the director's summary, in the language of the request, before the approval card. A reply to either message continues the job. A write job without changes says so instead of reporting a missing deliverable. Every Telegram job prompt says the job is one-shot, so agents stop promising to start a server after the owner approves. Workers are told not to install dependencies, start servers or copy environment files, and a deliverable blocked by such files is explained in Turkish.
- Telegram follow-ups: replying to a job's result message, or choosing [↩️ #N işinin devamı] in the project picker, starts a job in the same project whose prompt carries the earlier requests and answers. Before, a follow-up such as "1, 2 ve 4" became a new job without context. Answers longer than one Telegram message are split into up to four messages instead of being cut off.
- `oksoko run --json` returns the last agent message as `final_message`. Codex runs now include it too; the Codex adapter extracted it but did not pass it on. The Telegram bot shows it whole; before, it showed only its last paragraph, so lists in multi-paragraph answers were lost.
- An empty provider directory such as `/tmp/.codex` or `/tmp/.agents` in a project ancestor no longer blocks managed runs when this user owns it and nobody else can write to it. Adding an entry before launch still fails verification.
- A routing refusal names the reason for every allowed agent, for example `codex: unavailable (auth_required)`, instead of a generic "No eligible agent available" message.
- The Telegram Mini App shows the last Claude status-line reading, marked as stale, after it expires. Routing still treats it as stale.
- Managed Claude runs in projects that have their own Claude setup. Claude starts with `--setting-sources user --strict-mcp-config --mcp-config '{"mcpServers":{}}'`. Project `.claude/settings.json` and `settings.local.json` (hooks, permissions), `.claude/hooks/`, `launch.json`, `CLAUDE.md` and `.mcp.json` no longer block it. Plain-instruction `skills/`, `commands/` and `rules/` are also allowed. Credential or billing keys in project settings still block. So do skill or command frontmatter that changes tools, models or hooks, shell injection, and any other `.claude` entry. The refusal names the path. Codex and Antigravity project-context refusals are unchanged.
- TEAM runs support bounded parallel workers with global, project, and quota-pool caps. Results stay in delegation order, and parent cancellation stops all active worker process groups.

- Antigravity (`agy`) participates in automatic selection, quota failover, handover, and resume for projects that include it in their provider allowlist. Set `oksoko config --agy-model NAME` for model-group quota routing or use `default` to let the CLI choose with unknown quota. Managed runs keep fail-closed billing probes, isolated Git worktrees, and verified write deliverables. Handover and resume start fresh Antigravity turns from Oksoko checkpoints. MCP director registration remains unavailable.

- `oksoko config --route-named-accounts on` opts into initial `MAX_QUOTA` routing for named auth profiles.
- `oksoko config --cross-account-failover on` gives eligible accounts of the same agent priority on quota failover. The default is off. Routing honors quota windows, reserves, and shared pools, and records account switches in task status and the journal.
- Claude subscription quota can use opt-in, per-profile status-line snapshots for 5-hour and 7-day routing. `oksoko doctor` prints interactive setup snippets.
- Claude discovery and managed runs accept the Oksoko quota status-line command in Claude settings. `oksoko doctor` uses the absolute wrapper path when available.

- The **Telegram phase 3c Mini App ("İşlerim")** adds an optional read-only localhost HTTP panel (`miniapp_port` / `miniapp_url` in `telegram.json`) meant to be exposed over a tailnet via `tailscale serve`. It verifies Telegram WebApp `initData` (HMAC-SHA256, 24 h `auth_date`, allowlisted user ID), enforces `Host` header, header-size, CSP/security-header, and `GET`-only checks, renders jobs, per-project queues, and quotas in a Turkish phone-first UI with 10 s auto-refresh, and adds an `[İşlerim]` button to bot greeting and status replies when `miniapp_url` is set.
- Telegram reconciles the exact job after restart and approves a fresh job on a selected profile and role separately from the paused job. The original and its retained work remain available. Media jobs enter the queue after their attachments are saved. Write jobs use digest-bound deliverable approvals.
- Telegram jobs can now accept a photo or document with a caption: downloads happen only after pressing a start button, enforce the 20 MB Bot API size limit with bounded reads and sanitized filenames, store files privately under `<state>/telegram/inbox/<job_id>/` with 24-hour cleanup, reuse intact files on rerun, and pass the read-only path to Oksoko while keeping the caption as the stored job text.
- Telegram final answers can offer up to four project files as downloadable documents, with path and size checks repeated when the owner taps a button.
- Telegram reports the file behind a deliverable restore conflict, offers a fresh run of the original request, and logs failed apply commands with redacted diagnostics.
- TEAM write runs keep the director read-only across initial launch, failover, and resume. Workers make changes in isolated worktrees and return verified deliverables for explicit application.
- Deliverable inspection reports `manifest_sha256`. Apply requires the approved digest with `--expect-manifest-sha256`.

- **Telegram bot preview (phase 3a):** optional `oksoko bot setup|run|status`. Plain sentences become a confirmation card; [Başlat] starts a read-only `oksoko run`; finish, review and failure messages are redacted; "durum", "#n dur" and [Durdur] work; one job per project, two at once. One allowlisted user in private chats, card-bound single-use expiring buttons, forwarded messages ignored, token stored `0600` and never logged. Reviewed by Codex Account 1 through Oksoko; all seven findings fixed with tests.
- **Refusals name the blocking path** for ancestor provider settings and project `.mcp.json` files.
- **`oksoko run --timeout` applies to `--delegate` subtasks** as well as the director.

## [0.1.0] — 2026-11-30 — Private personal-use release

- Released from `release/0.1` for the owner's personal use in a private repository. **Not independently audited:** the last independent audit covered RC13; `0.1.0rc14` and the changes below were not re-audited. The owner moved the next independent audit, public visibility and brand clearance to v0.2.
- **Localized Git fallback:** On Git older than 2.40 (no `check-attr --source`), the committed-attribute check now falls back to the private-index check on any `--source` failure instead of matching English error text, and Git subprocesses run with `LC_ALL=C`. A Turkish-locale Mac with Git 2.33.1 previously failed every isolated worktree.
- **Process-group guard:** Oksoko never signals its own process group (`e729eb8`).
- **CI and macOS portability:** GitHub Actions CI (Linux Python 3.11/3.12/3.13; macOS on demand). Test fixtures use canonical temporary paths, case-insensitive aliases, the suite interpreter for installer tests, and isolated homes; the heartbeat contention test synchronizes with real writer-lock contention.
- **Verification:** Linux CI and macOS CI green (run 46479029398). Physical Apple Silicon Mac (macOS 27.2.1, Git 2.33.1, Python 3.13.2 and 3.11.11): 398 tests OK (1 expected skip) on both interpreters; install, update, uninstall and clean-venv wheel install passed.

## [0.1.0rc14] — Independent RC13 Audit Remediation

- **Git Partial-Clone & Promisor Hardening (`RC13-01`):** `_run_git()` disables `protocol.allow`, `core.sshCommand`, `credential.helper`, and `GIT_NO_LAZY_FETCH=1`, and `create_isolated_worktree()` fails closed on partial/promisor clones.
- **SQLite Contention & Read-Only MCP Enforcement (`RC13-02`, `RC13-04`):** All `core.py` and `mcp_server.py` session releases route through `_release_session()` retries; `StateStore` supports `read_only=True` (`?mode=ro` + `PRAGMA query_only = ON`) and `--read-only` MCP `oksoko_quota` merges probes in memory with zero SQLite writes.
- **Probe & Wrapper Security (`RC13-03`, `RC13-08`):** `run_probe_cmd()` isolates probes in their own process group (`start_new_session=True`), reaps/terminates stragglers, and bounds output; `NativeContext` pins MCP managed wrapper interpreter symlink chains.
- **Redaction, Quota Bounds, TEAM Rebind & MCP Edges (`RC13-05`–`RC13-10`):** Added AWS `ASIA*`, `passphrase`, `*_cookie`, short `Basic`, `@` in URL passwords, and nested JSON `Authorization`/`Cookie` object redaction; bounded `next_retry_at_iso()` to 24h and ignored past windows; updated `director_provider`/`assigned_provider` on TEAM rebind; enforced RFC 8259 JSON constants, `-32603` on non-tool RPC errors, `-32602` on empty/NUL `project_path`, and `0.1.0rc14` metadata/docs sync.

## [0.1.0rc13] — Independent Audit Follow-up

- Hardened executable and checkout verification, session release, and process logs. Kept verified read-only MCP available from a wheel installation.
- Masked complete diff previews before truncation and covered additional credential formats.
- Reconciled abandoned tasks during stale handover and kept unsupported paid-fallback recipes from blocking later queue entries. Restored safe replay of legacy recipes and handled incomplete provider output.
- Aligned the package and CLI on the PEP 440 prerelease version.

## [0.1.0-rc12] — Root Cause Stabilization

- **Provider Context, MCP Compatibility & Billing (`F-01`–`F-05`, `F-07`, `F-10`, `F-11`, `F-14`, `F-17`):** Accepted verified read-only Oksoko MCP entries (`SOURCE_MCP_LAUNCHER` and intact `# OKSOKO-MANAGED-WRAPPER`) for the bound project and active state while failing closed on foreign/writable/tampered/cross-project entries; canonicalized `~/.claude.json["projects"]` keys; fixed `$HOME/.claude` / `$HOME/.codex` false blocks under explicit `CLAUDE_CONFIG_DIR` / `CODEX_HOME`; fixed `resume_project()` execution-plan validation and clean peer failover; preserved global `billing_acks` on project-scoped blocks and stopped pre-launch denials from poisoning global `quota_snapshots`; expanded Claude/Codex config & env guards; added semantic projection for benign `numStartups` / same-account OAuth refreshes; hardened multiline `codex_billing()` classification; stripped relative `XDG_STATE_HOME` and pinned symlink shim chains while preserving `argv[0]`.
- **Lease, Cancellation & Launch Atomicity (`F-06`, `F-12`, `F-18`, `F-19`):** Guaranteed director lease release across cached-task and cancellation-failure paths with bounded SQLite contention retries; made terminal tasks immutable to subsequent cancel requests; wired filesystem-only `context.verify` into `authorize_attempt_launch(..., pre_commit_check=...)` prior to committing `launch_authorized = 1`.
- **Redaction, Worktree Smudge Guard & Shell Hygiene (`F-08`, `F-13`, `F-19`, `F-20a`):** Replaced PEM scanning with O(N) disjoint-window detection covering raw, JSON-escaped, inline, and unclosed private keys while preserving header-only docs; separated `ya29.` and `1//` token redaction and added `cookie`/`set_cookie` key masking; blocked active external Git checkout filters (`filter.<name>.smudge` / `process`) and disabled submodule recursion before worktree creation; cleared `CDPATH` in `scripts/install.sh` and `scripts/uninstall.sh`.
- **MCP Stdin Isolation, Read-Only State & Edge Hardening (`F-09`, `F-15`, `F-16`, `F-20b`, `F-20c`, `F-20d`):** Isolated `stdin=subprocess.DEVNULL` across Git and `/bin/ps` subprocesses; prevented `mcp-serve --read-only` from creating missing `logs/` or `locks/` directories (`0700` on normal creation); enforced signed 64-bit SQLite integer bounds in MCP validation (`-32602`); escaped TOML DEL (`\x7f`) and safely wrapped `=`-containing commands under `/usr/bin/env` in `render_integration_dry_run()`; aligned `summarize_quota_pools()` / `quota_summary()` with `_pool_capacity` exhaustion holds across remapped pools; hardened Codex `app-server` quota IPC (`stderr=DEVNULL` + `selectors.DefaultSelector`) and parent `.git` detection; synchronized documentation and release limits.

## [0.1.0-rc11] — Source Stabilization and Scope Freeze

- Froze v0.1 managed execution to Claude Code and OpenAI Codex, with both directions of automatic failover verified offline. Antigravity remains discoverable with fail-closed dispatch, explicit capability reporting and optional read-only MCP preview. Its managed execution is outside the release gates.

- Bound managed Claude and Codex billing probes to the effective executable, canonical working directory and sanitized settings context. Unsafe project settings and settings changes during admission fail closed. Antigravity remains discovery-only.
- Isolated noninteractive probe stdin from MCP requests while retaining Codex's dedicated quota IPC.
- Kept test subprocesses, source-copy fixtures and SQLite connections isolated. The test command and CI template keep warnings visible across the supported Python matrix.
- Expanded high-specificity credential redaction and protected exact credential paths in deliveries. Ignored relative XDG overrides consistently and published first-boot ownership markers atomically where supported.
- Corrected the Claude MCP proposal location, Codex unauthenticated status parsing, handover guidance and billing acknowledgement documentation.

## [0.1.0-rc10] — Targeted Stabilization

### Security & Policy
- **F-02 (Git hook safety):** Added `-c core.hooksPath=/dev/null` alongside `-c core.fsmonitor=false` in `git_utils._run_git()` so default `.git/hooks/`, repository `core.hooksPath`, and global `core.hooksPath` hooks never execute during Oksoko-managed Git operations without modifying user Git configuration, hook files, or `.git/index`.
- **F-03 / F-10d (Paid billing admission):** Hardened `billing.claude_billing()` to inspect `apiProvider`, `provider`, `billingProvider`, `billing`, `apiKeySource`, nested structures, and cloud boolean flags (`useBedrock`, `useVertex`, `useFoundry`). Paid/cloud/Console indicators always override subscription markers and operator acknowledgements; conflicting or unknown provider schemas fail closed to `unknown`. Hardened `billing.codex_billing()` against paid API/Console suffixes on login lines. Expanded post-`env_overrides` environment stripping in `runner.build_sanitized_env()` and adapters (`claude`, `codex`, `agy`) to strip Foundry, Bedrock, Vertex, ADC, and base-URL routing variables.
- **F-04 (Secret redaction):** Extended linear-time text redaction in `security.py` to mask hyphenated secret keys (`X-Api-Key:`, `api-key`, `private-key`, `access-key`, `auth-key`), `authorization=` / `PROXY_AUTHORIZATION=` assignments, and quoted multi-word secret headers while keeping `authorization_url` intact and preserving O(N) timing and idempotence.
- **F-08 (Worker control-plane isolation):** Added strictly read-only `store.is_managed_worker_readonly()` so `oksoko paths` and `oksoko integrate --dry-run` block managed workers even if `OKSOKO_MANAGED_ROLE` is unset, without creating state directories or SQLite databases.

### Correctness & Lifecycle
- **F-01 / F-10b (Python 3.11 compatibility):** Removed Python 3.12-only PEP 701 f-string nesting in `scripts/uninstall.sh` and aligned its Python version check to use `python3 -I -B -c`.
- **F-05 (Structural working paths):** Added `store.sanitize_execution_spec()` so `working_dir` and `working_subdir` remain consistent structural execution paths separate from free-text redaction across TEAM, replay, and resume, while corrupted or inconsistent stored paths are safely rejected before provider launch and user-facing outputs remain redacted.
- **F-07 (Side-effect-free dry-run):** Handled `oksoko integrate --dry-run` before `OksokoEngine` instantiation so uninitialized `OKSOKO_HOME` receives zero filesystem or database side effects.
- **F-09 (Split-XDG purge & lock safety):** Updated `state_ownership.runtime_guard()` to acquire locks on all relevant state-root parent directories in deterministic `(st_dev, st_ino)` order, allowing split-XDG `purge_state()` to succeed when `data_dir.parent` is absent while preserving active-runtime mutual exclusion with zero lock-path bypass.
- **F-10c (`ctypes` ABI safety):** Explicitly configured `argtypes` and `restype` for `renameat2`/`renameatx_np` in `git_utils._restore_move()`.
- **F-10e (CLI consistency):** Made `oksoko agents capabilities <unknown>` raise `KeyError` consistently with `enable`/`disable`/`inspect`.

### Product Integrity & Documentation
- **F-06 (Antigravity `agy` status):** Retained fail-closed billing admission in `AgyAdapter` (no fabricated account ID or gate bypass) because upstream `agy` exposes no documented headless account/billing status CLI; updated `README.md`, `AI_INSTALL.md`, `docs/ADAPTERS.md`, `docs/USAGE.md`, `docs/INSTALLATION.md`, `docs/ADAPTER_SDK.md`, `KNOWN_LIMITATIONS.md`, `ARCHITECTURAL_INVARIANTS.md`, and `LIVE_SMOKE_TEST_PLAN.md` to clearly separate discovery/capability coverage from live-executable providers.
