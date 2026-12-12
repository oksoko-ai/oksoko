"""Deterministic scriptable FakeAdapter for zero-cost testing and demos."""

from __future__ import annotations

import sys
import threading
from collections import deque
from dataclasses import dataclass
from typing import Callable

from oksoko.adapters.base import (
    AdapterCapabilities,
    AdapterDiscovery,
    BaseAdapter,
    ModelOption,
    RunRequest,
    RunResult,
    classify_cli_error,
    extract_retry_after_seconds,
)
from oksoko.billing import BillingEvidence
from oksoko.models import Availability, CapabilitySupport, ErrorKind, QuotaSnapshot, utc_now_iso
from oksoko.security import sanitize_persisted_text
from oksoko.runner import ProcessResult


@dataclass
class FakeScriptStep:
    returncode: int = 0
    stdout: str | None = None
    stderr: str = ""
    sleep_seconds: float = 0.0
    write_file: tuple[str, str] | None = None  # (relative_path, content)
    session_id: str | None = None


class FakeAdapter(BaseAdapter):
    """Spawns real Python subprocesses so process-group, timeout, and SIGKILL tests are authentic."""

    def __init__(
        self,
        name: str,
        *,
        script: list[FakeScriptStep] | None = None,
        quota_snapshot: QuotaSnapshot | None = None,
        installed: bool = True,
        authenticated: bool = True,
        capabilities_override: AdapterCapabilities | None = None,
        billing: BillingEvidence | None = None,
        dynamic_handler: Callable[[RunRequest, int], FakeScriptStep] | None = None,
    ) -> None:
        self.name = name
        self.binary_name = f"fake-{name}"
        self._queue: deque[FakeScriptStep] = deque(script or [])
        self._quota_snapshot = quota_snapshot
        self._installed = installed
        self._authenticated = authenticated
        self._billing = billing or BillingEvidence("subscription", "Offline fixture", "fixture")
        self._caps = capabilities_override or AdapterCapabilities(
            headless_exec=CapabilitySupport.SUPPORTED,
            interactive_exec=CapabilitySupport.UNSUPPORTED,
            streaming=CapabilitySupport.SUPPORTED,
            structured_json=CapabilitySupport.SUPPORTED,
            session_resume=CapabilitySupport.SUPPORTED,
            readonly_sandbox=CapabilitySupport.SUPPORTED,
            workspace_isolation=CapabilitySupport.SUPPORTED,
            mcp_client=CapabilitySupport.UNSUPPORTED,
            acp_support=CapabilitySupport.UNSUPPORTED,
            lifecycle_hooks=CapabilitySupport.UNSUPPORTED,
            quota_telemetry=CapabilitySupport.SUPPORTED if quota_snapshot else CapabilitySupport.UNSUPPORTED,
            reset_time_reporting=CapabilitySupport.SUPPORTED if quota_snapshot else CapabilitySupport.UNSUPPORTED,
            file_editing=CapabilitySupport.SUPPORTED,
            tool_execution=CapabilitySupport.SUPPORTED,
            director_capable=CapabilitySupport.SUPPORTED,
            worker_capable=CapabilitySupport.SUPPORTED,
        )
        self._dynamic_handler = dynamic_handler
        self.calls: list[RunRequest] = []
        self._script_lock = threading.Lock()
        self._execution = threading.local()

    def set_quota_snapshot(self, snapshot: QuotaSnapshot) -> None:
        self._quota_snapshot = snapshot

    def enqueue(self, step: FakeScriptStep) -> None:
        self._queue.append(step)

    def capabilities(self) -> AdapterCapabilities:
        return self._caps

    def discover(self) -> AdapterDiscovery:
        return AdapterDiscovery(
            provider=self.name,
            installed=self._installed,
            binary_path=sys.executable if self._installed else None,
            version="fake-0.1.0" if self._installed else None,
            authenticated=self._authenticated if self._installed else False,
            auth_method="fake-session" if self._authenticated else None,
            capabilities=self._caps,
            notes="Deterministic fake adapter for testing",
            billing=self._billing,
        )

    def probe_quota(self) -> QuotaSnapshot:
        if self._quota_snapshot is not None:
            return self._quota_snapshot
        if not self._installed:
            return QuotaSnapshot(
                provider=self.name,
                availability=Availability.OFFLINE,
                observed_at=utc_now_iso(),
                source="fake",
                confidence="high",
            )
        if not self._authenticated:
            return QuotaSnapshot(
                provider=self.name,
                availability=Availability.AUTH_REQUIRED,
                observed_at=utc_now_iso(),
                source="fake",
                confidence="high",
            )
        return QuotaSnapshot(
            provider=self.name,
            availability=Availability.UNKNOWN,
            observed_at=utc_now_iso(),
            source="fake",
            confidence="unknown",
        )

    def model_catalog(self) -> tuple[ModelOption, ...]:
        return tuple(
            ModelOption(model, ("low", "medium", "high"))
            for model in dict.fromkeys((self.default_model, "fake-model", "fixture-model", "custom-model-v1", "X", "gpt-5.4"))
        )

    def build_command(self, request: RunRequest) -> list[str]:
        if request.effort is not None:
            self.validate_model_selection(request.model, request.effort)
        with self._script_lock:
            self.calls.append(request)
            call_number = len(self.calls)
            queued_step = self._queue.popleft() if self._queue and self._dynamic_handler is None else None
        if self._dynamic_handler is not None:
            step = self._dynamic_handler(request, call_number)
        elif queued_step is not None:
            step = queued_step
        else:
            step = FakeScriptStep(returncode=0, stdout=f"[{self.name}] completed: {request.prompt[:120]}")
        self._execution.step = step

        # Run a real child Python process to verify process-group, timeout, and cancellation behavior.
        code_lines = [
            "import pathlib, sys, time",
            f"sleep_s = {step.sleep_seconds!r}",
            "if sleep_s > 0: time.sleep(sleep_s)",
        ]
        if step.write_file is not None:
            rel_path, content = step.write_file
            code_lines.append(f"p = pathlib.Path({rel_path!r})")
            code_lines.append("p.parent.mkdir(parents=True, exist_ok=True)")
            code_lines.append(f"p.write_text({content!r}, encoding='utf-8')")
        stdout = step.stdout if step.stdout is not None else ("OK" if step.returncode == 0 else "")
        code_lines.append(f"sys.stdout.write({stdout!r})")
        code_lines.append(f"sys.stderr.write({step.stderr!r})")
        code_lines.append(f"sys.exit({step.returncode!r})")
        return [sys.executable, "-c", "\n".join(code_lines)]

    def parse_output(self, proc: ProcessResult) -> RunResult:
        err_kind = classify_cli_error(
            proc.returncode, proc.stdout, proc.stderr, proc.timed_out, proc.canceled
        )
        ok = proc.returncode == 0 and err_kind == ErrorKind.NONE
        retry_after = (
            extract_retry_after_seconds(f"{proc.stderr}\n{proc.stdout}")
            if err_kind == ErrorKind.QUOTA_EXHAUSTED
            else None
        )
        err_msg = None if ok else sanitize_persisted_text(
            proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        )
        step = getattr(self._execution, "step", None)
        return RunResult(
            provider=self.name,
            ok=ok,
            output_text=proc.stdout.strip(),
            error_kind=err_kind,
            error_message=err_msg,
            returncode=proc.returncode,
            provider_session_id=step.session_id if step else f"fake-ses-{self.name}",
            retry_after_seconds=retry_after,
            duration_seconds=proc.duration_seconds,
            pid=proc.pid,
            log_path=proc.log_path,
        )
