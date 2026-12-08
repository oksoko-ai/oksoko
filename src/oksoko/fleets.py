"""Validation for reusable, explicitly selected agent rosters."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from oksoko.security import redact_secrets

_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}")
_OPTION = r"[a-zA-Z0-9][a-zA-Z0-9_./+-]{0,127}"
_MEMBER = re.compile(rf"(?P<profile>{_NAME.pattern})(?:@(?P<model>{_OPTION})(?::(?P<effort>{_OPTION}))?)?")


@dataclass(frozen=True)
class FleetMember:
    profile: str
    model: str | None = None
    effort: str | None = None


def validate_fleet_name(name: str) -> None:
    if not isinstance(name, str) or not _NAME.fullmatch(name) or redact_secrets(name) != name:
        raise ValueError("Invalid fleet name")


def parse_fleet_member(spec: str) -> FleetMember:
    match = _MEMBER.fullmatch(spec) if isinstance(spec, str) else None
    if match is None or redact_secrets(spec) != spec:
        raise ValueError("Fleet members must use profile, profile@model, or profile@model:effort")
    return FleetMember(**match.groupdict())


def parse_fleet_members(specs: Sequence[str]) -> tuple[FleetMember, ...]:
    if isinstance(specs, (str, bytes)) or not isinstance(specs, Sequence) or not specs:
        raise ValueError("A roster must contain at least one member")
    members = tuple(parse_fleet_member(spec) for spec in specs)
    if len(set(members)) != len(members):
        raise ValueError("A roster cannot contain duplicate member specs")
    return members


def parse_fleets(raw: object) -> dict[str, list[str]]:
    if not isinstance(raw, dict):
        raise ValueError("Config field 'fleets' must be a JSON object")
    for name, specs in raw.items():
        validate_fleet_name(name)
        parse_fleet_members(specs)
    return {name: list(specs) for name, specs in raw.items()}
