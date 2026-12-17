"""Validation and canonical encoding for immutable campaign charter versions."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass

from oksoko.models import PermissionScope, scope_allows
from oksoko.security import MAX_PERSISTED_TEXT_CHARS, redact_secrets


def identifier(value: object, label: str) -> str:
    if (not isinstance(value, str) or not re.fullmatch(r"[^\W][\w.:-]{0,127}", value)
            or redact_secrets(value) != value):
        raise ValueError(f"Invalid {label}")
    return value


def campaign_text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} is required")
    clean = redact_secrets(value.strip())
    if len(clean) > MAX_PERSISTED_TEXT_CHARS or "\x00" in clean:
        raise ValueError(f"Invalid or oversized {label}")
    return clean


def commit_sha(value: object, label: str) -> str:
    if (not isinstance(value, str) or not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", value)
            or not value.strip("0")):
        raise ValueError(f"{label} must be a full Git commit SHA")
    return value.lower()


def _branch(value: object) -> str:
    if (not isinstance(value, str) or len(value) > 255 or value in {"HEAD", "@"}
            or value.startswith(("-", "refs/")) or value.endswith(".") or ".." in value or "@{" in value
            or re.search(r"[\x00-\x20\x7f~^:?*\[\\]", value)
            or any(not part or part.startswith(".") or part.endswith(".lock") for part in value.split("/"))
            or redact_secrets(value) != value):
        raise ValueError("Invalid Git branch name")
    return value


def _object(value: object, *, required: set[str], optional: set[str] | None = None) -> dict:
    if not isinstance(value, dict) or not required <= value.keys() <= required | (optional or set()):
        raise ValueError("Invalid charter fields")
    return value


def _list(value: object, label: str) -> list:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{label} must be a nonempty list")
    return value


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


@dataclass(frozen=True)
class CampaignProject:
    project_id: str
    base_sha: str
    branch: str

    @classmethod
    def parse(cls, value: object) -> CampaignProject:
        data = _object(value, required={"project_id", "base_sha", "branch"})
        return cls(identifier(data["project_id"], "project ID"), commit_sha(data["base_sha"], "Base SHA"),
                   _branch(data["branch"]))


@dataclass(frozen=True)
class CampaignAuthority:
    coordinators: tuple[str, ...]
    max_scope: PermissionScope = PermissionScope.READ_ONLY
    allow_quota_takeover: bool = False

    @classmethod
    def parse(cls, value: object) -> CampaignAuthority:
        data = _object(value, required={"coordinators"}, optional={"max_scope", "allow_quota_takeover"})
        profiles = [identifier(profile, "coordinator profile")
                    for profile in _list(data["coordinators"], "Coordinator profiles")]
        if len(set(profiles)) != len(profiles):
            raise ValueError("Duplicate coordinator profile")
        try:
            scope = PermissionScope(data.get("max_scope", PermissionScope.READ_ONLY))
        except ValueError:
            raise ValueError("Invalid campaign permission scope") from None
        quota = data.get("allow_quota_takeover", False)
        if type(quota) is not bool:
            raise ValueError("allow_quota_takeover must be a boolean")
        return cls(tuple(sorted(profiles)), scope, quota)

    def contains(self, other: CampaignAuthority) -> bool:
        return (set(other.coordinators) <= set(self.coordinators)
                and scope_allows(self.max_scope, other.max_scope)
                and (self.allow_quota_takeover or not other.allow_quota_takeover))


@dataclass(frozen=True)
class CampaignCharter:
    goal: str
    scope: str
    acceptance: tuple[str, ...]
    authority: CampaignAuthority
    projects: tuple[CampaignProject, ...]

    @classmethod
    def parse(cls, value: object) -> CampaignCharter:
        data = _object(value, required={"goal", "scope", "acceptance", "authority", "projects"})
        projects = [CampaignProject.parse(project) for project in _list(data["projects"], "Projects")]
        if len({project.project_id for project in projects}) != len(projects):
            raise ValueError("Duplicate campaign project")
        return cls(
            campaign_text(data["goal"], "Campaign goal"), campaign_text(data["scope"], "Campaign scope"),
            tuple(campaign_text(item, "Acceptance criterion") for item in _list(data["acceptance"], "Acceptance")),
            CampaignAuthority.parse(data["authority"]), tuple(sorted(projects, key=lambda project: project.project_id)),
        )

    def encode(self) -> tuple[str, str]:
        payload = canonical_json(asdict(self))
        return payload, hashlib.sha256(payload.encode("ascii")).hexdigest()
