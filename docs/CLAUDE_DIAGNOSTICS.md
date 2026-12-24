# Claude Diagnostics

This page explains how Oksoko reports managed Claude quota. A refusal caused by settings, a missing
Claude CLI, and a missing status-line measurement are reported separately. In every one of these cases
the quota stays unknown. Oksoko never guesses a value and never edits Claude settings.

## Reported states

`oksoko.adapters.claude.claude_quota_diagnostic(snapshot)` sorts a quota snapshot into one state label.
It returns `state`, `isolated_profile`, `quota_known` and the snapshot's own sanitized `message`.
It does not change availability, routing, or any file.

| State | Snapshot source | Availability | Meaning |
| --- | --- | --- | --- |
| `settings_refused` | `adapter_fault_isolated` | `offline` | Claude is installed. Its settings contain active hooks or another command or billing override, so managed Claude refuses to start. This is not an outage. |
| `probe_fault` | `adapter_fault_isolated` | `offline` | Some other context or probe error was isolated. |
| `offline` | `discovery` | `offline` | The Claude CLI was not found. |
| `auth_required` | `discovery` | `auth_required` | Claude is not logged in with a verified subscription account. |
| `paid_api` | `discovery` | `auth_required` | Claude uses paid API billing, so subscription quota is not measured. |
| `statusline_missing` | `claude_statusline:missing` | `unknown` | No status-line reading exists for this profile yet. |
| `statusline_unsupported` | `claude_statusline:missing` | `unknown` | The status-line hook is not supported on this platform (Windows). |
| `statusline_stale` / `statusline_invalid` | `claude_statusline:stale` / `:invalid` / `:clock_skew` | `unknown` | A reading exists, but it is stale, invalid, or dated in the future. |
| `measured` | `claude_statusline` | from windows | A fresh reading exists. `quota_known` is true only when a window reports a percentage. |
| `disabled` | `registry` | `offline` | The adapter is disabled or not registered. |

A settings refusal keeps the `adapter_fault_isolated` source and `offline` availability on purpose.
Admission stays refused, and the next working probe replaces the hold as before. Only the message
changes. It starts with `Provider settings refused (isolated):` and says whether the refusal comes
from the default Claude settings or from an isolated auth profile.

Messages never include paths, profile names, setting values, hook commands, accounts or credentials.

## Quota report

`oksoko quota` probes each profile. Each refreshed Claude entry carries `probe_diagnostic` in both
formats. It holds the latest probe result (`state`, `message`, `source`, `availability`,
`observed_at`, `isolated_profile`, `quota_known`). It does not depend on the stored snapshot used for
admission. A runtime quota hold therefore keeps its `exhausted` availability for routing, and the
report still shows a new settings refusal. The text report prints it below the profile line, for
example `probe: settings_refused - Provider settings refused (isolated): ...`. A fresh measured
reading prints no extra line. The message is redacted again, folded to one line and bounded.
Summaries built from stored data only (no probe), and other callers of the engine summary such as
MCP and the Panel, do not add this field.

## Manual capacity check

`oksoko quota check-claude [profile] [--json]` makes one short subscription request on demand. The
profile defaults to `claude`. No registered project is needed. Nothing else runs it: quota display,
preflight and task dispatch never make a model request.

**The check is report-only.** It writes no quota observation, no runtime hold and no stored snapshot,
and it never changes routing. Its events are not bound to a verified account or seat and a
registration identity, and the stored observation and the router do not carry that binding in this
version. Recording them could attribute a reading or a rejection to the wrong account after an account
switch or a recreated profile. Automatic routing and persistence therefore remain unchanged: ordinary
Claude dispatch with unknown quota is still allowed, and a real rejection is still recorded only by a
normal task or the status line. `quota_recorded` is always `false` and `evidence_scope` is
`report_only`.

Since v0.8.4, managed Claude runs recognize Opus, Sonnet, Fable, usage credit, monthly and organization limits as quota rejections, including notices ending with a hint or `progress saved`. They also recognize `api_error_status` 429.

Before launch the command requires an enabled Claude profile with a verified subscription (paid API
sessions are refused) and no stored Oksoko quota hold on the profile, its account or its pool. That hold
check reads stored data only, is repeated with the registration and provider-context checks at the
moment of launch, and is best effort: two checks started together are not serialized and may both
spend a request. The request runs once through the bounded runner in an empty temporary directory with
a 40 second deadline, no tools, no MCP servers, user settings only and no session persistence. Oksoko
never retries it and never falls back to another profile or to paid API. This does not show that Claude
makes a single internal request or that it never uses separately enabled overage billing; both were
not checked. After the request the configuration is re-read and the registration, enabled state and
provider context are confirmed again. If any changed, the result is discarded and the status is
`unverified` with error kind `profile_changed`.

Result `status` values, with exit code 0 only for `accepted`. Precedence is top to bottom:

- `unverified`: a timeout, cancellation or incomplete output, whatever the stream contained. No
  events are reported.
- `unverified` (`conflicting_result`): more than one terminal result, an undecodable or ambiguous
  record, or any `rejected` event beside a successful terminal result. The whole stream is tracked
  for this (not only the last 32 events or the last result), and the exit code does not matter.
- `accepted`: exit 0, one complete successful result whose reply is exactly `.`, and no `rejected`
  event anywhere in the stream.
- `unverified` (`unexpected_reply`): a successful result with any other reply. No events are reported.
- `unverified` (`process_error`): a successful result with a nonzero exit.
- `unverified` (`missing_terminal_result`, `invalid_terminal_result`): no terminal result, or one that
  is malformed. A `rejected` event alone is not a confirmed rejection.
- `quota_rejected`: one terminal error result classified as quota exhaustion, or a nonzero exit
  with no terminal result and a strongly classified quota diagnostic on bounded stderr. A policy
  refusal, authentication or network failure stays `unverified`.
- `unverified`: everything else.

The account identity discovered in the launch context must agree with the one the initial probe
verified, or the command refuses. At launch the verified identity is attached to the stored hold
view, so a same-account hold in a separately configured pool is found; a newer stored hold is
evaluated on its own and is never replaced by the older probe snapshot. Without a verified identity
the configured profile/pool fallback applies, exactly as for ordinary routing.

`rate_limit_events` (only for `accepted` and `quota_rejected`) list the window (`5h` or `7d`), status
and reset time. A number Claude sent appears as `reported_utilization`, exactly as received. Its unit
is unverified (a fraction could be read as a percentage), so the report derives no remaining capacity
from it and never invents a number. An `allowed` event with only a reset time proves the request
worked; it does not show how much quota remains.

Limitations: with Claude Code 2.1.339 the observed event had a reset time and no number, so the check
usually cannot report remaining quota. The check uses a small amount of subscription quota.
Interactive `/usage`, saved OAuth tokens and internal endpoints are never used. The flag set and event
format were checked against fixtures only. A real run needs Claude Code and was not performed here.
Account-bound persistence and routing from this evidence, and serialization of concurrent checks,
remain future work.

## Supported isolated setup

1. Keep the default Claude settings for your own interactive use. If they contain hooks, the default
   `claude` provider stays refused for managed work. Oksoko does not remove or change those hooks.
2. Create a separate Claude configuration root for Oksoko and register it with
   `oksoko agents profile-add`. Log in to Claude once with that configuration.
3. Keep that root free of hooks, `env`, API key helpers, plugins and other overrides that managed
   Claude refuses.
4. To measure quota, add the `statusLine` that `oksoko doctor` prints for that profile to the
   isolated root's own `settings.json`, by hand. The only accepted form is the Oksoko
   `claude-statusline --profile <name>` command with an absolute path to an `oksoko` executable
   that you own and that is not group- or world-writable.
5. Use Claude interactively with that configuration so it writes a reading.

## Evidence limitations

- Claude provides quota only to the status-line hook of an interactive session. Until a session
  writes a reading, the profile is reported as `statusline_missing` and the quota stays unknown.
- Each auth profile reads only its own status-line file. A reading from the default profile is never
  used for an isolated profile, and the reverse is also true.
- A reading is fresh for the status-line TTL (at most 30 minutes). After that it is shown only as a
  stale last reading and is never used for admission.
- On Windows the status-line hook has no verified form. Managed Claude refuses any `statusLine` there,
  and quota stays unknown.
- A settings refusal does not show which setting was refused. Review the Claude settings yourself.
  Oksoko does not print or edit them.
