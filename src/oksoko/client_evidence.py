"""Bounded client observations and model comparison for attempt evidence."""

import re

from oksoko.security import sanitize_persisted_text

_CLAUDE_ID = re.compile(r"claude-(?:[0-9]+(?:-[0-9]+)*-)?(haiku|sonnet|opus|fable)(?:-[0-9]+(?:-[0-9]+)*)")
_CLAUDE_ALIASES = {"haiku", "sonnet", "opus", "fable"}
_MODEL_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:+-]{0,119}(?:\[1m\])?")
_ACTION_LABEL = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,31}")
_REFUSED_ACTION = "The agent's client refused an action"
_UNREADABLE_ACTION = "The agent's client returned unreadable action-denial information."


def model_label(value: object) -> str | None:
    if isinstance(value, str) and _MODEL_LABEL.fullmatch(value) and sanitize_persisted_text(value) == value:
        return value
    return None


def model_labels(value: object) -> list[str]:
    if not isinstance(value, list) or not 1 <= len(value) <= 8:
        return []
    if any(not model_label(label) or label.lower() in {"unknown", "auto", "default"} for label in value):
        return []
    return sorted(set(value))


def model_matches(selected: object, reported: object) -> bool | None:
    """Return unknown when a Claude alias cannot be resolved against the reported ID."""
    if not isinstance(selected, str) or not isinstance(reported, str):
        return None
    if selected.lower().removesuffix("[1m]") == "default":
        return True
    if selected.lower() in {"unknown", "auto"} or reported.lower() in {"unknown", "auto", "default"}:
        return None
    if selected == reported:
        return True
    expected = selected.lower().removesuffix("[1m]")
    actual = reported.lower().removesuffix("[1m]")
    left, right = _CLAUDE_ID.fullmatch(expected), _CLAUDE_ID.fullmatch(actual)
    if expected in _CLAUDE_ALIASES:
        return expected == right[1] if right else (expected == actual if actual in _CLAUDE_ALIASES else None)
    if actual in _CLAUDE_ALIASES:
        return False if left and left[1] != actual else None
    if left and right:
        if expected == actual:
            return True
        # An undated ID may point at the dated release.
        if (re.sub(r"-[0-9]{8}$", "", expected) == actual
                or re.sub(r"-[0-9]{8}$", "", actual) == expected):
            return None
        return False
    if left or right:
        return None
    return False


def model_match_status(selected: str | None, models: list[str]) -> str:
    matches = [model_matches(selected, actual) for actual in models]
    if True in matches:
        return "match"
    if matches and None not in matches:
        return "mismatch"
    return "unknown"


def reported_models(report: dict) -> list[str]:
    if report.get("model_source") == "modelUsage":
        models = model_labels(report.get("models"))
        return models if report.get("model") == (models[0] if len(models) == 1 else None) else []
    return model_labels([report.get("model")])


def attempt_model_comparison(requested: object, planned: object, report: dict) -> tuple[str, str | None]:
    selected = model_label(requested) or (model_label(planned) if model_label(report.get("passed_model")) else None)
    models = reported_models(report)
    status = model_match_status(selected, models)
    warning = (f"Model mismatch. Selected {selected}. The client reported {', '.join(models)}."
               if status == "mismatch" else None)
    return status, warning


def action_labels(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(
        label for label in value[:3]
        if isinstance(label, str) and _ACTION_LABEL.fullmatch(label) and sanitize_persisted_text(label) == label
    ))


def action_evidence(value: object) -> dict:
    if not isinstance(value, list) or any(not isinstance(entry, dict) for entry in value):
        return {"denied_actions_unreadable": True}
    if not value:
        return {}
    names = []
    for entry in value[:3]:
        for key in ("display_name", "tool_name", "action"):
            if label := action_labels([entry.get(key)]):
                names.extend(label)
                break
    return {"tool_denied": True, "denied_action_names": action_labels(names)}


def client_action_message(report: dict) -> str | None:
    if report.get("tool_denied") is True:
        labels = action_labels(report.get("denied_action_names"))
        names = f" ({', '.join(labels)})" if labels else ""
        return (f"{_REFUSED_ACTION}{names}. Oksoko did not widen permissions. "
                "Review the refused action and any partial changes before deciding how to proceed.")
    if report.get("denied_actions_unreadable") is True:
        return f"{_UNREADABLE_ACTION} Review the result and any changes."
    return None


def client_action_detail(message: str | None) -> str | None:
    if isinstance(message, str) and message.startswith((_REFUSED_ACTION, _UNREADABLE_ACTION)):
        return message
    return None
