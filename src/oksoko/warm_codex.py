"""Opt-in, read-only Codex app-server turns with durable submission receipts.

A pool owns one live conversation per binding. Use a completed receipt ID to
reopen its provider thread after idle eviction or a client restart.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import queue
import re
import subprocess
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator

from oksoko import __version__
from oksoko.adapters.base import RunRequest, RunResult
from oksoko.adapters.context import NativeContext, quota_identifier, unique_provider_json
from oksoko.free_tier import strip_free_tier_credentials
from oksoko.models import ErrorKind, PermissionScope
from oksoko.platform import WindowsPlatform, get_platform
from oksoko.runner import DEFAULT_MAX_OUTPUT_BYTES, MAX_RECORD_BYTES, _spawn_windows_gate, _wait_windows_ack
from oksoko.store import ContinuityReceipt, ContinuityState, StateStore

if TYPE_CHECKING:
    from oksoko.adapters.codex import CodexAdapter


class WarmCodexError(RuntimeError):
    """The warm session could not safely complete the requested operation."""


@dataclass(frozen=True)
class WarmCodexBinding:
    auth_profile: str
    project_id: str
    workspace_path: Path
    permission_scope: PermissionScope
    account_context: str = field(repr=False)

    def __post_init__(self) -> None:
        scope = validate_warm_scope(self.permission_scope)
        if not self.auth_profile or not self.project_id or not self.account_context:
            raise ValueError("Warm Codex requires a profile, project, and verified account context")
        object.__setattr__(self, "permission_scope", scope)
        object.__setattr__(self, "workspace_path", self.workspace_path.resolve(strict=True))

    @property
    def workspace_key(self) -> tuple[str, str, Path, PermissionScope]:
        return self.auth_profile, self.project_id, self.workspace_path, self.permission_scope

    @property
    def digest(self) -> str:
        return _digest((self.auth_profile, self.project_id, str(self.workspace_path),
                        self.permission_scope, self.account_context))


def validate_warm_scope(scope: PermissionScope) -> PermissionScope:
    if scope not in (PermissionScope.CHAT_ONLY, PermissionScope.READ_ONLY):
        raise ValueError("Warm Codex supports chat_only and read_only scopes")
    return PermissionScope(scope)


@dataclass(frozen=True)
class WarmTurnResult:
    receipt: ContinuityReceipt
    output_text: str = field(repr=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=True).encode("ascii")).hexdigest()


def _record(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise WarmCodexError("Invalid Codex app-server object")
    return value


def _provider_id(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise WarmCodexError("Invalid Codex app-server identifier")
    return value


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Warm Codex turn timed out")
    return remaining


def _spawn(context: NativeContext, scope: PermissionScope, deadline: float) -> subprocess.Popen:
    context.verify()
    config = [
        "mcp_servers={}", 'web_search="disabled"', "features.apps=false",
        'approval_policy="never"', 'sandbox_mode="read-only"', 'forced_login_method="chatgpt"',
    ]
    if scope == PermissionScope.CHAT_ONLY:
        config.append("features.shell_tool=false")
    argv = [context.binary]
    for setting in config:
        argv.extend(("-c", setting))
    argv.append("app-server")
    platform = get_platform()
    platform.require_managed_process_groups()
    env = strip_free_tier_credentials(context.env)
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"):
        env.pop(key, None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    options = dict(cwd=context.cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                   stderr=subprocess.DEVNULL, shell=False)
    if not isinstance(platform, WindowsPlatform):
        return subprocess.Popen(argv, start_new_session=True, **options)
    # Release the existing runner gate only after its Job Object is attached.
    with ExitStack() as pipes:
        with ExitStack() as inherited:
            gate_read, gate_write = os.pipe()
            inherited.callback(os.close, gate_read)
            pipes.callback(os.close, gate_write)
            ack_read, ack_write = os.pipe()
            pipes.callback(os.close, ack_read)
            inherited.callback(os.close, ack_write)
            proc = _spawn_windows_gate(platform, argv, gate_read, ack_write, **options)
        try:
            context.verify()
            os.write(gate_write, b"1")
            _wait_windows_ack(ack_read, min(5.0, _remaining(deadline)), lambda: False)
            if os.read(ack_read, 1) != b"1":
                raise WarmCodexError("Could not confirm Codex app-server startup")
        except BaseException:
            try:
                platform.close_process_group(proc.pid)
                proc.wait(timeout=3)
            finally:
                proc.stdin.close()
                proc.stdout.close()
            raise
    return proc


class _AppServer:
    """Own the pipes and process. Workers keep both directions deadline-bound."""

    def __init__(self, context: NativeContext, scope: PermissionScope, deadline: float) -> None:
        self._stopped = threading.Event()
        self._incoming: queue.Queue[bytes | None] = queue.Queue(maxsize=16)
        self._outgoing: queue.Queue[tuple[str, bytes, int] | None] = queue.Queue()
        self._request_id = 0
        self.account_bound = False
        self._account_changed = threading.Event()
        self._inbound_epoch = 0
        self._turn_deadline: float | None = None
        self._wire_lock = threading.Lock()
        self._publishing = 0
        self.canceled: Callable[[], bool] | None = None
        self.proc = _spawn(context, scope, deadline)
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._writer = threading.Thread(target=self._write, daemon=True)
        try:
            # A stalled peer must never keep the account fence locked. Refuse
            # transports that cannot provide nonblocking anonymous pipes.
            try:
                os.set_blocking(self.proc.stdin.fileno(), False)
            except (AttributeError, OSError, ValueError) as exc:
                raise WarmCodexError("Warm Codex requires nonblocking pipe support") from exc
            self._reader.start()
            self._writer.start()
        except BaseException:
            self.close()
            raise

    def _enqueue(self, line: bytes | None) -> None:
        # Publication and the complete outbound frame have a single ordering.
        # Never wait on the bounded incoming queue while holding the wire lock.
        with self._wire_lock:
            self._inbound_epoch += 1
            self._publishing += 1
            if line is not None and self.account_bound:
                try:
                    event = _record(json.loads(line.decode("utf-8"), object_pairs_hook=unique_provider_json))
                    if event.get("method") == "account/updated":
                        self._account_changed.set()
                except (ValueError, RecursionError, WarmCodexError):
                    self._account_changed.set()
        try:
            while not self._stopped.is_set():
                with self._wire_lock:
                    try:
                        self._incoming.put_nowait(line)
                    except queue.Full:
                        pass
                    else:
                        self._publishing -= 1
                        return
                self._stopped.wait(0.01)
        except BaseException:
            self._account_changed.set()
            raise

    def _read(self) -> None:
        try:
            while not self._stopped.is_set():
                line = self.proc.stdout.readline(MAX_RECORD_BYTES + 1)
                if not line or len(line) > MAX_RECORD_BYTES or not line.endswith(b"\n"):
                    break
                self._enqueue(line)
        except OSError:
            pass
        finally:
            self._enqueue(None)
            # Reap an exited group leader while the platform checks the group.
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass

    def _write(self) -> None:
        try:
            while (pending := self._outgoing.get()) is not None and not self._stopped.is_set():
                method, frame, epoch = pending
                fd = self.proc.stdin.fileno()
                remaining = memoryview(frame)
                # Each nonblocking write is fenced. A partial frame lacks its
                # final newline, and is never completed after invalidation.
                while remaining:
                    canceled = method == "turn/start" and self.canceled is not None and self.canceled()
                    with self._wire_lock:
                        refused = self._stopped.is_set() or self._account_changed.is_set() or (
                            method == "turn/start" and (
                                self._publishing or epoch != self._inbound_epoch or not self._incoming.empty()
                                or canceled
                                or (self._turn_deadline is not None and time.monotonic() >= self._turn_deadline)
                            )
                        )
                        if not refused:
                            try:
                                written = os.write(fd, remaining)
                            except BlockingIOError:
                                written = None
                            if written == 0:
                                raise OSError("Codex app-server pipe closed")
                            if written:
                                remaining = remaining[written:]
                    if refused:
                        self._enqueue(None)
                        return
                    if not written:
                        self._stopped.wait(0.005)
        except OSError:
            self._enqueue(None)

    def send(self, method: str, params: dict, *, request_id: int | None = None) -> None:
        with self._wire_lock:
            epoch = self._inbound_epoch
        message = {"method": method, "params": params}
        if request_id is not None:
            message["id"] = request_id
        frame = (json.dumps(message) + "\n").encode("ascii")
        if len(frame) > MAX_RECORD_BYTES:
            raise WarmCodexError("Codex app-server request exceeds the frame limit")
        if method == "turn/start":
            self.check_binding()
        self._outgoing.put_nowait((method, frame, epoch))

    def check_binding(self) -> None:
        if self._account_changed.is_set():
            raise WarmCodexError("Codex app-server reported an account change")
        # A full queue can stall stdout before an account notification. Even one
        # unread frame invalidates the last account/read barrier for a new turn.
        if not self._incoming.empty():
            raise WarmCodexError("Pending Codex notifications prevent safe submission")

    def receive(self, deadline: float) -> dict:
        while True:
            if self.canceled and self.canceled():
                raise InterruptedError("Warm Codex turn canceled")
            try:
                remaining = _remaining(deadline)
                line = self._incoming.get(timeout=min(remaining, 0.25) if self.canceled else remaining)
                break
            except queue.Empty:
                continue
        if line is None:
            raise WarmCodexError("Codex app-server stream closed or exceeded the frame limit")
        try:
            message = _record(json.loads(line.decode("utf-8"), object_pairs_hook=unique_provider_json))
        except (ValueError, RecursionError):
            raise WarmCodexError("Invalid Codex app-server JSON frame") from None
        method = message.get("method")
        if method == "account/updated" and self.account_bound:
            raise WarmCodexError("Codex app-server reported an account change")
        if method is not None and "id" in message:
            # There is no approval, tool callback, or credential refresh handler in this pilot.
            raise WarmCodexError("Unexpected request from Codex app-server")
        return message

    def request(
        self, method: str, params: dict, deadline: float, *, turn: "_TurnStream | None" = None,
        submit: Callable[[Callable[[], None]], None] | None = None,
    ) -> dict:
        _remaining(deadline)
        self._request_id += 1
        if method == "turn/start":
            self._turn_deadline = deadline
        if submit is None:
            self.send(method, params, request_id=self._request_id)
        else:
            submit(lambda: self.send(method, params, request_id=self._request_id))
        while True:
            message = self.receive(deadline)
            if type(message.get("id")) is int and message["id"] == self._request_id:
                if "error" in message:
                    raise WarmCodexError(f"Codex app-server rejected {method}")
                return _record(message.get("result"))
            if turn is not None:
                turn.before_acceptance(message)

    def close(self) -> None:
        with self._wire_lock:
            self._stopped.set()
        self._outgoing.put_nowait(None)
        platform = get_platform()
        pid = self.proc.pid
        try:
            stopped = platform.terminate_process_group(pid, grace_seconds=0.2)
        finally:
            if isinstance(platform, WindowsPlatform):
                platform.close_process_group(pid)
            self.proc.wait(timeout=3)
            for worker in (self._reader, self._writer):
                if worker.ident is not None:
                    worker.join(timeout=2)
            self.proc.stdin.close()
            self.proc.stdout.close()
        if not stopped and platform.is_process_group_alive(pid):
            raise WarmCodexError("Could not verify Codex app-server process group cleanup")


@dataclass
class _TurnStream:
    thread_id: str
    turn_id: str | None = None
    sequence: int = 0
    status: ContinuityState | None = None
    _early: list[dict] = field(default_factory=list)
    _parts: dict[str, list[str]] = field(default_factory=dict)
    _final_items: set[str] = field(default_factory=set)
    _output_size: int = 0

    def before_acceptance(self, message: dict) -> None:
        if self._matches_thread(message) and message.get("method") in (
            "item/agentMessage/delta", "item/completed", "turn/completed",
        ):
            if len(self._early) >= 16:
                raise WarmCodexError("Too many Codex events before turn acceptance")
            self._early.append(message)

    def _matches_thread(self, message: dict) -> bool:
        params = message.get("params")
        return isinstance(params, dict) and params.get("threadId") == self.thread_id

    def _text(self, item_id: str, text: Any, *, final: bool) -> None:
        if not isinstance(text, str):
            raise WarmCodexError("Invalid Codex agent message")
        if item_id in self._final_items and not final:
            return
        # Bound the total text consumed, including replacements, to cap memory use.
        self._output_size += len(text.encode("utf-8", errors="replace")) + 1
        if self._output_size > DEFAULT_MAX_OUTPUT_BYTES:
            raise WarmCodexError("Codex turn output exceeds the pilot limit")
        if final:
            self._parts[item_id] = [text]
            self._final_items.add(item_id)
        else:
            self._parts.setdefault(item_id, []).append(text)
        self.sequence += 1

    def _snapshot(self, item: Any) -> None:
        item = _record(item)
        if item.get("type") == "agentMessage":
            self._text(_provider_id(item.get("id")), item.get("text"), final=True)

    def feed(self, message: dict) -> None:
        if not self._matches_thread(message) or self.status is not None:
            return
        params = message["params"]
        method = message.get("method")
        if method == "turn/completed":
            turn = _record(params.get("turn"))
            if turn.get("id") != self.turn_id:
                return
            status = turn.get("status")
            if status not in ("completed", "failed", "interrupted"):
                raise WarmCodexError("Unknown Codex turn completion status")
            items = turn.get("items", [])
            if not isinstance(items, list):
                raise WarmCodexError("Invalid Codex turn items")
            for item in items:
                self._snapshot(item)
            self.sequence += 1
            self.status = ContinuityState.COMPLETED if status == "completed" else ContinuityState.FAILED
        elif params.get("turnId") == self.turn_id:
            if method == "item/agentMessage/delta":
                self._text(_provider_id(params.get("itemId")), params.get("delta"), final=False)
            elif method == "item/completed":
                self._snapshot(params.get("item"))

    def finish(self, server: _AppServer, deadline: float) -> str:
        for message in self._early:
            self.feed(message)
        self._early.clear()
        while self.status is None:
            self.feed(server.receive(deadline))
        return "\n\n".join("".join(parts) for parts in self._parts.values())


class _Session:
    def __init__(self, binding: WarmCodexBinding, context: NativeContext, deadline: float) -> None:
        self.binding = binding
        self.context = context
        self.server = _AppServer(context, binding.permission_scope, deadline)
        self.idle_since = 0.0
        self.account_digest: str
        self.thread_id: str

    def _read_account(self, deadline: float) -> str:
        result = self.server.request("account/read", {"refreshToken": False}, deadline)
        account = _record(result.get("account"))
        email = quota_identifier(account.get("email"), email=True)
        if account.get("type") != "chatgpt" or email is None:
            raise WarmCodexError("Warm Codex requires a verifiable ChatGPT subscription account")
        return _digest((email, account.get("planType"), account.get("accountId")))

    def open(self, deadline: float, resume: ContinuityReceipt | None) -> None:
        self.server.request("initialize", {"clientInfo": {"name": "oksoko", "version": __version__}}, deadline)
        self.server.send("initialized", {})
        self.account_digest = self._read_account(deadline)
        self.context.verify()
        params: dict[str, Any] = {
            "cwd": str(self.binding.workspace_path), "approvalPolicy": "never", "sandbox": "read-only",
        }
        method = "thread/start"
        if resume is not None:
            if self.account_digest != resume.account_digest:
                raise WarmCodexError("The resume receipt belongs to a different Codex account")
            method = "thread/resume"
            params.update(threadId=resume.thread_id, excludeTurns=True)
        result = self.server.request(method, params, deadline)
        sandbox = _record(result.get("sandbox"))
        if (
            result.get("approvalPolicy") != "never" or sandbox.get("type") != "readOnly"
            or sandbox.get("networkAccess") is not False or result.get("modelProvider") != "openai"
            or not isinstance(result.get("cwd"), str) or Path(result["cwd"]) != self.binding.workspace_path
        ):
            raise WarmCodexError("Codex app-server did not confirm the requested workspace and read-only policy")
        self.thread_id = _provider_id(_record(result.get("thread")).get("id"))
        if resume is not None and self.thread_id != resume.thread_id:
            raise WarmCodexError("Codex resumed an unexpected thread")

    def verify(self, context: NativeContext, deadline: float) -> None:
        self.context.verify()
        context.verify()
        if self._read_account(deadline) != self.account_digest:
            raise WarmCodexError("The active Codex account changed")
        # The initial account notification can arrive during thread startup.
        # Bind only after both independent account reads match, before any prompt.
        self.server.account_bound = True
        context.verify()


class WarmCodexPool:
    """Own warm sessions and their idle reaper. Close the pool on shutdown."""

    def __init__(self, store: StateStore, *, idle_ttl_seconds: float = 60) -> None:
        if not math.isfinite(idle_ttl_seconds) or idle_ttl_seconds <= 0:
            raise ValueError("Warm Codex idle TTL must be positive and finite")
        self.store = store
        self._ttl = idle_ttl_seconds
        self._condition = threading.Condition()
        self._idle: dict[tuple, _Session] = {}
        self._active: set[tuple] = set()
        self._closed = False
        self._cleanup_error: Exception | None = None
        self._reaper = threading.Thread(target=self._reap, name="oksoko-warm-codex-reaper", daemon=True)
        self._reaper.start()

    def __enter__(self) -> "WarmCodexPool":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _dispose(self, session: _Session) -> None:
        try:
            session.server.close()
        except Exception as exc:
            with self._condition:
                self._cleanup_error = exc

    def _reap(self) -> None:
        while True:
            with self._condition:
                if self._closed:
                    return
                now = time.monotonic()
                expired = [key for key, session in self._idle.items() if now - session.idle_since >= self._ttl]
                if not expired:
                    deadline = min((session.idle_since + self._ttl for session in self._idle.values()), default=None)
                    self._condition.wait(None if deadline is None else max(0, deadline - now))
                    continue
                sessions = [self._idle.pop(key) for key in expired]
            for session in sessions:
                self._dispose(session)

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()
            self._condition.wait_for(lambda: not self._active)
            sessions = list(self._idle.values())
            self._idle.clear()
        self._reaper.join()
        for session in sessions:
            self._dispose(session)
        if self._cleanup_error is not None:
            raise WarmCodexError("Could not clean up a warm Codex process group") from self._cleanup_error

    @contextmanager
    def _checkout(
        self, binding: WarmCodexBinding, context: NativeContext, deadline: float, resume: ContinuityReceipt | None,
        *, require_live: bool = False,
    ) -> Iterator[_Session]:
        key = binding.workspace_key
        with self._condition:
            if self._closed or self._cleanup_error is not None:
                raise WarmCodexError("Warm Codex pool is unavailable")
            if key in self._active:
                raise WarmCodexError("A warm Codex turn is already running for this workspace binding")
            self._active.add(key)
            session = self._idle.pop(key, None)
        keep = False
        try:
            if session is not None and (
                session.binding != binding or time.monotonic() - session.idle_since >= self._ttl
                or (resume is not None and (session.thread_id != resume.thread_id
                                            or session.account_digest != resume.account_digest))
                or session.server.proc.poll() is not None
            ):
                self._dispose(session)
                session = None
            if session is None:
                if require_live:
                    raise WarmCodexError("The original warm Codex process is no longer available")
                session = _Session(binding, context, deadline)
                session.open(deadline, resume)
            yield session
            keep = True
        finally:
            with self._condition:
                if keep and not self._closed:
                    session.server.canceled = None
                    session.idle_since = time.monotonic()
                    self._idle[key] = session
                    session = None
                self._condition.notify_all()
            try:
                if session is not None:
                    self._dispose(session)
            finally:
                with self._condition:
                    self._active.remove(key)
                    self._condition.notify_all()

    def run_turn(
        self, binding: WarmCodexBinding, context: NativeContext, prompt: str, *,
        idempotency_key: str, timeout_seconds: float = 60, resume_from: str | None = None,
        require_live: bool = False, authorize: Callable[..., None] | None = None,
        canceled: Callable[[], bool] | None = None,
    ) -> WarmTurnResult:
        """Submit a text turn. Resume only from a completed receipt for this binding."""
        validate_warm_scope(binding.permission_scope)
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("Warm Codex turn timeout must be positive and finite")
        if not isinstance(prompt, str) or not prompt.strip() or len(json.dumps(prompt)) > MAX_RECORD_BYTES // 2:
            raise ValueError("A bounded text prompt is required for warm Codex turns")
        if context.cwd != binding.workspace_path or context.account_context != binding.account_context:
            raise WarmCodexError("Native Codex context does not match the warm session binding")
        context.verify()
        resume = None
        if resume_from is not None:
            resume = self.store.get_continuity_receipt(resume_from)
            if resume is None or resume.state != ContinuityState.COMPLETED or resume.binding_digest != binding.digest:
                raise WarmCodexError("A completed resume receipt for this binding is required")

        deadline = time.monotonic() + timeout_seconds
        receipt = self.store.prepare_continuity_receipt(idempotency_key, binding.digest)
        stream = None
        try:
            with self._checkout(binding, context, deadline, resume, require_live=require_live) as session:
                session.server.canceled = canceled
                session.verify(context, deadline)
                _remaining(deadline)
                stream = _TurnStream(session.thread_id)

                def verify() -> None:
                    session.server.check_binding()
                    session.context.verify()
                    context.verify()
                    _remaining(deadline)

                def submit(send: Callable[[], None]) -> None:
                    def launch() -> None:
                        verify()
                        self.store.transition_continuity_receipt(
                            receipt.receipt_id, ContinuityState.SUBMITTING,
                            thread_id=session.thread_id, account_digest=session.account_digest,
                        )
                        verify()
                        send()

                    # Commit managed admission before submitting the frame. Never
                    # hold a project or config lock while waiting for a reply.
                    if authorize is None:
                        launch()
                    else:
                        authorize(launch, pre_commit_check=verify)

                result = session.server.request("turn/start", {
                    "threadId": session.thread_id, "cwd": str(binding.workspace_path), "approvalPolicy": "never",
                    "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
                    "input": [{"type": "text", "text": prompt}],
                }, deadline, turn=stream, submit=submit)
                stream.turn_id = _provider_id(_record(result.get("turn")).get("id"))
                receipt = self.store.transition_continuity_receipt(
                    receipt.receipt_id, ContinuityState.ACCEPTED, turn_id=stream.turn_id,
                )
                output = stream.finish(session.server, deadline)
                session.context.verify()
                context.verify()
                assert stream.status is not None
                receipt = self.store.transition_continuity_receipt(
                    receipt.receipt_id, stream.status, sequence=stream.sequence,
                )
            return WarmTurnResult(receipt, output)
        except BaseException:
            current = self.store.get_continuity_receipt(receipt.receipt_id)
            if current is not None and current.state == ContinuityState.PREPARED:
                self.store.transition_continuity_receipt(receipt.receipt_id, ContinuityState.FAILED)
            elif current is not None and current.state in (ContinuityState.SUBMITTING, ContinuityState.ACCEPTED):
                self.store.transition_continuity_receipt(
                    receipt.receipt_id, ContinuityState.OUTCOME_UNKNOWN, sequence=stream.sequence if stream else 0,
                )
            raise


@dataclass
class ManagedWarmTurn:
    """A single managed RPC to a pool owned by the two-request CLI session."""

    pool: WarmCodexPool
    key: str = field(repr=False)
    previous: str | None = None
    stop_reason: str | None = field(default=None, init=False)

    def execute(
        self, adapter: CodexAdapter, project_id: str, request: RunRequest, *,
        authorize: Callable[..., None], canceled: Callable[[], bool],
    ) -> RunResult:
        scope = validate_warm_scope(request.permission_scope)
        profile = request.profile_id
        if (not profile or not request.billing_check or request.allow_paid_api_fallback
                or request.model is not None or request.effort is not None or request.input_image is not None):
            raise WarmCodexError("Invalid managed warm Codex request")
        context = adapter.native_context(
            request.working_dir, project_root=request.project_root, expected_state_roots=request.expected_state_roots,
        )
        if context is None:
            raise WarmCodexError("Codex CLI is unavailable")
        discovery = adapter.discover_native(context)
        if (request.billing_check(discovery) or not discovery.healthy or discovery.authenticated is not True
                or discovery.billing.mode != "subscription"):
            raise WarmCodexError("Warm Codex requires a verified subscription")
        # Only the worker role and project are shared across the two attempts.
        context = replace(context, env={**context.env, "OKSOKO_MANAGED_ROLE": "worker",
                                        "OKSOKO_MANAGED_PROJECT_ID": project_id})
        binding = WarmCodexBinding(profile, project_id, request.working_dir, scope, context.account_context)
        try:
            result = self.pool.run_turn(
                binding, context, request.prompt, idempotency_key=self.key, timeout_seconds=request.timeout_seconds,
                resume_from=self.previous, require_live=self.previous is not None, authorize=authorize, canceled=canceled,
            )
        except WarmCodexError as exc:
            self.stop_reason = str(exc)
            return RunResult(profile, False, "", ErrorKind.PROCESS_ERROR, returncode=-1)
        except (TimeoutError, InterruptedError) as exc:
            kind = ErrorKind.TIMEOUT if isinstance(exc, TimeoutError) else ErrorKind.CANCELED
            self.stop_reason = "Warm Codex turn timed out" if kind == ErrorKind.TIMEOUT else "Warm Codex turn canceled"
            return RunResult(profile, False, "", kind, returncode=-1)
        if result.receipt.state != ContinuityState.COMPLETED or not result.output_text.strip():
            return RunResult(profile, False, "", ErrorKind.PROCESS_ERROR, returncode=-1)
        return RunResult(profile, True, result.output_text)
