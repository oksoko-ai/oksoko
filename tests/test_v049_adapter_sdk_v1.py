"""Deterministic offline tests for Adapter SDK 1.0 verify_adapter_contract."""

import socket
import subprocess
import unittest
from dataclasses import replace
from unittest.mock import patch

from oksoko.adapter_kit import (
    ADAPTER_SDK_VERSION,
    AdapterContractReport,
    verify_adapter_contract,
)
from oksoko.adapter_kit.example import ExampleEchoAdapter
from oksoko.adapters.base import AdapterManifest


class _Boom(Exception):
    pass


class IsolatedAdapter(ExampleEchoAdapter):
    name = "sdk-isolated"

    def manifest(self):
        return replace(super().manifest(), declared_permissions=("subprocess", "network"),
                       requires_process_isolation=True)


class NetworkInProcessAdapter(ExampleEchoAdapter):
    name = "sdk-network-inprocess"

    def manifest(self):
        return replace(super().manifest(), declared_permissions=("subprocess", "network"))


class UnknownPermissionAdapter(ExampleEchoAdapter):
    name = "sdk-unknown-permission"

    def manifest(self):
        return replace(super().manifest(), declared_permissions=("root",))


class RaisingDiscoveryAdapter(ExampleEchoAdapter):
    name = "sdk-raising-discovery"

    def discover(self):
        raise _Boom("discovery failure ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8")


class RaisingManifestAdapter(ExampleEchoAdapter):
    name = "sdk-raising-manifest"

    def manifest(self) -> AdapterManifest:
        raise _Boom("manifest failure")


class ForbiddenCallsAdapter(ExampleEchoAdapter):
    name = "sdk-forbidden-calls"

    def build_command(self, request):
        raise AssertionError("build_command must never be called")

    def parse_output(self, proc):
        raise AssertionError("parse_output must never be called")

    def execute(self, *args, **kwargs):
        raise AssertionError("execute must never be called")


class AdapterSdkVerifierTests(unittest.TestCase):
    def test_sdk_version_constant(self):
        self.assertEqual(ADAPTER_SDK_VERSION, "1.0")

    def test_compliant_adapter_passes_all_checks(self):
        report = verify_adapter_contract(ExampleEchoAdapter())
        self.assertIsInstance(report, AdapterContractReport)
        self.assertTrue(report.ok, report.failures)
        self.assertEqual(report.sdk_version, "1.0")
        self.assertEqual(report.adapter_name, "example-echo")
        names = [n for n, _, _ in report.checks]
        for expected in ("sdk_version", "permission_ceiling", "isolation_requirement", "opt_in_required",
                         "incompatible_major_refused", "capabilities", "discovery", "failure_isolation"):
            self.assertIn(expected, names)
        self.assertTrue(report.to_dict()["ok"])

    def test_wrong_contract_version_reports_without_raising(self):
        adapter = ExampleEchoAdapter()
        adapter.contract_version = "2.0"
        report = verify_adapter_contract(adapter)
        self.assertFalse(report.ok)
        self.assertEqual(report.failures, ("sdk_version",))

    def test_permission_ceiling_and_unknown_permissions(self):
        report = verify_adapter_contract(ExampleEchoAdapter(), permission_ceiling={"subprocess"})
        self.assertEqual(report.failures, ("permission_ceiling",))
        self.assertIn("permission_ceiling", verify_adapter_contract(UnknownPermissionAdapter()).failures)

    def test_in_process_network_adapter_needs_isolation(self):
        self.assertIn("isolation_requirement", verify_adapter_contract(NetworkInProcessAdapter()).failures)

    def test_process_isolated_adapter_is_refused_in_process_and_passes(self):
        report = verify_adapter_contract(IsolatedAdapter())
        self.assertTrue(report.ok, report.failures)
        self.assertIn("isolation_enforced", [n for n, _, _ in report.checks])

    def test_raising_discovery_is_reported_not_raised_and_secret_redacted(self):
        report = verify_adapter_contract(RaisingDiscoveryAdapter())
        self.assertFalse(report.ok)
        self.assertIn("discovery", report.failures)
        self.assertNotIn("ghp_", repr(report))

    def test_raising_manifest_is_reported_not_raised(self):
        report = verify_adapter_contract(RaisingManifestAdapter())
        self.assertEqual(report.failures, ("manifest",))

    def test_non_adapter_objects_never_raise(self):
        for obj in (object(), None, 42):
            report = verify_adapter_contract(obj)  # type: ignore[arg-type]
            self.assertFalse(report.ok)
        fake = type("Fake", (), {"contract_version": "1.0", "name": "fake"})()
        self.assertEqual(verify_adapter_contract(fake).failures, ("identity",))  # type: ignore[arg-type]

    def test_no_processes_network_or_execution_and_adapter_is_restored(self):
        adapter = ForbiddenCallsAdapter()
        before = dict(adapter.__dict__)
        with patch.object(subprocess, "Popen", side_effect=AssertionError("process started")), \
                patch.object(socket.socket, "connect", side_effect=AssertionError("network used")):
            report = verify_adapter_contract(adapter)
        self.assertTrue(report.ok, report.failures)
        self.assertEqual(adapter.__dict__, before)
        self.assertEqual(adapter.contract_version, "1.0")

    def test_verifier_is_deterministic(self):
        self.assertEqual(verify_adapter_contract(ExampleEchoAdapter()), verify_adapter_contract(ExampleEchoAdapter()))


if __name__ == "__main__":
    unittest.main()
