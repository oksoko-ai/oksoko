"""Explicit, text-only OpenRouter dispatch with fail-closed billing admission."""

from __future__ import annotations

import http.client
import json
import os
import queue
import re
import socket
import ssl
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from urllib.request import Request

from oksoko.adapters._account_cli import _bounded_text
from oksoko.adapters.base import (
    MANAGED_WORKER_ENV_KEYS, AdapterCapabilities, AdapterDiscovery, AdapterManifest, BaseAdapter,
    BoundedJsonObserver, ModelOption, RunRequest, RunResult, prelaunch_denial_metadata, reported_usage_tokens,
)
from oksoko.adapters.openai_compat import _completion_text, _paid_response
from oksoko.billing import BillingEvidence
from oksoko.models import Availability, CapabilitySupport, ErrorKind, PermissionScope, QuotaModelType, QuotaSnapshot
from oksoko.runner import DEFAULT_MAX_OUTPUT_BYTES

_HOST = "openrouter.ai"
_BASE_URL = f"https://{_HOST}/api/v1"
_COMPLETION_URL = f"{_BASE_URL}/chat/completions"
_KEY_URL = f"{_BASE_URL}/key"
_CREDENTIAL_ENV = "OPENROUTER_API_KEY"
_MAX_BYTES = 256 * 1024
_MAX_TIMEOUT = 60
_MAX_TOKENS = 4096
_ROUTER_ALIASES = {"openrouter/auto", "openrouter/free"}
_MODEL = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}/[a-z0-9][a-z0-9._-]{0,127}(?::free)?")
_DNS_SLOT = threading.Lock()


@dataclass(frozen=True)
class OpenRouterAccess:
    """Optional trusted attestation for a model. It can only narrow admission."""

    authenticated: bool | None = None
    billing_mode: str = "unknown"
    overage_enabled: bool | None = None


def _resolve(deadline: float) -> tuple:
    # getaddrinfo has no socket timeout. Keep at most one outstanding lookup
    # even if the system resolver stalls after the request deadline.
    if not _DNS_SLOT.acquire(timeout=max(0, deadline - time.monotonic())):
        raise TimeoutError
    resolved = queue.Queue(maxsize=1)

    def lookup() -> None:
        try:
            resolved.put(socket.getaddrinfo(_HOST, 443, type=socket.SOCK_STREAM))
        except OSError:
            resolved.put([])
        finally:
            _DNS_SLOT.release()

    try:
        threading.Thread(target=lookup, daemon=True).start()
    except RuntimeError:
        _DNS_SLOT.release()
        raise OSError("OpenRouter DNS lookup could not start") from None
    try:
        addresses = resolved.get(timeout=max(0, deadline - time.monotonic()))
    except queue.Empty:
        raise TimeoutError from None
    if not addresses:
        raise OSError("Could not resolve OpenRouter")
    # Prefer IPv4 where available, including on dual-stack DNS with no IPv6 route.
    family, _, _, _, address = min(addresses, key=lambda row: row[0] != socket.AF_INET)
    return family, address


@contextmanager
def _open_response(request: Request, *, timeout: float, authorize_launch=None):
    deadline = time.monotonic() + timeout
    family, address = _resolve(deadline)
    # Connect directly with system TLS trust and no proxy, redirects, or TLS key logging.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    with (socket.socket(family, socket.SOCK_STREAM) as peer, peer.dup() as watchdog,
          closing(http.client.HTTPConnection(_HOST, 443)) as connection):
        connection.auto_open = False

        def interrupt() -> None:
            try:
                watchdog.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        def send() -> None:
            if time.monotonic() >= deadline:
                raise TimeoutError
            connection.request(request.get_method(), request.selector, request.data, dict(request.header_items()))

        # Bound the entire exchange, including TLS, slow headers and chunked bodies.
        timer = threading.Timer(max(0, deadline - time.monotonic()), interrupt)
        timer.daemon = True
        timer.start()
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            peer.settimeout(remaining)
            peer.connect(address)
            connection.sock = context.wrap_socket(peer, server_hostname=_HOST)
            if authorize_launch is None:
                send()
            else:
                authorize_launch(send)
            with connection.getresponse() as response:
                yield response
        finally:
            timer.cancel()


def _decimal(value: object) -> Decimal | None:
    if type(value) not in (int, float, str):
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() else None


class OpenRouterAdapter(BaseAdapter):
    name = provider_name = "openrouter"
    adapter_version = "0.5.9"
    explicit_dispatch_only = True
    quota_model = QuotaModelType.UNKNOWN
    billing_class = "free"
    default_model = "google/gemma-4-31b-it:free"
    max_concurrency = 1

    def __init__(
        self, *, model: str = default_model, allow_paid_api: bool = False,
        budget_cap_usd: int | float | None = None, transport=None, access_probe=None,
        max_response_bytes: int = _MAX_BYTES,
    ) -> None:
        cap = _decimal(budget_cap_usd) if type(budget_cap_usd) in (int, float) else None
        if (type(allow_paid_api) is not bool or (budget_cap_usd is not None and (cap is None or cap <= 0))
                or (allow_paid_api and cap is None)):
            raise ValueError("OpenRouter paid opt-in requires a positive finite budget_cap_usd")
        if not isinstance(model, str) or not _MODEL.fullmatch(model):
            raise ValueError("Invalid OpenRouter model identifier")
        if type(max_response_bytes) is not int or not 1 <= max_response_bytes <= _MAX_BYTES:
            raise ValueError("Invalid OpenRouter response byte limit")
        self.default_model = model
        self._paid_cap = cap if allow_paid_api else None
        self._max_response_bytes = max_response_bytes
        self._transport = transport if transport is not None else _open_response
        self._access_probe = access_probe
        self._slot = threading.Lock()
        self._paid_hold = threading.Event()

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            headless_exec=CapabilitySupport.SUPPORTED,
            readonly_sandbox=CapabilitySupport.SUPPORTED,
            worker_capable=CapabilitySupport.SUPPORTED,
        )

    def manifest(self) -> AdapterManifest:
        return AdapterManifest(self.name, adapter_version=self.adapter_version, declared_permissions=("network",))

    def model_catalog(self) -> tuple[ModelOption, ...]:
        mode = "free" if self.default_model.endswith(":free") else "paid_api"
        return (ModelOption(self.default_model, billing_class=mode),)

    def _model(self, model: str | None) -> str:
        return self.default_model if model in (None, "default") else model

    def validate_model_selection(self, model: str | None, effort: str | None) -> None:
        model = self._model(model)
        if not isinstance(model, str) or not _MODEL.fullmatch(model) or effort is not None:
            raise ValueError("Unsupported OpenRouter model or effort")
        if not model.endswith(":free") and self._paid_cap is None:
            raise ValueError("OpenRouter requires a :free model unless paid access is explicitly budgeted")
        if model in _ROUTER_ALIASES:
            raise ValueError("OpenRouter requires a specific model")

    @staticmethod
    def _credential() -> str | None:
        key = os.environ.get(_CREDENTIAL_ENV, "")
        return key if re.fullmatch(r"[!-~]{1,4096}", key) else None

    def _discovery(self, model: str, credential: str | None) -> AdapterDiscovery:
        free = model.endswith(":free")
        mode = "free" if free else "paid_api"
        notes = "OpenRouter free model with paid fallback disabled" if free else "OpenRouter metered model"
        healthy = credential is not None and not self._paid_hold.is_set() and (free or self._paid_cap is not None)
        authenticated = None if credential else False
        if self._paid_hold.is_set():
            mode, notes = "paid_api", "OpenRouter is on hold after unexpected billing evidence"
        elif not free and self._paid_cap is None:
            notes = "OpenRouter paid access requires explicit opt-in and a budget cap"
        elif credential is None:
            notes = "OpenRouter API key is missing or invalid"
        elif self._access_probe is not None:
            try:
                status = self._access_probe(model)
            except Exception:
                status = None
            if isinstance(status, OpenRouterAccess) and free and (
                status.billing_mode == "paid_api" or status.overage_enabled is True
            ):
                return AdapterDiscovery(
                    self.name, True, None, None, None, None, self.capabilities(), healthy=False,
                    notes="OpenRouter access probe reported paid billing",
                    billing=BillingEvidence("paid_api", "OpenRouter access probe reported paid billing", "OpenRouter"),
                )
            healthy = (isinstance(status, OpenRouterAccess) and status.authenticated is True
                       and status.billing_mode == mode and (not free or status.overage_enabled is False))
            authenticated = True if healthy else None
            if not healthy:
                mode, notes = "unknown", "OpenRouter access probe did not verify the selected model"
        return AdapterDiscovery(
            self.name, True, None, None, authenticated, "api_key" if healthy else None,
            self.capabilities(), healthy=healthy, notes=notes, billing=BillingEvidence(mode, notes, "OpenRouter"),
        )

    def discover(self) -> AdapterDiscovery:
        return self._discovery(self.default_model, self._credential())

    def is_installed(self) -> bool:
        return self._credential() is not None

    def probe_quota(self) -> QuotaSnapshot:
        availability = Availability.UNKNOWN if self._credential() else Availability.AUTH_REQUIRED
        if self._paid_hold.is_set():
            availability = Availability.OFFLINE
        return QuotaSnapshot(
            self.name, availability, source="openrouter_no_verified_quota", confidence="unknown",
            quota_model=self.quota_model, quota_pool=self.default_profile().effective_quota_pool,
        )

    def build_command(self, request: RunRequest) -> list[str]:
        raise NotImplementedError("OpenRouter uses HTTPS")

    def parse_output(self, proc) -> RunResult:
        raise NotImplementedError("OpenRouter uses HTTPS")

    def _exchange(self, url, credential, deadline, *, data=None, authorize_launch=None):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        request = Request(url, data=data, headers={
            "Authorization": f"Bearer {credential}", "Content-Type": "application/json",
            "Accept": "application/json", "Accept-Encoding": "identity", "Connection": "close",
        })
        with self._transport(request, timeout=remaining, authorize_launch=authorize_launch) as response:
            status = response.status
            if status != 200:
                return status, b""
            if response.getheader("Content-Encoding", "identity").lower() != "identity":
                raise ValueError("Unsupported OpenRouter response encoding")
            body = response.read(self._max_response_bytes + 1)
        if time.monotonic() >= deadline:
            raise TimeoutError
        if len(body) > self._max_response_bytes:
            raise ValueError("OpenRouter response exceeds byte limit")
        return status, body

    def _remaining_budget(self, credential: str, deadline: float) -> Decimal | None:
        status, body = self._exchange(_KEY_URL, credential, deadline)
        if status != 200:
            return None
        details = BoundedJsonObserver._decode_object(body).get("data")
        if not isinstance(details, dict):
            return None
        limit = _decimal(details.get("limit"))
        remaining = _decimal(details.get("limit_remaining"))
        if (
            limit is not None and remaining is not None and 0 < remaining <= limit <= self._paid_cap
            and "limit_reset" in details and details["limit_reset"] is None
            and details.get("include_byok_in_limit") is True
        ):
            return remaining
        return None

    def execute(
        self, request: RunRequest, runner, *, on_start=None, cancel_event=None,
        is_canceled_fn=None, on_output_chunk=None,
    ) -> RunResult:
        started = time.monotonic()

        def fail(kind: ErrorKind, message: str, *, denied: bool = False) -> RunResult:
            metadata = {"admission_denied": True} if denied else {}
            if denied and kind == ErrorKind.PAID_API:
                metadata = prelaunch_denial_metadata("billing", "billing_denied")
            return RunResult(self.name, False, "", kind, message, returncode=-1,
                             duration_seconds=time.monotonic() - started, raw_metadata=metadata)

        def canceled() -> bool:
            return bool((cancel_event is not None and cancel_event.is_set()) or
                        (is_canceled_fn is not None and is_canceled_fn()))

        timeout = request.timeout_seconds
        if (request.permission_scope not in (PermissionScope.CHAT_ONLY, PermissionScope.READ_ONLY)
                or on_start is not None or request.binary_path is not None
                or request.input_image is not None or request.resume_session_id is not None or request.effort is not None
                or (request.env_overrides or {}).keys() - MANAGED_WORKER_ENV_KEYS
                or not isinstance(request.prompt, str) or not 0 < len(request.prompt) <= _MAX_BYTES
                or type(timeout) not in (int, float) or not 0 < timeout < float("inf")):
            return fail(ErrorKind.PROCESS_ERROR, "Unsupported OpenRouter request", denied=True)
        model = self._model(request.model)
        if not isinstance(model, str) or not _MODEL.fullmatch(model):
            return fail(ErrorKind.PROCESS_ERROR, "Invalid OpenRouter model identifier", denied=True)
        free = model.endswith(":free")
        if request.allow_paid_api_fallback or (not free and self._paid_cap is None):
            return fail(ErrorKind.PAID_API, "OpenRouter requires explicitly budgeted paid access", denied=True)
        if model in _ROUTER_ALIASES:
            return fail(ErrorKind.PROCESS_ERROR, "OpenRouter requires a specific model", denied=True)
        if canceled():
            return fail(ErrorKind.CANCELED, "OpenRouter request canceled", denied=True)
        credential = self._credential()
        discovery = self._discovery(model, credential)
        if not discovery.healthy or credential is None:
            kind = ErrorKind.PAID_API if self._paid_hold.is_set() or (
                free and discovery.billing.mode == "paid_api"
            ) else ErrorKind.AUTH_REQUIRED
            return fail(kind, discovery.notes, denied=True)
        if request.billing_check and (reason := request.billing_check(discovery)):
            return fail(ErrorKind.PAID_API if not free else ErrorKind.AUTH_REQUIRED,
                        _bounded_text(reason, 4096, secrets=(credential,)), denied=True)

        completion = {
            "model": model, "messages": [{"role": "user", "content": request.prompt.replace(credential, "[REDACTED]")}],
            "stream": False, "max_tokens": _MAX_TOKENS, "usage": {"include": True},
        }
        input_bytes = len(json.dumps(completion))
        if input_bytes > _MAX_BYTES:
            return fail(ErrorKind.PROCESS_ERROR, "OpenRouter request exceeds byte limit", denied=True)
        if not self._slot.acquire(blocking=False):
            return fail(ErrorKind.QUOTA_EXHAUSTED, "OpenRouter concurrency limit reached", denied=True)
        deadline = started + min(timeout, _MAX_TIMEOUT)
        try:
            if request.quota_check:
                request.quota_check(self.probe_quota())
            if self._paid_hold.is_set():
                return fail(ErrorKind.PAID_API, "OpenRouter is on hold", denied=True)
            remaining = Decimal(0)
            price = 0.0
            if not free:
                remaining = self._remaining_budget(credential, deadline)
                if remaining is None:
                    return fail(ErrorKind.PAID_API,
                                "OpenRouter API key has no verified budget within the cap", denied=True)
                # OpenRouter prices tokens per million. Leave half the remaining
                # credit as headroom and budget for tokenization and chat framing.
                tokens = 16 * input_bytes + 8192 + _MAX_TOKENS
                price = float(min(remaining, Decimal(tokens)) * 500_000 / tokens)
            completion["provider"] = {
                "allow_fallbacks": False,
                "max_price": {"prompt": price, "completion": price, "request": 0, "image": 0},
            }
            if not free:
                completion["provider"]["require_parameters"] = True
            payload = json.dumps(completion).encode("ascii")
            if len(payload) > _MAX_BYTES:
                return fail(ErrorKind.PROCESS_ERROR, "OpenRouter request exceeds byte limit", denied=True)
            if canceled():
                return fail(ErrorKind.CANCELED, "OpenRouter request canceled", denied=True)
            status, body = self._exchange(_COMPLETION_URL, credential, deadline, data=payload,
                                          authorize_launch=request.authorize_in_process_launch)
            if canceled():
                return fail(ErrorKind.CANCELED, "OpenRouter request canceled")
            if status != 200:
                kind = {401: ErrorKind.AUTH_REQUIRED, 403: ErrorKind.AUTH_REQUIRED,
                        402: ErrorKind.PAID_API, 429: ErrorKind.QUOTA_EXHAUSTED}.get(status, ErrorKind.PROCESS_ERROR)
                return fail(kind, "OpenRouter rejected the completion request")
            document = BoundedJsonObserver._decode_object(body)
            usage = document.get("usage")
            cost = _decimal(usage.get("cost")) if isinstance(usage, dict) else None
            served_model = document.get("model")
            if ((isinstance(served_model, str) and served_model != model) or (free and _paid_response(body))
                    or (cost is not None and cost > remaining)):
                self._paid_hold.set()
                return fail(ErrorKind.PAID_API, "OpenRouter returned unexpected model or billing evidence")
            if served_model != model or cost is None or cost < 0:
                return fail(ErrorKind.PROCESS_ERROR, "OpenRouter returned unverified model or usage cost")
            output = _bounded_text(_completion_text(body), DEFAULT_MAX_OUTPUT_BYTES, secrets=(credential,))
        except TimeoutError:
            return fail(ErrorKind.TIMEOUT, "OpenRouter request timed out")
        except (OSError, http.client.HTTPException):
            if time.monotonic() >= deadline:
                return fail(ErrorKind.TIMEOUT, "OpenRouter request timed out")
            return fail(ErrorKind.NETWORK_ERROR, "OpenRouter HTTPS request failed")
        except (ValueError, RecursionError):
            return fail(ErrorKind.PROCESS_ERROR, "OpenRouter returned an invalid or oversized response")
        finally:
            self._slot.release()
        if output and on_output_chunk is not None:
            on_output_chunk("stdout", output)
        tokens = reported_usage_tokens({"input_tokens": usage.get("prompt_tokens"),
                                        "output_tokens": usage.get("completion_tokens")})
        return RunResult(self.name, True, output, duration_seconds=time.monotonic() - started,
                         raw_metadata={"usage_tokens": tokens} if tokens is not None else {})
