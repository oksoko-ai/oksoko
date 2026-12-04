---
name: oksoko
description: Use Oksoko with official provider CLI profiles, preview local client configuration, and submit and verify bounded work through the CLI or an operator-enabled experimental MCP server.
---

# Oksoko

Use an existing Oksoko installation. Check `oksoko --version`, the relevant `--help`, and MCP tool discovery before using experimental capabilities.

## Native sign-in and profiles

The operator signs in personally through the official Claude Code (`claude`), Codex (`codex`), or Antigravity (`agy`) CLI. Use a subscription with overage disabled and keep paid API fallback disabled. Leave passwords, tokens, and OAuth material in the native login flow. Keep credential files out of prompts, logs, and project checkouts. Provider diagnostics such as `oksoko agents` and `oksoko quota` can contact the provider. Run live checks and submit work within the operator's authorization.

- Use `claude`, `codex`, or `agy` as the profile ID for the provider's default native login.
- For a named profile, use a separate absolute, user-owned directory with mode `0700`. Keep it clear of the provider's default configuration, other profile roots, registered projects, and Oksoko state. The root must not contain the user's home directory. Use `oksoko --json paths` to locate Oksoko state without creating it.
- Have the operator open the selected native client and complete its sign-in flow. For a named profile, launch `claude` with `CLAUDE_CONFIG_DIR`, `codex` with `CODEX_HOME`, or `agy` with `HOME` set to that profile's root. Antigravity keeps its account state under `.gemini` inside that root. Register the root with `oksoko agents profile-add NAME --provider PROVIDER --config-root ABSOLUTE_DIR --confirm` and check `oksoko agents profile-list`. Use a provider-prefixed name such as `codex-2`.
- Register or update the intended project allowlist with operator approval using `oksoko init --allow` or `oksoko config --allow`. Preserve existing approved entries when updating it. Antigravity requires a Git checkout with a commit and passing usage and credit checks. If Oksoko requires `oksoko agents billing-ack PROFILE --confirm`, have the operator confirm the applicable billing conditions for that profile first.

## Preview client configuration

Run `oksoko --project "$PROJECT" --json integrate --dry-run` with the absolute project path and intended Oksoko state. Review the proposed read-only stdio entry and the selected client profile or file. Preserve the generated absolute command, arguments, and environment. The preview provides Claude Code JSON, Codex TOML, and the Antigravity server entry. Antigravity CLI can register the entry with `agy mcp add` in the intended native profile. An ACP host can pass the entry as a stdio server when creating a session. Apply client configuration and restart the session when authorized. After setup, discover tools and confirm the project binding.

## Submit and verify bounded work

Agree on the project, profile, requested output, allowed paths and effects, permission scope, and timeout. Use `chat_only` for conversation, `read_only` for inspection, or `workspace_write` for explicitly approved edits. Keep the same idempotency key for the same request. This example uses an approved `codex-2` profile.

```bash
oksoko --project "$PROJECT" --json run --agent codex-2 --mode solo \
  --scope read_only --timeout 120 --idempotency-key "$REQUEST_KEY" \
  "Summarize README.md in five bullets and cite the relevant sections."
oksoko --project "$PROJECT" --json task-status "$REQUEST_KEY"
```

Record the task ID, check the final status and any required human action, and verify the output against the requested scope and source files. If the result is missing or interrupted, look up the existing request before starting another run. Use `--has-external-side-effects` when applicable so failover cannot blindly replay the task. For write-worker output, use `oksoko --project "$PROJECT" deliverables inspect TASK_ID`, review the changes, and run the relevant checks on the delivered changes. Apply only after approval with `deliverables apply TASK_ID --confirm --expect-manifest-sha256 APPROVED_DIGEST` against the same project.

## Experimental v0.4 local MCP

For a build that supports External Director, add `--external-worker PROFILE --external-owner-key-file ABSOLUTE_PATH --external-dispatch` to the integration dry run to preview a project-bound local stdio server. The owner key is 64 lowercase hexadecimal characters from a random generator in a private operator-owned file outside the project. Keep its contents out of requests and client responses. The single-worker path is read-only and uses the selected worker profile.

Use `oksoko_external_worker_preflight` to inspect the binding and cached quota. Use `oksoko_external_job_reserve` with a stable request ID, then `oksoko_external_job_start` with the returned job ID and the same description. Read the result with `oksoko_external_job_receipt`. Reconnect and look up the same receipt after interruption. Use `oksoko_external_job_cancel` for an authorized cancellation and check the returned state. Final provider admission happens at launch.

## Analysis and collaboration modes

When the installed build offers `oksoko work`, start the local queue with `oksoko work serve` if the web service is closed and the user requested a runner. Use `work submit --mode MODE --request-id ID`, `work status JOB_ID`, and `work cancel JOB_ID`. MCP exposes matching `oksoko_work_*` tools on an operator-enabled `--external-workflows` connection with an owner key and registered project. Both entry points share the panel job service. Use one request ID per intended job.

For Autopilot, collect a time with an explicit UTC offset, show the exact schedule to the user, and apply its displayed digest only after explicit approval with `work approve JOB_ID --digest DIGEST` or `oksoko_work_approve`. An approval applies to one proposed schedule.
