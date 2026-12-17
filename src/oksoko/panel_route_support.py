"""Shared helpers for the project-bound v0.7.6 panel routes.

The route modules never import ``oksoko.web``. They raise :class:`PanelRouteError`,
which the panel handler turns into a localized JSON error with a stable ``code``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from oksoko.security import redact_data, redact_secrets

# /api/projects/<project>/<area>[/<id>[/<sub>[/<id>[/<action>]]]]
PROJECT_ROUTE_PATH = re.compile(
    r"/api/projects/([^/]+)/(quota-history|councils|campaigns|receipts)((?:/[^/]+){0,4})"
)
# Keys whose values are local filesystem locations. They are dropped from every response.
PATH_KEYS = frozenset({
    "path", "paths", "canonical_path", "repo_path", "directory", "working_dir", "cwd", "worktree",
    "worktree_path", "state_dir", "logs_dir", "file", "receipt_path", "spool_path",
})
DETAIL_CHARS = 240


class PanelRouteError(Exception):
    """A rejected panel route request. ``key`` is an existing panel i18n key."""

    def __init__(self, status: int, key: str, code: str, detail: str | None = None) -> None:
        super().__init__(key)
        self.status = status
        self.key = key
        self.code = code
        self.detail = safe_detail(detail) if detail else None


def safe_detail(text: object, *, roots: tuple[str, ...] = ()) -> str | None:
    """Return a short single-line diagnostic without secrets or local paths."""
    if not isinstance(text, str):
        return None
    clean = redact_secrets(text)
    for root in roots:
        if root:
            clean = clean.replace(root, "[PATH]")
    clean = re.sub(r"(?:[A-Za-z]:)?[\\/][^\s'\"]*[\\/][^\s'\"]*", "[PATH]", clean)
    clean = " ".join(clean.split())[:DETAIL_CHARS]
    return clean if clean and clean.isprintable() else None


def scrub(value: Any, *, roots: tuple[str, ...] = ()) -> Any:
    """Redact secrets, drop path fields, and mask any remaining known local roots."""
    def clean(item: Any) -> Any:
        if isinstance(item, dict):
            return {key: clean(child) for key, child in item.items() if key not in PATH_KEYS}
        if isinstance(item, list):
            return [clean(child) for child in item]
        if isinstance(item, tuple):
            return [clean(child) for child in item]
        if isinstance(item, str):
            for root in roots:
                if root and root in item:
                    item = item.replace(root, "[PATH]")
            return item
        return item

    return clean(redact_data(value))


def project_roots(project: Any, *extra: Path | str | None) -> tuple[str, ...]:
    """Local roots that must never appear in a response, longest first."""
    roots = {str(project.canonical_path)}
    for item in extra:
        if item:
            roots.add(str(item))
    return tuple(sorted((root for root in roots if len(root) > 1), key=len, reverse=True))


def segments(rest: str) -> list[str]:
    from urllib.parse import unquote

    parts = [unquote(part) for part in rest.split("/") if part]
    if any(not part or "/" in part or "\x00" in part for part in parts):
        raise PanelRouteError(400, "error.rejected", "invalid_path")
    return parts


def require_fields(data: dict[str, Any], required: dict[str, type], optional: dict[str, type] | None = None,
                   ) -> dict[str, Any]:
    """Strict body validation: exact key set and exact JSON types (``bool`` is not ``int``)."""
    optional = optional or {}
    fields = {**required, **optional}
    if (not required.keys() <= data.keys() <= fields.keys()
            or any(type(value) is not fields[key] for key, value in data.items())):
        raise PanelRouteError(400, "error.json", "invalid_fields")
    return data


def require_confirm(data: dict[str, Any]) -> None:
    if data.get("confirm") is not True:
        raise PanelRouteError(400, "error.rejected", "confirmation_required")


def require_revision(current: object, expected: object, *, code: str = "stale_revision") -> None:
    """Refuse an operator action prepared against an older revision."""
    if type(expected) is not int or expected < 0:
        raise PanelRouteError(400, "error.json", "invalid_fields")
    if current != expected:
        raise PanelRouteError(409, "error.rejected", code)
