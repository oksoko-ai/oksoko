"""Local evidence and selection for OpenCode's live free-model catalog."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any

from oksoko.private_state import PrivateJsonState
from oksoko.security import redact_secrets

_FREE_MODEL = re.compile(r"opencode/[A-Za-z0-9][A-Za-z0-9._-]{0,113}-free")
_CATEGORIES = {
    "analysis:" + label for label in (
        "comparison", "summary", "review", "analysis", "schema",
        "documentation", "fix", "test", "report", "feature",
    )
}
_ROLES = {"director", "worker", "council"}
_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\+00:00")
_MAX_OUTCOMES = 512


def is_free_model(value: object) -> bool:
    return isinstance(value, str) and bool(_FREE_MODEL.fullmatch(value)) and redact_secrets(value) == value


def validate_model_pin(value: object) -> str:
    if isinstance(value, str) and (value == "default" or is_free_model(value)):
        return value
    raise ValueError("OpenCode model must be 'default' or an opencode/*-free model")


def rank_free_models(
    models: Iterable[str], history: Iterable[Mapping[str, Any]], category: str, role: str,
) -> tuple[str, ...]:
    """Rank matching successes by pass rate, then success count.

    Untried models come next, followed by models with only failures. Break
    all remaining ties by model ID so identical evidence gives the same order.
    """
    successes: Counter[str] = Counter()
    failures: Counter[str] = Counter()
    for row in history:
        if not row.get("diagnostic_only") and row["category"] == category and row["role"] == role:
            (successes if row["ok"] else failures)[row["model"]] += 1

    def key(model: str) -> tuple[int, Fraction, int, str]:
        passed, failed = successes[model], failures[model]
        if passed:
            return (0, -Fraction(passed, passed + failed), -passed, model)
        return (2 if failed else 1, Fraction(0), 0, model)

    return tuple(sorted({model for model in models if is_free_model(model)}, key=key))


def _valid_outcome(row: object) -> bool:
    if not isinstance(row, dict) or row.keys() - {"diagnostic_only"} != {
        "model", "category", "role", "ok", "timestamp", "duration_ms",
    }:
        return False
    return (
        is_free_model(row["model"])
        and isinstance(row["category"], str) and row["category"] in _CATEGORIES
        and isinstance(row["role"], str) and row["role"] in _ROLES
        and type(row["ok"]) is bool
        and type(row.get("diagnostic_only", False)) is bool
        and type(row["duration_ms"]) is int and 0 <= row["duration_ms"] <= 2**31 - 1
        and isinstance(row["timestamp"], str) and bool(_TIMESTAMP.fullmatch(row["timestamp"]))
    )


class OpenCodeModelHistory(PrivateJsonState):
    """Keep bounded, private outcomes. Unreadable state is advisory and fails closed."""

    def __init__(self, state_dir: Path) -> None:
        super().__init__(state_dir / "opencode-model-history.json")

    def _read(self, directory: int | None) -> list[dict[str, Any]]:
        rows = self._load(directory)
        if not isinstance(rows, list) or not all(_valid_outcome(row) for row in rows):
            return []
        # Older failures did not distinguish infrastructure from answer quality.
        # Keep them visible without treating an unknown cause as a model verdict.
        for row in rows:
            if not row["ok"]:
                row.setdefault("diagnostic_only", True)
        return rows[-_MAX_OUTCOMES:]

    def read(self) -> list[dict[str, Any]]:
        try:
            with self._directory() as directory:
                return self._read(directory)
        except (OSError, ValueError):
            return []

    def record(self, model: str, category: str, role: str, *, ok: bool, duration_seconds: float,
               diagnostic_only: bool = False) -> None:
        row = {
            "model": model, "category": category, "role": role, "ok": ok,
            "duration_ms": round(duration_seconds * 1000),
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            **({"diagnostic_only": diagnostic_only} if not ok else {}),
        }
        if not _valid_outcome(row):
            raise ValueError("Invalid OpenCode outcome")
        with self._locked() as directory:
            rows = self._read(directory)
            rows.append(row)
            self._replace(rows[-_MAX_OUTCOMES:], directory)
