# Oksoko Built-in Adapters & Capability Matrix

Oksoko interacts with every AI agent through the versioned Universal `AgentAdapter` SDK (`contract_version = "1.0"`). For authoring new or third-party adapters, see [ADAPTER_SDK.md](ADAPTER_SDK.md).

## Built-in Managed Adapter Scope

Claude Code, OpenAI Codex, and Antigravity support managed execution subject to admission policy. FakeAdapter is the offline test adapter.

`oksoko auth signin start` points to the paired Panel. For supported accounts, open **Agents & Quotas**, select the account, and choose **One-click Sign In ↗**.

| Capability | Claude Code (`claude`) | OpenAI Codex (`codex`) | Antigravity (`agy`) | Fake (`fake`) |
|---|---|---|---|---|
| `headless_exec` | `supported` (`-p`) | `supported` (`exec`) | `supported` (`-p=`) | `supported` |
| `interactive_exec` | `supported` | `supported` | `unsupported` | `unsupported` |
| `streaming` | `supported` | `supported` | `unsupported` | `supported` |
| `structured_json` | `supported` (`--output-format json`) | `supported` (`--json`) | `supported` (`--output-format json`) | `supported` |
| `session_resume` | `supported` (`--resume`) | `supported` (`exec resume`) | `unsupported` | `supported` |
| `readonly_sandbox` | `partial` (`--permission-mode plan`) | `supported` (`-s read-only`) | `partial` (plan mode in an isolated worktree, dispatched only with `os_readonly_sandbox`) | `supported` |
| `workspace_isolation` | `partial` | `supported` | `supported` | `supported` |
| `mcp_client` | `supported` | `supported` | `partial` (read-only MCP preview) | `unsupported` |
| `acp_support` | `unsupported` | `unsupported` | `unsupported` | `unsupported` |
| `lifecycle_hooks` | `supported` | `unsupported` | `unsupported` | `unsupported` |
| `quota_telemetry` | `partial` (opt-in status line) | `partial` (`codex app-server`) | `supported` (`/usage`) | `supported` (sim) |
| `reset_time_reporting` | `partial` (opt-in status line) | `partial` (`codex app-server`) | `supported` | `supported` (sim) |
| `file_editing` | `supported` | `supported` | `supported` | `supported` |
| `tool_execution` | `supported` | `supported` | `unsupported` | `supported` |
| `director_capable` | `supported` | `supported` | `supported` (managed runs) | `supported` |
| `worker_capable` | `supported` | `supported` | `supported` | `supported` |
| Billing admission | `claude auth status` (first-party subscription or account-scoped ack; Console/Bedrock/Vertex/Foundry blocked) | `codex login status` (ChatGPT subscription; API key/Console blocked) | Fail-closed headless usage and credit checks plus profile-scoped acknowledgement when required | offline test fixture |

The matrix describes managed adapter flags. In the Linux External Director
pilot, the native Antigravity client used ACP to submit and cancel read-only
jobs through Oksoko's MCP server. Discovery from Antigravity's interactive
workspace MCP configuration remains unverified. [Pilot evidence](design/EXTERNAL_DIRECTOR.md#antigravity-client-check)

Managed Antigravity requires an allowlisted profile, an isolated Git worktree,
and fail-closed usage and credit checks. Resume starts a new provider turn
from the Oksoko checkpoint. [Provider usage](USAGE.md#antigravity)

Unsupported capabilities never crash Core; they are enforced during routing and reported via `oksoko agents capabilities <name>` and `oksoko adapters validate`.

Codex uses a nonempty structured terminal error as the primary failure diagnosis. Explicit policy refusal codes on stderr can still stop failover. For a structured failure with an empty reason, stderr supplies the quota, authentication, or network diagnosis.

Claude Code uses `--output-format json` by default. A council review with declared `Source files:` uses `--output-format stream-json --verbose` to collect read receipts, and records no quota observation from that stream unless the stream pilot is enabled. Setting `OKSOKO_CLAUDE_STREAM_JSON_PILOT=1` opts managed runs into `--output-format stream-json --verbose`; a bounded observer extracts the terminal result and records passive `rate_limit_event` observations into the same private status-line snapshot for the matching profile. It does not read OAuth or Keychain data, call usage endpoints, or invent consumption for reset-only events. Mid-turn quota warnings are advisory; a hard threshold crossing is recorded with `stopped: false` and does not terminate the active provider turn.

### Installed CLI packages

For Codex, Claude Code and Antigravity, Oksoko looks at the files around the CLI executable and stops the launch if one of them changes before the process starts, or if the launcher would now choose another package. For every provider CLI, `oksoko agents inspect NAME --json` describes the installation under `installation`:

| Field | Meaning |
| --- | --- |
| `layout` | `single_file`, `npm_package`, `codex_package`, `codex_npm_package` or `unrecognized_package`. An unrecognized package can still run. If its manifest is damaged or lost or names another entry point, it needs the helpers of the known layout. An intact manifest of another layout adds no requirement. |
| `evidence` | `none`: no verified run since this profile was registered. `current`: this installation completed one. `updated`: the version changed since then. `changed_same_version`: a file changed under the same version. `version_unknown`: a file changed and a version could not be read. Each installation has its own record. One without a record is compared with the one that was recorded last. If the architecture of Node is unknown, for example behind a version manager, and one of several installed Codex platform packages cannot run, Codex starts but leaves no evidence. The same applies if the manifest of the Codex or npm package is not valid, if a Codex package has a layout version that Oksoko does not know, or if a platform package that this Node does not need, or a `node_modules` directory above the launcher, cannot be read. |
| `proven` | `managed_run`, and `source_read_receipt` after a run whose receipts matched every declared source. Empty unless `evidence` is `current`. |
| `verified_version`, `verified_at` | Version and time of the record that `evidence` refers to. |

The evidence is information, not a gate. An updated CLI can run at once, and its next verified run renews the evidence. A missing required helper of Codex is different: it stops the launch and names the file. Reinstall or update that CLI to restore it.

## OpenCode CLI adapter

Oksoko registers the stock `opencode` adapter when it finds the CLI on PATH or in its installation directories, including `~/.opencode/bin`, and invokes the discovered binary directly even when its directory is not on PATH. To keep a different version in your shell, set `"opencode_binary": "/absolute/path/to/opencode"` in the global `config.json` under the configuration directory shown by `oksoko paths`. Use a trusted executable outside the project. A missing or non-executable selection prevents launch without falling back to PATH. Remove the field or set it to `null` to restore discovery. Check the selection with `oksoko --json agents inspect opencode`.

On Apple silicon, point `opencode_binary` at the native ARM64 executable for OpenCode 2.4.6 or 2.5.1. Oksoko runs the capability probes, free catalog and private worker inside the macOS Seatbelt sandbox using `/usr/bin/sandbox-exec`. The catalog and worker have separate temporary homes. The worker can read its workspace and can write project files only in an isolated write worktree. The profile blocks project OpenCode settings, plugins and Git metadata. Scripts, Intel builds and other unverified 2.x versions without `--pure` are unsupported. For those setups, select a separate release whose `run --help` lists `--pure` (verified with 1.19.6).

The stock adapter runs `opencode models` in an empty temporary directory and accepts only model IDs from the `opencode` provider that end in `-free`. A blocked API-key environment, failed probe, or missing free model prevents execution. Each execution attempt probes the catalog once, for up to 30 seconds within the attempt timeout. The launch gate verifies the executable, configuration and billing evidence against that attempt's discovery. If the evidence changes, Oksoko refuses launch and a new attempt must discover the catalog again.

Because the stock catalog is zero-overage, projects that allow `opencode` can route to it automatically as Director, Worker, or council member alongside the managed providers. The Panel **Agents** card discovers the live free list, shows whether the saved pin is still available, and lets the operator pin one listed free model or reset to automatic selection (`opencode_model` in the global configuration). Automatic selection ranks the live free models by verified success history for the task category and role (`opencode-model-history.json` in the private state directory, at most 512 advisory entries). Models with successes rank first by pass rate and success count, followed by untried models and then models with only failures; remaining ties follow model ID order. A pin must be a currently listed free model when saved. If it disappears later, automatic selection uses another verified free model while the saved pin stays in the configuration.

When automatic selection is active, one early structured model-unavailable, quota, authentication, or paid-access error before any tool use or assistant text may trigger a bounded retry with another verified free model. Oksoko never falls back to a paid model, does not retry an explicitly requested model, and does not retry after work started. Model attempts are recorded in the history by role and task category.

Chat-only and read-only runs use `--agent plan`. Workspace writes run inside an Oksoko-managed isolated worktree. The verified 2.x paths use `--standalone` inside the OS sandbox. The legacy path uses `--pure`. Both modes consume the JSON event stream, require a terminal successful assistant step, and return all text parts from the final assistant message while redacting secrets. This preserves standalone whitespace parts such as paragraph breaks. A successful final message must contain non-whitespace text. A stream without its terminal event is rejected as incomplete. A trusted embedding can still provide session-specific billing evidence through `access_probe`; such embeddings remain explicit-dispatch only, and writes require a listed free model when using this hook. Models without the `-free` suffix remain refused unless the existing verified-subscription billing path applies.

If a quota error follows a completed assistant result, OpenCode reports that a result was produced and withholds the failed attempt's response text and session ID.

## Grok Build pilot

Oksoko registers `grok` when it finds the executable. The stock probe checks
the version and local sign-in evidence for a single account. If it can bind the
account, confirm subscription use and disabled overage in **Agents** or with
`oksoko agents billing-ack grok --confirm`. The local probe cannot establish
billing by itself. Oksoko refuses managed runs when it cannot bind the account,
finds paid access, or sees API-key settings. Select Grok explicitly.

Read-only runs request Grok's read-only sandbox and limit tools to reading,
searching, and listing files. Oksoko refuses `chat_only` runs for Grok: the
CLI loads the operator's global rules into every session, and Oksoko has no
verified way to turn that off while keeping the sign-in. Choose another agent
for chat. [Grok Build sandbox guide](https://github.com/xai-org/grok-build/blob/main/crates/codegen/xai-grok-pager/docs/user-guide/18-sandbox.md)

## Gemini CLI and Qwen Code

Oksoko registers `gemini` and `qwen` when it finds their binaries on PATH or in platform installation directories. Select either adapter explicitly. Stock discovery checks the supported native OAuth sign-in mode, renewable session metadata, and billing safeguards. An expired access token with a refresh token can be renewed by the native CLI. Workspace auth overrides and API-key or cloud credential environments block managed execution. A trusted embedding can pass an `access_probe(binary, working_dir, env)` to either adapter. The probe must verify the effective native account, including any workspace configuration that affects authentication, and return `AccountCLIAccess` with `authenticated=True`, `billing_mode="free"` or `"subscription"`, and `overage_enabled=False`. A probe should run native diagnostics from a neutral directory and apply a timeout. Oksoko rechecks evidence before launch. API-key environments, paid fallback, and unverified access block execution. Quota remains unknown.

Chat-only and read-only requests use each CLI's plan mode. Workspace writes require an Oksoko-managed isolated worktree and use Gemini's `auto_edit` or Qwen's `auto-edit` approval mode. These are CLI-level tool controls. Both adapters parse bounded JSON output and redact secrets before display. [Gemini CLI headless mode](https://geminicli.com/docs/cli/headless/) · [Gemini CLI approval modes](https://geminicli.com/docs/cli/cli-reference/) · [Qwen Code headless mode](https://qwenlm.github.io/qwen-code-docs/en/users/features/headless/) · [Qwen Code approval modes](https://qwenlm.github.io/qwen-code-docs/en/users/features/approval-mode/)

## OpenRouter

Oksoko registers `openrouter` when `OPENROUTER_API_KEY` is available. Select it explicitly for text-only chat or read-only worker requests. Each free request pins one model ending in `:free`, sets zero pricing limits, and disables fallback. The adapter sends requests directly to `https://openrouter.ai/api/v1` using verified TLS and bounded I/O. It holds the adapter after a model mismatch or unexpected paid usage, and quota remains unknown. An embedding can inject `transport(request, timeout=..., authorize_launch=...)`, which returns a response context manager, or `access_probe(model)`, which returns `OpenRouterAccess`. A free access probe must attest authentication, free billing, and disabled overage. [Free models](https://openrouter.ai/collections/free-models/) · [Provider routing](https://openrouter.ai/docs/guides/routing/provider-selection) · [Completion responses](https://learn.openrouter.ai/courses/first-request/read-the-response)

Direct SDK callers can construct `OpenRouterAdapter(allow_paid_api=True, budget_cap_usd=...)` and explicitly select a metered model. Before each paid completion, the adapter checks that the same API key has a positive remaining balance, a non-resetting provider spending limit within the cap, and BYOK spend included in the limit. It caps input and output token rates using the reported balance and leaves headroom for tokenization and request framing. OpenRouter can finish requests already in flight when a key reaches its limit, so use a dedicated key without concurrent callers, upstream BYOK integrations, or presets that alter billing. Managed Oksoko dispatch continues to apply its zero-overage policy. [API key spending limits](https://learn.openrouter.ai/courses/first-request/create-an-api-key) · [Current key API](https://openrouter.ai/docs/api/api-reference/api-keys/get-current-key) · [BYOK billing](https://openrouter.ai/docs/guides/overview/auth/byok)

## Aider

Oksoko registers `aider` when it finds the executable. Stock discovery uses a bounded version probe in an empty directory and leaves backend access unverified. For explicit dispatch, a trusted embedding supplies the exact model to `AiderAdapter(model=..., access_probe=...)`. The probe receives `(binary, working_dir, env)` and returns `AccountCLIAccess` attesting authenticated local or free access with overage disabled. Aider pins the main, weak, and editor models and rechecks access at launch. Implicit Aider configuration and credential files block launches. Embeddings can allowlist specific credential environment variables using `credential_env_keys`. Paid backend use in direct SDK calls also requires `allow_paid_api=True` and a probe that verifies paid access. Managed dispatch still applies Oksoko's zero-overage policy. [Aider options](https://aider.chat/docs/config/options) · [Aider local models with Ollama](https://aider.chat/docs/llms/ollama.html)

Read-only and chat-only requests use `--dry-run --chat-mode ask`. Write requests use `--yes-always` within an Oksoko-managed isolated worktree. Write dispatch uses the system Bubblewrap sandbox on Linux to make the worktree the only writable host directory. Both modes disable auto-commits, shell suggestions, automated linting, and test runs. The adapter captures bounded plain-text output and redacts secrets before display. [Aider scripting](https://aider.chat/docs/scripting.html)

## Kimi Code CLI

Oksoko registers `kimi` when it finds the executable. The stock probe checks
the version and supported local sign-in files for a unique account identity.
If it can bind the account, confirm subscription use and disabled overage in
**Agents** or with `oksoko agents billing-ack kimi --confirm`. Discovery and
launch check the account separately. An unbound account or an API-key
environment blocks execution. [Kimi Code CLI](https://www.kimi.com/code/docs/en/kimi-code-cli/reference/kimi-command.html) · [Extra Usage](https://www.kimi.com/code/docs/en/kimi-code/membership.html)

To run a single read-only turn on an admitted explicit worker such as Grok
or Kimi, replace `PROFILE` with its allowed profile:

```bash
oksoko run --agent PROFILE --mode solo --scope read_only "Summarize the README"
```

All three scopes use Linux Bubblewrap because headless Kimi automatically approves tool calls. Chat-only starts in an empty temporary directory. Read-only keeps the workspace mounted read-only. Workspace writes require a separate Git worktree and make it the only writable project directory. Kimi's session files stay in temporary memory, while native account files are mounted read-only for sign-in. Refresh credentials in the paired Panel. Oksoko keeps the bounded final assistant text from the CLI's JSON stream. [Kimi Code data locations](https://www.kimi.com/code/docs/en/kimi-code-cli/configuration/data-locations.html)

## DeepSeek and Gemini API

Oksoko lists `deepseek` when `DEEPSEEK_API_KEY` is available and `gemini-api` when `GEMINI_API_KEY` is available. The adapters support explicitly selected text-only chat and read-only requests. DeepSeek uses `https://api.deepseek.com/chat/completions`. Gemini uses `generateContent` at `https://generativelanguage.googleapis.com` and sends the key in a request header. Both use verified TLS, direct connections, bounded I/O, and a pinned model. Workspace write requests and paid fallback are blocked. [DeepSeek Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion/) · [Gemini generateContent](https://ai.google.dev/api/generate-content)

A trusted embedding supplies `access_probe(model, api_key)` for the exact credential, model, and text endpoint. Gemini free-tier dispatch requires `GeminiAPIAccess(authenticated=True, billing_mode="free", overage_enabled=False)`. A Gemini key alone leaves the project tier unverified. DeepSeek always requires paid opt-in. Direct SDK callers can opt in to either paid API with `allow_paid_api=True` and a positive `budget_cap_usd`. The probe must return `DeepSeekAccess` or `GeminiAPIAccess` with `authenticated=True`, `billing_mode="paid_api"`, `overage_enabled=False`, an enforced `budget_cap_usd` no greater than the configured cap, and positive `remaining_budget_usd` within that cap. The cap must cover in-flight spending and prevent charges beyond the limit. Estimates, alerts, and balance checks alone leave execution blocked. Oksoko verifies access again before sending the request. Managed dispatch continues to apply its zero-overage policy. [Gemini API billing](https://ai.google.dev/gemini-api/docs/billing)

Embeddings may inject `transport(request, timeout=..., authorize_launch=...)` for offline testing. The transport returns a response context manager and must invoke `authorize_launch(send)` before sending. Both adapters report unknown quota.

## Extended provider catalog

`AdapterRegistry.extended_provider_catalog()` inventories Kimi Code, DeepSeek, Qwen Code, Gemini CLI, Aider, OpenCode, OpenRouter, and Gemini API free tier. Each descriptor links to official setup or billing documentation and lists documented access paths as `local`, `free`, `subscription`, or `paid_api`. The tier describes the path under its stated conditions. For example, the same OpenRouter key can reach both free and paid models, and Gemini API free use depends on the project's billing tier. [OpenRouter free models](https://openrouter.ai/collections/free-models/) · [Gemini API billing](https://ai.google.dev/gemini-api/docs/billing)

Discovery checks executable metadata on absolute `PATH` entries. DeepSeek checks for the optional `dsh` harness, while OpenRouter and the Gemini API have no executable check. Discovery launches no commands, reads no credentials or provider configuration, and makes no network calls. An executable match leaves access, quota, and billing unverified. [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)

Catalog entries have a `read_only` permission ceiling and require verified zero overage with paid fallback disabled. Every entry is ineligible for execution and automatic routing through the catalog. Calling the inventory does not register adapters or profiles.

## Local model limits

Set `max_concurrent_requests` on an enabled `local-*` adapter to limit simultaneous requests to that adapter. It defaults to one and accepts the existing `max_concurrency` spelling. If both settings are supplied, their values must agree.

Set `max_model_memory_gb` to a model memory budget in GiB. With an optional `model_memory_gb` estimate, Oksoko checks that the estimate fits both the configured budget and detected host RAM. Without an estimate, it checks the full budget against detected RAM. If RAM telemetry is unavailable, Oksoko still enforces the configured estimate versus budget and the concurrency limit. The RAM preflight uses host memory and does not measure model allocations or GPU memory.

For Ollama, configure a loopback OpenAI-compatible endpoint such as `http://127.0.0.1:11434/v1` backed by a local-only server. Oksoko rejects explicit cloud model tags. Enable Ollama's local-only mode to enforce that aliases and server-side configuration also stay local. [Ollama local-only mode](https://github.com/ollama/ollama/blob/main/docs/faq.mdx)
