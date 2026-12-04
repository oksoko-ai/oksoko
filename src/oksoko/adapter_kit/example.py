"""Example third-party adapter fixture checked with the Oksoko adapter kit.

Run it from an installed Oksoko or a source checkout::

    python3 -m unittest -v oksoko.adapter_kit.example

Copy this file into your own adapter project as a starting point. Replace
``ExampleEchoAdapter`` with your adapter and keep ``make_adapter()`` offline:
return static discovery data, do not read credentials, and do not call a
provider.
"""

from __future__ import annotations

import unittest

from oksoko.adapter_kit import AdapterContractChecks
from oksoko.adapters.base import AdapterCapabilities, AdapterDiscovery, BaseAdapter, RunRequest, RunResult
from oksoko.models import Availability, CapabilitySupport, ErrorKind, QuotaSnapshot, utc_now_iso
from oksoko.runner import ProcessResult


class ExampleEchoAdapter(BaseAdapter):
    """Minimal fake adapter. Discovery is static and nothing is executed by the checks."""

    name = "example-echo"
    binary_name = "example-echo"
    provider_name = "example"
    adapter_version = "0.1.0"

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            headless_exec=CapabilitySupport.SUPPORTED,
            readonly_sandbox=CapabilitySupport.PARTIAL,
            worker_capable=CapabilitySupport.SUPPORTED,
        )

    def discover(self) -> AdapterDiscovery:
        return AdapterDiscovery(
            provider=self.name,
            installed=True,
            binary_path=None,
            version="0.1.0",
            authenticated=None,
            auth_method=None,
            capabilities=self.capabilities(),
            notes="Static example fixture",
        )

    def probe_quota(self) -> QuotaSnapshot:
        return QuotaSnapshot(
            provider=self.name,
            availability=Availability.UNKNOWN,
            observed_at=utc_now_iso(),
            source="example",
            confidence="unknown",
        )

    def build_command(self, request: RunRequest) -> list[str]:
        if request.effort is not None:
            self.validate_model_selection(request.model, request.effort)
        return [self.binary_name, "--headless"]

    def parse_output(self, proc: ProcessResult) -> RunResult:
        ok = proc.returncode == 0 and not (proc.timed_out or proc.canceled)
        return RunResult(
            provider=self.name,
            ok=ok,
            output_text=proc.stdout.strip(),
            error_kind=ErrorKind.NONE if ok else ErrorKind.PROCESS_ERROR,
            returncode=proc.returncode,
        )


class ExampleEchoAdapterContract(AdapterContractChecks, unittest.TestCase):
    def make_adapter(self) -> BaseAdapter:
        return ExampleEchoAdapter()


if __name__ == "__main__":
    unittest.main()
