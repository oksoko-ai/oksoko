"""Read-only handoff cards derived from the task journal."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

from oksoko.models import QuotaSnapshot, parse_iso


def reset_timing(snapshot: QuotaSnapshot | None) -> dict[str, str | None]:
    """Record reset provenance at handoff time, before observations can change."""
    now = datetime.now(timezone.utc)
    if snapshot and snapshot.is_fresh(now):
        reset = snapshot.earliest_reset_at(after=now)
        if reset:
            # A runtime backoff or relative retry hint is not a provider reset timestamp.
            estimated = snapshot.source == "runtime_error_signal" or "estimat" in snapshot.source.lower()
            return {"reset_at": reset.isoformat(), "reset_timing_source": "estimated" if estimated else "observed"}
    return {"reset_at": None, "reset_timing_source": "unknown"}


def handoff_measurements(metadata: dict[str, Any]) -> dict[str, Any]:
    """Retain explicitly reported token counts and USD amounts, including zero."""
    tokens, cost = metadata.get("usage_tokens"), metadata.get("cost_usd")
    valid_cost = (type(cost) is int and 0 <= cost < 2**60
                  or type(cost) is float and math.isfinite(cost) and cost >= 0)
    return {"usage": tokens if type(tokens) is int and 0 <= tokens < 2**60 else None,
            "cost": cost if valid_cost else None}


def handoff_cards(
    events: list[dict[str, Any]], attempts: list[dict[str, Any]], checkpoints: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Serialize automatic task transfers, including sparse legacy journal records."""
    by_attempt = {attempt["attempt_id"]: attempt for attempt in attempts}
    by_checkpoint = {checkpoint["checkpoint_id"]: checkpoint for checkpoint in checkpoints
                     if not checkpoint["pending_publication"]}
    latest_attempt: dict[tuple[str, str], dict[str, Any]] = {}
    latest_checkpoint: dict[str, dict[str, Any]] = {}
    cards = []
    for event in events:
        payload = event["payload"]
        if not isinstance(payload, dict):
            continue
        session = event["session_id"]
        event_type = event["event_type"]
        if event_type == "attempt.started":
            attempt_id = payload.get("attempt_id")
            attempt = by_attempt.get(attempt_id) if isinstance(attempt_id, str) else None
            if attempt:
                latest_attempt[session, attempt["provider"]] = attempt
        elif event_type in ("checkpoint.saved", "checkpoint.recovered"):
            checkpoint_id = payload.get("checkpoint_id")
            checkpoint = by_checkpoint.get(checkpoint_id) if isinstance(checkpoint_id, str) else None
            if checkpoint:
                latest_checkpoint[session] = checkpoint
        elif event_type in ("failover.worker_subtask", "lease.transferred"):
            worker = event_type == "failover.worker_subtask"
            stopped = payload.get("from" if worker else "from_provider")
            successor = payload.get("to" if worker else "to_provider")
            if not isinstance(stopped, str) or not isinstance(successor, str):
                continue
            from_session = session if worker else payload.get("from_session")
            if not isinstance(from_session, str):
                from_session = None
            attempt = latest_attempt.get((from_session, stopped), {})
            stop_reason = payload.get("stop_reason") or (attempt.get("error_kind") if worker else payload.get("reason"))
            qualification = payload.get("qualification_reason") or (payload.get("reason") if worker else None)
            checkpoint_id = payload.get("checkpoint_id")
            checkpoint = latest_checkpoint.get(from_session)
            if checkpoint and not worker and not checkpoint_id:
                # Older director transfers record the routing reason on the sending checkpoint.
                summary = checkpoint["summary"]
                if (summary.startswith(f"Provider {stopped} stopped (")
                        and summary.endswith(f"Transferring to {successor}.")):
                    checkpoint_id = checkpoint["checkpoint_id"]
                    qualification = qualification or next(iter(checkpoint["decisions"]), None)
                elif summary == f"Proactive handover prepared from {stopped} to {successor}.":
                    checkpoint_id = checkpoint["checkpoint_id"]
            reset_at = payload.get("reset_at")
            source = payload.get("reset_timing_source")
            if source not in ("observed", "estimated") or parse_iso(reset_at) is None:
                reset_at, source = None, "unknown"
            cards.append({
                "task_id": event["task_id"], "event_id": event["event_id"], "timestamp": event["created_at"],
                "stopped_provider": stopped, "successor_provider": successor,
                "stop_reason": stop_reason if stop_reason != "none" else None,
                "qualification_reason": qualification, "checkpoint_id": checkpoint_id,
                "reset_timing_source": source, "reset_at": reset_at,
                **handoff_measurements({"usage_tokens": payload.get("usage"), "cost_usd": payload.get("cost")}),
            })
    return cards
