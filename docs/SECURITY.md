# Security & Threat Model

## Threat Model Summary

| Threat | Mitigation in Oksoko v0.1 |
|---|---|
| **Shell / Argv Injection** | All subprocess calls use `subprocess.Popen` / `asyncio` with `shell=False` and explicit `list[str]` arguments. Prompt strings are never interpolated into shell commands, and `--` option terminators are used where supported. |
| **Path & Symlink Traversal** | All project and file paths are resolved via `Path.resolve()` and verified to stay within the registered project root. Escaping symlinks are rejected. |
| **Worker Privilege Escalation / Recursion** | Roles (`DIRECTOR` vs `WORKER`) are bound to server-side session records and fencing tokens in SQLite, never trusted from prompt text or client `caller_role`. Managed workers are blocked from MCP write tools via active project leases, OS process-tree ancestry checks against active SQLite worker attempts, and `OKSOKO_MANAGED_ROLE=worker`. Without OS-level sandboxing (UID separation/containers), an independent same-user process outside a managed worker tree shares local filesystem/SQLite privileges. |
| **Dual-Director Write Conflict** | Single-writer project lease enforced inside SQLite transactions with monotonic `fencing_token`. Stale directors are rejected. |
| **Prompt Injection via Worker Output** | Worker outputs are treated as untrusted data wrapped in explicit untrusted-data boundaries, never executed as shell commands or trusted system instructions. |
| **Secret Leakage in Logs / `devam.md`** | Centralized O(N) `redact_secrets()` masks recognized credentials (including cookies, `ya29.`/`1//` tokens, and hyphenated headers) before persistence and serialization. Oksoko opens `devam.md` read-only and redacts its content when presenting or framing it. |
| **Unintended Cross-Provider Data Sharing** | Every project has an explicit provider allowlist, case-insensitive sensitive-file exclusion patterns (`.env*`, `*.pem`, `*.p12`, `*.pfx`, `*.jks`, `.npmrc`, `.pypirc`, `.netrc`, `id_rsa`, `id_ed25519`, `credentials.json`), and O(N) PEM private-key content scanning (covering raw, JSON-escaped, inline, and unclosed private-key blocks while preserving header-only documentation and non-secret `*.key` files). |
| **Dirty Git Working Tree Loss** | Oksoko never runs `git reset --hard`, `git checkout --`, or silent `git stash`. Managed Git commands disable hooks (`core.hooksPath=/dev/null`), `fsmonitor`, and recursive submodules, refuse active external checkout filters (`filter.<name>.smudge` / `process`) before creating isolated `git worktree` directories, and record explicit baselines. |
| **Silent Paid Billing** | Paid API fallback is unsupported in v0.1 (deferred to v0.2); provider API keys are stripped from child environments and official CLI account sessions are used. Verified read-only Oksoko MCP entries are accepted for their bound project and state while foreign, writable, tampered, or cross-project provider settings fail closed. |
| **Untrusted / Faulty Third-Party Adapters** | No auto-downloads from the internet. Untrusted adapters require explicit opt-in (`opt_in_approved=True`), versioned contract validation, declared permissions, and process isolation for untrusted code (loading Python plugins in-process is not a security boundary). Adapter exceptions are fault-isolated so Core never crashes. |
| **Network Exposure** | No TCP/HTTP server is started in v0.1. MCP uses local `stdio` only, defaults to `--read-only` (creating no state directories on read-only startup), isolates child subprocess `stdin`, enforces 64-bit integer bounds, and requires explicit `--allow-write` flags for mutations (remote/phone usage is handled via Codex Remote Control over local native MCP). |
| **Chat vs. Action Permission Escalation** | `CHAT` mode strictly enforces `chat_only` scope (forbidding `workspace_write` and worker delegation). Future `AUTO` and `AUTOPILOT` modes may never silently escalate permissions beyond user-approved workspace/tool policies. |
| **Future Telegram Bot Interface (v0.2)** | Planned design uses outbound long polling (no public webhook port), strict Telegram user-ID allowlist, secure token storage outside repos, replay/callback verification, explicit approvals for external actions, no direct shell execution, and clear user notice that Telegram chats are not end-to-end encrypted. |
| **Future Native Web UI & Artifact Uploads (v0.2+)** | Bound to `localhost` by default (Local Mode). Remote Mode requires explicit authentication, CSRF/XSS protection, and rate limiting. File uploads (PDF/Office/image/audio/video) enforce workspace path isolation, strict size caps, and bounded execution/resource limits when optional external tools (FFmpeg, Whisper, ImageMagick) run. |

## Data Storage & Retention

- Config: `${XDG_CONFIG_HOME:-~/.config}/oksoko/config.json` (mode `0600`)
- State DB: `${XDG_DATA_HOME:-~/.local/share}/oksoko/state.db` (mode `0600`)
- Bounded Logs & Locks: `${XDG_STATE_HOME:-~/.local/state}/oksoko/logs/` and `locks/` (mode `0700`; never recreated by `mcp-serve --read-only`; managed runs record structured exit/byte diagnostics while omitting raw stdout/stderr; automated log rotation is planned for v0.2)
- Human project notes remain in the read-only `<project>/devam.md` file. Redacted managed checkpoints live in SQLite.
