# Oksoko Built-in Adapters & Capability Matrix

Oksoko interacts with every AI agent through the versioned Universal `AgentAdapter` SDK (`contract_version = "1.0"`). For authoring new or third-party adapters, see [ADAPTER_SDK.md](ADAPTER_SDK.md).

## Built-in Managed Adapter Scope

Claude Code, OpenAI Codex, and Antigravity support managed execution subject to admission policy. FakeAdapter is the offline test adapter.

| Capability | Claude Code (`claude`) | OpenAI Codex (`codex`) | Antigravity (`agy`) | Fake (`fake`) |
|---|---|---|---|---|
| `headless_exec` | `supported` (`-p`) | `supported` (`exec`) | `supported` (`-p=`) | `supported` |
| `interactive_exec` | `supported` | `supported` | `unsupported` | `unsupported` |
| `streaming` | `supported` | `supported` | `unsupported` | `supported` |
| `structured_json` | `supported` (`--output-format json`) | `supported` (`--json`) | `supported` (`--output-format json`) | `supported` |
| `session_resume` | `supported` (`--resume`) | `supported` (`exec resume`) | `unsupported` | `supported` |
| `readonly_sandbox` | `partial` (`--permission-mode plan`) | `supported` (`-s read-only`) | `supported` (plan mode in an isolated worktree) | `supported` |
| `workspace_isolation` | `partial` | `supported` | `supported` | `supported` |
| `mcp_client` | `supported` | `supported` | `partial` (read-only MCP preview; native client NOT VERIFIED) | `unsupported` |
| `acp_support` | `unsupported` | `unsupported` | `unsupported` | `unsupported` |
| `lifecycle_hooks` | `supported` | `unsupported` | `unsupported` | `unsupported` |
| `quota_telemetry` | `partial` (opt-in status line) | `partial` (`codex app-server`) | `supported` (`/usage`) | `supported` (sim) |
| `reset_time_reporting` | `partial` (opt-in status line) | `partial` (`codex app-server`) | `supported` | `supported` (sim) |
| `file_editing` | `supported` | `supported` | `supported` | `supported` |
| `tool_execution` | `supported` | `supported` | `unsupported` | `supported` |
| `director_capable` | `supported` | `supported` | `supported` (managed runs) | `supported` |
| `worker_capable` | `supported` | `supported` | `supported` | `supported` |
| Billing admission | `claude auth status` (first-party subscription or account-scoped ack; Console/Bedrock/Vertex/Foundry blocked) | `codex login status` (ChatGPT subscription; API key/Console blocked) | Fail-closed headless usage and credit checks plus profile-scoped acknowledgement when required | offline test fixture |

> Antigravity requires an allowlisted profile and an isolated Git worktree. Resume starts a new provider turn from the Oksoko checkpoint. Native MCP client behavior and effective billing still need separate verification. See [provider usage](USAGE.md#antigravity).

Unsupported capabilities never crash Core; they are enforced during routing and reported via `oksoko agents capabilities <name>` and `oksoko adapters validate`.

## OpenCode CLI adapter

`src/oksoko/adapters/opencode.py` provides a fail-closed, explicitly selected `OpenCodeAdapter` (`opencode`, Adapter SDK `1.0`). Automatic routing and API-key environments are blocked by default; execution requires an authenticated session with verified zero overage. Read-only invocations run with `--agent plan --pure`, parse multi-line JSONL streams (with error precedence over partial assistant output), and redact secrets before output truncation.

## Grok Build pilot

Oksoko lists `grok` when it finds the Grok Build binary. The stock adapter reports unverified billing and quota and denies execution. A trusted embedding can supply a `GrokAdapter(access_probe=...)` that observes the actual CLI session. Explicit read-only runs require an authenticated account, verified disabled overage, and either free or subscription evidence or an account-scoped billing confirmation. API-key environments and automatic routing are blocked. The adapter requests Grok's read-only sandbox and limits the tool list. OS-level enforcement depends on the CLI and host. [Grok Build sandbox guide](https://github.com/xai-org/grok-build/blob/main/crates/codegen/xai-grok-pager/docs/user-guide/18-sandbox.md)

## Extended provider catalog

`AdapterRegistry.extended_provider_catalog()` inventories Kimi Code, DeepSeek, Qwen Code, Gemini CLI, Aider, OpenCode, OpenRouter, and Gemini API free tier. Each descriptor links to official setup or billing documentation and lists documented access paths as `local`, `free`, `subscription`, or `paid_api`. The tier describes the path under its stated conditions. For example, the same OpenRouter key can reach both free and paid models, and Gemini API free use depends on the project's billing tier. [OpenRouter free models](https://openrouter.ai/collections/free-models/) · [Gemini API billing](https://ai.google.dev/gemini-api/docs/billing)

Discovery checks executable metadata on absolute `PATH` entries. DeepSeek checks for the optional `dsh` harness, while OpenRouter and the Gemini API have no executable check. Discovery launches no commands, reads no credentials or provider configuration, and makes no network calls. An executable match leaves access, quota, and billing unverified. [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)

Catalog entries have a `read_only` permission ceiling and require verified zero overage with paid fallback disabled. Every entry is ineligible for execution and automatic routing through the catalog. Calling the inventory does not register adapters or profiles.

## Local model limits

Set `max_concurrent_requests` on an enabled `local-*` adapter to limit simultaneous requests to that adapter. It defaults to one and accepts the existing `max_concurrency` spelling. If both settings are supplied, their values must agree.

Set `max_model_memory_gb` to a model memory budget in GiB. With an optional `model_memory_gb` estimate, Oksoko checks that the estimate fits both the configured budget and detected host RAM. Without an estimate, it checks the full budget against detected RAM. If RAM telemetry is unavailable, Oksoko still enforces the configured estimate versus budget and the concurrency limit. The RAM preflight uses host memory and does not measure model allocations or GPU memory.

For Ollama, configure a loopback OpenAI-compatible endpoint such as `http://127.0.0.1:11434/v1` backed by a local-only server. Oksoko rejects explicit cloud model tags. Enable Ollama's local-only mode to enforce that aliases and server-side configuration also stay local. [Ollama local-only mode](https://github.com/ollama/ollama/blob/main/docs/faq.mdx)
