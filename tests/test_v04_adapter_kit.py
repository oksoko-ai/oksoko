"""The shipped third-party adapter compatibility kit (oksoko.adapter_kit)."""

from __future__ import annotations

import ast
import io
import unittest
from pathlib import Path

from oksoko.adapter_kit import AdapterContractChecks, FailingDiscoveryFixture
from oksoko.adapter_kit import example
from oksoko.adapter_kit.example import ExampleEchoAdapter
from oksoko.adapters.base import AdapterDiscovery
from oksoko.adapters.registry import AdapterContractError, AdapterRegistry
from oksoko.security import SecurityError

SOURCE = Path(__file__).resolve().parents[1] / "src" / "oksoko"
ADAPTER_SDK_DOC = Path(__file__).resolve().parents[1] / "docs" / "ADAPTER_SDK.md"


def run_kit(adapter_factory) -> unittest.TestResult:
    case = type("KitUnderTest", (AdapterContractChecks, unittest.TestCase),
                {"make_adapter": lambda self: adapter_factory()})
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(case)
    return unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)


def failed_tests(result: unittest.TestResult) -> set[str]:
    return {test.id().rsplit(".", 1)[-1] for test, _ in result.failures + result.errors}


class CountingAdapter(ExampleEchoAdapter):
    """Counts every discovery or execution call so refusals can be proven to come first."""

    def __init__(self) -> None:
        self.calls = 0

    def discover(self) -> AdapterDiscovery:
        self.calls += 1
        return super().discover()

    def build_command(self, request):
        self.calls += 1
        return super().build_command(request)


class FutureMajorAdapter(ExampleEchoAdapter):
    name = "future-major"
    contract_version = "2.0"


class BrokenDiscoveryAdapter(ExampleEchoAdapter):
    name = "broken-discovery"

    def discover(self) -> AdapterDiscovery:
        raise RuntimeError("discovery exploded")


class TestShippedAdapterKit(unittest.TestCase):
    def test_compatible_example_fixture_passes_every_check(self) -> None:
        result = run_kit(ExampleEchoAdapter)
        self.assertTrue(result.wasSuccessful(), result.failures + result.errors)
        self.assertEqual(result.testsRun, 7)

    def test_shipped_example_case_runs_under_unittest(self) -> None:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(example.ExampleEchoAdapterContract)
        result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
        self.assertTrue(result.wasSuccessful(), result.failures + result.errors)

    def test_incompatible_major_is_blocked_before_execution(self) -> None:
        adapter = FutureMajorAdapter()
        registry = AdapterRegistry()
        with self.assertRaises(AdapterContractError):
            registry.register(adapter, opt_in_approved=True)
        self.assertEqual(registry.names(), [])
        # The kit reports the declared-version mismatch for the author.
        self.assertIn("test_contract_declared_versions_are_compatible", failed_tests(run_kit(FutureMajorAdapter)))

    def test_missing_external_opt_in_is_blocked_before_execution(self) -> None:
        adapter = CountingAdapter()
        registry = AdapterRegistry()
        with self.assertRaises(SecurityError):
            registry.register(adapter)
        self.assertEqual(registry.names(), [])
        self.assertEqual(adapter.calls, 0)

    def test_failing_discovery_fixture_does_not_disable_independent_fixture(self) -> None:
        registry = AdapterRegistry()
        registry.register(FailingDiscoveryFixture(), opt_in_approved=True)
        registry.register(ExampleEchoAdapter(), opt_in_approved=True)
        self.assertIn("(isolated)", registry.safe_discover(FailingDiscoveryFixture.name).notes)
        self.assertTrue(registry.is_enabled("example-echo"))
        self.assertTrue(registry.validate_adapter("example-echo")["valid"])

    def test_kit_reports_a_broken_discovery_adapter(self) -> None:
        failed = failed_tests(run_kit(BrokenDiscoveryAdapter))
        self.assertIn("test_contract_discovery_passes_registry_validation", failed)
        self.assertIn("test_contract_failing_neighbour_does_not_disable_adapter", failed)
        self.assertNotIn("test_contract_missing_opt_in_is_blocked_before_execution", failed)

    def test_runtime_never_imports_the_kit(self) -> None:
        kit_dir = SOURCE / "adapter_kit"
        for path in SOURCE.rglob("*.py"):
            if kit_dir in path.parents or path == SOURCE / "sdk_compliance.py":
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module] + [f"{node.module}.{alias.name}" for alias in node.names]
                for name in names:
                    self.assertFalse(name.startswith("oksoko.adapter_kit"), f"{path} imports {name}")

    def test_kit_imports_only_stdlib_and_oksoko(self) -> None:
        allowed = {"__future__", "typing", "unittest", "oksoko"}
        for path in (SOURCE / "adapter_kit").glob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    roots = {alias.name.split(".")[0] for alias in node.names}
                elif isinstance(node, ast.ImportFrom):
                    roots = {(node.module or "").split(".")[0]}
                else:
                    continue
                self.assertLessEqual(roots, allowed, path)

    def test_sdk_guide_documents_installed_usage(self) -> None:
        text = ADAPTER_SDK_DOC.read_text(encoding="utf-8")
        self.assertIn("python3 -m unittest -v oksoko.adapter_kit.example", text)
        self.assertIn("from oksoko.adapter_kit import AdapterContractChecks", text)


if __name__ == "__main__":
    unittest.main()
