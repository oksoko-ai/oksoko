"""Project-bound panel views and operator actions for durable campaigns.

The panel binds every request to exactly one registered project. A campaign whose
charter or registry binding covers more than one project fails closed: the panel
lists it without detail and refuses every detail read and operator action. Such
campaigns are managed with ``oksoko campaign``.

Operator actions reuse :class:`oksoko.campaign.CampaignStore`. Each action names the
current coordinator claim (``owner`` and ``fence``) and the reviewed
``expected_charter_version``. A stale claim or revision returns HTTP 409.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from oksoko.campaign import CHECKPOINT_KINDS, HOLDER_PROOF_BYTES, TAKEOVER_MODES, CampaignStore
from oksoko.campaign_charter import identifier
from oksoko.campaign_schema import has_campaign_holders
from oksoko.panel_route_support import (
    PanelRouteError, project_roots, require_confirm, require_fields, require_revision, safe_detail, scrub,
)
from oksoko.store import FencingTokenError, ProjectIdentityError, StoreError

LIST_LIMIT = 100
JOURNAL_LIMIT = 100
ACTIONS = ("renew", "checkpoint", "reconcile", "nominate", "withdraw", "check-takeover", "takeover")
READ_ONLY_ACTIONS = frozenset({"check-takeover"})
_CLAIM = {"owner": str, "fence": int, "expected_charter_version": int}


def _scope(conn: Any, campaign_id: str) -> list[str]:
    return [row["project_id"] for row in conn.execute(
        "SELECT project_id FROM campaign_projects WHERE campaign_id = ? ORDER BY project_id", (campaign_id,),
    )]


def _campaigns(store: Any, project: Any) -> list[tuple[str, list[str]]]:
    with store.read_transaction() as conn:
        if not has_campaign_holders(conn):
            return []
        ids = [row["campaign_id"] for row in conn.execute(
            "SELECT campaign_id FROM campaign_projects WHERE project_id = ? ORDER BY campaign_id LIMIT ?",
            (project.project_id, LIST_LIMIT + 1),
        )]
        return [(campaign_id, _scope(conn, campaign_id)) for campaign_id in ids]


def _service(engine: Any, project: Any, *, proof: bytes | None = None) -> CampaignStore:
    # Engine-managed registrations can outlive a disk configuration change.
    registry = None if engine._manage_auth_profiles else engine.registry
    return CampaignStore(engine.store, context_project_id=project.project_id, paths=engine.paths,
                         registry=registry, holder_proof=proof)


def _single_project(project: Any, scope: list[str], shown: dict[str, Any] | None = None) -> None:
    """Fail closed unless the registry binding and current charter cover only this project."""
    if scope != [project.project_id]:
        raise PanelRouteError(409, "error.rejected", "campaign_multi_project")
    if shown is not None:
        current = next((item for item in shown.get("charters", ())
                        if item.get("version") == shown.get("charter_version")), None)
        pinned = [entry.get("project_id") for entry in (current or {}).get("charter", {}).get("projects", ())]
        if pinned != [project.project_id]:
            raise PanelRouteError(409, "error.rejected", "campaign_multi_project")


def _store_error(exc: StoreError, roots: tuple[str, ...]) -> PanelRouteError:
    if isinstance(exc, FencingTokenError):
        return PanelRouteError(409, "error.rejected", "stale_claim", safe_detail(str(exc), roots=roots))
    if isinstance(exc, ProjectIdentityError):
        return PanelRouteError(409, "error.invalid_project", "campaign_project_changed")
    if str(exc) == "Campaign not found":
        return PanelRouteError(404, "error.page_missing", "campaign_missing")
    return PanelRouteError(409, "error.rejected", "campaign_rejected", safe_detail(str(exc), roots=roots))


def _show(engine: Any, project: Any, campaign_id: str, *, after: int = 0, limit: int = JOURNAL_LIMIT,
          ) -> dict[str, Any]:
    try:
        identifier(campaign_id, "campaign ID")
    except ValueError as exc:
        raise PanelRouteError(400, "error.rejected", "invalid_campaign_id") from exc
    roots = project_roots(project, engine.paths.state_dir)
    with engine.store.read_transaction() as conn:
        scope = _scope(conn, campaign_id) if has_campaign_holders(conn) else []
    if not scope:
        raise PanelRouteError(404, "error.page_missing", "campaign_missing")
    if project.project_id not in scope:
        # Never reveal a campaign that is not bound to the requesting project.
        raise PanelRouteError(404, "error.page_missing", "campaign_missing")
    _single_project(project, scope)
    try:
        shown = _service(engine, project).show(campaign_id, after=after, limit=limit)
    except StoreError as exc:
        raise _store_error(exc, roots) from exc
    except ValueError as exc:
        raise PanelRouteError(400, "error.rejected", "invalid_query", safe_detail(str(exc), roots=roots)) from exc
    _single_project(project, scope, shown)
    return shown


def campaign_view(shown: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    expires = datetime.fromisoformat(shown["expires_at"])
    journal = shown.get("journal", [])
    return {
        "campaign_id": shown["campaign_id"], "scope": "single_project",
        "owner": shown["owner"], "profile": shown["profile"], "fence": shown["fence"],
        "charter_version": shown["charter_version"], "lease_seconds": shown["lease_seconds"],
        "expires_at": shown["expires_at"], "lease_live": expires > now,
        "offer_sequence": shown.get("offer_sequence"),
        "charters": shown.get("charters", []),
        "journal": journal,
        "next_after": journal[-1]["sequence"] if journal else None,
        "tracked_tasks": shown.get("tracked_tasks", []),
    }


def list_campaigns(engine: Any, project: Any) -> dict[str, Any]:
    roots = project_roots(project, engine.paths.state_dir)
    rows, campaigns = _campaigns(engine.store, project), []
    for campaign_id, scope in rows[:LIST_LIMIT]:
        if scope != [project.project_id]:
            campaigns.append({"campaign_id": campaign_id, "scope": "multi_project", "project_count": len(scope),
                              "detail_available": False})
            continue
        try:
            view = campaign_view(_show(engine, project, campaign_id, limit=1))
        except PanelRouteError as exc:
            campaigns.append({"campaign_id": campaign_id, "scope": "unavailable", "detail_available": False,
                              "code": exc.code})
            continue
        campaigns.append({key: view[key] for key in (
            "campaign_id", "scope", "owner", "profile", "fence", "charter_version", "expires_at", "lease_live",
            "offer_sequence",
        )} | {"detail_available": True})
    return scrub({"project_id": project.project_id, "campaigns": campaigns,
                  "truncated": len(rows) > LIST_LIMIT}, roots=roots)


def _cursor(query: dict[str, str], name: str, default: int, maximum: int) -> int:
    raw = query.get(name)
    if raw is None:
        return default
    if not raw.isascii() or not raw.isdigit() or len(raw) > 19:
        raise PanelRouteError(400, "error.json", "invalid_query")
    value = int(raw)
    if value > maximum:
        raise PanelRouteError(400, "error.json", "invalid_query")
    return value


def show_campaign(engine: Any, project: Any, campaign_id: str, query: dict[str, str]) -> dict[str, Any]:
    after = _cursor(query, "after", 0, 2 ** 63 - 1)
    limit = _cursor(query, "limit", JOURNAL_LIMIT, 500)
    if limit < 1:
        raise PanelRouteError(400, "error.json", "invalid_query")
    view = campaign_view(_show(engine, project, campaign_id, after=after, limit=limit))
    return scrub({"project_id": project.project_id, **view},
                 roots=project_roots(project, engine.paths.state_dir))


def _action_fields(action: str) -> tuple[dict[str, type], dict[str, type]]:
    if action in ("renew", "reconcile"):
        return {**_CLAIM, "confirm": bool}, {}
    if action == "checkpoint":
        return ({**_CLAIM, "confirm": bool, "kind": str, "summary": str},
                {"task_id": str, "candidate_sha": str, "evidence": list})
    if action == "withdraw":
        return {**_CLAIM, "confirm": bool, "offer": int}, {}
    if action == "nominate":
        return ({**_CLAIM, "confirm": bool, "target": str, "profile": str, "mode": str, "reason": str,
                 "successor_proof_digest": str}, {})
    if action == "check-takeover":
        return {**_CLAIM, "target": str, "profile": str, "mode": str}, {"offer": int}
    return ({**_CLAIM, "confirm": bool, "target": str, "profile": str, "mode": str, "reason": str},
            {"offer": int})


def campaign_action(engine: Any, project: Any, campaign_id: str, action: str, data: dict[str, Any],
                    ) -> dict[str, Any]:
    """Run one campaign operation as the named coordinator claim."""
    if action not in ACTIONS:
        raise PanelRouteError(404, "error.page_missing", "unknown_action")
    required, optional = _action_fields(action)
    if action not in READ_ONLY_ACTIONS:
        required = {**required, "holder_proof": str}
    require_fields(data, required, optional)
    if action not in READ_ONLY_ACTIONS:
        require_confirm(data)
    if action == "checkpoint" and (data["kind"] not in CHECKPOINT_KINDS or any(
        type(item) is not int for item in data.get("evidence", ())
    )):
        raise PanelRouteError(400, "error.json", "invalid_fields")
    if action in ("check-takeover", "takeover") and data["mode"] not in TAKEOVER_MODES:
        raise PanelRouteError(400, "error.json", "invalid_fields")
    roots = project_roots(project, engine.paths.state_dir)
    current = _show(engine, project, campaign_id, limit=1)
    require_revision(current["charter_version"], data["expected_charter_version"])
    if (current["owner"], current["fence"]) != (data["owner"], data["fence"]):
        raise PanelRouteError(409, "error.rejected", "stale_claim")

    proof = None
    if action not in READ_ONLY_ACTIONS:
        value = data["holder_proof"]
        if len(value) != 2 * HOLDER_PROOF_BYTES or not re.fullmatch(r"[0-9a-f]+", value):
            raise PanelRouteError(400, "error.json", "invalid_fields")
        proof = bytes.fromhex(value)
    service = _service(engine, project, proof=proof)
    claim = {"owner": data["owner"], "fence": data["fence"]}
    try:
        if action == "renew":
            result = service.renew(campaign_id, **claim)
        elif action == "reconcile":
            result = service.reconcile(campaign_id, **claim)
        elif action == "checkpoint":
            result = service.checkpoint(
                campaign_id, **claim, kind=data["kind"], summary=data["summary"], project_id=project.project_id,
                task_id=data.get("task_id"), candidate_sha=data.get("candidate_sha"),
                evidence_sequences=tuple(data.get("evidence", ())),
            )
        elif action == "withdraw":
            result = service.withdraw(campaign_id, **claim, offer=data["offer"])
        elif action == "nominate":
            result = service.nominate(campaign_id, **claim, target=data["target"], profile=data["profile"],
                                      mode=data["mode"], reason=data["reason"],
                                      successor_proof_digest=data["successor_proof_digest"], confirm=True)
        elif action == "check-takeover":
            result = service.check_takeover(campaign_id, **claim, target=data["target"], profile=data["profile"],
                                            mode=data["mode"], offer=data.get("offer"))
        else:
            result = service.takeover(campaign_id, **claim, target=data["target"], profile=data["profile"],
                                      mode=data["mode"], reason=data["reason"], offer=data.get("offer"),
                                      confirm=True)
    except StoreError as exc:
        raise _store_error(exc, roots) from exc
    except ValueError as exc:
        raise PanelRouteError(400, "error.rejected", "campaign_invalid", safe_detail(str(exc), roots=roots)) from exc
    return scrub({"project_id": project.project_id, "campaign_id": campaign_id, "action": action,
                  "result": result}, roots=roots)
