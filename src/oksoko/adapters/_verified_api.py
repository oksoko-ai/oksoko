"""Shared admission for explicitly dispatched, text-only provider APIs."""

from __future__ import annotations

import http.client
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from decimal import Decimal
from urllib.request import Request

from oksoko.adapters._account_cli import _bounded_text
from oksoko.adapters._pinned_https import finite_decimal, open_pinned_response
from oksoko.adapters.base import (
    MANAGED_WORKER_ENV_KEYS, AdapterCapabilities, AdapterDiscovery, AdapterManifest, BaseAdapter,
    BoundedJsonObserver, ModelOption, RunRequest, RunResult, prelaunch_denial_metadata,
)
from oksoko.adapters.openai_compat import _paid_response
from oksoko.billing import BillingEvidence
from oksoko.models import Availability, CapabilitySupport, ErrorKind, PermissionScope, QuotaModelType, QuotaSnapshot
from oksoko.runner import DEFAULT_MAX_OUTPUT_BYTES

_MAX_BYTES = 256 * 1024
_MAX_TIMEOUT = 60
MAX_OUTPUT_TOKENS = 4096


@dataclass(frozen=True)
class VerifiedAPIAccess:
    """Trusted evidence for the exact API key, model, and text-only endpoint.

    Paid evidence requires an enforced hard cap covering the request, including
    in-flight usage. An alert, soft limit, or balance observation is insufficient.
    """

    authenticated: bool | None = None
    billing_mode: str = "unknown"
    overage_enabled: bool | None = None
    budget_cap_usd: Decimal | int | float | None = None
    remaining_budget_usd: Decimal | int | float | None = None


class _RequestDenied(Exception):
    def __init__(self, kind: ErrorKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind


class VerifiedAPIAdapter(BaseAdapter):
    explicit_dispatch_only = True
    quota_model = QuotaModelType.UNKNOWN
    max_concurrency = 1
    display_name: str
    host: str
    credential_env: str
    dns_slot: threading.Lock
    model_pattern: re.Pattern[str]
    supports_free_tier = False

    def __init__(
        self, *, model: str | None = None, allow_paid_api: bool = False,
        budget_cap_usd: int | float | None = None, transport=None, access_probe=None,
        max_response_bytes: int = _MAX_BYTES,
    ) -> None:
        model = self.default_model if model is None else model
        cap = finite_decimal(budget_cap_usd) if type(budget_cap_usd) in (int, float) else None
        if (type(allow_paid_api) is not bool or (budget_cap_usd is not None and (cap is None or cap <= 0))
                or (allow_paid_api and cap is None)):
            raise ValueError(f"{self.display_name} paid opt-in requires a positive finite budget_cap_usd")
        if not isinstance(model, str) or not self.model_pattern.fullmatch(model):
            raise ValueError(f"Invalid {self.display_name} model identifier")
        if type(max_response_bytes) is not int or not 1 <= max_response_bytes <= _MAX_BYTES:
            raise ValueError(f"Invalid {self.display_name} response byte limit")
        self.default_model = model
        self._paid_cap = cap if allow_paid_api else None
        self._max_response_bytes = max_response_bytes
        self._transport = self._open_response if transport is None else transport
        self._access_probe = access_probe
        self._slot = threading.Lock()
        self._paid_hold = threading.Event()

    def _open_response(self, request: Request, *, timeout: float, authorize_launch):
        return open_pinned_response(self.host, self.dns_slot, request, timeout=timeout,
                                    authorize_launch=authorize_launch)

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            headless_exec=CapabilitySupport.SUPPORTED,
            readonly_sandbox=CapabilitySupport.SUPPORTED,
            worker_capable=CapabilitySupport.SUPPORTED,
        )

    def manifest(self) -> AdapterManifest:
        return AdapterManifest(self.name, adapter_version=self.adapter_version, declared_permissions=("network",))

    def model_catalog(self) -> tuple[ModelOption, ...]:
        return (ModelOption(self.default_model, billing_class=self.billing_class),)

    def validate_model_selection(self, model: str | None, effort: str | None) -> None:
        if model not in (None, "default", self.default_model) or effort is not None:
            raise ValueError(f"{self.display_name} requires the configured model")

    def _credential(self) -> str | None:
        key = os.environ.get(self.credential_env, "")
        return key if re.fullmatch(r"[!-~]{1,4096}", key) else None

    def is_installed(self) -> bool:
        return self._credential() is not None

    def _access(self, credential: str | None) -> tuple[str, str, bool]:
        if self._paid_hold.is_set():
            return "paid_api", "is on hold after unexpected billing evidence", False
        if not self.supports_free_tier and self._paid_cap is None:
            return "paid_api", "requires an explicit paid opt-in and a verified hard budget cap", False
        if credential is None:
            return "unknown", "API key is missing or invalid", False
        try:
            access = self._access_probe(self.default_model, credential) if self._access_probe else None
        except Exception:
            access = None
        if not isinstance(access, VerifiedAPIAccess):
            return "unknown", "access probe did not verify the API key and selected model", False
        if (self.supports_free_tier and access.authenticated is True
                and access.billing_mode == "free" and access.overage_enabled is False):
            return "free", "access probe verified free-tier access with overage disabled", True
        if access.overage_enabled is True or access.billing_mode in ("paid_api", "paid", "api_key", "payg"):
            if self._paid_cap is not None and access.billing_mode == "paid_api":
                cap = self._attested_amount(access.budget_cap_usd)
                remaining = self._attested_amount(access.remaining_budget_usd)
                if (access.authenticated is True and access.overage_enabled is False
                        and cap is not None and remaining is not None and 0 < remaining <= cap <= self._paid_cap):
                    return "paid_api", "access probe verified an enforced spending cap with overage disabled", True
            return "paid_api", "paid billing requires verified capped access with overage disabled", False
        return "unknown", "access probe did not verify billing and disabled overage", False

    @staticmethod
    def _attested_amount(amount: object) -> Decimal | None:
        if type(amount) is Decimal:
            return amount if amount.is_finite() else None
        return finite_decimal(amount) if type(amount) in (int, float) else None

    def _discovery(self, credential: str | None) -> AdapterDiscovery:
        mode, detail, accepted = self._access(credential)
        notes = f"{self.display_name} {detail}"
        return AdapterDiscovery(
            self.name, credential is not None, None, None, True if accepted else (None if credential else False),
            "api_key" if accepted else None, self.capabilities(), healthy=accepted, notes=notes,
            billing=BillingEvidence(mode, notes, f"{self.display_name} access probe"),
        )

    def discover(self) -> AdapterDiscovery:
        return self._discovery(self._credential())

    def probe_quota(self) -> QuotaSnapshot:
        availability = Availability.UNKNOWN if self.is_installed() else Availability.AUTH_REQUIRED
        if self._paid_hold.is_set():
            availability = Availability.OFFLINE
        return QuotaSnapshot(
            self.name, availability, source=f"{self.name}_no_verified_quota", confidence="unknown",
            quota_model=self.quota_model, quota_pool=self.default_profile().effective_quota_pool,
        )

    def build_command(self, request: RunRequest) -> list[str]:
        raise NotImplementedError(f"{self.display_name} uses HTTPS")

    def parse_output(self, proc) -> RunResult:
        raise NotImplementedError(f"{self.display_name} uses HTTPS")

    def execute(
        self, request: RunRequest, runner, *, on_start=None, cancel_event=None,
        is_canceled_fn=None, on_output_chunk=None,
    ) -> RunResult:
        started = time.monotonic()

        def fail(kind: ErrorKind, message: str, *, denied: bool = False) -> RunResult:
            metadata = {"admission_denied": True} if denied else {}
            if denied and kind in (ErrorKind.PAID_API, ErrorKind.AUTH_REQUIRED):
                metadata = prelaunch_denial_metadata("billing", "billing_denied")
            return RunResult(self.name, False, "", kind, message, returncode=-1,
                             duration_seconds=time.monotonic() - started, raw_metadata=metadata)

        def check_canceled() -> None:
            if ((cancel_event is not None and cancel_event.is_set())
                    or (is_canceled_fn is not None and is_canceled_fn())):
                raise _RequestDenied(ErrorKind.CANCELED, f"{self.display_name} request canceled")

        timeout = request.timeout_seconds
        if (request.permission_scope not in (PermissionScope.CHAT_ONLY, PermissionScope.READ_ONLY)
                or on_start is not None or request.binary_path is not None or request.input_image is not None
                or request.resume_session_id is not None or (request.env_overrides or {}).keys() - MANAGED_WORKER_ENV_KEYS
                or not isinstance(request.prompt, str) or not request.prompt.strip() or len(request.prompt) > _MAX_BYTES
                or type(timeout) not in (int, float) or not 0 < timeout < float("inf")):
            return fail(ErrorKind.PROCESS_ERROR, f"Unsupported {self.display_name} request", denied=True)
        try:
            self.validate_model_selection(request.model, request.effort)
        except ValueError as exc:
            return fail(ErrorKind.PROCESS_ERROR, str(exc), denied=True)
        if request.allow_paid_api_fallback:
            return fail(ErrorKind.PAID_API, f"{self.display_name} paid fallback is blocked", denied=True)
        if not self._slot.acquire(blocking=False):
            return fail(ErrorKind.QUOTA_EXHAUSTED, f"{self.display_name} concurrency limit reached", denied=True)

        deadline = started + min(timeout, _MAX_TIMEOUT)
        launched = False
        try:
            check_canceled()
            credential = self._credential()
            discovery = self._discovery(credential)
            mode = discovery.billing.mode
            if not discovery.healthy:
                kind = ErrorKind.PAID_API if mode == "paid_api" else ErrorKind.AUTH_REQUIRED
                raise _RequestDenied(kind, discovery.notes)
            if request.billing_check and (reason := request.billing_check(discovery)):
                kind = ErrorKind.PAID_API if mode == "paid_api" else ErrorKind.AUTH_REQUIRED
                raise _RequestDenied(kind, _bounded_text(reason, 4096, secrets=(credential,)))
            if request.quota_check:
                request.quota_check(self.probe_quota())

            url, headers, payload = self._completion_request(request.prompt.replace(credential, "[REDACTED]"), credential)
            data = json.dumps(payload).encode("ascii")
            if len(data) > _MAX_BYTES:
                return fail(ErrorKind.PROCESS_ERROR, f"{self.display_name} request exceeds byte limit", denied=True)
            http_request = Request(url, data=data, headers={
                **headers, "Content-Type": "application/json", "Accept": "application/json",
                "Accept-Encoding": "identity", "Connection": "close",
            })

            def authorize(send) -> None:
                nonlocal launched
                if launched:
                    raise _RequestDenied(ErrorKind.PROCESS_ERROR, f"{self.display_name} launch was already used")
                check_canceled()
                current = self._discovery(credential) if credential == self._credential() else None
                if current is None or not current.healthy or current.billing.mode != mode:
                    raise _RequestDenied(ErrorKind.PAID_API, f"{self.display_name} access changed before launch")
                check_canceled()
                if time.monotonic() >= deadline:
                    raise TimeoutError
                launched = True
                send()

            def authorize_launch(send) -> None:
                if request.authorize_in_process_launch is not None:
                    request.authorize_in_process_launch(lambda: authorize(send))
                else:
                    authorize(send)

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            with self._transport(http_request, timeout=remaining, authorize_launch=authorize_launch) as response:
                if not launched:
                    raise ValueError
                check_canceled()
                status = response.status
                if status != 200:
                    if status == 402:
                        self._paid_hold.set()
                    kind = {401: ErrorKind.AUTH_REQUIRED, 403: ErrorKind.AUTH_REQUIRED,
                            402: ErrorKind.PAID_API, 429: ErrorKind.QUOTA_EXHAUSTED}.get(status, ErrorKind.PROCESS_ERROR)
                    return fail(kind, f"{self.display_name} rejected the completion request")
                if response.getheader("Content-Encoding", "identity").lower() != "identity":
                    raise ValueError
                body = response.read(self._max_response_bytes + 1)
            check_canceled()
            if time.monotonic() >= deadline:
                raise TimeoutError
            if len(body) > self._max_response_bytes:
                raise ValueError
            document = BoundedJsonObserver._decode_object(body)
            if self._response_model(document) != self.default_model or (mode == "free" and _paid_response(body)):
                self._paid_hold.set()
                return fail(ErrorKind.PAID_API, f"{self.display_name} returned unexpected model or billing evidence")
            output, tokens = self._parse_completion(document, body)
            output = _bounded_text(output, DEFAULT_MAX_OUTPUT_BYTES, secrets=(credential,))
        except _RequestDenied as exc:
            return fail(exc.kind, str(exc), denied=not launched)
        except TimeoutError:
            return fail(ErrorKind.TIMEOUT, f"{self.display_name} request timed out", denied=not launched)
        except (OSError, http.client.HTTPException):
            kind = ErrorKind.TIMEOUT if time.monotonic() >= deadline else ErrorKind.NETWORK_ERROR
            return fail(kind, f"{self.display_name} HTTPS request failed", denied=not launched)
        except (ValueError, RuntimeError):
            return fail(ErrorKind.PROCESS_ERROR, f"{self.display_name} returned an invalid or oversized response",
                        denied=not launched)
        finally:
            self._slot.release()
        if output and on_output_chunk is not None:
            on_output_chunk("stdout", output)
        return RunResult(self.name, True, output, duration_seconds=time.monotonic() - started,
                         raw_metadata={"usage_tokens": tokens} if tokens is not None else {})
