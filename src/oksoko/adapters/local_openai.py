"""Host capacity preflight for loopback Ollama and other local models."""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass
from pathlib import Path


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
