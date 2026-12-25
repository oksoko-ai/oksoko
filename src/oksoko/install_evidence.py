"""Remember which provider installations have completed a managed run.

Each record belongs to one profile and one installation: the executable, its helpers and the
package manifest. A replaced file makes another installation, also when the version stays the same.
It needs a record of its own, and no record changes that of another installation or profile. Other
files of an npm package, or the target of a wrapper script, are not part of it. Oksoko never starts
a provider to gather evidence: an ordinary verified run writes it, and an unchanged installation
needs no new run.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from oksoko.adapters.install_fingerprint import InstallIdentity
from oksoko.models import parse_iso, utc_now_iso
from oksoko.private_state import PrivateJsonState
from oksoko.security import redact_secrets

MANAGED_RUN = "managed_run"
SOURCE_READ_RECEIPT = "source_read_receipt"
_CAPABILITIES = frozenset({MANAGED_RUN, SOURCE_READ_RECEIPT})
_KEYS = {"profile", "kind", "digest", "version", "capabilities", "verified_at"}
_MAX_RECORDS = 256
_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")  # As utc_now_iso() writes it.


def _valid(entry: object) -> bool:
    return (
        isinstance(entry, dict) and entry.keys() == _KEYS and isinstance(entry["profile"], str)
        and isinstance(entry["kind"], str) and bool(re.fullmatch(r"[a-z_]{1,40}", entry["kind"]))
        and isinstance(entry["digest"], str) and bool(re.fullmatch(r"[0-9a-f]{64}", entry["digest"]))
        and (entry["version"] is None or isinstance(entry["version"], str) and len(entry["version"]) <= 120)
        and isinstance(entry["verified_at"], str) and bool(_TIMESTAMP.fullmatch(entry["verified_at"]))
        and parse_iso(entry["verified_at"]) is not None
        and isinstance(entry["capabilities"], list) and bool(entry["capabilities"])
        and all(isinstance(item, str) and item in _CAPABILITIES for item in entry["capabilities"])
    )


def _version_label(version: str | None) -> str | None:
    label = redact_secrets(version).strip()[:120] if version else ""
    return label if label.isprintable() and label else None


class InstallEvidence(PrivateJsonState):
    """Advisory records, the last one written at the end. Unreadable content counts as no evidence."""

    # The result of the run waits for this record. The next run can write it again.
    lock_seconds = 0.0
    durable = False

    def __init__(self, state_dir: Path) -> None:
        super().__init__(state_dir / "install-evidence.json")

    def _records(self, directory: int | None) -> list[Any]:
        value = self._load(directory)
        version = value.get("version") if isinstance(value, dict) else None
        if type(version) is not int:
            return []
        if version > 1:
            raise ValueError("A later Oksoko version wrote this evidence")
        if version != 1 or value.keys() != {"version", "records"}:
            return []
        return value["records"] if isinstance(value["records"], list) else []

    def _of(self, profile: str) -> list[dict[str, Any]]:
        try:
            with self._directory() as directory:
                return [entry for entry in self._records(directory) if _valid(entry) and entry["profile"] == profile]
        except (OSError, ValueError):
            return []

    def proven(self, profile: str, identity: InstallIdentity) -> frozenset[str]:
        """Return what this exact installation has shown for the profile."""
        return frozenset(item for entry in self._of(profile) if entry["digest"] == identity.digest
                         for item in entry["capabilities"])

    def record(
        self, profile: str, identity: InstallIdentity, version: str | None, capabilities: Iterable[str],
    ) -> None:
        """Add what a run of this installation has shown."""
        with self._locked() as directory:
            known, others = set(capabilities) & _CAPABILITIES, []
            for entry in self._records(directory):
                if _valid(entry) and (entry["profile"], entry["digest"]) == (profile, identity.digest):
                    known.update(entry["capabilities"])
                else:
                    others.append(entry)
            own = {"profile": profile, "kind": identity.kind, "digest": identity.digest,
                   "version": _version_label(version), "capabilities": sorted(known), "verified_at": utc_now_iso()}
            if not _valid(own):
                raise ValueError("Invalid installation evidence")
            # Records that this version cannot read go first, then the oldest ones.
            others.sort(key=_valid)
            others = others[max(0, len(others) + 1 - _MAX_RECORDS):]
            while others and len(self._encoded({"version": 1, "records": [*others, own]})) > self.max_bytes:
                del others[0]
            self._replace({"version": 1, "records": [*others, own]}, directory)

    def report(
        self, profile: str, identity: InstallIdentity | None, version: str | None, *, layout: str | None = None,
    ) -> dict[str, Any]:
        """Compare the present installation with its record, or else with the last one of this profile.

        ``layout`` is what is known of an installation without an identity. The result names no path.
        """
        report: dict[str, Any] = {
            "layout": identity.kind if identity else layout, "evidence": "none",
            "verified_version": None, "verified_at": None, "proven": [],
        }
        records = self._of(profile) if identity else []
        if not records:
            return report
        entry = next((entry for entry in records if entry["digest"] == identity.digest), records[-1])
        report.update(verified_version=entry["version"], verified_at=entry["verified_at"])
        found = _version_label(version)
        if entry["digest"] == identity.digest:
            report.update(evidence="current", proven=list(entry["capabilities"]))
        elif found is None or entry["version"] is None:
            report["evidence"] = "version_unknown"
        else:
            report["evidence"] = "updated" if entry["version"] != found else "changed_same_version"
        return report
