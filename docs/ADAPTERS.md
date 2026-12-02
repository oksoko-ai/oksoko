# Oksoko Built-in Adapters & Capability Matrix

Oksoko interacts with every AI agent through the versioned Universal `AgentAdapter` SDK (`contract_version = "1.0"`). For authoring new or third-party adapters, see [ADAPTER_SDK.md](ADAPTER_SDK.md).

## Built-in v0.2 Adapter Scope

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
