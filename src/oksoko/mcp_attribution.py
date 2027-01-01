"""Allowlisted CLI and MCP evidence for tasks already authorized by the caller."""

from __future__ import annotations

import json
import re
from typing import Any

from oksoko.client_evidence import action_labels, attempt_model_comparison, client_action_message, model_label, reported_models
from oksoko.models import Role, RoutingPolicy, TaskRecord, parse_iso
from oksoko.runner import reported_token_counts, unique_report_fields
from oksoko.smart_routing import selection_line
from oksoko.security import SecurityError, sanitize_persisted_text
from oksoko.store import EXTERNAL_DIRECTOR_PROVIDER, StateStore
from oksoko.work import WorkService, _attribution_label, _reported_count
from oksoko.work_execution import attempt_keys, is_stage_key, phase_labels, work_workspace


def _object(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw, object_pairs_hook=unique_report_fields) if raw else None
    except (ValueError, TypeError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _reported_cache(report: dict[str, Any]) -> dict[str, Any]:
    """Keep the legacy input/output pair intact. Never infer cache use from quota."""
    inclusive = "cached_input_tokens" in report
    separate = "cache_read_input_tokens" in report or "cache_creation_input_tokens" in report
    result: dict[str, Any] = {"read": "unknown", "write": "unknown", "included_in_input": None}
    if inclusive == separate:
        return result
    if inclusive:
        counts = reported_token_counts(report, "codex")
        if "cached_input_tokens" in counts:
            result.update(read=counts["cached_input_tokens"], included_in_input=True)
    else:
        counts = reported_token_counts(report, "claude")
        if "cache_read_input_tokens" in counts or "cache_creation_input_tokens" in counts:
            result.update(read=_reported_count(counts.get("cache_read_input_tokens")),
                          write=_reported_count(counts.get("cache_creation_input_tokens")),
                          included_in_input=False)
    return result


def _selection(profile, model, effort) -> dict[str, str | None]:
    return {"profile": _attribution_label(profile), "model": model_label(model) or _attribution_label(model),
            "effort": _attribution_label(effort)}


def _observations(row: dict[str, Any], history: dict[str, Any]) -> list[dict[str, Any]]:
    observations = []
    for phase in ("before", "after"):
        saved = _object(row.get(phase + "_quota"))
        if not saved:
            point = history.get(phase)
            if (point and point.get("provider") == row["provider"]
                    and point.get("model_scope") in ("default", row.get("model"))):
                saved = point
        windows = saved.get("windows")
        observed = saved.get("observed_at")
        safe_windows = []
        if parse_iso(observed) and isinstance(windows, list):
            for window in windows:
                if not isinstance(window, dict):
                    continue
                pct, reset = window.get("remaining_pct"), window.get("reset_at")
                safe_windows.append({
                    "name": sanitize_persisted_text(window["name"], 120)
                    if isinstance(window.get("name"), str) else None,
                    "remaining_pct": pct if type(pct) in (int, float) and 0 <= pct <= 100 else None,
                    "reset_at": reset if parse_iso(reset) else None,
                })
        observations.append({
            "kind": "account_quota_observation", "phase": phase,
            "observed_at": observed if parse_iso(observed) else None, "windows": safe_windows,
        })
    return observations


def task_evidence(store: StateStore, task: TaskRecord) -> dict[str, Any]:
    """Separate launch plans from terminal reports. Launches do not measure API usage."""
    spec = task.execution_spec or {}
    requested = _selection(spec.get("requested_provider"), spec.get("model"), spec.get("effort"))
    attempts = []
    history = None
    routes = {}
    for event in store.list_events(project_id=task.project_id, task_id=task.task_id,
                                   event_type="attempt.started", limit=500):
        payload = event["payload"]
        route = payload.get("routing") if isinstance(payload, dict) else None
        if (isinstance(route, dict) and isinstance(payload.get("attempt_id"), str)
                and route.get("policy") in tuple(policy.value for policy in RoutingPolicy)
                and isinstance(route.get("reason"), str) and re.fullmatch(r"[a-z0-9 ,]{1,200}", route["reason"])):
            routes[payload["attempt_id"]] = route
    for row in store.list_attributed_attempts(task.task_id):
        acknowledged = bool(row.get("launch_acknowledged", row.get("launch_authorized")))
        if acknowledged and history is None and "before_quota" in row and not row.get("before_quota"):
            # Legacy CHAT stages may have quota history alone. Never expose pool identities or deltas.
            history = {item["attempt_id"]: item for item in store.list_quota_measurements(
                task_id=task.task_id, project_id=task.project_id,
            )}
        report = _object(row.get("report")) if acknowledged else {}
        # The terminal report schema contains no independently reported profile.
        reported = _selection(None, report.get("model"), report.get("reasoning_effort"))
        for key in ("model", "effort"):
            if (reported[key] or "").lower() in {"default", "unknown", "auto"}:
                reported[key] = None
        models = reported_models(report)
        if report.get("model_source") == "modelUsage":
            reported.update(models=models, model_source="modelUsage" if models else None,
                            model=models[0] if len(models) == 1 else None,
                            model_status="mixed" if len(models) > 1 else "single" if models else "unknown")
        issue = client_action_message(report)
        passed = _selection(None, report.get("passed_model"), report.get("passed_effort"))
        match, warning = attempt_model_comparison(requested["model"], row.get("model"), report)
        start, end = parse_iso(row["started_at"]), parse_iso(row["finished_at"])
        route = routes.get(row["attempt_id"])
        attempts.append({
            "selection": selection_line(route["policy"], row["provider"], row.get("model"), row.get("effort"),
                                        route["reason"], reported["model"], reported["effort"],
                                        reported_models=models) if route else None,
            "attempt_id": row["attempt_id"], "number": row["attempt_number"], "status": row["status"],
            "launch_acknowledged": acknowledged,
            "completion_verified": acknowledged and row["status"] == "succeeded" and bool(row.get("completion_verified")),
            "started_at": row["started_at"] if start else None, "finished_at": row["finished_at"] if end else None,
            "error_kind": _attribution_label(row.get("error_kind")),
            "planned": _selection(row["provider"], row.get("model"), row.get("effort")),
            "passed": passed, "reported": reported, "model_match": match, "model_warning": warning,
            "error_message": issue,
            "denied_actions": ({"state": "denied", "names": action_labels(report.get("denied_action_names"))}
                               if report.get("tool_denied") is True else
                               {"state": "unreadable", "names": []} if issue else None),
            "elapsed_seconds": (end - start).total_seconds() if start and end and end >= start else None,
            "reported_tokens": {side: _reported_count(report.get(side + "_tokens"))
                                for side in ("input", "output")},
            "reported_cache": _reported_cache(report),
            "account_quota_observations": _observations(row, (history or {}).get(row["attempt_id"], {}))
            if acknowledged else [],
        })
    kind = "failover.worker_subtask" if task.role == Role.WORKER else "lease.transferred"
    events = store.list_events(project_id=task.project_id, task_id=task.task_id, event_type=kind, limit=1)
    handover = reason = None
    if events and isinstance(payload := events[0]["payload"], dict):
        reason = _attribution_label(payload.get("stop_reason") or payload.get("reason"))
        suffix = "" if task.role == Role.WORKER else "_provider"
        handover = {key: _attribution_label(payload.get(key + suffix)) for key in ("from", "to")}
    return {
        "task_id": task.task_id, "role": task.role.value, "status": task.status.value,
        "requested": requested,
        "assigned_profile": _attribution_label(task.assigned_provider),
        "attempt_count": len(attempts), "acknowledged_launches": sum(a["launch_acknowledged"] for a in attempts),
        "provider_call_count": None, "attempts": attempts, "latest_handover": handover,
        "handover_reason": reason,
    }


def evidence_warnings(rows: list[dict[str, Any]]) -> list[str]:
    return list(dict.fromkeys(
        f"{row['role']} {attempt['planned']['profile']} ({row['task_id']}, attempt {attempt['number']}). "
        f"{attempt['model_warning']}"
        for row in rows for attempt in row["attempts"] if attempt["model_warning"]
    ))


def workflow_evidence(service: WorkService, job_id: str, owner: str | None, project_id: str | None) -> list[dict[str, Any]]:
    """Stage workspaces may already be removed. Use the durable owner and dispatch bindings."""
    with service._job_database(owner) as (connection, _, _):
        if connection is None:
            return []
        job = service._row(connection, job_id, owner)
        folder = _object(job["folder"])
        source = job["owner_project_id"] or job["chat_workspace_id"] or folder.get("project_id") or None
        if (owner is not None and job["owner_project_id"] != project_id) or (
            project_id is not None and source != project_id
        ):
            raise SecurityError("Invalid workflow project binding")
        bindings = connection.execute(
            """SELECT d.stage, d.project_id, d.idempotency_key FROM panel_work_dispatches d
               WHERE d.work_id = ? ORDER BY d.rowid""", (job_id,),
        ).fetchall()
    store = service.engine.store
    evidence = []
    for stage, workspace, current in bindings:
        bounded = re.fullmatch(r"autopilot-(?:step-(?:[1-9]|10)|verify-[1-4]|repair-[1-3])", stage)
        if (stage not in phase_labels and not bounded) or not is_stage_key(job_id, stage, current):
            raise SecurityError("Invalid workflow stage binding")
        roots = (store.find_task_by_idempotency_key(workspace, key) for key in attempt_keys(job_id, stage, current))
        for root in filter(None, roots):
            if (root.parent_task_id or root.role != Role.DIRECTOR
                    or root.working_dir != str(work_workspace(service.engine, job_id, stage))
                    or (root.execution_spec or {}).get("source_project_id") != source):
                raise SecurityError("Invalid workflow task binding")
            for task in [root, *store.list_child_tasks(root.task_id, project_id=workspace)]:
                if task.director_provider == EXTERNAL_DIRECTOR_PROVIDER:
                    raise SecurityError("Invalid workflow task binding")
                evidence.append({"stage": stage, "parent_task_id": task.parent_task_id, **task_evidence(store, task)})
    return evidence
