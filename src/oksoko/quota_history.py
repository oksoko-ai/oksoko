"""Quota history contains normalized metadata only, never an adapter response."""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timezone
from typing import Any

from oksoko.models import QuotaSnapshot, parse_iso
from oksoko.security import redact_secrets


def _label(value):
    return redact_secrets(value)[:120] if isinstance(value, str) else None


def _time(value):
    stamp = parse_iso(value)
    return stamp.isoformat() if stamp else None


def _pct(value):
    return value if type(value) in (float, int) and 0 <= value <= 100 and math.isfinite(value) else None


def quota_evidence(snapshot: QuotaSnapshot | None) -> dict[str, Any] | None:
    """Keep only comparison fields. A binding change invalidates even a stable pool label."""
    if snapshot is None:
        return None
    binding = json.dumps([snapshot.account_scope, snapshot.seat_scope], separators=(",", ":"))
    return {
        "provider": _label(snapshot.provider),
        "pool": _label(snapshot.effective_quota_pool),
        "profile": _label(snapshot.auth_profile),
        "model_scope": _label(snapshot.model_scope),
        "binding": hashlib.sha256(binding.encode()).hexdigest(),
        "observed_at": _time(snapshot.observed_at),
        "source": _label(snapshot.source),
        "ttl_seconds": snapshot.ttl_seconds,
        "fresh_until": _time(snapshot.fresh_until),
        "availability": snapshot.availability.value,
        "windows": [{"name": _label(w.name), "remaining_pct": _pct(w.remaining_pct),
                     "reset_at": _time(w.reset_at), "invalid_reset": bool(w.reset_at and not _time(w.reset_at))}
                    for w in snapshot.windows],
    }


def parse_quota_evidence(raw: str) -> dict[str, Any]:
    """Validate a stored observation before it can participate in comparisons."""
    evidence = json.loads(raw)
    if not isinstance(evidence, dict):
        raise ValueError("Invalid quota observation")
    labels = ("provider", "pool", "profile", "model_scope", "binding", "source", "observed_at", "fresh_until")
    windows = evidence.get("windows")
    ttl = evidence.get("ttl_seconds", 0)
    if (not isinstance(evidence.get("availability"), str)
            or any(not isinstance(evidence.get(key), (str, type(None))) for key in labels)
            or type(ttl) is not int or ttl < 0 or not isinstance(windows, list)):
        raise ValueError("Invalid quota observation")
    for window in windows:
        if (not isinstance(window, dict)
                or not {"name", "remaining_pct", "reset_at", "invalid_reset"} <= window.keys()
                or not isinstance(window["name"], (str, type(None)))
                or not isinstance(window["reset_at"], (str, type(None)))
                or type(window["invalid_reset"]) is not bool
                or (window["remaining_pct"] is not None and _pct(window["remaining_pct"]) is None)):
            raise ValueError("Invalid quota window")
    return evidence


def _fresh(evidence, at):
    observed = parse_iso(evidence.get("observed_at"))
    if not observed or observed > at or evidence.get("source") == "claude_statusline:stale":
        return False
    deadline = parse_iso(evidence.get("fresh_until"))
    if deadline and evidence.get("source") == "claude_statusline":
        return at <= deadline
    return (at - observed).total_seconds() <= evidence.get("ttl_seconds", 0)


def compare_snapshots(before, after, *, now=None, started=None):
    """Compare matching windows at capture time, even when history is read months later."""
    left = quota_evidence(before) if isinstance(before, QuotaSnapshot) else before
    right = quota_evidence(after) if isinstance(after, QuotaSnapshot) else after
    end = now or datetime.now(timezone.utc)
    start = started or end
    signals = []
    if not left or not right:
        return {"changes": [], "signals": ["missing"]}
    if not _fresh(left, start):
        signals.append("before_stale")
    if not _fresh(right, end):
        signals.append("after_stale")
    if any(point["availability"] not in ("available", "limited", "exhausted") for point in (left, right)):
        signals.append("unavailable")
    if not left.get("pool") or left["pool"] != right.get("pool"):
        signals.append("pool_changed")
    if left.get("source") != right.get("source"):
        signals.append("source_changed")
    if any(left.get(k) != right.get(k) for k in ("provider", "profile", "model_scope", "binding")):
        signals.append("scope_changed")
    first, last = parse_iso(left.get("observed_at")), parse_iso(right.get("observed_at"))
    if end < start or (first and last and last < first):
        signals.append("clock_skew")
    if last and ((started and last < started) or first == last):
        signals.append("no_new_observation")
    a = {w["name"]: w for w in left["windows"]}
    b = {w["name"]: w for w in right["windows"]}
    if len(a) != len(left["windows"]) or len(b) != len(right["windows"]):
        signals.append("ambiguous_window")
    if not a or not b:
        signals.append("window_missing")
    comparable = not signals
    changes = []
    for name in sorted(a.keys() | b.keys(), key=str):
        if name not in a or name not in b:
            signals.append("window_missing")
            continue
        old, new = a[name], b[name]
        reset = parse_iso(old["reset_at"])
        x, y = old["remaining_pct"], new["remaining_pct"]
        if (old["reset_at"] != new["reset_at"] or old["invalid_reset"] or new["invalid_reset"]
                or (reset and end >= reset) or (x is not None and y is not None and y > x)):
            signals.append("reset")
        elif x is None or y is None:
            signals.append("percentage_missing")
        elif comparable:
            changes.append(dict(window=name, before_pct=x, after_pct=y, delta_pp=round(y - x, 6),
                                decrease_pp=round(x - y, 6)))
    if any(change["delta_pp"] != 0 for change in changes):
        signals.append("external_or_shared_pool_change")
    return {"changes": changes, "signals": list(dict.fromkeys(signals))}


def _interval_signals(events):
    """Catch window discontinuities between the per-attempt comparisons."""
    points = []
    for event in events:
        for name in ("before", "after"):
            point = event[name]
            if point and (observed := parse_iso(point.get("observed_at"))):
                points.append((observed, point["windows"]))
    points.sort(key=lambda item: item[0])
    previous = {}
    ambiguous = set()
    resets = set()
    missing = set()
    for observed, windows in points:
        for window in windows:
            name = window["name"]
            value, reset = window["remaining_pct"], window["reset_at"]
            if value is None:
                missing.add(name)
                continue
            count = 0
            if name in previous:
                old_at, old_value, old_reset, count = previous[name]
                if observed == old_at and (value, reset) != (old_value, old_reset):
                    ambiguous.add(name)
                elif reset != old_reset or (value is not None and old_value is not None and value > old_value):
                    resets.add(name)
            previous[name] = observed, value, reset, count + 1
    missing.update(name for name, (_, _, _, count) in previous.items() if count != len(points))
    signals = {"window_missing"} if missing else set()
    if ambiguous - missing:
        signals.add("ambiguous_window")
    if resets - missing:
        signals.add("reset")
    return signals, missing


def aggregate_measurements(rows):
    """One outer interval per pool. Never add child, retry or overlapping deltas."""
    groups = {}
    for row in rows:
        groups.setdefault(row["quota_pool"], {})[row["attempt_id"]] = row
    pools = []
    for pool, group in groups.items():
        events = list(group.values())
        first = min(events, key=lambda r: r["started_at"])
        last = max(events, key=lambda r: r["finished_at"] or "")
        signals = {s for row in events for s in row["comparison"]["signals"]}
        result = {"changes": [], "signals": []}
        if not _compatible(events):
            signals.add("incompatible_scope")
        comparable_signals = {"external_or_shared_pool_change", "window_missing"}
        if len(events) > 1:
            comparable_signals.add("percentage_missing")
        if pool and not signals.difference(comparable_signals):
            missing = set()
            if len(events) > 1:
                interval_signals, missing = _interval_signals(events)
                signals.update(interval_signals)
            if not signals.difference(comparable_signals):
                before, after = first["before"], last["after"]
                if missing:
                    before, after = (
                        dict(point, windows=[window for window in point["windows"] if window["name"] not in missing])
                        for point in (before, after)
                    )
                result = compare_snapshots(before, after, started=parse_iso(first["started_at"]),
                                           now=parse_iso(last["finished_at"]))
        pools.append(dict(quota_pool=pool, attempt_count=len(events), changes=result["changes"],
                          signals=sorted(signals.union(result["signals"]))))
    return {"pools": pools}


_DIMENSIONS = ("project", "provider", "profile", "model", "pool")
_OUTCOMES = ("succeeded", "failed", "canceled", "exception", "interrupted", "running")


def _text(value):
    return _label(value) or "unknown" if isinstance(value, str) and value.strip() else "unknown"


def _model(row):
    # Snapshot scope describes the quota window, which may cover several models.
    return _text(row.get("attempt_model"))


def _dimension_key(row, dimension):
    if dimension == "project":
        return _text(row.get("project_id"))
    if dimension == "provider":
        return _text(row.get("provider"))
    if dimension == "profile":
        return _text(row.get("profile_id"))
    if dimension == "pool":
        return _text(row.get("quota_pool"))
    return _model(row)


def _compatible(rows):
    """A group's outer interval is usable only when every observation shares one scope."""
    scope_fields = ("provider", "pool", "profile", "model_scope", "binding", "source")
    scopes = set()
    for row in rows:
        for point in (row.get("before"), row.get("after")):
            if not point:
                continue
            scopes.add(tuple(point.get(field) for field in scope_fields))
    return len(scopes) <= 1


def breakdown_measurements(rows, *, pool_intervals=None):
    """Summaries by project, provider, profile, model and pool.

    Attempt IDs are unique inside each group and groups are never summed against each other, so a
    shared pool observed through several dimensions is never double counted. Quota changes come only
    from one outer interval per pool and fail closed (empty changes plus signals) when scope is
    unknown, mixed, reset or incomplete.
    """
    unique = {row["attempt_id"]: row for row in rows}
    result = {}
    for dimension in _DIMENSIONS:
        groups = {}
        for row in unique.values():
            groups.setdefault(_dimension_key(row, dimension), []).append(row)
        entries = []
        for key in sorted(groups):
            group = groups[key]
            outcomes = {name: 0 for name in _OUTCOMES}
            for row in group:
                name = row.get("outcome")
                outcomes[name if name in outcomes else "unknown"] = outcomes.get(
                    name if name in outcomes else "unknown", 0) + 1
            signals = {"unknown_" + dimension} if key == "unknown" else set()
            if pool_intervals is not None and len(group) == len(unique):
                intervals = pool_intervals
            else:
                intervals = aggregate_measurements(group)["pools"]
            if any("incompatible_scope" in interval["signals"] for interval in intervals):
                signals.add("incompatible_scope")
            if dimension != "pool" and any(not r.get("quota_pool") for r in group):
                signals.add("unknown_pool")
            entries.append({
                "key": key,
                "attempt_count": len(group),
                "attempt_ids": sorted(r["attempt_id"] for r in group),
                "outcomes": {k: v for k, v in outcomes.items() if v},
                "missing_before": sum(1 for r in group if not r.get("before")),
                "missing_after": sum(1 for r in group if not r.get("after")),
                "incomplete": sum(1 for r in group if r.get("outcome") in (None, "running", "interrupted")),
                "signals": sorted(signals),
                "intervals": intervals,
            })
        result[dimension] = entries
    return result
