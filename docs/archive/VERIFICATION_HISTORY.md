# Verification history

Dated evidence and limits recorded for earlier releases. Statements describe those builds. See [Known Limitations](../../KNOWN_LIMITATIONS.md) for the current limits and the [release checklist](../RELEASE_V1_CHECKLIST.md) for open checks.

## Recorded validation by release

| Release | Recorded scope and evidence |
| --- | --- |
| v0.1 | Private owner release. Claude Code and Codex were the managed providers. The plan covered bound read-only MCP and Remote Control, subscription and quota verification, controlled TEAM and failover, and isolated delivery and restore. RC8–RC12 added state ownership and publication recovery, provider billing and launch-context checks, stdio framing, worktree filter refusal, and physical Apple Silicon installation and rollback checks. The changelog records a native Apple Silicon matrix and clean wheel installation. The last independent audit covered RC13, before the final private release changes. |
| v0.2 | First public release. Added Antigravity managed execution, named-account routing and handover, and Telegram job control, follow-up, and digest-bound delivery approval. The documented v0.1-to-v0.2 rollback restores the schema 1 backup before reopening v0.1. |
| v0.3 | Added the local Panel, shared workflows, and the offline process adapter pilot. The v0.3.1 owner-server pilot recorded six native External Director routes, reconnect, deduplication, and cancellation. The documented v0.3.0-to-v0.3.1 rehearsal preserved fixture tasks across the schema 2-to-5 upgrade and rollback. |

Historical evidence is recorded in the [changelog](../../CHANGELOG.md), [installation guide](../INSTALLATION.md), and [External Director pilot](../design/EXTERNAL_DIRECTOR.md#linux-pilot-results).

## Physical macOS evidence from v0.4.3

The December 5, 2026 field test on Apple Silicon (Darwin 27.2.0, Python 3.13.2) covered wrapper installation and update from v0.4.2 to v0.4.3 (`80ad3b0`), offline MCP discovery, migration from schema 1 to 7 with the project and checkpoint preserved, and a connected Claude Code read-only MCP entry. Claude Code, Codex with a separate profile, and Antigravity completed read-only Panel jobs. All three start-gate regression tests passed on that Mac.

## Recorded limits by release

### v0.4.7 verification scope (2026-12-06)

- **Physical macOS walkthrough.** The [Apple Silicon field test](#physical-macos-evidence-from-v043) covers v0.4.3. A native Claude Code first-run walkthrough for the updated Panel setup remains open.
- **Registered process adapters.** Execution requires Linux support for a sealed executable snapshot. The macOS test suite verifies the refusal and exercises MCP cancellation with an ordinary managed test agent.
- **Panel write jobs.** Offline fixtures cover worktree isolation, bounded line diff preview, and digest-bound application. A native-provider walkthrough of the Panel write and review flow remains open.
- **Local ACP scope.** The bridge serves text-only, standalone prompts over stdio for one registered project and read-only worker profile. The detached supervisor uses POSIX process support. Client-supplied MCP servers, attachments, and native ACP client interoperability verification are outside this release's ACP fixture coverage.
- **Consolidated independent validation pending.** After stabilization, complete the independent technical audit and live checks for native providers and billing, platform walkthroughs, phone and client integration, and crash and recovery behavior before the v1.0 release decision. See the [release checklist](../RELEASE_V1_CHECKLIST.md).

### v0.3.1 verification scope (2026-12-04)

- The Linux pilot covered six native client-to-worker routes with existing signed-in profiles, read-only jobs, reconnect replay, and verified active cancellation. Antigravity-originated jobs used native ACP. First-time sign-in and discovery from Antigravity's interactive workspace configuration remain open.
- Local fixture tests compared all seven workflows through the panel, CLI, and MCP. The v0.3.0 migration rehearsal covered project and completed-task history. See [installation and rollback](../INSTALLATION.md#upgrade-and-rollback-from-v030).
- Consolidated independent validation follows the remaining feature development and stabilization cycle. See the [roadmap](../../ROADMAP.md#remaining-development-work).

### v0.3.0 verification scope (2026-12-04)

- The patched development snapshot passed independent offline checks. The owner exercised live Codex, Claude Code, and Antigravity scenarios on the server. Independent live-provider and device reruns remain pending.
- The owner verified Claude's automatic status-line quota collection, normal-priority refusal below a 20% reserve, and normal TEAM completion above a 10% reserve on a disposable project. Positive normal admission on a live Claude profile at a 20% reserve remains unverified.
- The live recovery rehearsal used a scripted quota denial followed by explicit resume with a native Codex successor. Actual provider exhaustion, automatic mid-session handover, and measured live routing remain unverified.
- Panel jobs run with read-only limits. Use CLI TEAM write jobs and digest-approved application for repository changes.

See [Installation](../INSTALLATION.md) for platform coverage. The older audit sections below describe the evidence available for those historical snapshots.

### v0.1 release candidate notes (November 2026)

The following sections record scope and open findings from the v0.1 release
candidates. Platform claims and deferred features reflect those builds.

#### 1. Orchestration, Concurrency & Handover
- **Bounded TEAM workers:** Teams can dispatch workers in parallel subject to global, project, and quota-pool caps. One director owns each project. Child results stay in recipe order. Write workers use isolated Git worktrees and return verified deliverables.
- **Managed vs. Unmanaged Native CLI Sessions:** Automatic failover, cross-process cancellation (`oksoko cancel`), timeout enforcement, heartbeat renewal, and fencing-before-transfer apply to **managed sessions** (`oksoko run ...`). An interactive native CLI session launched directly outside Oksoko cannot be forcibly frozen or handed over mid-turn by Core.
- **`auto_resume` Has No Background Scheduler Daemon:** Project-level `auto_resume` is a durable opt-in flag evaluated when `oksoko resume --auto` is invoked (manually or via an external `cron`/`systemd`/`launchd` timer). Core does not run a resident background daemon in v0.1.
- **Manual handover.** `oksoko handover --to <agent>` creates a fenced session and checkpoint for the requested eligible provider and closes the handover session. Subsequent automatic dispatch uses the current `MAX_QUOTA` routing policy. Live transfer of an in-flight agent process to another provider remains outside v0.1.
- **Acceptance Criteria Verification:** Core passes acceptance criteria to agents and records them as redacted metadata. Automated post-task command and test verification is deferred.

#### 2. Quota Telemetry & Routing
- **Provider-Specific Official Telemetry Coverage:**
  - **OpenAI Codex (`codex`):** Uses the official zero-model-call `codex app-server` JSON-RPC endpoint (`account/rateLimits/read`) to read primary (`5h`) and secondary (`7d`) rate-limit windows, `resetsAt` timestamps, `ordinaryUsageAllowed`, and `individualLimit` fields on eligible accounts, preserving fractional headroom and falling back honestly to `unknown` when unavailable.
  - **Claude Code (`claude`):** Optional status-line integration reads eligible 5h and 7d subscription windows. Without fresh telemetry, routing uses unknown quota and reactive runtime signals.
  - **Google Antigravity (`agy`):** Managed launch uses headless usage and credit checks. Named profiles use separate quota namespaces. Stable native account identity, effective billing and live quota behavior require separate evidence.
- **Quota Reserve Is an Admission Guard, Not a Hard Spend Cap:** Per-agent Quota Reserve blocks normal-priority admission when known usable quota is at or below the configured reserve threshold (across both automatic routing and explicit `--agent` selection, respecting shared quota pool exhaustion), but cannot enforce provider-side token/dollar caps once a turn has started.
- **Recorded exhaustion & manual recovery (`AUD-01`):** A known pool denial or runtime exhaustion holds dispatch across TTL/reset timestamps and is never auto-cleared without affirmative telemetry. Operators explicitly recover runtime-exhausted providers lacking live quota APIs via `oksoko quota recover <provider> --confirm`, which validates live probes, guards against concurrent exhaustion writes and stored authoritative telemetry holds inside one SQLite transaction, and resets pool availability to honest `unknown` while preserving reserves.
- **Cross-Provider Percentage Normalization:** Percentages from different providers are normalized availability estimates, not equivalent absolute token budgets. Future-skewed timestamps are excluded from authoritative routing and corrupt stored quota rows degrade safely to `unknown`.
- **Model selection:** Panel profiling uses comparable verified outcomes and latency for eligible categories and roles. Routing falls back to deterministic `MAX_QUOTA` when comparable evidence is insufficient. Task-aware model and effort selection and declarative resource policies are deferred.

#### 3. Security, Isolation & Multi-Profile Limitations
- **Read-Only Sandbox Relies on Provider CLI Flags (`P1-09`):** Core rejects adapters declaring `readonly_sandbox=unsupported` for `read_only`/`chat_only` tasks, enforces parent permission ceilings (`chat_only` <= `read_only` <= `workspace_write`), and isolates `workspace_write` workers in temporary Git worktrees from `HEAD`. However, live filesystem confinement relies on each CLI's native flags (`codex -s read-only`, `claude --permission-mode plan`, `agy --mode plan --sandbox`) rather than OS kernel sandboxing (`bubblewrap`/`Landlock` on Linux, `sandbox-exec` on macOS), and `workspace_write` directors execute in the requested project tree.
- **Subscription admission:** Core blocks paid API fallback, strips paid credential and routing overrides, and rejects known paid sessions. See [provider usage](../USAGE.md#antigravity) for the scope of Antigravity profile acknowledgements. Live overage and provider schemas require separate verification.
- **Out-of-process adapter isolation.** Exact shipped classes receive built-in trust. An external adapter needs explicit caller approval. Approval allows Python code to run in-process under the same OS permissions. v0.1 rejects adapters that require a separate process.
- **Prompt Framing & Provenance (`P2-08`, `AUD-16`):** Untrusted worker output (`<untrusted_worker_output>`) and project memory (`devam.md` and SQLite checkpoints inside `<untrusted_project_memory>`) are size-bounded, secret-redacted, and delimiter-escaped (`html.escape`), while permissions are enforced by Core outside model text. Cryptographic provenance-tagged memory and semantic prompt-injection defenses remain limited in v0.1.
- **Multi-profile auth:** Claude, Codex and Antigravity support named CLI profiles. Initial named-account routing and cross-account failover are separate opt-ins. Profile isolation does not establish separate native subscriptions.
- **Local MCP Stdio Transport & Same-UID OS Boundary (`P1-08`, `P2-07`, `AUD-02`, `AUD-03`, `AUD-14`):** `oksoko mcp-serve` requires a registered bound project (`--project` or registered cwd) and `initialize` handshake, defaults to **read-only** unless `--allow-write` is passed (and requires `--allow-write --allow-workspace-write` to authorize `workspace_write` sessions/delegation), reports only lease activity and provider in status across CLI, MCP and Core, enforces connection-owned sessions with EOF cleanup, accepts arbitrary stdio header order, and validates JSON-RPC 2.0 envelopes and tool schemas. Managed `WORKER` subprocesses are denied CLI and Core control reads and writes (including `paths` and `integrate --dry-run`) and receive no MCP tools. Either `OKSOKO_MANAGED_ROLE=worker` or an ancestry/PGID match against an active SQLite worker attempt triggers the guard. The application shares OS permissions with other same-UID processes, including direct access to local files and SQLite. MCP remains a synchronous single-connection stdio server.
- **Secret Redaction, Write Transcripts & Delivery Exclusions (`P2-06`, `YENİ-01`, `YENİ-08`, `AUD-04`, `AUD-10`):** Structural pre-serialization redaction prevents JSON corruption; managed process logs record `=== DIAGNOSTICS ===` byte/truncation counts while omitting raw transcripts, and `workspace_write` runs return deterministic structured `[workspace_write]` summaries without raw stdout/stderr. Worker deliverable capture applies case-insensitive exact sensitive filename rules (preserving legitimate `*.key` locale/doc files), byte-identical secret-blob alias tracking, and full PEM private-key block scanning across worktree files and deleted/modified base Git blobs (transitioning to `needs_review` and retaining the worktree on excluded or Git-ignored outputs), but cannot detect arbitrary non-PEM secrets transformed/encoded into ordinary source files or scrub historical Git objects/prior bundles.
- **Process Supervision & Crash Recovery (`P1-02`, `P1-05`, `YENİ-05`, `YENİ-06`, `AUD-11`):** Managed runs use a startup authorization pipe (`_START_GATE` with 5.0s ack timeout) and Linux `boot_id:starttime` identity so orphan process groups are deterministically reaped outside SQLite `BEGIN IMMEDIATE` write locks during per-project stale-lease recovery (`SIGKILL`) and verified via `verify_only` inside each project transaction. If a live legacy/leaderless group's ownership or termination cannot be verified, recovery holds that project's lease fail-closed without blocking other projects. Child tools that deliberately call `setsid()` escape POSIX process-group tracking.
- **Project memory.** Oksoko reads the literal regular `devam.md` as user notes (bounded to 256 KiB and framed inside `<untrusted_project_memory>`). SQLite stores managed checkpoints. The MCP memory view renders both sources and refuses filesystem aliases. Existing project files may still contain historical inline checkpoint blocks.
- **Terminal protocol coverage (`AUD-06`, `AUD-08`).** Codex validates JSONL with a 1 MiB record cap and retains a bounded suffix of agent messages independently of the transcript. Unfamiliar event prefixes can invalidate a turn. Claude and Agy validate complete JSON envelopes up to 4 MiB independently of the default 256 KiB text display budget. The extracted text is display-bounded and the provider session ID is kept when present. An unfamiliar, malformed, incomplete or oversized envelope fails closed. Live CLI schema compatibility still requires a separate smoke run.


#### 4. Platform, CI & Brand Status
- **macOS Hardware Verification Pending (`P3-03`):** `MacOSPlatformAdapter` (Apple Silicon `arm64` and Intel `x86_64`, including `proc_pidinfo`/`kern.bootsessionuuid` start identity, `renameatx_np` atomic no-replace restore, and `ps -axo pgid=,stat=` group checks) is unit-tested via mocks on Linux and has **not yet been verified on physical macOS hardware**.
- **GitHub Actions CI (`P3-03`):** `.github/workflows/ci.yml` runs the deterministic suite on `ubuntu-latest` and `macos-latest` (Apple Silicon) with Python 3.11, 3.12 and 3.13 for pushes and pull requests to `main` and `release/**`. A hosted macOS runner does not replace the physical Apple Silicon checks in the live smoke plan. `docs/ci.yml.example` keeps the original template.
- **CLI Ergonomics (`P3-02`):** Git (with at least one commit) is required for isolated `workspace_write` worker worktrees in development workspaces.
- **Native CLI MCP Registration Deferred:** `oksoko integrate --dry-run` prints non-invasive, project-scoped `--read-only` configuration blocks; automated registration into `~/.claude`, `~/.codex`, and `~/.gemini` remains withheld pending independent re-audit and explicit user approval.
- **Uninstall and retained artifacts.** Default uninstall removes the wrapper and leaves state. Inspect with `oksoko paths` and the purge dry-run after all Oksoko sessions stop. Purge refuses legacy, mixed and unverified contents. Files whose origin cannot be proved, including databases and populated runtime directories, are retained. Linux wrapper and wheel paths were verified with isolated user state. Native Apple Silicon remains part of the [live smoke plan](../RELEASE_V1_CHECKLIST.md).
- **Public release:** The publication candidate requires independent closure and verification on the intended export. Branding and trademark review are tracked in the roadmap.

#### 5. Remaining RC2 Audit Constraints

- Provider prompts are passed in command arguments. Large prompts can exceed the platform's single-argument size limit, and local process inspection can reveal the prompt text.
- Gate acknowledgements and process-group termination waits occur outside the SQLite write transaction. Short admission and ownership validation transactions still serialize writers.
- Redaction covers common quoted and unquoted assignments and known credential signatures. Arbitrarily encoded or transformed secrets can evade textual matching. A Codex quota probe can time out and report unknown when the subprocess emits a burst of stderr.
- The wrapper uses the absolute Python interpreter selected during installation. Reinstall it after moving or replacing that interpreter. On macOS, default deliverable and worktree state is under `~/Library/Logs/oksoko`.
- Configure proactive thresholds as ordered percentages and use a single mode prefix for resumable prompts. Default uninstall requires Python, and an unrecognized `--delegate` prefix becomes part of the description.
- Confirmed quota recovery and deliverable inspection and application require the CLI, including when the director is connected by native MCP.

#### 6. Remaining operational checks

- Live provider schema and quota telemetry, phone Remote Control, physical macOS restore and power-loss recovery still need target-environment evidence.
- Older quota snapshots can lack provenance for overlapping window exhaustion and provider controls. Explicitly recorded provider denials require fresh affirmative authorization in the same scope.
- Restore validates proposed links at staging time. Existing same-UID processes retain OS access, including the ability to edit unchecked paths after staging or publication.
- The default per-file restore verification limit is 20 MiB. Previously created artifacts with larger custom file limits require manual handling.

#### 7. RC5 verification and recovery boundaries

- Quota snapshots from older versions and native CLI responses without an explicit account ID may lack identity evidence. They cannot clear a hold through automatic recovery. Confirmed manual recovery remains limited to runtime holds after live scope and denial checks. An old authoritative hold with no verifiable account binding may need operator or provider investigation.
- A failure publishing an already staged completion checkpoint is recoverable by a cached request or resume. If storage fails before the verified success and its checkpoint can be staged, the local execution is held for review to prevent repetition. A provider acknowledging external effects independently of its CLI remains outside local verification.
- Restore uses Git's native conversions and fails closed on external clean or smudge filters, including Git LFS filters. Linux extended access ACLs on edited regular files require manual handling. Special mode bits and filesystem metadata outside owner, group and ordinary POSIX permissions are outside the preservation contract. The 20 MiB per-file verification limit also applies to the converted payload.
- RC5 verification uses synthetic account telemetry and real disposable Linux process groups. Live providers, real account-switch behavior, phone Remote Control, physical macOS and power-loss behavior remain open.

#### 8. RC6 release and recovery boundaries

- Project scope governs accepted write-worker delivery. It cannot restrict the system calls of a same-UID process. A detached process can leave supervised process-group and ancestry tracking. SQLite sidecars depend on creation and directory permissions, with the state database kept inside an owner-only data directory. Kernel-backed isolation and multi-user deployment remain outside v0.1.
- An out-of-project change, partial worktree allocation or older unrecorded worktree may require operator inspection. Oksoko keeps uncertain files and never recreates a completed worker's missing or corrupt bundle by automatically replaying the worker. Credentials already stored by previous versions require separate remediation.
- The restore journal accepts owner-only state directories with inherited setgid. Group or world access to the restore state remains disallowed. Dispatch after a handover still uses the current quota and provider gates.
- The RC6 acceptance suite is offline. Live provider schemas, actual quota account behavior, native phone/MCP and physical macOS remain unverified. See the [live smoke test plan](../RELEASE_V1_CHECKLIST.md).

#### 9. RC8 identity, checkpoint and delivery recovery

- Existing registrations resolving to the same directory need operator review. A live legacy lease on an inaccessible path with no recorded identity can prevent another dispatch when Oksoko cannot exclude an alias. A registered path replaced with a different inode also requires review. Registrations and history are preserved. Linux alias behavior and case-preserving simulations were exercised. Physical APFS is **NOT VERIFIED**.
- Checkpoint recovery retains corrupt pending records with `checkpoint.review_required`. Resolve the worker delivery evidence before retrying its idempotency key. A reviewed record stays out of automatic publication. Filesystem metadata rechecks detect changes up to publication. Another same-UID process can change files after validation, and a published record does not certify future on-disk state. Cached replay revalidates that state.
- A state root configured through a symlinked HOME, XDG or OKSOKO_HOME ancestor is supported. Delivery directories below the root must be actual directories, and explicit purge refuses symlinked final application directories.
- Legacy tasks with no viable execution recipe require operator review. TEAM keys remain bound to their original recipe, including across restart and cancellation.
- A committed grant charges the attempt. Crash or lost acknowledgement before verified completion can require manual review even if the process never ran. Older Darwin identities that cannot be corroborated fail closed.
- Physical macOS, physical power loss, live provider schemas and quota behavior, telephone Remote Control, and native MCP integration are **NOT VERIFIED**. Assisted installation and direct stdio replay were exercised offline on Linux.
- Human `devam.md` notes remain untrusted context. They supply no launch, retry or recovery authority.

#### 10. RC9 operating boundaries

- A masked or newly recognized legacy prompt requires manual review. Matching masked text cannot establish that two original inputs were equal. Oksoko keeps no plaintext, digest or recoverable copy of the original. Review any prior dispatch and completed workers before deciding how to proceed.
- Oksoko blocks direct writes to the running installation and supports separate install and development checkouts. The application still runs under the same UID as local tools. Kernel filesystem isolation remains outside v0.1.
- Oksoko Git commands discard inherited `GIT_*` settings, including `GIT_CONFIG_GLOBAL`, and pass `-c core.fsmonitor=false -c core.hooksPath=/dev/null` so Git hooks and advisory fsmonitor do not execute during Oksoko-managed Git operations. Git still reads other non-hook local/global settings. Project identity checks can still wait on a stalled network mount during lease arbitration.


#### 11. RC10 product and verification boundaries

- **Historical RC10 scope.** Antigravity was discovery-only in RC10. For current managed admission and limits see [Usage](../USAGE.md#antigravity).
- **Unverified Environments in RC10:** Real Python 3.11 and Python 3.13 runtimes (only Python 3.11 AST syntax and Python 3.12 runtime were verified in this environment), physical Apple Silicon / Intel macOS hardware, offline wheel/`pip install` packaging without `setuptools`, live `claude`/`codex`/`agy` CLI schemas, and native phone Codex Remote Control remain **NOT VERIFIED** pending [RELEASE_V1_CHECKLIST.md](../RELEASE_V1_CHECKLIST.md).
- **Deferred Low-Risk Race (`F-10a`):** Two concurrent first-boot `ensure_roots()` calls can fail-closed into `adopted="empty"` on `data_dir` rather than `created_by_oksoko=True`; this preserves safety (never over-claims deletion rights) and avoids adding exclusive startup lock contention in v0.1.

#### 12. RC11 operating and verification limits

- Managed Claude and Codex require a clean provider project context. Project-level `.claude`, `.mcp.json` and `.codex` paths and known active billing, hook, helper, plugin or MCP settings in inspected account configuration can block managed execution. Native clients may keep their existing MCP configuration and be used independently of managed dispatch. Oksoko reads provider settings during admission and generates integration previews without editing client configuration.
- Launch verifies executable and file identity near gate release. The local host, OS credential store and any process running with the same UID remain part of the trusted environment. A same-UID writer can race after a filesystem check, and a provider can change settings or authentication schemas after an upgrade. Native setting-source interpretation, actual overage controls and live provider billing remain **NOT VERIFIED**.
- A verified account-bound billing acknowledgement expires after 24 hours and can be revoked explicitly. A failing or mismatched authoritative status probe invalidates an acknowledgement and blocks execution, including after a transient probe failure. Discovery-only listing reports acknowledgement state without altering it. Executable and inspected account-context changes may require a new acknowledgement.
- The no-replace owner-marker publication handles ordinary same-filesystem first boot. The conservative in-root publication path remains available when the parent is unsuitable or the filesystem lacks the atomic rename operation. Concurrent adoption can still retain purge protection for an empty data directory.
- High-specificity token and header signatures cover additional credential shapes. Keep generic unlabelled secrets and transformed values outside prompts. Following a supervisor `SIGKILL`, an admitted provider may keep running and consuming quota until a later reconciliation reaps the verified process group.
- Python 3.11 and 3.13 runtime execution, native billing and provider schemas, physical macOS, phone Remote Control and physical power-loss recovery are **NOT VERIFIED** in this preparation environment.

#### 13. RC12 stabilization and remaining limits

- **Verified Oksoko MCP compatibility:** Applying the exact read-only `oksoko --project <project> integrate --dry-run` entry (`SOURCE_MCP_LAUNCHER` or verified `# OKSOKO-MANAGED-WRAPPER`) for the matching project and active Oksoko state is compatible with managed Claude and Codex runs, while foreign, writable, tampered, or cross-project MCP entries remain fail-closed blocked.
- **Semantic projection of benign provider state writes:** Offline fixtures cover benign Claude/Codex state updates (`numStartups` increment and same-account OAuth token refresh) while blocking absent-to-present flips, account changes, and security-sensitive key mutations. Live native CLI file-write behavior remains **NOT VERIFIED**.
- **Worktree external checkout filter guard:** Isolated worker worktree creation fails closed when tracked or checked-out paths invoke an active external `filter.<name>.smudge` or `filter.<name>.process` command (unused global Git LFS config without matching `.gitattributes` remains allowed).
- **Unverified target environments (explicitly NOT VERIFIED):** Real Python 3.11 and 3.13 runtime execution (Python 3.11 AST + PEP 701 compatibility and Python 3.12.3 / 3.12.16 runtimes are verified), live `claude` / `codex` / `agy` CLIs, real provider billing and overage controls, physical Apple Silicon / Intel macOS hardware, phone Codex Remote Control, and physical power-loss recovery remain **NOT VERIFIED** pending [RELEASE_V1_CHECKLIST.md](../RELEASE_V1_CHECKLIST.md).

#### 14. RC13 and RC14 stabilization and remaining limits

- **Git partial-clone & promisor hardening:** `_run_git()` disables `protocol.allow`, `core.sshCommand`, `credential.helper`, and `GIT_NO_LAZY_FETCH=1`, and `create_isolated_worktree()` fails closed on partial/promisor clone configurations.
- **SQLite contention & read-only MCP enforcement:** All session-release paths route through `_release_session()` retries; `mcp-serve --read-only` opens `StateStore` with `read_only=True` (`?mode=ro` + `PRAGMA query_only = ON`) and `oksoko_quota` merges probes in memory without writing to `state.db`.
- **Probe & wrapper hardening:** `run_probe_cmd()` isolates probes in their own process group (`start_new_session=True`), reaps/terminates stragglers, and enforces bounded output; `NativeContext` pins MCP managed wrapper interpreter symlink chains; `redact_secrets()` covers AWS STS `ASIA*`, `passphrase`, `*_cookie`, short `Basic` credentials, `@` in URL passwords, and nested JSON `Authorization`/`Cookie` objects.
- **Unverified target environments (explicitly NOT VERIFIED):** Real Python 3.11 and 3.13 runtime execution on this host (only Python 3.12.3 runtime and Python 3.11 AST syntax are verified here), physical Apple Silicon / Intel macOS hardware, live `claude` / `codex` / `agy` CLIs and billing/overage controls, phone Codex Remote Control, networked PyPI `pip` wheel installation, and physical power-loss recovery remain **NOT VERIFIED** pending [RELEASE_V1_CHECKLIST.md](../RELEASE_V1_CHECKLIST.md).
