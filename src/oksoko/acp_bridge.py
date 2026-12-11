"""Project-bound Agent Client Protocol v1 over local newline-delimited JSON-RPC."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, BinaryIO, Callable

from oksoko import __version__
from oksoko.core import OksokoEngine, PolicyViolationError
from oksoko.external_jobs import ExternalDispatchRequest, ExternalLaunch, cancel_external_job, launch_external_job
from oksoko.mcp_server import client_update_status
from oksoko.panel_i18n import translate
from oksoko.security import SecurityError, redact_data, redact_secrets
from oksoko.store import StoreError

_MAX_FRAME_BYTES = 1_048_576
_MAX_SESSIONS = 128
_MAX_ACTIVE_PROMPTS = 8
_ACTIVE_JOB_STATES = {"reserved", "starting", "running", "canceling"}
_SESSION_FIELDS = {
    "session/new": {"cwd", "mcpServers"},
    "session/prompt": {"sessionId", "prompt"},
    "session/status": {"sessionId", "jobId"},
    "session/cancel": {"sessionId", "jobId"},
}


class _RPCError(ValueError):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def _reject_constant(value: str) -> None:
    raise ValueError("Invalid JSON constant")


@dataclass
class _Session:
    owner: str
    last_job: str | None = None


class OksokoACPBridge:
    """Serve text prompts via Oksoko's scoped, read-only External Director jobs."""

    def __init__(
        self,
        engine: OksokoEngine,
        *,
        bound_project_path: Path,
        worker_profile: str | None = None,
        owner_fingerprint: str | None = None,
        external_launcher: Callable[[ExternalDispatchRequest], ExternalLaunch] | None = None,
    ) -> None:
        engine.require_control_context()
        project = engine.require_project(bound_project_path)
        if worker_profile is not None and worker_profile not in project.allowed_providers:
            raise SecurityError("ACP worker is not allowed for the bound project")
        if owner_fingerprint is not None and re.fullmatch(r"[0-9a-f]{64}", owner_fingerprint) is None:
            raise SecurityError("ACP requires a valid owner fingerprint")
        self.engine = engine
        self.bound_project_path = Path(project.canonical_path)
        self._project_id = project.project_id
        self._worker = worker_profile
        if worker_profile is None:
            enabled = set(engine.registry.names(only_enabled=True))
            candidates = [
                name for name in dict.fromkeys(project.allowed_providers)
                if name in enabled and not engine.registry.requires_explicit_selection(name)
            ]
            if len(candidates) == 1:
                self._worker = candidates[0]
        self._owner = (
            hashlib.sha256(b"oksoko-acp-owner-v1\0" + bytes.fromhex(owner_fingerprint)).hexdigest()
            if owner_fingerprint is not None else None
        )
        self._launcher = external_launcher or partial(launch_external_job, engine.paths)
        self._dispatch_supported = os.name != "nt" or external_launcher is not None

    def _reserve_prompt(
        self, session_id: str, params: dict[str, Any], rpc_id: str | int, binding: dict[str, str],
    ) -> tuple[dict[str, Any], str]:
        if not self._dispatch_supported:
            raise _RPCError(-32000, "The ACP job supervisor requires a POSIX host")
        project = self.engine.require_project(self.bound_project_path)
        profile = self.engine.registry.get_profile(binding["worker_profile"])
        if profile is None or not profile.enabled or profile.profile_id not in project.allowed_providers:
            raise _RPCError(-32000, "ACP worker is unavailable for the bound project")
        blocks = params.get("prompt")
        if not isinstance(blocks, list) or not blocks or any(
            not isinstance(block, dict) or block.get("type") != "text" or not isinstance(block.get("text"), str)
            for block in blocks
        ):
            raise _RPCError(-32602, "ACP prompts require text content blocks")
        description = "\n".join(block["text"] for block in blocks).strip()
        if not description or len(description) > 4096 or "\0" in description:
            raise _RPCError(-32602, "ACP prompts must contain 1 to 4096 text characters")
        explicit_id = params.get("_meta", {}).get("idempotencyKey")
        if explicit_id is not None and (
            not isinstance(explicit_id, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", explicit_id) is None
        ):
            raise _RPCError(-32602, "Invalid ACP idempotency key")
        identity = [explicit_id] if explicit_id is not None else [session_id, rpc_id]
        request_id = "acp-" + hashlib.sha256(json.dumps(identity, ensure_ascii=True).encode()).hexdigest()
        try:
            prompt_digest = hashlib.sha256(description.encode("utf-8")).hexdigest()
        except UnicodeEncodeError as exc:
            raise _RPCError(-32602, "ACP prompt must be valid UTF-8 text") from exc
        receipt = self.engine.store.reserve_external_job(
            **binding, request_id=request_id, request_sha256=prompt_digest,
        )
        return receipt, description

    def _receipt(self, binding: dict[str, str], job_id: str) -> dict[str, Any]:
        receipt = self.engine.store.get_external_job_receipt(**binding, job_id=job_id)
        if receipt is None:
            raise _RPCError(-32602, "ACP job receipt is unavailable")
        return receipt

    def serve_stdio(self, in_stream: BinaryIO | None = None, out_stream: BinaryIO | None = None) -> None:
        """Serve one connection, keeping status and cancellation responsive during a prompt."""
        reader = in_stream if in_stream is not None else sys.stdin.buffer
        writer = out_stream if out_stream is not None else sys.stdout.buffer
        sessions: dict[str, _Session] = {}
        active: dict[str, str | int] = {}
        initialized = False
        language = "en"
        disconnected = threading.Event()
        lock = threading.Lock()
        output_lock = threading.Lock()

        def write(payload: dict[str, Any]) -> None:
            with output_lock:
                writer.write(json.dumps({"jsonrpc": "2.0", **payload}, separators=(",", ":")).encode() + b"\n")
                writer.flush()

        def error(rpc_id: Any, code: int, message: str) -> None:
            write({"id": rpc_id, "error": {"code": code, "message": redact_secrets(message)}})

        def complete_prompt(
            rpc_id: str | int, session_id: str, binding: dict[str, str], receipt: dict[str, Any], description: str,
        ) -> None:
            job_id = receipt["job_id"]
            try:
                self.engine.require_control_context()
                if receipt["status"] == "reserved":
                    self._launcher(ExternalDispatchRequest(
                        project_path=str(self.bound_project_path), **binding, job_id=job_id, description=description,
                    ))
                while True:
                    receipt = self._receipt(binding, job_id)
                    if receipt["status"] not in _ACTIVE_JOB_STATES:
                        break
                    if disconnected.wait(0.1):
                        return
                safe_receipt = redact_data(receipt)
                status = receipt["status"]
                if status in ("succeeded", "canceled"):
                    if status == "succeeded" and (text := safe_receipt.get("result")):
                        write({"method": "session/update", "params": {"sessionId": session_id, "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": text},
                        }}})
                    response = {"id": rpc_id, "result": {
                        "stopReason": "cancelled" if status == "canceled" else "end_turn",
                        "_meta": {"receipt": safe_receipt},
                    }}
                else:
                    known = status if status in ("failed", "paused_quota", "needs_review", "blocked", "interrupted") else "unknown"
                    response = {"id": rpc_id, "error": {
                        "code": -32001, "message": f"{translate(language, 'status.' + known)} (session/status {job_id})",
                        "data": {"job_id": job_id, "status": status},
                    }}
            except Exception:
                response = {"id": rpc_id, "error": {
                    "code": -32000, "message": "ACP prompt could not complete. Check session/status before retrying.",
                }}
            finally:
                with lock:
                    active.pop(session_id, None)
            try:
                write(response)
            except OSError:
                disconnected.set()

        def dispatch(message: Any, pool: ThreadPoolExecutor) -> None:
            nonlocal initialized, language
            if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                    or not isinstance(message.get("method"), str)
                    or ("id" in message and type(message["id"]) not in (str, int))):
                error(None, -32600, "Invalid JSON-RPC request")
                return
            method = message["method"]
            notification = "id" not in message
            if notification and method != "session/cancel":
                return
            rpc_id = message.get("id")
            params = message.get("params", {})
            try:
                self.engine.require_control_context()
                project = self.engine.require_project(self.bound_project_path)
                if project.project_id != self._project_id:
                    raise SecurityError("ACP project binding has changed")
                if not isinstance(params, dict) or not isinstance(params.get("_meta", {}), dict):
                    raise _RPCError(-32602, "ACP params and metadata must be objects")
                if not notification:
                    with lock:
                        if rpc_id in active.values():
                            error(None, -32600, "Request ID is already in flight")
                            return
                if method == "initialize":
                    if initialized or type(params.get("protocolVersion")) is not int or params["protocolVersion"] < 1:
                        raise _RPCError(-32602, "Expected one ACP initialize request with a protocol version")
                    initialized = True
                    if params.get("_meta", {}).get("language") == "tr":
                        language = "tr"
                    result = {"protocolVersion": 1, "agentInfo": {"name": "oksoko", "version": __version__},
                              "agentCapabilities": {"loadSession": False, "promptCapabilities": {}},
                              "authMethods": [],
                              "_meta": {"oksokoUpdate": redact_data(client_update_status(self.engine.paths))}}
                else:
                    if not initialized:
                        raise _RPCError(-32000, "Initialize the ACP connection first")
                    allowed = _SESSION_FIELDS.get(method)
                    if allowed is None:
                        raise _RPCError(-32601, "Method not found")
                    if params.keys() - allowed - {"_meta"}:
                        raise _RPCError(-32602, "Unsupported ACP parameters")
                    if method == "session/new":
                        cwd = params.get("cwd")
                        if (not isinstance(cwd, str) or "\0" in cwd or not Path(cwd).is_absolute()
                                or Path(cwd).resolve() != self.bound_project_path):
                            raise _RPCError(-32602, "ACP session must use the bound project directory")
                        if params.get("mcpServers", []) != []:
                            raise _RPCError(-32602, "ACP sessions do not accept client-supplied MCP servers")
                        if len(sessions) >= _MAX_SESSIONS:
                            raise _RPCError(-32000, "Too many ACP sessions")
                        session_id = secrets.token_hex(16)
                        sessions[session_id] = _Session(self._owner or secrets.token_hex(32))
                        result = {"sessionId": session_id}
                    else:
                        session_id = params.get("sessionId")
                        session = sessions.get(session_id) if isinstance(session_id, str) else None
                        if session is None:
                            raise _RPCError(-32602, "Unknown ACP session")
                        if self._worker is None:
                            raise _RPCError(-32000, "Specify --worker to bind an allowlisted ACP worker profile")
                        binding = dict(project_id=self._project_id, owner_fingerprint=session.owner,
                                       worker_profile=self._worker)
                        if method == "session/prompt":
                            with lock:
                                if session_id in active or len(active) >= _MAX_ACTIVE_PROMPTS:
                                    raise _RPCError(-32000, "An ACP prompt is already active or the bridge is busy")
                            receipt, description = self._reserve_prompt(session_id, params, rpc_id, binding)
                            session.last_job = receipt["job_id"]
                            with lock:
                                active[session_id] = rpc_id
                            pool.submit(complete_prompt, rpc_id, session_id, binding, receipt, description)
                            return
                        job_id = params.get("jobId", session.last_job)
                        if job_id is None and method == "session/cancel":
                            result = {}
                        elif not isinstance(job_id, str) or re.fullmatch(r"ext-[0-9a-f]{32}", job_id) is None:
                            raise _RPCError(-32602, "ACP job receipt is unavailable")
                        elif method == "session/cancel":
                            receipt = cancel_external_job(
                                self.engine, project_path=self.bound_project_path, **binding, job_id=job_id,
                            )
                            if receipt is None:
                                raise _RPCError(-32602, "ACP job receipt is unavailable")
                            result = {"receipt": redact_data(receipt)}
                        else:
                            result = {"receipt": redact_data(self._receipt(binding, job_id))}
                if not notification:
                    write({"id": rpc_id, "result": result})
            except (PolicyViolationError, SecurityError, StoreError, sqlite3.DatabaseError,
                    OSError, RuntimeError, ValueError) as exc:
                if not notification:
                    code = exc.code if isinstance(exc, _RPCError) else -32000
                    message = (str(exc) if isinstance(exc, (_RPCError, PolicyViolationError, SecurityError, StoreError))
                               else "ACP operation failed")
                    error(rpc_id, code, message)

        with ThreadPoolExecutor(max_workers=_MAX_ACTIVE_PROMPTS, thread_name_prefix="oksoko-acp") as pool:
            try:
                while (line := reader.readline(_MAX_FRAME_BYTES + 1)):
                    if len(line) > _MAX_FRAME_BYTES:
                        error(None, -32600, "ACP frame too large")
                        break
                    if not line.strip():
                        continue
                    try:
                        message = json.loads(line.decode("utf-8"), parse_constant=_reject_constant)
                    except (ValueError, RecursionError):
                        error(None, -32700, "Parse error")
                        continue
                    dispatch(message, pool)
            finally:
                disconnected.set()
