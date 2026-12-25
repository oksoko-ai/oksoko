"""Security utilities: secret redaction, path boundary checks, and safe framing."""

from __future__ import annotations

import base64
import binascii
import fnmatch
import html
import os
import re
import unicodedata
from bisect import bisect_left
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
MAX_REPLY_CHARS = 16_000  # The answer of a chat, of a shared step and of its workers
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
_QUOTE_SPECIAL = {quote: re.compile("[" + quote + r"\\\r\n]") for quote in ('"', "'", "`")}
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


def _basic_payload(token: str) -> bytes:
    if len(token.rstrip("=")) % 4 == 1:
        return b""
    try:
        return base64.b64decode(token + "=" * (-len(token) % 4), validate=True)
    except binascii.Error:
        return b""


def _redact_provider_tokens(text: str) -> str:
    chunks = []
    copied_to = 0
    position = 0
    while (prefix := _PROVIDER_TOKEN_START.search(text, position)) is not None:
        position = prefix.end()
        if prefix[0].lower() == "basic":
            basic = _BASIC_AUTH.match(text, prefix.start())
            if basic is not None and b":" in _basic_payload(basic[1]):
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


# Words, also joined as in access_token or AccessToken, and placeholders such as YOUR_TOKEN. Random letters are none.
_SCHEME_PROSE = re.compile(
    r"\b[Bb](?:earer|EARER|asic|ASIC)\s+(?=(?:[A-Z]?[a-z]{1,20}(?:[-_][A-Z]?[a-z]{1,20}|[A-Z][a-z]{2,20}){0,5}"
    r"|[A-Z]{1,20}(?:_[A-Z]{1,20}){1,5})\.?(?:[^\w.~+/=-]|$))"
)
# Formats that redact_secrets() masks only behind a name. They would change saved, masked texts.
_SERVICE_TOKEN = re.compile(
    r"\b(?:(?:xapp|xoxe\.xox[bp]|nvapi|pplx|tvly|PMAK|gl(?:rt|dt|ptt|cbt|soat|ft|imt|agent))-(?=[\w-]{0,40}[0-9])[\w-]{20,}"
    r"|(?:rk_(?:live|test)|whsec|shp(?:at|ca|pa|ss)|sbp|lin_api|ntn)_(?=[A-Za-z]{0,40}[0-9])[A-Za-z0-9]{20,}"
    r"|r8_[A-Za-z0-9]{37}|(?:GOCSPX|sq0(?:atp|csp))-[\w-]{20,}|(?:key-|fw_)(?=[A-Za-z]{0,40}[0-9])[A-Za-z0-9]{24,}"
    r"|AT[AC]TT3[\w=-]{40,}|AGE-SECRET-KEY-1[0-9A-Z]{40,}|hvb\.[\w-]{20,}|(?:dapi|SK)[0-9a-f]{32}\b"
    r"|(?<=[?&]sig=)(?:[\w-]|%[0-9A-Fa-f]{2}){43,}|https://(?:\w+\.)?discord(?:app)?\.com/api/webhooks/[0-9]+/[\w-]{40,})"
)
_NAME = re.compile(r"(?<![\w-])[\w-]+")
_NO_SECRET_NAME = re.compile(r"tokeni[sz](?:e[drs]?|ers|ing|ation)(?![a-z])", re.IGNORECASE)
# These are also ordinary words. Alone they name a value only if a quote or an operator follows.
_WORD_NAME = re.compile(r"(?:auth|pass|pwd)", re.IGNORECASE)
_AFTER_NAME = re.compile(r"""["']|\s*[:=]""")
_MORE_SECRET_NAMES = re.compile(
    r"(?:^|[_-]|require)(?:auth|pass|pwd)$|(?:signing|encryption|master|client|service|shared)[_-]?key$", re.IGNORECASE)
_SPACED_NAME = re.compile(
    r"\b(?:api|access|private|secret|account|signing|encryption|master|client|service|shared) key\b", re.IGNORECASE)
# What can stand between a name and its value. A string literal can follow a subscript, a type, an operator, an
# opening bracket or a comma, also on the next line. A bare value follows an operator, a tag or an option name.
_LITERAL_START = re.compile(
    r"""\\{0,3}(?:["'`],[ \t]*\r?\n[ \t]*|["'`]?[^"'`;\r\n]{0,60}(?:(?<=[=:(\[{>|+-])[ \t]*\r?\n[ \t]*)?)"""
    r"""[A-Za-z]{0,2}(?P<quote>"{3}|'{3}|["'`])"""
)
_BARE_START = re.compile(
    r"""["'*]{0,2}\s*(?:(?:[?+]=|[:=][=>]{0,2})\*{0,2}\s*(?:[|>][+-]?[0-9]?[ \t]*\r?\n\s*)?|(?P<tag>>))"""
)
_TYPED_START = re.compile(r"""["']?\s*:[\w.\[\]| ]{1,60}=\s*""")
_OPTION_START = re.compile(r"[ \t]+")
_NEXT_NAME = re.compile(r"[A-Za-z_]\w*=[^=]")
_NEXT_PARAMETER = re.compile(r"&(?:amp;)?[\w.-]+=")
_ESCAPE_OR_BREAK = re.compile(r"[\\\r\n]")
_BARE_CHUNK = re.compile(r"""[^\s"'`]{1,513}""")
_PLAIN_CHUNK = re.compile(r"[A-Za-z0-9+/_.-]+={0,2}")
# ${NAME}, {{ name }}, %(name)s and <your-token> stand for a value. In a string literal {name} does too.
_PLACEHOLDER = re.compile(
    r"""\$\{[A-Za-z_][\w.()\[\]"']*\}|(?<!\w)\$[A-Za-z_]\w*|\{\{\s*[\w.]+\s*\}\}|%\(\w+\)s"""
    r"""|<[a-z][a-z0-9_.-]*>|<[A-Z][A-Z0-9_.-]*>"""
)
_LITERAL_PLACEHOLDER = re.compile(r"\{[A-Za-z_][\w.()\[\]]*\}")
_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")
_PATTERN_PART = re.compile(r"A-Z|a-z|0-9|a-f|A-F|\(\?[:=!<]|\\[bdsw]")
_TWO_KINDS = (re.compile("[0-9]"), re.compile("[A-Za-z]"))
_THREE_KINDS = (re.compile("[0-9]"), re.compile("[a-z]"), re.compile("[A-Z]"))
_VARIABLE_NAME = re.compile(r"(?=(?:[^0-9]*[0-9]){0,2}[^0-9]*$)[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
_DIGITS_IN_WORD = re.compile(r"[0-9]+[A-Za-z]|(?<=[A-Za-z])[0-9]+")
_SEPARATOR = re.compile(r"[_/+-]")
_WORD_PART = re.compile(r"[A-Z]?[a-z]+|[A-Z]+|[0-9]+")
_ONE_CASE_RUN = re.compile(r"[a-z0-9]{20,}|[A-Z0-9]{20,}")
# A longer bare run with punctuation is packed code. The start of a longer plain one is enough.
_MAX_BARE_VALUE = 512

# How JSON, a string literal or an address writes another character, the colors of a terminal and the marks of a diff.
_ESCAPED = re.compile(
    r"(?:\x1b|(?<!\\)\\++(?:u001[bB]|x1[bB]|033|e))\[[0-9;]*+[A-Za-z]"
    r"|(?<!\\)\\++(?:u([0-9A-Fa-f]{4})|x([0-9A-Fa-f]{2})|(?P<control>[abfnrtv]))|%([0-9A-Fa-f]{2})|(?m:^[+-]{1,3}(?=[^\s+-]))"
)

# A value that looks random counts wherever it stands. These pieces of a file can hold one.
_PIECE = re.compile(r"""[^\s"'`<>\\]{20,}""")
_PLAIN_RUN = re.compile(r"[A-Za-z0-9+/_-]{20,}")
_URL_RUN = re.compile(r"[A-Za-z0-9+_-]{20,}")
# Digests, public keys and embedded files look random too, but they are no secrets.
_PUBLIC_BEFORE = re.compile(
    r"""(?:(?:\bsha(?:-?[0-9]{1,3})?|md5|h1|hash|digest|checksum|integrity|commit|revision|fingerprint|etag)\w*["']?[ \t]*"""
    r"""[:=@-]{0,2}[ \t]*["']?(?:sha-?[0-9]{1,3}[:=-])?|\b(?:ssh|ecdsa|sk)-[\w.@-]+[ \t]+|;base64,)$""", re.IGNORECASE)
_DIGEST = re.compile(r"sha-?[0-9]{1,3}-", re.IGNORECASE)
_PUBLIC_BLOCK = re.compile(
    r"""-----BEGIN (?P<label>(?:[A-Z0-9]+ ){0,3}(?:CERTIFICATE(?: REQUEST)?|PUBLIC KEY(?: BLOCK)?|SIGNATURE|PARAMETERS"""
    r"""|CRL|PKCS7|CMS))-----[\s\\"'A-Za-z0-9+/]++(?:={1,2}[\s\\"'rn+]*+)?(?:=[A-Za-z0-9+/]{4}[\s\\"'rn+]*+)?"""
    r"""-----END (?P=label)-----""")
# A digest behind a name such as "token_sha256" or "commit", or after "sha256:" or "sha256-". Its digits have one
# letter case, which a random value rarely has. A name such as "password_hash" marks a value worth protecting.
_MARKED_DIGEST = re.compile(
    r"""(?i:(?P<mark>(?:sha[-_]?[0-9]{1,3}|md5|digest|checksum|fingerprint|commit|revision|etag)(?:\\{0,3}["'])?"""
    r"""[ \t]*[:=][ \t]*(?:\\{0,3}["'])?|sha-?[0-9]{1,3}-))"""
    r"""(?=(?:\w{32}|\w{40}|\w{56}|\w{64}|\w{96}|\w{128})(?!\w))(?:[0-9a-f]+|[0-9A-F]+)(?!\w)""")
# How far a secret name can stand from the value that it belongs to.
_NAME_DISTANCE = 200
_NAME_LINES = 3


def _has(value: str, kinds: tuple[re.Pattern[str], ...]) -> bool:
    return len(value) >= 20 and all(kind.search(value) for kind in kinds)


def _is_random(value: str) -> bool:
    """Tell a random value from an identifier, which can also hold both letter cases and digits."""
    return _has(value, _THREE_KINDS) and len(_DIGITS_IN_WORD.findall(value)) > 2


def _is_mixed(value: str, kinds: tuple[re.Pattern[str], ...], limit: float) -> bool:
    """Tell a random value from words and names.

    Its runs of one kind of character are short on average, and few of its characters are separators.
    """
    if not _has(value, kinds) or len(_SEPARATOR.findall(value)) > len(value) / 8:
        return False
    parts = _WORD_PART.findall(value)
    return sum(map(len, parts)) < limit * len(parts)


def _looks_random(value: str, kinds: tuple[re.Pattern[str], ...] = _TWO_KINDS) -> bool:
    """Tell a random value directly behind a secret name from a path, an option, a model name and an identifier.

    An unbroken run with digits and one letter case is no name, so the length of its parts does not matter.
    Groups such as those of a license key are short enough to allow more separators.
    """
    if not _has(value, kinds):
        return False
    if _is_mixed(value, kinds, 3.5) or kinds is _TWO_KINDS and any(
            _has(run[0], kinds) for run in _ONE_CASE_RUN.finditer(value)):
        return True
    parts = _WORD_PART.findall(value)
    return len(_SEPARATOR.findall(value)) <= len(value) / 5 and sum(map(len, parts)) < 2.5 * len(parts)


def _without_placeholders(value: str, pattern: re.Pattern[str]) -> str:
    return pattern.sub(lambda match: match[0] if _is_random(match[0]) else "", value)


def _is_pattern(value: str) -> bool:
    """Tell a regular expression, which source code also assigns to a name such as ``TOKEN``."""
    return len(_PATTERN_PART.findall(value)) > 1


def _is_code(value: str) -> bool:
    """Tell an expression such as ``read(tokens[2],``, whose brackets match or stay open at its end."""
    if re.search(r"\w[#$!^~@%\\]+\w|[)\]}]\w", value):
        return False
    opened = []
    for char in value:
        if char in "([{":
            opened.append(char)
        elif char in ")]}" and opened:
            opened.pop()
    return bool(re.search(r"[(\[{)\]}]", value)) and (not opened or value[-1] in "([{,:")


def _is_opaque_literal(value: str) -> bool:
    """Tell a random value in quotes from a word, a short value, an address and a pattern."""
    words = value.split()
    # A sentence can hold a name or an address. A credential stands alone or after a scheme such as "Bearer".
    for word in words if len(words) <= 3 else words[:1]:
        word = _without_placeholders(_without_placeholders(word, _PLACEHOLDER), _LITERAL_PLACEHOLDER)
        if _URL.match(word):
            if any(_looks_random(part, _THREE_KINDS) for part in re.split(r"[/?&=#:@]", word)):
                return True
        elif _looks_random(word) and not _VARIABLE_NAME.fullmatch(word) and not _is_pattern(word) and not (
                _PLAIN_CHUNK.fullmatch(word) is None and _is_code(word) and not _is_random(word)):
            return True
    return False


def _is_opaque_bare(value: str) -> bool:
    """Tell a random value without quotes from an expression such as ``settings.token_v2`` or a call."""
    whole = _without_placeholders(value, _PLACEHOLDER)
    value = whole.rstrip(".,;")
    if _PLAIN_CHUNK.fullmatch(value):
        if "." in value:
            return (_is_random(value) and _looks_random(value, _THREE_KINDS)
                    or any(_looks_random(part, _THREE_KINDS) for part in value.split(".")))
        return _looks_random(value)
    if _URL.match(value):
        return any(_looks_random(part, _THREE_KINDS) for part in re.split(r"[/?&=#:@]", value))
    return (len(value) <= _MAX_BARE_VALUE and not _is_code(whole) and not _is_pattern(value)
            and _looks_random(value, _TWO_KINDS if re.search(r"\w[#$!^~@%]+\w", value) else _THREE_KINDS))


def _has_opaque_value(text: str, name_end: int) -> bool:
    """Look for an opaque value in each place directly after the name that ends at ``name_end``."""
    if literal := _LITERAL_START.match(text, name_end):
        if text[literal.start("quote") - 1] == "\\":  # JSON inside a string ends its values with an escaped quote.
            stop = _ESCAPE_OR_BREAK.search(text, literal.end())
            end = stop.start() if stop else len(text)
        else:
            end, _ = _quoted_extent(text, literal.end(), literal["quote"])
        if _is_opaque_literal(text[literal.end():end]):
            return True
    for pattern in (_BARE_START, _TYPED_START, _OPTION_START):
        start = pattern.match(text, name_end)
        value = _BARE_CHUNK.match(text, start.end()) if start else None
        if value is not None:
            found = value[0]
            if pattern is _BARE_START and start["tag"]:
                found = found.split("<", 1)[0]
            # In "TOKEN= OTHER=value" and "token OTHER=value" the value belongs to the other name.
            other = re.fullmatch(r"=?[ \t]+", start[0]) and _NEXT_NAME.match(found)
            if (not other and (_is_opaque_bare(found) or _is_opaque_bare(_NEXT_PARAMETER.split(found, maxsplit=1)[0]))
                    and (pattern is not _OPTION_START or _is_mixed(found, _TWO_KINDS, 3.5))):
                return True
    return False


def _has_random_value(text: str, names: list[tuple[int, int]]) -> bool:
    """Look for a value that looks random: anywhere if it mixes all kinds of characters, else near a secret name."""
    starts = [start for start, _ in names]

    def near_name(start: int, end: int) -> bool:
        before, after = bisect_left(starts, start) - 1, bisect_left(starts, end)
        gaps = []
        if before >= 0 and start - names[before][1] <= _NAME_DISTANCE:
            gaps.append(text[names[before][1]:start])
        if after < len(names) and starts[after] - end <= _NAME_DISTANCE:
            gaps.append(text[end:starts[after]])
        return any(gap.count("\n") <= _NAME_LINES for gap in gaps)

    for piece in _PIECE.finditer(text):
        # An address holds paths and often the ID of a commit. Only a part that mixes everything counts there.
        plain = address = "://" in piece[0]
        for run in (_URL_RUN if address else _PLAIN_RUN).finditer(piece[0]):
            start, end = piece.start() + run.start(), piece.start() + run.end()
            anywhere = _is_mixed(run[0], _THREE_KINDS, 3)
            if (anywhere or not address and _is_mixed(run[0], _TWO_KINDS, 3.5)) and not _DIGEST.match(run[0]) \
                    and not _VARIABLE_NAME.fullmatch(run[0]) and not _PUBLIC_BEFORE.search(text, max(0, start - 60), start):
                plain = True
                if anywhere or near_name(start, end):
                    return True
        if (not plain and _PLAIN_CHUNK.fullmatch(piece[0]) is None and _is_opaque_bare(piece[0])
                and _is_mixed(piece[0], _TWO_KINDS, 3) and near_name(*piece.span())):
            return True
    return False


def _is_secret_name(text: str, match: re.Match[str]) -> bool:
    name = _NO_SECRET_NAME.sub("", match[0].replace(" ", "_"))
    if _WORD_NAME.fullmatch(name):
        return _AFTER_NAME.match(text, match.end()) is not None
    return _is_secret_assignment_key(name) or _MORE_SECRET_NAMES.search(name) is not None


def _unescape(match: re.Match[str]) -> str:
    if control := match["control"]:
        return {"n": "\n", "r": "\r", "t": "\t"}.get(control, " ")
    code = int(match[match.lastindex], 16) if match.lastindex else 0
    return chr(code) if 32 < code < 127 else " "


def contains_credential(text: str) -> bool:
    """Tell whether a file holds a credential: a private key, a token of a known service or a random-looking value.

    redact_secrets() also masks every value with a name like ``token``. That is right for a log, but it
    would find a credential in almost every source file.
    """
    # The letter of an escape, as in "line\\nTOKEN", must not hide where a name or a value starts.
    return (contains_private_key_content(text.encode("utf-8", errors="replace"))
            or any(map(_shows_credential, dict.fromkeys((text, _ESCAPED.sub(_unescape, text))))))


def _without_scheme(match: re.Match[str]) -> str:
    """Drop the scheme in front of a word, unless the word is the base64 form of a readable user name and password."""
    basic = _BASIC_AUTH.match(match.string, match.start())
    return match[0] if basic and re.fullmatch(rb"[ -~]+:[ -~]*", _basic_payload(basic[1])) else " "


def _shows_credential(text: str) -> bool:
    # In "the Basic Output format" or "Bearer access_token" the scheme makes no credential of the next word. That word
    # stays and can still be a known token.
    text = _SCHEME_PROSE.sub(_without_scheme, text)
    if _SERVICE_TOKEN.search(text) or _redact_provider_tokens(text) != text or _redact_jwt(text) != text:
        return True
    # The form of a value says nothing in a certificate, a public key or a marked digest. The formats above are never
    # excepted. Only the digits of a digest go. Its name and the rest of the line are still checked.
    text = _MARKED_DIGEST.sub(r"\g<mark>", _PUBLIC_BLOCK.sub(" ", text))
    names = sorted(match.span() for pattern in (_NAME, _SPACED_NAME) for match in pattern.finditer(text)
                   if _is_secret_name(text, match))
    if any(_has_opaque_value(text, end) for _, end in names) or _has_random_value(text, names):
        return True
    checked = 0
    for header in _CREDENTIAL_HEADER.finditer(text):
        if header.end() >= checked:
            # Only a real header line can be folded. In JSON the indented lines after it are other fields.
            line_end = _LINE_BREAK.search(text, header.end())
            checked = (_header_extent(text, header.end()) if not header["key_quote"] else
                       line_end.start() if line_end else len(text))
            for chunk in _BARE_CHUNK.finditer(text, header.end(), checked):
                parts = [chunk[0]]
                for pair in chunk[0].split(";"):
                    parts += pair, pair.partition("=")[2]
                if any(map(_is_opaque_bare, parts)):
                    return True
    return False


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
