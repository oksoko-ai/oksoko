"""Read-only observations of registered campaign tasks and their attempt receipts."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from oksoko.attempt_spool import inspect_attempt_spool
from oksoko.campaign_charter import CampaignCharter
from oksoko.models import PermissionScope, TaskStatus, scope_allows
from oksoko.store import StateStore


def task_evidence(conn: sqlite3.Connection, campaign_id: str, charter: CampaignCharter) -> list[dict[str, Any]]:
    """Read evidence and the DB identities needed to revalidate a spool observation."""
    tasks = []
    for row in conn.execute(
        """SELECT t.task_id, t.project_id, t.status, t.permission_scope, t.cancel_requested,
                  t.has_external_side_effects, t.updated_at
           FROM campaign_tasks c JOIN tasks t ON t.task_id = c.task_id AND t.project_id = c.project_id
           WHERE c.campaign_id = ? ORDER BY t.project_id, t.task_id""", (campaign_id,),
    ):
        task = {"project_id": row["project_id"], "task_id": row["task_id"]}
        if not scope_allows(charter.authority.max_scope, PermissionScope(row["permission_scope"])):
            tasks.append({**task, "status": "outside_current_authority"})
            continue
        attempts = [dict(attempt) for attempt in conn.execute(
            """SELECT a.attempt_id, a.session_id, a.provider, a.attempt_number, a.status, a.error_kind,
                      a.launch_authorized, a.launch_acknowledged, a.completion_verified, a.exit_receipt_sha256,
                      a.pgid, a.process_start_id, s.fencing_token
               FROM attempts a LEFT JOIN sessions s ON a.session_id = s.session_id
                    AND s.project_id = ? AND s.provider = a.provider
               WHERE a.task_id = ? ORDER BY a.rowid""", (row["project_id"], row["task_id"]),
        )]
        reports = [dict(report) for report in conn.execute(
            """SELECT attempt_id, kind, latest_report_id, coalesced_count, updated_at
               FROM worker_reports WHERE project_id = ? AND task_id = ? ORDER BY attempt_id, kind""",
            (row["project_id"], row["task_id"]),
        )]
        tasks.append({
            **dict(row), "attempts": attempts, "worker_reports": reports,
            "verified_completion": (row["status"] == TaskStatus.SUCCEEDED.value
                                    and StateStore._verified_attempt_tx(conn, row["task_id"])),
        })
    return tasks


def _spool_evidence(base_dir: Path, task_id: str, attempt: dict[str, Any]) -> dict[str, Any]:
    persisted = attempt["exit_receipt_sha256"]
    if not attempt["launch_authorized"]:
        return {"status": "not_authorized"}
    if not (attempt["fencing_token"] and attempt["pgid"] and attempt["process_start_id"]):
        return {"status": "unbound"}
    inspected = inspect_attempt_spool(
        base_dir, attempt["attempt_id"], expected_task_id=task_id,
        expected_fencing_token=attempt["fencing_token"], expected_pgid=attempt["pgid"],
        expected_process_start_id=attempt["process_start_id"], max_output_bytes=0,
    )
    if inspected.recovered is None:
        if inspected.status == "missing" and persisted:
            return {"status": "recorded", "receipt_sha256": persisted}
        return {"status": inspected.status, "reason": inspected.reason}
    if persisted and persisted != inspected.recovered.receipt_sha256:
        return {"status": "invalid", "reason": "recorded_digest_mismatch"}
    return {"status": "verified", "receipt_sha256": inspected.recovered.receipt_sha256,
            "returncode": inspected.recovered.returncode}


def observe_spools(base_dir: Path, tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep receipt metadata and execution status out of the task's write paths."""
    result = []
    for task in tasks:
        observations = []
        for attempt in task.get("attempts", []):
            observation = {key: value for key, value in attempt.items()
                           if key not in {"pgid", "process_start_id", "fencing_token", "exit_receipt_sha256"}}
            observation["spool"] = _spool_evidence(base_dir, task["task_id"], attempt)
            observations.append(observation)
        result.append({**task, "attempts": observations} if "attempts" in task else task)
    return result
