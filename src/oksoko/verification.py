"""Explicit, read-only acceptance and result validation checks."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from oksoko.git_utils import DeliverySnapshot, GitError, verify_deliverable_with_digest
from oksoko.models import utc_now_iso
from oksoko.runner import OUTPUT_TRUNCATION_MARKER
from oksoko.security import MAX_PERSISTED_TEXT_CHARS

_EMPTY_PATCH_SHA256 = hashlib.sha256(b"").hexdigest()
_STORED_CUT_RE = re.compile(r"…\[truncated by Oksoko: ([1-9][0-9]*) chars\]\Z")
_EXPLICIT_TRUNCATION_RE = re.compile(
    r"\[truncated(?:\s*[^\]]*)?\]"
    r"|\.\.\.\s*\(\s*(?:truncated|omitted|elided|more)[^)]*\)"
    r"|\b(?:and|plus)\s+\d+\s+more\s+(?:files?|paths?|items?|entries)\b"
    r"|(?:\.{3}|…)\s*(?:etc\.?|and\s+so\s+on|more\s+files?)\s*$",
    re.IGNORECASE,
)
# Quotes alone can surround an actual cut. Only exempt a complete, standalone
# definition so it cannot hide an omission elsewhere in the answer.
_TRUNCATION_DEFINITION_RE = re.compile(
    r"""the (?:marker|literal|token) ([`'"])\[truncated\]\1 """
    r"(?:indicates|means|denotes|signals) (?:missing text|(?:that )?text is missing)\.",
    re.IGNORECASE,
)
_EXHAUSTIVE_ELLIPSIS_RE = re.compile(
    r"(?m)^\s*(?:[-*+]|\d+[.)])?\s*(?:\.{3}|…)\s*$"
    r"|(?:\.{3}|…)\s*$"
    r"|(?:\b(?:etc\.?|and\s+so\s+on|ve\s+benzeri|vb\.?|ve\s+daha\s+fazlası))\s*$",
    re.IGNORECASE,
)
_DENIAL_PATTERNS = (
    re.compile(
        r"\b(?:i\s+(?:can(?:'|’)?t|cannot|am\s+unable\s+to|(?:'|’)?m\s+unable\s+to|"
        r"do\s+not\s+have\s+access\s+to|don(?:'|’)?t\s+have\s+access\s+to|"
        r"have\s+no\s+access\s+to|must\s+(?:decline|refuse)|will\s+not)|unable\s+to)\s+"
        r"(?:access|read|inspect|list|open|view|browse|enumerate|complete|fulfill|perform|comply|see)\b"
        r"[^\n.]{0,120}\b(?:files?|folders?|director(?:y|ies)|project|workspace|repo(?:sitory)?|"
        r"filesystem|file\s+system|request|task|contents?|paths?)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:i\s+(?:do\s+not|don(?:'|’)?t)\s+have\s+access\s+to|i\s+have\s+no\s+access\s+to|"
        r"no\s+(?:file\s*system|local\s+file)\s+access)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bas\s+an\s+ai\b[^\n.]{0,120}\b(?:cannot|can(?:'|’)?t|do\s+not\s+have|don(?:'|’)?t\s+have|unable)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:i\s+am\s+sorry|i(?:'|’)?m\s+sorry|sorry)[,!]?\s+(?:but\s+)?i\s+"
        r"(?:cannot|can(?:'|’)?t|am\s+unable|do\s+not\s+have|don(?:'|’)?t\s+have)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"^\s*(?:error:\s*)?(?:access\s+denied|permission\s+denied)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:dosyalara|klasöre|dizine|projeye|çalışma\s+alanına)\s+"
        r"(?:erişemiyorum|ulaşamıyorum|erişimim\s+yok)\b"
        r"|\b(?:dosyaları|klasörü|dizini|projeyi)\s+"
        r"(?:okuyamıyorum|inceleyemiyorum|listeleyemiyorum|göremiyorum|açamıyorum)\b"
        r"|\b(?:bu\s+isteği\s+(?:yerine\s+getiremiyorum|gerçekleştiremiyorum|tamamlayamıyorum)|"
        r"erişim\s+reddedildi|izin\s+reddedildi)\b",
        re.IGNORECASE,
    ),
)
_EN_INVENTORY_VERB_RE = re.compile(
    r"\b(?:list|enumerate|inventory|output|return|show|print|give|provide|report)\b",
    re.IGNORECASE,
)
_EN_EXHAUSTIVE_QUANT_RE = re.compile(
    r"\b(?:all|every|exhaustive|complete|full|entire)\b",
    re.IGNORECASE,
)
_EN_FILE_TARGET_RE = re.compile(
    r"\b(?:files?|file\s*paths?|relative\s+paths?|file\s+inventory|inventory\s+of\s+(?:all\s+)?files?)\b",
    re.IGNORECASE,
)
_EN_FILTER_QUALIFIER_RE = re.compile(
    r"\b(?:matching|containing|that\s+(?:contain|import|mention|have|use|reference)|"
    r"with\s+(?:todo|fixme|errors?|bugs?|issues?)|only\s+\*?\.[a-z0-9]+|"
    r"modified|changed|unused|todos?|bugs?|errors?|issues?|functions?|classes?|imports?)\b",
    re.IGNORECASE,
)
_TR_INVENTORY_VERB_RE = re.compile(
    r"\b(?:listele\w*|sırala\w*|döküm\w*|envanter\w*|ver\w*|göster\w*|yazdır\w*|çıkar\w*)\b",
    re.IGNORECASE,
)
_TR_EXHAUSTIVE_QUANT_RE = re.compile(
    r"\b(?:tüm|bütün|her|eksiksiz|tam)\b",
    re.IGNORECASE,
)
_TR_FILE_TARGET_RE = re.compile(
    r"\b(?:dosya\w*|dosya\s+yol\w*|göreli\s+yol\w*)\b",
    re.IGNORECASE,
)
_TR_FILTER_QUALIFIER_RE = re.compile(
    r"\b(?:içeren|yalnızca|sadece|değişen|hatalı|kullanılmayan)\b",
    re.IGNORECASE,
)
_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s*")
_INLINE_PATH_RE = re.compile(r"`[^`]+`|[^\s,`]+(?:/[^\s,`]+|\.\w+)")


@dataclass(frozen=True)
class ResultValidationReport:
    passed: bool
    category: str
    reason: str | None
    checks: tuple[dict[str, Any], ...]
    expected_paths: tuple[str, ...] = ()
    observed_paths: tuple[str, ...] = ()
    missing_paths: tuple[str, ...] = ()


def eligible_relative_paths(project_dir: Path) -> tuple[str, ...]:
    """Return sorted POSIX relative paths of regular non-hidden files under project_dir."""
    root = Path(project_dir)
    if not stat.S_ISDIR(root.lstat().st_mode):
        raise NotADirectoryError(root)
    # Propagate scan and stat errors so a partial tree cannot verify an exhaustive answer.
    found: list[str] = []
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                mode = entry.stat(follow_symlinks=False).st_mode
                if stat.S_ISDIR(mode):
                    pending.append(Path(entry.path))
                elif stat.S_ISREG(mode):
                    found.append(Path(entry.path).relative_to(root).as_posix())
    found.sort()
    return tuple(found)


def is_exhaustive_file_inventory_request(request_text: str) -> bool:
    """Return True when the prompt explicitly asks for an exhaustive inventory of all files."""
    if not isinstance(request_text, str) or not request_text.strip():
        return False
    text = request_text.strip()
    en_match = (
        bool(_EN_INVENTORY_VERB_RE.search(text))
        and bool(_EN_EXHAUSTIVE_QUANT_RE.search(text))
        and bool(_EN_FILE_TARGET_RE.search(text))
        and not bool(_EN_FILTER_QUALIFIER_RE.search(text))
    )
    tr_match = (
        bool(_TR_INVENTORY_VERB_RE.search(text))
        and bool(_TR_EXHAUSTIVE_QUANT_RE.search(text))
        and bool(_TR_FILE_TARGET_RE.search(text))
        and not bool(_TR_FILTER_QUALIFIER_RE.search(text))
    )
    return en_match or tr_match


def is_empty_answer(output: str) -> bool:
    """Return True when an answer is empty, whitespace-only, or an empty container placeholder."""
    if not isinstance(output, str):
        return True
    stripped = output.strip()
    if not stripped or stripped in {"[]", "{}", "null", '""', "''"}:
        return True
    return not any(ch.isalnum() for ch in stripped)


def is_truncated_answer(output: str, *, joined: str | None = None, exhaustive: bool = False) -> bool:
    """Return True when an answer carries Oksoko or model truncation indicators."""
    if not isinstance(output, str):
        return False
    suffix = OUTPUT_TRUNCATION_MARKER.strip()
    if suffix in output:
        return True
    if joined and (record := joined.lstrip()).startswith(answer := output.strip()):
        rest = record.removeprefix(answer)
        stored = _STORED_CUT_RE.search(rest)
        if stored is None and rest.strip() == suffix:
            return True
        if stored and OUTPUT_TRUNCATION_MARKER.startswith(rest[:stored.start()]) and (
            stored.start() + int(stored[1]) in (len(OUTPUT_TRUNCATION_MARKER), len(OUTPUT_TRUNCATION_MARKER.rstrip()))
        ):
            return True
    marker = _STORED_CUT_RE.search(output)
    if marker is not None and marker.start() <= MAX_PERSISTED_TEXT_CHARS:
        return True
    if _EXPLICIT_TRUNCATION_RE.search(output) and not _TRUNCATION_DEFINITION_RE.fullmatch(output.strip()):
        return True
    if len(re.findall(r"(?m)^```", output)) % 2 == 1:
        return True
    if exhaustive and _EXHAUSTIVE_ELLIPSIS_RE.search(output.rstrip()):
        return True
    return False


def is_denial_answer(output: str) -> bool:
    """Return True when the answer refuses or claims inability to inspect the requested material.

    Preserves valid no-op findings such as 'No changes needed' or 'No concrete risks found'.
    """
    if not isinstance(output, str) or not output.strip():
        return False
    text = output.strip()
    return any(pattern.search(text) for pattern in _DENIAL_PATTERNS)


def _normalize_candidate_path(raw: str) -> str | None:
    token = raw.strip().strip("`\"'<>()[]{}")
    token = token.rstrip(",;:")
    if not token:
        return None
    token = token.replace("\\", "/")
    while "//" in token:
        token = token.replace("//", "/")
    while token.startswith("./"):
        token = token[2:]
    if token.startswith("/project/"):
        token = token[len("/project/"):]
    elif token.startswith("project/"):
        token = token[len("project/"):]
    if token.startswith("/"):
        token = token.lstrip("/")
    if not token or token in {".", ".."} or "/../" in f"/{token}/":
        return None
    return token


def extract_reported_paths(output: str) -> set[str]:
    """Extract normalized relative file path candidates from plain text, Markdown, or JSON output."""
    if not isinstance(output, str) or not output.strip():
        return set()
    found: set[str] = set()

    def add(raw: str) -> None:
        normalized = _normalize_candidate_path(raw)
        if normalized:
            found.add(normalized)

    # Support JSON arrays or objects listing file paths.
    stripped = output.strip()
    fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", stripped, re.DOTALL)
    json_candidate = fence.group(1).strip() if fence else stripped
    if json_candidate.startswith(("[", "{")):
        try:
            parsed = json.loads(json_candidate)
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, (list, dict)):
            if isinstance(parsed, dict):
                if len(parsed) != 1:
                    return set()
                key, items = next(iter(parsed.items()))
                if key not in ("files", "paths", "relative_paths", "inventory") or not isinstance(items, list):
                    return set()
            else:
                items = parsed
            for item in items:
                if isinstance(item, str):
                    add(item)
                elif isinstance(item, dict):
                    keys = item.keys() & {"path", "file", "relative_path"}
                    if len(keys) != 1 or item.keys() - keys - {"size", "size_bytes"}:
                        return set()
                    if any(type(item[k]) is not int or item[k] < 0 for k in item.keys() - keys):
                        return set()
                    path = item[next(iter(keys))]
                    if not isinstance(path, str):
                        return set()
                    add(path)
                else:
                    return set()
            return found
        return set()

    # Only a positive inventory section can supply entries. An ambiguous
    # heading cannot silently turn an exclusions list into evidence.
    for line in output.splitlines():
        heading = line.strip().strip("#*: ").casefold()
        if heading in {"included files", "files", "inventory", "file inventory", "dosyalar", "dosya listesi"}:
            continue
        if line.lstrip().startswith(("#", "**")) or line.rstrip().endswith(":"):
            break
        body, bullet = _BULLET_PREFIX_RE.subn("", line)
        cleaned = body.strip()
        if not cleaned or cleaned.startswith("```"):
            continue
        if re.fullmatch(r"`[^`]+`", cleaned):
            add(cleaned)
            continue
        # Only split a compact list when every field looks like a path. Never
        # search prose or the description of an entry for individual mentions.
        fields = re.split(r"[\s,]+", cleaned.rstrip(","))
        if len(fields) > 1 and all(_INLINE_PATH_RE.fullmatch(field) for field in fields):
            for field in fields:
                add(field)
            continue
        # Free-form annotations are not evidence of inclusion. Only accept a
        # size or an explicit file type, leaving quoted filenames intact.
        head = re.sub(
            r"\s+(?:\(\d+\s+(?:bytes?|[KMGT]i?B)\)|[-–—:]\s+(?:notes|text|image|source|document|binary))$",
            "", cleaned, flags=re.IGNORECASE,
        )
        if "`" not in head or (bullet and re.fullmatch(r"`[^`]+`", head)):
            add(head)

    return found


def validate_work_result(
    request_text: str,
    output: str,
    *,
    project_dir: Path | None = None,
    joined: str | None = None,
    has_folder: bool = False,
) -> ResultValidationReport:
    """Validate a workflow result deterministically without running commands or comparing patches."""
    del has_folder  # Reserved for caller clarity; project_dir drives inventory checks.
    if is_empty_answer(output):
        reason = "The agent returned an empty answer."
        return ResultValidationReport(
            passed=False,
            category="empty",
            reason=reason,
            checks=({"label": "Sonuç doğrulaması", "passed": False, "detail": reason},),
        )
    exhaustive = is_exhaustive_file_inventory_request(request_text)
    if is_truncated_answer(output, joined=joined, exhaustive=exhaustive):
        reason = "The agent returned a truncated answer."
        return ResultValidationReport(
            passed=False,
            category="truncated",
            reason=reason,
            checks=({"label": "Sonuç doğrulaması", "passed": False, "detail": reason},),
        )
    if is_denial_answer(output):
        reason = "The agent refused or claimed it could not inspect the requested material."
        return ResultValidationReport(
            passed=False,
            category="denial",
            reason=reason,
            checks=({"label": "Sonuç doğrulaması", "passed": False, "detail": reason},),
        )
    if exhaustive:
        try:
            expected = eligible_relative_paths(Path(project_dir)) if project_dir is not None else None
        except (OSError, ValueError):
            expected = None
        if expected is None:
            reason = "Cannot verify exhaustive file inventory without a readable, complete project snapshot."
            return ResultValidationReport(
                passed=False,
                category="incomplete_inventory",
                reason=reason,
                checks=({"label": "Eksiksiz dosya envanteri", "passed": False, "detail": reason},),
            )
        observed = extract_reported_paths(output)
        missing = tuple(path for path in expected if path not in observed)
        matched_count = len(expected) - len(missing)
        if missing or (expected and observed.difference(expected)):
            preview = ", ".join(missing[:5])
            extra = f" (+{len(missing) - 5} more)" if len(missing) > 5 else ""
            if not missing:
                preview = "none; unexpected entries or ambiguous prose"
            reason = (
                f"Exhaustive file inventory incomplete: {matched_count}/{len(expected)} "
                f"eligible relative paths reported (missing: {preview}{extra})."
            )
            return ResultValidationReport(
                passed=False,
                category="incomplete_inventory",
                reason=reason,
                checks=({"label": "Eksiksiz dosya envanteri", "passed": False, "detail": reason},),
                expected_paths=expected,
                observed_paths=tuple(sorted(observed)),
                missing_paths=missing,
            )
        detail = f"Verified all {len(expected)}/{len(expected)} eligible relative paths."
        return ResultValidationReport(
            passed=True,
            category="ok",
            reason=None,
            checks=({"label": "Eksiksiz dosya envanteri", "passed": True, "detail": detail},),
            expected_paths=expected,
            observed_paths=tuple(sorted(observed)),
            missing_paths=(),
        )
    return ResultValidationReport(
        passed=True,
        category="ok",
        reason=None,
        checks=(),
    )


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
