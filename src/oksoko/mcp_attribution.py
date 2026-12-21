"""Allowlisted MCP evidence for tasks already authorized by the caller."""

from __future__ import annotations

import json
from typing import Any

from oksoko.models import Role, TaskRecord, parse_iso
from oksoko.security import SecurityError
from oksoko.store import EXTERNAL_DIRECTOR_PROVIDER, StateStore
from oksoko.work import WorkService, _attribution_label, _reported_count
from oksoko.work_execution import stage_key


def _object(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw) if raw else None
    except (ValueError, TypeError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _selection(profile, model, effort) -> dict[str, str | None]:
    return {"profile": _attribution_label(profile), "model": _attribution_label(model),
            "effort": _attribution_label(effort)}


def _observations(row: dict[str, Any]) -> list[dict[str, Any]]:
    observations = []
    for phase in ("before", "after"):
        saved = _object(row.get(phase + "_quota"))
        windows = saved.get("windows")
        if not parse_iso(saved.get("observed_at")) or not isinstance(windows, list):
            continue
        observations.append({
            "kind": "account_quota_observation", "phase": phase, "observed_at": saved["observed_at"],
            "windows": [{key: window.get(key) for key in ("name", "remaining_pct", "reset_at")}
                        for window in windows if isinstance(window, dict)],
        })
    return observations


def task_evidence(store: StateStore, task: TaskRecord) -> dict[str, Any]:
    """Separate launch plans from terminal reports. Launches do not measure API usage."""
    spec = task.execution_spec or {}
    attempts = []
    for row in store.list_attributed_attempts(task.task_id):
        acknowledged = bool(row.get("launch_acknowledged", row.get("launch_authorized")))
        report = _object(row.get("report")) if acknowledged else {}
        # The terminal report schema contains no independently reported profile.
        reported = _selection(None, report.get("model"), report.get("reasoning_effort"))
        for key in ("model", "effort"):
            if (reported[key] or "").lower() in {"default", "unknown", "auto"}:
                reported[key] = None
        start, end = parse_iso(row["started_at"]), parse_iso(row["finished_at"])
        attempts.append({
            "attempt_id": row["attempt_id"], "number": row["attempt_number"], "status": row["status"],
            "launch_acknowledged": acknowledged, "completion_verified": bool(row.get("completion_verified")),
            "planned": _selection(row["provider"], row.get("model"), row.get("effort")),
            "reported": reported,
            "elapsed_seconds": (end - start).total_seconds() if start and end and end >= start else None,
            "reported_tokens": {side: _reported_count(report.get(side + "_tokens"))
                                for side in ("input", "output")},
            "account_quota_observations": _observations(row) if acknowledged else [],
        })
    kind = "failover.worker_subtask" if task.role == Role.WORKER else "lease.transferred"
    events = store.list_events(project_id=task.project_id, task_id=task.task_id, event_type=kind, limit=1)
    handover = None
    if events and isinstance(payload := events[0]["payload"], dict):
        suffix = "" if task.role == Role.WORKER else "_provider"
        handover = {key: _attribution_label(payload.get(key + suffix)) for key in ("from", "to")}
    return {
        "task_id": task.task_id, "role": task.role.value, "status": task.status.value,
        "requested": _selection(spec.get("requested_provider"), spec.get("model"), spec.get("effort")),
        "assigned_profile": _attribution_label(task.assigned_provider),
        "attempt_count": len(attempts), "acknowledged_launches": sum(a["launch_acknowledged"] for a in attempts),
        "provider_call_count": None, "attempts": attempts, "latest_handover": handover,
    }


def workflow_evidence(service: WorkService, job_id: str, owner: str, project_id: str) -> list[dict[str, Any]]:
    """Stage workspaces may already be removed. Use the durable owner and dispatch bindings."""
    with service._job_database(owner) as (connection, _, _):
        if connection is None:
            return []
        bindings = connection.execute(
            """SELECT d.stage, d.project_id, d.idempotency_key FROM panel_work_dispatches d
               JOIN panel_work w ON w.id = d.work_id
               WHERE w.id = ? AND w.owner_scope = ? AND w.owner_project_id = ? ORDER BY d.rowid""",
            (job_id, owner, project_id),
        ).fetchall()
    store = service.engine.store
    evidence = []
    for binding in bindings:
        stage, workspace, key = binding
        if key != stage_key(job_id, stage):
            raise SecurityError("Invalid workflow stage binding")
        root = store.find_task_by_idempotency_key(workspace, key)
        if root is None:
            continue
        if (root.parent_task_id or root.role != Role.DIRECTOR
                or (root.execution_spec or {}).get("source_project_id") != project_id):
            raise SecurityError("Invalid workflow task binding")
        for task in [root, *store.list_child_tasks(root.task_id, project_id=workspace)]:
            if task.director_provider == EXTERNAL_DIRECTOR_PROVIDER:
                raise SecurityError("Invalid workflow task binding")
            evidence.append({"stage": stage, "parent_task_id": task.parent_task_id, **task_evidence(store, task)})
    return evidence
