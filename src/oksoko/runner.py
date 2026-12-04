"""Safe subprocess runner with whole process-group drain, bounded capture, and graceful cancel."""

from __future__ import annotations

import os
import selectors
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from oksoko.platform import _START_GATE, get_platform
from oksoko.security import SecurityError, redact_secrets, validate_argv_text

DEFAULT_MAX_OUTPUT_BYTES = 262_144
MAX_RECORD_BYTES = 1_048_576
OUTPUT_TRUNCATION_MARKER = "\n...[output truncated by Oksoko]\n"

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


def build_sanitized_env(
    *,
    env_overrides: dict[str, str] | None = None,
    strip_env_keys: tuple[str, ...] = (),
    allow_env_keys: tuple[str, ...] = (),
) -> dict[str, str]:
    """Build a minimal sanitized environment excluding unrelated secrets and paid API keys."""
    env: dict[str, str] = {}
    allowed = set(SAFE_BASE_ENV_KEYS) | set(allow_env_keys)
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
    return env


# Keep the registered group leader alive until the CLI and its descendants exit.
@dataclass(frozen=True)
class JsonTerminalOutput:
    text: str
    session_id: str | None
    metadata: dict[str, Any]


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


def _read_bounded(
    stream,
    limit_bytes: int,
    sink: list[bytes],
    stream_name: str = "stdout",
    on_output_chunk: Callable[[str, str], None] | None = None,
    observe: Callable[[bytes | None], None] | None = None,
    stats: dict[str, int | bool] | None = None,
    *,
    line_oriented: bool = True,
) -> None:
    """Read stream up to limit_bytes while draining remainder to prevent deadlock."""
    captured = 0
    total_bytes = 0
    truncated = False
    skipping_record = False
    observe_records = observe is not None and line_oriented
    while True:
        chunk = stream.readline(MAX_RECORD_BYTES + 1) if observe_records else stream.read(8192)
        if not chunk:
            break
        total_bytes += len(chunk)
        if observe is not None:
            try:
                if not observe_records:
                    observe(chunk)
                elif not skipping_record:
                    observe(chunk if len(chunk) <= MAX_RECORD_BYTES else None)
            except Exception:
                if stats is not None:
                    stats["observer_failed"] = True
                observe = None
                observe_records = False
            skipping_record = observe_records and len(chunk) > MAX_RECORD_BYTES and not chunk.endswith(b"\n")
        if captured < limit_bytes:
            remaining = limit_bytes - captured
            sink.append(chunk[:remaining])
            captured += min(len(chunk), remaining)
            if len(chunk) > remaining:
                truncated = True
        else:
            truncated = True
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


class ProcessRunner:
    """Executes CLI commands safely without a shell and verifies whole process-group shutdown."""

    def __init__(
        self, logs_dir: Path, max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES, *, create: bool = True
    ) -> None:
        self.logs_dir = logs_dir
        if create:
            self.logs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.max_output_bytes = max_output_bytes

    def run(
        self,
        argv: list[str],
        *,
        cwd: Path,
        timeout_seconds: int = 600,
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
    ) -> ProcessResult:
        if not argv:
            raise ValueError("argv must not be empty")
        input_bytes = memoryview(stdin_text.encode("utf-8")) if stdin_text is not None else None
        capture_limit = self.max_output_bytes if capture_limit_bytes is None else min(
            self.max_output_bytes, capture_limit_bytes,
        )
        safe_argv = [validate_argv_text(str(a), "argv") for a in argv]
        env = prepared_env if prepared_env is not None else build_sanitized_env(
            env_overrides=env_overrides,
            strip_env_keys=strip_env_keys,
            allow_env_keys=allow_env_keys,
        )
        plat = get_platform()

        started = time.monotonic()

        def should_cancel() -> bool:
            return bool((cancel_event and cancel_event.is_set())
                        or (is_canceled_fn and is_canceled_fn()))

        if should_cancel():
            return ProcessResult(125, "", "", False, True, 0, 0)
        gate_read = gate_write = ack_read = ack_write = None
        command = safe_argv
        if launch_check is not None:
            launch_check()
        if on_start is not None:
            gate_read, gate_write = os.pipe()
            try:
                ack_read, ack_write = os.pipe()
            except BaseException:
                os.close(gate_read)
                os.close(gate_write)
                raise
            command = [sys.executable, "-I", "-c", _START_GATE, str(gate_read), str(ack_write), *safe_argv]
        try:
            proc = subprocess.Popen(
                command,
                cwd=str(cwd),
                stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                shell=False,
                start_new_session=True,
                pass_fds=(gate_read, ack_write) if gate_read is not None else (),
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
        out_stats: dict[str, int | bool] = {"bytes": 0, "truncated": False}
        err_stats: dict[str, int | bool] = {"bytes": 0, "truncated": False}

        def read_output(stream, limit, sink, name, callback, observe, stats, **kwargs):
            try:
                _read_bounded(stream, limit, sink, name, callback, observe, stats, **kwargs)
            except Exception:
                stats["read_failed"] = True
                stream.close()

        t_out = threading.Thread(
            target=read_output,
            args=(proc.stdout, capture_limit, out_chunks, "stdout", on_output_chunk,
                  stdout_observer.feed if stdout_observer else None, out_stats),
            kwargs={"line_oriented": getattr(stdout_observer, "line_oriented", True)},
            daemon=True,
        )
        t_err = threading.Thread(
            target=read_output,
            args=(proc.stderr, capture_limit, err_chunks, "stderr", on_output_chunk,
                  None, err_stats),
            daemon=True,
        )
        timed_out = False
        canceled = False
        completed_normally = False
        deadline = started + max(1, timeout_seconds)

        try:
            t_out.start()
            t_err.start()
            if on_start is not None:
                authorize_launch = on_start(proc.pid)
                canceled = should_cancel()
                if not canceled:
                    try:
                        if launch_check is not None:
                            launch_check()

                        def launch() -> None:
                            if launch_check is not None:
                                launch_check()
                            remaining = min(5.0, deadline - time.monotonic())
                            if remaining <= 0:
                                raise TimeoutError("Startup deadline expired before gate release")
                            os.write(gate_write, b"1")
                            with selectors.DefaultSelector() as selector:
                                selector.register(ack_read, selectors.EVENT_READ)
                                if not selector.select(remaining):
                                    raise TimeoutError("Timed out confirming agent startup")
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
                    except BrokenPipeError:
                        if not should_cancel():
                            raise
                        canceled = True
                os.close(gate_write)
                gate_write = None

            if proc.stdin is not None:
                os.set_blocking(proc.stdin.fileno(), False)

            while proc.poll() is None:
                if should_cancel():
                    canceled = True
                    terminate_process_group(pgid, grace_seconds=1.5)
                    proc.poll()
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    terminate_process_group(pgid, grace_seconds=1.5)
                    proc.poll()
                    break
                if proc.stdin is not None and not proc.stdin.closed:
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
                if should_cancel():
                    canceled = True
                    terminate_process_group(pgid)
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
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
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
            for reader in (t_out, t_err):
                if reader.ident is not None:
                    reader.join(timeout=2)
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

        stdout = b"".join(out_chunks).decode("utf-8", errors="replace")
        stderr = b"".join(err_chunks).decode("utf-8", errors="replace")
        duration = round(time.monotonic() - started, 3)

        saved_log_path: str | None = None
        if log_name:
            self.logs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            safe_log = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in log_name)
            path = self.logs_dir / f"{safe_log}.log"
            redacted = (
                f"=== COMMAND ===\n{safe_argv[0]} (args redacted/count={len(safe_argv) - 1})\n"
                f"=== EXIT ===\nreturncode={proc.returncode} timed_out={timed_out} canceled={canceled} duration={duration}s\n"
                f"=== DIAGNOSTICS ===\nstdout_bytes={out_stats['bytes']} stdout_truncated={out_stats['truncated']} "
                f"stderr_bytes={err_stats['bytes']} stderr_truncated={err_stats['truncated']}\n"
                f"=== STDOUT ===\n{redact_secrets(stdout) if on_start is None else '[omitted]'}\n"
                f"=== STDERR ===\n{redact_secrets(stderr) if on_start is None else '[omitted]'}\n"
            )
            dir_fd = os.open(self.logs_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fchmod(dir_fd, 0o700)
                flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
                fd = os.open(path.name, flags, 0o600, dir_fd=dir_fd)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise SecurityError("Process log must be a regular file with a single link")
                    os.fchmod(fd, 0o600)
                    os.ftruncate(fd, 0)
                    fh.write(redacted)
            finally:
                os.close(dir_fd)
            saved_log_path = str(path)

        validation = None
        stdout_json = None
        output_incomplete = any(
            reader.is_alive() or stats.get("read_failed") or not stats.get("complete")
            for reader, stats in ((t_out, out_stats), (t_err, err_stats))
        )
        if stdout_observer is not None:
            validation = (False, None)
            if not output_incomplete and not out_stats.get("observer_failed"):
                try:
                    validation = stdout_observer.result()
                    output_summary = getattr(stdout_observer, "output_summary", None)
                    if output_summary is not None:
                        stdout_json = output_summary(capture_limit)
                except Exception:
                    validation = (False, None)

        return ProcessResult(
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
        )
