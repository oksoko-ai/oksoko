"""Zero-dependency local JSON-RPC 2.0 MCP stdio server with connection-bound auth & schema validation."""

from __future__ import annotations

import json
import sqlite3
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any, BinaryIO

from oksoko import __version__
from oksoko.adapters.context import SOURCE_MCP_LAUNCHER, is_managed_mcp_wrapper
from oksoko.auth_profiles import is_agy_provider_name
from oksoko.core import OksokoEngine, PolicyViolationError, SubtaskSpec, validate_task_timeout
from oksoko.models import MAX_SQLITE_INTEGER, Mode, PermissionScope, Role, TaskPriority
from oksoko.platform import configured_xdg_path
from oksoko.security import SecurityError, redact_data, redact_secrets
from oksoko.store import FencingTokenError, LeaseConflictError, StoreError, sqlite_error_message

MCP_PROTOCOL_VERSION = "2024-11-05"
DEFAULT_MAX_FRAME_BYTES = 1_048_576  # 1 MiB


class MCPInvalidParamsError(Exception):
    """Raised when an MCP tool call violates tool schema or names an unknown tool (-32602)."""


TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "oksoko_status",
        "description": "Get current project status, active director provider (redacted of lease tokens), tasks, and latest checkpoint.",
        "inputSchema": {
            "type": "object",
            "properties": {"project_path": {"type": "string"}},
            "required": ["project_path"],
        },
    },
    {
        "name": "oksoko_quota",
        "description": "Inspect normalized quota snapshots, deduplicated pools, reserves, and availability.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "oksoko_read_memory",
        "description": "Read the project's human notes and latest committed checkpoint.",
        "inputSchema": {
            "type": "object",
            "properties": {"project_path": {"type": "string"}},
            "required": ["project_path"],
        },
    },
    {
        "name": "oksoko_register_session",
        "description": "Register this MCP connection as DIRECTOR for a registered project.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "provider": {"type": "string"},
                "mode": {"type": "string", "enum": ["chat", "solo", "team"]},
                "permission_scope": {"type": "string", "enum": ["chat_only", "read_only", "workspace_write"]},
                "caller_role": {"type": "string", "enum": ["director", "worker"]},
            },
            "required": ["project_path", "provider"],
        },
    },
    {
        "name": "oksoko_close_session",
        "description": "Release a DIRECTOR session owned by this MCP connection.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "session_id": {"type": "string"},
                "fencing_token": {"type": "integer"},
            },
            "required": ["project_path", "session_id", "fencing_token"],
        },
    },
    {
        "name": "oksoko_checkpoint",
        "description": "Commit a verified checkpoint to SQLite (connection-owned DIRECTOR only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "session_id": {"type": "string"},
                "fencing_token": {"type": "integer"},
                "summary": {"type": "string"},
                "next_step": {"type": "string"},
                "completed_items": {"type": "array", "items": {"type": "string"}},
                "pending_items": {"type": "array", "items": {"type": "string"}},
                "decisions": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["project_path", "session_id", "fencing_token", "summary", "next_step"],
        },
    },
    {
        "name": "oksoko_delegate_worker",
        "description": "Delegate a bounded WORKER subtask (connection-owned DIRECTOR with valid fencing_token only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "session_id": {"type": "string"},
                "fencing_token": {"type": "integer"},
                "description": {"type": "string"},
                "provider": {"type": "string"},
                "permission_scope": {"type": "string", "enum": ["chat_only", "read_only", "workspace_write"]},
                "idempotency_key": {"type": "string"},
                "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 2**63 - 1},
                "idempotent": {"type": "boolean"},
                "has_external_side_effects": {"type": "boolean"},
                "priority": {"type": "string", "enum": ["low", "normal", "critical"]},
            },
            "required": ["project_path", "session_id", "fencing_token", "description"],
        },
    },
]

_TOOLS_BY_NAME: dict[str, dict[str, Any]] = {t["name"]: t for t in TOOLS_SPEC}
_WRITE_TOOLS = {
    "oksoko_register_session",
    "oksoko_close_session",
    "oksoko_checkpoint",
    "oksoko_delegate_worker",
}


def _validate_tool_args(tool_name: str, args: dict[str, Any]) -> None:
    """Strictly validate arguments against published JSON Schema (P2-07)."""
    spec = _TOOLS_BY_NAME.get(tool_name)
    if spec is None:
        raise MCPInvalidParamsError(f"Unknown tool: {tool_name}")
    schema = spec["inputSchema"]
    props = schema.get("properties", {})
    for req_key in schema.get("required", []):
        if req_key not in args:
            raise MCPInvalidParamsError(f"Missing required argument {req_key!r} for {tool_name}")

    if "timeout_seconds" in args:
        try:
            validate_task_timeout(args["timeout_seconds"])
        except ValueError as exc:
            raise MCPInvalidParamsError(str(exc)) from exc

    for key, val in args.items():
        if key not in props:
            raise MCPInvalidParamsError(f"Unexpected argument {key!r} for {tool_name}")
        prop = props[key]
        expected_type = prop.get("type")
        if val is None:
            raise MCPInvalidParamsError(f"Argument {key!r} must not be null")
        if expected_type == "string":
            if not isinstance(val, str):
                raise MCPInvalidParamsError(f"Argument {key!r} must be a string")
            if "\x00" in val:
                raise MCPInvalidParamsError(f"Argument {key!r} must not contain NUL bytes")
            if key == "project_path" and not val.strip():
                raise MCPInvalidParamsError("Argument 'project_path' must be a non-empty path")
        if expected_type == "boolean" and not isinstance(val, bool):
            raise MCPInvalidParamsError(f"Argument {key!r} must be a boolean")
        if expected_type == "integer":
            if not isinstance(val, int) or isinstance(val, bool):
                raise MCPInvalidParamsError(f"Argument {key!r} must be an integer")
            minimum = prop.get("minimum", -(MAX_SQLITE_INTEGER + 1))
            maximum = prop.get("maximum", MAX_SQLITE_INTEGER)
            if not minimum <= val <= maximum:
                raise MCPInvalidParamsError(
                    f"Argument {key!r} must be an integer between {minimum} and {maximum}"
                )
        if expected_type == "array":
            if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                raise MCPInvalidParamsError(f"Argument {key!r} must be an array of strings")
        if "enum" in prop and val not in prop["enum"]:
            raise MCPInvalidParamsError(f"Argument {key!r} must be one of {prop['enum']}")


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Unsupported JSON constant: {token}")


class OksokoMCPServer:
    """Handles MCP JSON-RPC 2.0 requests with connection-bound project/session/role enforcement (P1-08)."""

    def __init__(
        self,
        engine: OksokoEngine,
        *,
        bound_project_path: Path | None = None,
        read_only: bool = True,
        allow_workspace_write: bool = False,
        max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
    ) -> None:
        self.engine = engine
        if bound_project_path is None:
            raise SecurityError("MCP server requires a bound project")
        managed_worker = engine.is_managed_worker_context()
        project = None if managed_worker else engine.require_project(bound_project_path)
        self.bound_project_path = Path(project.canonical_path) if project else bound_project_path.resolve()
        self._bound_project_id = project.project_id if project else None
        self.read_only = read_only or managed_worker
        self.allow_workspace_write = bool(allow_workspace_write and not self.read_only)
        self.max_frame_bytes = max_frame_bytes
        # Sessions registered on THIS stdio connection: session_id -> project_id
        self._owned_sessions: dict[str, str] = {}
        self._initialized = False

    def _visible_tools(self) -> list[dict[str, Any]]:
        if self._bound_project_id is None or self.engine.is_managed_worker_context():
            return []
        if self.read_only:
            return [t for t in TOOLS_SPEC if t["name"] not in _WRITE_TOOLS]
        return list(TOOLS_SPEC)

    def _resolve_allowed_project_path(self, raw_path: str) -> Path:
        if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
            raise MCPInvalidParamsError("Invalid project_path")
        candidate = Path(raw_path).resolve()
        if self.bound_project_path is not None and candidate != self.bound_project_path:
            raise SecurityError(
                f"MCP server is bound to project {self.bound_project_path}; access to {candidate} denied"
            )
        return candidate

    def _verify_connection_owns_session(self, session_id: str, project_id: str) -> None:
        owned_proj = self._owned_sessions.get(session_id)
        if owned_proj is None or owned_proj != project_id:
            raise FencingTokenError(
                f"Session {session_id} is not owned by this MCP connection for project {project_id}"
            )

    @staticmethod
    def _rpc_error(req_id: str | int | None, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": redact_secrets(message)}}

    @staticmethod
    def _tool_error(req_id: str | int | None, message: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0", "id": req_id,
            "result": {"content": [{"type": "text", "text": redact_secrets(message)}], "isError": True},
        }

    def handle_message(self, msg: Any) -> dict[str, Any] | None:
        if not isinstance(msg, dict):
            return self._rpc_error(None, -32600, "Invalid Request: expected JSON object")
        method = msg.get("method")
        has_id = "id" in msg
        req_id = msg.get("id")
        valid_id = req_id is None or type(req_id) in (str, int)
        if msg.get("jsonrpc") != "2.0" or not isinstance(method, str) or not method or not valid_id:
            return self._rpc_error(req_id if valid_id else None, -32600, "Invalid Request: expected JSON-RPC 2.0 envelope")
        params = msg.get("params") if "params" in msg and msg.get("params") is not None else {}
        if not isinstance(params, dict):
            return (
                None
                if not has_id
                else self._rpc_error(req_id, -32602, "Invalid params: expected object")
            )

        # JSON-RPC 2.0 notifications omit `id` and require no response.
        if not has_id:
            return None

        try:
            if method == "initialize":
                self._initialized = True
                result = {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "oksoko", "version": __version__},
                }
            elif method == "ping":
                result = {}
            elif method in ("tools/list", "tools/call") and not self._initialized:
                return self._rpc_error(req_id, -32002, "MCP initialization required")
            elif method == "tools/list":
                result = {"tools": self._visible_tools()}
            elif method == "tools/call":
                name = params.get("name")
                args = params.get("arguments")
                if args is None:
                    args = {}
                if not isinstance(name, str) or not isinstance(args, dict):
                    raise MCPInvalidParamsError("tools/call requires string `name` and object `arguments`")
                _validate_tool_args(name, args)
                tool_data = self._call_tool(name, args)
                result = {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(redact_data(tool_data), indent=2, sort_keys=True),
                        }
                    ],
                    "isError": False,
                }
            else:
                return self._rpc_error(req_id, -32601, f"Method not found: {method}")
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except sqlite3.DatabaseError as exc:
            if method == "tools/call":
                return self._tool_error(req_id, sqlite_error_message(exc))
            return self._rpc_error(req_id, -32603, sqlite_error_message(exc))
        except MCPInvalidParamsError as exc:
            return self._rpc_error(req_id, -32602, str(exc))
        except (FencingTokenError, LeaseConflictError, SecurityError, PolicyViolationError) as exc:
            if method == "tools/call":
                return self._tool_error(req_id, f"UNAUTHORIZED: {exc}")
            return self._rpc_error(req_id, -32603, f"UNAUTHORIZED: {exc}")
        except Exception as exc:
            if method == "tools/call":
                return self._tool_error(req_id, f"ERROR: {exc}")
            return self._rpc_error(req_id, -32603, f"ERROR: {exc}")

    def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        self.engine.require_control_context()
        if self._bound_project_id is None:
            raise SecurityError("MCP connection has no authorized project binding")
        if name in _WRITE_TOOLS and self.read_only:
            raise SecurityError(f"MCP server is running in read-only mode; tool {name!r} denied")

        if name == "oksoko_status":
            proj_path = self._resolve_allowed_project_path(args["project_path"])
            return self.engine.get_status(proj_path)

        if name == "oksoko_quota":
            return self.engine.quota_summary(project_id=self._bound_project_id, persist=not self.read_only)

        if name == "oksoko_read_memory":
            proj_path = self._resolve_allowed_project_path(args["project_path"])
            proj = self.engine.require_project(proj_path)
            text, sha = self.engine.memory.read(Path(proj.canonical_path))
            return {"project_id": proj.project_id, "sha256": sha, "devam_md": redact_secrets(text)}

        if name == "oksoko_register_session":
            # Note: caller_role is never a security boundary; managed worker isolation is enforced
            # via active project lease, OS process-tree ancestry, and OKSOKO_MANAGED_ROLE.
            if str(args.get("caller_role", "director")).lower() == Role.WORKER.value:
                raise FencingTokenError("WORKER cannot self-register as DIRECTOR")
            proj_path = self._resolve_allowed_project_path(args["project_path"])
            proj = self.engine.require_project(proj_path)
            provider = str(args["provider"])
            if (is_agy_provider_name(provider) or self.engine.registry.is_native_agy(provider)
                    or self.engine.registry.explicit_dispatch_only(provider)):
                raise SecurityError("Antigravity is unavailable for MCP director registration")
            if provider not in proj.allowed_providers:
                raise SecurityError(f"Provider {provider!r} is not allowed for project {proj.name}")
            mode = Mode(str(args.get("mode", "team")).lower())
            req_scope = PermissionScope(str(args.get("permission_scope", PermissionScope.READ_ONLY.value)))
            if mode == Mode.CHAT:
                if req_scope == PermissionScope.WORKSPACE_WRITE:
                    raise SecurityError("CHAT mode forbids workspace_write scope")
                req_scope = PermissionScope.CHAT_ONLY
            if req_scope == PermissionScope.WORKSPACE_WRITE and not self.allow_workspace_write:
                raise SecurityError(
                    "MCP server does not authorize workspace_write sessions (start with --allow-write --allow-workspace-write)"
                )
            self.engine._verify_adapter_eligible(
                provider, Role.DIRECTOR, req_scope, cwd=Path(proj.canonical_path), project_root=Path(proj.canonical_path)
            )
            self.engine._enforce_explicit_reserve_admission(
                provider, proj, self.engine.refresh_quotas(proj.allowed_providers), TaskPriority.NORMAL,
            )
            session = self.engine.store.create_director_session(
                proj.project_id, provider, mode, permission_scope=req_scope
            )
            self._owned_sessions[session.session_id] = proj.project_id
            return {
                "session_id": session.session_id,
                "project_id": proj.project_id,
                "provider": session.provider,
                "role": session.role.value,
                "mode": session.mode.value,
                "fencing_token": session.fencing_token,
            }

        if name == "oksoko_close_session":
            proj_path = self._resolve_allowed_project_path(args["project_path"])
            proj = self.engine.require_project(proj_path)
            session_id = str(args["session_id"])
            fencing_token = int(args["fencing_token"])
            self._verify_connection_owns_session(session_id, proj.project_id)
            self.engine.store.verify_director_lease(proj.project_id, session_id, fencing_token)
            self.engine._release_session(session_id, status="completed")
            self._owned_sessions.pop(session_id, None)
            return {"session_id": session_id, "closed": True}

        if name == "oksoko_checkpoint":
            proj_path = self._resolve_allowed_project_path(args["project_path"])
            proj = self.engine.require_project(proj_path)
            session_id = str(args["session_id"])
            fencing_token = int(args["fencing_token"])
            self._verify_connection_owns_session(session_id, proj.project_id)
            self.engine.store.verify_director_lease(proj.project_id, session_id, fencing_token)
            sess = self.engine.store.get_session(session_id)
            assert sess is not None
            cp = self.engine._save_checkpoint_and_memory(
                project=proj,
                session_id=session_id,
                task_id=None,
                director_provider=sess.provider,
                workers=[],
                summary=str(args["summary"]),
                completed_items=list(args.get("completed_items") or []),
                pending_items=list(args.get("pending_items") or []),
                decisions=list(args.get("decisions") or []),
                test_evidence=[],
                failed_attempts=[],
                open_issues=[],
                next_step=str(args["next_step"]),
                fencing_token=fencing_token,
            )
            return {"checkpoint_id": cp.checkpoint_id, "updated": "state_store"}

        if name == "oksoko_delegate_worker":
            proj_path = self._resolve_allowed_project_path(args["project_path"])
            proj = self.engine.require_project(proj_path)
            session_id = str(args["session_id"])
            fencing_token = int(args["fencing_token"])
            self._verify_connection_owns_session(session_id, proj.project_id)
            spec = SubtaskSpec(
                description=str(args["description"]),
                provider=args.get("provider"),
                permission_scope=PermissionScope(str(args.get("permission_scope", "read_only"))),
                idempotency_key=args.get("idempotency_key"),
                timeout_seconds=args.get("timeout_seconds"),
                idempotent=args.get("idempotent", False),
                has_external_side_effects=args.get("has_external_side_effects", False),
            )
            return self.engine.delegate_subtask(
                project_path=proj_path,
                parent_session_id=session_id,
                parent_fencing_token=fencing_token,
                parent_task_id=None,
                spec=spec,
                priority=TaskPriority(str(args.get("priority", "normal"))),
            )

        raise MCPInvalidParamsError(f"Unknown tool: {name}")

    def serve_stdio(
        self,
        in_stream: BinaryIO | None = None,
        out_stream: BinaryIO | None = None,
    ) -> None:
        """Serve MCP over stdio supporting both NDJSON and Content-Length framing with frame size limits."""
        reader = in_stream or sys.stdin.buffer
        writer = out_stream or sys.stdout.buffer
        framing: bool | None = None

        try:
            while True:
                first_line = reader.readline(self.max_frame_bytes + 1)
                if not first_line:
                    break
                if len(first_line) > self.max_frame_bytes:
                    self._write_frame(
                        writer,
                        self._rpc_error(None, -32600, "Frame too large"),
                        bool(framing),
                    )
                    break
                stripped = first_line.strip()
                if not stripped:
                    continue

                use_content_length = bool(re.match(rb"[A-Za-z][A-Za-z0-9-]*[ \t]*:", stripped))
                if framing is not None and framing != use_content_length:
                    self._write_frame(
                        writer, self._rpc_error(None, -32600, "Framing changed within the connection"),
                        framing,
                    )
                    break
                framing = use_content_length
                if use_content_length:
                    headers: dict[bytes, bytes] = {}
                    k, v = stripped.split(b":", 1)
                    headers[k.strip().lower()] = v.strip()
                    invalid_headers = len(first_line) > 4096
                    if invalid_headers:
                        self._write_frame(writer, self._rpc_error(None, -32600, "Invalid frame headers"), True)
                        break
                    for _ in range(32):
                        hdr = reader.readline(4097)
                        if hdr in (b"\r\n", b"\n"):
                            break
                        if (len(hdr) > 4096 or not hdr.endswith(b"\n")
                                or not re.match(rb"[A-Za-z][A-Za-z0-9-]*[ \t]*:", hdr)):
                            invalid_headers = True
                            break
                        hk, hv = hdr.split(b":", 1)
                        hk = hk.strip().lower()
                        if hk == b"content-length" and hk in headers:
                            invalid_headers = True
                            break
                        headers[hk] = hv.strip()
                    else:
                        invalid_headers = True
                    if invalid_headers:
                        self._write_frame(
                            writer,
                            self._rpc_error(None, -32600, "Invalid frame headers"),
                            True,
                        )
                        break
                    raw_len = headers.get(b"content-length")
                    if raw_len is None:
                        self._write_frame(
                            writer,
                            self._rpc_error(None, -32700, "Missing Content-Length header"),
                            True,
                        )
                        break
                    if not raw_len.isdigit() or len(raw_len) > len(str(self.max_frame_bytes)):
                        self._write_frame(
                            writer,
                            self._rpc_error(None, -32700, "Invalid Content-Length"),
                            True,
                        )
                        break
                    length = int(raw_len)
                    if not 0 < length <= self.max_frame_bytes:
                        self._write_frame(
                            writer,
                            self._rpc_error(None, -32600, "Content-Length exceeds limit"),
                            True,
                        )
                        break
                    body = reader.read(length)
                    if len(body) != length:
                        break
                else:
                    body = stripped

                try:
                    msg = json.loads(body.decode("utf-8"), parse_constant=_reject_json_constant)
                except (ValueError, RecursionError):
                    err = self._rpc_error(None, -32700, "Parse error")
                    self._write_frame(writer, err, use_content_length)
                    continue

                resp = self.handle_message(msg)
                if resp is not None:
                    self._write_frame(writer, resp, use_content_length)
        finally:
            # Release any sessions owned by this connection when stdio closes!
            for sid in list(self._owned_sessions.keys()):
                try:
                    self.engine._release_session(sid, status="completed")
                except Exception:
                    pass
            self._owned_sessions.clear()

    @staticmethod
    def _write_frame(writer: BinaryIO, payload: dict[str, Any], content_length: bool) -> None:
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        if content_length:
            header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
            writer.write(header + encoded)
        else:
            writer.write(encoded + b"\n")
        writer.flush()


def _toml_string(value: str) -> str:
    """Encode a TOML 1.0 basic string (escaping control chars including DEL 0x7f)."""
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def render_integration_dry_run(
    oksoko_bin: str | None = None, project_path: str = "/path/to/your/project",
) -> dict[str, Any]:
    """Render non-invasive, project-bound stdio configuration with an absolute command."""
    executable = Path(oksoko_bin or sys.argv[0])
    prefix: list[str] = []
    if executable.name != "oksoko" or not is_managed_mcp_wrapper(executable):
        # Source and wheel installs need the package root when the native client
        # has a different cwd or PATH.
        source = str(Path(__file__).resolve().parents[1])
        executable = Path(sys.executable)
        prefix = ["-I", "-B", "-c", SOURCE_MCP_LAUNCHER, source]
    command = str(executable.absolute())
    args = [*prefix, "--project", str(Path(project_path).resolve()), "mcp-serve", "--read-only"]
    if override := os.environ.get("OKSOKO_HOME"):
        env = {"OKSOKO_HOME": str(Path(override).expanduser().resolve())}
    else:
        env = {key: str(path.resolve()) for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")
               if (path := configured_xdg_path(os.environ, key))}
    json_entry: dict[str, Any] = {"command": command, "args": args}
    toml_args = "[" + ", ".join(_toml_string(item) for item in args) + "]"
    toml = f"[mcp_servers.oksoko]\ncommand = {_toml_string(command)}\nargs = {toml_args}\n"
    shell_prefix: list[str] = []
    if env:
        json_entry["env"] = env
        toml += "env = { " + ", ".join(f"{key} = {_toml_string(value)}"
                                     for key, value in env.items()) + " }\n"
        shell_prefix = ["/usr/bin/env", *(f"{key}={value}" for key, value in env.items())]
    if env and "=" in command:
        ag_argv = [*shell_prefix, "/bin/sh", "-c", 'exec "$@"', "oksoko", command, *args]
    else:
        ag_argv = [*shell_prefix, command, *args]
    return {
        "note": "Dry-run proposal for an explicitly approved client configuration. The server is project-bound and read-only.",
        "claude_code (~/.claude.json or .mcp.json)": {"mcpServers": {"oksoko": json_entry}},
        "codex_cli (~/.codex/config.toml)": toml,
        "antigravity_cli (command)": shlex.join(ag_argv),
    }
