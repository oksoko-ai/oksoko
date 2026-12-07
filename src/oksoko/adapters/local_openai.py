"""Discover loopback Ollama models and check local model capacity."""

from __future__ import annotations

import http.client
import json
import math
import os
import re
import socket
import threading
import time
from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from oksoko.security import redact_secrets


_GIB = 1024 ** 3
_PROC_MEMINFO = Path("/proc/meminfo")


def host_ram_bytes() -> int | None:
    """Prefer available RAM, using physical RAM as an upper bound when necessary."""
    try:
        fields = dict(re.findall(r"^(MemAvailable|MemTotal):\s+([0-9]+) kB$",
                                 _PROC_MEMINFO.read_text(encoding="ascii"), re.MULTILINE))
        if fields:
            return int(fields.get("MemAvailable", fields.get("MemTotal", "0"))) * 1024
    except (OSError, ValueError):
        pass
    if os.name == "posix":
        for key in ("SC_AVPHYS_PAGES", "SC_PHYS_PAGES"):
            try:
                pages, page_size = os.sysconf(key), os.sysconf("SC_PAGE_SIZE")
                if pages >= 0 and page_size > 0:
                    return pages * page_size
            except (AttributeError, OSError, ValueError):
                continue
    return None


@dataclass(frozen=True)
class LocalModelLimits:
    max_concurrent_requests: int
    max_model_memory_gb: float | None
    model_memory_gb: float | None

    @classmethod
    def from_settings(
        cls, *, max_concurrency: int | None = None, max_concurrent_requests: int | None = None,
        max_model_memory_gb: float | None = None, model_memory_gb: float | None = None,
    ) -> LocalModelLimits:
        for name, value in (("max_concurrency", max_concurrency),
                            ("max_concurrent_requests", max_concurrent_requests)):
            if value is not None and (type(value) is not int or not 1 <= value <= 1024):
                raise ValueError(f"Local adapter {name} must be between 1 and 1024")
        if (max_concurrency is not None and max_concurrent_requests is not None
                and max_concurrency != max_concurrent_requests):
            raise ValueError("Local adapter concurrency settings disagree")
        for name, value in (("max_model_memory_gb", max_model_memory_gb), ("model_memory_gb", model_memory_gb)):
            if value is not None and (type(value) not in (int, float) or value <= 0
                                      or (type(value) is float and not math.isfinite(value))):
                raise ValueError(f"Local adapter {name} must be a positive, finite number")
        return cls(max_concurrent_requests or max_concurrency or 1, max_model_memory_gb, model_memory_gb)

    def memory_denial(self) -> str | None:
        """Use the configured estimate, or reserve the full configured model budget."""
        maximum = self.max_model_memory_gb
        estimate = self.model_memory_gb
        if maximum is not None and estimate is not None and estimate > maximum:
            return "Local model memory estimate exceeds max_model_memory_gb"
        required = estimate if estimate is not None else maximum
        if required is not None and (available := host_ram_bytes()) is not None and required > available / _GIB:
            return "Insufficient host RAM for the configured local model memory budget"
        return None


DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
OLLAMA_TIMEOUT_SECONDS = 2.0
OLLAMA_MAX_RESPONSE_BYTES = 256 * 1024


def is_ollama_cloud_model(name: str) -> bool:
    return bool(re.search(r"(?:-cloud|:cloud)(?:$|:)", name, re.IGNORECASE))


class OllamaDiscoveryError(ValueError):
    """Ollama discovery failed without exposing the URL or response body."""


@dataclass(frozen=True)
class OllamaModel:
    name: str
    size_bytes: int | None
    estimated_memory_gb: float | None
    fits_ram: bool | None


def ollama_origin(base_url: str) -> str:
    """Validate a direct Ollama endpoint and pin localhost without DNS or proxies."""
    match = re.fullmatch(
        r"http://(127\.0\.0\.1|localhost|\[::1\])(?::([0-9]{1,5}))?(?:/v1)?/?",
        base_url if isinstance(base_url, str) else "", re.IGNORECASE,
    )
    if match is None or (match[2] is not None and not 1 <= int(match[2]) <= 65535):
        raise OllamaDiscoveryError("Expected a loopback Ollama HTTP URL without credentials")
    host = "127.0.0.1" if match[1].lower() == "localhost" else match[1]
    return f"http://{host}:{int(match[2]) if match[2] else 80}"


@contextmanager
def _open_ollama(url: str, *, timeout: float):
    target = urlsplit(url)
    deadline = time.monotonic() + timeout
    with closing(http.client.HTTPConnection(target.hostname, target.port, timeout=timeout)) as conn:
        conn.connect()
        peer = conn.sock
        assert peer is not None

        def interrupt() -> None:
            try:
                peer.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        # Socket idle timeouts alone allow slow headers or chunked bodies to
        # keep the handler alive indefinitely.
        timer = threading.Timer(max(0, deadline - time.monotonic()), interrupt)
        timer.daemon = True
        timer.start()
        try:
            conn.request("GET", target.path, headers={"Accept": "application/json", "Connection": "close"})
            with conn.getresponse() as response:
                yield response
        finally:
            timer.cancel()


def discover_ollama_models(
    base_url: str = DEFAULT_OLLAMA_URL, *,
    max_model_memory_gb: float | None = None,
    opener: Callable | None = None,
    ram_reader: Callable[[], int | None] | None = None,
    timeout_seconds: float = OLLAMA_TIMEOUT_SECONDS,
    max_response_bytes: int = OLLAMA_MAX_RESPONSE_BYTES,
) -> list[OllamaModel]:
    """List local models. An unknown size or RAM budget produces an unknown fit.

    An injected opener accepts a pinned URL and a timeout keyword and returns
    a context manager for a response with HTTP status and a bounded read.
    """
    origin = ollama_origin(base_url)
    maximum = LocalModelLimits.from_settings(max_model_memory_gb=max_model_memory_gb).max_model_memory_gb
    if (type(timeout_seconds) not in (int, float) or not 0 < timeout_seconds <= OLLAMA_TIMEOUT_SECONDS
            or type(max_response_bytes) is not int or not 0 < max_response_bytes <= OLLAMA_MAX_RESPONSE_BYTES):
        raise ValueError("Invalid Ollama discovery limits")
    deadline = time.monotonic() + timeout_seconds
    open_response = opener if opener is not None else _open_ollama
    for path, key in (("/api/tags", "models"), ("/v1/models", "data")):
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            with open_response(origin + path, timeout=remaining) as response:
                if path == "/api/tags" and response.status in (404, 405, 501):
                    continue
                if response.status != 200:
                    raise OllamaDiscoveryError("Ollama model listing refused the request")
                body = response.read(max_response_bytes + 1)
            if time.monotonic() >= deadline:
                raise TimeoutError
            if len(body) > max_response_bytes:
                raise OllamaDiscoveryError("Ollama model listing exceeds its byte limit")
        except (OSError, http.client.HTTPException):
            raise OllamaDiscoveryError("Ollama model listing is unavailable") from None
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            raise OllamaDiscoveryError("Invalid Ollama model listing") from None
        rows = data.get(key) if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise OllamaDiscoveryError("Invalid Ollama model listing")
        break
    else:
        raise OllamaDiscoveryError("Ollama model listing is unavailable")

    available = (ram_reader or host_ram_bytes)()
    seen: dict[str, OllamaModel] = {}
    remote_names = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = (row.get("name") or row.get("model")) if key == "models" else row.get("id")
        if (not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9._:/-]{0,255}", name)
                or "//" in name or redact_secrets(name) != name):
            continue
        if (is_ollama_cloud_model(name) or any(row.get(flag) for flag in ("remote_host", "remote_model"))
                or any(isinstance(alias, str) and is_ollama_cloud_model(alias)
                       for alias in (row.get("name"), row.get("model")))):
            remote_names.add(name)
            continue
        size = row.get("size")
        if type(size) is not int or not 0 < size <= 2**63 - 1:
            size = None
        estimate = size / _GIB if size is not None else None
        fits = None
        if estimate is not None:
            over_budget = maximum is not None and estimate > maximum
            if over_budget:
                fits = False
            elif available is not None:
                fits = size <= available
        item = OllamaModel(name, size, estimate, fits)
        previous = seen.get(name)
        if previous is None or (size or 0) > (previous.size_bytes or 0):
            seen[name] = item
    return [seen[name] for name in sorted(seen.keys() - remote_names)]
