# Claude Quota from the Official Status Line (ROADMAP v0.2 item 2)

> Status (2026-12-11). Implemented on Linux and macOS. This note records the 2026-11-30 design. See [current setup and freshness](../USAGE.md#optional-claude-subscription-quota).

Goal: when Oksoko routes, Claude should have real `5h` and `7d` percentages instead of `unknown`. The data comes only from the documented Claude Code status-line input.

## 1. What the official documentation says

Source: <https://code.claude.com/docs/en/statusline>, read 2026-11-30.

Confirmed:
- `statusLine` in `settings.json` (`type: "command"`, `command`, optional `padding` and `refreshInterval`) runs a local command. The command receives a JSON object on stdin. The docs note that the status line "does not consume API tokens".
- `rate_limits.five_hour.used_percentage` and `rate_limits.seven_day.used_percentage` are numbers, "from 0 to 100".
- `rate_limits.five_hour.resets_at` and `rate_limits.seven_day.resets_at` are "Unix epoch seconds" (integers, not ISO strings).
- Plans: `rate_limits` "appears only for claude.ai Pro, Max, and Ultra subscribers". It "appears only after the first API response in the session".
- Each window "may be independently absent". Claude Code "drops a window once its `resets_at` time passes".
- `rate_limits.spend_limit` is a separate object (`used_percentage`, `resets_at`, `used_usd`, `limit_usd`, `period`). It appears only "behind a Claude apps gateway" (v2.1.251+, some fields v2.1.284+). It is out of scope here.
- When the script runs: at session start or resume, on a new assistant message, after `/compact`, on permission or vim mode changes, when `refreshInterval` elapses, and when a window reaches `resets_at`. Updates are debounced at 300 ms. A newer update cancels a script that is still running.
- The input has no account email, OAuth token or API key fields. It does have `cwd`, `transcript_path`, `workspace.repo`, `session_id` and `cost`, which we drop (see §2).

Not confirmed (treat as unknown until verified on a real install):
- Team, Enterprise and API-key plans. The docs don't list them, so we assume `rate_limits` is absent.
- The minimum Claude Code version that emits `rate_limits`. Only `spend_limit` has a stated version.
- Whether the status line runs in headless `claude -p` mode, which is how Oksoko runs managed jobs. We assume it does **not**, so snapshots come only from the owner's interactive sessions.
- Which environment variables the command inherits (for example `CLAUDE_CONFIG_DIR`), and the script timeout.
- Whether the percentages are per account or per organization. We treat them as one account-level pool for the bound auth profile.

## 2. Snapshot writer (status-line helper)

The helper is a stdlib-only entry point: `python3 -m oksoko claude-statusline --profile <auth_profile> [--passthrough]`.
- Oksoko **never edits** `~/.claude/settings.json` or a profile's `CLAUDE_CONFIG_DIR`. `oksoko doctor` prints the snippet, and the owner pastes it into the settings of the matching profile. The profile id is passed explicitly, so we don't rely on unconfirmed environment variables.
- It reads stdin with a 64 KiB cap and parses JSON. On any error it writes nothing, prints a minimal line and exits 0, so it never breaks the UI.
- It keeps only an allowlist and drops everything else, including the email, cwd, paths, repo, transcript, session id, cost and `spend_limit`:
  ```json
  {"schema": 1, "source": "claude_statusline", "auth_profile": "default",
   "written_at": "2026-11-30T12:00:00Z", "claude_version": "2.x.y",
   "windows": {"five_hour": {"used_percentage": 23.5, "resets_at": 1738425600},
               "seven_day": {"used_percentage": 41.2, "resets_at": 1738857600}}}
  ```
  `windows` may be empty. An empty object still records that the session is alive but has no data.
- Path: `<state_dir>/telemetry/claude/<auth_profile>.json`. `state_dir` comes from `resolve_paths()` and honors `OKSOKO_HOME`. The directory is mode `0700` and the file `0600`. The profile id is validated against `[A-Za-z0-9_-]{1,64}` to prevent path traversal.
- Writes are atomic: `tempfile.mkstemp` in the same directory, write, `fsync`, `os.replace`, then `fsync` the directory. Concurrent sessions race last-writer-wins, which is fine because each write is a complete snapshot.
- `--passthrough` copies the original stdin to stdout. That lets an owner's existing status-line script run after it in a pipe without losing anything. Without the flag, it prints a short `5h 23% · 7d 41%` line.
- Performance: no network or subprocesses, one small write. Python start-up (~50 ms) is well inside the 300 ms debounce.

## 3. Reader: `ClaudeAdapter.probe_quota_for`

The reader overrides the base `probe_quota_for`. Discovery keeps priority: no binary → `OFFLINE`, not logged in → `AUTH_REQUIRED`, and `paid_api` billing → no subscription telemetry. After that:
1. Read `<state_dir>/telemetry/claude/<auth_profile>.json` with a size cap. Reject symlinks, files not owned by the user, and group- or world-writable files. If the file is missing or unparseable, return `UNKNOWN` with source `claude_statusline:missing`.
2. Validate the schema: numbers must be finite with `0 <= used <= 100`, `resets_at` must be an integer, and `auth_profile` must equal the profile being probed. Any violation gives `UNKNOWN` (`claude_statusline:invalid`). Values are never clamped into range.
3. Freshness: `age = now - written_at`. If `age < -60 s`, report clock skew and return `UNKNOWN`. If `age > ttl`, return `UNKNOWN` (`claude_statusline:stale`). The original design used 300 s. The current default is 1800 s, with a configurable range of 60 to 1800 s. Stale data is **never** treated as available, because the same pool is also spent from claude.ai, other machines and headless runs that the status line does not see.
4. Per-window rules: if `resets_at <= now`, drop that window, matching what Claude Code does. Usage after a reset is unknown, not 0. Otherwise create `QuotaWindow(name="5h"|"7d", remaining_pct=100-used, used=used, unit="percent", reset_at=<ISO from epoch>)`.
5. Build the `QuotaSnapshot` with `observed_at=written_at` (the time it was observed, not the time it was read), `ttl_seconds = ttl - age`, `source="claude_statusline"`, `quota_model=SUBSCRIPTION`, `quota_pool` from the profile, and `auth_profile` and `account_scope` set to the profile.
6. Confidence:
   - `medium`: both windows present and fresh. The data is official but passive and may lag usage from other surfaces.
   - `low`: only one window is present. The missing window counts as unknown, so the bottleneck comes from the window we have, and the router stays reserve-cautious.
   - `unknown` / `Availability.UNKNOWN`: no windows, stale, invalid or missing.
   - `high` is never used, so `merge_quota_observation` can't promote this data the way it promotes Codex app-server data.
7. Exhaustion: if any window has `used >= 100` and `resets_at > now`, return `EXHAUSTED` with `retry_after_seconds = resets_at - now`. This feeds `paused_quota` and `next_retry_at_iso`.
8. Capabilities: `quota_telemetry` and `reset_time_reporting` become `PARTIAL`.

Merge with live run signals: a real usage-limit error from `claude -p` still wins over a status-line snapshot until that window's `resets_at`.

## 4. Privacy and terms

- We use only a documented, local, user-configured Claude Code interface. There are no network calls, no cookies, no OAuth or keychain reads, no `~/.claude/.credentials*` access and no undocumented endpoints (for example usage URLs seen in network traffic).
- We don't start hidden interactive sessions or force `refreshInterval` just to collect data. If no session is running, the honest answer is `unknown`.
- The snapshot holds two percentages, two reset times, the Claude version, the profile label and a timestamp. It has no email, token, organization id, path, repo or session id. CLI, MCP and event-journal output show the windows only.
- Installation is opt-in and manual. Removing the `statusLine` entry stops collection, and `oksoko` can delete the telemetry file.

## 5. Acceptance tests (deterministic, stdlib `unittest`, no real `claude`)

Writer:
1. The documented sample input produces exactly the allowlisted keys. `cwd`, `transcript_path`, `session_id`, `workspace`, `cost`, `spend_limit` and any injected `email`/`token` keys are absent.
2. Missing `rate_limits`, missing single windows and `null` values produce an empty or partial `windows` and no exception.
3. Oversized input (over 64 KiB), invalid JSON or a non-object root writes nothing and exits 0.
4. The write is atomic: a crash between write and replace leaves the previous file intact, and no temp files are left behind.
5. The file is mode `0600` and the directory `0700`. Profile ids `../x`, empty and over 64 characters are rejected.
6. `--passthrough` returns stdin byte for byte.

Reader:
7. A fresh snapshot with both windows gives `5h`/`7d` remaining = 100 − used, ISO `reset_at`, and confidence `medium`.
8. With one window present, confidence is `low`, and the other window is not reported as 100 % remaining.
9. `written_at` older than the TTL, or more than 60 s in the future, gives `UNKNOWN`. The router lists Claude under `stale_or_unknown`.
10. A window with `resets_at <= now` is dropped, not treated as 0 % used.
11. `used = 100` with a future reset gives `EXHAUSTED` with the correct `retry_after_seconds`.
12. Out-of-range values, NaN, booleans as numbers, a string `resets_at`, a profile mismatch, a symlink or a group-writable file give `UNKNOWN`.
13. `paid_api` billing or no authentication ignores the file.
14. Two profiles (`default`, `claude-2`) read separate files, and the pool summary keeps them apart.
15. `select_provider` with fresh Claude telemetry and fresh Codex telemetry routes by real percentages, and the decision confidence is `normalized_known`.
16. A test greps the module source to confirm the reader never opens paths under `~/.claude` and makes no network calls.

Manual smoke test (owner, not in CI): add the snippet to one profile on Pro, Max or Ultra and send one message. Check that `oksoko quota` shows `5h`/`7d` matching `/usage`. Then wait past the TTL and check that it shows `unknown`.
