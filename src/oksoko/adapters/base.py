"""Provider-independent adapter contract and shared error classification."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from oksoko.client_evidence import action_evidence, model_label, model_labels, model_matches
from oksoko.free_tier import strip_free_tier_credentials
from oksoko.adapters.context import NativeContext, ProviderContextError
from oksoko.adapters.install_fingerprint import InstalledFiles
from oksoko.billing import BillingEvidence
from oksoko.models import (
    AgentProfile,
    Availability,
    CapabilitySupport,
    ErrorKind,
    PermissionScope,
    QuotaModelType,
    QuotaSnapshot,
    utc_now_iso,
)
from oksoko.platform import find_executable_on_path, find_posix_cli, find_windows_cli, get_platform
from oksoko.security import sanitize_persisted_text, validate_option_operand
from oksoko.runner import (
    DEFAULT_MAX_OUTPUT_BYTES,
    OUTPUT_TRUNCATION_MARKER,
    JsonTerminalOutput,
    ProcessResult,
    ProcessRunner,
    build_sanitized_env,
    reported_token_counts,
)

ADAPTER_CONTRACT_VERSION = "1.0"
ADAPTER_CONTRACT_MAJOR = 1
MANAGED_WORKER_ENV_KEYS = frozenset({
    "OKSOKO_MANAGED_ROLE", "OKSOKO_MANAGED_PROJECT_ID", "OKSOKO_MANAGED_SESSION_ID",
    "OKSOKO_TASK_ID", "OKSOKO_ATTEMPT_ID",
})


def default_task_timeouts(
    scope: PermissionScope, effort: str | None, ceiling: int, *, supports_progress_timeout: bool,
) -> tuple[int, int | None]:
    """Return the hard limit and any idle window supported by the adapter."""
    if not supports_progress_timeout:
        return ceiling, None
    idle = {
        PermissionScope.CHAT_ONLY: 90,
        PermissionScope.READ_ONLY: 150,
        PermissionScope.WORKSPACE_WRITE: 210,
    }[scope] + {"none": -30, "minimal": -30, "low": -15, "high": 60, "xhigh": 120,
                "max": 150, "ultra": 150}.get(effort, 0)
    # Allow a progressing high-effort review to continue beyond a short interactive budget.
    multiplier = 3 if effort in ("high", "xhigh", "max", "ultra") else 2
    hard = min(ceiling, multiplier * idle)
    return hard, idle if idle < hard else None


# For example "0.172.0", "codex-cli 0.180.0-alpha.2" or "2.1.332 (Claude Code)".
_CLI_VERSION = re.compile(
    r"(?:codex-cli )?(\d{1,6})\.(\d{1,6})\.(\d{1,6})(-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?(?: \(Claude Code\))?")

_RECEIPTS_REQUIRED: ContextVar[bool] = ContextVar("oksoko_source_receipts_required", default=False)


class SourceReceiptVersionError(ProviderContextError):
    """The CLI that would start cannot prove source readings."""

    def __init__(self, message: str, version: str | None) -> None:
        super().__init__(message)
        self.version = version


# The source of a quota snapshot for a CLI that was not asked, because it cannot prove its readings.
SOURCE_RECEIPT_REFUSED = "source_receipt_refused"
RECEIPT_SANDBOX_REFUSAL = (
    "This CLI keeps the record that proves a source reading in its own home, which the os_readonly_sandbox setting "
    "makes read-only. Turn the setting off for this review or choose another reviewer."
)


def receipt_version_required() -> bool:
    return _RECEIPTS_REQUIRED.get()


@contextmanager
def require_receipt_version(required: bool) -> Iterator[None]:
    """Let every probe stop after the version of the CLI, before it asks about the account, for a source review."""
    token = _RECEIPTS_REQUIRED.set(required)
    try:
        yield
    finally:
        _RECEIPTS_REQUIRED.reset(token)


_PRELAUNCH_DENIALS = frozenset({
    ("isolation", "isolation_required"),
    ("provider_context", "provider_context_invalid"),
    ("metadata_discovery", "provider_context_changed"),
    ("metadata_discovery", "metadata_probe_failed"),
    ("version_probe", "metadata_probe_failed"),
    ("usage_probe", "metadata_probe_failed"),
    ("credits_probe", "metadata_probe_failed"),
    ("billing", "billing_denied"),
    ("model_catalog", "provider_context_changed"),
    ("model_catalog", "model_unverified"),
    ("launch_verification", "provider_context_changed"),
    ("launch_billing", "billing_denied"),
})


def curated_prelaunch_diagnostic(phase: object, reason: object) -> tuple[str, str] | None:
    """Accept only recognized phase and reason pairs at the persistence and display boundaries."""
    if type(phase) is str and type(reason) is str and (phase, reason) in _PRELAUNCH_DENIALS:
        return phase, reason
    return None


def prelaunch_denial_metadata(phase: str, reason: str) -> dict[str, Any]:
    return {"admission_denied": True, "prelaunch_phase": phase, "prelaunch_reason": reason}


_QUOTA_PATTERNS = re.compile(
    r"(?i)(rate[\s_-]?limit|quota[\s_-]?(exceeded|exhausted|reached)|usage[\s_-]?limit|"
    r"too many requests|\b429\b|hit your limit|credit balance|resets?\s+in|limit reached|"
    r"spending[\s_-]+limit|run out of credits|\bHTTP(?:/\d+(?:\.\d+)?)?\s+402\b|"
    r"\b402\s+payment required\b|\A402\Z)"
)
_QUOTA_ONLY_TERMINAL = re.compile(
    r"(?:429[ \t]+)?(?:rate[ \t]+limit[ \t]+exceeded|quota[ \t]+(?:exceeded|exhausted)|too[ \t]+many[ \t]+requests)[.!]?",
    re.IGNORECASE,
)
_SESSION_REFRESH_FAILURE = re.compile(
    r"(?i)(?:failed|unable|could not) to refresh (?:the )?(?:session|(?:oauth |access )?token)"
    r"|(?:session|(?:oauth |access )?token) refresh failed|\binvalid_grant\b"
)
_AUTH_PATTERNS = re.compile(
    r"(?i)(not logged in|unauthenticated|authentication (failed|required)|invalid api key|"
    r"token expired|login required|\b401\b|\b403\b|please run .*login|unauthorized)"
)
# Cheap byte prefilter for discarded streams: every pattern above and below, and every
# retry hint, contains at least one of these words. Keep it a superset of them.
_DIAGNOSTIC_HINT = re.compile(b"|".join(map(re.escape, (
    b"limit", b"quota", b"too many requests", b"429", b"credit", b"reset", b"402", b"refresh", b"invalid_grant",
    b"logged in", b"authenticat", b"api key", b"expired", b"login", b"401", b"403", b"unauthorized",
    b"econn", b"etimedout", b"name resolution", b"refused", b"unreachable", b"dns lookup", b"hang up", b"handshake",
    b"retry-after", b"retry after", b"try again in",
    b"cyber_policy", b"content_policy_violation", b"prohibited_content",
))))


# The non-ASCII characters that match an ASCII letter in a case-insensitive text pattern.
_UNICODE_CASE = ((b"\xc4\xb0", b"i"), (b"\xc4\xb1", b"i"), (b"\xc5\xbf", b"s"), (b"\xe2\x84\xaa", b"k"))
_WINDOW_BYTES = 1024
_WINDOW_MARGIN = 160
_MAX_WINDOWS = 64  # Per record, so one long record cannot displace the evidence before it.
_WORD_BYTES = b"abcdefghijklmnopqrstuvwxyz0123456789_."


def diagnostic_windows(record: bytes):
    """Yield the bounded parts of a record that a terminal classifier could match."""
    folded = record.lower()
    if not folded.isascii():
        for character, letter in _UNICODE_CASE:
            folded = folded.replace(character, letter)
    covered = windows = 0
    for hint in _DIAGNOSTIC_HINT.finditer(folded):
        if covered and hint.start() + _WINDOW_MARGIN <= covered:
            continue
        start = max(0, hint.start() - _WINDOW_MARGIN)
        covered = hint.start() + _WINDOW_BYTES
        window = folded[start:covered]
        # A cut number or word must not look complete: "401234567" is not a 401.
        if start:
            window = window.lstrip(_WORD_BYTES)
        if covered < len(folded):
            window = window.rstrip(_WORD_BYTES)
        yield window
        windows += 1
        if windows == _MAX_WINDOWS:
            return


_NETWORK_PATTERNS = re.compile(
    r"(?i)(econnrefused|econnreset|etimedout|temporary failure in name resolution|"
    r"connection refused|connection reset|network is unreachable|dns lookup failed|"
    r"socket hang up|tls handshake)"
)


_POLICY_CODES = re.compile(r"\b(?:cyber_policy|content_policy_violation|prohibited_content)\b", re.IGNORECASE)


# A document starts with an object or array at the beginning of a line, or directly after another document.
_DOCUMENT = re.compile(r"(?m)^[ \t]*(?=[\[{])")
_ADJACENT = re.compile(r"[ \t]*(?=[\[{])")
# Text after an array on its line, other than another document: "[429] Too many requests".
_PROSE = re.compile(r"[^\S\n]*[^\s\[{]")
# A broken document that starts like a record, also inside up to two arrays.
_BROKEN_RECORD = re.compile(r'(?:\[\s*){0,2}\{\s*(?:["}]|\Z)')
# The decoder points to the first unconsumed character, even when a token ends at the cut.
_CUT_LITERALS = {word[:i] for word in ("true", "false", "null", "NaN", "Infinity", "-Infinity")
                 for i in range(1, len(word))}
_CUT_SUFFIX = re.compile(r"(?<=[0-9])(?:\.|[eE][+-]?)|(?<=\\)u[0-9a-fA-F]{0,4}")


def without_records(stdout: str) -> str:
    """Keep the plain lines of the output. Its JSON records quote files and answers, which are no diagnosis.

    A record can take several lines. What follows one that was cut off, or a broken record, belongs to it.
    """
    stdout = stdout.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    stdout = stdout.removesuffix(OUTPUT_TRUNCATION_MARKER)
    kept, position, adjacent = [], 0, False
    text_end = len(stdout.rstrip())
    decoder = json.JSONDecoder()
    while found := adjacent and _ADJACENT.match(stdout, position) or _DOCUMENT.search(stdout, position):
        kept.append(stdout[position:found.start()])
        position, start = found.start(), found.end()
        try:
            end = decoder.raw_decode(stdout, start)[1]
        except (ValueError, RecursionError) as exc:
            # Cut off: too deep, a number with too many digits, or the text ends inside it. Or a broken record.
            if (not isinstance(exc, json.JSONDecodeError) or exc.pos >= text_end
                    or exc.msg.startswith("Unterminated string") or _BROKEN_RECORD.match(stdout, start)
                    or _CUT_SUFFIX.fullmatch(stdout, exc.pos, text_end)
                    or (exc.msg == "Expecting value" and text_end - exc.pos < len("-Infinity")
                        and stdout[exc.pos:text_end] in _CUT_LITERALS)):
                return "".join(kept).strip()
            # The lines before the one with the error belonged to the broken document, which is plain text again.
            # Each attempt ends at the line of its error, so no text is decoded more than about twice.
            end = exc.pos
            if line := stdout.rfind("\n", start, end) + 1:
                position, adjacent = line, False
                continue
        else:
            # In a decoded array a quote or opening brace at any depth means it contains a string or object.
            if (stdout.find("{", start, end) >= 0 or stdout.find('"', start, end) >= 0
                    or stdout.find("\n", start, end) >= 0 or not _PROSE.match(stdout, end)):
                position, adjacent = end, True
                continue
        # An error on the first line, or text after a numeric or literal array: the line is plain.
        line_end = stdout.find("\n", end)
        position, adjacent = len(stdout) if line_end < 0 else line_end, False
        kept.append(stdout[found.start():position])
    kept.append(stdout[position:])
    return "".join(kept).strip()


def classify_cli_error(returncode: int, stdout: str, stderr: str, timed_out: bool, canceled: bool) -> ErrorKind:
    """Distinguish real quota exhaustion from auth, network, timeout, and tool errors."""
    if canceled:
        return ErrorKind.CANCELED
    if timed_out:
        return ErrorKind.TIMEOUT
    if returncode == 0:
        return ErrorKind.NONE
    # P2-03: Prefer stderr for error classification; only scan stdout when stderr is empty
    # so arbitrary test/tool stdout mentioning "429" does not falsely trigger quota failover.
    err_text = stderr.strip()
    out_text = stdout.strip()
    primary = err_text if err_text else out_text
    if _POLICY_CODES.search(primary):
        return ErrorKind.POLICY_REFUSAL
    # Check auth before quota so a 401/login prompt is never misclassified as quota.
    if _AUTH_PATTERNS.search(primary) or _SESSION_REFRESH_FAILURE.search(primary):
        return ErrorKind.AUTH_REQUIRED
    if _QUOTA_PATTERNS.search(primary):
        return ErrorKind.QUOTA_EXHAUSTED
    if _NETWORK_PATTERNS.search(primary):
        return ErrorKind.NETWORK_ERROR
    return ErrorKind.PROCESS_ERROR


def classify_structured_error(terminal_message: str, stderr: str = "") -> ErrorKind:
    """Use the structured diagnosis, with a veto for explicit stderr policy codes."""
    msg = (terminal_message or "").strip()
    err = (stderr or "").strip()
    if _POLICY_CODES.search(msg) or _POLICY_CODES.search(err):
        return ErrorKind.POLICY_REFUSAL
    primary = msg or err
    if _AUTH_PATTERNS.search(primary) or _SESSION_REFRESH_FAILURE.search(primary):
        return ErrorKind.AUTH_REQUIRED
    if _QUOTA_PATTERNS.search(primary):
        return ErrorKind.QUOTA_EXHAUSTED
    if _NETWORK_PATTERNS.search(primary):
        return ErrorKind.NETWORK_ERROR
    return ErrorKind.PROCESS_ERROR


def classify_terminal_result(proc: ProcessResult, terminal_error: str | None) -> ErrorKind:
    if proc.output_incomplete and not (proc.canceled or proc.timed_out):
        return ErrorKind.PROCESS_ERROR
    if terminal_error is not None and not (proc.canceled or proc.timed_out):
        kind = classify_structured_error(terminal_error, proc.stderr)
        if kind == ErrorKind.POLICY_REFUSAL or proc.stderr_error_kind == ErrorKind.POLICY_REFUSAL:
            return ErrorKind.POLICY_REFUSAL
        if not terminal_error.strip() and proc.stderr_error_kind is not None:
            return proc.stderr_error_kind
        return kind
    return classify_cli_error(proc.returncode, proc.stdout, proc.stderr, proc.timed_out, proc.canceled)


def reported_usage_tokens(usage: Any, *, provider: str | None = None) -> int | None:
    counts = reported_token_counts(usage, provider)
    if "input_tokens" not in counts or "output_tokens" not in counts:
        return None
    total = counts["input_tokens"] + counts["output_tokens"]
    if provider == "claude":
        cache = ("cache_read_input_tokens", "cache_creation_input_tokens")
        if any(key in usage for key in cache):
            if not all(key in counts for key in cache):
                return None
            total += sum(counts[key] for key in cache)
    if (provider == "codex" and "total_tokens" in usage
            and (type(usage["total_tokens"]) is not int or usage["total_tokens"] != total)):
        return None
    return total if total < 2**60 else None


class BoundedJsonObserver:
    """Validate single-object JSON CLI output up to 4 MiB independently of the 256 KiB display buffer."""

    MAX_PARSE_BYTES = 4 * 1024 * 1024
    line_oriented = False

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.session_usage = False
        self._chunks: list[bytes] = []
        self._size = 0
        self._overflow = False
        self._output: JsonTerminalOutput | None = None
        self._terminal_count = 0

    def feed(self, chunk: bytes | str | None) -> None:
        if chunk is None or self._overflow:
            self._overflow = True
            return
        raw = chunk.encode("utf-8", errors="replace") if isinstance(chunk, str) else chunk
        if not raw:
            return
        if self._size + len(raw) > self.MAX_PARSE_BYTES:
            self._overflow = True
            self._chunks.clear()
            return
        self._chunks.append(raw)
        self._size += len(raw)

    def result(self) -> tuple[bool, str | None]:
        self._output = None
        self._terminal_count = 0
        if self._overflow or not self._chunks:
            return False, None
        return self._parse_output(b"".join(self._chunks))

    @classmethod
    def _decode_object(cls, raw: bytes) -> dict[str, Any]:
        parsed = json.loads(raw.decode("utf-8"),
                            parse_constant=cls._reject_constant, object_pairs_hook=cls._unique_object)
        if not isinstance(parsed, dict):
            raise ValueError("Expected a JSON object")
        return parsed

    def _parse_output(self, raw: bytes) -> tuple[bool, str | None]:
        try:
            parsed = self._decode_object(raw)
        except (ValueError, RecursionError):
            return False, None
        return self._parse_object(parsed)

    def _parse_object(self, parsed: dict[str, Any]) -> tuple[bool, str | None]:
        if self.mode == "claude":
            session_id = parsed.get("session_id")
            text_val = parsed.get("result")
            subtype = parsed.get("subtype")
            failed = (parsed.get("type") == "result" and isinstance(subtype, str)
                      and (subtype == "error" or subtype.startswith("error_")))
            metadata = {key: parsed.get(key) for key in ("is_error", "num_turns", "subtype")}
            if "permission_denials" in parsed:
                metadata.update(action_evidence(parsed["permission_denials"]))
            if parsed.get("stop_reason") in ("max_tokens", "model_context_window_exceeded"):
                metadata["output_truncated"] = True
            completed = (
                parsed.get("type") == "result"
                and parsed.get("subtype") == "success"
                and parsed.get("is_error") is False
                and isinstance(text_val, str)
            )
        elif self.mode == "agy":
            session_id = parsed.get("conversation_id") or parsed.get("session_id")
            status = parsed.get("status")
            status = status.lower() if isinstance(status, str) else status
            text_val = parsed.get("response")
            if not isinstance(text_val, str) and parsed.get("status") not in ("SUCCESS", "ERROR"):
                # Older agy releases used alternate keys.
                text_val = next(
                    (parsed[k] for k in ("result", "text", "output") if isinstance(parsed.get(k), str)),
                    None,
                )
            metadata = {key: parsed[key] for key in ("status", "model", "is_error", "finished_reason") if key in parsed}
            if "denied_actions" in parsed:
                metadata.update(action_evidence(parsed["denied_actions"]))
            if parsed.get("finished_reason") in ("max_tokens", "length", "MAX_TOKENS"):
                metadata["output_truncated"] = True
            failed = status in ("error", "failed", "failure") or parsed.get("finished_reason") == "error"
            completed = (
                isinstance(session_id, str)
                and bool(session_id)
                and text_val is not None
                and parsed.get("is_error", False) is False
                and (
                    status in ("success", "completed", "ok")
                    or (parsed.get("type") == "result" and parsed.get("status") is None)
                )
            )
        elif self.mode == "grok":
            # Grok Build's non-streaming JSON result uses camelCase fields.
            if parsed.get("type") == "error":
                return False, self._error_text(parsed.get("message"))
            session_id = parsed.get("sessionId")
            text_val = parsed.get("text")
            stop_reason = parsed.get("stopReason")
            metadata = {}
            if stop_reason == "max_tokens":
                metadata["output_truncated"] = True
            failed = False
            completed = (
                isinstance(session_id, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id))
                and isinstance(text_val, str) and stop_reason in ("end_turn", "max_tokens")
            )
            if not completed:
                return False, None
        else:
            return False, None

        # A stream can have multiple result records. Its final answer may still
        # be usable, but there is no unambiguous usage for this invocation.
        self._terminal_count += 1
        if (self.mode == "claude" and self._terminal_count == 1 and parsed.get("type") == "result"
                and (completed or failed) and isinstance(session_id, str) and session_id):
            usage = parsed.get("modelUsage")
            models = model_labels(list(usage)) if isinstance(usage, dict) and len(usage) <= 8 else []
            if (models and all(isinstance(item, dict) for item in usage.values())
                    and ("model" not in parsed or
                         any(model_matches(model_label(parsed["model"]), model) is True for model in models))):
                metadata.update(models=models, model_source="modelUsage")
                if len(models) == 1:
                    metadata["model"] = models[0]
        elif self.mode == "claude" and "modelUsage" not in parsed and (label := model_label(parsed.get("model"))):
            metadata["model"] = label
        if not self.session_usage and self._terminal_count == 1 and (self.mode != "claude" or completed):
            if self.mode == "claude":
                metadata.update(reported_token_counts(parsed.get("usage"), self.mode))
            if (tokens := reported_usage_tokens(parsed.get("usage"), provider=self.mode)) is not None:
                metadata["usage_tokens"] = tokens
        text = text_val if isinstance(text_val, str) else ""
        terminal_error = None
        if failed or parsed.get("is_error") is True:
            errors = parsed.get("errors")
            values = [parsed.get("error"), *(errors[:8] if isinstance(errors, list) else [errors])]
            messages = [self._error_text(value) for value in values]
            explicit_error = " ".join(message for message in messages if message)
            terminal_error = explicit_error or text.strip()
            # Claude and agy can put a bare quota diagnostic in the answer field.
            # Preserve any separately reported result and any ambiguous answer text.
            if failed and not explicit_error and _QUOTA_ONLY_TERMINAL.fullmatch(terminal_error):
                text = ""
            completed = False
        self._output = JsonTerminalOutput(
            text, session_id if isinstance(session_id, str) else None,
            {key: value for key, value in metadata.items()
             if key in ("models", "denied_action_names") or value is None
             or isinstance(value, (bool, int, float, str))},
        )
        return completed, terminal_error[:4096] if terminal_error is not None else None

    @staticmethod
    def _error_text(value: object) -> str:
        if isinstance(value, str):
            return value[:4096]
        if isinstance(value, dict):
            return " ".join(str(value[key])[:1024] for key in ("code", "message", "type")
                            if type(value.get(key)) in (int, str))
        return ""

    @staticmethod
    def _reject_constant(value: str) -> None:
        raise ValueError(f"Invalid JSON constant: {value}")

    @staticmethod
    def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate JSON object key")
        return result

    def output_summary(self, max_bytes: int) -> JsonTerminalOutput | None:
        if self._output is None:
            return None
        raw = self._output.text.encode("utf-8", errors="replace")
        text = raw[:max_bytes].decode("utf-8", errors="ignore")
        if len(raw) > max_bytes or self._output.metadata.get("output_truncated") is True:
            text += OUTPUT_TRUNCATION_MARKER
        return JsonTerminalOutput(text, self._output.session_id, self._output.metadata)


def extract_retry_after_seconds(text: str) -> int | None:
    """Parse unambiguous numeric retry hints, bounded to one day."""
    match = re.search(
        r"(?i)\b(retry[- ]after[:\s]+|try again in\s+)([0-9]+)(?![\d.])"
        r"(?:[ \t]*(seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)\b)?(?![A-Za-z0-9])",
        text,
    )
    if match is None:
        return None
    prefix, digits, unit = match.groups()
    if unit is None and prefix.lower().startswith("try"):
        return None
    multiplier = {"m": 60, "h": 3600}.get((unit or "s")[0].lower(), 1)
    magnitude = int(digits.lstrip("0")[:6] or "0")
    return max(1, min(magnitude * multiplier, 86400))


@dataclass(frozen=True)
class AdapterManifest:
    """Versioned metadata and security declaration for built-in or third-party adapters."""

    adapter_name: str
    adapter_version: str = "0.1.0"
    contract_version: str = ADAPTER_CONTRACT_VERSION
    source: str = "external"  # builtin | local_plugin | external
    trusted: bool = False
    declared_permissions: tuple[str, ...] = ("subprocess",)
    requires_process_isolation: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "adapter_name": self.adapter_name,
            "adapter_version": self.adapter_version,
            "contract_version": self.contract_version,
            "source": self.source,
            "trusted": self.trusted,
            "declared_permissions": list(self.declared_permissions),
            "requires_process_isolation": self.requires_process_isolation,
        }


@dataclass(frozen=True)
class AdapterCapabilities:
    headless_exec: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    interactive_exec: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    streaming: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    structured_json: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    session_resume: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    readonly_sandbox: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    workspace_isolation: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    mcp_client: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    acp_support: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    lifecycle_hooks: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    quota_telemetry: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    reset_time_reporting: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    file_editing: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    tool_execution: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    director_capable: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    worker_capable: CapabilitySupport = CapabilitySupport.SUPPORTED

    def supports(self, capability_name: str, *, allow_partial: bool = True) -> bool:
        val = getattr(self, capability_name, CapabilitySupport.UNSUPPORTED)
        if not isinstance(val, CapabilitySupport):
            return False
        if val == CapabilitySupport.SUPPORTED:
            return True
        return allow_partial and val == CapabilitySupport.PARTIAL

    def to_dict(self) -> dict[str, str]:
        return {
            "headless_exec": self.headless_exec.value,
            "interactive_exec": self.interactive_exec.value,
            "streaming": self.streaming.value,
            "structured_json": self.structured_json.value,
            "session_resume": self.session_resume.value,
            "readonly_sandbox": self.readonly_sandbox.value,
            "workspace_isolation": self.workspace_isolation.value,
            "mcp_client": self.mcp_client.value,
            "acp_support": self.acp_support.value,
            "lifecycle_hooks": self.lifecycle_hooks.value,
            "quota_telemetry": self.quota_telemetry.value,
            "reset_time_reporting": self.reset_time_reporting.value,
            "file_editing": self.file_editing.value,
            "tool_execution": self.tool_execution.value,
            "director_capable": self.director_capable.value,
            "worker_capable": self.worker_capable.value,
        }


@dataclass(frozen=True)
class AdapterDiscovery:
    provider: str
    installed: bool
    binary_path: str | None
    version: str | None
    authenticated: bool | None  # True | False | None (unknown)
    auth_method: str | None
    capabilities: AdapterCapabilities
    notes: str = ""
    healthy: bool = True
    contract_version: str = ADAPTER_CONTRACT_VERSION
    profile: AgentProfile | None = None

    billing: BillingEvidence = field(default_factory=BillingEvidence)
    managed_execution_block: str | None = None
    project_context_blocked: bool = False
    settings_override_blocked: bool = False
    settings_override_names: tuple[str, ...] = field(default=(), kw_only=True)
    prelaunch_diagnostic: tuple[str, str] | None = field(default=None, kw_only=True)
    quota_account: tuple[str, str | None] | None = field(default=None, kw_only=True, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "installed": self.installed,
            "healthy": self.healthy,
            "contract_version": self.contract_version,
            "binary_path": self.binary_path,
            "version": self.version,
            "authenticated": self.authenticated,
            "auth_method": self.auth_method,
            "capabilities": self.capabilities.to_dict(),
            "profile": self.profile.to_dict() if self.profile else None,
            "billing_mode": self.billing.mode,
            "billing_evidence": sanitize_persisted_text(self.billing.summary, 200),
            "billing_provenance": self.billing.provenance,
            "managed_execution_supported": self.managed_execution_block is None,
            "managed_execution_block": self.managed_execution_block,
            "project_context_blocked": self.project_context_blocked,
            "settings_override_blocked": self.settings_override_blocked,
            "settings_override_names": list(self.settings_override_names),
            "refusal_reason": (
                "settings_override" if self.settings_override_blocked
                else ("project_context" if self.project_context_blocked else None)
            ),
            "notes": self.notes,
        }


@dataclass(frozen=True)
class ModelOption:
    id: str
    efforts: tuple[str, ...] = ()
    quota_scope: str = "default"
    billing_class: str = "subscription"


@dataclass(frozen=True)
class RunRequest:
    prompt: str
    working_dir: Path
    permission_scope: PermissionScope = PermissionScope.READ_ONLY
    timeout_seconds: int = 600
    model: str | None = None
    resume_session_id: str | None = None
    allow_paid_api_fallback: bool = False
    log_name: str | None = None
    idempotency_key: str | None = None
    attempt_number: int = 1
    profile_id: str | None = None
    env_overrides: dict[str, str] | None = None
    billing_check: Callable[[AdapterDiscovery], str | None] | None = field(default=None, repr=False, compare=False)
    # Receives the installation of a native CLI from each passed check directly before the process starts.
    on_installation: Callable[[InstalledFiles], None] | None = field(default=None, repr=False, compare=False)
    # Raises if a native CLI must not start any more. It is the last call before the process gate opens.
    launch_guard: Callable[[], None] | None = field(default=None, repr=False, compare=False)
    binary_path: str | None = field(default=None, repr=False, compare=False)
    project_root: Path | None = field(default=None, repr=False, compare=False)
    isolated_worktree: Path | None = field(default=None, repr=False, compare=False)
    quota_check: Callable[[QuotaSnapshot], None] | None = field(default=None, repr=False, compare=False)
    expected_state_roots: tuple[Path, Path, Path] | None = field(default=None, repr=False, compare=False)
    input_image: Path | None = field(default=None, repr=False, compare=False)
    effort: str | None = None
    authorize_in_process_launch: Callable[[Callable[[], None]], None] | None = field(
        default=None, repr=False, compare=False,
    )
    idle_timeout_seconds: int | None = None
    # Declared project-relative sources whose complete readings the adapter must report, with the
    # SHA-256 of their pinned content.
    source_receipts: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class RunResult:
    provider: str
    ok: bool
    output_text: str
    error_kind: ErrorKind = ErrorKind.NONE
    error_message: str | None = None
    returncode: int = 0
    provider_session_id: str | None = None
    retry_after_seconds: int | None = None
    duration_seconds: float = 0.0
    pid: int | None = None
    log_path: str | None = None
    raw_metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TerminalDiagnostic:
    kind: ErrorKind
    retry_after_seconds: int | None = None
    refresh_failed: bool = False

    @classmethod
    def classify(cls, text: str) -> TerminalDiagnostic:
        text = text[:65536]
        kind = classify_structured_error(text)
        retry = extract_retry_after_seconds(text) if kind == ErrorKind.QUOTA_EXHAUSTED else None
        return cls(kind, retry, kind == ErrorKind.AUTH_REQUIRED and bool(_SESSION_REFRESH_FAILURE.search(text)))


class StderrClassifier:
    """Classify a discarded stderr stream with bounded work and memory.

    The first candidates are classified while the stream drains and the last ones at the
    end, because providers print the terminal cause last. Only classified evidence is kept.
    """

    HEAD_BYTES = 256 * 1024
    TAIL_BYTES = 128 * 1024
    _PRIORITY = {ErrorKind.NETWORK_ERROR: 1, ErrorKind.QUOTA_EXHAUSTED: 2, ErrorKind.AUTH_REQUIRED: 3,
                 ErrorKind.POLICY_REFUSAL: 4}

    def __init__(self) -> None:
        self._diagnostic: TerminalDiagnostic | None = None
        self._retry_hint: int | None = None
        self._head = 0
        self._tail: deque[bytes] = deque()
        self._tail_bytes = 0

    def feed(self, record: bytes | None) -> None:
        for window in diagnostic_windows(record or b""):
            if self._head + len(window) <= self.HEAD_BYTES:
                self._head += len(window)
                self._classify(window)
                continue
            self._head = self.HEAD_BYTES
            self._tail.append(window)
            self._tail_bytes += len(window)
            while self._tail_bytes > self.TAIL_BYTES:
                self._tail_bytes -= len(self._tail.popleft())

    def result(self) -> TerminalDiagnostic | None:
        while self._tail:
            self._classify(self._tail.popleft())
        if self._diagnostic is None:
            return None
        retry = self._retry_hint if self._diagnostic.kind == ErrorKind.QUOTA_EXHAUSTED else None
        return replace(self._diagnostic, retry_after_seconds=retry)

    def _classify(self, window: bytes) -> None:
        text = window.decode("utf-8", errors="replace")
        candidate = TerminalDiagnostic.classify(text)
        if self._retry_hint is None:
            # Providers can report a retry header on its own line.
            self._retry_hint = candidate.retry_after_seconds or extract_retry_after_seconds(text)
        priority = self._PRIORITY.get(candidate.kind, 0)
        if priority and (self._diagnostic is None or priority > self._PRIORITY[self._diagnostic.kind]
                         or (candidate.kind == self._diagnostic.kind
                             and candidate.refresh_failed and not self._diagnostic.refresh_failed)):
            self._diagnostic = candidate


def classified_error_message(provider: str, kind: ErrorKind, *, refresh_failed: bool = False) -> str:
    if kind == ErrorKind.QUOTA_EXHAUSTED:
        return "Grok Build reported a usage or credit limit." if provider == "grok" else "Provider reported a usage limit."
    if kind == ErrorKind.AUTH_REQUIRED:
        if refresh_failed:
            return "Native session refresh failed. Sign in again in the provider CLI."
        return "Provider requires sign-in."
    return kind.value


def run_bounded_json(
    runner: ProcessRunner, argv: list[str], *, on_start=None, **kwargs,
) -> tuple[ProcessResult, TerminalDiagnostic | None]:
    """Discard raw streams after observing stdout and classifying bounded stderr."""
    proc = runner.run(
        argv, on_start=on_start if on_start is not None else lambda pid: None, retain_raw_output=False, **kwargs,
    )
    diagnostic = None
    if proc.stderr_error_kind is not None:
        diagnostic = TerminalDiagnostic(proc.stderr_error_kind, proc.stderr_retry_after_seconds, proc.stderr_refresh_failed)
    return proc, diagnostic


def parse_json_terminal(
    proc: ProcessResult, provider: str, *, observer_factory: Callable[[], BoundedJsonObserver] | None = None,
    stderr_diagnostic: TerminalDiagnostic | None = None,
    diagnose_failure: Callable[[ProcessResult, str | None, dict[str, Any]], TerminalDiagnostic] | None = None,
) -> RunResult:
    """Use the complete document's evidence and its bounded, extracted output."""
    validation = proc.stdout_validation
    summary = proc.stdout_json
    if validation is None:
        # Direct callers can provide a complete transcript without going through ProcessRunner.
        validation = (False, None)
        if not proc.stdout_truncated:
            observer = observer_factory() if observer_factory else BoundedJsonObserver(provider)
            observer.feed(proc.stdout)
            validation = observer.result()
            summary = observer.output_summary(DEFAULT_MAX_OUTPUT_BYTES)

    completed, terminal_error = validation
    output = summary.text if summary else ""
    metadata = dict(summary.metadata) if summary else {}
    if output and "final_message" not in metadata:
        metadata["final_message"] = output.strip()
    diagnostic = None
    if not (proc.output_incomplete or proc.canceled or proc.timed_out):
        if stderr_diagnostic is not None and stderr_diagnostic.kind == ErrorKind.POLICY_REFUSAL:
            diagnostic = stderr_diagnostic
        elif diagnose_failure and (terminal_error is not None or proc.returncode != 0):
            diagnostic = diagnose_failure(proc, terminal_error, metadata)
        elif terminal_error and terminal_error.strip():
            diagnostic = TerminalDiagnostic.classify(terminal_error)
            if diagnostic.kind == ErrorKind.QUOTA_EXHAUSTED and _POLICY_CODES.search(proc.stderr):
                diagnostic = TerminalDiagnostic(ErrorKind.POLICY_REFUSAL)
        elif terminal_error is not None:
            diagnostic = stderr_diagnostic or TerminalDiagnostic.classify(proc.stderr)
        elif proc.returncode != 0:
            diagnostic = stderr_diagnostic or TerminalDiagnostic.classify(proc.stderr.strip() or proc.stdout)
    error = diagnostic.kind if diagnostic is not None else classify_terminal_result(proc, terminal_error)
    reason = None
    if error == ErrorKind.NONE and not completed:
        error = ErrorKind.PROCESS_ERROR
        reason = "Missing or invalid terminal result"
        metadata["parse_error"] = reason
    elif not diagnose_failure and terminal_error and terminal_error.strip() and not (
        proc.output_incomplete or proc.canceled or proc.timed_out
    ):
        reason = sanitize_persisted_text(terminal_error)
    ok = proc.returncode == 0 and error == ErrorKind.NONE
    if ok and not output.removesuffix(OUTPUT_TRUNCATION_MARKER).strip():
        # The CLI completed its protocol but returned no answer. Core decides the task state.
        metadata["missing_final_message"] = True
    return RunResult(
        provider=provider,
        ok=ok,
        output_text=output,
        error_kind=error,
        error_message=None if ok else reason or classified_error_message(
            provider, error, refresh_failed=diagnostic is not None and diagnostic.refresh_failed,
        ),
        returncode=proc.returncode,
        provider_session_id=summary.session_id if summary else None,
        retry_after_seconds=diagnostic.retry_after_seconds if diagnostic else None,
        duration_seconds=proc.duration_seconds,
        pid=proc.pid,
        log_path=proc.log_path,
        raw_metadata=metadata,
    )


def run_probe_cmd(
    argv: list[str], timeout: float = 10, *, strip_env_keys: tuple[str, ...] = (),
    context: NativeContext | None = None,
    cwd: Path | None = None,
    max_output_bytes: int = 262_144,
    raise_on_timeout: bool = False,
) -> tuple[int, str, str]:
    try:
        if context is not None:
            context.verify()
        proc = subprocess.Popen(
            argv,
            cwd=cwd if cwd is not None else (context.cwd if context else Path("/")),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=strip_free_tier_credentials(context.env) if context else build_sanitized_env(strip_env_keys=strip_env_keys),
            shell=False,
            start_new_session=True,
        )
    except OSError as exc:
        return -1, "", str(exc)

    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    out_state = {"bytes": 0, "truncated": False}
    err_state = {"bytes": 0, "truncated": False}

    def _drain(stream: Any, chunks: list[bytes], state: dict[str, int | bool]) -> None:
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                cur = int(state["bytes"])
                if cur < max_output_bytes:
                    keep = max_output_bytes - cur
                    chunks.append(chunk[:keep])
                    if len(chunk) > keep:
                        state["truncated"] = True
                else:
                    state["truncated"] = True
                state["bytes"] = cur + len(chunk)
        except OSError:
            pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks, out_state), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks, err_state), daemon=True)
    t_out.start()
    t_err.start()

    plat = get_platform()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        plat.terminate_process_group(proc.pid, grace_seconds=0.2)
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass
        if raise_on_timeout:
            raise TimeoutError("Provider metadata probe timed out") from None
        return -1, "", f"Probe command timed out after {timeout}s"
    finally:
        if proc.poll() is not None and plat.is_process_group_alive(proc.pid):
            plat.terminate_process_group(proc.pid, grace_seconds=0.1)
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    if out_state["truncated"] or err_state["truncated"]:
        return -1, "", "Probe command output exceeded maximum byte limit"
    out_text = b"".join(out_chunks).decode("utf-8", errors="replace").strip()
    err_text = b"".join(err_chunks).decode("utf-8", errors="replace").strip()
    return proc.returncode if proc.returncode is not None else -1, out_text, err_text


def format_unsupported_effort_message(adapter_name: str, supported_efforts: Iterable[str]) -> str:
    """Format an unsupported-effort error with the model's supported effort levels."""
    efforts = tuple(dict.fromkeys(str(item) for item in supported_efforts if item))
    if efforts:
        return (
            f"Adapter {adapter_name!r} does not support the requested effort for this model "
            f"(supported efforts: {', '.join(efforts)})"
        )
    return (
        f"Adapter {adapter_name!r} does not support the requested effort for this model "
        "(this model supports no effort levels)"
    )


class BaseAdapter(ABC):
    accepts_image_input = False
    """Versioned Universal AgentAdapter contract implemented by every CLI or plugin adapter."""

    contract_version: str = ADAPTER_CONTRACT_VERSION
    adapter_version: str = "0.1.0"
    name: str = ""
    binary_name: str = ""
    provider_name: str = ""
    default_model: str = "default"
    quota_model: QuotaModelType = QuotaModelType.SUBSCRIPTION
    uses_native_context: bool = False
    uses_live_model_catalog: bool = False
    supports_progress_timeout: bool = False
    supports_source_read_receipt: bool = False
    # Oldest CLI version whose read events were checked against a real installation.
    source_receipt_min_version: tuple[int, ...] | None = None
    source_reads_normalize_text: bool = False
    # Largest source the CLI can show its model in one reading, if below the general limit.
    source_receipt_max_bytes: int | None = None
    # Whether the proof lies in a record that the CLI writes to its own home. The OS read-only sandbox prevents that.
    source_receipt_needs_home_writes = False
    startup_stderr_banner: str | None = None
    managed_execution_block: str | None = None
    explicit_dispatch_only: bool = False
    config_root: Path | None = None
    _config_root_env_key: str | None = None

    def source_record_refusal(self) -> str | None:
        """Explain why a record that holds the proof cannot be relied on, or return None. No CLI starts."""
        return None

    def source_receipt_refusal(self, version: str | None) -> str | None:
        """Explain why the CLI with this reported version cannot prove source readings, or return None."""
        return self._version_refusal(version) or self.source_record_refusal()

    def _version_refusal(self, version: str | None) -> str | None:
        minimum = self.source_receipt_min_version
        if minimum is None:
            return None
        match = _CLI_VERSION.fullmatch((version or "").strip())
        number = tuple(map(int, match.group(1, 2, 3))) if match else None
        # A prerelease of the oldest supported version is older than that version.
        if number is not None and (number > minimum or number == minimum and not match[4]):
            return None
        return ("Source-read receipts need CLI version " + ".".join(map(str, minimum)) + " or later; the installed "
                + ("version is older." if match else "version could not be verified."))

    def _receipt_denial(self, reason: str, version: str | None) -> RunResult:
        diagnostic = (("version_probe", "metadata_probe_failed") if self._version_refusal(version)
                      else ("provider_context", "provider_context_invalid"))
        return RunResult(self.name, False, "", ErrorKind.PROCESS_ERROR, reason, returncode=-1,
                         raw_metadata=prelaunch_denial_metadata(*diagnostic))

    def model_catalog(self) -> tuple[ModelOption, ...]:
        """Return supported model overrides and their effort levels without probing."""
        return ()

    def validate_model_selection(self, model: str | None, effort: str | None, *, probe: bool = True) -> None:
        validate_option_operand(model, "model")
        validate_option_operand(effort, "effort")
        catalog = None
        if probe and self.uses_live_model_catalog and (model not in (None, "default") or effort is not None):
            try:
                context = self.native_context(Path("/"))
                if context is not None:
                    catalog = self.live_model_catalog(context, self.discover_native(context))
            except ProviderContextError:
                pass  # Managed launch validates again in the actual project context.
        self._validate_model_catalog_selection(model, effort, catalog)

    def validate_passive_model_selection(self, model: str | None, effort: str | None) -> None:
        if self.uses_live_model_catalog:
            BaseAdapter.validate_model_selection(self, model, effort, probe=False)
        else:
            self.validate_model_selection(model, effort)

    def live_model_catalog(self, context: NativeContext, discovery: AdapterDiscovery) -> tuple[ModelOption, ...] | None:
        return None

    def _validate_model_catalog_selection(
        self, model: str | None, effort: str | None, catalog: tuple[ModelOption, ...] | None = None,
    ) -> None:
        model_id = self.default_model if model is None else model
        options = self.model_catalog() if catalog is None else catalog
        option = next((item for item in options if item.id == model_id), None)
        if option is None and model not in (None, "default"):
            raise ValueError(f"Adapter {self.name!r} does not support the requested model")
        if effort is not None and (option is None or effort not in option.efforts):
            supported = option.efforts if option is not None else ()
            raise ValueError(format_unsupported_effort_message(self.name, supported))

    def default_profile(self) -> AgentProfile:
        return AgentProfile(
            profile_id=self.name,
            agent=self.binary_name or self.name,
            provider=self.provider_name or self.name,
            model=self.default_model,
            auth_profile="default",
            quota_pool=f"{self.provider_name or self.name}:default",
        )

    def manifest(self) -> AdapterManifest:
        return AdapterManifest(
            adapter_name=self.name,
            adapter_version=self.adapter_version,
            contract_version=self.contract_version,
            declared_permissions=("subprocess", "workspace_read"),
            requires_process_isolation=False,
        )

    def health_check(self) -> dict[str, Any]:
        """Verify adapter availability and auth health safely."""
        disc = self.discover()
        return {
            "adapter": self.name,
            "contract_version": self.contract_version,
            "installed": disc.installed,
            "authenticated": disc.authenticated,
            "healthy": bool(disc.healthy and disc.installed and disc.authenticated is not False),
            "notes": disc.notes,
        }

    @abstractmethod
    def capabilities(self) -> AdapterCapabilities:
        """Return explicit capability declarations (never omit unsupported features)."""

    @abstractmethod
    def discover(self) -> AdapterDiscovery:
        """Discover installation, version, and official auth state without printing secrets."""

    def discover_for(
        self,
        cwd: Path,
        *,
        project_root: Path | None = None,
        expected_state_roots: tuple[Path, Path, Path] | None = None,
    ) -> AdapterDiscovery:
        return self.discover()

    def native_context(
        self,
        cwd: Path,
        *,
        project_root: Path | None = None,
        expected_state_roots: tuple[Path, Path, Path] | None = None,
    ) -> NativeContext | None:
        binary = self._find_binary()
        if binary is None:
            return None
        env_overrides = None
        if self.config_root is not None and self._config_root_env_key is not None:
            env_overrides = {self._config_root_env_key: str(self.config_root)}
        return NativeContext.capture(
            self.name, cwd, binary,
            build_sanitized_env(
                env_overrides=env_overrides,
                strip_env_keys=self.strip_env_keys(False),
                allow_env_keys=self.allow_env_keys(False),
            ),
            project_root=project_root,
            expected_state_roots=expected_state_roots,
        )

    def native_version(self, context: NativeContext, *, cwd: Path | None = None) -> str | None:
        """Read the version line of the CLI without looking at its account."""
        rc, out, _ = run_probe_cmd([context.binary, "--version"], context=context, cwd=cwd)
        version = out.splitlines()[0] if rc == 0 and out else None
        if _RECEIPTS_REQUIRED.get() and (reason := self.source_receipt_refusal(version)):
            raise SourceReceiptVersionError(reason, version)
        return version

    def discover_native(self, context: NativeContext | None) -> AdapterDiscovery:
        return self.discover()

    @abstractmethod
    def build_command(self, request: RunRequest) -> list[str]:
        """Build a safe argument vector (`shell=False`) for headless execution."""

    @abstractmethod
    def parse_output(self, proc: ProcessResult) -> RunResult:
        """Parse stdout/stderr and normalize exit/error classification."""

    def strip_env_keys(self, allow_paid_api_fallback: bool) -> tuple[str, ...]:
        """Return API-key env vars to strip when paid API fallback is disabled."""
        return ()

    def probe_quota_for(
        self,
        *,
        expected_state_roots: tuple[Path, Path, Path] | None = None,
    ) -> QuotaSnapshot:
        return self.probe_quota()

    def probe_quota(self) -> QuotaSnapshot:
        """Return normalized quota snapshot. Honest `unknown` when CLI has no official API."""
        disc = self.discover()
        if not disc.installed:
            return QuotaSnapshot(
                provider=self.name,
                availability=Availability.OFFLINE,
                observed_at=utc_now_iso(),
                source="discovery",
                confidence="high",
                error_message=f"{self.binary_name} binary not found",
            )
        if disc.authenticated is False:
            return QuotaSnapshot(
                provider=self.name,
                availability=Availability.AUTH_REQUIRED,
                observed_at=utc_now_iso(),
                source="discovery",
                confidence="high",
                error_message="Official CLI session not authenticated",
            )
        return QuotaSnapshot(
            provider=self.name,
            availability=Availability.UNKNOWN,
            observed_at=utc_now_iso(),
            source="cli_no_official_quota_api",
            confidence="unknown",
            quota_pool=self.default_profile().effective_quota_pool,
            quota_model=self.quota_model,
        )

    def check_native_launch(
        self, request: RunRequest, discovery: AdapterDiscovery, *, context: NativeContext | None = None,
    ) -> RunResult | None:
        """Allow native adapters to reject a request based on current probe evidence."""
        return None

    def _build_native_command(self, request: RunRequest) -> list[str]:
        return self.build_command(request)

    def execute(
        self,
        request: RunRequest,
        runner: ProcessRunner,
        *,
        on_start=None,
        cancel_event=None,
        is_canceled_fn=None,
        on_output_chunk=None,
    ) -> RunResult:
        if request.effort is not None and not self.uses_live_model_catalog:
            self.validate_model_selection(request.model, request.effort)
        if request.allow_paid_api_fallback:
            raise ValueError("Paid API fallback is not supported in Oksoko v0.1")
        if self.managed_execution_block:
            return RunResult(self.name, False, "", ErrorKind.AUTH_REQUIRED, self.managed_execution_block,
                             returncode=-1, raw_metadata={"admission_denied": True})
        if request.env_overrides and set(request.env_overrides) & {
            "HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "PATH",
        }:
            return RunResult(self.name, False, "", ErrorKind.AUTH_REQUIRED,
                             "Execution environment cannot override the observed provider identity",
                             returncode=-1,
                             raw_metadata=prelaunch_denial_metadata("provider_context", "provider_context_invalid"))
        context = None
        if self.uses_native_context:
            if set(request.env_overrides or ()) - MANAGED_WORKER_ENV_KEYS:
                return RunResult(self.name, False, "", ErrorKind.AUTH_REQUIRED,
                                 "Execution environment cannot override the native provider context",
                                 returncode=-1,
                                 raw_metadata=prelaunch_denial_metadata("provider_context", "provider_context_invalid"))
            diagnostic = ("provider_context", "provider_context_invalid")
            try:
                context = self.native_context(
                    request.working_dir,
                    project_root=request.project_root,
                    expected_state_roots=request.expected_state_roots,
                )
                if context is None:
                    raise ProviderContextError("Native provider executable is unavailable")
                diagnostic = ("metadata_discovery", "provider_context_changed")
                with require_receipt_version(bool(request.source_receipts)):
                    discovery = self.discover_native(context)
                context.verify()
                if self.config_root is not None and discovery.authenticated is False:
                    diagnostic = discovery.prelaunch_diagnostic or ("provider_context", "provider_context_invalid")
                    raise ProviderContextError(discovery.notes or "Bound auth profile is not authenticated")
                if not discovery.healthy:
                    diagnostic = ("version_probe", "metadata_probe_failed")
                    raise ProviderContextError("Native provider version cannot be verified")
            except SourceReceiptVersionError as exc:
                # The CLI can have changed since the review was planned.
                return self._receipt_denial(str(exc), exc.version)
            except ProviderContextError as exc:
                return RunResult(
                    self.name, False, "", ErrorKind.AUTH_REQUIRED, str(exc),
                    returncode=-1,
                    raw_metadata={
                        **prelaunch_denial_metadata(*diagnostic),
                        "project_context_blocked": exc.project_scoped,
                    },
                )
        else:
            discovery = self.discover()
        if request.source_receipts and (reason := self.source_receipt_refusal(discovery.version)):
            return self._receipt_denial(reason, discovery.version)
        reported = request.billing_check(discovery) if request.billing_check else None
        if discovery.billing.mode == "paid_api":
            reason = "Paid API or Console sessions are blocked"
        elif request.billing_check:
            reason = reported
        elif discovery.billing.mode != "subscription":
            reason = "No verified subscription or scoped billing acknowledgement"
        else:
            reason = None
        if reason:
            diagnostic = discovery.prelaunch_diagnostic or ("billing", "billing_denied")
            return RunResult(self.name, False, "", ErrorKind.AUTH_REQUIRED, reason,
                             returncode=-1,
                             raw_metadata=prelaunch_denial_metadata(*diagnostic))
        if context and (denial := self.check_native_launch(request, discovery, context=context)) is not None:
            return denial
        if context and self.uses_live_model_catalog and (request.model not in (None, "default") or request.effort is not None):
            try:
                validate_option_operand(request.model, "model")
                validate_option_operand(request.effort, "effort")
                catalog = self.live_model_catalog(context, discovery)
                self._validate_model_catalog_selection(request.model, request.effort, catalog)
            except ProviderContextError as exc:
                return RunResult(self.name, False, "", ErrorKind.AUTH_REQUIRED, str(exc), returncode=-1,
                                 raw_metadata=prelaunch_denial_metadata("model_catalog", "provider_context_changed"))
            except ValueError as exc:
                return RunResult(self.name, False, "", ErrorKind.PROCESS_ERROR, str(exc), returncode=-1,
                                 raw_metadata=prelaunch_denial_metadata("model_catalog", "model_unverified"))
        argv = self._build_native_command(replace(request, binary_path=context.binary)) if context else self.build_command(request)
        allow_keys = self.allow_env_keys(request.allow_paid_api_fallback)

        launch_diagnostic = ("launch_verification", "provider_context_changed")

        def verify_launch() -> None:
            nonlocal launch_diagnostic
            launch_diagnostic = ("launch_verification", "provider_context_changed")
            context.verify()
            if request.billing_check and (reason := request.billing_check(discovery)):
                launch_diagnostic = ("launch_billing", "billing_denied")
                raise ProviderContextError(reason)
            context.verify()  # The check of the account takes time, in which the CLI or its settings can change.
            if request.launch_guard:
                # This compares the reviewers and the sources. Only a short look at the files of the CLI may follow.
                request.launch_guard()
                context.verify_files()
            if request.on_installation and (installed := context.installed_files()) is not None:
                request.on_installation(installed)

        preparation = (
            {
                "prepared_env": {**context.env, **(request.env_overrides or {})},
                "launch_check": verify_launch,
                "pre_commit_check": context.verify,
            }
            if context
            else {}
        )
        try:
            proc = runner.run(
                argv,
                cwd=context.cwd if context else request.working_dir,
                timeout_seconds=request.timeout_seconds,
                idle_timeout_seconds=request.idle_timeout_seconds if self.supports_progress_timeout else None,
                read_only=request.permission_scope != PermissionScope.WORKSPACE_WRITE,
                startup_stderr_banner=self.startup_stderr_banner,
                env_overrides=request.env_overrides,
                strip_env_keys=self.strip_env_keys(request.allow_paid_api_fallback),
                allow_env_keys=allow_keys,
                on_start=on_start,
                cancel_event=cancel_event,
                is_canceled_fn=is_canceled_fn,
                on_output_chunk=on_output_chunk,
                log_name=request.log_name,
                stdout_observer=self._request_observer(request),
                **preparation,
            )
        except ProviderContextError as exc:
            return RunResult(
                self.name, False, "", ErrorKind.AUTH_REQUIRED, str(exc),
                returncode=-1,
                raw_metadata={
                    **prelaunch_denial_metadata(*launch_diagnostic),
                    "project_context_blocked": exc.project_scoped,
                },
            )
        if proc.output_incomplete and not (proc.canceled or proc.timed_out):
            return RunResult(
                provider=self.name, ok=False, output_text="", error_kind=ErrorKind.PROCESS_ERROR,
                error_message="Provider output stream could not be read completely",
                returncode=proc.returncode, duration_seconds=proc.duration_seconds,
                pid=proc.pid, log_path=proc.log_path,
            )
        return self.parse_output(proc)

    def stdout_observer(self):
        """Optionally validate framed stdout independently of the display buffer."""
        return None

    def _request_observer(self, request: RunRequest):
        observer = self.stdout_observer()
        if request.resume_session_id and isinstance(observer, BoundedJsonObserver):
            observer.session_usage = True
        return observer

    def allow_env_keys(self, allow_paid_api_fallback: bool) -> tuple[str, ...]:
        """Optional env vars explicitly needed by this adapter (paid API keys only if allowed)."""
        return ()

    def _find_binary(self) -> str | None:
        found, platform = find_executable_on_path(self.binary_name), get_platform()
        search = find_windows_cli if platform.os_family == "windows" else find_posix_cli
        return search(self.binary_name, found, platform.candidate_bin_dirs(Path.home()))


# Public SDK alias matching architectural specification
AgentAdapter = BaseAdapter
