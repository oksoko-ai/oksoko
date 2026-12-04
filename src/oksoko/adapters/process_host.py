"""Host-side proxy for the shipped, opt-in offline process peer."""

from __future__ import annotations

import os
import sys
from pathlib import Path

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
from oksoko.runner import JsonTerminalOutput, ProcessResult, ProcessRunner

# Host-owned argv. Isolated Python, with no site initialization or imports from the project.
_PILOT_COMMAND = (
    sys.executable, "-I", "-S", "-B", str(Path(__file__).resolve().with_name("process_wire.py")),
)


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
    """Run the bundled text-only peer. No external executable registration is exposed."""

    name = "offline-process"
    quota_model = QuotaModelType.UNKNOWN

    def manifest(self) -> AdapterManifest:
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
        installed = (Path(_PILOT_COMMAND[0]).is_absolute() and os.access(_PILOT_COMMAND[0], os.X_OK)
                     and Path(_PILOT_COMMAND[-1]).is_file())
        return AdapterDiscovery(
            provider=self.name, installed=installed, healthy=installed,
            binary_path=_PILOT_COMMAND[0], version=self.adapter_version, authenticated=None,
            auth_method=None, capabilities=self.capabilities(), notes="Bundled offline process pilot",
            billing=BillingEvidence("offline", "Shipped peer makes no provider calls", "Oksoko host"),
        )

    def build_command(self, request: RunRequest) -> list[str]:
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
        if (request.permission_scope not in (PermissionScope.CHAT_ONLY, PermissionScope.READ_ONLY)
                or request.resume_session_id is not None or request.allow_paid_api_fallback):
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

        return self.parse_output(runner.run(
            self.build_command(request), cwd=Path("/"), prepared_env={},
            timeout_seconds=request.timeout_seconds, stdin_text=frame, stdout_observer=_ReplyObserver(),
            capture_limit_bytes=MAX_FRAME_BYTES, cancel_event=cancel_event, is_canceled_fn=is_canceled_fn,
            on_start=on_start, log_name=request.log_name,
        ))
