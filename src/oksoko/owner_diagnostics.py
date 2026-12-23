"""Bounded owner observations. An adapter receipt cannot establish how its owner exited."""

from __future__ import annotations

import re
from typing import Any

from oksoko.attempt_spool import RecoveredSpool
from oksoko.models import parse_iso
from oksoko.security import redact_secrets


_FIELDS = {
    "session_id", "project_id", "task_id", "launch_context", "owner_pid", "owner_start_id",
    "last_confirmed_heartbeat_at", "detected_at", "liveness_reason", "owner_exit_cause",
    "owner_exit_evidence_type", "adapter_receipt",
}
_STALE_REASONS = ("owner_process_dead", "missing_owner_pid", "owner_pid_reused_or_rebooted")
_RECEIPT_FIELDS = {"attempt_id", "returncode", "receipt_sha256", "finished_at"}


def _label(value: object) -> str:
    # Drop oversized or free-form input wholesale, including partial credentials.
    if (isinstance(value, str) and 0 < len(value) <= 128 and re.fullmatch(r"[\w.:-]+", value)
            and redact_secrets(value) == value):
        return value
    return "[REDACTED]"


def _timestamp(value: object) -> str | None:
    if (isinstance(value, str) and re.fullmatch(r"[0-9T:.+Z-]{1,40}", value)
            and parse_iso(value) is not None):
        return value
    return None


def _exit(reason: str, evidence: dict[str, Any] | None) -> tuple[str, str]:
    if reason == "owner_pid_reused_or_rebooted":
        return "unknown", "pid_reused"
    if reason != "normal_release":
        return "unknown", "none"
    unobserved = ("unknown", "normal_release")
    if not isinstance(evidence, dict) or evidence.get("type") != "observed_supervisor_exit":
        return unobserved
    # Never persist a caller-supplied cause or infer a signal from a positive
    # shell exit status such as 137.
    keys = evidence.keys() & {"exit_code", "signal", "returncode"}
    if len(keys) != 1:
        return unobserved
    key = keys.pop()
    value = evidence[key]
    if type(value) is not int:
        return unobserved
    if key == "returncode" and value < 0:
        key, value = "signal", -value
    if key == "signal" and 1 <= value <= 255:
        return f"signal:{value}", "observed_supervisor_exit"
    if key != "signal" and 0 <= value <= 0xFFFFFFFF:
        return f"exit_code:{value}", "observed_supervisor_exit"
    return unobserved


def _valid_receipt(receipt: object) -> bool:
    return (
        isinstance(receipt, dict) and receipt.keys() == _RECEIPT_FIELDS
        and _label(receipt["attempt_id"]) == receipt["attempt_id"]
        and type(receipt["returncode"]) is int and -(2**31) <= receipt["returncode"] <= 0xFFFFFFFF
        and isinstance(receipt["receipt_sha256"], str)
        and re.fullmatch(r"[0-9a-f]{64}", receipt["receipt_sha256"]) is not None
        and _timestamp(receipt["finished_at"]) == receipt["finished_at"]
    )


def build_owner_termination_diagnostic(
    *, session_id: str, project_id: str, task_id: str | None, mode: str, role: str, provider: str,
    owner_pid: int | None, owner_start_id: str | None, last_confirmed_heartbeat_at: str | None,
    detected_at: str, liveness_reason: str, exit_evidence: dict[str, Any] | None = None,
    adapter_receipt: RecoveredSpool | None = None,
) -> dict[str, Any]:
    """Project only the owner identity, observed outcome and verified receipt metadata."""
    cause, kind = _exit(liveness_reason, exit_evidence)
    receipt = None
    if adapter_receipt is not None:
        receipt = {
            "attempt_id": _label(adapter_receipt.attempt_id),
            "returncode": adapter_receipt.returncode,
            "receipt_sha256": adapter_receipt.receipt_sha256,
            "finished_at": _timestamp(adapter_receipt.finished_at),
        }
        if not _valid_receipt(receipt):
            receipt = None
    return {
        "session_id": _label(session_id),
        "project_id": _label(project_id),
        "task_id": _label(task_id) if task_id is not None else None,
        "launch_context": {"mode": _label(mode), "role": _label(role), "provider": _label(provider)},
        "owner_pid": owner_pid if type(owner_pid) is int and 0 < owner_pid <= 0xFFFFFFFF else None,
        "owner_start_id": _label(owner_start_id) if owner_start_id is not None else None,
        "last_confirmed_heartbeat_at": _timestamp(last_confirmed_heartbeat_at),
        "detected_at": _timestamp(detected_at) or "unknown",
        "liveness_reason": liveness_reason if liveness_reason in (*_STALE_REASONS, "normal_release") else "unknown",
        "owner_exit_cause": cause,
        "owner_exit_evidence_type": kind,
        "adapter_receipt": receipt,
    }


def validate_owner_termination_diagnostic(record: object) -> bool:
    """Reject malformed, unredacted or contradictory journal payloads on read."""
    if not isinstance(record, dict) or record.keys() != _FIELDS:
        return False
    context = record["launch_context"]
    if not isinstance(context, dict) or context.keys() != {"mode", "role", "provider"}:
        return False
    if any(_label(value) != value for value in (record["session_id"], record["project_id"], *context.values())):
        return False
    for key in ("task_id", "owner_start_id"):
        if record[key] is not None and _label(record[key]) != record[key]:
            return False
    pid = record["owner_pid"]
    if pid is not None and (type(pid) is not int or not 0 < pid <= 0xFFFFFFFF):
        return False
    if (not _timestamp(record["detected_at"])
            or _timestamp(record["last_confirmed_heartbeat_at"]) != record["last_confirmed_heartbeat_at"]):
        return False
    receipt = record["adapter_receipt"]
    if receipt is not None and not _valid_receipt(receipt):
        return False
    reason, cause, kind = record["liveness_reason"], record["owner_exit_cause"], record["owner_exit_evidence_type"]
    if reason == "normal_release" and kind == "observed_supervisor_exit":
        if not isinstance(cause, str) or not re.fullmatch(r"(exit_code|signal):[0-9]{1,10}", cause):
            return False
        key, value = cause.split(":")
        return (cause, kind) == _exit(reason, {"type": kind, key: int(value)})
    return reason in (*_STALE_REASONS, "normal_release") and (cause, kind) == _exit(reason, None)
