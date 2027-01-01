"""Safe subprocess runner with whole process-group drain, bounded capture, and graceful cancel."""

from __future__ import annotations

import json
import os
import selectors
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Callable

from oksoko.client_evidence import model_label
from oksoko.attempt_spool import MAX_RECEIPT_BYTES, _read_private_bounded
from oksoko.free_tier import strip_free_tier_credentials
from oksoko.models import ErrorKind
from oksoko.platform import _START_GATE, LinuxPlatformAdapter, PlatformUnsupportedError, WindowsPlatform, get_platform
from oksoko.security import SecurityError, redact_secrets, validate_argv_text

DEFAULT_MAX_OUTPUT_BYTES = 262_144
MAX_RECORD_BYTES = 1_048_576
OUTPUT_TRUNCATION_MARKER = "\n...[output truncated by Oksoko]\n"

_terminal_report: ContextVar[dict[str, Any] | None] = ContextVar("terminal_report", default=None)
_process_evidence: ContextVar[list[ProcessResult] | None] = ContextVar("process_evidence", default=None)
_attempt_spool: ContextVar[tuple[Any, bool] | None] = ContextVar("attempt_spool", default=None)


@contextmanager
def attempt_spool_context(spool, *, preserve_spool: bool = True):
    """Bind a per-attempt SpoolConfig to ProcessRunner.run without replacing engine.runner."""
    token = _attempt_spool.set((spool, preserve_spool) if spool is not None else None)
    try:
        yield
    finally:
        _attempt_spool.reset(token)


@contextmanager
def capture_process_evidence():
    """Expose process results before adapter parsing, including to enclosing captures."""
    results: list[ProcessResult] = []
    token = _process_evidence.set(results)
    try:
        yield results
    finally:
        _process_evidence.reset(token)
        if results and (parent := _process_evidence.get()) is not None:
            parent[:] = results


@contextmanager
def capture_terminal_report(enabled: bool):
    report: dict[str, Any] = {}
    token = _terminal_report.set(report if enabled else None)
    try:
        yield report
    finally:
        _terminal_report.reset(token)


def unique_report_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return fields


def reported_token_counts(usage: Any, provider: str | None = None) -> dict[str, int]:
    """Keep only bounded counters whose meaning is known for this terminal record."""
    if not isinstance(usage, dict):
        return {}

    def valid(value: Any) -> bool:
        return type(value) is int and 0 <= value < 2**60

    keys = ("input_tokens", "output_tokens")
    if provider == "claude":
        # Claude reports uncached input, cache reads and cache creation separately.
        keys += ("cache_read_input_tokens", "cache_creation_input_tokens")
    counts = {key: usage[key] for key in keys if valid(usage.get(key))}
    if provider == "codex":
        # Codex includes reads in input. The Responses detail and CLI field must agree.
        reads = [usage["cached_input_tokens"]] if "cached_input_tokens" in usage else []
        details = usage.get("input_tokens_details")
        if isinstance(details, dict) and "cached_tokens" in details:
            reads.append(details["cached_tokens"])
        if (reads and all(valid(n) and n == reads[0] for n in reads)
                and ("input_tokens" not in usage or reads[0] <= counts.get("input_tokens", -1))):
            counts["cached_input_tokens"] = reads[0]
    return counts


class _TerminalReport:
    """Collect numeric usage and model metadata from a validated CLI response."""

    def __init__(self, observer) -> None:
        self.observer = observer
        self.line_oriented = getattr(observer, "line_oriented", True)
        self.buffer = bytearray()
        self.fields: dict[str, Any] = {}
        self.overflow = False
        self._terminal: dict[str, Any] | None = None

    def feed(self, chunk: bytes | None) -> ProcessProgress | None:
        progress = self.observer.feed(chunk)
        if chunk is None:
            return
        if self.line_oriented:
            self._read(chunk, event_stream=True)
        elif not self.overflow:
            if len(chunk) + len(self.buffer) <= self.observer.MAX_PARSE_BYTES:
                self.buffer.extend(chunk)
            else:
                self.overflow = True
                self.buffer.clear()
        return progress

    def _read(self, raw: bytes | bytearray, *, event_stream: bool) -> None:
        try:
            value = json.loads(raw, object_pairs_hook=unique_report_fields)
        except (ValueError, RecursionError):
            return
        if not isinstance(value, dict):
            return
        kind = value.get("type")
        if event_stream and kind not in ("thread.started", "turn.completed", "result"):
            return
        from oksoko.smart_routing import attribution_label

        mode = getattr(self.observer, "mode", None)
        keys = ("reasoning_effort",) if mode == "claude" else ("model", "reasoning_effort")
        fields = {key: label for key in keys if (label := attribution_label(value.get(key))) is not None}
        if kind == "thread.started":
            if self._terminal is None:
                self.fields.update(fields)
            return
        if not getattr(self.observer, "session_usage", False):
            provider = "codex" if kind == "turn.completed" else mode
            fields.update(reported_token_counts(value.get("usage"), provider))
        if self._terminal is None:
            self._terminal = fields
            self.fields.update(fields)
        elif self._terminal != fields:
            # A second, conflicting result cannot patch missing fields of the first.
            self.fields.clear()

    def result(self, summary: JsonTerminalOutput | None = None) -> dict[str, Any]:
        if not self.line_oriented and not self.overflow and self.buffer:
            self._read(self.buffer, event_stream=False)
            self.buffer.clear()
        if getattr(self.observer, "mode", None) == "claude":
            summary = summary or self.observer.output_summary(0)
        if summary is not None and getattr(self.observer, "mode", None) == "claude":
            # The observer also validates JSONL, including ambiguous multi-result streams.
            labels = {key: summary.metadata[key] for key in ("model", "models", "model_source")
                      if key in summary.metadata}
            if "reasoning_effort" in self.fields:
                labels["reasoning_effort"] = self.fields["reasoning_effort"]
            return {**labels, **reported_token_counts(summary.metadata, "claude")}
        return dict(self.fields)


@contextmanager
def open_private_text(path: Path, *, exclusive: bool = False, private_parent: bool = False):
    """Safely open a single-link regular file for private text output."""
    platform = get_platform()
    if isinstance(platform, WindowsPlatform):
        flags = os.O_WRONLY | os.O_CREAT | (os.O_EXCL if exclusive else 0)
        with os.fdopen(platform.open_nofollow(path, flags), "w", encoding="utf-8") as stream:
            stream.truncate(0)
            yield stream
        return
    dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if private_parent:
            os.fchmod(dir_fd, 0o700)
        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        if exclusive:
            flags |= os.O_EXCL
        fd = os.open(path.name, flags, 0o600, dir_fd=dir_fd)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise SecurityError("Private output must be a regular file with a single link")
            os.fchmod(fd, 0o600)
            os.ftruncate(fd, 0)
            yield stream
    finally:
        os.close(dir_fd)

# Minimal safe base environment passed to child CLIs (prevents leaking unrelated secrets).
SAFE_BASE_ENV_KEYS = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "LANG",
    "TERM",
    "TMPDIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_CACHE_HOME",
    "XDG_RUNTIME_DIR",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "OKSOKO_HOME",
    "CODEX_HOME",
    "CLAUDE_CONFIG_DIR",
)

_WINDOWS_ENV_KEYS = frozenset({
    "SYSTEMROOT", "WINDIR", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "PATHEXT",
})

_WINDOWS_START_GATE = """
import ctypes
import datetime
import hashlib
import json
import msvcrt
import os
import stat
import subprocess
import sys
import threading

gate = msvcrt.open_osfhandle(int(sys.argv[1]), os.O_RDONLY | os.O_BINARY)
ack = msvcrt.open_osfhandle(int(sys.argv[2]), os.O_WRONLY | os.O_BINARY)
os.set_inheritable(gate, False)
os.set_inheritable(ack, False)
authorized = os.read(gate, 1)
os.close(gate)
if authorized != b"1":
    raise SystemExit(125)
spool_cfg = None
cmd_args = sys.argv[3:]
if len(cmd_args) >= 2 and cmd_args[0] == "--spool-json":
    spool_cfg = json.loads(cmd_args[1])
    cmd_args = cmd_args[2:]
popen_kwargs = {"shell": False}
pump_threads = []
pump_results = {}
oversized_by_stream = {"stdout": False, "stderr": False}
write_failed_flag = [False]
if spool_cfg and spool_cfg.get("spool_dir"):
    popen_kwargs["stdout"] = subprocess.PIPE
    popen_kwargs["stderr"] = subprocess.PIPE
agent = subprocess.Popen(cmd_args, **popen_kwargs)
if spool_cfg and spool_cfg.get("spool_dir"):
    max_bytes = int(spool_cfg.get("max_spool_bytes") or (16 * 1024 * 1024))
    spool_dir = spool_cfg["spool_dir"]
    def _pump(pipe, fpath, key):
        h = hashlib.sha256()
        total = 0
        try:
            if os.path.islink(fpath):
                raise OSError("Symlink spool file rejected")
            fd = os.open(fpath, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_BINARY)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                os.close(fd)
                raise OSError("Non-regular spool file rejected")
            with os.fdopen(fd, "wb", closefd=True) as out_fh:
                while True:
                    # Forward short events before the provider exits.
                    blk = pipe.read1(65536)
                    if not blk:
                        break
                    total += len(blk)
                    if not oversized_by_stream[key]:
                        if total > max_bytes:
                            oversized_by_stream[key] = True
                        else:
                            h.update(blk)
                            out_fh.write(blk)
                            out_fh.flush()
                out_fh.flush()
                os.fsync(out_fh.fileno())
        except OSError:
            write_failed_flag[0] = True
        finally:
            try:
                pipe.close()
            except OSError:
                pass
            pump_results[key] = (total, None if oversized_by_stream[key] else h.hexdigest())
    t_o = threading.Thread(target=_pump, args=(agent.stdout, os.path.join(spool_dir, "stdout.log"), "stdout"), daemon=True)
    t_e = threading.Thread(target=_pump, args=(agent.stderr, os.path.join(spool_dir, "stderr.log"), "stderr"), daemon=True)
    t_o.start()
    t_e.start()
    pump_threads.extend((t_o, t_e))
os.write(ack, b"1")
os.close(ack)
rc = agent.wait()
for pt in pump_threads:
    pt.join(timeout=15)
if any(pt.is_alive() for pt in pump_threads):
    write_failed_flag[0] = True
if spool_cfg and spool_cfg.get("spool_dir"):
    try:
        out_len, out_sha = pump_results.get("stdout", (0, None))
        err_len, err_sha = pump_results.get("stderr", (0, None))
        out_over = bool(oversized_by_stream["stdout"])
        err_over = bool(oversized_by_stream["stderr"])
        oversized = out_over or err_over
        leader = os.getpid()
        start_id = None
        try:
            from ctypes import wintypes as w
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetCurrentProcess.restype = w.HANDLE
            k32.GetProcessTimes.argtypes = [w.HANDLE, ctypes.POINTER(w.FILETIME), ctypes.POINTER(w.FILETIME),
                                            ctypes.POINTER(w.FILETIME), ctypes.POINTER(w.FILETIME)]
            k32.GetProcessTimes.restype = w.BOOL
            created, exited, system, user = (w.FILETIME() for _ in range(4))
            if k32.GetProcessTimes(k32.GetCurrentProcess(), ctypes.byref(created), ctypes.byref(exited),
                                   ctypes.byref(system), ctypes.byref(user)):
                ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
                if ticks:
                    start_id = "windows:filetime:" + str(ticks)
        except Exception:
            pass
        receipt = {
            "attempt_id": spool_cfg.get("attempt_id"),
            "task_id": spool_cfg.get("task_id"),
            "fencing_token": spool_cfg.get("fencing_token"),
            "pgid": leader,
            "process_start_id": start_id,
            "returncode": rc,
            "finished_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "stdout_bytes": out_len,
            "stderr_bytes": err_len,
            "stdout_sha256": None if out_over else out_sha,
            "stderr_sha256": None if err_over else err_sha,
            "stdout_oversized": out_over,
            "stderr_oversized": err_over,
            "oversized": oversized,
            "write_failed": bool(write_failed_flag[0]),
        }
        tmp_path = os.path.join(spool_cfg["spool_dir"], "exit.json.tmp." + str(leader))
        dst_path = os.path.join(spool_cfg["spool_dir"], "exit.json")
        if os.path.islink(tmp_path):
            raise OSError("Symlink receipt file rejected")
        rfd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_BINARY)
        if not stat.S_ISREG(os.fstat(rfd).st_mode):
            os.close(rfd)
            raise OSError("Non-regular exit receipt file")
        with os.fdopen(rfd, "wb", closefd=True) as rf:
            rf.write(json.dumps(receipt, sort_keys=True).encode("utf-8"))
            rf.flush()
            os.fsync(rf.fileno())
        os.replace(tmp_path, dst_path)
    except OSError:
        pass
raise SystemExit(rc)
"""


def _spawn_windows_gate(platform, argv, gate_read, ack_write, *, spool_json: str | None = None, **kwargs):
    import msvcrt

    handles = [msvcrt.get_osfhandle(fd) for fd in (gate_read, ack_write)]
    startup = subprocess.STARTUPINFO(lpAttributeList={"handle_list": handles})
    gate_args = ["--spool-json", spool_json, *argv] if spool_json is not None else list(argv)
    try:
        for handle in handles:
            os.set_handle_inheritable(handle, True)
        proc = subprocess.Popen(
            [sys.executable, "-I", "-c", _WINDOWS_START_GATE, *map(str, handles), *gate_args],
            creationflags=platform.creation_flags, startupinfo=startup, close_fds=True, **kwargs,
        )
    finally:
        # The caller closes both ends even if spawn fails.
        for handle in handles:
            os.set_handle_inheritable(handle, False)
    try:
        platform.attach_process(proc)
    except BaseException:
        try:
            proc.kill()  # The gate still has not received authorization.
        finally:
            try:
                proc.wait(timeout=3)
            finally:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream is not None:
                        stream.close()
        raise
    return proc


class _WindowsStartupCanceled(Exception):
    pass


def _wait_windows_ack(fd: int, remaining: float, should_cancel: Callable[[], bool]) -> None:
    from oksoko._windows import pipe_readable

    stop_at = time.monotonic() + remaining
    while True:
        if should_cancel():
            raise _WindowsStartupCanceled()
        if pipe_readable(fd):
            return
        time_left = stop_at - time.monotonic()
        if time_left <= 0:
            raise TimeoutError("Timed out confirming agent startup")
        time.sleep(min(0.02, time_left))


def build_sanitized_env(
    *,
    env_overrides: dict[str, str] | None = None,
    strip_env_keys: tuple[str, ...] = (),
    allow_env_keys: tuple[str, ...] = (),
) -> dict[str, str]:
    """Build a minimal sanitized environment excluding unrelated secrets and paid API keys."""
    env: dict[str, str] = {}
    allowed = set(SAFE_BASE_ENV_KEYS) | set(allow_env_keys)
    if os.name == "nt":
        allowed.update(_WINDOWS_ENV_KEYS)
    for key, value in os.environ.items():
        if key in allowed or key.startswith("LC_"):
            env[key] = value
    if env_overrides:
        for k, v in env_overrides.items():
            env[k] = v
    for key in (
        *strip_env_keys,
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_CUSTOM_HEADERS",
        "ANTHROPIC_PROFILE",
        "ANTHROPIC_CONFIG_DIR",
        "ANTHROPIC_BEDROCK_BASE_URL",
        "ANTHROPIC_VERTEX_BASE_URL",
        "ANTHROPIC_VERTEX_PROJECT_ID",
        "ANTHROPIC_FOUNDRY_API_KEY",
        "ANTHROPIC_FOUNDRY_BASE_URL",
        "ANTHROPIC_FOUNDRY_RESOURCE",
        "AWS_BEARER_TOKEN_BEDROCK",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CLOUD_ML_REGION",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_GEMINI_BASE_URL",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_CLOUD_LOCATION",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "AGY_ADC_AUTH",
        "CODEX_API_KEY",
        "SSH_AUTH_SOCK",
    ):
        env.pop(key, None)
    return strip_free_tier_credentials(env)


# Keep the registered group leader alive until the CLI and its descendants exit.
@dataclass(frozen=True)
class JsonTerminalOutput:
    text: str
    session_id: str | None
    metadata: dict[str, Any]


class ProcessProgress(StrEnum):
    AGENT_MESSAGE = "agent_message"
    COMMAND_EXECUTION = "command_execution"
    FILE_CHANGE = "file_change"
    MCP_TOOL_CALL = "mcp_tool_call"
    TURN_COMPLETED = "turn_completed"


@dataclass(frozen=True)
class ProcessDiagnostics:
    timeout_seconds: float
    idle_timeout_seconds: float | None
    duration_seconds: float
    last_output_seconds: float | None
    last_progress_seconds: float | None
    last_progress: ProcessProgress | None
    stdout_bytes: int
    stderr_bytes: int
    returncode: int
    stop_reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def message(self) -> str:
        limit = f"Limit {self.timeout_seconds:g}s"
        if self.idle_timeout_seconds is not None:
            limit += f", idle limit {self.idle_timeout_seconds:g}s"
        progress = "none" if self.last_progress is None else f"{self.last_progress} at {self.last_progress_seconds:g}s"
        activity = "none" if self.last_output_seconds is None else f"at {self.last_output_seconds:g}s"
        return (
            f"{self.stop_reason}. {limit}. Elapsed {self.duration_seconds:g}s. "
            f"Last progress {progress}. Last output {activity} "
            f"(stdout {self.stdout_bytes} bytes, stderr {self.stderr_bytes} bytes). Exit {self.returncode}."
        )


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool
    canceled: bool
    duration_seconds: float
    pid: int
    pgid: int = 0
    log_path: str | None = None
    stdout_validation: tuple[bool, str | None] | None = None
    stdout_bytes: int = 0
    stderr_bytes: int = 0
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    stdout_json: JsonTerminalOutput | None = None
    output_incomplete: bool = False
    stderr_error_kind: ErrorKind | None = None
    stderr_retry_after_seconds: int | None = None
    stderr_refresh_failed: bool = False
    diagnostics: ProcessDiagnostics | None = None
    passed_model: str | None = None
    passed_effort: str | None = None


def _client_options(argv: list[str], observer) -> tuple[str | None, str | None]:
    mode = getattr(observer, "mode", None)
    if mode not in ("claude", "agy", "codex"):
        return None, None
    options = argv[1:argv.index("--")] if "--" in argv else argv[1:]
    model_flag = "-m" if mode == "codex" else "--model"
    model = effort = None
    for flag, value in zip(options, options[1:]):
        if flag == model_flag:
            model = model_label(value)
        elif mode == "claude" and flag == "--effort":
            effort = model_label(value)
        elif mode == "codex" and flag == "-c" and value.startswith("model_reasoning_effort="):
            quoted = value.partition("=")[2]
            if quoted.startswith('"') and quoted.endswith('"'):
                effort = model_label(quoted[1:-1])
    return model, effort


def _read_bounded(
    stream,
    limit_bytes: int,
    sink: list[bytes],
    stream_name: str = "stdout",
    on_output_chunk: Callable[[str, str], None] | None = None,
    observe: Callable[[bytes | None], None] | None = None,
    stats: dict[str, int | float | bool] | None = None,
    *,
    line_oriented: bool = True,
    truncate_long_records: bool = False,
) -> None:
    """Read stream up to limit_bytes while draining the remainder to prevent deadlock."""
    captured = 0
    total_bytes = 0
    record = bytearray()
    skipping_record = False
    while True:
        chunk = stream.read1(8192)
        if not chunk:
            break
        total_bytes += len(chunk)
        if stats is not None:
            stats["last_output"] = time.monotonic()
        if observe is not None:
            try:
                if not line_oriented:
                    observe(chunk)
                else:
                    parts = chunk.split(b"\n")
                    for index, part in enumerate(parts):
                        complete = index < len(parts) - 1
                        if not skipping_record:
                            piece = part + b"\n" if complete else part
                            remaining = MAX_RECORD_BYTES + 1 - len(record)
                            record.extend(piece[:remaining])
                            if len(record) > MAX_RECORD_BYTES:
                                observe(bytes(record) if truncate_long_records else None)
                                skipping_record = True
                                record.clear()
                            elif complete:
                                observe(bytes(record))
                                record.clear()
                        if complete:
                            skipping_record = False
            except Exception:
                if stats is not None:
                    stats["observer_failed"] = True
                observe = None
        if captured < limit_bytes:
            remaining = limit_bytes - captured
            sink.append(chunk[:remaining])
            captured += min(len(chunk), remaining)
    if observe is not None and record:
        try:
            observe(bytes(record))
        except Exception:
            if stats is not None:
                stats["observer_failed"] = True
    truncated = total_bytes > limit_bytes
    if stats is not None:
        stats["bytes"] = total_bytes
        stats["truncated"] = truncated
        stats["complete"] = True
    if truncated:
        sink.append(OUTPUT_TRUNCATION_MARKER.encode())
    if on_output_chunk is not None:
        try:
            on_output_chunk(stream_name, redact_secrets(b"".join(sink).decode("utf-8", errors="replace")))
        except Exception:
            pass


def terminate_process_group(pid: int, grace_seconds: float = 3.0) -> bool:
    """Delegate process-group termination to the active PlatformAdapter."""
    return get_platform().terminate_process_group(pid, grace_seconds=grace_seconds)


class _StartupTimeout(TimeoutError):
    pass


class _SpoolTailStream:
    """Thread-safe file-like tail reader that drains completely to EOF after done_event is set."""

    def __init__(self, path: Path, done_event: threading.Event, poll_seconds: float = 0.02) -> None:
        self._path = path
        self._done = done_event
        self._poll = poll_seconds
        self._lock = threading.Lock()
        self._fh = None
        self._closed = False

    def _ensure_open(self) -> bool:
        with self._lock:
            if self._fh is not None:
                return True
            if self._closed:
                return False
            plat = get_platform()
            if isinstance(plat, WindowsPlatform):
                try:
                    linfo = plat.lstat(self._path)
                except (FileNotFoundError, OSError):
                    return False
                if not stat.S_ISREG(linfo.st_mode) or stat.S_ISLNK(linfo.st_mode):
                    return False
                try:
                    plat.verified_acl(self._path)
                except Exception:
                    return False
            flags = os.O_RDONLY
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            if hasattr(os, "O_NONBLOCK"):
                flags |= os.O_NONBLOCK
            if hasattr(os, "O_BINARY"):
                flags |= os.O_BINARY
            try:
                fd = os.open(self._path, flags)
            except FileNotFoundError:
                return False
            except OSError:
                return False
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    os.close(fd)
                    return False
                self._fh = os.fdopen(fd, "rb", closefd=True)
                return True
            except OSError:
                try:
                    os.close(fd)
                except OSError:
                    pass
                return False

    def read1(self, size: int = 8192) -> bytes:
        while True:
            with self._lock:
                if self._closed:
                    return b""
            if self._ensure_open():
                with self._lock:
                    if self._closed or self._fh is None:
                        return b""
                    data = self._fh.read(size)
                if data:
                    return data
                if self._done.is_set():
                    with self._lock:
                        if self._closed or self._fh is None:
                            return b""
                        return self._fh.read(size)
            elif self._done.is_set():
                if self._ensure_open():
                    continue
                return b""
            time.sleep(self._poll)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            fh = self._fh
            self._fh = None
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass


class ProcessRunner:
    """Executes CLI commands safely without a shell and verifies whole process-group shutdown."""

    def __init__(
        self, logs_dir: Path, max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES, *, create: bool = True,
        os_readonly_sandbox: bool = False,
        sandbox_writable_tmpfs: bool = False,
        sandbox_unshare_net: bool = False,
        sandbox_tmpfs_bytes: int = 256 * 1024 * 1024,
        spool=None,
    ) -> None:
        self.logs_dir = logs_dir
        if create:
            self.logs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.max_output_bytes = max_output_bytes
        self.os_readonly_sandbox = os_readonly_sandbox
        self.sandbox_writable_tmpfs = sandbox_writable_tmpfs
        self.sandbox_unshare_net = sandbox_unshare_net
        self.sandbox_tmpfs_bytes = max(16 * 1024 * 1024, int(sandbox_tmpfs_bytes))
        self.spool = spool

    @staticmethod
    def verify_readonly_sandbox() -> str:
        platform = get_platform()
        if not isinstance(platform, LinuxPlatformAdapter):
            raise PlatformUnsupportedError("OS read-only sandbox requires Linux")
        return platform.readonly_sandbox_binary()

    def run(
        self,
        argv: list[str],
        *,
        cwd: Path,
        timeout_seconds: float = 600,
        idle_timeout_seconds: float | None = None,
        read_only: bool = False,
        startup_stderr_banner: str | None = None,
        env_overrides: dict[str, str] | None = None,
        strip_env_keys: tuple[str, ...] = (),
        allow_env_keys: tuple[str, ...] = (),
        stdin_text: str | None = None,
        cancel_event: threading.Event | None = None,
        is_canceled_fn: Callable[[], bool] | None = None,
        on_start: Callable[[int], Callable[..., None] | None] | None = None,
        on_output_chunk: Callable[[str, str], None] | None = None,
        log_name: str | None = None,
        stdout_observer=None,
        prepared_env: dict[str, str] | None = None,
        launch_check: Callable[[], None] | None = None,
        pre_commit_check: Callable[[], None] | None = None,
        capture_limit_bytes: int | None = None,
        retain_raw_output: bool = True,
        pass_fds: tuple[int, ...] = (),
        spool=None,
        preserve_spool: bool = False,
    ) -> ProcessResult:
        if not argv:
            raise ValueError("argv must not be empty")
        input_bytes = memoryview(stdin_text.encode("utf-8")) if stdin_text is not None else None
        capture_limit = self.max_output_bytes if capture_limit_bytes is None else min(
            self.max_output_bytes, capture_limit_bytes,
        )
        raw_capture_limit = capture_limit if retain_raw_output else 0
        # The adapter contract imports ProcessResult, so import the classifier at runtime.
        from oksoko.adapters.base import StderrClassifier

        stderr_classifier = StderrClassifier()
        safe_argv = [validate_argv_text(str(a), "argv") for a in argv]
        env = strip_free_tier_credentials(prepared_env) if prepared_env is not None else build_sanitized_env(
            env_overrides=env_overrides,
            strip_env_keys=strip_env_keys,
            allow_env_keys=allow_env_keys,
        )
        if read_only or self.os_readonly_sandbox:
            env["PYTHONDONTWRITEBYTECODE"] = "1"
        plat = get_platform()
        plat.require_managed_process_groups()
        if self.os_readonly_sandbox:
            if pass_fds:
                raise PlatformUnsupportedError("OS read-only sandbox cannot inherit adapter file descriptors")
            bwrap_argv = [
                self.verify_readonly_sandbox(), "--die-with-parent", "--unshare-user", "--unshare-pid",
                "--cap-drop", "ALL", "--ro-bind", "/", "/", "--proc", "/proc", "--dev", "/dev",
            ]
            if self.sandbox_unshare_net:
                bwrap_argv.append("--unshare-net")
            resolved_cwd = cwd.resolve(strict=True)
            if self.sandbox_writable_tmpfs:
                if resolved_cwd == Path("/tmp"):
                    raise ValueError("OS read-only sandbox with writable tmpfs cannot use /tmp itself as cwd")
                bwrap_argv.extend([
                    "--perms", "0700", "--size", str(self.sandbox_tmpfs_bytes),
                    "--tmpfs", "/tmp", "--setenv", "TMPDIR", "/tmp",
                ])
                env["TMPDIR"] = "/tmp"
            if any(mount in resolved_cwd.parents for mount in (Path("/tmp"), Path("/dev"))):
                bwrap_argv.extend(["--ro-bind", str(resolved_cwd), str(resolved_cwd)])
            bwrap_argv.extend(["--chdir", str(resolved_cwd), "--", *safe_argv])
            safe_argv = bwrap_argv
        windows = isinstance(plat, WindowsPlatform)
        if windows:
            if pass_fds:
                raise PlatformUnsupportedError("Managed Windows launches cannot pass POSIX file descriptors")
            executable = Path(safe_argv[0])
            if not executable.is_absolute() or executable.suffix.lower() != ".exe":
                raise PlatformUnsupportedError("Managed Windows launches require an absolute .exe path")
            system_root = os.environ.get("SYSTEMROOT")
            if system_root:
                env["SYSTEMROOT"] = system_root

        started = time.monotonic()
        hard_limit = max(1, timeout_seconds)
        deadline = started + hard_limit

        def should_cancel() -> bool:
            return bool((cancel_event and cancel_event.is_set())
                        or (is_canceled_fn and is_canceled_fn()))

        if should_cancel():
            result = ProcessResult(125, "", "", False, True, 0, 0, diagnostics=ProcessDiagnostics(
                hard_limit, idle_timeout_seconds, 0, None, None, None, 0, 0, 125, "canceled_before_launch",
            ))
            if (evidence := _process_evidence.get()) is not None:
                evidence[:] = [result]
            return result
        gate_read = gate_write = ack_read = ack_write = None
        ctx_spool = _attempt_spool.get()
        if spool is not None:
            active_spool = spool
            effective_preserve_spool = preserve_spool
        elif self.spool is not None:
            active_spool = self.spool
            effective_preserve_spool = preserve_spool
        elif ctx_spool is not None:
            active_spool, ctx_preserve = ctx_spool
            effective_preserve_spool = preserve_spool or ctx_preserve
        else:
            active_spool = None
            effective_preserve_spool = preserve_spool
        spool_done = threading.Event() if active_spool is not None else None
        out_tail_stream = err_tail_stream = None
        command = safe_argv
        if launch_check is not None:
            launch_check()
        if on_start is not None or windows or active_spool is not None:
            gate_read, gate_write = os.pipe()
            try:
                ack_read, ack_write = os.pipe()
            except BaseException:
                os.close(gate_read)
                os.close(gate_write)
                raise
            env_spec = (
                json.dumps(active_spool.to_gate_payload("inherit" if env else "empty"))
                if active_spool is not None
                else ("inherit" if env else "empty")
            )
            command = [
                sys.executable, "-I", "-c", _START_GATE, str(gate_read), str(ack_write),
                ",".join(map(str, pass_fds)), env_spec, *safe_argv,
            ]
        try:
            options = dict(
                cwd=str(cwd),
                stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                stdout=subprocess.DEVNULL if active_spool is not None else subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                shell=False,
            )
            if windows:
                if active_spool is not None:
                    spool_json = json.dumps(active_spool.to_gate_payload("inherit" if env else "empty"))
                    proc = _spawn_windows_gate(plat, safe_argv, gate_read, ack_write, spool_json=spool_json, **options)
                else:
                    proc = _spawn_windows_gate(plat, safe_argv, gate_read, ack_write, **options)
            else:
                proc = subprocess.Popen(
                    command, start_new_session=True, **options,
                    pass_fds=(*pass_fds, gate_read, ack_write) if gate_read is not None else pass_fds,
                )
        except BaseException:
            if gate_write is not None:
                os.close(gate_write)
                os.close(ack_read)
            raise
        finally:
            if gate_read is not None:
                os.close(gate_read)
                os.close(ack_write)

        pgid = proc.pid

        out_chunks: list[bytes] = []
        err_chunks: list[bytes] = []
        out_stats: dict[str, int | float | bool] = {"bytes": 0, "truncated": False}
        err_stats: dict[str, int | float | bool] = {"bytes": 0, "truncated": False}

        def read_output(stream, limit, sink, name, callback, observe, stats, **kwargs):
            try:
                _read_bounded(stream, limit, sink, name, callback, observe, stats, **kwargs)
            except Exception:
                stats["read_failed"] = True
            finally:
                if isinstance(stream, _SpoolTailStream):
                    stream.close()
                elif stats.get("read_failed"):
                    try:
                        stream.close()
                    except OSError:
                        pass

        destination = _terminal_report.get()
        report = _TerminalReport(stdout_observer) if destination is not None and stdout_observer is not None else None
        observer = report or stdout_observer
        long_record = getattr(stdout_observer, "feed_long_record", None)
        last_progress: tuple[float, ProcessProgress] | None = None
        stopped_at: float | None = None

        def observe_stdout(chunk: bytes | None) -> None:
            nonlocal last_progress
            if long_record is not None and chunk is not None and len(chunk) > MAX_RECORD_BYTES:
                long_record(chunk)
                return
            progress = observer.feed(chunk)
            if isinstance(progress, ProcessProgress) and stopped_at is None:
                last_progress = time.monotonic(), progress

        if active_spool is not None and spool_done is not None:
            out_tail_stream = _SpoolTailStream(active_spool.spool_dir / "stdout.log", spool_done)
            err_tail_stream = _SpoolTailStream(active_spool.spool_dir / "stderr.log", spool_done)

        t_out = threading.Thread(
            target=read_output,
            args=(out_tail_stream if out_tail_stream is not None else proc.stdout,
                  raw_capture_limit, out_chunks, "stdout", on_output_chunk,
                  observe_stdout if observer else None, out_stats),
            kwargs={"line_oriented": getattr(observer, "line_oriented", True),
                    "truncate_long_records": long_record is not None},
            daemon=True,
        )
        t_err = threading.Thread(
            target=read_output,
            args=(err_tail_stream if err_tail_stream is not None else proc.stderr,
                  raw_capture_limit, err_chunks, "stderr",
                  on_output_chunk if retain_raw_output else None,
                  None if retain_raw_output else stderr_classifier.feed, err_stats),
            kwargs={"truncate_long_records": True},
            daemon=True,
        )
        timed_out = False
        canceled = False
        completed_normally = False
        stop_reason = None
        input_writer = None

        def interruption(now: float, *, draining: bool = False) -> str | None:
            if canceled or should_cancel():
                return "canceled"
            if now >= deadline:
                return "drain_timeout" if draining else "hard_timeout"
            if not draining and idle_timeout_seconds is not None:
                progress = last_progress
                if now >= max(running_since, progress[0] if progress else running_since) + idle_timeout_seconds:
                    return "idle_timeout"
            return None

        def write_input() -> None:
            try:
                with proc.stdin as stream:
                    if input_bytes:
                        stream.write(input_bytes)
                        stream.flush()
            except OSError:
                pass

        try:
            t_out.start()
            t_err.start()
            if gate_write is not None:
                authorize_launch = on_start(proc.pid) if on_start is not None else None
                canceled = should_cancel()
                if not canceled:
                    try:
                        if launch_check is not None:
                            launch_check()

                        def launch() -> None:
                            closed = True
                            try:
                                if windows and should_cancel():
                                    raise _WindowsStartupCanceled()
                                if launch_check is not None:
                                    launch_check()
                                remaining = min(5.0, deadline - time.monotonic())
                                if remaining <= 0:
                                    raise _StartupTimeout("Startup deadline expired before gate release")
                                closed = False  # An interruption from here on does not tell whether the gate opened.
                                os.write(gate_write, b"1")
                            except BaseException as exc:
                                # While the gate is closed, the agent receives nothing. A failed write leaves it closed.
                                exc.launch_refused = closed or isinstance(exc, OSError)
                                raise
                            if windows:
                                try:
                                    _wait_windows_ack(ack_read, remaining, should_cancel)
                                except TimeoutError as exc:
                                    raise _StartupTimeout(str(exc)) from exc
                            else:
                                with selectors.DefaultSelector() as selector:
                                    selector.register(ack_read, selectors.EVENT_READ)
                                    if not selector.select(remaining):
                                        raise _StartupTimeout("Timed out confirming agent startup")
                            # EOF means the gate exited without starting the agent.
                            if os.read(ack_read, 1) != b"1":
                                raise RuntimeError("Agent startup gate closed before acknowledgement")

                        if authorize_launch is None:
                            if pre_commit_check is not None:
                                pre_commit_check()
                            launch()
                        elif pre_commit_check is not None:
                            try:
                                authorize_launch(launch, pre_commit_check)
                            except TypeError:
                                pre_commit_check()
                                authorize_launch(launch)
                        else:
                            authorize_launch(launch)
                    except _WindowsStartupCanceled:
                        canceled = True
                    except _StartupTimeout:
                        timed_out = True
                        stop_reason = "startup_timeout"
                        stopped_at = time.monotonic()
                    except BrokenPipeError:
                        if not should_cancel():
                            raise
                        canceled = True
                os.close(gate_write)
                gate_write = None

            running_since = time.monotonic()
            if timed_out:
                terminate_process_group(pgid, grace_seconds=1.5)

            if windows and proc.stdin is not None:
                input_writer = threading.Thread(target=write_input, daemon=True)
                input_writer.start()
            elif proc.stdin is not None:
                os.set_blocking(proc.stdin.fileno(), False)

            while proc.poll() is None:
                now = time.monotonic()
                if reason := interruption(now):
                    stop_reason = stop_reason or reason
                    stopped_at = stopped_at or now
                    canceled = canceled or reason == "canceled"
                    timed_out = timed_out or reason != "canceled"
                    terminate_process_group(pgid, grace_seconds=1.5)
                    proc.poll()
                    break
                if not windows and proc.stdin is not None and not proc.stdin.closed:
                    if input_bytes:
                        try:
                            written = os.write(proc.stdin.fileno(), input_bytes[:65_536])
                        except BlockingIOError:
                            pass
                        except BrokenPipeError:
                            proc.stdin.close()
                        else:
                            input_bytes = input_bytes[written:]
                            continue
                    else:
                        proc.stdin.close()
                time.sleep(0.05)

            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                terminate_process_group(pgid, grace_seconds=0.5)
                proc.wait(timeout=5)

            # P1-05: Ensure the ENTIRE process group (including lingering grandchildren) has exited
            # before returning! Wait up to remaining deadline, then terminate any stragglers.
            while plat.is_process_group_alive(pgid):
                now = time.monotonic()
                if reason := interruption(now, draining=True):
                    stop_reason = stop_reason or reason
                    stopped_at = stopped_at or now
                    canceled = canceled or reason == "canceled"
                    timed_out = timed_out or reason != "canceled"
                    terminate_process_group(pgid)
                    break
                time.sleep(0.05)

            if plat.is_process_group_alive(pgid):
                if not terminate_process_group(pgid, grace_seconds=0.5):
                    raise RuntimeError("Could not verify agent process group stopped")
            canceled = canceled or should_cancel()
            completed_normally = True
        finally:
            if gate_write is not None:
                os.close(gate_write)
            if ack_read is not None:
                os.close(ack_read)
            if not completed_normally:
                terminate_process_group(pgid, grace_seconds=0.5)
            if windows:
                plat.close_process_group(pgid)
            if not completed_normally:
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
            if spool_done is not None:
                spool_done.set()
            for reader in (t_out, t_err):
                if reader.ident is not None:
                    reader.join(timeout=15)
            readers_stopped = not any(r.is_alive() for r in (t_out, t_err))
            if out_tail_stream is not None:
                out_tail_stream.close()
            if err_tail_stream is not None:
                err_tail_stream.close()
            if input_writer is not None:
                input_writer.join(timeout=2)
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            if proc.stderr is not None:
                try:
                    proc.stderr.close()
                except OSError:
                    pass
            if proc.stdin is not None and not proc.stdin.closed:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            spool_incomplete = active_spool is not None
            if active_spool is not None:
                try:
                    receipt, error = _read_private_bounded(active_spool.spool_dir / "exit.json", MAX_RECEIPT_BYTES)
                    if error is None and receipt is not None:
                        rec_data = json.loads(receipt.decode("utf-8"))
                        if (
                            isinstance(rec_data, dict)
                            and all(
                                rec_data.get(flag) is False
                                for flag in ("oversized", "stdout_oversized", "stderr_oversized", "write_failed")
                            )
                            and all(
                                isinstance(digest, str)
                                and len(digest) == 64
                                and all(c in "0123456789abcdef" for c in digest)
                                for digest in (rec_data.get("stdout_sha256"), rec_data.get("stderr_sha256"))
                            )
                        ):
                            spool_incomplete = False
                except (OSError, ValueError, RecursionError):
                    pass
            if active_spool is not None and completed_normally and not effective_preserve_spool and readers_stopped:
                from oksoko.attempt_spool import cleanup_attempt_spool

                cleanup_attempt_spool(active_spool.spool_dir)

        stdout = b"".join(out_chunks).decode("utf-8", errors="replace") if retain_raw_output else ""
        stderr = b"".join(err_chunks).decode("utf-8", errors="replace") if retain_raw_output else ""
        if startup_stderr_banner is not None:
            stderr = "".join(
                line for line in stderr.splitlines(keepends=True)
                if line.strip().removesuffix("...") != startup_stderr_banner
            )
        duration = round(time.monotonic() - started, 3)
        last_output = max(out_stats.get("last_output", started), err_stats.get("last_output", started))
        diagnostics = ProcessDiagnostics(
            hard_limit, idle_timeout_seconds, duration, round(last_output - started, 3) if last_output > started else None,
            round(last_progress[0] - started, 3) if last_progress else None, last_progress[1] if last_progress else None,
            int(out_stats["bytes"]), int(err_stats["bytes"]), proc.returncode,
            "canceled" if canceled else stop_reason or ("exited" if proc.returncode == 0 else "nonzero_exit"),
        )

        validation = None
        stdout_json = None
        observer_invalid_reason: str | None = None
        output_incomplete = spool_incomplete or any(
            reader.is_alive() or stats.get("read_failed") or not stats.get("complete")
            for reader, stats in ((t_out, out_stats), (t_err, err_stats))
        )
        if stdout_observer is not None:
            validation = (False, None)
            if output_incomplete:
                observer_invalid_reason = "output_incomplete"
            elif out_stats.get("observer_failed"):
                observer_invalid_reason = "observer_failed"
            else:
                try:
                    validation = stdout_observer.result()
                    if not validation[0]:
                        reason = getattr(stdout_observer, "invalid_reason", None)
                        if isinstance(reason, str) and reason:
                            observer_invalid_reason = reason[:48]
                    output_summary = getattr(stdout_observer, "output_summary", None)
                    if output_summary is not None:
                        stdout_json = output_summary(capture_limit)
                    if validation[0] and report is not None and destination is not None:
                        if fields := report.result(stdout_json):
                            destination.clear()
                            destination.update(fields)
                except Exception:
                    validation = (False, None)
                    observer_invalid_reason = "observer_failed"

        saved_log_path: str | None = None
        if log_name:
            self.logs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            safe_log = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in log_name)
            path = self.logs_dir / f"{safe_log}.log"
            observer_line = f"observer_invalid_reason={observer_invalid_reason}\n" if observer_invalid_reason else ""
            private_line = (
                "output_omitted=private_agent_output next_step='oksoko task-status TASK_ID --receipt' shows the outcome\n"
                if on_start is not None else ""
            )
            redacted = (
                f"=== COMMAND ===\n{safe_argv[0]} (args redacted/count={len(safe_argv) - 1})\n"
                f"=== EXIT ===\nreturncode={proc.returncode} timed_out={timed_out} canceled={canceled} duration={duration}s\n"
                f"=== DIAGNOSTICS ===\nstdout_bytes={out_stats['bytes']} stdout_truncated={out_stats['truncated']} "
                f"stderr_bytes={err_stats['bytes']} stderr_truncated={err_stats['truncated']}\n"
                f"{observer_line}"
                f"{diagnostics.message()}\n{private_line}"
                f"=== STDOUT ===\n{redact_secrets(stdout) if on_start is None else '[omitted]'}\n"
                f"=== STDERR ===\n{redact_secrets(stderr) if on_start is None else '[omitted]'}\n"
            )
            with open_private_text(path, private_parent=True) as fh:
                fh.write(redacted)
            saved_log_path = str(path)

        # With exit code 0 this is evidence only for an explicit failure on stdout.
        diagnostic = None if timed_out or canceled or output_incomplete else stderr_classifier.result()

        passed_model, passed_effort = _client_options(argv, stdout_observer)
        result = ProcessResult(
            returncode=proc.returncode if proc.returncode is not None else -1,
            stdout=stdout,
            stderr=stderr,
            timed_out=timed_out,
            canceled=canceled,
            duration_seconds=duration,
            pid=proc.pid,
            pgid=pgid,
            log_path=saved_log_path,
            stdout_validation=validation,
            stdout_bytes=int(out_stats["bytes"]),
            stderr_bytes=int(err_stats["bytes"]),
            stdout_truncated=bool(out_stats["truncated"]),
            stderr_truncated=bool(err_stats["truncated"]),
            stdout_json=stdout_json,
            output_incomplete=output_incomplete,
            stderr_error_kind=diagnostic.kind if diagnostic else None,
            stderr_retry_after_seconds=diagnostic.retry_after_seconds if diagnostic else None,
            stderr_refresh_failed=bool(diagnostic and diagnostic.refresh_failed),
            diagnostics=diagnostics,
            passed_model=passed_model,
            passed_effort=passed_effort,
        )
        if (evidence := _process_evidence.get()) is not None:
            evidence[:] = [result]
        return result
