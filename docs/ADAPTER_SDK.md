# Oksoko Universal Agent Adapter SDK (`v1.0` Contract)

Oksoko Core is provider-independent and agent-agnostic. Claude Code and OpenAI Codex are the two managed v0.1 providers. The built-in Antigravity adapter is discovery-only and outside managed admission. Third-party trust and capability declarations remain separate from billing evidence. A provider-independent external Director is future research.

## 1. Core Domain Separation

Oksoko models six independent concepts rather than conflating an app with a provider or quota:

| Concept | Meaning | Example |
|---|---|---|
| **Agent** | CLI or agent runtime executing work | `opencode`, `claude`, `codex`, `agy`, `kimi`, `aider` |
| **Provider** | Organization or service supplying the model | `anthropic`, `openai`, `google`, `deepseek`, `moonshot`, `ollama` |
| **Model** | Specific model identifier | `deepseek-r1`, `kimi-k2`, `qwen3-coder` |
| **Authentication Profile** | Account or credential slot | `personal`, `work`, `default` |
| **Quota Pool** | Shared subscription or billing pool | `opencode:sub-1`, `anthropic:default` |
| **Capabilities** | Declared behavioral contract | `director_capable`, `file_editing`, `streaming`, `acp_support`, etc. |

**Shared Quota Pool Rule:** Multiple profiles (e.g., `opencode-deepseek` and `opencode-kimi`) sharing one `quota_pool` are deduplicated in quota reporting and share exhaustion state. Exhausting one profile never misleads failover into treating its sibling on the same pool as an independent free quota source.

## 2. Versioned Adapter Contract (`contract_version = "1.0"`)

Implement `AgentAdapter` (`oksoko.adapters.base.AgentAdapter`, alias of `BaseAdapter`):

- `contract_version = "1.0"` (major version checked by `AdapterRegistry`)
- `adapter_version`: SemVer string of the adapter
- `default_profile() -> AgentProfile`
- `manifest() -> AdapterManifest` (declares `source`, `trusted`, `declared_permissions`, `requires_process_isolation`)
- `capabilities() -> AdapterCapabilities`
- `discover() -> AdapterDiscovery` (installed, version, official auth state — never print tokens)
- `health_check() -> dict`
- `probe_quota() -> QuotaSnapshot` (must report `Availability.UNKNOWN` honestly if no official quota API exists)
- `build_command(request: RunRequest) -> list[str]` (`shell=False` argument array only)
- `parse_output(proc: ProcessResult) -> RunResult` (normalizes output + `ErrorKind`)
- `execute(request, runner, on_start=..., cancel_event=..., on_output_chunk=...) -> RunResult`

## 3. Capability Discovery Matrix

Every adapter explicitly declares `supported`, `partial`, or `unsupported` for:

- `headless_exec`, `interactive_exec`, `streaming`, `structured_json`
- `readonly_sandbox`, `workspace_isolation`, `session_resume`
- `quota_telemetry`, `reset_time_reporting`
- `mcp_client`, `acp_support`, `lifecycle_hooks`
- `file_editing`, `tool_execution`
- `director_capable`, `worker_capable`

Core enforces capabilities automatically:
- An adapter with `director_capable=unsupported` cannot be assigned `DIRECTOR` leadership or take over on failover.
- A text-only model (`file_editing=unsupported`) cannot receive `workspace_write` tasks.
- Unsupported capabilities never crash Core.

## 4. Security, Fault Isolation & Dependency Policy

- **Zero-Dep Core, Optional Adapter Deps:** Oksoko Core stays zero external runtime dependencies (Python 3.11+ stdlib). Optional third-party adapters, MCP/ACP bridges, Hermes integrations, or dashboards may maintain isolated optional dependencies that are never installed or loaded unless opted in.
- **No Auto-Downloads:** Oksoko never downloads third-party adapters automatically from the internet.
- **Explicit Opt-In:** External adapters require approval from the embedding caller through `register(..., opt_in_approved=True)`. The registry assigns built-in trust by exact shipped class identity. Third-party subclasses and manifests that claim built-in origin still require approval.
- **Process isolation.** v0.1 rejects adapters with `requires_process_isolation=True`. The declaration is intended for a later out-of-process host. Explicit registration opt-in allows external code to load. Managed execution also requires independently verified billing policy. Missing external billing evidence leaves the adapter ineligible.
- **Fault Isolation:** `AdapterRegistry.safe_discover()`, `safe_probe_quota()`, `safe_capabilities()`, and `OksokoEngine._safe_execute_adapter()` isolate adapter exceptions so a failing adapter cannot crash Core or block healthy adapters.

## 5. Planned Future Adapters (Post-v0.1)

The SDK is prepared for future community or official adapters including: Kimi Code CLI, DeepSeek (via compatible coding CLI), OpenCode, Qwen Code, Gemini CLI, Aider, Hermes Agent (optional), Ollama local agents, OpenAI-compatible API agents, ACP agents, MCP-exposed agents, and custom user agents.

## 6. Independent Adapter Compliance Testing

Every adapter should be verified independently against:
1. Contract validation (`oksoko adapters validate <name>`)
2. Registration & dynamic routing without Core edits
3. Director & worker capability enforcement
4. Quota exhaustion failover + shared Quota Pool non-duplication
5. Quota Reserve enforcement (normal vs critical priority)
6. Fault isolation & disable/enable lifecycle

Discovery output includes `billing_mode`, `billing_evidence` and `billing_provenance`. Known paid evidence always blocks dispatch. The host treats a subscription claim from external adapter code as unverified. Registration trust and billing approval are separate checks.
