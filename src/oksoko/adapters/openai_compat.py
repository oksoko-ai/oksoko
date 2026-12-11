"""Text completions for configured loopback and HTTPS free-tier endpoints."""

from __future__ import annotations

import http.client
import ipaddress
import json
import math
import os
import re
import socket
import ssl
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable, Self
from urllib.parse import urlsplit

from oksoko.adapters.base import (
    AdapterCapabilities, AdapterDiscovery, AdapterManifest, BaseAdapter, ModelOption, RunRequest, RunResult,
)
from oksoko.adapters.local_openai import LocalModelLimits, is_ollama_cloud_model
from oksoko.billing import BillingEvidence
from oksoko.free_tier import free_tier_endpoint, protect_credential_env
from oksoko.models import Availability, CapabilitySupport, ErrorKind, PermissionScope, QuotaModelType, QuotaSnapshot
from oksoko.security import redact_secrets, validate_option_operand


_LOOPBACK_V4 = ipaddress.IPv4Network("127.0.0.0/8")
_LOOPBACK_V6 = ipaddress.IPv6Address("::1")
_DEFAULT_MAX_BYTES = 256 * 1024
_MAX_BYTES = 4 * 1024 * 1024


def _loopback_address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        # Only consult static local host mappings. A system DNS lookup can send
        # traffic outside loopback even if the HTTP request is later refused.
        addresses = []
        try:
            with Path("/etc/hosts").open(encoding="utf-8", errors="replace") as hosts:
                for line in hosts:
                    fields = line.partition("#")[0].lower().split()
                    if host.lower() in fields[1:]:
                        addresses.append(ipaddress.ip_address(fields[0]))
        except (OSError, ValueError):
            raise ValueError("Cannot verify the local adapter hostname") from None
    if not addresses or any(
        addr not in _LOOPBACK_V4 and addr != _LOOPBACK_V6 or getattr(addr, "scope_id", None) is not None
        for addr in addresses
    ):
        raise ValueError("Local adapter host must resolve exclusively to loopback addresses")
    # Use a single verified address for every request, without resolving again.
    return min(addresses, key=lambda addr: addr.version)


def _endpoint(base_url: str) -> tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, int, str]:
    if not isinstance(base_url, str) or not re.fullmatch(r"[!-~]{1,2048}", base_url):
        raise ValueError("Invalid local adapter base URL")
    try:
        url = urlsplit(base_url)
        port = url.port
    except ValueError:
        raise ValueError("Invalid local adapter base URL") from None
    if (
        url.scheme != "http" or not url.hostname
        or not re.fullmatch(r"(?:\[[0-9a-fA-F:.]+\]|[a-zA-Z0-9.-]+)(?::[0-9]+)?", url.netloc)
        or any(char in base_url for char in "?#") or port == 0
        or not re.fullmatch(r"[a-zA-Z0-9._~/-]*", url.path)
        or "//" in url.path or {".", ".."} & set(url.path.split("/"))
    ):
        raise ValueError("Expected a loopback HTTP base URL without credentials, query, or fragment")
    address = _loopback_address(url.hostname)
    return address, port if port is not None else 80, url.path.rstrip("/") + "/chat/completions"


@dataclass
class _LocalCapacity:
    lock: threading.Lock = field(default_factory=threading.Lock)
    active: int = 0


class OpenAICompatLocalAdapter(BaseAdapter):
    """A configured OpenAI-compatible endpoint with no provider tools or filesystem access."""

    explicit_dispatch_only = True
    billing_class = "local"
    quota_model = QuotaModelType.LOCAL_CAPACITY
    _name_prefix = "local-"

    def __init__(
        self, name: str, *, base_url: str, model: str, max_concurrency: int | None = None,
        max_concurrent_requests: int | None = None, max_model_memory_gb: float | None = None,
        model_memory_gb: float | None = None,
        max_request_bytes: int = _DEFAULT_MAX_BYTES, max_response_bytes: int = _DEFAULT_MAX_BYTES,
    ) -> None:
        if not re.fullmatch(self._name_prefix + r"[a-z0-9][a-z0-9_-]{0,57}", name):
            raise ValueError("Invalid OpenAI-compatible adapter name")
        validate_option_operand(model, "model")
        if not isinstance(model, str) or len(model) > 256 or redact_secrets(model) != model:
            raise ValueError("Invalid local adapter model")
        if self.billing_class == "local" and is_ollama_cloud_model(model):
            raise ValueError("Ollama cloud models cannot use a local adapter")
        self._limits = LocalModelLimits.from_settings(
            max_concurrency=max_concurrency, max_concurrent_requests=max_concurrent_requests,
            max_model_memory_gb=max_model_memory_gb, model_memory_gb=model_memory_gb,
        )
        for limit in (max_request_bytes, max_response_bytes):
            if type(limit) is not int or not 1 <= limit <= _MAX_BYTES:
                raise ValueError("Local adapter byte limits must be between 1 and 4194304")
        self._configure_endpoint(base_url)
        self.name = name
        self.default_model = model
        self.max_concurrent_requests = self._limits.max_concurrent_requests
        self._max_request_bytes = max_request_bytes
        self._max_response_bytes = max_response_bytes
        self._capacity = _LocalCapacity()

    def with_settings(self, **settings) -> Self:
        updated = type(self)(self.name, **settings)
        updated._capacity = self._capacity
        return updated

    def _configure_endpoint(self, base_url: str) -> None:
        self._address, self._port, self._path = _endpoint(base_url)

    @property
    def max_concurrency(self) -> int:
        """Legacy setting retained for worker pool admission."""
        return self.max_concurrent_requests

    def _request_credential(self) -> str | None:
        return None

    def _paid_evidence(self, discovery: AdapterDiscovery) -> bool:
        return False

    def _held(self) -> bool:
        return False

    def _hold(self) -> None:
        pass

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            headless_exec=CapabilitySupport.SUPPORTED,
            readonly_sandbox=CapabilitySupport.SUPPORTED,
            quota_telemetry=CapabilitySupport.SUPPORTED,
        )

    def manifest(self) -> AdapterManifest:
        return AdapterManifest(self.name, declared_permissions=("network",))

    def discover(self) -> AdapterDiscovery:
        return AdapterDiscovery(
            self.name, True, None, None, True, None, self.capabilities(),
            notes="Configured loopback HTTP endpoint",
            billing=BillingEvidence(self.billing_class, "Loopback HTTP endpoint", "Oksoko local adapter"),
        )

    def model_catalog(self) -> tuple[ModelOption, ...]:
        return (ModelOption(self.default_model, billing_class=self.billing_class),)

    def _quota_snapshot(self, availability: Availability, *, error_message: str | None = None) -> QuotaSnapshot:
        return QuotaSnapshot(
            self.name, availability, source="local_capacity", confidence="high",
            model_scope=self.default_model, quota_model=self.quota_model, error_message=error_message,
        )

    def probe_quota(self) -> QuotaSnapshot:
        with self._capacity.lock:
            available = self._capacity.active < self.max_concurrent_requests
        if reason := self._limits.memory_denial():
            return self._quota_snapshot(Availability.OFFLINE, error_message=reason)
        return self._quota_snapshot(Availability.AVAILABLE if available else Availability.EXHAUSTED)

    def build_command(self, request: RunRequest) -> list[str]:
        raise NotImplementedError("Local adapter uses HTTP")

    def parse_output(self, proc) -> RunResult:
        raise NotImplementedError("Local adapter uses HTTP")

    def execute(
        self, request: RunRequest, runner, *, on_start=None, cancel_event=None,
        is_canceled_fn=None, on_output_chunk=None,
    ) -> RunResult:
        started = time.monotonic()

        def fail(kind: ErrorKind, message: str, *, admission_denied: bool = False,
                 retry_after: int | None = None) -> RunResult:
            return RunResult(
                self.name, False, "", kind, message, returncode=-1,
                duration_seconds=time.monotonic() - started, retry_after_seconds=retry_after,
                raw_metadata={"admission_denied": True} if admission_denied else {},
            )

        if (
            request.permission_scope not in (PermissionScope.CHAT_ONLY, PermissionScope.READ_ONLY)
            or request.input_image is not None or request.resume_session_id is not None
            or request.allow_paid_api_fallback or request.effort is not None
            or request.model not in (None, "default", self.default_model) or on_start is not None
        ):
            return fail(ErrorKind.PROCESS_ERROR, "Unsupported local text completion request", admission_denied=True)
        timeout = request.timeout_seconds
        if type(timeout) not in (int, float) or not 0 < timeout <= threading.TIMEOUT_MAX or not math.isfinite(timeout):
            return fail(ErrorKind.PROCESS_ERROR, "Invalid local request timeout", admission_denied=True)
        deadline = started + timeout

        def interrupted() -> ErrorKind | None:
            if (cancel_event is not None and cancel_event.is_set()) or (is_canceled_fn and is_canceled_fn()):
                return ErrorKind.CANCELED
            if time.monotonic() >= deadline:
                return ErrorKind.TIMEOUT
            return None

        def interruption(kind: ErrorKind, *, admission_denied: bool = False) -> RunResult:
            message = "Local request canceled" if kind == ErrorKind.CANCELED else "Local request timed out"
            return fail(kind, message, admission_denied=admission_denied)

        if kind := interrupted():
            return interruption(kind, admission_denied=True)
        if not isinstance(request.prompt, str) or len(request.prompt) > self._max_request_bytes:
            return fail(ErrorKind.PROCESS_ERROR, "Invalid or oversized local request", admission_denied=True)
        body = json.dumps(
            {"model": self.default_model, "messages": [{"role": "user", "content": request.prompt}], "stream": False},
            ensure_ascii=False, separators=(",", ":"),
        )
        try:
            payload = body.encode("utf-8")
        except UnicodeError:
            return fail(ErrorKind.PROCESS_ERROR, "Invalid UTF-8 local request", admission_denied=True)
        if len(payload) > self._max_request_bytes:
            return fail(ErrorKind.PROCESS_ERROR, "Local request exceeds byte limit", admission_denied=True)

        discovery = self.discover()
        if self._paid_evidence(discovery):
            self._hold()
            return fail(ErrorKind.PAID_API, "Free-tier endpoint is on hold for paid billing", admission_denied=True)
        if request.billing_check and (reason := request.billing_check(discovery)):
            return fail(ErrorKind.PROCESS_ERROR, redact_secrets(reason), admission_denied=True)
        credential = self._request_credential()
        if self.billing_class == "free" and not credential:
            return fail(ErrorKind.AUTH_REQUIRED, "Free-tier credential is missing or invalid", admission_denied=True)
        if reason := self._limits.memory_denial():
            return fail(ErrorKind.PROCESS_ERROR, reason, admission_denied=True)
        with self._capacity.lock:
            if self._capacity.active >= self.max_concurrent_requests:
                return fail(ErrorKind.QUOTA_EXHAUSTED, "Local adapter concurrency limit reached", admission_denied=True)
            self._capacity.active += 1
        try:
            if request.quota_check:
                request.quota_check(self._quota_snapshot(Availability.AVAILABLE))
            if kind := interrupted():
                return interruption(kind, admission_denied=True)
            if credential is None:
                status, data, stopped = self._post(payload, deadline, interrupted, request.authorize_in_process_launch)
                retry_after = None
            else:
                status, data, stopped, paid, retry_after = self._exchange(
                    payload, deadline, interrupted, request.authorize_in_process_launch, credential=credential,
                )
                if paid:
                    return fail(ErrorKind.PAID_API, "Free-tier endpoint reported paid billing")
        except TimeoutError:
            return interruption(interrupted() or ErrorKind.TIMEOUT)
        except (OSError, http.client.HTTPException):
            if self._held():
                return fail(ErrorKind.PAID_API, "Free-tier endpoint is on hold for paid billing")
            if kind := interrupted():
                return interruption(kind)
            return fail(ErrorKind.NETWORK_ERROR, "Local HTTP request failed")
        finally:
            with self._capacity.lock:
                self._capacity.active -= 1
        stopped = stopped or interrupted()
        if stopped:
            return interruption(stopped)
        if credential is not None and status == 429:
            return fail(ErrorKind.QUOTA_EXHAUSTED, "Free-tier endpoint returned HTTP 429", retry_after=retry_after)
        if not 200 <= status < 300:
            return fail(ErrorKind.PROCESS_ERROR, f"Local endpoint returned HTTP {status}")
        if data is None or len(data) > self._max_response_bytes:
            return fail(ErrorKind.PROCESS_ERROR, "Local response exceeds byte limit")
        try:
            content = _completion_text(data)
        except (ValueError, RecursionError):
            return fail(ErrorKind.PROCESS_ERROR, "Invalid local text completion response")
        output = redact_secrets(content.replace(credential, "[REDACTED]") if credential is not None else content)
        if kind := interrupted():
            return interruption(kind)
        return RunResult(self.name, True, output, duration_seconds=time.monotonic() - started)

    def _post(
        self, payload: bytes, deadline: float, interrupted: Callable[[], ErrorKind | None],
        authorize_launch: Callable[[Callable[[], None]], None] | None,
    ) -> tuple[int, bytes | None, ErrorKind | None]:
        status, data, stopped, _, _ = self._exchange(payload, deadline, interrupted, authorize_launch)
        return status, data, stopped

    def _exchange(
        self, payload: bytes, deadline: float, interrupted: Callable[[], ErrorKind | None],
        authorize_launch: Callable[[Callable[[], None]], None] | None, *, credential: str | None = None,
    ) -> tuple[int, bytes | None, ErrorKind | None, bool, int | None]:
        if credential is None:
            family = socket.AF_INET if self._address.version == 4 else socket.AF_INET6
            host = str(self._address)
            address = (host, self._port)
            scheme = "http"
        else:
            host = self._host
            family, _, _, _, address = socket.getaddrinfo(host, self._port, type=socket.SOCK_STREAM)[0]
            scheme = "https"
        authority = f"[{host}]" if ":" in host else host
        request = urllib.request.Request(
            f"{scheme}://{authority}:{self._port}{self._path}", data=payload,
            headers={"Content-Type": "application/json", "Accept": "application/json", "Connection": "close"},
        )
        # The socket is connected directly. This transport neither uses proxies nor follows redirects.
        connection = http.client.HTTPConnection(request.host)
        connection.auto_open = False
        finished = threading.Event()
        stopped = None
        with socket.socket(family, socket.SOCK_STREAM) as sock, sock.dup() as interrupt_socket:
            def watch() -> None:
                nonlocal stopped
                while not finished.is_set():
                    try:
                        stopped = interrupted()
                    except Exception:
                        stopped = ErrorKind.CANCELED
                    if stopped:
                        try:
                            interrupt_socket.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                        return
                    finished.wait(max(0, min(0.05, deadline - time.monotonic())))

            def send() -> None:
                if interrupted():
                    raise TimeoutError
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                sock.settimeout(remaining)
                sock.connect(address)
                if interrupted():
                    raise TimeoutError
                headers = dict(request.header_items())
                if credential is None:
                    connection.sock = sock
                else:
                    # Build a verifying TLS client without inheriting SSLKEYLOGFILE.
                    tls_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                    tls_context.load_default_certs()
                    connection.sock = tls_context.wrap_socket(sock, server_hostname=host)
                    if interrupted():
                        raise TimeoutError
                    if self._held():
                        raise OSError("Free-tier adapter is on hold")
                    headers["Authorization"] = "Bearer " + credential
                connection.request(request.get_method(), request.selector, body=request.data, headers=headers)

            watcher = threading.Thread(target=watch, name="oksoko-local-http", daemon=True)
            watcher.start()
            try:
                if authorize_launch is None:
                    send()
                else:
                    authorize_launch(send)
                with connection.getresponse() as response:
                    status = response.status
                    paid = credential is not None and (
                        status == 402
                        or _paid_mode(response.getheader("X-Billing-Mode"))
                        or _positive_cost(response.getheader("X-Usage-Cost"))
                    )
                    retry_after = _retry_after(response.getheader("Retry-After")) if (
                        credential is not None and status == 429
                    ) else None
                    if paid:
                        self._hold()
                        return status, b"", stopped, paid, retry_after
                    if credential is None and not 200 <= status < 300:
                        return status, b"", stopped, paid, retry_after
                    if response.getheader("Content-Encoding", "identity").lower() != "identity":
                        if 200 <= status < 300:
                            raise http.client.HTTPException("Unsupported Content-Encoding")
                        return status, b"", stopped, paid, retry_after
                    length = response.length
                    if length is not None and length > self._max_response_bytes:
                        return status, None, stopped, paid, retry_after
                    # A 429 can be classified immediately without reading an error body.
                    if status == 429:
                        return status, b"", stopped, paid, retry_after
                    data = response.read(self._max_response_bytes + 1)
                    if length is not None and len(data) != length:
                        raise http.client.IncompleteRead(b"")
                    if credential is not None and len(data) <= self._max_response_bytes and _paid_response(data):
                        paid = True
                        self._hold()
                    return status, data, stopped, paid, retry_after
            finally:
                finished.set()
                watcher.join()
                connection.close()


class OpenAICompatFreeTierAdapter(OpenAICompatLocalAdapter):
    """HTTPS text endpoint explicitly designated as free by the operator."""

    billing_class = "free"
    quota_model = QuotaModelType.API_BUDGET
    _name_prefix = "free-"

    def __init__(
        self, name: str, *, base_url: str, model: str, credential_env: str, max_concurrency: int = 1,
        max_request_bytes: int = _DEFAULT_MAX_BYTES, max_response_bytes: int = _DEFAULT_MAX_BYTES,
    ) -> None:
        super().__init__(name, base_url=base_url, model=model, max_concurrency=max_concurrency,
                         max_request_bytes=max_request_bytes, max_response_bytes=max_response_bytes)
        protect_credential_env(credential_env)
        self._credential_env = credential_env
        self._paid_hold = threading.Event()

    def with_settings(self, **settings) -> Self:
        updated = super().with_settings(**settings)
        updated._paid_hold = self._paid_hold
        return updated

    def _configure_endpoint(self, base_url: str) -> None:
        self._host, self._port, self._path = free_tier_endpoint(base_url)

    def _request_credential(self) -> str | None:
        value = os.environ.get(self._credential_env, "")
        return value if re.fullmatch(r"[!-~]{1,4096}", value) else None

    def _paid_evidence(self, discovery: AdapterDiscovery) -> bool:
        return _paid_mode(discovery.billing.mode) or self._held()

    def _held(self) -> bool:
        return self._paid_hold.is_set()

    def _hold(self) -> None:
        self._paid_hold.set()

    def clear_paid_hold(self) -> None:
        self._paid_hold.clear()

    def discover(self) -> AdapterDiscovery:
        held = self._held()
        authenticated = bool(self._request_credential())
        return AdapterDiscovery(
            self.name, True, None, None, authenticated, None, self.capabilities(),
            healthy=authenticated and not held,
            notes="Free-tier endpoint on hold for paid billing" if held else "Configured HTTPS free-tier endpoint",
            billing=BillingEvidence("paid_api" if held else "free", "Operator-configured endpoint", "Oksoko free tier"),
        )

    def probe_quota(self) -> QuotaSnapshot:
        if self._held():
            return self._quota_snapshot(Availability.OFFLINE)
        if not self._request_credential():
            return self._quota_snapshot(Availability.AUTH_REQUIRED)
        return super().probe_quota()


def _paid_mode(value: object) -> bool:
    return isinstance(value, str) and value.strip().lower() in {"paid", "paid_api", "payg", "pay_as_you_go"}


def _positive_cost(value: object) -> bool:
    if type(value) not in (int, float, str, Decimal):
        return False
    try:
        cost = Decimal(str(value))
        return cost.is_finite() and cost > 0
    except InvalidOperation:
        return False


def _paid_response(data: bytes) -> bool:
    try:
        document = json.loads(data, parse_float=Decimal)
    except (ValueError, RecursionError, InvalidOperation):
        return False
    if not isinstance(document, dict):
        return False
    billing, usage, error = (document.get(key) for key in ("billing", "usage", "error"))
    return (
        _paid_mode(document.get("billing_mode")) or _paid_mode(billing)
        or (isinstance(billing, dict) and (_paid_mode(billing.get("mode")) or _positive_cost(billing.get("cost"))))
        or (isinstance(usage, dict) and _positive_cost(usage.get("cost")))
        or (isinstance(error, dict) and error.get("code") in ("payment_required", "paid_api", 402))
    )


def _retry_after(value: str | None) -> int | None:
    if value is None:
        return None
    value = value.strip()
    if re.fullmatch(r"[0-9]{1,10}", value):
        return min(int(value), 86400)
    try:
        reset = parsedate_to_datetime(value)
        if reset.tzinfo is None:
            reset = reset.replace(tzinfo=timezone.utc)
        return max(0, min(86400, math.ceil((reset - datetime.now(timezone.utc)).total_seconds())))
    except (ValueError, TypeError, OverflowError):
        return None


def _completion_text(data: bytes) -> str:
    def reject_constant(value: str) -> None:
        raise ValueError("Invalid JSON constant")

    def unique_object(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate JSON key")
        return result

    document = json.loads(data.decode("utf-8"), parse_constant=reject_constant, object_pairs_hook=unique_object)
    if not isinstance(document, dict) or document.get("error") is not None:
        raise ValueError("Invalid completion envelope")
    choices = document.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise ValueError("Expected one completion choice")
    choice = choices[0]
    message = choice.get("message")
    if (
        not isinstance(message, dict) or message.get("role") != "assistant"
        or not isinstance(message.get("content"), str) or message.get("tool_calls") not in (None, [])
        or any(message.get(key) is not None for key in ("function_call", "audio"))
        or choice.get("finish_reason") in ("tool_calls", "function_call", "content_filter", "error")
    ):
        raise ValueError("Expected assistant text")
    content = message["content"]
    content.encode("utf-8")  # Reject escaped unpaired surrogates.
    return content
