"""Explicit, read-only acceptance and result validation checks."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from oksoko.git_utils import DeliverySnapshot, GitError, verify_deliverable_with_digest
from oksoko.models import utc_now_iso
from oksoko.runner import OUTPUT_TRUNCATION_MARKER
from oksoko.security import MAX_PERSISTED_TEXT_CHARS

_EMPTY_PATCH_SHA256 = hashlib.sha256(b"").hexdigest()
_STORED_CUT_RE = re.compile(r"…\[truncated by Oksoko: ([1-9][0-9]{0,15}) chars\]\Z")
_EXPLICIT_TRUNCATION_RE = re.compile(
    r"\[truncated(?:\s*[^\]]*)?\]"
    r"|\.\.\.\s*\(\s*(?:truncated|omitted|elided|more)[^)]*\)"
    r"|\b(?:and|plus)\s+\d+\s+more\s+(?:files?|paths?|items?|entries)\b"
    r"|(?:\.{3}|…)\s*(?:etc\.?|and\s+so\s+on|more\s+files?)\s*$",
    re.IGNORECASE,
)
# A quote by itself can surround a real cut. Only ignore matching quotes
# in an explicit citation or definition, and check every other marker.
_QUOTED_MARKER = re.compile(
    r"""(?P<quote>[`'"])(?:\.\.\.\[output truncated by Oksoko\]|"""
    r"""(?:…|\.\.\.)?\[truncated(?: by Oksoko(?:: \d+ chars)?)?\])(?P=quote)""",
    re.IGNORECASE,
)
_CITATION_BEFORE = re.compile(
    r"\b(?:quotes?|quoted|cites?|cited|mentions?|contains?|emits?|prints?|displays?|recognizes?|matches?|"
    r"uses?|writes?|shows?|returns?|example|literal|token|örnek|alıntı|içeriyor|yazdırır)"
    r"(?:\s+(?:the|a|literal|marker|string|token|text|value|example))*[ :]*$",
    re.IGNORECASE,
)
_CITATION_AFTER = re.compile(
    r"^\s*(?:(?:indicates|means|denotes|signals) (?:missing text|(?:that )?text is missing)\."
    r"|(?:(?:is|as) (?:a |the )?(?:marker|literal|token)|(?:appears|is quoted) in|"
    r"işaret(?:i|ini)|ifadesi|metni|dizesi)\b)",
    re.IGNORECASE,
)
_OMISSION = re.compile(
    r"\b(?:omitted|partial (?:review|result|answer)|missing from this (?:answer|report)|"
    r"rest (?:is )?(?:missing|cut)|kalanı (?:eksik|kesildi|atlandı))\b",
    re.IGNORECASE,
)
_EXHAUSTIVE_ELLIPSIS_RE = re.compile(
    r"(?m)^\s*(?:[-*+]|\d+[.)])?\s*(?:\.{3}|…)\s*$"
    r"|(?:\.{3}|…)\s*$"
    r"|(?:\b(?:etc\.?|and\s+so\s+on|ve\s+benzeri|vb\.?|ve\s+daha\s+fazlası))\s*$",
    re.IGNORECASE,
)
# A tool or agent can report the failure of the current read. Only treat
# ambiguous output verbs as descriptions when their subject identifies source code.
_SOURCE_ERROR_VERB = (
    r"\b(?:[\w-]+\.\w+(?::\d+(?::\d+)?)?`?|"
    r"handler|parser|function|method|code|endpoint|route|middleware|module|class|service|validator|controller|helper|view|guard)"
    r"[ \t]+(?:logs?|raises?|returns?|reports?|prints?|displays?|emits?)"
)
_ERROR_DESCRIPTION = re.compile(
    rf"(?:\b(?:swallows?|ignores?|handles?|catches|masks?|suppresses)|{_SOURCE_ERROR_VERB})"
    r"[ \t]+(?:an? |the )?(?:permission|access) denied[ \t]+(?:errors?|messages?|exceptions?|strings?)\b",
    re.IGNORECASE,
)
_QUOTED_TEXT = re.compile(
    r"""(?<!\w)(?:`[^`\n]+`|"[^"\n]+"|'[^'\n]+'|“[^”\n]+”|‘[^’\n]+’)(?!\w)"""
)
_DENIAL_DESCRIPTION_BEFORE = re.compile(
    r"\b(?:error string|literal|matches|swallows|catches|handles|explains|recognizes|"
    r"contains|mentions|quotes|translates|hardcodes)[ \t:]*$",
    re.IGNORECASE,
)
_SOURCE_ERROR_BEFORE = re.compile(_SOURCE_ERROR_VERB + r"(?:[ \t]+|:[ \t]*)$", re.IGNORECASE)
_DENIAL_DESCRIPTION_AFTER = re.compile(
    r"^[ \t]+(?:means|indicates|denotes|refers to|is (?:hardcoded|displayed|logged|an? (?:error|message))|"
    r"ifadesi\w*|metni\w*|dizesi\w*|(?:hatasını|mesajını) (?:yutuyor|yakalar|gösterir|işler|açıklar)|anlamına)\b",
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
    re.compile(
        r"\b(?:tool (?:call|use|request|execution|invocation)|(?:read|file|folder|directory|access|permission) request|"
        r"(?:the )?(?:read|bash|shell|list|write) tool|access to [^\n.]{1,80})"
        r"\s+(?:(?:was|is|has been) )?(?:denied|blocked|refused|rejected)\b"
        r"|\b(?:tool|permission|access) (?:denied|blocked|rejected)\b"
        r"|\b(?:could not|couldn['’]t|cannot|can['’]t|failed to|unable to) "
        r"(?:open|read|access|inspect|list|scan|enter|traverse|enumerate|write)\b"
        r"|\b(?:files?|subfolders?|subdirector(?:y|ies)|folders?|director(?:y|ies))\s+"
        r"(?:(?:was|were|is|are) )?(?:unreadable|inaccessible|unavailable|missing|not found|not accessible)\b"
        r"|\b(?:skipped|did not inspect|did not read|could not enter) (?:the |a |all )?"
        r"(?:nested |sub)?(?:directories|directory|folders?|files?)\b"
        r"|\b(?:no such file or directory|permission denied)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:erişemedim|erişemiyorum|ulaşamadım|okuyamadım|okuyamıyorum|açamadım|açamıyorum|"
        r"inceleyemedim|listeleyemedim|tarayamadım|giremedim|erişimim yok|erişim iznim yok|"
        r"(?:araç|araç çağrısı|araç kullanımı|okuma isteği|erişim isteği|erişim izni|izin|erişim) "
        r"(?:reddedildi|engellendi|verilmedi)|(?:alt )?(?:klasör|dizin|dosya) "
        r"(?:eksik|bulunamadı|okunamadı|erişilemiyor|erişilemedi)|"
        r"alt (?:klasörleri|dizinleri) (?:atladım|tarayamadım|incelemedim))\b",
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
_COUNT_REQUEST = re.compile(
    r"\b(?:how many (?:\w+ ){0,3}files|count (?:the |all |these )*files|(?:total )?number of files|"
    r"file count|kaç (?:tane )?dosya|dosya sayısı\w*|dosyaları say|dosyaların sayısı\w*)\b",
    re.IGNORECASE,
)
_COUNT_LINE = re.compile(
    r"(?:(?:bu )?(?:klasörde|dizinde|projede)\s+)?"
    r"(?:(?:there (?:are|is)|i found|found|total(?: of)?|toplam|(?:total )?file count|"
    r"(?:this|the) (?:folder|directory|project) (?:has|contains)|"
    r"(?:total )?(?:number of )?files|dosya sayısı|dosyalar)\s*[:=]?\s*)?"
    r"([0-9]{1,12})(?:\s+(?:files?|(?:tane )?dosya)(?:\s+(?:in total|found|var|bulundu|mevcut|"
    r"bulunuyor|in (?:this|the) (?:folder|directory|project)))?)?",
    re.IGNORECASE,
)
_NO_FILES = re.compile(r"(?:no files(?: found)?|(?:hiç )?dosya (?:yok|bulunamadı))", re.IGNORECASE)
_FOLDER_ACKNOWLEDGMENT = re.compile(
    r"[\W_]*(?:ok(?:ay)?|(?:all\s+)?done|(?:task\s+|review\s+)?(?:complete(?:d)?|finished)|"
    r"acknowledged|understood|got\s+it|reviewed|checked|"
    r"tamam(?:dır|ladım|landı)?|(?:işlem|görev|inceleme)\s+tamamlandı|bitti|yapıldı|yaptım|"
    r"anladım|anlaşıldı|inceledim|incelendi)[\W_]*",
    re.IGNORECASE,
)
_COVERAGE = re.compile(
    r"(?:(?:i (?:have )?)?(?:listed|reviewed|read|inspected|checked|included) (?:all|every) (?:\d+ )?files?|"
    r"all (?:\d+ )?files (?:were |have been )?(?:listed|reviewed|read|included|checked)|"
    r"(?:full|complete|exhaustive) (?:file (?:list|inventory)|list of files)|"
    r"(?:tüm|bütün) (?:\d+ )?dosyalar[ıi]? (?:inceledim|okudum|listeledim|incelendi|listelendi)|"
    r"(?:tam|eksiksiz) dosya (?:listesi|envanteri))\b",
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
    requested_inventory_checked: bool = False

    @property
    def answered(self) -> bool:
        return self.category != "empty"

    @property
    def verified(self) -> bool:
        """A usable answer alone does not establish that its contents are correct."""
        return self.passed and bool(self.checks) and all(item["passed"] is True for item in self.checks)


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
    if re.fullmatch(r'```(?:json|text)?\s*(?:(?:\[\s*\]|\{\s*\}|null|"")\s*)?```', stripped, re.I):
        return True
    return not any(ch.isalnum() for ch in stripped)


def is_truncated_answer(output: str, *, joined: str | None = None, exhaustive: bool = False) -> bool:
    """Return True when an answer carries Oksoko or model truncation indicators."""
    if not isinstance(output, str):
        return False
    suffix = OUTPUT_TRUNCATION_MARKER.strip()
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

    def citation(match: re.Match[str]) -> str:
        before = output[max(0, match.start() - 100):match.start()]
        after = output[match.end():match.end() + 100]
        if _CITATION_BEFORE.search(before) or _CITATION_AFTER.match(after):
            return ""
        return match[0]

    visible = output if _OMISSION.search(output) else _QUOTED_MARKER.sub(citation, output)
    if suffix in visible or _EXPLICIT_TRUNCATION_RE.search(visible):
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
    # Keep bare diagnostics and scan the rest of the answer even after a citation.
    def citation(match: re.Match[str]) -> str:
        before = output[max(0, match.start() - 100):match.start()]
        after = output[match.end():match.end() + 100]
        if (
            _SOURCE_ERROR_BEFORE.search(before)
            or _DENIAL_DESCRIPTION_BEFORE.search(before)
            or _DENIAL_DESCRIPTION_AFTER.match(after)
        ):
            return " "
        return match[0]

    text = _ERROR_DESCRIPTION.sub(" ", _QUOTED_TEXT.sub(citation, output))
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
    if not token or token.startswith("/") or token in {".", ".."} or "/../" in f"/{token}/":
        return None
    return token


@dataclass
class _Inventory:
    paths: list[str] = field(default_factory=list)
    counts: list[int] = field(default_factory=list)
    valid: bool = True


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate inventory key")
    return result


def extract_reported_paths(output: str) -> set[str]:
    """Extract normalized relative file path candidates from plain text, Markdown, or JSON output."""
    return set(_reported_inventory(output).paths)


def _reported_inventory(output: str) -> _Inventory:
    if not isinstance(output, str) or not output.strip():
        return _Inventory(valid=False)
    inventory = _Inventory()

    def add(raw: str) -> None:
        normalized = _normalize_candidate_path(raw)
        if normalized:
            inventory.paths.append(normalized)
        else:
            inventory.valid = False

    # Support JSON arrays or objects listing file paths.
    stripped = output.strip()
    fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", stripped, re.DOTALL)
    json_candidate = fence.group(1).strip() if fence else stripped
    if json_candidate.startswith(("[", "{")):
        try:
            parsed = json.loads(json_candidate, object_pairs_hook=_unique_keys)
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, (list, dict)):
            if isinstance(parsed, dict):
                for count_key in ("count", "file_count", "total"):
                    if count_key in parsed:
                        count = parsed.pop(count_key)
                        if type(count) is not int or count < 0:
                            return _Inventory(valid=False)
                        inventory.counts.append(count)
                if not parsed and inventory.counts:
                    return inventory
                if len(parsed) != 1:
                    return _Inventory(valid=False)
                key, items = next(iter(parsed.items()))
                if key not in ("files", "paths", "relative_paths", "inventory") or not isinstance(items, list):
                    return _Inventory(valid=False)
            else:
                items = parsed
            for item in items:
                if isinstance(item, str):
                    add(item)
                elif isinstance(item, dict):
                    keys = item.keys() & {"path", "file", "relative_path"}
                    if len(keys) != 1 or item.keys() - keys - {"size", "size_bytes"}:
                        return _Inventory(valid=False)
                    if any(type(item[k]) is not int or item[k] < 0 for k in item.keys() - keys):
                        return _Inventory(valid=False)
                    path = item[next(iter(keys))]
                    if not isinstance(path, str):
                        return _Inventory(valid=False)
                    add(path)
                else:
                    return _Inventory(valid=False)
            return inventory
        return _Inventory(valid=False)

    # Only a positive inventory section can supply entries. An ambiguous
    # heading cannot silently turn an exclusions list into evidence.
    lines = output.splitlines()
    for line in lines:
        heading = line.strip().strip("#*: ").casefold()
        label = heading.rstrip(".: ")
        if _NO_FILES.fullmatch(label):
            inventory.counts.append(0)
            continue
        if (count := _COUNT_LINE.fullmatch(label)) and (not label.isdecimal() or len(lines) == 1):
            inventory.counts.append(int(count[1]))
            continue
        if _COVERAGE.fullmatch(label):
            if number := re.search(r"\b[0-9]{1,12}\b", label):
                inventory.counts.append(int(number[0]))
            continue
        if heading in {"included files", "files", "inventory", "file inventory", "dosyalar", "dosya listesi"}:
            continue
        if line.lstrip().startswith(("#", "**")) or line.rstrip().endswith(":"):
            inventory.valid = False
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
        else:
            inventory.valid = False

    return inventory


def validate_work_result(
    request_text: str,
    output: str,
    *,
    project_dir: Path | None = None,
    joined: str | None = None,
    has_folder: bool = False,
    tool_denied: bool = False,
    output_truncated: bool = False,
) -> ResultValidationReport:
    """Validate a workflow result deterministically without running commands or comparing patches."""
    def empty_result(reason: str) -> ResultValidationReport:
        return ResultValidationReport(
            passed=False,
            category="empty",
            reason=reason,
            checks=({"label": "Sonuç doğrulaması", "passed": False, "detail": reason},),
        )

    if is_empty_answer(output):
        return empty_result("The agent returned an empty answer.")
    request_text = request_text if isinstance(request_text, str) else ""
    folder_context = has_folder or project_dir is not None
    filtered = _EN_FILTER_QUALIFIER_RE.search(request_text) or _TR_FILTER_QUALIFIER_RE.search(request_text)
    count_requested = not filtered and bool(_COUNT_REQUEST.search(request_text))
    exhaustive = is_exhaustive_file_inventory_request(request_text)
    # An unsolicited count can be checked without establishing that the requested work was done.
    requested = count_requested or exhaustive
    if count_requested and not re.search(r"\b(?:list|enumerate|inventory|paths?|listele\w*|envanter\w*|yolları)\b",
                                         request_text, re.I):
        exhaustive = False
    if not filtered:
        exhaustive |= any(_COVERAGE.match(line.strip("#*: .")) for line in output.splitlines())
        if not exhaustive and folder_context and re.search(r"\b(?:files?|dosya)\b", output, re.I):
            count_requested |= bool(_COUNT_LINE.fullmatch(output.strip("#*: .\n\t")))
    if output_truncated or is_truncated_answer(output, joined=joined, exhaustive=exhaustive):
        reason = "The agent returned a truncated answer."
        return ResultValidationReport(
            passed=False,
            category="truncated",
            reason=reason,
            checks=({"label": "Sonuç doğrulaması", "passed": False, "detail": reason},),
        )
    if tool_denied or is_denial_answer(output):
        reason = "The agent refused or claimed it could not inspect the requested material."
        return ResultValidationReport(
            passed=False,
            category="denial",
            reason=reason,
            checks=({"label": "Sonuç doğrulaması", "passed": False, "detail": reason},),
        )
    # Saved reviews can outlive their snapshot. Only inventory and count
    # assertions need the original path set to establish correctness.
    if exhaustive or count_requested:
        try:
            expected = eligible_relative_paths(Path(project_dir)) if project_dir is not None else None
        except (OSError, ValueError):
            expected = None
        if expected is None:
            reason = "Cannot verify the result without a readable, complete project snapshot."
            return ResultValidationReport(
                passed=False,
                category="incomplete_inventory",
                reason=reason,
                checks=({"label": "Eksiksiz dosya envanteri", "passed": False, "detail": reason},),
            )
        inventory = _reported_inventory(output)
        observed = set(inventory.paths)
        if not exhaustive:
            passed = (inventory.valid and bool(inventory.counts) and set(inventory.counts) == {len(expected)}
                      and (not observed or (observed == set(expected) and len(inventory.paths) == len(expected))))
            detail = (f"Verified the count of {len(expected)} eligible files." if passed else
                      f"The answer must report the exact count of {len(expected)} eligible files.")
            return ResultValidationReport(
                passed, "ok" if passed else "incorrect_count", None if passed else detail,
                ({"label": "File count", "passed": passed, "detail": detail},),
                expected_paths=expected, observed_paths=tuple(sorted(observed)),
                requested_inventory_checked=requested,
            )
        missing = tuple(path for path in expected if path not in observed)
        matched_count = len(expected) - len(missing)
        wrong_count = any(value != len(expected) for value in inventory.counts)
        if (missing or not inventory.valid or observed.difference(expected) or wrong_count
                or len(inventory.paths) != len(expected) or (count_requested and not inventory.counts)
                or (not expected and not inventory.counts and not output.strip().startswith(("{", "[")))):
            preview = ", ".join(missing[:5])
            extra = f" (+{len(missing) - 5} more)" if len(missing) > 5 else ""
            if not missing:
                preview = "none; incorrect count, duplicate or unexpected entries, or ambiguous prose"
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
                requested_inventory_checked=requested,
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
            requested_inventory_checked=requested,
        )
    # Check only ordinary folder answers here. An inventory can contain a file named "Done".
    if folder_context and _FOLDER_ACKNOWLEDGMENT.fullmatch(output):
        return empty_result("The agent acknowledged the request without providing a folder result.")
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
