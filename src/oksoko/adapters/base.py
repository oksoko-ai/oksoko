"""Provider-independent adapter contract and shared error classification."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from oksoko.free_tier import strip_free_tier_credentials
from oksoko.adapters.context import NativeContext, ProviderContextError
from oksoko.billing import BillingEvidence
from oksoko.models import (
    AgentProfile,
    Availability,
    CapabilitySupport,
    ErrorKind,
    PermissionScope,
    QuotaModelType,
    QuotaSnapshot,
    utc_now_iso,
)
from oksoko.platform import find_executable_on_path, get_platform
from oksoko.security import sanitize_persisted_text, validate_option_operand
from oksoko.runner import (
    DEFAULT_MAX_OUTPUT_BYTES,
    OUTPUT_TRUNCATION_MARKER,
    JsonTerminalOutput,
    ProcessResult,
    ProcessRunner,
    build_sanitized_env,
)

ADAPTER_CONTRACT_VERSION = "1.0"
ADAPTER_CONTRACT_MAJOR = 1

_PRELAUNCH_DENIALS = frozenset({
    ("isolation", "isolation_required"),
    ("provider_context", "provider_context_invalid"),
    ("metadata_discovery", "provider_context_changed"),
    ("metadata_discovery", "metadata_probe_failed"),
    ("version_probe", "metadata_probe_failed"),
    ("usage_probe", "metadata_probe_failed"),
    ("credits_probe", "metadata_probe_failed"),
    ("billing", "billing_denied"),
    ("model_catalog", "provider_context_changed"),
    ("launch_verification", "provider_context_changed"),
    ("launch_billing", "billing_denied"),
})


def curated_prelaunch_diagnostic(phase: object, reason: object) -> tuple[str, str] | None:
    """Accept only recognized phase and reason pairs at the persistence and display boundaries."""
    if type(phase) is str and type(reason) is str and (phase, reason) in _PRELAUNCH_DENIALS:
        return phase, reason
    return None


def prelaunch_denial_metadata(phase: str, reason: str) -> dict[str, Any]:
    return {"admission_denied": True, "prelaunch_phase": phase, "prelaunch_reason": reason}


_QUOTA_PATTERNS = re.compile(
    r"(?i)(rate[\s_-]?limit|quota[\s_-]?(exceeded|exhausted|reached)|usage[\s_-]?limit|"
    r"too many requests|\b429\b|hit your limit|credit balance|resets?\s+in|limit reached)"
)
_AUTH_PATTERNS = re.compile(
    r"(?i)(not logged in|unauthenticated|authentication (failed|required)|invalid api key|"
    r"token expired|login required|\b401\b|\b403\b|please run .*login|unauthorized)"
)
_NETWORK_PATTERNS = re.compile(
    r"(?i)(econnrefused|econnreset|etimedout|temporary failure in name resolution|"
    r"connection refused|connection reset|network is unreachable|dns lookup failed|"
    r"socket hang up|tls handshake)"
)


def classify_cli_error(returncode: int, stdout: str, stderr: str, timed_out: bool, canceled: bool) -> ErrorKind:
    """Distinguish real quota exhaustion from auth, network, timeout, and tool errors."""
    if canceled:
        return ErrorKind.CANCELED
    if timed_out:
        return ErrorKind.TIMEOUT
    if returncode == 0:
        return ErrorKind.NONE
    # P2-03: Prefer stderr for error classification; only scan stdout when stderr is empty
    # so arbitrary test/tool stdout mentioning "429" does not falsely trigger quota failover.
    err_text = stderr.strip()
    out_text = stdout.strip()
    primary = err_text if err_text else out_text
    # Check auth before quota so a 401/login prompt is never misclassified as quota.
    if _AUTH_PATTERNS.search(primary):
        return ErrorKind.AUTH_REQUIRED
    if _QUOTA_PATTERNS.search(primary):
        return ErrorKind.QUOTA_EXHAUSTED
    if _NETWORK_PATTERNS.search(primary):
        return ErrorKind.NETWORK_ERROR
    return ErrorKind.PROCESS_ERROR


def classify_structured_error(terminal_message: str, stderr: str = "") -> ErrorKind:
    """Classify a structured terminal error from provider JSON, prioritizing it over benign stderr warnings."""
    msg = (terminal_message or "").strip()
    if msg:
        if _AUTH_PATTERNS.search(msg):
            return ErrorKind.AUTH_REQUIRED
        if _QUOTA_PATTERNS.search(msg):
            return ErrorKind.QUOTA_EXHAUSTED
        if _NETWORK_PATTERNS.search(msg):
            return ErrorKind.NETWORK_ERROR
    err = (stderr or "").strip()
    if err:
        if _AUTH_PATTERNS.search(err):
            return ErrorKind.AUTH_REQUIRED
        if _QUOTA_PATTERNS.search(err):
            return ErrorKind.QUOTA_EXHAUSTED
        if _NETWORK_PATTERNS.search(err):
            return ErrorKind.NETWORK_ERROR
    return ErrorKind.PROCESS_ERROR


def classify_terminal_result(proc: ProcessResult, terminal_error: str | None) -> ErrorKind:
    if proc.output_incomplete and not (proc.canceled or proc.timed_out):
        return ErrorKind.PROCESS_ERROR
    if terminal_error is not None and not (proc.canceled or proc.timed_out):
        if terminal_error.strip():
            return classify_structured_error(terminal_error)
        return classify_structured_error("", proc.stderr)
    return classify_cli_error(proc.returncode, proc.stdout, proc.stderr, proc.timed_out, proc.canceled)


def reported_usage_tokens(usage: Any) -> int | None:
    if not isinstance(usage, dict):
        return None
    counts = [usage.get(key) for key in ("input_tokens", "output_tokens")]
    if all(type(count) is int and 0 <= count < 2**60 for count in counts):
        return sum(counts)
    return None


class BoundedJsonObserver:
    """Validate single-object JSON CLI output up to 4 MiB independently of the 256 KiB display buffer."""

    MAX_PARSE_BYTES = 4 * 1024 * 1024
    line_oriented = False

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self._chunks: list[bytes] = []
        self._size = 0
        self._overflow = False
        self._output: JsonTerminalOutput | None = None

    def feed(self, chunk: bytes | str | None) -> None:
        if chunk is None or self._overflow:
            self._overflow = True
            return
        raw = chunk.encode("utf-8", errors="replace") if isinstance(chunk, str) else chunk
        if self._size + len(raw) > self.MAX_PARSE_BYTES:
            self._overflow = True
            self._chunks.clear()
            return
        self._chunks.append(raw)
        self._size += len(raw)

    def result(self) -> tuple[bool, str | None]:
        self._output = None
        if self._overflow or not self._chunks:
            return False, None
        try:
            parsed = json.loads(
                b"".join(self._chunks).decode("utf-8"),
                parse_constant=self._reject_constant, object_pairs_hook=self._unique_object,
            )
        except (ValueError, RecursionError):
            return False, None
        if not isinstance(parsed, dict):
            return False, None
        if self.mode == "claude":
            session_id = parsed.get("session_id")
            text_val = parsed.get("result")
            subtype = parsed.get("subtype")
            failed = (parsed.get("type") == "result" and isinstance(subtype, str)
                      and (subtype == "error" or subtype.startswith("error_")))
            metadata = {key: parsed.get(key) for key in ("is_error", "num_turns", "subtype")}
            completed = (
                parsed.get("type") == "result"
                and parsed.get("subtype") == "success"
                and parsed.get("is_error") is False
                and isinstance(text_val, str)
            )
        elif self.mode == "agy":
            session_id = parsed.get("conversation_id") or parsed.get("session_id")
            status = parsed.get("status")
            status = status.lower() if isinstance(status, str) else status
            text_val = parsed.get("response")
            if not isinstance(text_val, str) and parsed.get("status") not in ("SUCCESS", "ERROR"):
                # Older agy releases used alternate keys.
                text_val = next(
                    (parsed[k] for k in ("result", "text", "output") if isinstance(parsed.get(k), str)),
                    None,
                )
            metadata = {key: parsed[key] for key in ("status", "model", "is_error", "finished_reason") if key in parsed}
            failed = status in ("error", "failed", "failure") or parsed.get("finished_reason") == "error"
            completed = (
                isinstance(session_id, str)
                and bool(session_id)
                and text_val is not None
                and parsed.get("is_error", False) is False
                and (
                    status in ("success", "completed", "ok")
                    or (parsed.get("type") == "result" and parsed.get("status") is None)
                )
            )
        elif self.mode == "grok":
            # Grok Build's non-streaming JSON result uses camelCase fields.
            if parsed.get("type") == "error":
                return False, self._error_text(parsed.get("message"))
            session_id = parsed.get("sessionId")
            text_val = parsed.get("text")
            stop_reason = parsed.get("stopReason")
            metadata = {}
            failed = False
            completed = (
                isinstance(session_id, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id))
                and isinstance(text_val, str) and stop_reason in ("end_turn", "max_tokens")
            )
            if not completed:
                return False, None
        elif self.mode == "opencode":
            if parsed.get("type") == "error":
                return False, self._error_text(parsed.get("message") or parsed.get("error"))
            session_id = parsed.get("session_id") or parsed.get("sessionID")
            text_val = parsed.get("result") if isinstance(parsed.get("result"), str) else parsed.get("text")
            metadata = {key: parsed[key] for key in ("model", "is_error", "subtype") if key in parsed}
            failed = parsed.get("is_error") is True or parsed.get("subtype") == "error"
            completed = (
                parsed.get("type") == "result"
                and parsed.get("is_error", False) is False
                and parsed.get("subtype", "success") in ("success", "completed", "ok")
                and isinstance(text_val, str)
            )
            if not completed and not failed:
                return False, None
        else:
            return False, None

        if (tokens := reported_usage_tokens(parsed.get("usage"))) is not None:
            metadata["usage_tokens"] = tokens
        text = text_val if isinstance(text_val, str) else ""
        self._output = JsonTerminalOutput(
            text, session_id if isinstance(session_id, str) else None,
            {key: value for key, value in metadata.items()
             if value is None or isinstance(value, (bool, int, float, str))},
        )
        if failed or parsed.get("is_error") is True:
            errors = parsed.get("errors")
            values = [parsed.get("error"), *(errors[:8] if isinstance(errors, list) else [errors])]
            messages = [self._error_text(value) for value in values]
            return False, (" ".join(message for message in messages if message) or text.strip())[:4096]
        return completed, None

    @staticmethod
    def _error_text(value: object) -> str:
        if isinstance(value, str):
            return value[:4096]
        if isinstance(value, dict):
            return " ".join(str(value[key])[:1024] for key in ("code", "message", "type")
                            if type(value.get(key)) in (int, str))
        return ""

    @staticmethod
    def _reject_constant(value: str) -> None:
        raise ValueError(f"Invalid JSON constant: {value}")

    @staticmethod
    def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate JSON object key")
        return result

    def output_summary(self, max_bytes: int) -> JsonTerminalOutput | None:
        if self._output is None:
            return None
        raw = self._output.text.encode("utf-8", errors="replace")
        text = raw[:max_bytes].decode("utf-8", errors="ignore")
        if len(raw) > max_bytes:
            text += OUTPUT_TRUNCATION_MARKER
        return JsonTerminalOutput(text, self._output.session_id, self._output.metadata)


def extract_retry_after_seconds(text: str) -> int | None:
    """Parse unambiguous numeric retry hints, bounded to one day."""
    match = re.search(
        r"(?i)\b(retry[- ]after[:\s]+|try again in\s+)([0-9]+)(?![\d.])"
        r"(?:[ \t]*(seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)\b)?(?![A-Za-z0-9])",
        text,
    )
    if match is None:
        return None
    prefix, digits, unit = match.groups()
    if unit is None and prefix.lower().startswith("try"):
        return None
    multiplier = {"m": 60, "h": 3600}.get((unit or "s")[0].lower(), 1)
    magnitude = int(digits.lstrip("0")[:6] or "0")
    return max(1, min(magnitude * multiplier, 86400))


@dataclass(frozen=True)
class AdapterManifest:
    """Versioned metadata and security declaration for built-in or third-party adapters."""

    adapter_name: str
    adapter_version: str = "0.1.0"
    contract_version: str = ADAPTER_CONTRACT_VERSION
    source: str = "external"  # builtin | local_plugin | external
    trusted: bool = False
    declared_permissions: tuple[str, ...] = ("subprocess",)
    requires_process_isolation: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "adapter_name": self.adapter_name,
            "adapter_version": self.adapter_version,
            "contract_version": self.contract_version,
            "source": self.source,
            "trusted": self.trusted,
            "declared_permissions": list(self.declared_permissions),
            "requires_process_isolation": self.requires_process_isolation,
        }


@dataclass(frozen=True)
class AdapterCapabilities:
    headless_exec: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    interactive_exec: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    streaming: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    structured_json: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    session_resume: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    readonly_sandbox: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    workspace_isolation: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    mcp_client: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    acp_support: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    lifecycle_hooks: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    quota_telemetry: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    reset_time_reporting: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    file_editing: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    tool_execution: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    director_capable: CapabilitySupport = CapabilitySupport.UNSUPPORTED
    worker_capable: CapabilitySupport = CapabilitySupport.SUPPORTED

    def supports(self, capability_name: str, *, allow_partial: bool = True) -> bool:
        val = getattr(self, capability_name, CapabilitySupport.UNSUPPORTED)
        if not isinstance(val, CapabilitySupport):
            return False
        if val == CapabilitySupport.SUPPORTED:
            return True
        return allow_partial and val == CapabilitySupport.PARTIAL

    def to_dict(self) -> dict[str, str]:
        return {
            "headless_exec": self.headless_exec.value,
            "interactive_exec": self.interactive_exec.value,
            "streaming": self.streaming.value,
            "structured_json": self.structured_json.value,
            "session_resume": self.session_resume.value,
            "readonly_sandbox": self.readonly_sandbox.value,
            "workspace_isolation": self.workspace_isolation.value,
            "mcp_client": self.mcp_client.value,
            "acp_support": self.acp_support.value,
            "lifecycle_hooks": self.lifecycle_hooks.value,
            "quota_telemetry": self.quota_telemetry.value,
            "reset_time_reporting": self.reset_time_reporting.value,
            "file_editing": self.file_editing.value,
            "tool_execution": self.tool_execution.value,
            "director_capable": self.director_capable.value,
            "worker_capable": self.worker_capable.value,
        }


@dataclass(frozen=True)
class AdapterDiscovery:
    provider: str
    installed: bool
    binary_path: str | None
    version: str | None
    authenticated: bool | None  # True | False | None (unknown)
    auth_method: str | None
    capabilities: AdapterCapabilities
    notes: str = ""
    healthy: bool = True
    contract_version: str = ADAPTER_CONTRACT_VERSION
    profile: AgentProfile | None = None

    billing: BillingEvidence = field(default_factory=BillingEvidence)
    managed_execution_block: str | None = None
    project_context_blocked: bool = False
    settings_override_blocked: bool = False
    prelaunch_diagnostic: tuple[str, str] | None = field(default=None, kw_only=True)

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "installed": self.installed,
            "healthy": self.healthy,
            "contract_version": self.contract_version,
            "binary_path": self.binary_path,
            "version": self.version,
            "authenticated": self.authenticated,
            "auth_method": self.auth_method,
            "capabilities": self.capabilities.to_dict(),
            "profile": self.profile.to_dict() if self.profile else None,
            "billing_mode": self.billing.mode,
            "billing_evidence": sanitize_persisted_text(self.billing.summary, 200),
            "billing_provenance": self.billing.provenance,
            "managed_execution_supported": self.managed_execution_block is None,
            "managed_execution_block": self.managed_execution_block,
            "project_context_blocked": self.project_context_blocked,
            "settings_override_blocked": self.settings_override_blocked,
            "refusal_reason": (
                "settings_override" if self.settings_override_blocked
                else ("project_context" if self.project_context_blocked else None)
            ),
            "notes": self.notes,
        }


@dataclass(frozen=True)
class ModelOption:
    id: str
    efforts: tuple[str, ...] = ()
    quota_scope: str = "default"
    billing_class: str = "subscription"


@dataclass(frozen=True)
class RunRequest:
    prompt: str
    working_dir: Path
    permission_scope: PermissionScope = PermissionScope.READ_ONLY
    timeout_seconds: int = 600
    model: str | None = None
    resume_session_id: str | None = None
    allow_paid_api_fallback: bool = False
    log_name: str | None = None
    idempotency_key: str | None = None
    attempt_number: int = 1
    profile_id: str | None = None
    env_overrides: dict[str, str] | None = None
    billing_check: Callable[[AdapterDiscovery], str | None] | None = field(default=None, repr=False, compare=False)
    binary_path: str | None = field(default=None, repr=False, compare=False)
    project_root: Path | None = field(default=None, repr=False, compare=False)
    isolated_worktree: Path | None = field(default=None, repr=False, compare=False)
    quota_check: Callable[[QuotaSnapshot], None] | None = field(default=None, repr=False, compare=False)
    expected_state_roots: tuple[Path, Path, Path] | None = field(default=None, repr=False, compare=False)
    input_image: Path | None = field(default=None, repr=False, compare=False)
    effort: str | None = None
    authorize_in_process_launch: Callable[[Callable[[], None]], None] | None = field(
        default=None, repr=False, compare=False,
    )


@dataclass(frozen=True)
class RunResult:
    provider: str
    ok: bool
    output_text: str
    error_kind: ErrorKind = ErrorKind.NONE
    error_message: str | None = None
    returncode: int = 0
    provider_session_id: str | None = None
    retry_after_seconds: int | None = None
    duration_seconds: float = 0.0
    pid: int | None = None
    log_path: str | None = None
    raw_metadata: dict[str, Any] = field(default_factory=dict)


def parse_json_terminal(proc: ProcessResult, provider: str) -> RunResult:
    """Use the complete document's evidence and its bounded, extracted output."""
    validation = proc.stdout_validation
    summary = proc.stdout_json
    if validation is None:
        # Direct callers can provide a complete transcript without going through ProcessRunner.
        validation = (False, None)
        if not proc.stdout_truncated:
            observer = BoundedJsonObserver(provider)
            observer.feed(proc.stdout)
            validation = observer.result()
            summary = observer.output_summary(DEFAULT_MAX_OUTPUT_BYTES)

    completed, terminal_error = validation
    output = summary.text if summary else ""
    metadata = dict(summary.metadata) if summary else {}
    if output and "final_message" not in metadata:
        metadata["final_message"] = output.removesuffix(OUTPUT_TRUNCATION_MARKER).strip()
    error = classify_terminal_result(proc, terminal_error)
    if error == ErrorKind.NONE and not completed:
        error = ErrorKind.PROCESS_ERROR
        metadata["parse_error"] = "Missing or invalid terminal result"

    retry_after = None
    if error == ErrorKind.QUOTA_EXHAUSTED:
        retry_after = extract_retry_after_seconds(
            terminal_error or f"{proc.stderr}\n{output or proc.stdout}"
        )
    ok = proc.returncode == 0 and error == ErrorKind.NONE
    return RunResult(
        provider=provider,
        ok=ok,
        output_text=output,
        error_kind=error,
        error_message=None if ok else sanitize_persisted_text(
            terminal_error or proc.stderr.strip() or output or metadata.get("parse_error")
            or f"exit code {proc.returncode}"
        ),
        returncode=proc.returncode,
        provider_session_id=summary.session_id if summary else None,
        retry_after_seconds=retry_after,
        duration_seconds=proc.duration_seconds,
        pid=proc.pid,
        log_path=proc.log_path,
        raw_metadata=metadata,
    )


def run_probe_cmd(
    argv: list[str], timeout: float = 10, *, strip_env_keys: tuple[str, ...] = (),
    context: NativeContext | None = None,
    cwd: Path | None = None,
    max_output_bytes: int = 262_144,
) -> tuple[int, str, str]:
    try:
        if context is not None:
            context.verify()
        proc = subprocess.Popen(
            argv,
            cwd=cwd if cwd is not None else (context.cwd if context else Path("/")),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=strip_free_tier_credentials(context.env) if context else build_sanitized_env(strip_env_keys=strip_env_keys),
            start_new_session=True,
        )
    except OSError as exc:
        return -1, "", str(exc)

    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    out_state = {"bytes": 0, "truncated": False}
    err_state = {"bytes": 0, "truncated": False}

    def _drain(stream: Any, chunks: list[bytes], state: dict[str, int | bool]) -> None:
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                cur = int(state["bytes"])
                if cur < max_output_bytes:
                    keep = max_output_bytes - cur
                    chunks.append(chunk[:keep])
                    if len(chunk) > keep:
                        state["truncated"] = True
                else:
                    state["truncated"] = True
                state["bytes"] = cur + len(chunk)
        except OSError:
            pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks, out_state), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks, err_state), daemon=True)
    t_out.start()
    t_err.start()

    plat = get_platform()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        plat.terminate_process_group(proc.pid, grace_seconds=0.2)
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass
        return -1, "", f"Probe command timed out after {timeout}s"
    finally:
        if proc.poll() is not None and plat.is_process_group_alive(proc.pid):
            plat.terminate_process_group(proc.pid, grace_seconds=0.1)
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    if out_state["truncated"] or err_state["truncated"]:
        return -1, "", "Probe command output exceeded maximum byte limit"
    out_text = b"".join(out_chunks).decode("utf-8", errors="replace").strip()
    err_text = b"".join(err_chunks).decode("utf-8", errors="replace").strip()
    return proc.returncode if proc.returncode is not None else -1, out_text, err_text


class BaseAdapter(ABC):
    accepts_image_input = False
    """Versioned Universal AgentAdapter contract implemented by every CLI or plugin adapter."""

    contract_version: str = ADAPTER_CONTRACT_VERSION
    adapter_version: str = "0.1.0"
    name: str = ""
    binary_name: str = ""
    provider_name: str = ""
    default_model: str = "default"
    quota_model: QuotaModelType = QuotaModelType.SUBSCRIPTION
    uses_native_context: bool = False
    managed_execution_block: str | None = None
    explicit_dispatch_only: bool = False
    config_root: Path | None = None
    _config_root_env_key: str | None = None

    def model_catalog(self) -> tuple[ModelOption, ...]:
        """Return supported model overrides and their effort levels without probing."""
        return ()

    def validate_model_selection(self, model: str | None, effort: str | None) -> None:
        validate_option_operand(model, "model")
        validate_option_operand(effort, "effort")
        model_id = self.default_model if model is None else model
        option = next((item for item in self.model_catalog() if item.id == model_id), None)
        if option is None and model not in (None, "default"):
            raise ValueError(f"Adapter {self.name!r} does not support the requested model")
        if effort is not None and (option is None or effort not in option.efforts):
            raise ValueError(f"Adapter {self.name!r} does not support the requested effort for this model")

    def default_profile(self) -> AgentProfile:
        return AgentProfile(
            profile_id=self.name,
            agent=self.binary_name or self.name,
            provider=self.provider_name or self.name,
            model=self.default_model,
            auth_profile="default",
            quota_pool=f"{self.provider_name or self.name}:default",
        )

    def manifest(self) -> AdapterManifest:
        return AdapterManifest(
            adapter_name=self.name,
            adapter_version=self.adapter_version,
            contract_version=self.contract_version,
            declared_permissions=("subprocess", "workspace_read"),
            requires_process_isolation=False,
        )

    def health_check(self) -> dict[str, Any]:
        """Verify adapter availability and auth health safely."""
        disc = self.discover()
        return {
            "adapter": self.name,
            "contract_version": self.contract_version,
            "installed": disc.installed,
            "authenticated": disc.authenticated,
            "healthy": bool(disc.healthy and disc.installed and disc.authenticated is not False),
            "notes": disc.notes,
        }

    @abstractmethod
    def capabilities(self) -> AdapterCapabilities:
        """Return explicit capability declarations (never omit unsupported features)."""

    @abstractmethod
    def discover(self) -> AdapterDiscovery:
        """Discover installation, version, and official auth state without printing secrets."""

    def discover_for(
        self,
        cwd: Path,
        *,
        project_root: Path | None = None,
        expected_state_roots: tuple[Path, Path, Path] | None = None,
    ) -> AdapterDiscovery:
        return self.discover()

    def native_context(
        self,
        cwd: Path,
        *,
        project_root: Path | None = None,
        expected_state_roots: tuple[Path, Path, Path] | None = None,
    ) -> NativeContext | None:
        binary = self._find_binary()
        if binary is None:
            return None
        env_overrides = None
        if self.config_root is not None and self._config_root_env_key is not None:
            env_overrides = {self._config_root_env_key: str(self.config_root)}
        return NativeContext.capture(
            self.name, cwd, binary,
            build_sanitized_env(
                env_overrides=env_overrides,
                strip_env_keys=self.strip_env_keys(False),
                allow_env_keys=self.allow_env_keys(False),
            ),
            project_root=project_root,
            expected_state_roots=expected_state_roots,
        )

    def discover_native(self, context: NativeContext | None) -> AdapterDiscovery:
        return self.discover()

    @abstractmethod
    def build_command(self, request: RunRequest) -> list[str]:
        """Build a safe argument vector (`shell=False`) for headless execution."""

    @abstractmethod
    def parse_output(self, proc: ProcessResult) -> RunResult:
        """Parse stdout/stderr and normalize exit/error classification."""

    def strip_env_keys(self, allow_paid_api_fallback: bool) -> tuple[str, ...]:
        """Return API-key env vars to strip when paid API fallback is disabled."""
        return ()

    def probe_quota_for(
        self,
        *,
        expected_state_roots: tuple[Path, Path, Path] | None = None,
    ) -> QuotaSnapshot:
        return self.probe_quota()

    def probe_quota(self) -> QuotaSnapshot:
        """Return normalized quota snapshot. Honest `unknown` when CLI has no official API."""
        disc = self.discover()
        if not disc.installed:
            return QuotaSnapshot(
                provider=self.name,
                availability=Availability.OFFLINE,
                observed_at=utc_now_iso(),
                source="discovery",
                confidence="high",
                error_message=f"{self.binary_name} binary not found",
            )
        if disc.authenticated is False:
            return QuotaSnapshot(
                provider=self.name,
                availability=Availability.AUTH_REQUIRED,
                observed_at=utc_now_iso(),
                source="discovery",
                confidence="high",
                error_message="Official CLI session not authenticated",
            )
        return QuotaSnapshot(
            provider=self.name,
            availability=Availability.UNKNOWN,
            observed_at=utc_now_iso(),
            source="cli_no_official_quota_api",
            confidence="unknown",
            quota_pool=self.default_profile().effective_quota_pool,
            quota_model=self.quota_model,
        )

    def check_native_launch(
        self, request: RunRequest, discovery: AdapterDiscovery, *, context: NativeContext | None = None,
    ) -> RunResult | None:
        """Allow native adapters to reject a request based on current probe evidence."""
        return None

    def execute(
        self,
        request: RunRequest,
        runner: ProcessRunner,
        *,
        on_start=None,
        cancel_event=None,
        is_canceled_fn=None,
        on_output_chunk=None,
    ) -> RunResult:
        if request.effort is not None:
            self.validate_model_selection(request.model, request.effort)
        if request.allow_paid_api_fallback:
            raise ValueError("Paid API fallback is not supported in Oksoko v0.1")
        if self.managed_execution_block:
            return RunResult(self.name, False, "", ErrorKind.AUTH_REQUIRED, self.managed_execution_block,
                             returncode=-1, raw_metadata={"admission_denied": True})
        if request.env_overrides and set(request.env_overrides) & {
            "HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "PATH",
        }:
            return RunResult(self.name, False, "", ErrorKind.AUTH_REQUIRED,
                             "Execution environment cannot override the observed provider identity",
                             returncode=-1,
                             raw_metadata=prelaunch_denial_metadata("provider_context", "provider_context_invalid"))
        context = None
        if self.uses_native_context:
            if set(request.env_overrides or ()) - {
                "OKSOKO_MANAGED_ROLE", "OKSOKO_MANAGED_PROJECT_ID", "OKSOKO_MANAGED_SESSION_ID",
            }:
                return RunResult(self.name, False, "", ErrorKind.AUTH_REQUIRED,
                                 "Execution environment cannot override the native provider context",
                                 returncode=-1,
                                 raw_metadata=prelaunch_denial_metadata("provider_context", "provider_context_invalid"))
            diagnostic = ("provider_context", "provider_context_invalid")
            try:
                context = self.native_context(
                    request.working_dir,
                    project_root=request.project_root,
                    expected_state_roots=request.expected_state_roots,
                )
                if context is None:
                    raise ProviderContextError("Native provider executable is unavailable")
                diagnostic = ("metadata_discovery", "provider_context_changed")
                discovery = self.discover_native(context)
                context.verify()
                if self.config_root is not None and discovery.authenticated is False:
                    diagnostic = discovery.prelaunch_diagnostic or ("provider_context", "provider_context_invalid")
                    raise ProviderContextError(discovery.notes or "Bound auth profile is not authenticated")
                if not discovery.healthy:
                    diagnostic = ("version_probe", "metadata_probe_failed")
                    raise ProviderContextError("Native provider version cannot be verified")
            except ProviderContextError as exc:
                return RunResult(
                    self.name, False, "", ErrorKind.AUTH_REQUIRED, str(exc),
                    returncode=-1,
                    raw_metadata={
                        **prelaunch_denial_metadata(*diagnostic),
                        "project_context_blocked": exc.project_scoped,
                    },
                )
        else:
            discovery = self.discover()
        reported = request.billing_check(discovery) if request.billing_check else None
        if discovery.billing.mode == "paid_api":
            reason = "Paid API or Console sessions are blocked"
        elif request.billing_check:
            reason = reported
        elif discovery.billing.mode != "subscription":
            reason = "No verified subscription or scoped billing acknowledgement"
        else:
            reason = None
        if reason:
            diagnostic = discovery.prelaunch_diagnostic or ("billing", "billing_denied")
            return RunResult(self.name, False, "", ErrorKind.AUTH_REQUIRED, reason,
                             returncode=-1,
                             raw_metadata=prelaunch_denial_metadata(*diagnostic))
        if context and (denial := self.check_native_launch(request, discovery, context=context)) is not None:
            return denial
        argv = self.build_command(replace(request, binary_path=context.binary) if context else request)
        allow_keys = self.allow_env_keys(request.allow_paid_api_fallback)

        launch_diagnostic = ("launch_verification", "provider_context_changed")

        def verify_launch() -> None:
            nonlocal launch_diagnostic
            launch_diagnostic = ("launch_verification", "provider_context_changed")
            context.verify()
            if request.billing_check and (reason := request.billing_check(discovery)):
                launch_diagnostic = ("launch_billing", "billing_denied")
                raise ProviderContextError(reason)

        preparation = (
            {
                "prepared_env": {**context.env, **(request.env_overrides or {})},
                "launch_check": verify_launch,
                "pre_commit_check": context.verify,
            }
            if context
            else {}
        )
        try:
            proc = runner.run(
                argv,
                cwd=context.cwd if context else request.working_dir,
                timeout_seconds=request.timeout_seconds,
                env_overrides=request.env_overrides,
                strip_env_keys=self.strip_env_keys(request.allow_paid_api_fallback),
                allow_env_keys=allow_keys,
                on_start=on_start,
                cancel_event=cancel_event,
                is_canceled_fn=is_canceled_fn,
                on_output_chunk=on_output_chunk,
                log_name=request.log_name,
                stdout_observer=self.stdout_observer(),
                **preparation,
            )
        except ProviderContextError as exc:
            return RunResult(
                self.name, False, "", ErrorKind.AUTH_REQUIRED, str(exc),
                returncode=-1,
                raw_metadata={
                    **prelaunch_denial_metadata(*launch_diagnostic),
                    "project_context_blocked": exc.project_scoped,
                },
            )
        if proc.output_incomplete and not (proc.canceled or proc.timed_out):
            return RunResult(
                provider=self.name, ok=False, output_text="", error_kind=ErrorKind.PROCESS_ERROR,
                error_message="Provider output stream could not be read completely",
                returncode=proc.returncode, duration_seconds=proc.duration_seconds,
                pid=proc.pid, log_path=proc.log_path,
            )
        return self.parse_output(proc)

    def stdout_observer(self):
        """Optionally validate framed stdout independently of the display buffer."""
        return None

    def allow_env_keys(self, allow_paid_api_fallback: bool) -> tuple[str, ...]:
        """Optional env vars explicitly needed by this adapter (paid API keys only if allowed)."""
        return ()

    def _find_binary(self) -> str | None:
        found = find_executable_on_path(self.binary_name)
        if found:
            return found
        platform = get_platform()
        if platform.os_family == "windows":
            extensions = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";")
            extensions = [ext.lower() for ext in extensions if re.fullmatch(r"\.[A-Za-z0-9]+", ext)]
            names = [self.binary_name] if Path(self.binary_name).suffix.lower() in extensions else []
            names.extend(f"{self.binary_name}{ext}" for ext in (".exe", *(e for e in extensions if e != ".exe")))
        else:
            names = [self.binary_name]
        for directory in platform.candidate_bin_dirs(Path.home()):
            for name in names:
                candidate = directory / name
                if candidate.is_file() and (platform.os_family == "windows" or os.access(candidate, os.X_OK)):
                    return str(candidate)
        return None


# Public SDK alias matching architectural specification
AgentAdapter = BaseAdapter
