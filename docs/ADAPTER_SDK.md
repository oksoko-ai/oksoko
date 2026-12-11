# Oksoko Universal Agent Adapter SDK (`v1.0` Contract)

Oksoko Core manages Claude Code, OpenAI Codex, and Antigravity under per-provider admission rules. The [local External Director](design/EXTERNAL_DIRECTOR.md) can dispatch a scoped read-only job to an approved profile. Third-party registration, capability declarations, and billing admission are separate checks.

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
- **Process isolation.** The registry rejects in-process adapters that declare `requires_process_isolation=True`. The bundled offline pilot has a compatible host proxy. Its opt-in enables only the shipped peer. Explicit registration opt-in for other adapters is subject to the existing managed billing policy.
- **Fault Isolation:** `AdapterRegistry.safe_discover()`, `safe_probe_quota()`, `safe_capabilities()`, and `OksokoEngine._safe_execute_adapter()` isolate adapter exceptions so a failing adapter cannot crash Core or block healthy adapters.

### Local external adapter registrations

```sh
oksoko adapters register my-adapter --executable /absolute/path/to/my-adapter --permission workspace_read --confirm
oksoko adapters list --json
oksoko adapters unregister my-adapter --confirm
```

Registration and removal require operator context and `--confirm`. Use a readable regular file with an absolute, symlink-free path. The contract version defaults to `1.0`. Repeat `--permission` to declare any of `subprocess`, `workspace_read`, `workspace_write`, and `network`.

Running a registered process adapter requires Linux with sealed executable snapshots through `memfd_create` and `/proc/self/fd`.

Oksoko records the descriptor and approved SHA-256 digest in global
configuration. Registration and listing read the executable as bytes.
On supported Linux hosts, add the adapter to the project's allowlist and
select it explicitly for a read-only SOLO run:

```sh
oksoko run --agent my-adapter --mode solo --scope read_only "Summarize this project"
```

Permission declarations are metadata. The process boundary validates the
protocol and pins the approved executable bytes. The executable runs with
the host user's OS permissions. A changed or inaccessible executable
reports `digest_verified: false`. To approve new bytes, remove the
registration and register the executable again.

## 5. Built-in adapters

See the [current adapter matrix](ADAPTERS.md) for supported providers,
capabilities, and admission requirements.

## 6. Independent Adapter Compliance Testing

Every adapter should be verified independently against:
1. Contract validation (`oksoko adapters validate <name>`)
2. Registration & dynamic routing without Core edits
3. Director & worker capability enforcement
4. Quota exhaustion failover + shared Quota Pool non-duplication
5. Quota Reserve enforcement (normal vs critical priority)
6. Fault isolation & disable/enable lifecycle

### Offline compatibility kit

`oksoko.adapter_kit` ships with Oksoko. It provides standard-library `unittest` checks that run your adapter fixture through the real `AdapterRegistry`. The checks confirm that:

- an adapter with explicit opt-in registers as untrusted and stays enabled;
- the registry refuses the adapter without opt-in, and refuses an incompatible contract major version, before any discovery or execution method runs;
- the declared contract versions and capability values are valid;
- discovery passes `validate_adapter()`;
- a neighbouring fixture whose discovery always fails does not disable or hide your adapter.

Use static fixtures for `discover()` and `capabilities()`. Their code runs inside the test process. The kit invokes registration and discovery methods and leaves command construction and execution to separate tests.

Run the bundled fake adapter example from an installed Oksoko or a source checkout (`PYTHONPATH=src`):

```sh
python3 -m unittest -v oksoko.adapter_kit.example
```

For your own adapter, add a test module to your project:

```python
import unittest
from oksoko.adapter_kit import AdapterContractChecks
from my_adapter import MyAdapter

class MyAdapterContract(AdapterContractChecks, unittest.TestCase):
    def make_adapter(self):
        return MyAdapter()  # a fresh, offline instance on every call
```

Then run `python3 -m unittest discover -s tests -v` in your project. To use the example as a template, print its location with `python3 -c "import oksoko.adapter_kit.example as m; print(m.__file__)"` and copy the file.

Discovery output includes `billing_mode`, `billing_evidence` and `billing_provenance`. Known paid evidence always blocks dispatch. The host treats a subscription claim from external adapter code as unverified. Registration trust and billing approval are separate checks.

## 7. Offline process pilot

The process wire has its own version. For each run the host starts a fresh peer and sends one UTF-8 JSON object on stdin, ending at EOF. The peer closes stdout after writing one UTF-8 JSON reply and exits with status zero. Stderr must be empty.

| Direction | Exact schema |
| --- | --- |
| Host to peer | `{"version":1,"prompt":"the managed prompt"}` |
| Peer to host | `{"version":1,"output":"the result text"}` |

Each frame is at most 65,536 bytes, including JSON escapes and any surrounding JSON whitespace. The version is the integer `1`. The payload must be a Unicode string. The decoder rejects invalid UTF-8, lone surrogates, duplicate, missing or unknown keys, and extra documents. Output also rejects ASCII and C1 control characters except tab and line feed. An invalid or incomplete reply, nonempty stderr, or unsuccessful exit fails the attempt without returning the peer's text to the operator. The host validates the complete frame before applying the configured display limit.

The shipped command is fixed in host code and uses an absolute Python and peer path, isolated Python startup, an empty inherited environment, and a neutral working directory. The host passes the managed prompt by stdin. Task fields and peer replies cannot set argv, environment, permissions, billing, or routing metadata. The pilot handles chat and read-only requests with a fixed result and has no provider, filesystem, tool, or session operations. ProcessRunner enforces the task timeout and cancellation for the peer and members of its process group. Process separation provides a protocol boundary. The peer still runs with the host user's operating-system privileges.

To try the pilot from a source checkout with disposable state and a separate chat workspace:

```sh
export PYTHONPATH="$PWD/src"
export OKSOKO_HOME="$(mktemp -d)"
pilot_project="$(mktemp -d)"
mkdir -m 700 "$OKSOKO_HOME/config"
printf '%s\n' '{"enable_offline_process_adapter":true,"max_retries":0}' > "$OKSOKO_HOME/config/config.json"
python3 -B -m oksoko --project "$pilot_project" init \
  --workspace-type general_chat --allow offline-process --auto-failover off
python3 -B -m oksoko --project "$pilot_project" run \
  --agent offline-process --mode chat --timeout 5 "Check the offline adapter"
```

A successful run prints the task ID and `Offline process adapter pilot completed.` To stop an active run from another terminal using the same state and project, use `python3 -B -m oksoko --project "$pilot_project" cancel <task-id>`. The pilot normally returns immediately. Only the test peers introduce delays. To use an existing configuration, add `"enable_offline_process_adapter": true` to the global config and include `offline-process` in the project allowlist. Select the pilot explicitly for a run. Automatic routing, failover selection, and auto-resume skip it.

## SDK 1.0 compliance report

Call `oksoko.sdk_compliance.verify_adapter_compliance(adapter)` on a fresh
offline fixture. Inspect `report.ok` or serialize `report.to_dict()` for CI.
The verifier checks the exact contract version, manifest permissions and capability
declarations, exercises managed billing denial for unknown and paid evidence
without an acknowledgement, and injects a discovery fault containing a synthetic
credential to check host isolation and redaction. External in-process fixtures
also run the adapter contract kit and must supply deterministic offline discovery.
The checks never dispatch tasks. Exercise provider-specific billing probes and
transport behavior separately with offline fixtures.
