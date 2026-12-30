"""Canonical event types, task replay risks, and redacted journal views."""

from __future__ import annotations

import json
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from oksoko.adapters.base import curated_prelaunch_diagnostic
from oksoko.models import Role, TaskRecord, parse_iso
from oksoko.runner import open_private_text
from oksoko.security import redact_data
from oksoko.store import StateStore, StoreError
from oksoko.timeline import handoff_cards


class TaskTimelineNotFoundError(StoreError):
    """The requested task is absent from the project's timeline scope."""


# The journal envelope is defined by StateStore.list_events. Payloads vary
# by type and legacy rows may omit fields added by newer emitters.
EVENT_CATALOG = {
    "adapter.disabled": "Operator disabled an adapter.",
    "adapter.enabled": "Operator enabled an adapter.",
    "adapter.fault_isolated": "An adapter raised an exception during managed execution.",
    "adapter.paid_hold": "A free-tier endpoint reported paid billing and was placed on hold.",
    "adapter.registered": "An adapter profile was registered.",
    "artifact.registered": "Operator registered a local artifact in a project.",
    "artifact.removed": "Operator removed a local artifact registration from a project.",
    "attempt.started": "An attempt was allocated, with its ID, auth profile and selected model.",
    "auth_profile.added": "Operator added a named authentication profile.",
    "auth_profile.invalid": "A configured authentication profile could not be loaded.",
    "auth_profile.removed": "Operator removed a named authentication profile.",
    "checkpoint.recovered": "Recovery published a staged completion checkpoint.",
    "checkpoint.review_required": "A staged checkpoint requires manual review.",
    "checkpoint.saved": "A checkpoint was published.",
    "council.trial_checkout": ("A council reserved a trial checkout to compare its declared sources, "
                               "or finished comparing the sources."),
    "deliverable.discarded": "Operator discarded a captured deliverable.",
    "deliverable.applied": "Operator applied a captured deliverable.",
    "external_job.canceled": "An external job receipt was canceled.",
    "external_job.claimed": "A runner claimed an external job receipt.",
    "external_job.reserved": "An external job receipt was reserved.",
    "failover.worker_subtask": "A worker subtask switched providers while retaining its director.",
    "lease.heartbeat_delayed": "The director lease heartbeat was delayed.",
    "recovery.heartbeat_loss": "A stopped attempt was evaluated for bounded heartbeat recovery.",
    "recovery.heartbeat_retry_claimed": "A fresh lease claimed the single permitted heartbeat retry.",
    "lease.heartbeat_exhausted": "The director lease heartbeat exhausted its contention deadline and stopped the adapter.",
    "lease.stale_reclaimed": "A stale director lease was reclaimed.",
    "lease.transferred": "The director lease was transferred, including any rebound task.",
    "onboarding.completed": "Operator applied an approved panel onboarding plan.",
    "opencode.model_attempt": "An OpenCode free-model attempt finished with its verified outcome.",
    "project.config_updated": "Registered project settings changed.",
    "project.directory_rebound": "Operator confirmed rebinding a project to a replaced directory identity.",
    "project.paused": "Automatic task resumption was disabled.",
    "project.forgotten": "Operator archived a project registration.",
    "project.restored": "Operator registered a previously forgotten directory again.",
    "project.registered": "A project was registered.",
    "queue.auto_resume_skipped": "The automatic queue resume was skipped.",
    "quota.acceptance_buffer_warning": "Advisory acceptance-margin warning before a write or high-effort launch.",
    "quota.manual_recovered": "Operator cleared runtime quota exhaustion after live verification.",
    "quota.mid_turn_soft_stop": "Advisory mid-turn quota signal crossed the soft-stop threshold without stopping the turn.",
    "quota.mid_turn_threshold": "Advisory mid-turn quota signal crossed the hard threshold with stopped=false.",
    "quota.mid_turn_warning": "Advisory mid-turn quota warning. Usable capacity reached the warning threshold.",
    "quota.proactive_soft_stop": "Advisory low-quota warning. Quota reserves and holds govern admission.",
    "quota.proactive_warn": "Advisory quota warning. Usable capacity reached the warning threshold.",
    "quota.updated": "A quota observation was recorded.",
    "recovery.delivery_review": "Recovery requires manual review of delivery evidence.",
    "recovery.orphan_task_skipped": "An orphan task could not be safely reconciled.",
    "recovery.prompt_resubmission_required": "A recovered task needs its prompt resubmitted.",
    "recovery.recipe_review": "A recovered task needs its execution recipe reviewed.",
    "recovery.source_protected": "Recovery skipped a protected source checkout.",
    "recovery.stale_lease_reconciled": "Recovery reconciled a stale lease and its sessions.",
    "recovery.orphan_output_recovered": "Recovery verified and redacted durable spool output from an orphaned attempt.",
    "recovery.owner_termination_diagnostic": "Recorded owner liveness and exit evidence separately from adapter receipts.",
    "recovery.stale_lease_skipped": "Recovery skipped a stale lease it could not safely reconcile.",
    "recovery.task_blocked": "A task was blocked during recovery.",
    "recovery.team_review": "A recovered team task requires manual review.",
    "recovery.team_settled": "Recovery reconciled an interrupted team task.",
    "routing.verdict": "Local owner recorded a pass or fail verdict for a completed attempt used in routing history.",
    "session.closed": "An execution session closed.",
    "session.director_started": "A director session acquired the project lease.",
    "session.worker_created": "A worker session was created under a director.",
    "task.account_switched": "A task moved between authentication profiles of one provider.",
    "task.cancel_requested": "Cancellation was requested for a task.",
    "task.created": "A task was created.",
    "task.rerun_of": "A new task was created from an earlier task and optional checkpoint.",
    "task.transitioned": "A task changed state, optionally recording a delivery digest or staged checkpoint ID.",
    "worker.reported": "A worker sent an advisory update, coalesced by attempt and kind.",
    "worktree.cleanup_completed": "An earlier version cleaned up a retained worktree.",
    "worktree.cleanup_fingerprint": "An earlier version recorded a worktree fingerprint.",
    "worktree.cleanup_pending": "An earlier version scheduled worktree cleanup.",
    "worktree.created": "An isolated worker worktree was created.",
    "team.worker_skipped": "A worker was skipped because a prerequisite did not succeed.",
}

REPLAY_RISKS = ("has_external_side_effects", "non_idempotent", "prompt_blocked", "uncertain_launch")


def replay_risks(store: StateStore, task: TaskRecord, *, prompt_blocked: bool) -> list[str]:
    """Include risks from the TEAM recipe and previously dispatched workers."""
    recipe = (task.execution_spec or {}).get("subtasks") or []
    children = store.list_child_tasks(task.task_id, project_id=task.project_id)
    tasks = [task, *children]
    flags = (
        any(item.has_external_side_effects for item in tasks)
        or any(sub["has_external_side_effects"] for sub in recipe),
        any(not item.idempotent for item in tasks) or any(not sub["idempotent"] for sub in recipe),
        prompt_blocked,
        any(store.has_uncertain_launch(item.task_id) for item in tasks),
    )
    return [risk for risk, flagged in zip(REPLAY_RISKS, flags, strict=True) if flagged]


def journal_timestamp(value: str) -> datetime:
    timestamp = parse_iso(value)
    if timestamp is None:
        raise ValueError("Expected an ISO-8601 journal timestamp")
    return timestamp


def redacted_journal_event(event: dict) -> dict:
    safe_event = redact_data(event)
    try:
        json.dumps(safe_event["payload"], allow_nan=False)
    except ValueError:
        safe_event["payload"] = {"_corrupt_payload_quarantined": True}
    return safe_event


def export_journal(
    store: StateStore, out: Path, *, project_id: str | None, task_id: str | None, since: str | None,
) -> int:
    """Export redacted journal envelopes as JSONL in event ID order."""
    cutoff = journal_timestamp(since) if since is not None else None
    count = 0
    with open_private_text(out, exclusive=True) as output, closing(store.iter_export_events(project_id, task_id)) as events:
        for event in events:
            if cutoff is not None:
                timestamp = parse_iso(event["created_at"])
                if timestamp is None or timestamp < cutoff:
                    continue
            line = json.dumps(redacted_journal_event(event), sort_keys=True, allow_nan=False)
            output.write(line + "\n")
            count += 1
    return count


def list_event_types() -> tuple[str, ...]:
    """List canonical event types in lexical order."""
    return tuple(sorted(EVENT_CATALOG))


def is_known_event_type(event_type: str) -> bool:
    """Check whether an event type is documented in the catalog."""
    return event_type in EVENT_CATALOG


def _task_events(store: StateStore, project_id: str, task_id: str) -> list[dict[str, Any]]:
    filters = {"project_id": project_id, "task_id": task_id}
    newest = store.list_events(**filters, limit=1)
    if not newest:
        return []
    last_id = newest[0]["event_id"]
    events = []
    cursor = 0
    while cursor < last_id:
        page = store.list_events(**filters, after_id=cursor, limit=500)
        if not page:
            break
        events.extend(event for event in page if event["event_id"] <= last_id)
        cursor = page[-1]["event_id"]
    return events


def _payload(event: dict[str, Any]) -> dict[str, Any]:
    payload = event["payload"]
    return payload if isinstance(payload, dict) else {}


def _attempt_details(
    attempt: dict[str, Any], start_event: dict[str, Any] | None,
    switches: list[dict[str, Any]], execution_spec: dict[str, Any],
) -> dict[str, Any]:
    metadata = _payload(start_event) if start_event else {}
    started = parse_iso(attempt["started_at"])
    finished = parse_iso(attempt["finished_at"])
    switch = next((
        _payload(event) for event in reversed(switches)
        if (event["event_id"] < start_event["event_id"] if start_event else
            _timestamp(event["created_at"]) < _timestamp(attempt["started_at"]))
    ), None)
    return {
        **_prelaunch_fields(attempt),
        **{key: attempt[key] for key in (
            "attempt_id", "task_id", "session_id", "provider", "attempt_number", "pid", "pgid",
            "status", "error_kind", "error_message", "log_path", "started_at", "finished_at",
        )},
        "auth_profile": metadata.get("auth_profile", attempt.get("auth_profile")),
        "model": metadata.get("model", attempt.get("model", execution_spec.get("model"))),
        "effort": metadata.get("effort", attempt.get("effort", execution_spec.get("effort"))),
        "account_switch": switch if switch and switch.get("to") == attempt["provider"] else None,
        "duration_seconds": max(0.0, (finished - started).total_seconds()) if started and finished else None,
    }


def _checkpoint_deliveries(
    checkpoint: dict[str, Any], deliveries: dict[str, list[dict[str, Any]]], last_event_id: int | None,
) -> list[dict[str, Any]]:
    observed = []
    created_at = _timestamp(checkpoint["created_at"])
    for task_id, captures in deliveries.items():
        for capture in reversed(captures):
            if (capture["event_id"] > last_event_id if last_event_id is not None
                    else _timestamp(capture["created_at"]) > created_at):
                continue
            payload = _payload(capture)
            observed.append({
                "task_id": task_id,
                "status": payload.get("to"),
                "manifest_sha256": payload["manifest_sha256"],
            })
            break
    return observed


def _timestamp(value: str) -> datetime:
    return parse_iso(value) or datetime.min.replace(tzinfo=timezone.utc)


def build_timeline(store: StateStore, project_id: str, task_id: str) -> dict[str, Any]:
    """Read stored task history without opening logs or verifying artifacts on disk."""
    root = store.get_task(task_id, project_id=project_id)
    if root is None:
        raise TaskTimelineNotFoundError("Task not found in the requested project")

    children = store.list_child_tasks(task_id, project_id=project_id)
    children.sort(key=lambda task: (_timestamp(task.created_at), task.task_id))
    tasks = [root, *children]
    events_by_task = {task.task_id: _task_events(store, project_id, task.task_id) for task in tasks}
    deliveries = {
        key: [event for event in events if event["event_type"] == "task.transitioned"
              and isinstance(_payload(event).get("manifest_sha256"), str)]
        for key, events in events_by_task.items()
    }
    kind_order = {"task": 0, "attempt": 1, "checkpoint": 2, "event": 3}
    entries: list[tuple[tuple[datetime, int, int], dict[str, Any]]] = []
    worker_lanes = []
    cards = []
    for task in tasks:
        if task.parent_task_id == task_id and task.role == Role.WORKER:
            worker_lanes.append({
                "task_id": task.task_id, "provider": task.assigned_provider, "status": task.status.value,
            })

        def add(kind: str, timestamp: str, data: dict[str, Any], event_id: int = 0) -> None:
            entry = {
                "kind": kind, "timestamp": timestamp, "lane": task.task_id, "role": task.role.value, "data": data,
            }
            entries.append(((_timestamp(timestamp), event_id, kind_order[kind]), entry))

        events = events_by_task[task.task_id]
        created_id = next((event["event_id"] for event in events if event["event_type"] == "task.created"), 0)
        starts = {
            _payload(event)["attempt_id"]: event for event in events if event["event_type"] == "attempt.started"
            and isinstance(_payload(event).get("attempt_id"), str)
        }
        switches = [event for event in events if event["event_type"] == "task.account_switched"]
        add("task", task.created_at, asdict(task), created_id)
        attempts = store.list_attempts(task.task_id)
        checkpoints = store.list_task_checkpoints(project_id, task.task_id)
        cards.extend(handoff_cards(events, attempts, checkpoints))
        for attempt in attempts:
            start_event = starts.get(attempt["attempt_id"])
            details = _attempt_details(attempt, start_event, switches, task.execution_spec or {})
            add("attempt", attempt["started_at"], details, start_event["event_id"] if start_event else 0)
        publications = {
            _payload(event).get("checkpoint_id"): event["event_id"] for event in events
            if event["event_type"] in ("checkpoint.saved", "checkpoint.recovered")
            and isinstance(_payload(event).get("checkpoint_id"), str)
        }
        staged = {
            _payload(event)["checkpoint_id"]: event["event_id"] for event in events
            if event["event_type"] == "task.transitioned"
            and isinstance(_payload(event).get("checkpoint_id"), str)
        }
        for checkpoint in checkpoints:
            checkpoint_id = checkpoint["checkpoint_id"]
            checkpoint_event_id = staged.get(checkpoint_id, publications.get(checkpoint_id))
            checkpoint["deliverables"] = _checkpoint_deliveries(
                checkpoint, deliveries if task is root else {task.task_id: deliveries[task.task_id]},
                checkpoint_event_id,
            )
            add("checkpoint", checkpoint["created_at"], checkpoint, checkpoint_event_id or 0)
        for event in events:
            add("event", event["created_at"], event, event["event_id"])

    # IDs preserve causal order within the journal's timestamp resolution.
    # Legacy records without a journal anchor retain their stable source order.
    entries.sort(key=lambda item: item[0])
    return redact_data({
        "project_id": project_id, "task": asdict(root), "worker_lanes": worker_lanes,
        "entries": [entry for _, entry in entries],
        "handoff_cards": sorted(cards, key=lambda card: card["event_id"]),
    })


def _prelaunch_fields(attempt: dict[str, Any]) -> dict[str, str]:
    if attempt["status"] != "not_started" or attempt["launch_authorized"]:
        return {}
    message = attempt["error_message"]
    prefix = f"{attempt['error_kind']} (phase="
    if not isinstance(message, str) or not message.startswith(prefix) or not message.endswith(")"):
        return {}
    phase, _, reason = message[len(prefix):-1].partition(", reason=")
    if curated_prelaunch_diagnostic(phase, reason) is None:
        return {}
    return {"prelaunch_phase": phase, "prelaunch_reason": reason}


def format_timeline(timeline: dict[str, Any]) -> str:
    """Render a redacted timeline for operators."""
    task = timeline["task"]
    lines = [f"Trace {task['task_id']}  {task['mode']}  {task['status']}"]
    provider = task["director_provider"] if task["role"] == Role.DIRECTOR.value else task["assigned_provider"]
    lines.append(f"{task['role'].capitalize()} {provider}  ({task['task_id']})")
    for worker in timeline["worker_lanes"]:
        lines.append(f"Worker {worker['task_id']}  {worker['provider']}  {worker['status']}")
    lines.append("")
    for entry in timeline["entries"]:
        data = entry["data"]
        kind = entry["kind"]
        if kind == "attempt":
            details = f"attempt {data['attempt_number']}  {data['provider']}  {data['status']}"
            if data["duration_seconds"] is not None:
                details += f"  {data['duration_seconds']:g}s"
            if data["error_kind"] != "none":
                details += f"  {data['error_kind']}"
                diagnostic = curated_prelaunch_diagnostic(data.get("prelaunch_phase"), data.get("prelaunch_reason"))
                if diagnostic is not None and data["status"] == "not_started":
                    phase, reason = diagnostic
                    details += f"  phase={phase} reason={reason}"
            for key in ("auth_profile", "model", "effort", "pid", "pgid", "log_path"):
                if data[key] is not None:
                    details += f"  {key}={data[key]}"
        elif kind == "checkpoint":
            status = "published"
            if data["pending_publication"]:
                status = "review required" if data["publication_issue"] else "pending publication"
            details = f"checkpoint {data['checkpoint_id']}  {status}"
            for delivery in data["deliverables"]:
                details += f"\n  Deliverable {delivery['task_id']}  {delivery['status']}  {delivery['manifest_sha256']}"
        elif kind == "event":
            details = f"{data['event_type']}  {data['actor']}  {json.dumps(data['payload'], sort_keys=True)}"
        else:
            details = f"task created  {data['description']}"
        lines.append(f"{entry['timestamp']}  [{entry['role']} {entry['lane']}]  {details}")
    return "\n".join(lines)
