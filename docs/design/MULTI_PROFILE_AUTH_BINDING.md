# Design note — v0.2 Work Package 2a: Multi-Profile Auth Binding

**Status:** D1–D4 decided by the owner (2026-11-30). Implementation of step 1 (config + profile validation) started in the main repository.
**Scope:** `P2-09` (external multi-profile auth binding). It is the foundation for intra-provider failover and `SMART_ROUTING` (`STRATEGY.md` §4.2, `ROADMAP.md` v0.2).

## 1. Problem (live evidence, 2026-11-29 ~22:00Z)

- `CODEX_HOME=~/.codex` (Account 1, `codex:e5f94273…`) left an authoritative `codex_app_server` hold (`provider_denied=true`) in the main `state.db`.
- `CODEX_HOME=~/.codex-2` (Account 2, `codex:713d0881…`, 5h=100%) could not be used through the same `state.db`. The fresh probe has a different `account_scope`, so `merge_quota_observation` keeps the hold (`same_identity` is false). `quota recover` also refuses it, because it only accepts `runtime_error_signal` holds.
- Account 2 worked only in a separate `OKSOKO_HOME` (`tsk-ddac07e915d1`).

This is correct fail-closed v0.1 behavior. The design gap is that one `state.db` cannot represent two authorized accounts of the same provider.

## 2. Current state (source facts)

| Fact | Where |
| --- | --- |
| `AgentProfile` already has `profile_id`, `auth_profile`, `model` and `quota_pool`. Default pool is `provider:auth_profile`. | `src/oksoko/models.py:223-251` |
| `QuotaSnapshot` default pool is `provider:account_scope`. This is a **different key** from the profile default. | `src/oksoko/models.py:322-323` |
| Registry name = `profile.profile_id` (falls back to `adapter.name`). Built-ins register once, as `claude` and `codex`. | `src/oksoko/adapters/registry.py:84`, `src/oksoko/core.py:258` |
| `quota_snapshots` is keyed by registered name (`provider TEXT PRIMARY KEY`), one row per name. | `src/oksoko/store.py:209-213` |
| `bind_quota_observation` rewrites `provider`, `quota_pool` and `auth_profile` to the profile's values. A mismatch makes the result `scope_mismatch`/`unknown`. | `src/oksoko/adapters/registry.py:285-304` |
| The account identity comes from the CLI's own environment (`CODEX_HOME`/`CLAUDE_CONFIG_DIR`/`HOME` inherited by the Oksoko process). `request.env_overrides` must **not** change these values. | `src/oksoko/runner.py:46-48`, `src/oksoko/adapters/base.py:661-666` |
| `NativeContext` hashes the identity homes and account files into `account_context`. It also validates an isolated `CODEX_HOME` against project overlap. | `src/oksoko/adapters/context.py:86,601-606,845-856,879-889` |
| Profiles live only in process memory. Nothing persists them across CLI invocations. | audits `P2-09` PARTIAL |

## 3. Goals and non-goals

**Goals**
1. Persist named auth profiles per provider (e.g. `codex` → `~/.codex`, `codex-2` → `~/.codex-2`) in Oksoko config.
2. Launch each profile with its own config root, set by the trusted adapter path, not by the caller.
3. Keep quota holds, recovery and identity per profile/account. One account's hold never blocks another account, and never gets cleared by another account's probe.
4. Make the profiles visible in `doctor`, `quota`, `status`, `agents` and the read-only MCP tools.

**Non-goals (hard limits)**
- No copying, extracting or synthesizing credentials, tokens or cookies. Oksoko only points the official CLI at a config root that the user logged into with the CLI's own login flow.
- No silent account rotation to stretch a provider's usage limits. Using a second account is an explicit operator decision, made once at first setup (see §6, D1).
- No model/effort selection (`SMART_ROUTING` proper) in this package. That is WP2b, on top of this one.
- Antigravity was out of scope for 2a; named `agy` profiles were added later (§4.7).

## 4. Proposed design

### 4.1 Config: `auth_profiles`
New `GlobalConfig.auth_profiles: dict[str, dict]` with strict validation:
```json
{"codex-2": {"provider": "codex", "config_root": "/home/me/.codex-2", "label": "Account 2"}}
```
- `config_root` must be absolute, exist, be a directory owned by the current user, not be group/world-writable, and resolve (`realpath`) outside every registered project and the Oksoko state roots. It must also be unique across profiles and different from the provider's default root, unless the profile *is* the default.
- The built-in `codex` profile uses `.codex` under the platform's normal user home, regardless of inherited `CODEX_HOME`.
- CLI: `oksoko agents profile add <id> --provider codex --config-root <dir> --confirm`, plus `profile list` and `profile remove <id> --confirm`. Adding or removing a profile appends an audit event.

### 4.2 Registration
`core` registers one `AgentProfile` per configured profile: `profile_id=<id>`, `agent=provider`, `auth_profile=<id>`, and a shipped adapter instance that carries `config_root`. `--agent codex-2` and `allow=[...]` then work through the existing registry name paths.

### 4.3 Launch binding (identity-safe)
- Before capturing `NativeContext`, the built-in Codex profile drops inherited `CODEX_HOME` and uses the native user home. Named Codex and Claude profiles set their registered configuration roots. `account_context` covers the selected root for the existing start/end fingerprint checks.
- `request.env_overrides` keeps rejecting identity homes. The binding is never caller-supplied.
- The quota probe (`codex app-server` `account/rateLimits/read`) runs with the same bound env, so probe identity = execution identity.

### 4.4 Quota identity and pools
- Snapshots stay keyed by registered name, so each profile gets its own row. No schema change is needed for the key. A schema version bump is still recommended to record the profile table.
- **Account pinning:** the first high-confidence probe for a profile records its `account_scope`. A later probe with a different `account_scope` for the same profile is treated as an identity conflict (fail-closed hold + `doctor` error), not as a recovery. That covers someone re-logging another account into the same root.
- **Pool key:** make the effective pool account-based once known (`codex:<account_scope>`). Two profiles that turn out to be the same account then deduplicate into one pool. Until the account is known, use `provider:<auth_profile>` and `confidence=unknown`. This resolves the profile-vs-snapshot default-key mismatch in §2.
- `merge_quota_observation` and `recover_runtime_quota_pool` need no relaxation. They already compare `auth_profile` and `account_scope`, and become correct per profile once each profile has its own row and bound probe.

### 4.5 Claude (in scope for 2a, owner decision 2026-11-30)
- Binding: `CLAUDE_CONFIG_DIR=<config_root>`, set by the adapter as in §4.3. `NativeContext` already handles an isolated `CLAUDE_CONFIG_DIR` (`src/oksoko/adapters/context.py:764-765`).
- Binding check: `claude auth status` (JSON) reports `configDirectory`. Its realpath must equal the profile's `config_root`, otherwise the profile is `auth_required`/fail-closed.
- Account identity: `claude auth status` has no account UUID, but it reports `orgId` and `email`. Proposal: `account_scope = "claude:" + sha256(orgId + "\0" + email)`. Only the hash is stored; the email itself is never written to `state.db`, events or output. This is the CLI's own status output, not a token or credential file.
- Quota: still `cli_no_official_quota_api`, so availability stays `unknown` with no windows. A known `account_scope` enables account pinning (§4.4) and same-account deduplication. It does **not** enable automatic recovery from a hold: Claude holds only come from `runtime_error_signal` and clear through the existing manual `quota recover` path.

### 4.6 Billing and acks
`billing.py` already fingerprints `profile_id`/`auth_profile`. Billing acks become per profile, so a new profile requires its own ack before managed execution.

### 4.7 Antigravity (`agy-<suffix>`, added 2026-12-02)
- `agy` has no configuration-directory variable. The only supported way to point it at another account is to run it with another `HOME`, so an `agy` profile's `config_root` is that `HOME` and the account state lives in `<config_root>/.gemini`. `AgyAdapter._config_root_env_key = "HOME"`.
- The reserved default root is `~/.gemini`. `validate_config_root` applies the usual rules, so a root such as `/home/me/agy-2` is valid, while `~`, `~/.gemini`, a project or Oksoko state are rejected.
- Registration: `AgyAdapter(config_root=root, auth_profile=<id>)` with `AgentProfile(<id>, agent="agy", provider="agy", auth_profile=<id>)`, as for Codex (`provider` is the agent name, while the default `agy` profile records the vendor `google`). The adapter's own `default_profile()` returns the same shape, so the launch-time `/usage` snapshot carries `auth_profile=<id>` and pools `agy:<id>:<group>`; core also binds that snapshot to the registered name before recording it, so it never lands on the default `agy` row.
- Environment: discovery, `/usage` and `/credits` probes, the model catalog and managed turns all run from the same `NativeContext` with `HOME=<config_root>`. The adapter also strips explicit `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_STATE_HOME` and `XDG_CACHE_HOME` (not `XDG_RUNTIME_DIR`) so the CLI cannot fall back to the default account's XDG state. `PATH` and binary discovery still use the real home (`~/.local/bin`). `build_sanitized_env` is otherwise unchanged. The child does not see `~/.gitconfig` or other dotfiles of the real home.
- Context checks: the project/ancestor scan for `.agent`, `.agents`, `.gemini`, `.agy`, `.antigravity` and `.mcp.json` exempts both the profile `HOME` and the real home when they are only ancestors, so the default account's `~/.gemini` does not block the second account. Either home is still checked when it is the working directory or project root. A working directory or project inside the profile root fails closed ("Antigravity profile root overlaps project settings").
- Routing treats every registered Antigravity adapter alike: read-only slash prompts exclude all of them, routing refreshes the model-scoped snapshot of each allowed one, the discarded read-only worktree path accepts `agy-<suffix>` assignments, and MCP director registration stays refused for all of them.

## 5. Test plan (deterministic, fake adapters)
1. Config validation: relative path, symlink escape, path inside the project, world-writable, duplicate root and missing directory are all rejected.
2. A hold on profile A + an available probe on profile B → A still held, B routable. The main live-evidence scenario is reproduced offline.
3. Account change under one profile → conflict hold, no recovery.
4. Two profiles on the same account → one deduplicated pool, a hold on either blocks both.
5. `env_overrides` with `CODEX_HOME` is still rejected, while the profile-bound root reaches the child env and the `account_context` hash.
6. Default single-profile behavior is byte-for-byte unchanged (existing 395 tests pass).
7. `cross_account_failover=false` → an exhausted `codex` never routes to `codex-2` automatically; `true` → it does, and only after pool deduplication shows a distinct account.
8. Claude: a `configDirectory` mismatch fails closed; the email never appears in `state.db`, events or CLI/MCP output; the same `account_scope` under two profiles deduplicates.
9. Profile name validation (D2) rejects `codex`, `codex@x`, `Codex-2`, `../x`.
10. Live smoke (manual, owner-approved): `--agent codex-2` SOLO READ_ONLY on the main `state.db` while Account 1 holds, plus `--agent claude-2` if a second Claude login exists.

## 6. Owner decisions (2026-11-30) and open questions

- **D1 — Cross-account failover is a first-setup configuration choice.** `AGENTS.md` forbids bypassing provider usage limits, so automatic failover from an exhausted account to another account of the *same provider* is never silently enabled.
  - Setting: `GlobalConfig.cross_account_failover: bool = false`.
  - First setup asks the question once, explaining that each account must be independently authorized for this use. This covers `oksoko init` on a fresh state, the first `agents profile add` that creates a second profile for a provider, and `AI_INSTALL.md`. The answer and an audit event are recorded.
  - Non-interactive setup without an answer keeps `false`. Changing it later needs `oksoko config --cross-account-failover on|off --confirm`.
  - With `false`, a second account is used only through explicit `--agent <profile>` or the project `allow` list. Same-account model failover (WP2b) is unaffected.
- **D2 — Profile naming: `<provider>-<suffix>`, e.g. `codex-2`, `claude-2`** (chosen by Claude at the owner's request).
  - Why: shell-safe with no quoting, valid in file names, matches the existing `~/.codex-2` convention, and stays readable in task records.
  - `@` is avoided because it reads as an email, which is the wrong signal next to account data.
  - Validation: `^(claude|codex|agy)-[a-z0-9][a-z0-9-]{0,23}$` (`agy` added with §4.7). The bare provider name stays reserved for the implicit default profile.
  - The human-readable account name goes in `label` and is shown in `doctor`/`quota`.
- **D3 — Claude is in scope for 2a** (§4.5).
- **D4 — Implement directly in the main repository** `~/projects/oksoko` (`main`, no extra worktree), because Claude, Codex and Antigravity all share that folder. The installed runtime `~/.local/opt/oksoko` stays a separate checkout and is updated only from a reviewed commit (`AGENTS.md`). No commit/push without the owner's explicit instruction.

## 7. Phasing
- **2a** (this note): config + registration + launch binding + per-profile quota identity + visibility.
- **2b:** intra-provider model failover and pool-aware routing (`SMART_ROUTING` foundations), using 2a's identities.
- **2c:** model/effort auto-selection with visible rationale.
