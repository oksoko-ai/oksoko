# Quota Routing, Quota Reserve & Automatic Failover

Claude Code, OpenAI Codex, and allowlisted Antigravity profiles can
participate in managed failover. Eligibility requires project authorization,
billing evidence, capacity, a valid lease, and safe replay. Antigravity also
requires its usage and credit checks and an isolated Git worktree.

## Quota history

Run these commands from a registered project. Replace each ID with the one printed by Oksoko. The workflow command uses a local job ID.

```bash
oksoko quota history
oksoko --json quota history TASK_ID
oksoko --json quota history COUNCIL_ID
oksoko --json work status JOB_ID --quota-history
```

The first command shows the latest 100 project attempts. Each adapter invocation has a separate local SQLite record, including retries, council stages and tournament evaluations. Native probes use account limit metadata, passive status-line telemetry or usage information. An unsupported adapter has no percentage readings. History queries do not launch an agent. A measurement failure does not authorize a blocked call. A hard stop can leave an open record with a missing end observation.

Inspect `attempts` for task, parent, profile, provider, pool, UTC times, source, freshness limits and reset boundaries. `pools` compares the outer observations across related attempts without adding overlapping deltas. The 5-hour, 7-day and 30-day windows remain separate. A drop from 90% to 85% means `delta_pp=-5` and `decrease_pp=5`. Concurrent use can contribute. No cost or savings estimate is implied. Missing, stale, ambiguous or reset readings and account or pool changes can suppress a comparison. Consult `signals`. History starts when the version collecting these observations is used.

## 1. Honest Quota Normalization

Providers use different usage models (`QuotaModelType`: `subscription`, `short_window`, `weekly_monthly`, `model_based`, `shared_pool`, `api_budget`, `token_based`, `local_capacity`, `unknown`). Oksoko normalizes observed windows into `QuotaSnapshot` records containing:
- `provider`, `account_scope`, `model_scope`, `quota_pool`, `quota_model`
- `windows`: list of `{name, remaining_pct, used, limit, unit, reset_at}`
- `observed_at`, `ttl_seconds`, `source`, `confidence`
- `availability`: `available | limited | exhausted | unknown | auth_required | offline`
- `retry_after_seconds`, `error_message`

**Strict Rules:**
- **Shared Quota Pool Deduplication:** Multiple profiles using the same `quota_pool` (e.g., two models accessed through the same subscription) are never double-counted as independent capacity. When one profile exhausts a shared pool, sibling profiles on the same pool are marked exhausted and excluded from failover.
- Oksoko never equates 1% of Provider A to 1% of Provider B in absolute tokens; comparisons are normalized availability estimates and explicitly labeled as such in routing rationale.
- An `unknown` or `stale` quota is **never** treated as unlimited (`100%`) or exhausted (`0%`).
- When multiple active windows exist (e.g., 5-hour window at 80% remaining and 7-day window at 12% remaining), the **bottleneck** (`min(remaining_pct)`) governs usable capacity.
- **Capability & Enablement Filtering:** Disabled adapters and adapters missing required capabilities (e.g., `director_capable` for directors, `file_editing` for `workspace_write`) are excluded automatically.

## 2. `SMART_ROUTING`, `MAX_QUOTA` & Quota Reserve

Clean factory default for new installations and new projects is `SMART_ROUTING` (existing installations and projects keep their explicit policy). Use `oksoko config --global-routing-policy POLICY` to set the default for new projects, `oksoko config --routing-policy POLICY` for the current project, and `oksoko config --show` to inspect both `global_routing_policy` and `project_routing_policy`.

Under `SMART_ROUTING`, direct CLI and TEAM runs use the same verified-history rule as `AUTO` for compatible models and efforts per role, while explicit flags and saved project preferences take precedence. When fewer than 3 comparable verified outcomes exist in the last 60 days, routing falls back to quota ranking and supported difficulty-based effort. Planned and reported selections remain distinct.

Under `MAX_QUOTA` (or as the quota fallback):
1. Filter agents to those that are:
   - authorized in the project's provider allowlist,
   - installed and not `auth_required` / `offline` / `exhausted`,
   - capable of the task's permission scope.
2. Apply **Quota Reserve** (`reserve_pct` per agent, default `0%`):
   - For `normal` / `low` priority tasks: `usable_pct = max(0.0, bottleneck_remaining_pct - reserve_pct)`. If `usable_pct <= 0`, the agent's remaining budget is held in reserve and excluded from non-critical tasks.
   - For `critical` priority tasks: the reserved buffer is unlocked (`usable_pct = bottleneck_remaining_pct`).
3. Prefer agents with **fresh, known** quota and highest `usable_pct`. Deterministic tie-breaks:
   1. Higher `usable_pct`
   2. Earlier `reset_at` (use expiring capacity before fresher windows)
   3. Lower active task load
   4. Configured provider priority order
4. **Unknown / Stale Fallback:** If no agent has fresh known quota, Oksoko selects among eligible `unknown`/`stale` agents using deterministic priority + lowest load, explicitly recording `confidence=unknown_fallback` in the routing rationale.

## 3. Proactive Handover

When an active director has fresh, reliable quota telemetry, Oksoko evaluates configurable thresholds (defaults):
- **Warn (`20%` usable remaining):** Emit warning event.
- **Advisory warning (`10%` usable remaining):** Emit `quota.proactive_soft_stop`. A separate [hard quota threshold](USAGE.md#8-state-review-billing-and-prompt-recovery) can block admission.
- **Handover preparation (`5%` usable remaining):** Write a durable checkpoint and trigger proactive handover to the highest-capacity eligible peer before hard exhaustion.

When telemetry is `unknown`, Oksoko relies on regular checkpoints and reactive error classification.

## 4. Safe Automatic Failover Protocol

1. **Classify Error:** Distinguish `quota_exhausted` (rate limit / plan cap) from `auth_required`, `network_error`, and `tool_error`. Never trigger quota failover on an auth misconfiguration unless policy allows.
2. **Halt New Dispatch:** Block further subtask spawns under the failing session.
3. **Terminate & Verify Stop:** Gracefully stop the active process group (`SIGTERM` → grace period → `SIGKILL`) and confirm exit before allowing any new writer.
4. **Atomic Lease Transfer:** Increment the project's monotonic `fencing_token` in SQLite and transfer write lease ownership. Stale directors attempting writes or delegation are rejected.
5. **Preserve State & Code:** Snapshot Git `HEAD`, branch, and dirty file list (never mutating user edits) and persist a fenced SQLite checkpoint (`devam.md` is opened read-only and never mutated by Oksoko).
6. **Idempotent Handover Bundle:** Deliver original goal, completed/pending steps, git snapshot, and checkpoint to the new director. If a prior attempt may have had ambiguous external side effects, mark `needs_review` instead of blind retry.
7. **Persistent Queue (`paused_quota`):** If all eligible agents are exhausted or blocked by reserve, queue the task durably with `next_retry_at` derived from `reset_at` / `retry_after`. Resume automatically only if `auto_resume` is enabled on the project (or via `oksoko resume`).
8. **Paid API Fallback Disabled:** Managed execution requires `allow_paid_api_fallback: false` and strips provider API keys from child CLI environments.
9. **Explicit Manual Quota Recovery:** Runtime exhaustion records for providers without live quota telemetry are never auto-cleared merely on TTL/reset expiry. Operators explicitly confirm recovery via `oksoko quota recover <provider> --confirm`, which refuses if live telemetry still reports exhaustion and resets recovered state to honest `unknown` while preserving shared quota pools and reserves.

When a work stage or TEAM worker hits a quota limit before returning a result, automatic failover can give that stage or subtask to an eligible agent. Each alternative is tried at most once per run within the configured retry budget. Routing still enforces provider authorization, account settings, quota reserves and thresholds, and billing admission. A pause explains when another eligible agent could take over if automatic failover were enabled. Attempt history records each agent and the reason it stopped.
