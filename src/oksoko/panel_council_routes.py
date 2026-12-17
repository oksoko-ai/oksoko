"""Project-bound panel views and operator decisions for two-round council evidence.

Reads use :meth:`oksoko.council.Council.read`, which re-derives synthesis, merge and
split validity on every call. Raw report text, file names and state directories are
never returned. Operator decisions reuse ``Council.resolve`` and ``Council.split``
and require the ``resolution_revision`` the operator reviewed; the service compares
it again under the operator lock and a mismatch returns ``409 stale_revision``.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from oksoko.council import Council, StaleRevisionError, council_outcome
from oksoko.panel_route_support import (
    PanelRouteError, project_roots, require_confirm, require_fields, require_revision, safe_detail, scrub,
)
from oksoko.security import SecurityError

COUNCIL_ID = re.compile(r"[0-9a-f]{32}")
LIST_LIMIT = 50
TEXT_CHARS = 2_000
_TRACKING_FIELDS = (
    "source", "span", "disposition", "decision_issue", "target", "rationale", "parent", "children",
    "split_root", "description", "location", "severity", "delivered", "unstructured", "dissent",
    "excerpt_sha256",
)
_HISTORY_FIELDS = (
    "id", "ids", "actor", "action", "old_disposition", "disposition", "old_decision_issue", "target",
    "rationale", "parent", "children", "spans", "dissent", "revision", "timestamp", "packet", "retry", "reason",
)
_MEMBER_FIELDS = ("provider", "report_id", "round", "status", "code", "accessible_reports")
_REPORT_FIELDS = ("report_id", "provider", "task_id", "sha256", "accessible_reports")
_DECISION_FIELDS = ("type", "sources", "source", "rationale", "report", "line")
_REVIEW_FIELDS = ("reason", "sources", "report", "line", "text")


def _pick(item: object, fields: tuple[str, ...]) -> dict[str, Any]:
    return {key: item[key] for key in fields if key in item} if isinstance(item, dict) else {}


def _member(member: object) -> dict[str, Any]:
    view = _pick(member, _MEMBER_FIELDS)
    if isinstance(member, dict) and isinstance(member.get("evaluated_reports"), list):
        view["evaluated_reports"] = list(member["evaluated_reports"])
    if isinstance(member, dict) and isinstance(member.get("round_2_parts"), dict):
        view["round_2_parts"] = {key: _pick(part, ("delivery", "evaluation"))
                                 for key, part in member["round_2_parts"].items()}
    return view


def _transfer(manifest: object) -> dict[str, Any] | None:
    if not isinstance(manifest, dict):
        return None
    return {**_pick(manifest, ("version", "frozen_binding", "budget_bytes", "mode", "sources")),
            "parts": [_pick(part, ("id", "sources", "start_byte", "end_byte", "sha256", "prompt_sha256"))
                      for part in manifest.get("parts") or ()]}


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return value if len(value) <= TEXT_CHARS else value[:TEXT_CHARS - 1] + "…"


def open_council(engine: Any, project: Any) -> Council:
    """Bind a council service to the registered project and refuse a moved binding."""
    try:
        service = Council(engine, Path(project.canonical_path))
    except SecurityError as exc:
        raise PanelRouteError(409, "error.local_state", "council_state_unsafe") from exc
    if service.project.project_id != project.project_id:
        raise PanelRouteError(409, "error.invalid_project", "project_binding_changed")
    return service


def _read(service: Council, council_id: str) -> dict[str, Any]:
    if not COUNCIL_ID.fullmatch(council_id):
        raise PanelRouteError(400, "error.rejected", "invalid_council_id")
    try:
        summary = service.read(council_id)
    except SecurityError as exc:
        raise PanelRouteError(409, "error.local_state", "council_state_unsafe") from exc
    except (ValueError, OSError) as exc:
        raise PanelRouteError(404, "error.page_missing", "council_missing") from exc
    if summary.get("id") != council_id or summary.get("project_id") != service.project.project_id:
        raise PanelRouteError(404, "error.page_missing", "council_missing")
    return summary


def council_brief(summary: dict[str, Any]) -> dict[str, Any]:
    outcome = council_outcome(summary)
    tracking = summary.get("finding_tracking") or {}
    return {
        "council_id": summary.get("id"), "status": summary.get("status"), "phase": summary.get("phase"),
        "rounds": summary.get("rounds", 1), "fix": bool(summary.get("fix")),
        "synthesis_status": summary.get("synthesis_status"), "audit_status": summary.get("audit_status"),
        "resolution_revision": summary.get("resolution_revision", 0),
        "unresolved_count": sum(1 for item in tracking.values()
                                if isinstance(item, dict) and item.get("disposition") == "unresolved"),
        "finding_count": len(tracking), "complete": outcome["complete"],
    }


def council_view(summary: dict[str, Any]) -> dict[str, Any]:
    """Evidence and decision state without raw report text or local paths."""
    rounds = {}
    members, reports = summary.get("round_members") or {}, summary.get("round_reports") or {}
    for number in range(1, (summary.get("rounds") or 1) + 1):
        key = str(number)
        rounds[key] = {
            "members": [_member(member) for member in members.get(key, ())],
            "reports": [_pick(entry, _REPORT_FIELDS) for entry in reports.get(key, ())],
        }
    tracking = summary.get("finding_tracking") or {}
    return {
        **council_brief(summary),
        "project_id": summary.get("project_id"),
        "brief": _text(summary.get("brief")), "brief_sha256": summary.get("brief_sha256"),
        "base_commit": summary.get("base_commit"), "chair": summary.get("chair"), "auditor": summary.get("auditor"),
        "outcome": council_outcome(summary),
        "evidence": {
            "rounds": rounds,
            "round_2_complete": summary.get("round_2_complete", summary.get("rounds") != 2),
            "frozen_binding": summary.get("frozen_binding") if isinstance(summary.get("frozen_binding"), str)
            else None,
            "round_1_snapshot": list(summary.get("round_1_snapshot") or ()),
            "round_2_transfer": _transfer(summary.get("round_2_transfer")),
            "incomplete_reports": list(summary.get("incomplete_reports") or ()),
        },
        "decisions": {
            "round_2": [_pick(item, _DECISION_FIELDS) for item in summary.get("decisions") or ()],
            "round_2_issues": [_pick(item, _REVIEW_FIELDS) for item in summary.get("decision_reviews") or ()],
            "findings": {key: _pick(item, _TRACKING_FIELDS) for key, item in tracking.items()},
            "missing_findings": {key: list(value) for key, value in (summary.get("missing_findings") or {}).items()
                                 if isinstance(value, list)},
            "split_issues": dict(summary.get("split_issues") or {}),
            "unresolved_loss": summary.get("unresolved_loss"),
            "history": [_pick(item, _HISTORY_FIELDS) for item in summary.get("finding_decision_history") or ()],
        },
        "clarified": sorted(key for key in (summary.get("clarifications") or {}) if isinstance(key, str)),
    }


def list_councils(engine: Any, project: Any) -> dict[str, Any]:
    service = open_council(engine, project)
    try:
        entries = [entry for entry in os.scandir(service.state)
                   if COUNCIL_ID.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False)]
    except FileNotFoundError:
        entries = []
    except OSError as exc:
        raise PanelRouteError(409, "error.local_state", "council_state_unsafe") from exc
    ordered = sorted(entries, key=lambda entry: (-entry.stat(follow_symlinks=False).st_mtime_ns, entry.name))
    councils, unreadable = [], 0
    for entry in ordered[:LIST_LIMIT]:
        try:
            councils.append(council_brief(_read(service, entry.name)))
        except PanelRouteError:
            unreadable += 1
    roots = project_roots(project, engine.paths.state_dir)
    return scrub({"project_id": project.project_id, "councils": councils, "unreadable": unreadable,
                  "truncated": len(ordered) > LIST_LIMIT}, roots=roots)


def show_council(engine: Any, project: Any, council_id: str) -> dict[str, Any]:
    service = open_council(engine, project)
    roots = project_roots(project, engine.paths.state_dir)
    return scrub(council_view(_read(service, council_id)), roots=roots)


def decide_finding(engine: Any, project: Any, council_id: str, finding_id: str, action: str,
                   data: dict[str, Any]) -> dict[str, Any]:
    """Apply one operator decision after checking the reviewed revision."""
    if action == "resolve":
        require_fields(data, {"action": str, "expected_revision": int, "confirm": bool},
                       {"target": str, "rationale": str})
    elif action == "split":
        require_fields(data, {"spans": list, "expected_revision": int, "confirm": bool}, {"rationale": str})
    else:
        raise PanelRouteError(404, "error.page_missing", "unknown_action")
    require_confirm(data)
    if not isinstance(finding_id, str) or not 0 < len(finding_id) <= 200:
        raise PanelRouteError(400, "error.rejected", "invalid_finding_id")
    service = open_council(engine, project)
    summary = _read(service, council_id)
    require_revision(summary.get("resolution_revision", 0), data["expected_revision"])
    if finding_id not in (summary.get("finding_tracking") or {}):
        raise PanelRouteError(404, "error.page_missing", "finding_missing")
    roots = project_roots(project, engine.paths.state_dir)
    try:
        # The early check above gives a fast answer; the service repeats it under the
        # operator lock so an interleaved decision cannot commit against a stale view.
        if action == "resolve":
            updated = service.resolve(council_id, finding_id, data["action"], target=data.get("target"),
                                      rationale=data.get("rationale"), expected_revision=data["expected_revision"])
        else:
            updated = service.split(council_id, finding_id, data["spans"], rationale=data.get("rationale"),
                                    expected_revision=data["expected_revision"])
    except StaleRevisionError as exc:
        raise PanelRouteError(409, "error.rejected", "stale_revision") from exc
    except SecurityError as exc:
        raise PanelRouteError(409, "error.local_state", "council_state_unsafe") from exc
    except ValueError as exc:
        raise PanelRouteError(409, "error.rejected", "council_decision_rejected",
                              safe_detail(str(exc), roots=roots)) from exc
    return scrub(council_view(updated), roots=roots)
