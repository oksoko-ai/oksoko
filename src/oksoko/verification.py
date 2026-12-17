"""Explicit, read-only acceptance checks for captured deliverables."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from oksoko.git_utils import DeliverySnapshot, GitError, verify_deliverable_with_digest
from oksoko.models import utc_now_iso

_EMPTY_PATCH_SHA256 = hashlib.sha256(b"").hexdigest()


@dataclass(frozen=True)
class VerificationReport:
    passed: bool
    checks: dict[str, bool]
    manifest_sha256: str | None
    checked_at: str


def check_delivery_acceptance(
    manifest: dict[str, Any], digest: str, *, expected_manifest_sha256: str | None,
    recorded_manifest_sha256: str | None = None,
    expected_touched_paths: Collection[str] = (), test_verdict: bool | None = None,
    require_non_empty: bool = True,
    approved_excluded_paths: Collection[str] = (),
) -> VerificationReport:
    """Check acceptance for a manifest and patch already integrity-checked by Git utilities."""
    checks = {
        "manifest_integrity": True,
        "manifest_digest": (
            isinstance(expected_manifest_sha256, str)
            and re.fullmatch(r"[0-9a-f]{64}", expected_manifest_sha256) is not None
            and digest == expected_manifest_sha256
        ),
        "no_excluded_files": not (manifest.get("skipped_sensitive_files") or manifest.get("ignored_files")),
    }
    if approved_excluded_paths:
        # The combined artifact retains omissions for review. A confirmed selection
        # can proceed while those other paths stay outside the published artifact.
        paths = {entry["path"] for entry in manifest["files"]}
        omitted = set(manifest.get("skipped_sensitive_files", ())) | set(manifest.get("ignored_files", ()))
        checks["no_excluded_files"] = paths.isdisjoint(omitted)
        checks["included_paths"] = paths.issuperset(approved_excluded_paths)
    if require_non_empty:
        checks["non_empty_diff"] = bool(manifest["files"]) and manifest["patch_sha256"] != _EMPTY_PATCH_SHA256
    if recorded_manifest_sha256 is not None:
        checks["recorded_manifest_digest"] = digest == recorded_manifest_sha256
    if expected_touched_paths:
        paths = {entry["path"] for entry in manifest["files"]}
        checks["expected_touched_paths"] = paths.issuperset(expected_touched_paths)
    if test_verdict is not None:
        checks["test_verdict"] = test_verdict is True
    return VerificationReport(all(checks.values()), checks, digest, utc_now_iso())


def verify_deliverable(
    deliverable_dir: Path, *, expected_manifest_sha256: str, expected_touched_paths: Collection[str] = (),
    test_verdict: bool | None = None,
) -> VerificationReport:
    """Verify a captured delivery against a trusted digest and optional acceptance evidence.

    Expected paths are Git checkout-relative. The caller may supply a verdict from
    explicitly run tests for this digest. This helper executes no commands.
    """
    try:
        manifest, digest = verify_deliverable_with_digest(Path(deliverable_dir), snapshot=DeliverySnapshot())
    except (GitError, OSError, ValueError):
        return VerificationReport(False, {"manifest_integrity": False}, None, utc_now_iso())
    return check_delivery_acceptance(
        manifest, digest, expected_manifest_sha256=expected_manifest_sha256,
        expected_touched_paths=expected_touched_paths, test_verdict=test_verdict,
    )
