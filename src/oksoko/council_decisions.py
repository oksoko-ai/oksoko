"""Line-oriented decision parsing for council reviews."""

import json
import re


_KINDS = ("DISSENT", "CHANGED")
_LEGACY_KIND = re.compile(
    r"^(?:[-+*]\s+|\d+\.\s+)?(?P<marker>\*\*|__)?(?P<kind>DISSENT|CHANGED)(?=\s|:|\*\*|__|$)"
)
_REPORT_ID = re.compile(r"r1-[1-9][0-9]*")
_CITATION = r"r1-[1-9][0-9]*(?::F-[0-9]+(?:~[0-9]+)?|\s*\(F-[0-9]+(?:~[0-9]+)?\))?"
_SEPARATOR = r"(?:\s*[,;/&+|]\s*(?:(?:and|ve)\s+)?|\s+(?:(?:and|ve)\s+)?)"
_LEGACY_BODY = re.compile(
    rf"^(?P<type_close>\*\*|__)?\s*(?P<refs>{_CITATION}(?:{_SEPARATOR}{_CITATION})*)"
    r"\s*(?P<refs_close>\*\*|__)?\s*:(?P<rationale>.*)$"
)
_JSON_KIND = re.compile(r'"type"\s*:\s*"(?:DISSENT|CHANGED)\b')


def object_pairs(line):
    """Read a JSON object without silently discarding duplicate keys."""
    try:
        value = json.loads(line, object_pairs_hook=tuple)
        if isinstance(value, tuple):
            # Escaped lone surrogates cannot be persisted in a UTF-8 summary.
            json.dumps(value, ensure_ascii=False).encode("utf-8")
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, tuple) else None


def review_decision(line, accessible):
    """Return a validated decision or an issue for an explicit R2 decision line."""
    line = line.strip()
    if line.startswith("{"):
        pairs = object_pairs(line)
        fields = dict(pairs or ())
        kind = fields.get("type")
        has_type = any(key == "type" and value in _KINDS for key, value in pairs or ())
        if not has_type and not {"sources", "rationale"} <= fields.keys() and not (
            pairs is None and _JSON_KIND.search(line)
        ):
            return None
        if pairs is None:
            return {"reason": "malformed_json"}
        if len(fields) != len(pairs):
            return {"reason": "duplicate_fields"}
        if kind not in _KINDS:
            return {"reason": "invalid_type"}
        sources, rationale = fields.get("sources"), fields.get("rationale")
    elif match := _LEGACY_KIND.match(line):
        kind = match["kind"]
        body = _LEGACY_BODY.fullmatch(line[match.end():])
        if body is None:
            return {"reason": "invalid_legacy_format"}
        sources, rationale = _REPORT_ID.findall(body["refs"]), body["rationale"]
        if match["marker"] and not (body["type_close"] or body["refs_close"]):
            rationale = rationale.removeprefix(match["marker"])
    else:
        return None

    if not isinstance(sources, list) or not sources or any(
        not isinstance(source, str) or not _REPORT_ID.fullmatch(source) for source in sources
    ):
        return {"reason": "invalid_sources"}
    sources = list(dict.fromkeys(sources))
    if any(source not in accessible for source in sources):
        return {"reason": "unknown_source", "sources": sources}
    if not isinstance(rationale, str) or not rationale.strip():
        return {"reason": "missing_rationale", "sources": sources}
    return {"type": kind.lower(), "sources": sources, "rationale": rationale.strip()}
