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
