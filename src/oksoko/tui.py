"""Read-only terminal snapshots of registered projects and shared workflows."""

from __future__ import annotations

import json
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from oksoko.config import resolve_paths
from oksoko.conversation import ConversationError, ConversationService
from oksoko.core import OksokoEngine
from oksoko.panel_i18n import english_job
from oksoko.security import redact_data
from oksoko.store import CheckpointedReadBusyError, StateStore, StoreError
from oksoko.work import WorkService


def _terminal_text(value: object) -> str:
    return "".join(char if char.isprintable() else ascii(char)[1:-1] for char in str(value))


def _format_snapshot(data: dict[str, Any]) -> str:
    project = data["project"]
    lease = data["lease"]
    lines = [
        f"Oksoko Project: {project['name']} ({project['project_id']})",
        f"  {project['canonical_path']}",
        f"  Type: {project['workspace_type']} | Policy: {project['routing_policy']}",
        f"  Lease: {lease['provider']} (active={lease['active']})" if lease else "  Lease: none",
    ]
    if checkpoint := data["latest_checkpoint"]:
        lines.append(f"  Checkpoint: {checkpoint['checkpoint_id']}")

    lines.append("Recent jobs")
    for job in data["jobs"]:
        providers = dict.fromkeys(
            item["provider"] for item in [*job["steps"], *job["metrics"]] if item.get("provider")
        )
        lines.append(f"  {job['id']} [{job['status']}] mode={job['mode']} provider={', '.join(providers) or '-'}")
    if not data["jobs"]:
        lines.append("  No jobs")

    lines.append("Recent project tasks")
    for task in data["tasks"]:
        lines.append(f"  {task['task_id']} [{task['status']}] mode={task['mode']} provider={task['assigned']}")
    if not data["tasks"]:
        lines.append("  No tasks")

    lines.append("Quota pools (stored observations)")
    for name, pool in sorted(data["quota_pools"].items()):
        remaining = pool["bottleneck_remaining_pct"]
        capacity = f"{remaining}%" if remaining is not None else "unknown"
        lines.append(f"  {name} [{pool['availability']}] remaining={capacity} members={', '.join(pool['members'])}")
    if not data["quota_pools"]:
        lines.append("  No quota pools")

    for label, detail, id_key in (
        ("Job", data.get("selected_job"), "id"),
        ("Task", data.get("selected_task"), "task_id"),
    ):
        if detail is None:
            continue
        lines.append(f"{label} {detail[id_key]} [{detail['status']}] mode={detail['mode']}")
        for field in ("result", "error"):
            if value := detail[field]:
                lines.append(f"  {field.capitalize()}:")
                lines.extend(f"    {line}" for line in value.split("\n"))
    return "\n".join(_terminal_text(line) for line in lines)


def render_tui_snapshot(
    engine: OksokoEngine, project_path: Path, *, as_json: bool = False,
    job_id: str | None = None, task_id: str | None = None,
) -> str:
    """Render the CLI's project and workflow state without probing or dispatching."""
    engine.require_control_context()
    data = engine.get_status(project_path, include_git=False, include_task_details=True)
    del data["git"]
    for task in data["tasks"]:
        del task["description"]
    project_id = data["project"]["project_id"]
    data["quota_pools"] = engine.quota_summary(project_id=project_id, refresh=False)["quota_pools"]
    work = WorkService(ConversationService(engine, read_only=True), start=False)
    try:
        jobs = work.list(project_id=project_id, exact_project=True, local_only=True)
        data["jobs"] = [english_job(job) for job in jobs]
        if job_id is not None:
            try:
                data["selected_job"] = english_job(work.get(job_id, project_id=project_id, require_binding=True))
            except ConversationError as exc:
                if exc.status != 404:
                    raise
                raise StoreError("Workflow job not found") from None
    finally:
        work.close()
    if task_id is not None:
        task = engine.store.get_task(task_id, project_id=project_id)
        if task is None:
            raise StoreError("Task not found in the registered project")
        data["selected_task"] = {
            "task_id": task.task_id, "status": task.status.value, "mode": task.mode.value,
            "assigned": task.assigned_provider, "result": task.result_summary, "error": task.error_message,
        }
    safe_data = redact_data(data)
    return json.dumps(safe_data, indent=2, sort_keys=True) if as_json else _format_snapshot(safe_data)


def run_tui(
    project_path: Path, *, engine: OksokoEngine | None = None, once: bool = False,
    as_json: bool = False, job_id: str | None = None, task_id: str | None = None,
) -> int:
    """Print one snapshot or refresh it on a terminal until interrupted."""
    interactive = not (once or as_json) and sys.stdin.isatty() and sys.stdout.isatty()
    paths = engine.paths if engine is not None else resolve_paths()
    reader = engine

    try:
        while True:
            guard = (
                StateStore.checkpointed_read(paths.db_file, client="Terminal dashboard")
                if engine is None else nullcontext()
            )
            try:
                with guard:
                    if reader is None:
                        reader = OksokoEngine(paths=paths, immutable=True)
                        reader._register_auth_profiles(
                            reader.config.auth_profiles, read_only=True,
                            registration_ids=reader.config.auth_profile_registration_ids,
                        )
                        for descriptor in reader.config.registered_plugins.values():
                            reader._register_process_plugin(descriptor)
                    snapshot = render_tui_snapshot(reader, project_path, as_json=as_json, job_id=job_id, task_id=task_id)
            except CheckpointedReadBusyError as exc:
                if not interactive:
                    raise
                snapshot = _terminal_text(redact_data(str(exc)))
            if not interactive:
                print(snapshot)
                return 0
            print("\x1b[2J\x1b[H" + snapshot + "\n\nRefreshing every 2 seconds. Press Ctrl+C to exit.", flush=True)
            time.sleep(2)
    except KeyboardInterrupt:
        return 0
