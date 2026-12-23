from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from oksoko.adapters.context import ProviderContextError, capture_profile_install_fingerprint, verify_profile_install_fingerprint
from oksoko.adapters.install_fingerprint import (
    InstallCompatibilityCache,
    capture_install_fingerprint,
    fingerprint_digest,
    format_install_diagnostic,
)
from oksoko.models import Availability, QuotaModelType, QuotaSnapshot


class InstallCompatibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def executable(self, path: Path, content: bytes = b"#!/bin/sh\nexit 0\n") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        path.chmod(0o755)
        return path

    def fingerprint(self, profile: str, binary: Path, helpers=()):
        return capture_install_fingerprint(
            "codex", profile, binary, declared_version="1.2.3", required_helpers=helpers,
            verified_capabilities=("headless_exec",), platform="linux:test",
        )

    def test_missing_mandatory_helper_fails_closed_before_dispatch(self) -> None:
        binary = self.executable(self.root / "bin/codex")
        fingerprint = capture_profile_install_fingerprint("codex", "profile-a", binary,
                                                          required_helpers=(self.root / "bin/missing",))
        dispatches = []
        with self.assertRaises(ProviderContextError):
            verify_profile_install_fingerprint(fingerprint)
            dispatches.append("launched")
        self.assertEqual(dispatches, [])

    def test_non_executable_mandatory_helper_fails_closed_before_dispatch(self) -> None:
        binary = self.executable(self.root / "bin/codex")
        helper = self.root / "bin/codex-exec-server"
        helper.write_text("helper", encoding="utf-8")
        helper.chmod(0o644)
        fingerprint = capture_profile_install_fingerprint("codex", "profile-a", binary,
                                                          required_helpers=(helper,))
        dispatches = []
        with self.assertRaises(ProviderContextError):
            verify_profile_install_fingerprint(fingerprint)
            dispatches.append("launched")
        self.assertEqual(dispatches, [])

    def test_same_version_binary_replacement_invalidates_only_affected_profile(self) -> None:
        a = self.executable(self.root / "a/codex")
        b = self.executable(self.root / "b/codex")
        cache = InstallCompatibilityCache()
        fa, fb = self.fingerprint("a", a), self.fingerprint("b", b)
        cache.put(fa, ("headless_exec",))
        cache.put(fb, ("headless_exec",))
        a.unlink()
        self.executable(a, b"#!/bin/sh\n# changed binary contents\nexit 0\n")
        changed = self.fingerprint("a", a)
        self.assertNotEqual(fingerprint_digest(fa), fingerprint_digest(changed))
        self.assertIsNone(cache.get(changed))
        self.assertEqual(cache.get(fb), ("headless_exec",))

    def test_same_version_helper_replacement_invalidates_only_affected_profile(self) -> None:
        a = self.executable(self.root / "a/codex")
        b = self.executable(self.root / "b/codex")
        helper_a = self.executable(self.root / "a/bin/codex-exec-server", b"helper-a")
        helper_b = self.executable(self.root / "b/bin/codex-exec-server", b"helper-b")
        cache = InstallCompatibilityCache()
        fa, fb = self.fingerprint("a", a, (helper_a,)), self.fingerprint("b", b, (helper_b,))
        cache.put(fa, ("headless_exec",))
        cache.put(fb, ("headless_exec",))
        helper_a.unlink()
        self.executable(helper_a, b"replacement helper with same version")
        changed = self.fingerprint("a", a, (helper_a,))
        self.assertNotEqual(fingerprint_digest(fa), fingerprint_digest(changed))
        self.assertIsNone(cache.get(changed))
        self.assertEqual(cache.get(fb), ("headless_exec",))

    def test_unchanged_install_reuses_cached_compatibility_without_probe(self) -> None:
        binary = self.executable(self.root / "bin/codex")
        helper = self.executable(self.root / "bin/helper", b"helper")
        fingerprint = self.fingerprint("profile-a", binary, (helper,))
        cache = InstallCompatibilityCache()
        probes = []
        cache.put(fingerprint, ("headless_exec",))
        result = cache.resolve(fingerprint, lambda: probes.append(True) or ("new",))
        self.assertEqual(result, ("headless_exec",))
        self.assertEqual(probes, [])

    def test_profiles_are_isolated(self) -> None:
        binary = self.executable(self.root / "bin/codex")
        cache = InstallCompatibilityCache()
        a, b = self.fingerprint("a", binary), self.fingerprint("b", binary)
        cache.put(a, ("a-cap",))
        cache.put(b, ("b-cap",))
        self.assertIsNone(cache.get(self.fingerprint("a", self.executable(self.root / "other/codex"))))
        self.assertEqual(cache.get(b), ("b-cap",))

    def test_unknown_quota_remains_unknown(self) -> None:
        snapshot = QuotaSnapshot(provider="codex", availability=Availability.UNKNOWN, source="test",
                                 confidence="unknown", quota_model=QuotaModelType.UNKNOWN)
        self.assertEqual(snapshot.availability, Availability.UNKNOWN)
        self.assertEqual(snapshot.quota_model, QuotaModelType.UNKNOWN)

    def test_diagnostics_mask_profile_and_do_not_include_environment(self) -> None:
        binary = self.executable(self.root / "private-secret/codex")
        fingerprint = capture_install_fingerprint(
            "codex", "profile-with-secret-value", binary, declared_version="v1", platform="linux",
            required_helpers=(self.executable(self.root / "bin/helper"),),
        )
        rendered = format_install_diagnostic(fingerprint)
        self.assertNotIn("profile-with-secret-value", rendered)
        self.assertNotIn("private-secret", rendered)
        self.assertNotIn("PATH", rendered)
        self.assertNotIn("HOME", rendered)
        self.assertIn("<profile>", rendered)

    def test_cache_is_bounded_lru(self) -> None:
        cache = InstallCompatibilityCache(max_entries=2)
        binary = self.executable(self.root / "bin/codex")
        first, second, third = (self.fingerprint(profile, binary) for profile in ("one", "two", "three"))
        cache.put(first, ("one",))
        cache.put(second, ("two",))
        self.assertEqual(cache.get(first), ("one",))
        cache.put(third, ("three",))
        self.assertEqual(len(cache), 2)
        self.assertIsNone(cache.get(second))
        self.assertEqual(cache.get(first), ("one",))


if __name__ == "__main__":
    unittest.main()
