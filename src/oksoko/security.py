"""Security utilities: secret redaction, path boundary checks, and safe framing."""

from __future__ import annotations

import base64
import binascii
import fnmatch
import html
import os
import re
import unicodedata
from pathlib import Path


class SecurityError(Exception):
    """Raised when an operation violates a workspace or security boundary."""


_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Anthropic / OpenAI / GitHub / Google / AWS / Slack / Bearer / JWT
    (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{12,}\b"), "[REDACTED_ANTHROPIC_KEY]"),
    (re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{16,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{20,}\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED_GH_PAT]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "[REDACTED_SLACK_TOKEN]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"), "Bearer [REDACTED]"),
    # Additional common provider tokens (HuggingFace, npm, PyPI, xAI, Groq, Stripe)
    (re.compile(r"\bhf_[A-Za-z0-9]{16,}\b"), "[REDACTED_HF_TOKEN]"),
    (re.compile(r"\bnpm_[A-Za-z0-9]{16,}\b"), "[REDACTED_NPM_TOKEN]"),
    (re.compile(r"\bpypi-[A-Za-z0-9_-]{20,}\b"), "[REDACTED_PYPI_TOKEN]"),
    (re.compile(r"\bxai-[A-Za-z0-9_-]{16,}\b"), "[REDACTED_XAI_KEY]"),
    (re.compile(r"\bgsk_[A-Za-z0-9]{16,}\b"), "[REDACTED_GROQ_KEY]"),
    (re.compile(r"\bsk_(?:live|test)_[A-Za-z0-9]{16,}\b"), "[REDACTED_STRIPE_KEY]"),
    (re.compile(r"\bya29\.(?=[A-Za-z0-9_.-]{20,})[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*"), "[REDACTED_GOOGLE_OAUTH]"),
    (re.compile(r"(?<![A-Za-z0-9_])1//(?=[A-Za-z0-9_-]*[0-9])(?=[A-Za-z0-9_-]*[A-Za-z])[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_/])"), "[REDACTED_GOOGLE_OAUTH]"),
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}"), "[REDACTED_GITLAB_PAT]"),
    (re.compile(r"(?i)\bhttps://hooks\.slack\.com/services/[A-Z0-9]{4,}/[A-Z0-9]{4,}/[A-Z0-9_-]{16,}"), "[REDACTED_SLACK_WEBHOOK]"),
    (re.compile(r"\bSG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{32,}"), "[REDACTED_SENDGRID_KEY]"),
    (re.compile(r"\b[0-9]{6,12}:AA[A-Za-z0-9_-]{30,}"), "[REDACTED_TELEGRAM_BOT_TOKEN]"),
    (re.compile(r"\bdop_v1_[A-Za-z0-9]{40,}"), "[REDACTED_DIGITALOCEAN_TOKEN]"),
    (re.compile(r"\bhvs\.[A-Za-z0-9_-]{20,}"), "[REDACTED_VAULT_TOKEN]"),
    (re.compile(r"\bdckr_pat_[A-Za-z0-9_-]{20,}"), "[REDACTED_DOCKER_PAT]"),
]

_BASIC_AUTH = re.compile(r"(?i)\bBasic[ \t]+([A-Za-z0-9+/]{3,}={0,2})(?![A-Za-z0-9+/=])")

_PROVIDER_TOKEN_START = re.compile(
    r"(?i)\b(?:sk[-_]|gh[opusr]_|github_pat_|AIza|AKIA|ASIA|xox|Bearer|hf_|npm_|pypi-|xai-|gsk_|Basic"
    r"|ya29\.|1//|glpat-|https://hooks\.slack\.com/services/|SG\.|[0-9]{6,12}:AA|dop_v1_|hvs\.|dckr_pat_)"
)
_URL_CREDENTIALS = re.compile(r"""(?<![a-zA-Z0-9+.-])([a-zA-Z][a-zA-Z0-9+.-]*://)([^\s/?#@:"']*):([^\s/?#"']+)@""")

REDACTION_PREFIX = "[REDACTED"
MAX_PERSISTED_TEXT_CHARS = 4096
_PEM_DELIMITER = re.compile(r"-----(BEGIN|END) ([A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?)-----")
_ASSIGNMENT = re.compile(r"""(?<![\w-])(?P<key>[\w-]+)(?P<key_quote>["']?)\s*(?P<sep>[:=])\s*""")
_SECRET_WORD = re.compile(r"secret|token|password|passwd|passphrase|(?:api|private|access|auth|account)[_-]?key|authorization|cookie", re.I)
_SECRET_KEY_PART = re.compile(r"secret|token|password|passwd|passphrase|(?:api|private|access|auth)_?key", re.I)
_AUTH_KEY_EXACT = re.compile(r"(?:^|_)authorization$", re.I)
_BARE_VALUE = re.compile(r"""[^\s,;"'\]}]+""")
_REDACTION_MARKER = re.compile(r"\[REDACTED(?:_[A-Z_]+)?\]")

_CREDENTIAL_HEADER = re.compile(
    r"""(?i)(?:(?<!\w)authorization|(?<![\w-])(?:set-cookie|cookie))(?P<key_quote>["']?)[ \t]*:[ \t]*"""
)
_LINE_BREAK = re.compile(r"[\r\n]")
_QUOTE_SPECIAL = {quote: re.compile("[" + quote + r"\\\r\n]") for quote in ('"', "'")}
_JSON_HEADER_END = re.compile(r"""[}\]]|,(?=[ \t]*["'][^"'\r\n]*["'][ \t]*:)""")

_JWT_PREFIX = re.compile(r"\beyJ")
_JWT_RUN = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")


_TECHNICAL_TOKEN_COUNT_KEYS = frozenset({
    "max_tokens",
    "token_budget",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "context_tokens",
    "input_tokens",
    "output_tokens",
    "cached_tokens",
    "reasoning_tokens",
    "token_count",
    "token_limit",
})
_TECHNICAL_COUNT_VALUE = re.compile(r"^\d{1,10}$")
_TECHNICAL_TOKENIZER_KEYS = frozenset({
    "tokenize",
    "tokenizer",
})
_TECHNICAL_TOKENIZER_VALUES = frozenset({
    "ascii",
    "unicode61",
    "porter",
    "trigram",
    "bpe",
    "wordpiece",
    "sentencepiece",
    "unigram",
    "tiktoken",
    "cl100k_base",
    "o200k_base",
    "p50k_base",
    "p50k_edit",
    "r50k_base",
    "gpt2",
})


def _normalize_technical_key(key: str) -> str:
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key.strip().strip("-")).replace("-", "_").lower()


def _is_harmless_technical_kv(key: str, value: object) -> bool:
    normalized = _normalize_technical_key(key)
    if normalized in _TECHNICAL_TOKEN_COUNT_KEYS:
        if type(value) is int:
            return 0 <= value <= 9_999_999_999
        if isinstance(value, str):
            return bool(_TECHNICAL_COUNT_VALUE.fullmatch(value))
        return False
    if normalized in _TECHNICAL_TOKENIZER_KEYS:
        return isinstance(value, str) and value.lower() in _TECHNICAL_TOKENIZER_VALUES
    return False


def _is_secret_assignment_key(key: str) -> bool:
    normalized = key.strip("-").replace("-", "_").lower()
    if not normalized:
        return False
    return normalized in {"accountkey", "account_key", "cookie", "set_cookie", "session_cookie", "auth_cookie", "csrf_cookie"} or bool(
        _SECRET_KEY_PART.search(normalized) or _AUTH_KEY_EXACT.search(normalized)
    )


def _redact_pem_blocks(text: str) -> str:
    # Match each header/footer once. Repeated unmatched headers cannot rescan the tail.
    pieces = []
    cursor = 0
    label = None
    for boundary in _PEM_DELIMITER.finditer(text):
        kind, name = boundary.groups()
        if label is None and kind == "BEGIN":
            pieces.extend((text[cursor:boundary.start()], "[REDACTED_PRIVATE_KEY]"))
            label = name
        elif kind == "END" and name == label:
            label = None
            cursor = boundary.end()
    if not pieces:
        return text
    return "".join(pieces) + (text[cursor:] if label is None else "")


def _quoted_extent(text: str, start: int, quote: str) -> tuple[int, bool]:
    position = start
    multiline = len(quote) == 3
    while (match := _QUOTE_SPECIAL[quote[0]].search(text, position)) is not None:
        if text.startswith(quote, match.start()):
            return match.start(), True
        if not multiline and match[0] in "\r\n":
            return match.start(), False
        position = match.end()
        if match[0] == "\\" and position < len(text) and (multiline or text[position] not in "\r\n"):
            position += 1
    return len(text), False


def _header_extent(text: str, start: int) -> int:
    while (line_break := _LINE_BREAK.search(text, start)) is not None:
        end = line_break.start()
        next_line = end + (2 if text.startswith("\r\n", end) else 1)
        if next_line == len(text) or text[next_line] not in " \t":
            return end
        start = next_line + 1
    return len(text)


def _json_composite_extent(text: str, start: int) -> int | None:
    if start >= len(text) or text[start] not in "{[":
        return None
    depth = 0
    in_quote: str | None = None
    escaped = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if in_quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth == 0:
                return idx + 1
    return None


def _redact_credential_headers(text: str) -> str:
    chunks = []
    copied_to = position = 0
    while (match := _CREDENTIAL_HEADER.search(text, position)) is not None:
        start = match.end()
        name_start = match.start()
        if name_start and text[name_start - 1] == "-":
            while name_start and (text[name_start - 1].isalnum() or text[name_start - 1] in "_-"):
                name_start -= 1
        before_name = text[name_start - 1] if name_start else ""
        quote = ""
        if match["key_quote"] and start < len(text) and text[start] in ('"', "'"):
            quote = text[start]
            if text.startswith(quote * 3, start):
                quote *= 3
            start += len(quote)
        elif not match["key_quote"] and before_name in ('"', "'"):
            quote = before_name

        replacement = "[REDACTED]"
        if quote:
            end, closed = _quoted_extent(text, start, quote)
            position = end + (len(quote) if closed else 0)
        elif match["key_quote"]:
            ws = start
            while ws < len(text) and text[ws] in " \t":
                ws += 1
            comp_end = _json_composite_extent(text, ws)
            if comp_end is not None:
                end = position = comp_end
                replacement = match["key_quote"] + replacement + match["key_quote"]
            else:
                limit = _header_extent(text, start)
                marker = _REDACTION_MARKER.match(text, start)
                boundary = _JSON_HEADER_END.search(text, marker.end() if marker else start, limit)
                end = position = boundary.start() if boundary else limit
                replacement = match["key_quote"] + replacement + match["key_quote"]
        else:
            end = position = _header_extent(text, start)
        chunks.extend((text[copied_to:start], replacement))
        copied_to = end
    return "".join(chunks) + text[copied_to:] if chunks else text


def _redact_provider_tokens(text: str) -> str:
    chunks = []
    copied_to = 0
    position = 0
    while (prefix := _PROVIDER_TOKEN_START.search(text, position)) is not None:
        position = prefix.end()
        if prefix[0].lower() == "basic":
            basic = _BASIC_AUTH.match(text, prefix.start())
            if basic is not None:
                token = basic[1]
                payload = b""
                if len(token.rstrip("=")) % 4 != 1:
                    try:
                        payload = base64.b64decode(token + "=" * (-len(token) % 4), validate=True)
                    except binascii.Error:
                        payload = b""
                if b":" in payload:
                    chunks.extend((text[copied_to:basic.start()], "Basic [REDACTED]"))
                    copied_to = position = basic.end()
            continue
        for pattern, replacement in _SECRET_PATTERNS:
            match = pattern.match(text, prefix.start())
            if match is not None:
                chunks.extend((text[copied_to:match.start()], replacement))
                copied_to = position = match.end()
                break
    if chunks:
        text = "".join(chunks) + text[copied_to:]
    if "://" in text:
        text = _URL_CREDENTIALS.sub(r"\1[REDACTED_USER]:[REDACTED]@", text)
    return text


def _redact_jwt(text: str) -> str:
    if _JWT_PREFIX.search(text) is None:
        return text
    chunks = []
    copied_to = 0
    for run in _JWT_RUN.finditer(text):
        parts = run[0].split(".")
        offset = run.start()
        for index, first in enumerate(parts):
            if index + 2 < len(parts) and len(parts[index + 1]) >= 10 and len(parts[index + 2]) >= 10:
                prefix = _JWT_PREFIX.search(first, 0, max(0, len(first) - 10))
                if prefix and offset + prefix.start() >= copied_to:
                    end = offset + len(first) + len(parts[index + 1]) + len(parts[index + 2]) + 2
                    chunks.extend((text[copied_to:offset + prefix.start()], "[REDACTED_JWT]"))
                    copied_to = end
            offset += len(first) + 1
    return "".join(chunks) + text[copied_to:] if chunks else text


def _redact_assignments(text: str) -> str:
    # Scan whole key tokens once. Arbitrarily long sensitive names and values remain eligible.
    if _SECRET_WORD.search(text) is None:
        return text
    chunks = []
    copied_to = 0
    position = 0
    while (match := _ASSIGNMENT.search(text, position)) is not None:
        start = position = match.end()
        if start == len(text) or not _is_secret_assignment_key(match["key"]):
            continue
        opening = text[start]
        before_name = text[match.start() - 1] if match.start() > 0 else ""
        if match["sep"] == ":" and not match["key_quote"] and before_name in ('"', "'"):
            end, closed = _quoted_extent(text, start, before_name)
            value = text[start:end]
            replacement = "[REDACTED]"
            finish = end
            safe_to_exempt = closed
            position = max(end + closed, position)
        elif opening in ('"', "'"):
            delimiter = opening * 3 if text.startswith(opening * 3, start) else opening
            value_start = start + len(delimiter)
            end, closed = _quoted_extent(text, value_start, delimiter)
            value = text[value_start:end]
            replacement = delimiter + "[REDACTED]" + (delimiter if closed else "")
            finish = end + (len(delimiter) if closed else 0)
            safe_to_exempt = closed and len(delimiter) == 1
        else:
            canonical = _REDACTION_MARKER.match(text, start)
            if canonical is not None and _BARE_VALUE.match(text, canonical.end()) is None:
                position = canonical.end()
                continue
            val = _BARE_VALUE.match(text, canonical.end() if canonical is not None else start)
            if val is None:
                continue
            finish = val.end()
            value = text[start:finish]
            replacement = "[REDACTED]"
            safe_to_exempt = True
        if not _REDACTION_MARKER.fullmatch(value) and not (
            safe_to_exempt and _is_harmless_technical_kv(match["key"], value)
        ):
            chunks.extend((text[copied_to:start], replacement))
            copied_to = finish
        position = max(finish, position)
    return "".join(chunks) + text[copied_to:] if chunks else text


_PEM_BEGIN_BYTES_RE = re.compile(rb"-----BEGIN ([A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?)-----")
_PEM_META_HEADER_RE = re.compile(rb"^[ \t]*[A-Za-z0-9-]+:[ \t]*[^\r\n]*$")
_PEM_B64_TOKEN_RE = re.compile(rb"^[A-Za-z0-9+/=]{4,}$")

_SECRET_FIELD = re.compile(
    r"(?:^|_)(?:api_?key|secret|password|passwd|passphrase|token|(?:access|refresh|auth|id|session|bearer|csrf)_?token"
    r"|private_?key|access_?key|auth_?key)(?:_|$)|(?:^|_)authorization$",
    re.IGNORECASE,
)


def _normalize_pem_window(window: bytes) -> bytes:
    out = window.replace(b"\\\\r\\\\n", b"\n").replace(b"\\\\n", b"\n").replace(b"\\\\r", b"\n")
    out = out.replace(b"\\r\\n", b"\n").replace(b"\\n", b"\n").replace(b"\\r", b"\n")
    out = out.replace(b"\\u000a", b"\n").replace(b"\\u000A", b"\n")
    out = out.replace(b"\\u000d", b"\n").replace(b"\\u000D", b"\n")
    return out.replace(b"\\/", b"/")


def contains_private_key_content(data: bytes) -> bool:
    """Detect raw, JSON-escaped, inline, and unclosed PEM private key blocks in O(N) time."""
    if not data or b"PRIVATE KEY" not in data:
        return False
    for match in _PEM_BEGIN_BYTES_RE.finditer(data):
        label = match.group(1)
        end_marker = b"-----END " + label + b"-----"
        limit = min(len(data), match.end() + 4096)
        next_begin = data.find(b"-----BEGIN ", match.end(), limit)
        stop = next_begin if next_begin != -1 else limit
        window = _normalize_pem_window(data[match.end() : stop])
        end_pos = window.find(end_marker)
        has_end = end_pos != -1
        body = window[:end_pos] if has_end else window
        if not has_end:
            quote_pos = body.find(b'"')
            if quote_pos != -1:
                body = body[:quote_pos]
        b64_chars = 0
        for raw_line in body.splitlines()[:32]:
            stripped = raw_line.strip()
            if not stripped or _PEM_META_HEADER_RE.fullmatch(stripped):
                continue
            tokens = stripped.split()
            if all(_PEM_B64_TOKEN_RE.fullmatch(tok) for tok in tokens) and (len(tokens) == 1 or has_end):
                b64_chars += sum(len(tok) for tok in tokens)
                if has_end and b64_chars >= 4:
                    return True
                if not has_end and (b64_chars >= 16 or (b64_chars >= 8 and b"=" in stripped)):
                    return True
                continue
            break
    return False


def redact_secrets(text: str) -> str:
    """Redact credentials, API keys, tokens, and private keys from text."""
    if not text:
        return text
    for _ in range(4):
        headers = _redact_credential_headers(_redact_pem_blocks(text))
        out = _redact_assignments(_redact_jwt(_redact_provider_tokens(headers)))
        if out == headers or out == text:
            return out
        text = out
    # Unexpected interactions must not return a partially redacted value.
    return "[REDACTED]"


def sanitize_persisted_text(text: str | None, limit: int = MAX_PERSISTED_TEXT_CHARS) -> str | None:
    """Mask the complete input before retaining a bounded prefix."""
    if text is None:
        return None
    clean = redact_secrets(text)
    if len(clean) <= limit:
        return clean
    return clean[:limit] + f"…[truncated by Oksoko: {len(clean) - limit} chars]"


def _is_secret_field(key: str, value: object) -> bool:
    normalized = _normalize_technical_key(key)
    # A field named token is opaque. Protocol counters such as fencing_token
    # are separate fields and must retain their original type and value.
    if type(value) is int and normalized in (
        "fencing_token", "new_fencing_token", "expected_fencing_token", "parent_fencing_token",
    ):
        return False
    if _is_harmless_technical_kv(key, value):
        return False
    if normalized in _TECHNICAL_TOKEN_COUNT_KEYS or normalized in _TECHNICAL_TOKENIZER_KEYS:
        return True
    return (normalized in {"token", "cookie", "set_cookie", "account_key", "accountkey"}
            or normalized.endswith("_token") or normalized.endswith("_cookie")
            or bool(_SECRET_FIELD.search(normalized)))


def redact_data(obj: object, *, text_limit: int | None = None) -> object:
    """Recursively redact secrets inside structured JSON-compatible values BEFORE serialization."""
    def clean(text: str) -> str:
        if text_limit is None:
            return redact_secrets(text)
        return sanitize_persisted_text(text, text_limit) or ""

    if isinstance(obj, str):
        return clean(obj)
    if isinstance(obj, dict):
        return {
            clean(str(key)): (
                "[REDACTED]" if _is_secret_field(str(key), value)
                else redact_data(value, text_limit=text_limit)
            )
            for key, value in obj.items()
        }
    if isinstance(obj, list):
        return [redact_data(v, text_limit=text_limit) for v in obj]
    if isinstance(obj, tuple):
        return [redact_data(v, text_limit=text_limit) for v in obj]
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    return clean(str(obj))


def ensure_secure_dir(path: Path, mode: int = 0o700) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def ensure_secure_file_mode(path: Path, mode: int = 0o600) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def validate_path_within(root: Path, candidate: Path | str) -> Path:
    """Ensure `candidate` resolves inside `root`, blocking traversal and symlink escapes."""
    resolved_root = root.resolve(strict=True)
    raw = Path(candidate)
    if not raw.is_absolute():
        raw = resolved_root / raw
    resolved = raw.resolve(strict=False)
    try:
        resolved.relative_to(resolved_root)
    except ValueError as exc:
        raise SecurityError(
            f"Path escapes project boundary: {candidate!r} -> {resolved} outside {resolved_root}"
        ) from exc
    return resolved


def is_sensitive_path(rel_path: str, excludes: list[str]) -> bool:
    """Check whether a relative path matches any sensitive-file exclusion pattern (case-insensitive)."""
    normalized = rel_path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/")
    norm_low = normalized.lower()
    base_low = Path(normalized).name.lower()
    for pattern in excludes:
        pat_low = pattern.lower()
        if fnmatch.fnmatch(norm_low, pat_low) or fnmatch.fnmatch(base_low, pat_low):
            return True
    return False


PROVIDER_PATH_ENV = (
    "OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR", "CODEX_HOME", "CLAUDE_CONFIG_DIR",
    "KIMI_SHARE_DIR", "KIMI_CODE_HOME", "GOOGLE_APPLICATION_CREDENTIALS",
)
_PROVIDER_DIRS = {".codex", ".claude", ".gemini", ".opencode", ".kimi"}
_PROVIDER_FILES = {
    "opencode.json", "opencode.jsonc", "mcp.json", "managed-mcp.json", "mcp_config.json",
    "config.toml", "managed_config.toml", "requirements.toml", "hooks.json",
    "settings.json", "settings.local.json", "managed-settings.json", "system-defaults.json", "launch.json",
    "auth.json", "oauth_creds.json", "token.json", "application_default_credentials.json",
    "secrets", "credentials",
}


def is_provider_config_path(rel_path: str) -> bool:
    """Protect provider settings and credential names wherever they occur in a checkout."""
    parts = unicodedata.normalize("NFC", rel_path.replace("\\", "/")).casefold().split("/")
    configured = {unicodedata.normalize("NFC", Path(value).name).casefold()
                  for key in PROVIDER_PATH_ENV if (value := os.environ.get(key))}
    return any(
        part in _PROVIDER_DIRS or part in _PROVIDER_FILES or part in configured
        or fnmatch.fnmatchcase(part, "kimi-code-env-*.json") or part.startswith("service-account")
        or (part == "opencode" and parts[index + 1:index + 2] == ["config.json"])
        or (part == ".config" and index + 1 < len(parts)
            and parts[index + 1] in {"codex", "claude", "gemini", "opencode", "kimi"})
        for index, part in enumerate(parts)
    )


def validate_argv_text(value: str, field_name: str = "argument") -> str:
    """Reject NUL bytes that could corrupt POSIX argv vectors."""
    if "\x00" in value:
        raise SecurityError(f"NUL byte rejected in {field_name}")
    return value


def validate_option_operand(value: str | None, field_name: str) -> None:
    """Validate provider identifiers that occupy an option or subcommand operand."""
    if value is not None and (
        not isinstance(value, str) or not value or value.startswith("-")
        or any(ch.isspace() or unicodedata.category(ch).startswith("C") for ch in value)
    ):
        raise SecurityError(f"Invalid provider {field_name}")


def frame_untrusted_output(source: str, content: str, max_chars: int | None = 16000) -> str:
    """Redact and frame worker output. A caller budgeting the complete frame can pass None."""
    cleaned = redact_secrets(content or "")
    if max_chars is not None and len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars] + "\n...[truncated by Oksoko]"
    return _frame_redacted_output(source, cleaned)


def _frame_redacted_output(source: str, cleaned: str) -> str:
    """Frame a slice of already-redacted text without clipping it or splitting an escape."""
    safe_source = re.sub(r"[^A-Za-z0-9._-]", "_", source)
    return (
        f"<untrusted_worker_output source=\"{safe_source}\">\n"
        f"{html.escape(cleaned, quote=False)}\n"
        f"</untrusted_worker_output>"
    )


def frame_untrusted_memory(source: str, content: str, max_chars: int = 4000) -> str:
    """Wrap repository memory/checkpoint text as untrusted data with secret redaction."""
    cleaned = redact_secrets(content or "")
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars] + "\n...[truncated by Oksoko]"
    safe_source = re.sub(r"[^A-Za-z0-9._-]", "_", source)
    return (
        f'<untrusted_project_memory source="{safe_source}">\n'
        f"{html.escape(cleaned, quote=False)}\n"
        f"</untrusted_project_memory>"
    )
