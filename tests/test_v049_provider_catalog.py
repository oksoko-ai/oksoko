"""Offline discovery and fail-closed defaults for the extended provider catalog."""

import os
import unittest
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.provider_catalog import AccessTier, discover_provider, discover_providers
from oksoko.adapters.registry import AdapterRegistry
from oksoko.models import PermissionScope


_LOOKUP = "oksoko.adapters.provider_catalog.find_executable_on_path"
_CLI_NAMES = ("kimi", "dsh", "qwen", "gemini", "aider", "opencode")


class ProviderCatalogTests(unittest.TestCase):
    def test_documented_access_paths_are_classified_without_attesting_live_access(self):
        expected = {
            "kimi-code": {"subscription", "paid_api"},
            "deepseek": {"paid_api"},
            "qwen-code": {"local", "subscription", "paid_api"},
            "gemini-cli": {"free", "subscription", "paid_api"},
            "aider": {"local", "free", "paid_api"},
            "opencode": {"local", "free", "subscription", "paid_api"},
            "openrouter": {"free", "paid_api"},
            "gemini-api-free-tier": {"free"},
        }
        with patch(_LOOKUP, return_value=None) as lookup:
            entries = discover_providers()
        self.assertEqual([call.args[0] for call in lookup.call_args_list], list(_CLI_NAMES))
        self.assertEqual(len(entries), len(expected))
        self.assertEqual({item.descriptor.provider_id: {path.tier.value for path in item.descriptor.access_paths}
                          for item in entries}, expected)
        for item in entries:
            self.assertIsNone(item.binary_path)
            for path in item.descriptor.access_paths:
                self.assertTrue(path.credential_requirement)
                self.assertTrue(path.condition)
                self.assertTrue(path.official_docs.startswith("https://"))

    def test_path_inventory_uses_only_metadata_and_path_settings(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            executable = root / ("kimi.exe" if os.name == "nt" else "kimi")
            executable.touch(mode=0o700)
            executable.chmod(0o700)
            (root / ("aider.exe" if os.name == "nt" else "aider")).mkdir()

            def path_environment(_environment, key):
                return {"PATH": directory, "PATHEXT": ".EXE"}[key]

            denied = AssertionError("Discovery must only inspect executable metadata")
            with (
                patch.object(type(os.environ), "__getitem__", autospec=True, side_effect=path_environment),
                patch("builtins.open", side_effect=denied),
                patch("io.open", side_effect=denied),
                patch("os.open", side_effect=denied),
                patch("subprocess.Popen", side_effect=denied),
                patch("socket.socket", side_effect=denied),
            ):
                entries = {item.descriptor.provider_id: item for item in discover_providers()}
            self.assertEqual(entries["kimi-code"].binary_path, str(executable))
            self.assertIsNone(entries["aider"].binary_path)
            self.assertIsNone(entries["qwen-code"].binary_path)
            self.assertIsNone(entries["openrouter"].binary_path)
            self.assertIsNone(entries["gemini-api-free-tier"].binary_path)

    def test_lookup_failure_keeps_the_other_entries_visible(self):
        with patch(_LOOKUP, side_effect=[PermissionError(), "/fixtures/dsh", None, None, None, None]):
            kimi, deepseek, *_ = discover_providers()
        self.assertIsNone(kimi.binary_path)
        self.assertEqual(deepseek.binary_path, "/fixtures/dsh")
        with patch(_LOOKUP) as lookup, self.assertRaises(KeyError):
            discover_provider("unknown-provider")
        lookup.assert_not_called()

    def test_executable_presence_never_enables_catalog_entries(self):
        with patch(_LOOKUP, return_value="/fixtures/executable"):
            entries = discover_providers()
        for item in entries:
            with self.subTest(provider=item.descriptor.provider_id):
                self.assertIs(item.descriptor.permission_ceiling, PermissionScope.READ_ONLY)
                self.assertIs(item.descriptor.requires_zero_overage, True)
                self.assertIs(item.descriptor.allow_paid_api_fallback, False)
                self.assertIsNone(item.verified_access_tier)
                self.assertIs(item.zero_overage_verified, False)
                self.assertIs(item.execution_allowed, False)
                self.assertIs(item.automatic_routing, False)
        with self.assertRaises((TypeError, ValueError)):
            replace(entries[0], verified_access_tier=AccessTier.SUBSCRIPTION)
        with self.assertRaises((TypeError, ValueError)):
            replace(entries[0].descriptor, permission_ceiling=PermissionScope.WORKSPACE_WRITE)
        with self.assertRaises(FrozenInstanceError):
            entries[0].automatic_routing = True

    def test_registry_inventory_leaves_managed_profiles_and_routing_untouched(self):
        registry = AdapterRegistry([FakeAdapter("fake")])
        profiles = registry.profiles_map()
        enabled_names = registry.names(only_enabled=True)
        with patch(_LOOKUP, return_value="/fixtures/executable"):
            entries = registry.extended_provider_catalog()
            self.assertEqual(entries, discover_providers())
        self.assertEqual(registry.profiles_map(), profiles)
        self.assertEqual(registry.names(), ["fake"])
        self.assertEqual(registry.names(only_enabled=True), enabled_names)
        for entry in entries:
            provider_id = entry.descriptor.provider_id
            self.assertIsNone(registry.get(provider_id))
            self.assertIsNone(registry.get_profile(provider_id))
            self.assertEqual(registry.passive_routing_discovery(provider_id, Path.cwd()), (False, None, None))
