"""OpenAI Codex CLI adapter (`codex`)."""

from __future__ import annotations

import json
import os
import re
import selectors
import subprocess
import time
from collections import deque
from contextlib import suppress
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any

from oksoko.client_evidence import action_labels
from oksoko import __version__
from oksoko.free_tier import strip_free_tier_credentials
from oksoko.adapters.base import (
    AdapterCapabilities,
    AdapterDiscovery,
    BaseAdapter,
    ModelOption,
    RunRequest,
    RunResult,
    BoundedJsonObserver,
    TerminalDiagnostic,
    classified_error_message,
    classify_terminal_result,
    extract_retry_after_seconds,
    reported_usage_tokens,
    run_probe_cmd,
    without_records,
)
from oksoko.adapters.codex_sessions import OUTPUT_TOKEN_LIMIT, shown_reads, unusable_sessions
from oksoko.adapters.context import NativeContext, has_git_marker, quota_digest, quota_identifier, unique_provider_json
from oksoko.billing import codex_billing
from oksoko.config import CONVERSATION_WORKSPACE_NAME
from oksoko.models import (
    Availability,
    CapabilitySupport,
    ErrorKind,
    PermissionScope,
    QuotaModelType,
    QuotaSnapshot,
    QuotaWindow,
    utc_now_iso,
)
from oksoko.platform import get_platform
from oksoko.proof import MAX_CHECK_COMMANDS, recorded_command
from oksoko.council_sources import SourceRead, observed_source_read
from oksoko.runner import (
    DEFAULT_MAX_OUTPUT_BYTES, MAX_RECORD_BYTES, OUTPUT_TRUNCATION_MARKER,
    JsonTerminalOutput, ProcessProgress, ProcessResult, build_sanitized_env, reported_token_counts,
)
from oksoko.security import redact_secrets, validate_option_operand

if TYPE_CHECKING:
    from oksoko.warm_codex import WarmCodexPool, WarmTurnResult


def _format_window_name(duration_mins: int | None, fallback: str) -> str:
    if not isinstance(duration_mins, int) or duration_mins <= 0:
        return fallback
    if duration_mins % 1440 == 0:
        return f"{duration_mins // 1440}d"
    if duration_mins % 60 == 0:
        return f"{duration_mins // 60}h"
    return f"{duration_mins}m"


def _unix_to_iso(ts: Any) -> str | None:
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return None
    if not 0 < ts < 253402300800:
        return None
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def parse_codex_rate_limits_response(
    result: dict[str, Any],
    *,
    provider: str = "codex",
    quota_pool: str = "openai:default",
    quota_account: tuple[str, str | None] | None = None,
) -> QuotaSnapshot:
    """Parse an official `codex app-server` `account/rateLimits/read` result into a QuotaSnapshot."""
    rl = result.get("rateLimits")
    if not isinstance(rl, dict):
        by_id = result.get("rateLimitsByLimitId")
        if isinstance(by_id, dict):
            rl = by_id.get("codex") or next((v for v in by_id.values() if isinstance(v, dict)), None)
    has_payload = isinstance(rl, dict)
    if not has_payload:
        rl = {}

    windows: list[QuotaWindow] = []
    for key in ("primary", "secondary"):
        raw_win = rl.get(key)
        if not isinstance(raw_win, dict):
            continue
        used_pct = raw_win.get("usedPercent")
        if isinstance(used_pct, bool) or not isinstance(used_pct, (int, float)):
            continue
        if not 0 <= used_pct <= 100:
            continue
        rem_pct = 100.0 - used_pct
        name = _format_window_name(raw_win.get("windowDurationMins"), key)
        windows.append(
            QuotaWindow(
                name=name,
                remaining_pct=rem_pct,
                used=float(used_pct),
                limit=100.0,
                unit="percent",
                reset_at=_unix_to_iso(raw_win.get("resetsAt")),
            )
        )

    individual = rl.get("individualLimit") or result.get("individualLimit")
    if isinstance(individual, dict):
        remaining = individual.get("remainingPercent")
        if type(remaining) in (int, float) and 0 <= remaining <= 100:
            windows.append(QuotaWindow(
                name="individual", remaining_pct=float(remaining), used=100.0 - remaining,
                limit=100.0, unit="percent", reset_at=_unix_to_iso(individual.get("resetsAt")),
            ))
    permission_present = "ordinaryUsageAllowed" in result or "ordinaryUsageAllowed" in rl
    permissions = (result.get("ordinaryUsageAllowed"), rl.get("ordinaryUsageAllowed"))
    permission = False if any(item is False for item in permissions) else next(
        (item for item in permissions if type(item) is bool), None,
    )
    ordinary = permission if type(permission) is bool else None
    reached_types = [obj["rateLimitReachedType"] for obj in (rl, result) if obj.get("rateLimitReachedType")]
    reached_type = reached_types[0] if reached_types else None
    spend_reached = any(source.get("spendControlReached") is True for source in (rl, result))
    plan_type = rl.get("planType")
    account_ids = [obj.get("accountId") for obj in (result, rl) if obj.get("accountId") is not None]
    account = quota_identifier(*account_ids)
    local_scope, local_seat = quota_account or ("unknown", None)
    account_scope = "codex:" + quota_digest(account) if account else local_scope
    seat_scope = local_seat if (account_scope == local_scope and (account or not account_ids)
                                and plan_type in (None, "team", "business", "enterprise", "edu")) else None
    # A plan with contradictory seat evidence cannot establish personal scope.
    subscription_plan = (
        plan_type if isinstance(plan_type, str) and plan_type and (local_seat is None or seat_scope is not None)
        else None
    )
    has_exhausted_window = any(w.remaining_pct == 0 for w in windows)
    seat_scoped_denial = bool(seat_scope and not spend_reached and reached_types and all(
        reason == reached_type and (
            reason in ("rate_limit_reached", "workspace_member_usage_limit_reached")
            or (reason == "workspace_owner_credits_depleted" and has_exhausted_window)
        ) for reason in reached_types
    ))
    model_ids = [obj[key] for obj in (result, rl) for key in ("modelId", "model")
                 if obj.get(key) is not None]
    model_scope = "default"
    if model_ids:
        model_scope = (model_ids[0] if all(isinstance(item, str) and item.strip() and item == model_ids[0]
                                          for item in model_ids) else "unknown")

    provider_denied = ordinary is False or spend_reached or bool(reached_type)
    if provider_denied or any(
        w.remaining_pct is not None and w.remaining_pct <= 0.0 for w in windows
    ):
        availability = Availability.EXHAUSTED
        confidence = "high"
    elif windows and (not permission_present or ordinary is True):
        availability = Availability.AVAILABLE
        confidence = "high"
    else:
        availability = Availability.UNKNOWN
        confidence = "unknown"

    return QuotaSnapshot(
        provider=provider,
        availability=availability,
        observed_at=utc_now_iso(),
        ttl_seconds=300,
        source="codex_app_server:account/rateLimits/read",
        confidence=confidence,
        account_scope=account_scope,
        seat_scope=seat_scope,
        seat_scoped_denial=seat_scoped_denial,
        codex_included_meter=(
            rl.get("limitId") == "codex"
            and result.get("limitId") in (None, "codex")
            and model_scope == "default"
            and ordinary is True
        ),
        model_scope=model_scope,
        quota_pool=quota_pool,
        subscription_plan=subscription_plan,
        quota_model=QuotaModelType.SUBSCRIPTION,
        ordinary_usage_allowed=ordinary,
        provider_denied=provider_denied,
        windows=tuple(windows),
        error_message=(
            str(reached_type) if reached_type else
            "Missing rateLimits payload in app-server response"
            if not has_payload and availability == Availability.UNKNOWN else None
        ),
    )


def _query_codex_app_server_rate_limits(
    binary: str,
    *,
    timeout_seconds: float = 8.0,
    strip_env_keys: tuple[str, ...] = (),
    context: NativeContext | None = None,
) -> dict[str, Any] | None:
    """Query `codex app-server` `account/rateLimits/read` over stdio with zero model calls."""
    return _query_codex_app_server(
        binary, "account/rateLimits/read", {"excludeResetCreditDetails": True},
        timeout_seconds=timeout_seconds, strip_env_keys=strip_env_keys, context=context,
    )


def _query_codex_app_server(
    binary: str, method: str, params: dict[str, Any], *, timeout_seconds: float = 8.0,
    strip_env_keys: tuple[str, ...] = (), context: NativeContext | None = None,
) -> dict[str, Any] | None:
    """Query bounded, read-only app-server metadata."""
    if context is not None:
        context.verify()
    windows = os.name == "nt"
    launch_options = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if windows else {"start_new_session": True}
    )
    try:
        proc = subprocess.Popen(
            [binary, "-c", "mcp_servers={}", "app-server"],
            cwd=context.cwd if context else Path("/"),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=strip_free_tier_credentials(context.env) if context else build_sanitized_env(strip_env_keys=strip_env_keys),
            **launch_options,
        )
    except OSError:
        return None
    sel: selectors.BaseSelector | None = None
    try:
        assert proc.stdin is not None and proc.stdout is not None
        deadline = time.monotonic() + timeout_seconds
        fd = proc.stdout.fileno()
        if windows:
            # Windows selectors support sockets only. Check the pipe before reading it.
            from oksoko._windows import pipe_readable
        else:
            sel = selectors.DefaultSelector()
            sel.register(fd, selectors.EVENT_READ)

        def _send(obj: dict[str, Any]) -> None:
            proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
            proc.stdin.flush()

        buf = b""

        def _read_until_id(target_id: int) -> dict[str, Any] | None:
            nonlocal buf
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                while b"\n" in buf:
                    raw_line, buf = buf.split(b"\n", 1)
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line, object_pairs_hook=unique_provider_json)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(msg, dict) and msg.get("id") == target_id:
                        return msg
                if sel is None:
                    if not pipe_readable(fd):
                        time.sleep(min(0.02, remaining))
                        continue
                elif not sel.select(min(0.25, remaining)):
                    continue
                chunk = os.read(fd, 8192)
                if not chunk:
                    return None
                if len(buf) + len(chunk) > 1_048_576:
                    return None
                buf += chunk

        _send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"clientInfo": {"name": "oksoko", "version": __version__}},
            }
        )
        init_resp = _read_until_id(1)
        if not init_resp or "error" in init_resp or "result" not in init_resp:
            return None

        _send({"jsonrpc": "2.0", "method": "initialized"})
        models: list[Any] = []
        cursors: set[str] = set()
        for request_id in range(2, 18):
            _send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            response = _read_until_id(request_id)
            result = response.get("result") if response and "error" not in response else None
            if not isinstance(result, dict):
                return None
            if method != "model/list":
                return result
            page = result.get("data")
            if not isinstance(page, list) or len(models) + len(page) > 1024:
                return None
            models.extend(page)
            cursor = result.get("nextCursor")
            if cursor is None:
                return {"data": models}
            if not isinstance(cursor, str) or not cursor or len(cursor) > 1024 or cursor in cursors:
                return None
            cursors.add(cursor)
            params = {**params, "cursor": cursor}
        return None
    except (OSError, ValueError):
        return None
    finally:
        if sel is not None:
            with suppress(OSError):
                sel.close()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                with suppress(OSError):
                    stream.close()
        # A new POSIX session has the child's PID as its process group ID.
        # Windows probes launched directly may have no Job Object to terminate.
        group_stopped = False
        with suppress(OSError):
            group_stopped = get_platform().terminate_process_group(proc.pid, grace_seconds=1.0)
        if not group_stopped:
            with suppress(OSError):
                proc.kill()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            with suppress(OSError, subprocess.TimeoutExpired):
                proc.kill()
                proc.wait(timeout=1.0)


_BENIGN_CODEX_EVENT_RE = re.compile(r"^(?:codex|response)\.[A-Za-z0-9_.-]{1,64}$")
_TRANSIENT_RECONNECT_RE = re.compile(r"^reconnecting\b", re.IGNORECASE)
_MAX_INVALID_REASON_CHARS = 48

# Duplicate JSON keys fail closed wherever the observer derives protocol meaning: the event
# envelope, the ``item`` object, and these subtrees. Other nested payloads (tool arguments,
# results, metadata) are never interpreted, so a duplicate there is recorded but tolerated.
_PROTECTED_EVENT_SUBTREES = frozenset({
    "type", "thread_id", "session_id", "usage", "error", "code", "message", "status", "exit_code", "command",
})
_PROTECTED_ITEM_SUBTREES = frozenset({
    "type", "id", "text", "status", "exit_code", "command", "error", "changes", "server", "tool",
})
# ``codex exec --json`` writes the ID of the item and then the ID of the search under the same key.
# The observer derives nothing from these items, so neither ID can change what it reports.
_REPEATED_ID_ITEMS = frozenset({"web_search"})
_DIAGNOSTIC_JSON_KEYS = _PROTECTED_EVENT_SUBTREES | _PROTECTED_ITEM_SUBTREES | frozenset({
    "item", "metadata", "arguments", "result", "content", "items", "aggregated_output", "path", "kind",
    "input_tokens", "cached_input_tokens", "output_tokens", "total_tokens", "input_tokens_details",
    "output_tokens_details", "cached_tokens", "reasoning_tokens", "details",
})
_DIAGNOSTIC_EVENT_TYPES = frozenset({
    "thread.started", "turn.started", "turn.completed", "turn.failed",
    "item.started", "item.updated", "item.completed", "error",
    "response.created", "response.completed", "response.failed", "codex.error",
})
_MAX_KEY_PATH_CHARS = 128
_MAX_DUPLICATE_DIAGNOSTICS = 16


def _duplicate_key_protected(event: object, path: tuple[str | int, ...], name: str) -> bool:
    if not path:
        return True
    if path[0] in _PROTECTED_EVENT_SUBTREES:
        return True
    if path == ("item",) and name == "id":
        # A repeated ``type`` or ``item`` is refused as a duplicate of its own.
        item = event.get("item") if isinstance(event, dict) else None
        kind = item.get("type") if isinstance(item, dict) else None
        return not (isinstance(kind, str) and kind in _REPEATED_ID_ITEMS)
    return path[0] == "item" and (len(path) == 1 or path[1] in _PROTECTED_ITEM_SUBTREES)


def _safe_key_segment(segment: str | int) -> str:
    if isinstance(segment, int):
        return f"[{segment}]"
    if segment in _DIAGNOSTIC_JSON_KEYS:
        return f".{segment}"
    return ".<key>"  # Provider-controlled names may carry user content or credentials.


def safe_json_key_path(path: tuple[str | int, ...]) -> str:
    """Format a JSON key path for logs without retaining unsafe key names or any values."""
    text = "$" + "".join(_safe_key_segment(segment) for segment in path)
    if len(text) > _MAX_KEY_PATH_CHARS:
        text = text[:_MAX_KEY_PATH_CHARS - 3] + "..."
    return text


def _loads_tracking_duplicates(
    line: bytes | str,
) -> tuple[object, list[tuple[tuple[str | int, ...], str]]]:
    """Parse one JSONL record and locate every duplicate key as (container path, key)."""
    duplicates: dict[int, tuple[dict[str, object], list[str]]] = {}
    shadowed: dict[int, list[tuple[str, object]]] = {}

    def hook(pairs: list[tuple[str, object]]) -> dict[str, object]:
        obj: dict[str, object] = {}
        repeated: list[str] = []
        overwritten: list[tuple[str, object]] = []
        for name, value in pairs:
            if name in obj:
                if name not in repeated:
                    repeated.append(name)
                if isinstance(obj[name], (dict, list)):
                    overwritten.append((name, obj[name]))
            obj[name] = value
        if repeated:
            duplicates[id(obj)] = (obj, repeated)
        if overwritten:
            shadowed[id(obj)] = overwritten
        return obj

    value = json.loads(line, object_pairs_hook=hook)
    if not duplicates:
        return value, []
    found: list[tuple[tuple[str | int, ...], str]] = []
    remaining = len(duplicates)
    stack: list[tuple[object, tuple[str | int, ...]]] = [(value, ())]
    while stack and remaining:  # Iterative: records nested to the parser limit must not recurse here.
        node, path = stack.pop()
        if isinstance(node, dict):
            if (entry := duplicates.get(id(node))) is not None and entry[0] is node:
                remaining -= 1
                found.extend((path, name) for name in entry[1])
            stack.extend((child, (*path, name)) for name, child in reversed(node.items()))
            if (extra := shadowed.get(id(node))) is not None:
                stack.extend((child, (*path, name)) for name, child in reversed(extra))
        elif isinstance(node, list):
            stack.extend((child, (*path, index)) for index, child in reversed(list(enumerate(node))))
    return value, found


class CodexTurnEvidence:
    """Track one complete JSONL turn without retaining the transcript."""

    mode = "codex"

    def __init__(self, *, session_usage: bool = False) -> None:
        self.valid = True
        self.completed = False
        self.invalid_reason: str | None = None
        self._errors: dict[ErrorKind, tuple[str, TerminalDiagnostic]] = {}
        self._transient_errors: dict[ErrorKind, tuple[str, TerminalDiagnostic]] = {}
        self.session_id: str | None = None
        self._thread: str | None = None
        self._started_thread: str | None = None
        self._turn_thread: str | None = None
        self._mixed_threads = False
        self.session_usage = session_usage
        self._counts: dict[str, int] = {}
        self.usage_tokens: int | None = None
        self._check_commands: list[dict[str, Any]] = []
        self._tool_denied = False
        self._denied_action_names: list[str] = []
        self._source_reads: deque[SourceRead] = deque(maxlen=1024)
        self._messages: deque[bytes] = deque()
        self._message_bytes = 0
        self._dropped_messages = False
        self._empty_final_message = False
        self._post_terminal_message = False
        self._progress_items: set[bytes] = set()
        self._turn_failed = False
        # Safe key paths only (never values): the first protected duplicate and tolerated ones.
        self.duplicate_key_path: str | None = None
        self.tolerated_duplicate_keys: list[dict[str, str]] = []
        self.tolerated_duplicate_key_count = 0

    def _invalidate(self, reason: str) -> None:
        self.valid = False
        if self.invalid_reason is None:
            self.invalid_reason = reason[:_MAX_INVALID_REASON_CHARS]

    def _record_error(self, event: dict[str, Any], *, transient_allowed: bool) -> None:
        detail = event.get("error")
        message = " ".join(filter(None, (
            BoundedJsonObserver._error_text(detail),
            BoundedJsonObserver._error_text({key: event.get(key) for key in ("code", "message")}),
        )))
        message = message[:4096]
        diagnostic = TerminalDiagnostic.classify(message)
        is_transient = (
            transient_allowed
            and bool(_TRANSIENT_RECONNECT_RE.match(message.strip()))
            and diagnostic.kind not in (ErrorKind.POLICY_REFUSAL, ErrorKind.AUTH_REQUIRED, ErrorKind.QUOTA_EXHAUSTED)
        )
        target = self._transient_errors if is_transient else self._errors
        previous = target.get(diagnostic.kind)
        if (previous is None
                or (message.strip() and not previous[0].strip())
                or (diagnostic.refresh_failed and not previous[1].refresh_failed)
                or (diagnostic.retry_after_seconds is not None and previous[1].retry_after_seconds is None)):
            target[diagnostic.kind] = (message, diagnostic)

    def feed(self, line: bytes | str | None) -> ProcessProgress | None:
        if line is None:
            self._invalidate("oversized_record")
            return
        raw = line.encode("utf-8", errors="replace") if isinstance(line, str) else line
        if len(raw) > MAX_RECORD_BYTES:
            self._invalidate("oversized_record")
            return
        if not line.strip():
            return
        try:
            event, duplicates = _loads_tracking_duplicates(line)
        except (ValueError, RecursionError):
            self._invalidate("invalid_json")
            return
        if duplicates and not self._accept_duplicate_keys(event, duplicates):
            return
        if not isinstance(event, dict):
            self._invalidate("non_object_json")
            return
        kind = event.get("type")
        if not isinstance(kind, str) or not kind.strip():
            self._invalidate("missing_event_type")
            return
        thread, named = event.get("thread_id"), event.get("session_id")
        session = thread if isinstance(thread, str) and thread else named
        item = event.get("item")
        message_event = kind == "item.completed" and isinstance(item, dict) and item.get("type") == "agent_message"
        if isinstance(session, str):
            # Benign events return before session_id is set, so the first thread that any event names counts.
            # One event that names two different threads mixes them too.
            conflict = isinstance(thread, str) and isinstance(named, str) and thread != named
            owner = self._turn_thread or self._started_thread
            if (kind == "thread.started" and owner is not None and (self.completed or self._turn_failed)
                    and (conflict or session != owner)):
                return  # The turn has ended, so the start of another thread says nothing about its answer.
            self._mixed_threads |= self._thread not in (None, session) or conflict
            if self._thread is None:
                self._thread = session
            if kind == "thread.started":
                if self._started_thread is None:
                    self._started_thread = self.session_id = session
                elif session != self._started_thread:
                    # Until the turn closes, an unnamed answer or completion could belong to either thread.
                    self._invalidate("mixed_threads")
                    return
            if message_event or kind in ("turn.completed", "turn.failed"):
                if conflict or self._turn_thread not in (None, session) or self._started_thread not in (None, session):
                    self._invalidate("mixed_threads")
                    return
                self._turn_thread = session
        if not (kind == "error" or kind.startswith(("thread.", "turn.", "item.", "error."))):
            if _BENIGN_CODEX_EVENT_RE.fullmatch(kind):
                if kind.endswith((".error", ".failed")) or event.get("error") is not None:
                    self._record_error(event, transient_allowed=False)
                return
            self._invalidate("unexpected_event_type:<event>")
            return
        if self.session_id is None and isinstance(session, str):
            self.session_id = session
        if kind == "item.completed":
            if message_event:
                if self.completed or self._turn_failed:
                    self._post_terminal_message = True
                    return
                message = item.get("text")
                self._empty_final_message = not isinstance(message, str) or not message.strip()
                if isinstance(message, str) and message:
                    text = message.encode("utf-8", errors="replace")
                    self._messages.append(text)
                    self._message_bytes += len(text)
                    while self._message_bytes > MAX_RECORD_BYTES or len(self._messages) > 64:
                        self._message_bytes -= len(self._messages.popleft())
                        self._dropped_messages = True
            if not self.completed and not self._turn_failed and isinstance(item, dict):
                if item.get("status") in ("declined", "denied", "rejected"):
                    self._tool_denied = True
                    self._denied_action_names = action_labels([*self._denied_action_names, item.get("type")])
                if item.get("type") == "command_execution":
                    status, code = item.get("status"), item.get("exit_code")
                    if status == "completed" or (status == "failed" and code != 0):
                        command = recorded_command(item.get("command"), code, item.get("aggregated_output"))
                        # Keep an overflow sentinel rather than evicting an early failure.
                        if command and len(self._check_commands) <= MAX_CHECK_COMMANDS:
                            self._check_commands.append(command)
                    read = observed_source_read(item.get("command"), item.get("aggregated_output"),
                                                item.get("status"), item.get("exit_code"))
                    if read and read not in self._source_reads:
                        self._source_reads.append(read)
                return self._item_progress(item)
        elif kind == "turn.completed":
            progress = not self.completed and not self._turn_failed
            if self.completed:
                self._invalidate("duplicate_turn_completed")
            elif not isinstance(event.get("usage"), dict):
                self._invalidate("missing_usage")
            usage = event.get("usage")
            total = reported_usage_tokens(usage, provider="codex")
            if progress and not self.session_usage:
                self._counts = reported_token_counts(usage, "codex")
                self.usage_tokens = total
            self.completed = True
            if progress and total is not None:
                return ProcessProgress.TURN_COMPLETED
        elif kind in ("turn.failed", "error") or kind.startswith("error."):
            self._turn_failed = self._turn_failed or kind == "turn.failed"
            self._record_error(event, transient_allowed=(kind == "error"))

    def _accept_duplicate_keys(
        self, event: object, duplicates: list[tuple[tuple[str | int, ...], str]],
    ) -> bool:
        """Fail closed on protocol-level duplicates; record benign nested ones by safe path only."""
        for path, name in duplicates:
            if _duplicate_key_protected(event, path, name):
                if self.invalid_reason is None:
                    self.duplicate_key_path = safe_json_key_path((*path, name))
                self._invalidate("duplicate_json_key")
                return False
        kind = event.get("type") if isinstance(event, dict) else None
        event_type = kind if isinstance(kind, str) and kind in _DIAGNOSTIC_EVENT_TYPES else "<event>"
        for path, name in duplicates:
            self.tolerated_duplicate_key_count += 1
            if len(self.tolerated_duplicate_keys) < _MAX_DUPLICATE_DIAGNOSTICS:
                self.tolerated_duplicate_keys.append(
                    {"event_type": event_type, "path": safe_json_key_path((*path, name))})
        return True

    def _item_progress(self, item: dict[str, Any]) -> ProcessProgress | None:
        item_id = item.get("id")
        if not isinstance(item_id, str) or not 0 < len(item_id) <= 128 or len(self._progress_items) >= 1024:
            return None
        kind = item.get("type")
        status = item.get("status")
        if kind == "agent_message":
            text = item.get("text")
            if not isinstance(text, str) or not text.strip():
                return None
        elif kind == "command_execution":
            if status not in ("completed", "failed") or type(item.get("exit_code")) is not int:
                return None
            command = item.get("command")
            if not isinstance(command, str) or not command.strip():
                return None
        elif kind == "file_change":
            changes = item.get("changes")
            if status != "completed" or not isinstance(changes, list) or not changes:
                return None
        elif kind == "mcp_tool_call":
            if status not in ("completed", "failed") or not all(
                isinstance(item.get(key), str) and item[key].strip() for key in ("server", "tool")
            ):
                return None
        else:
            return None
        fingerprint = sha256(item_id.encode("utf-8", errors="surrogatepass")).digest()
        if fingerprint in self._progress_items:
            return None
        self._progress_items.add(fingerprint)
        return ProcessProgress(kind)

    def result(self) -> tuple[bool, str | None]:
        # A benign event can precede thread.started. Only use the first name if no start arrived.
        if self._turn_thread not in (None, self._started_thread or self._thread):
            self._invalidate("mixed_threads")
        if self.invalid_reason == "mixed_threads":
            return False, None
        for kind in (ErrorKind.POLICY_REFUSAL, ErrorKind.AUTH_REQUIRED, ErrorKind.QUOTA_EXHAUSTED,
                     ErrorKind.NETWORK_ERROR, ErrorKind.PROCESS_ERROR):
            if kind in self._errors:
                return False, self._errors[kind][0]
        if self.valid and self.completed and not self._turn_failed:
            return True, None
        for kind in (ErrorKind.NETWORK_ERROR, ErrorKind.PROCESS_ERROR):
            if kind in self._transient_errors:
                return False, self._transient_errors[kind][0]
        if self.valid and not self.completed and self.invalid_reason is None:
            self.invalid_reason = "missing_turn_completed"
        return False, None

    def output_summary(self, max_bytes: int) -> JsonTerminalOutput:
        output: list[bytes] = []
        used = 0
        for text in reversed(self._messages):
            required = len(text) + bool(output)
            if max_bytes - used < required:
                if not output:
                    output.append(text[:max_bytes])
                break
            output.append(text)
            used += required
        text = b"\n".join(reversed(output)).decode("utf-8", errors="ignore").strip()
        if (self._dropped_messages or len(output) < len(self._messages)
                or (self._messages and len(self._messages[-1]) > max_bytes)):
            text += OUTPUT_TRUNCATION_MARKER
        metadata = {}
        ok, _ = self.result()
        if self.invalid_reason == "mixed_threads":
            return JsonTerminalOutput("", self.session_id, {"invalid_reason": self.invalid_reason})
        if ok:
            metadata.update(self._counts)
            if self.usage_tokens is not None:
                metadata["usage_tokens"] = self.usage_tokens
        if self._source_reads and ok and not self._mixed_threads:
            metadata["source_reads"] = tuple(self._source_reads)
        if self._tool_denied and not self._mixed_threads:
            metadata.update(tool_denied=True, denied_action_names=self._denied_action_names)
        if 0 < len(self._check_commands) <= MAX_CHECK_COMMANDS and ok and not self._mixed_threads:
            metadata["check_commands"] = list(self._check_commands)
        if not ok and self.invalid_reason is not None:
            metadata["invalid_reason"] = self.invalid_reason
            if self.invalid_reason == "duplicate_json_key" and self.duplicate_key_path:
                metadata["duplicate_key_path"] = self.duplicate_key_path
        if self.tolerated_duplicate_key_count:
            metadata["tolerated_duplicate_keys"] = [dict(entry) for entry in self.tolerated_duplicate_keys]
            metadata["tolerated_duplicate_key_count"] = self.tolerated_duplicate_key_count
        if self._messages and not self._empty_final_message:
            # The last agent message is the answer; earlier ones are progress notes.
            final = self._messages[-1]
            metadata["final_message"] = text if len(final) > max_bytes else final.decode("utf-8").strip()
        if self._empty_final_message:
            metadata["empty_final_message"] = True
        if self._post_terminal_message:
            metadata["post_terminal_message"] = True
        return JsonTerminalOutput(text, self.session_id, metadata)


class CodexAdapter(BaseAdapter):
    # Codex runs PowerShell on Windows, which rewrites the text of a file and offers no `cat -- PATH` to observe.
    supports_source_read_receipt = os.name != "nt"
    # The oldest version whose session record was checked to hold each command between its call and result.
    source_receipt_min_version = (0, 172, 0)
    accepts_image_input = True
    name = "codex"
    binary_name = "codex"
    provider_name = "openai"
    uses_native_context = True
    uses_live_model_catalog = True
    supports_progress_timeout = True
    startup_stderr_banner = "Reading additional input from stdin"
    _config_root_env_key = "CODEX_HOME"
    # One tool result must fit OUTPUT_TOKEN_LIMIT, which Codex counts as four bytes per token.
    source_receipt_max_bytes = 36 * 1024
    source_receipt_needs_home_writes = True

    def __init__(self, *, config_root: Path | None = None) -> None:
        self.config_root = config_root

    def run_warm_turn(
        self, pool: WarmCodexPool, prompt: str, *, auth_profile: str, project_id: str,
        workspace_path: Path, permission_scope: PermissionScope, idempotency_key: str,
        timeout_seconds: float = 60, resume_from: str | None = None,
        project_root: Path | None = None, expected_state_roots: tuple[Path, Path, Path] | None = None,
    ) -> WarmTurnResult:
        """Run an opt-in warm text turn using this adapter's configured auth profile."""
        from oksoko.warm_codex import WarmCodexBinding, WarmCodexError, validate_warm_scope

        scope = validate_warm_scope(permission_scope)
        context = self.native_context(
            workspace_path, project_root=project_root, expected_state_roots=expected_state_roots,
        )
        if context is None:
            raise WarmCodexError("Codex CLI is unavailable for the warm session")
        binding = WarmCodexBinding(auth_profile, project_id, context.cwd, scope, context.account_context)
        return pool.run_turn(
            binding, context, prompt, idempotency_key=idempotency_key,
            timeout_seconds=timeout_seconds, resume_from=resume_from,
        )

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            headless_exec=CapabilitySupport.SUPPORTED,
            interactive_exec=CapabilitySupport.SUPPORTED,
            streaming=CapabilitySupport.SUPPORTED,
            structured_json=CapabilitySupport.SUPPORTED,
            session_resume=CapabilitySupport.SUPPORTED,
            readonly_sandbox=CapabilitySupport.SUPPORTED,
            workspace_isolation=CapabilitySupport.SUPPORTED,
            mcp_client=CapabilitySupport.SUPPORTED,
            acp_support=CapabilitySupport.UNSUPPORTED,
            lifecycle_hooks=CapabilitySupport.UNSUPPORTED,
            quota_telemetry=CapabilitySupport.PARTIAL,
            reset_time_reporting=CapabilitySupport.PARTIAL,
            file_editing=CapabilitySupport.SUPPORTED,
            tool_execution=CapabilitySupport.SUPPORTED,
            director_capable=CapabilitySupport.SUPPORTED,
            worker_capable=CapabilitySupport.SUPPORTED,
        )

    def probe_quota(self) -> QuotaSnapshot:
        """Read official Codex rate-limit windows via `codex app-server` (`account/rateLimits/read`)."""
        return self.probe_quota_for()

    def probe_quota_for(
        self,
        *,
        expected_state_roots: tuple[Path, Path, Path] | None = None,
    ) -> QuotaSnapshot:
        """Read official Codex rate-limit windows via `codex app-server` (`account/rateLimits/read`)."""
        context = self.native_context(Path("/"), expected_state_roots=expected_state_roots)
        disc = self.discover_native(context)
        if not disc.installed or not disc.binary_path:
            return QuotaSnapshot(
                provider=self.name,
                availability=Availability.OFFLINE,
                observed_at=utc_now_iso(),
                source="discovery",
                confidence="high",
                quota_pool=self.default_profile().effective_quota_pool,
                quota_model=self.quota_model,
                error_message=f"{self.binary_name} binary not found",
            )
        if not disc.healthy or disc.authenticated is False or disc.billing.mode == "paid_api":
            return QuotaSnapshot(
                provider=self.name,
                availability=Availability.AUTH_REQUIRED,
                observed_at=utc_now_iso(),
                source="discovery",
                confidence="high",
                quota_pool=self.default_profile().effective_quota_pool,
                quota_model=self.quota_model,
                error_message="Official Codex CLI session not authenticated",
            )

        payload = _query_codex_app_server_rate_limits(
            disc.binary_path,
            timeout_seconds=8.0,
            context=context,
        )
        if payload is not None:
            if context is not None:
                context.verify()
            return parse_codex_rate_limits_response(
                payload,
                provider=self.name,
                quota_pool=self.default_profile().effective_quota_pool,
                quota_account=context.codex_quota_account if context is not None else None,
            )

        return QuotaSnapshot(
            provider=self.name,
            availability=Availability.UNKNOWN,
            observed_at=utc_now_iso(),
            source="codex_app_server:unavailable",
            confidence="unknown",
            quota_pool=self.default_profile().effective_quota_pool,
            quota_model=self.quota_model,
            error_message="codex app-server account/rateLimits/read unavailable or timed out",
        )

    def strip_env_keys(self, allow_paid_api_fallback: bool) -> tuple[str, ...]:
        if allow_paid_api_fallback:
            return ()
        keys = ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL")
        if self.config_root is None:
            # An interactive session's home is not the built-in Oksoko profile.
            return (*keys, "CODEX_HOME")
        return keys

    def discover(self) -> AdapterDiscovery:
        return self.discover_for(Path("/"))

    def discover_for(
        self,
        cwd: Path,
        *,
        project_root: Path | None = None,
        expected_state_roots: tuple[Path, Path, Path] | None = None,
    ) -> AdapterDiscovery:
        return self.discover_native(
            self.native_context(cwd, project_root=project_root, expected_state_roots=expected_state_roots)
        )

    def discover_native(self, context: NativeContext | None) -> AdapterDiscovery:
        if context is None:
            return AdapterDiscovery(
                provider=self.name,
                installed=False,
                binary_path=None,
                version=None,
                authenticated=False,
                auth_method=None,
                capabilities=self.capabilities(),
                notes="codex CLI not found in PATH or ~/.local/bin",
            )

        binary = context.binary
        version = self.native_version(context)

        rc_a, out_a, err_a = run_probe_cmd(
            [binary, "login", "status"], context=context
        )
        status_text = "\n".join(part.strip() for part in (out_a, err_a) if part.strip())
        lines = [" ".join(line.lower().split()) for line in status_text.splitlines()]
        authenticated = (rc_a == 0 and any(line == "logged in" or line.startswith("logged in using ") for line in lines)
                         and not any(line.startswith(("not logged in", "logged out")) for line in lines))
        auth_method = status_text.splitlines()[0] if authenticated and status_text else None
        billing = codex_billing(status_text, authenticated)

        context.verify()
        return AdapterDiscovery(
            provider=self.name,
            installed=True,
            binary_path=binary,
            version=version,
            authenticated=authenticated,
            auth_method=billing.summary if billing.mode == "paid_api" else auth_method,
            billing=billing.for_context(context.account_context),
            capabilities=self.capabilities(),
            notes="" if authenticated else status_text[:200],
            healthy=version is not None,
        )

    def model_catalog(self) -> tuple[ModelOption, ...]:
        efforts = ("low", "medium", "high", "xhigh")
        return (
            ModelOption("default", efforts),
            ModelOption("gpt-6.2-sol", ("medium",)),
            ModelOption("gpt-5.4", efforts),
            ModelOption("gpt-5.3-codex", efforts),
            ModelOption("gpt-5.2-codex", efforts),
        )

    def live_model_catalog(self, context: NativeContext, discovery: AdapterDiscovery) -> tuple[ModelOption, ...] | None:
        if discovery.authenticated is not True or discovery.billing.mode != "subscription":
            return None
        result = _query_codex_app_server(context.binary, "model/list", {"limit": 100}, context=context)
        context.verify()
        if result is None:
            return None
        options: dict[str, ModelOption] = {}
        for item in result["data"]:
            if not isinstance(item, dict) or item.get("hidden") is True:
                continue
            model = item.get("model") or item.get("id")
            if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", model):
                continue
            levels = item.get("supportedReasoningEfforts")
            efforts = tuple(dict.fromkeys(
                level["reasoningEffort"] for level in levels if isinstance(level, dict)
                and isinstance(level.get("reasoningEffort"), str)
                and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", level["reasoningEffort"])
            )) if isinstance(levels, list) else ()
            option = ModelOption(model, efforts)
            if model in options and options[model] != option:
                return None
            options[model] = option
            if item.get("isDefault") is True:
                default = ModelOption("default", efforts)
                if "default" in options and options["default"] != default:
                    return None
                options["default"] = default
        return tuple(options.values()) or None

    def build_command(self, request: RunRequest) -> list[str]:
        if request.effort is not None:
            validate_option_operand(request.effort, "effort")
            self._validate_model_catalog_selection(request.model, request.effort)
        return self._build_native_command(request)

    def _build_native_command(self, request: RunRequest) -> list[str]:
        validate_option_operand(request.model, "model")
        validate_option_operand(request.resume_session_id, "session ID")
        binary = request.binary_path or self._find_binary() or self.binary_name
        argv = [binary, "exec", "-c", "mcp_servers={}", "--json"]
        if request.source_receipts:
            # Neither the profile's settings nor a model's default may cut a reading earlier than expected.
            argv.extend(["-c", f"tool_output_token_limit={OUTPUT_TOKEN_LIMIT}"])
        if request.permission_scope in (PermissionScope.CHAT_ONLY, PermissionScope.READ_ONLY):
            argv.extend(["-s", "read-only"])
        else:
            argv.extend(["-s", "workspace-write"])
        state_roots = request.expected_state_roots
        internal_chat = (
            request.permission_scope == PermissionScope.CHAT_ONLY and state_roots is not None
            and request.working_dir.is_relative_to(state_roots[2] / CONVERSATION_WORKSPACE_NAME)
        )
        has_git_root = any(
            has_git_marker(parent / ".git", ignore_empty=internal_chat)
            for parent in (request.working_dir, *request.working_dir.parents)
        )
        if not has_git_root:
            argv.append("--skip-git-repo-check")
        if request.model not in (None, "default"):
            argv.extend(["-m", request.model])
        if request.effort is not None:
            argv.extend(["-c", f"model_reasoning_effort={json.dumps(request.effort)}"])
        if request.input_image is not None:
            argv.extend(["--image", str(request.input_image)])
        if request.resume_session_id:
            argv.extend(["resume", request.resume_session_id, "--", request.prompt])
        else:
            argv.extend(["--", request.prompt])
        return argv

    def _home(self) -> Path:
        return self.config_root or Path.home() / ".codex"

    def source_record_refusal(self) -> str | None:
        return unusable_sessions(self._home())

    def execute(self, request: RunRequest, runner: ProcessRunner, **kwargs: Any) -> RunResult:
        result = super().execute(request, runner, **kwargs)
        if not request.source_receipts or not (reads := result.raw_metadata.get("source_reads")):
            return result
        # The event stream shows what a command printed. Count only what the model received of it.
        shown = shown_reads(self._home(), result.provider_session_id, frozenset(reads))
        metadata = {key: value for key, value in result.raw_metadata.items() if key != "source_reads"}
        if shown:
            metadata["source_reads"] = tuple(read for read in reads if read in shown)
        return replace(result, raw_metadata=metadata)

    def stdout_observer(self) -> CodexTurnEvidence:
        return CodexTurnEvidence()

    def _request_observer(self, request: RunRequest) -> CodexTurnEvidence:
        # A resumed thread can report cumulative usage. Without a trusted baseline
        # it is still completion evidence, but cannot be charged to this attempt.
        return CodexTurnEvidence(session_usage=True) if request.resume_session_id else self.stdout_observer()

    def parse_output(self, proc: ProcessResult) -> RunResult:
        metadata: dict[str, object] = {}
        if proc.diagnostics is not None:
            metadata["process_diagnostics"] = proc.diagnostics.to_dict()
        validation = proc.stdout_validation
        summary = proc.stdout_json
        if summary is None or validation is None:
            evidence = CodexTurnEvidence()
            stdout = proc.stdout
            if proc.stdout_truncated:
                # Without a streaming observer, only complete records are evidence.
                stdout = stdout.removesuffix(OUTPUT_TRUNCATION_MARKER).rpartition("\n")[0]
            for line in stdout.splitlines():
                evidence.feed(line)
            summary = summary or evidence.output_summary(DEFAULT_MAX_OUTPUT_BYTES)
            if validation is None:
                completed, error = evidence.result()
                validation = (completed and not proc.stdout_truncated, error)
        completed, terminal_error = validation
        notices = without_records(proc.stdout)
        err_kind = classify_terminal_result(replace(proc, stdout=notices), terminal_error)
        if err_kind == ErrorKind.NONE and not completed:
            err_kind = ErrorKind.PROCESS_ERROR
            detail = summary.metadata.get("invalid_reason")
            if not isinstance(detail, str) or not detail:
                if proc.output_incomplete:
                    detail = "output_incomplete"
                elif proc.stdout_truncated:
                    detail = "truncated_stream"
                else:
                    detail = None
            location = summary.metadata.get("duplicate_key_path") if detail == "duplicate_json_key" else None
            if detail and isinstance(location, str) and location:
                metadata["parse_error_detail"] = detail
                metadata["parse_error_location"] = location
                metadata["parse_error"] = f"Missing or invalid Codex turn completion ({detail} at {location})"
            elif detail:
                metadata["parse_error_detail"] = detail
                metadata["parse_error"] = f"Missing or invalid Codex turn completion ({detail})"
            else:
                metadata["parse_error"] = "Missing or invalid Codex turn completion"

        if completed:
            metadata.update(reported_token_counts(summary.metadata, "codex"))
            if (tokens := summary.metadata.get("usage_tokens")) is not None:
                metadata["usage_tokens"] = tokens
        if isinstance(tolerated := summary.metadata.get("tolerated_duplicate_keys"), list) and tolerated:
            metadata["tolerated_duplicate_keys"] = tolerated
            metadata["tolerated_duplicate_key_count"] = summary.metadata.get("tolerated_duplicate_key_count")
        output_text = summary.text
        # The raw transcript can contain an agent message discarded at the turn boundary.
        if (not output_text and not summary.metadata.get("post_terminal_message")
                and summary.metadata.get("invalid_reason") != "mixed_threads"):
            output_text = proc.stdout.strip()
        stderr_fallback = terminal_error is not None and not terminal_error.strip()
        primary = proc.stderr if stderr_fallback else terminal_error
        retry_after = None
        if err_kind == ErrorKind.QUOTA_EXHAUSTED:
            retry_after = extract_retry_after_seconds(primary if primary is not None else f"{proc.stderr}\n{notices}")
            if stderr_fallback and retry_after is None:
                retry_after = proc.stderr_retry_after_seconds
            metadata["result_produced"] = bool(summary.text)
        ok = proc.returncode == 0 and err_kind == ErrorKind.NONE
        if ok and (checks := summary.metadata.get("check_commands")):
            metadata["check_commands"] = checks
        if summary.metadata.get("tool_denied") is True:
            metadata.update(tool_denied=True, denied_action_names=summary.metadata.get("denied_action_names", []))
        if ok and (source_reads := summary.metadata.get("source_reads")):
            metadata["source_reads"] = source_reads
        message = summary.metadata.get("final_message")
        if ok and (not message or summary.metadata.get("empty_final_message")):
            metadata["missing_final_message"] = True
        if isinstance(message, str) and message:
            if ok:
                metadata["final_message"] = message
            elif err_kind in (ErrorKind.NETWORK_ERROR, ErrorKind.PROCESS_ERROR):
                # Codex can report a websocket idle failure as a generic process error.
                diagnostic = ((terminal_error or "").strip() or proc.stderr).strip().lower()
                if diagnostic and (err_kind == ErrorKind.NETWORK_ERROR
                                   or "stream disconnected before completion" in diagnostic
                                   or ("websocket" in diagnostic and any(
                                       word in diagnostic for word in ("idle", "connection", "closed", "ended")
                                   ))):
                    metadata["partial_message"] = message
        err_msg = None
        if not ok:
            # Like the classification above, an error output of only white space leaves the notices.
            diagnostic = TerminalDiagnostic.classify(primary if primary is not None else proc.stderr.strip() or notices)
            refresh_failed = err_kind == ErrorKind.AUTH_REQUIRED and (
                diagnostic.refresh_failed or (stderr_fallback and proc.stderr_refresh_failed)
            )
            # Core persists its own classified reason. At the adapter boundary,
            # retain the redacted terminal reason and the actionable refresh diagnosis.
            terminal_reason = None
            if terminal_error and not (proc.canceled or proc.timed_out or proc.output_incomplete or refresh_failed):
                terminal_reason = " ".join(redact_secrets(terminal_error).split())[:300]
            if proc.diagnostics is not None and (proc.timed_out or proc.canceled):
                err_msg = proc.diagnostics.message()
            else:
                err_msg = metadata.get("parse_error") or terminal_reason or classified_error_message(
                    self.name, err_kind, refresh_failed=refresh_failed,
                )

        return RunResult(
            provider=self.name,
            ok=ok,
            output_text=output_text,
            error_kind=err_kind,
            error_message=err_msg,
            returncode=proc.returncode,
            provider_session_id=summary.session_id,
            retry_after_seconds=retry_after,
            duration_seconds=proc.duration_seconds,
            pid=proc.pid,
            log_path=proc.log_path,
            raw_metadata=metadata,
        )
