"""Project-bound summaries of ``oksoko verify-readonly`` receipts.

The panel never reads a receipt from a client-supplied path. The client submits the
receipt JSON in the request body. The server checks it against the canonical receipt
digest and the requesting project, then returns a summary. Nothing is persisted.
Raw output tails, the command line and the repository path are never echoed.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from oksoko.panel_route_support import PanelRouteError, require_fields, scrub
from oksoko.verify_readonly import _canonical_receipt_digest

MAX_RECEIPT_BODY = 256 * 1024
RECEIPT_FIELDS: dict[str, tuple[type, ...]] = {
    "schema_version": (str,), "oksoko_version": (str,), "repo_path": (str,), "head_sha": (str, type(None)),
    "command": (list,), "isolation_mode": (str,), "readonly_enforcement": (str,), "network_isolated": (bool,),
    "pre_tree_sha256": (str,), "post_tree_sha256": (str,), "source_integrity_ok": (bool,),
    "exit_code": (int, type(None)), "timed_out": (bool,), "duration_seconds": (int, float), "ok": (bool,),
    "stdout_tail": (str,), "stderr_tail": (str,), "receipt_sha256": (str,),
}
ISOLATION_MODES = {"linux_bwrap_ro_tmpfs": "kernel_ro_bind", "isolated_tmpdir_tree_hash": "end_state_tree_hash_only"}
_SHA256 = re.compile(r"[0-9a-f]{64}")
_GIT_SHA = re.compile(r"[0-9a-f]{40}")
_VERSION = re.compile(r"[0-9A-Za-z.+-]{1,40}")
_RAN = re.compile(r"^Ran ([0-9]{1,9}) tests? in [0-9.]+s$", re.MULTILINE)
_RESULT = re.compile(r"^(OK|FAILED)(?: \(([a-z_]+=[0-9]{1,9}(?:, [a-z_]+=[0-9]{1,9})*)\))?$", re.MULTILINE)


def _schema(receipt: object) -> dict[str, Any]:
    if not isinstance(receipt, dict) or receipt.keys() != RECEIPT_FIELDS.keys():
        raise PanelRouteError(400, "error.json", "receipt_schema")
    for key, types in RECEIPT_FIELDS.items():
        value = receipt[key]
        if type(value) not in types:
            raise PanelRouteError(400, "error.json", "receipt_schema")
    if (receipt["schema_version"] != "1" or not _VERSION.fullmatch(receipt["oksoko_version"])
            or ISOLATION_MODES.get(receipt["isolation_mode"]) != receipt["readonly_enforcement"]
            or not all(_SHA256.fullmatch(receipt[key]) for key in ("pre_tree_sha256", "post_tree_sha256",
                                                                   "receipt_sha256"))
            or (receipt["head_sha"] is not None and not _GIT_SHA.fullmatch(receipt["head_sha"]))
            or not receipt["command"] or any(type(arg) is not str for arg in receipt["command"])
            or not 0 <= receipt["duration_seconds"] < 10 ** 7):
        raise PanelRouteError(400, "error.json", "receipt_schema")
    return receipt


def _unittest_summary(stderr_tail: str) -> dict[str, Any] | None:
    ran = _RAN.findall(stderr_tail)
    results = _RESULT.findall(stderr_tail)
    if not ran or not results:
        return None
    status, details = results[-1]
    counts = {}
    for item in details.split(", ") if details else ():
        name, _, number = item.partition("=")
        counts[name] = int(number)
    return {"tests_run": int(ran[-1]), "result": status.lower(), "counts": counts}


def summarize_receipt(project: Any, data: dict[str, Any], *, current_head: Any = None) -> dict[str, Any]:
    """Validate one receipt for the bound project and return a path-free summary.

    ``current_head`` is a callable returning the project's current Git HEAD SHA or ``None``.
    """
    require_fields(data, {"receipt": dict})
    receipt = _schema(data["receipt"])
    # Fail closed: a receipt for any other checkout, including a subdirectory or a
    # separate worktree, is not evidence for this project.
    if Path(receipt["repo_path"]) != Path(project.canonical_path):
        raise PanelRouteError(409, "error.invalid_project", "receipt_project_mismatch")
    digest_valid = _canonical_receipt_digest(receipt) == receipt["receipt_sha256"]
    head = current_head() if current_head is not None else None
    consistent = (receipt["ok"] == (receipt["exit_code"] == 0 and not receipt["timed_out"]
                                    and receipt["source_integrity_ok"])
                  and receipt["source_integrity_ok"] == (receipt["pre_tree_sha256"] == receipt["post_tree_sha256"]))
    issues = [name for name, failed in (
        ("digest_mismatch", not digest_valid), ("inconsistent_fields", not consistent),
        ("source_changed", not receipt["source_integrity_ok"]), ("command_failed", not receipt["ok"]),
        ("head_changed", receipt["head_sha"] is not None and head is not None and receipt["head_sha"] != head),
        ("head_unknown", receipt["head_sha"] is None),
    ) if failed]
    command = json.dumps(receipt["command"], ensure_ascii=False, separators=(",", ":"))
    summary = {
        "project_id": project.project_id,
        "receipt_sha256": receipt["receipt_sha256"],
        "digest_valid": digest_valid,
        "verified": digest_valid and consistent and receipt["ok"],
        "issues": issues,
        "schema_version": receipt["schema_version"], "oksoko_version": receipt["oksoko_version"],
        "head_sha": receipt["head_sha"],
        "head_current": None if receipt["head_sha"] is None or head is None else receipt["head_sha"] == head,
        "isolation_mode": receipt["isolation_mode"], "readonly_enforcement": receipt["readonly_enforcement"],
        "network_isolated": receipt["network_isolated"],
        "source_integrity_ok": receipt["source_integrity_ok"],
        "pre_tree_sha256": receipt["pre_tree_sha256"], "post_tree_sha256": receipt["post_tree_sha256"],
        "exit_code": receipt["exit_code"], "timed_out": receipt["timed_out"],
        "duration_seconds": receipt["duration_seconds"], "ok": receipt["ok"],
        "command_sha256": hashlib.sha256(command.encode("utf-8")).hexdigest(),
        "command_argc": len(receipt["command"]),
        "unittest": _unittest_summary(receipt["stderr_tail"]) if digest_valid else None,
        "persisted": False,
    }
    return scrub(summary, roots=(str(project.canonical_path),))
