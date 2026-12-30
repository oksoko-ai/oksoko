"""Automated acceptance-criteria verification with bounded, shell-free check commands.

``run_acceptance_criteria`` executes an explicit list of argv commands inside a workspace and
returns an :class:`AcceptanceReport` whose :meth:`~AcceptanceReport.digest` can be attached to
a deliverable. Safety properties:

- Commands are argv lists run with ``shell=False``; a string command is rejected, as is an
  executable name containing whitespace or shell metacharacters, and a shell interpreter
  invoked with a command-string flag.
- The working directory, a relative executable, and path-like arguments are confined to the
  workspace (symlink escapes included). Absolute executables are allowed (e.g. the running
  interpreter); absolute path arguments must stay inside the workspace.
- Each criterion has a timeout capped by ``max_timeout_s``; the process group is killed on expiry.
- Captured output is bounded by ``max_output_bytes`` per stream without buffering the excess,
  then secret-redacted with :func:`oksoko.security.redact_secrets`.
- The child environment is a minimal allowlist, not the parent's environment.
- If any criterion is invalid, nothing is executed and the report fails (fail closed).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from importlib.machinery import all_suffixes
from pathlib import Path
from typing import Any

from oksoko.models import utc_now_iso
from oksoko.platform import get_platform
from oksoko.security import SecurityError, redact_secrets, validate_path_within

REPORT_SCHEMA = "oksoko.acceptance_report/1"

DEFAULT_TIMEOUT_S = 30.0
MAX_TIMEOUT_S = 120.0
MAX_CRITERIA = 32
MAX_OUTPUT_BYTES = 64 * 1024
MAX_ARGV_LEN = 64
MAX_ARG_CHARS = 4096

PASSED = "passed"
FAILED = "failed"
TIMEOUT = "timeout"
ERROR = "error"
REJECTED = "rejected"
SKIPPED = "skipped"

_SHELL_META = re.compile(r"[\s;&|<>`$(){}*?!\\\"'~#]")
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "csh", "tcsh", "fish", "cmd", "cmd.exe",
                     "powershell", "powershell.exe", "pwsh", "pwsh.exe"})
_ENV_ALLOW = ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP")


class AcceptanceError(ValueError):
    """Raised for structurally invalid input (not a list, too many criteria)."""


@dataclass(frozen=True)
class AcceptanceCriterion:
    criterion_id: str
    argv: tuple[str, ...]
    cwd: str = "."
    timeout_s: float | None = None
    expect_exit: int = 0
    stdout_contains: str | None = None


@dataclass(frozen=True)
class CriterionResult:
    criterion_id: str
    status: str
    argv: tuple[str, ...]
    exit_code: int | None
    stdout: str
    stderr: str
    stdout_truncated: bool
    stderr_truncated: bool
    duration_ms: int
    detail: str = ""
    external_runner: bool | None = None

    @property
    def passed(self) -> bool:
        return self.status == PASSED

    def deterministic(self) -> dict[str, Any]:
        """Fields that depend only on the command's behavior, not wall-clock time."""
        return {
            "criterion_id": self.criterion_id, "status": self.status, "argv": list(self.argv),
            "exit_code": self.exit_code, "detail": self.detail,
            **({"external_runner": self.external_runner} if self.external_runner is not None else {}),
            "stdout_sha256": _sha256_text(self.stdout), "stderr_sha256": _sha256_text(self.stderr),
            "stdout_truncated": self.stdout_truncated, "stderr_truncated": self.stderr_truncated,
        }

    def to_dict(self) -> dict[str, Any]:
        data = self.deterministic()
        data.update(stdout=self.stdout, stderr=self.stderr, duration_ms=self.duration_ms)
        return data


@dataclass(frozen=True)
class AcceptanceReport:
    passed: bool
    results: tuple[CriterionResult, ...]
    created_at: str
    workspace_name: str
    bound_to: str | None = None  # e.g. a deliverable/manifest sha256
    schema: str = REPORT_SCHEMA
    task_id: str | None = None
    attempt_id: str | None = None

    def content(self) -> dict[str, Any]:
        """Deterministic content covered by the digest (no timestamps or durations)."""
        return {
            "schema": self.schema, "passed": self.passed, "bound_to": self.bound_to,
            **self._identity(),
            "results": [r.deterministic() for r in self.results],
        }

    def _identity(self) -> dict[str, str | None]:
        # Preserve the digest of standalone reports created before task binding.
        if self.task_id is None and self.attempt_id is None:
            return {}
        return {"task_id": self.task_id, "attempt_id": self.attempt_id}

    def digest(self) -> str:
        raw = json.dumps(self.content(), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema, "passed": self.passed, "created_at": self.created_at,
            "workspace_name": self.workspace_name, "bound_to": self.bound_to,
            **self._identity(),
            "results": [r.to_dict() for r in self.results], "digest": self.digest(),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _coerce(raw: AcceptanceCriterion | Mapping[str, Any], index: int) -> tuple[AcceptanceCriterion | None, str]:
    """Return a criterion or a rejection reason. Never raises for per-criterion problems."""
    if isinstance(raw, AcceptanceCriterion):
        crit = raw
    elif isinstance(raw, Mapping):
        argv = raw.get("argv")
        if isinstance(argv, str):
            return None, "argv must be a list of strings, not a shell command string"
        if not isinstance(argv, (list, tuple)):
            return None, "argv must be a list of strings"
        crit = AcceptanceCriterion(
            criterion_id=raw.get("id", raw.get("criterion_id", f"criterion-{index + 1}")),
            argv=tuple(argv), cwd=raw.get("cwd", "."), timeout_s=raw.get("timeout_s"),
            expect_exit=raw.get("expect_exit", 0), stdout_contains=raw.get("stdout_contains"),
        )
    else:
        return None, "criterion must be a mapping or AcceptanceCriterion"
    if not isinstance(crit.criterion_id, str) or not crit.criterion_id.strip():
        return None, "criterion id must be a non-empty string"
    if isinstance(crit.argv, str) or not isinstance(crit.argv, (list, tuple)):
        return None, "argv must be a list of strings, not a shell command string"
    if not crit.argv or len(crit.argv) > MAX_ARGV_LEN:
        return None, "argv must contain between 1 and %d items" % MAX_ARGV_LEN
    for item in crit.argv:
        if not isinstance(item, str):
            return None, "argv items must be strings"
        if "\x00" in item or len(item) > MAX_ARG_CHARS:
            return None, "argv item contains NUL or is too long"
    if not crit.argv[0].strip():
        return None, "executable must not be empty"
    if isinstance(crit.expect_exit, bool) or not isinstance(crit.expect_exit, int):
        return None, "expect_exit must be an integer"
    if crit.stdout_contains is not None and not isinstance(crit.stdout_contains, str):
        return None, "stdout_contains must be a string"
    if not isinstance(crit.cwd, str) or "\x00" in crit.cwd:
        return None, "cwd must be a string"
    return crit, ""


def _check_command(crit: AcceptanceCriterion, root: Path, cwd: Path) -> str:
    """Return a rejection reason for unsafe argv content, or an empty string."""
    exe = crit.argv[0]
    if _SHELL_META.search(exe) and not os.path.isabs(exe):
        return "executable contains whitespace or shell metacharacters"
    if os.path.isabs(exe) and "\n" in exe:
        return "executable contains a newline"
    base = os.path.basename(exe).lower()
    if base in _SHELLS:
        return "shell interpreters are not allowed as check executables"
    if os.sep in exe or (os.altsep and os.altsep in exe):
        if not os.path.isabs(exe):
            try:
                validate_path_within(root, cwd / exe)
            except SecurityError:
                return "relative executable escapes the workspace"
    for arg in crit.argv[1:]:
        if any(ch.isspace() for ch in arg) or arg.startswith("-"):
            continue
        parts = re.split(r"[\\/]", arg)
        if os.path.isabs(arg) or ".." in parts:
            try:
                validate_path_within(root, arg if os.path.isabs(arg) else cwd / arg)
            except SecurityError:
                return "path argument escapes the workspace"
    return ""


def _child_env(extra: Mapping[str, str] | None) -> dict[str, str]:
    env = {k: os.environ[k] for k in _ENV_ALLOW if k in os.environ}
    env.setdefault("PATH", os.defpath)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if extra:
        env.update({str(k): str(v) for k, v in extra.items()})
    return env


class _BoundedReader(threading.Thread):
    """Drain a pipe, retaining at most ``limit`` bytes and discarding the rest."""

    def __init__(self, stream: Any, limit: int) -> None:
        super().__init__(daemon=True)
        self._stream, self._limit = stream, limit
        self.data = bytearray()
        self.truncated = False

    def run(self) -> None:
        try:
            while True:
                chunk = self._stream.read(8192)
                if not chunk:
                    return
                room = self._limit - len(self.data)
                if room > 0:
                    self.data.extend(chunk[:room])
                if len(chunk) > max(room, 0):
                    self.truncated = True
        except (OSError, ValueError):
            return
        finally:
            try:
                self._stream.close()
            except OSError:
                pass


def _kill(proc: subprocess.Popen[bytes]) -> None:
    try:
        get_platform().terminate_process_group(proc.pid)
    except OSError:
        pass
    try:
        proc.kill()
    except OSError:
        pass


def _finish_text(reader: _BoundedReader, limit: int) -> tuple[str, bool]:
    text = bytes(reader.data).decode("utf-8", errors="replace")
    text = redact_secrets(text)
    raw = text.encode("utf-8")
    truncated = reader.truncated
    if len(raw) > limit:
        text, truncated = raw[:limit].decode("utf-8", errors="ignore"), True
    return text, truncated


def _external_runner(argv: Sequence[str], cwd: Path, root: Path, env: Mapping[str, str]) -> bool:
    """Check runner origin before launch, without changing command selection or permissions."""
    try:
        executable = Path(argv[0])
        if not executable.is_absolute():
            if os.path.dirname(argv[0]) or os.name != "posix":
                return False
            # Popen searches relative PATH entries from the child's working directory.
            search = os.pathsep.join(str(cwd / entry) for entry in os.get_exec_path(env))
            found = shutil.which(argv[0], path=search)
            if not found:
                return False
            executable = Path(found)
        if executable.is_relative_to(root) or executable.resolve(strict=True).is_relative_to(root):
            return False
        # An external Python can still load the runner itself from the checkout.
        if executable.name.lower().startswith("python") and "-m" in argv:
            index = argv.index("-m")
            if "-I" not in argv[:index] and index + 1 < len(argv):
                module = argv[index + 1]
                if not module.isidentifier():
                    return False
                roots = [cwd]
                if "-E" not in argv[:index] and env.get("PYTHONPATH"):
                    roots.extend(cwd / entry for entry in env["PYTHONPATH"].split(os.pathsep))
                for directory in roots:
                    if directory.is_file() or any(
                        (directory / (module + suffix)).exists()
                        or (directory / module / ("__init__" + suffix)).exists()
                        for suffix in all_suffixes()
                    ):
                        return False
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def _run_one(
    crit: AcceptanceCriterion, cwd: Path, timeout_s: float, max_output_bytes: int, env: dict[str, str],
    *, deadline: float | None = None, canceled: Callable[[], bool] | None = None, workspace: Path | None = None,
) -> CriterionResult:
    safe_argv = tuple(redact_secrets(a) for a in crit.argv)
    started = time.monotonic()
    external_runner = None

    def result(status: str, code: int | None = None, out: str = "", err: str = "",
               ot: bool = False, et: bool = False, detail: str = "") -> CriterionResult:
        return CriterionResult(
            crit.criterion_id, status, safe_argv, code, out, err, ot, et,
            int((time.monotonic() - started) * 1000), detail, external_runner,
        )

    if canceled is not None and canceled():
        return result(SKIPPED, detail="acceptance canceled")
    if deadline is not None and started >= deadline:
        return result(TIMEOUT, detail="acceptance deadline reached")

    if workspace is not None:
        external_runner = _external_runner(crit.argv, cwd, workspace, env)
    try:
        proc = subprocess.Popen(  # noqa: S603 - argv list, shell=False by construction
            list(crit.argv), cwd=str(cwd), env=env, shell=False, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=(os.name == "posix"),
        )
    except (OSError, ValueError) as exc:
        return result(ERROR, detail=redact_secrets(f"could not start: {type(exc).__name__}"))

    readers = (_BoundedReader(proc.stdout, max_output_bytes), _BoundedReader(proc.stderr, max_output_bytes))
    for reader in readers:
        reader.start()
    stop = None
    command_deadline = started + timeout_s
    if deadline is not None:
        command_deadline = min(command_deadline, deadline)
    try:
        while True:
            if canceled is not None and canceled():
                stop = SKIPPED
                break
            remaining = command_deadline - time.monotonic()
            if remaining <= 0:
                stop = TIMEOUT
                break
            try:
                proc.wait(timeout=min(remaining, 0.05) if canceled is not None else remaining)
                break
            except subprocess.TimeoutExpired:
                continue
    finally:
        if proc.returncode is None:
            _kill(proc)
            proc.wait()
    # Grandchildren holding the pipe open must not hang us; give readers a bounded window.
    for reader in readers:
        reader.join(timeout=2.0 if deadline is None else max(0.0, min(2.0, deadline - time.monotonic())))
    if any(r.is_alive() for r in readers):
        _kill(proc)
    out, out_trunc = _finish_text(readers[0], max_output_bytes)
    err, err_trunc = _finish_text(readers[1], max_output_bytes)
    if stop == SKIPPED:
        return result(SKIPPED, detail="acceptance canceled")
    if stop == TIMEOUT:
        return result(TIMEOUT, None, out, err, out_trunc, err_trunc, f"timed out after {timeout_s:g}s")
    code = proc.returncode
    if code != crit.expect_exit:
        return result(FAILED, code, out, err, out_trunc, err_trunc, f"exit code {code}, expected {crit.expect_exit}")
    if crit.stdout_contains is not None and crit.stdout_contains not in out:
        return result(FAILED, code, out, err, out_trunc, err_trunc, "expected stdout text not found")
    return result(PASSED, code, out, err, out_trunc, err_trunc)


def run_acceptance_criteria(
    criteria: Sequence[AcceptanceCriterion | Mapping[str, Any]],
    workspace: Path | str,
    *,
    max_criteria: int = MAX_CRITERIA,
    default_timeout_s: float = DEFAULT_TIMEOUT_S,
    max_timeout_s: float = MAX_TIMEOUT_S,
    max_output_bytes: int = MAX_OUTPUT_BYTES,
    env: Mapping[str, str] | None = None,
    bound_to: str | None = None,
    task_id: str | None = None,
    attempt_id: str | None = None,
    deadline: float | None = None,
    canceled: Callable[[], bool] | None = None,
) -> AcceptanceReport:
    """Run explicit argv checks in ``workspace`` and return a digest-bindable report.

    Raises :class:`AcceptanceError` for structural problems (not a list, too many criteria,
    missing workspace, bad limits). Per-criterion problems yield ``rejected`` results and no
    command is executed. ``bound_to`` (for example a deliverable manifest SHA-256) is part of
    the report digest so the report cannot be reattached to a different deliverable.
    For a managed delivery, both task and attempt IDs also participate in the digest.
    An optional absolute monotonic deadline and cancellation callback bound a suite.
    """
    if isinstance(criteria, (str, bytes, Mapping)) or not isinstance(criteria, Sequence):
        raise AcceptanceError("criteria must be a list")
    if task_id is not None or attempt_id is not None:
        if (not all(isinstance(value, str) and value.strip() for value in (task_id, attempt_id))
                or not isinstance(bound_to, str) or not re.fullmatch(r"[0-9a-f]{64}", bound_to)):
            raise AcceptanceError("Task checks require a task, an attempt and a manifest digest")
    if not 1 <= max_criteria <= 1000 or len(criteria) > max_criteria:
        raise AcceptanceError(f"at most {max_criteria} criteria are allowed")
    if not (0 < default_timeout_s <= max_timeout_s) or max_output_bytes < 1:
        raise AcceptanceError("invalid timeout or output limits")
    try:
        root = Path(workspace).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise AcceptanceError("workspace does not exist") from exc
    if not root.is_dir():
        raise AcceptanceError("workspace is not a directory")

    prepared: list[tuple[AcceptanceCriterion | None, str, Path | None, float]] = []
    seen: set[str] = set()
    for index, raw in enumerate(criteria):
        crit, problem = _coerce(raw, index)
        cwd: Path | None = None
        timeout = default_timeout_s
        if crit is not None:
            if crit.criterion_id in seen:
                problem = "duplicate criterion id"
            seen.add(crit.criterion_id)
        if crit is not None and not problem:
            try:
                cwd = validate_path_within(root, crit.cwd)
                if not cwd.is_dir():
                    problem = "cwd is not a directory"
            except (SecurityError, OSError):
                problem = "cwd escapes the workspace"
        if crit is not None and not problem and crit.timeout_s is not None:
            t = crit.timeout_s
            if isinstance(t, bool) or not isinstance(t, (int, float)) or not (t > 0):
                problem = "timeout_s must be a positive number"
            elif t > max_timeout_s:
                problem = f"timeout_s exceeds the cap of {max_timeout_s:g}s"
            else:
                timeout = float(t)
        if crit is not None and not problem and cwd is not None:
            problem = _check_command(crit, root, cwd)
        prepared.append((crit, problem, cwd, timeout))

    created = utc_now_iso()
    name = root.name

    def report(results: tuple[CriterionResult, ...]) -> AcceptanceReport:
        return AcceptanceReport(bool(results) and all(r.passed for r in results), results, created, name,
                                bound_to, task_id=task_id, attempt_id=attempt_id)

    if not prepared:
        return report(())

    if any(problem for _, problem, _, _ in prepared):
        results: list[CriterionResult] = []
        for index, (crit, problem, _, _) in enumerate(prepared):
            cid = crit.criterion_id if crit is not None else f"criterion-{index + 1}"
            argv = tuple(redact_secrets(a) for a in crit.argv) if crit is not None else ()
            results.append(CriterionResult(
                str(cid)[:200], REJECTED if problem else SKIPPED, argv, None, "", "", False, False, 0,
                problem or "not executed because another criterion was rejected",
            ))
        return report(tuple(results))

    child_env = _child_env(env)
    run = [
        _run_one(crit, cwd, timeout, max_output_bytes, child_env,  # type: ignore[arg-type]
                 deadline=deadline, canceled=canceled, workspace=root if task_id is not None else None)
        for crit, _, cwd, timeout in prepared
    ]
    return report(tuple(run))


__all__ = [
    "AcceptanceCriterion", "AcceptanceError", "AcceptanceReport", "CriterionResult",
    "run_acceptance_criteria", "REPORT_SCHEMA",
]
