"""Project-bound history views. Reading history never runs a provider probe."""

from __future__ import annotations

from typing import Any

from oksoko.quota_history import aggregate_measurements, breakdown_measurements


def report(run_id: str | None, rows: list[dict[str, Any]]) -> dict[str, Any]:
    # A stage may reference both a task and one of its children.
    unique = {row["attempt_id"]: row for row in rows}
    attempts = sorted(unique.values(), key=lambda row: (row["started_at"], row["attempt_id"]))
    totals = aggregate_measurements(attempts)
    return {
        "run_id": run_id,
        "attempts": attempts,
        "measurement_count": len(attempts),
        "missing_end": [r["attempt_id"] for r in attempts if not r.get("after")],
        "attribution": "pool_observation_only",
        **totals,
        "breakdowns": breakdown_measurements(attempts, pool_intervals=totals["pools"]),
    }


def task_rows(store, project_id, task_id):
    rows = store.list_quota_measurements(project_id=project_id, root_task_id=task_id, limit=10000)
    return [dict(row, project_id=project_id) for row in rows]


def council_history(store, summary):
    project = summary["project_id"]
    rows = []
    # Persist each dispatch key before sending. This includes failed and interrupted
    # calls, intermediate chunks, and earlier attempts replaced by a retry.
    for key in summary.get("quota_task_keys", []):
        task = store.find_task_by_idempotency_key(project, key)
        if task:
            rows.extend(task_rows(store, project, task.task_id))
    return report(summary["id"], rows)


def work_history(service, job_id):
    from oksoko.work_execution import attempt_keys, is_stage_key

    rows = []
    store = service.engine.store
    with service._job_database(None) as (connection, columns, _):
        if connection is not None:
            service._row(connection, job_id, None, columns=columns)
            if {"work_id", "stage", "project_id", "idempotency_key"} <= service._columns(
                connection, "panel_work_dispatches"
            ):
                for stage, project, key in connection.execute(
                    "SELECT stage, project_id, idempotency_key FROM panel_work_dispatches WHERE work_id = ?",
                    (job_id,),
                ):
                    for used in attempt_keys(job_id, stage, key) if is_stage_key(job_id, stage, key) else ():
                        task = store.find_task_by_idempotency_key(project, used)
                        if task:
                            rows.extend(dict(row, stage=stage) for row in task_rows(store, project, task.task_id))
    return report(job_id, rows)


def global_history(store, run_id=None):
    """Read-only global fallback when the cwd project directory identity changed."""
    if run_id is None:
        return report(None, store.list_quota_measurements(limit=100))
    if run_id.startswith("tsk-"):
        return report(run_id, store.list_quota_measurements(root_task_id=run_id, limit=10000))
    raise ValueError("Council quota history requires a valid registered project directory.")


def project_history(engine, project_path, run_id=None):
    from oksoko.council import Council

    project_id = engine.require_project(project_path).project_id
    store = engine.store
    if run_id is None:
        rows = store.list_quota_measurements(project_id=project_id, limit=100)
        return report(None, [dict(row, project_id=project_id) for row in rows])
    if run_id.startswith("tsk-"):
        if not store.get_task(run_id, project_id=project_id):
            raise ValueError("Task not found in this project.")
        return report(run_id, task_rows(store, project_id, run_id))
    summary = Council(engine, project_path).read(run_id)
    if summary.get("project_id") != project_id:
        raise ValueError("Council not found in this project.")
    return council_history(store, summary)


def display_history(history):
    print(f"Quota observations: {history['measurement_count']} attempts (shared pool activity may include other use)")
    for row in history["attempts"]:
        print(row["task_id"], row["attempt_id"], row["profile_id"], row["quota_pool"], row["outcome"])
        for change in row["comparison"]["changes"]:
            print(f"  {change['window']} {change['before_pct']}% -> {change['after_pct']}% "
                  f"({change['delta_pp']:+g} pp)")
        if row["comparison"]["signals"]:
            print(" ", ", ".join(row["comparison"]["signals"]))
    for dimension, entries in (history.get("breakdowns") or {}).items():
        for entry in entries:
            outcomes = ", ".join(f"{k}={v}" for k, v in entry["outcomes"].items()) or "none"
            flags = []
            if entry["missing_before"] or entry["missing_after"]:
                flags.append(f"missing before/after={entry['missing_before']}/{entry['missing_after']}")
            flags.extend(entry["signals"])
            print(f"By {dimension}: {entry['key']}: {entry['attempt_count']} attempts ({outcomes})"
                  + (f" [{'; '.join(flags)}]" if flags else ""))
