"""Host-side proxy for opt-in text-only process peers."""

from __future__ import annotations

import hashlib
import os
import stat
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO, Callable

from oksoko.adapters.base import (
    AdapterCapabilities,
    AdapterDiscovery,
    AdapterManifest,
    BaseAdapter,
    RunRequest,
    RunResult,
)
from oksoko.adapters.process_wire import MAX_FRAME_BYTES, decode_frame, encode_frame
from oksoko.billing import BillingEvidence
from oksoko.models import CapabilitySupport, ErrorKind, PermissionScope, QuotaModelType
from oksoko.platform import PlatformUnsupportedError, get_platform
from oksoko.runner import JsonTerminalOutput, ProcessResult, ProcessRunner

# Host-owned argv. Isolated Python, with no site initialization or imports from the project.
_PILOT_COMMAND = (
    sys.executable, "-I", "-S", "-B", str(Path(__file__).resolve().with_name("process_wire.py")),
)


class ProcessExecutableError(Exception):
    """The registered executable cannot be verified or launched safely."""


def executable_digest(path: Path, snapshot: BinaryIO | None = None) -> str:
    if path.anchor != "/" or len(path.parts) < 2 or ".." in path.parts:
        raise ProcessExecutableError("External adapter executable must have an absolute file path without '..'")

    # Open each component relative to its verified parent so symlinks cannot redirect a lookup.
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        parent = os.open("/", directory_flags)
        try:
            for component in path.parts[1:-1]:
                child = os.open(component, directory_flags, dir_fd=parent)
                os.close(parent)
                parent = child
            if not stat.S_ISREG(os.stat(path.name, dir_fd=parent, follow_symlinks=False).st_mode):
                raise ProcessExecutableError("External adapter executable must be a regular file")
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as executable:
                before = os.fstat(executable.fileno())
                if not stat.S_ISREG(before.st_mode):
                    raise ProcessExecutableError("External adapter executable must be a regular file")
                digest = hashlib.sha256()
                while chunk := executable.read(65_536):
                    digest.update(chunk)
                    if snapshot is not None:
                        snapshot.write(chunk)
                after = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                if (
                    not os.path.samestat(before, after)
                    or before.st_mtime_ns != after.st_mtime_ns
                    or before.st_ctime_ns != after.st_ctime_ns
                ):
                    raise ProcessExecutableError("External adapter executable changed while hashing")
                return digest.hexdigest()
        finally:
            os.close(parent)
    except (OSError, ValueError) as exc:
        raise ProcessExecutableError("Cannot read external adapter executable through a symlink-free path") from exc


@contextmanager
def _verified_executable(path: Path, sha256: str):
    """Keep the approved bytes immutable through the startup gate and exec."""
    if not hasattr(os, "memfd_create") or not Path("/proc/self/fd").is_dir():
        raise ProcessExecutableError("Registered process plugins require Linux executable snapshots")

    try:
        fd = os.memfd_create("oksoko-process-plugin", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        with os.fdopen(fd, "wb") as snapshot:
            if executable_digest(path, snapshot) != sha256:
                raise ProcessExecutableError("Registered process executable digest is not verified")
            snapshot.flush()
            os.fchmod(fd, 0o500)
            get_platform().seal_executable_fd(fd)
            yield fd
    except (OSError, PlatformUnsupportedError) as exc:
        raise ProcessExecutableError("Registered process executable is unavailable") from exc


class _ReplyObserver:
    line_oriented = False

    def __init__(self) -> None:
        self._frame = bytearray()
        self._overflow = False
        self._output: str | None = None

    def feed(self, chunk: bytes | None) -> None:
        if self._overflow:
            return
        if chunk is None or len(self._frame) + len(chunk) > MAX_FRAME_BYTES:
            self._overflow = True
            self._frame.clear()
        else:
            self._frame.extend(chunk)

    def result(self) -> tuple[bool, None]:
        if self._overflow:
            return False, None
        try:
            output = decode_frame(self._frame, "output")
        except ValueError:
            return False, None
        if any((ord(char) < 32 and char not in "\n\t") or 127 <= ord(char) <= 159 for char in output):
            return False, None
        self._output = output
        return True, None

    def output_summary(self, max_bytes: int) -> JsonTerminalOutput | None:
        if self._output is None:
            return None
        # Preserve the runner's display limit, while validating the complete wire frame.
        output = self._output.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
        return JsonTerminalOutput(output, None, {})


class OfflineProcessAdapter(BaseAdapter):
    """Run the bundled peer or one explicitly approved text-only executable."""

    name = "offline-process"
    quota_model = QuotaModelType.UNKNOWN

    def __init__(
        self, descriptor: dict[str, Any] | None = None, *, approved: Callable[[], bool] | None = None,
    ) -> None:
        self.registered_plugin = descriptor is not None
        self._approved = approved
        if descriptor is not None:
            self.name = descriptor["name"]
            self.contract_version = descriptor["contract_version"]
            self._executable = Path(descriptor["executable"])
            self._sha256 = descriptor["sha256"]
            self._permissions = tuple(descriptor["declared_permissions"])
            self.billing_class = "offline"

    def _verify_registration(self) -> None:
        if self._approved is None or not self._approved():
            raise ProcessExecutableError("Registered process executable approval is no longer current")
        if set(self._permissions) - {"subprocess"}:
            raise ProcessExecutableError("Registered process plugins only support text over stdin and stdout")
        if executable_digest(self._executable) != self._sha256 or not os.access(self._executable, os.X_OK):
            raise ProcessExecutableError("Registered process executable digest or execute permission is not verified")

    def manifest(self) -> AdapterManifest:
        if self.registered_plugin:
            return AdapterManifest(
                self.name, contract_version=self.contract_version, source="local_plugin",
                declared_permissions=self._permissions, requires_process_isolation=True,
            )
        return AdapterManifest(
            self.name, source="builtin", declared_permissions=("subprocess",), requires_process_isolation=True,
        )

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            headless_exec=CapabilitySupport.SUPPORTED,
            structured_json=CapabilitySupport.SUPPORTED,
            readonly_sandbox=CapabilitySupport.PARTIAL,
            director_capable=CapabilitySupport.SUPPORTED,
        )

    def discover(self) -> AdapterDiscovery:
        if self.registered_plugin:
            reason = "Operator-registered text process peer"
            try:
                self._verify_registration()
            except ProcessExecutableError as exc:
                reason = str(exc)
                available = False
            else:
                available = True
            return AdapterDiscovery(
                provider=self.name, installed=available, healthy=available,
                binary_path=str(self._executable), version=self.adapter_version, authenticated=None,
                auth_method=None, capabilities=self.capabilities(), notes=reason,
                billing=BillingEvidence("offline", "Operator-registered text process peer", "Oksoko host"),
            )
        installed = (Path(_PILOT_COMMAND[0]).is_absolute() and os.access(_PILOT_COMMAND[0], os.X_OK)
                     and Path(_PILOT_COMMAND[-1]).is_file())
        return AdapterDiscovery(
            provider=self.name, installed=installed, healthy=installed,
            binary_path=_PILOT_COMMAND[0], version=self.adapter_version, authenticated=None,
            auth_method=None, capabilities=self.capabilities(), notes="Bundled offline process pilot",
            billing=BillingEvidence("offline", "Shipped peer makes no provider calls", "Oksoko host"),
        )

    def build_command(self, request: RunRequest) -> list[str]:
        if self.registered_plugin:
            raise ProcessExecutableError("Registered process execution requires a verified executable snapshot")
        if request.effort is not None:
            self.validate_model_selection(request.model, request.effort)
        return list(_PILOT_COMMAND)

    def parse_output(self, proc: ProcessResult) -> RunResult:
        output, kind, message = "", ErrorKind.NONE, None
        if proc.canceled:
            kind, message = ErrorKind.CANCELED, "Process adapter canceled"
        elif proc.timed_out:
            kind, message = ErrorKind.TIMEOUT, "Process adapter timed out"
        elif proc.returncode != 0:
            kind, message = ErrorKind.PROCESS_ERROR, "Process adapter exited unsuccessfully"
        elif (proc.output_incomplete or proc.stderr_bytes or proc.stderr or proc.stdout_bytes > MAX_FRAME_BYTES
              or proc.stdout_validation != (True, None) or proc.stdout_json is None):
            kind, message = ErrorKind.PROCESS_ERROR, "Invalid process adapter reply"
        else:
            output = proc.stdout_json.text
        return RunResult(
            self.name, kind == ErrorKind.NONE, output, kind, message,
            returncode=proc.returncode, duration_seconds=proc.duration_seconds, pid=proc.pid, log_path=proc.log_path,
        )

    def execute(
        self, request: RunRequest, runner: ProcessRunner, *,
        on_start=None, cancel_event=None, is_canceled_fn=None, on_output_chunk=None,
    ) -> RunResult:
        if request.effort is not None:
            return RunResult(
                self.name, False, "", ErrorKind.PROCESS_ERROR, "Offline process adapter does not support effort",
                returncode=-1, raw_metadata={"admission_denied": True},
            )
        if (request.permission_scope not in (PermissionScope.CHAT_ONLY, PermissionScope.READ_ONLY)
                or request.resume_session_id is not None or request.allow_paid_api_fallback
                or request.input_image is not None):
            return RunResult(
                self.name, False, "", ErrorKind.PROCESS_ERROR, "Unsupported offline process adapter request",
                returncode=-1, raw_metadata={"admission_denied": True},
            )
        try:
            frame = encode_frame("prompt", request.prompt)
        except ValueError:
            return RunResult(
                self.name, False, "", ErrorKind.PROCESS_ERROR, "Invalid or oversized process adapter request",
                returncode=-1, raw_metadata={"admission_denied": True},
            )
        discovery = self.discover()
        reason = request.billing_check(discovery) if request.billing_check else None
        if reason or not discovery.healthy:
            return RunResult(
                self.name, False, "", ErrorKind.PROCESS_ERROR, reason or "Offline process peer is unavailable",
                returncode=-1, raw_metadata={"admission_denied": True},
            )

        run_options = dict(
            cwd=Path("/"), prepared_env={}, timeout_seconds=request.timeout_seconds, stdin_text=frame,
            stdout_observer=_ReplyObserver(), capture_limit_bytes=MAX_FRAME_BYTES, retain_raw_output=False,
            cancel_event=cancel_event, is_canceled_fn=is_canceled_fn, on_start=on_start, log_name=request.log_name,
            read_only=request.permission_scope != PermissionScope.WORKSPACE_WRITE,
        )
        if not self.registered_plugin:
            return self.parse_output(runner.run(self.build_command(request), **run_options))
        try:
            with _verified_executable(self._executable, self._sha256) as fd:
                return self.parse_output(runner.run(
                    [f"/proc/self/fd/{fd}"], pass_fds=(fd,), launch_check=self._verify_registration,
                    **run_options,
                ))
        except ProcessExecutableError as exc:
            # These reasons are Oksoko's own text. Core hides messages returned in a RunResult.
            raise PlatformUnsupportedError(str(exc)) from exc
