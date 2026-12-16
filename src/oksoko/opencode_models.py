"""Local evidence and selection for OpenCode's live free-model catalog."""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any

from oksoko.platform import get_platform
from oksoko.security import redact_secrets

_FREE_MODEL = re.compile(r"opencode/[A-Za-z0-9][A-Za-z0-9._-]{0,113}-free")
_CATEGORIES = {"analysis:" + label for label in ("comparison", "summary", "review", "analysis")}
_ROLES = {"director", "worker", "council"}
_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\+00:00")
_MAX_OUTCOMES = 512
_MAX_BYTES = 192 * 1024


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
        if row["category"] == category and row["role"] == role:
            (successes if row["ok"] else failures)[row["model"]] += 1

    def key(model: str) -> tuple[int, Fraction, int, str]:
        passed, failed = successes[model], failures[model]
        if passed:
            return (0, -Fraction(passed, passed + failed), -passed, model)
        return (2 if failed else 1, Fraction(0), 0, model)

    return tuple(sorted({model for model in models if is_free_model(model)}, key=key))


def _valid_outcome(row: object) -> bool:
    if not isinstance(row, dict) or row.keys() != {"model", "category", "role", "ok", "timestamp", "duration_ms"}:
        return False
    return (
        is_free_model(row["model"])
        and isinstance(row["category"], str) and row["category"] in _CATEGORIES
        and isinstance(row["role"], str) and row["role"] in _ROLES
        and type(row["ok"]) is bool
        and type(row["duration_ms"]) is int and 0 <= row["duration_ms"] <= 2**31 - 1
        and isinstance(row["timestamp"], str) and bool(_TIMESTAMP.fullmatch(row["timestamp"]))
    )


class OpenCodeModelHistory:
    """Keep bounded, private outcomes. Unreadable state is advisory and fails closed."""

    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / "opencode-model-history.json"

    def _check_directory(self) -> None:
        platform = get_platform()
        directory = self.path.parent
        info = platform.lstat(directory)
        if (not stat.S_ISDIR(info.st_mode) or not platform.verify_owned_path(directory, info)
                or (platform.os_family != "windows" and info.st_mode & 0o022)):
            raise OSError("Unsafe OpenCode history directory")

    @staticmethod
    def _check_file(path: Path, info: os.stat_result) -> None:
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not get_platform().verify_private_path(path, info, 0o600)):
            raise OSError("Unsafe OpenCode history file")

    def _read(self) -> list[dict[str, Any]]:
        platform = get_platform()
        try:
            self._check_file(self.path, platform.lstat(self.path))
            fd = platform.open_nofollow(self.path, os.O_RDONLY, nonblocking=True)
        except FileNotFoundError:
            return []
        with os.fdopen(fd, "rb") as source:
            self._check_file(self.path, os.fstat(source.fileno()))
            content = source.read(_MAX_BYTES + 1)
        if len(content) > _MAX_BYTES:
            return []
        try:
            rows = json.loads(content)
        except (ValueError, RecursionError):
            return []
        if not isinstance(rows, list) or not all(_valid_outcome(row) for row in rows):
            return []
        return rows[-_MAX_OUTCOMES:]

    def read(self) -> list[dict[str, Any]]:
        try:
            self._check_directory()
            return self._read()
        except (OSError, ValueError):
            return []

    def record(self, model: str, category: str, role: str, *, ok: bool, duration_seconds: float) -> None:
        row = {
            "model": model, "category": category, "role": role, "ok": ok,
            "duration_ms": round(duration_seconds * 1000),
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        if not _valid_outcome(row):
            raise ValueError("Invalid OpenCode outcome")
        self._check_directory()
        platform = get_platform()
        lock_path = self.path.with_suffix(".lock")
        fd = platform.open_nofollow(lock_path, os.O_RDWR | os.O_CREAT, nonblocking=True)
        with os.fdopen(fd, "r+b") as lock:
            self._check_file(lock_path, os.fstat(lock.fileno()))
            platform.lock_file(lock)
            try:
                rows = self._read()
                rows.append(row)
                self._replace(rows[-_MAX_OUTCOMES:])
            finally:
                platform.unlock_file(lock)

    def _replace(self, rows: list[dict[str, Any]]) -> None:
        platform = get_platform()
        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=".opencode-history-")
        temp = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as target:
                json.dump(rows, target, separators=(",", ":"))
                target.flush()
                os.fsync(target.fileno())
            if platform.os_family == "windows":
                platform.verified_acl(temp)
            self._check_file(temp, platform.lstat(temp))
            os.replace(temp, self.path)
        finally:
            temp.unlink(missing_ok=True)
