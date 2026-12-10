"""Regression tests for the independent source audit of v0.6.5."""

from __future__ import annotations

import errno
import os
import subprocess
import sys
import tempfile
import types
import unittest
import warnings
from pathlib import Path
from unittest import mock

from oksoko.adapter_kit import FailingDiscoveryFixture
from oksoko.adapters.base import AdapterCapabilities, AdapterDiscovery
from oksoko.adapters.context import ProviderContextError
from oksoko.adapters.registry import AdapterRegistry
from oksoko.git_utils import GitError, GitTimeoutError, _run_git, _windows_delivery_path, inspect_git
from oksoko.platform import LinuxPlatformAdapter, PlatformUnsupportedError, is_reserved_windows_name
from oksoko.windows_services import _windows_path


class _FcntlWithoutSealConstants(types.ModuleType):
    """Real ``fcntl.fcntl`` behind a module object that lacks the sealing constants."""

    def __init__(self, real) -> None:
        super().__init__("fcntl")
        self.fcntl = real.fcntl


@unittest.skipUnless(
    sys.platform.startswith("linux") and hasattr(os, "memfd_create"), "memfd sealing requires Linux"
)
class ExecutableSealingTests(unittest.TestCase):
    def memfd(self) -> int:
        fd = os.memfd_create("oksoko-seal-test", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        self.addCleanup(os.close, fd)
        os.write(fd, b"#!/bin/sh\n")
        return fd

    def assertSealed(self, fd: int) -> None:
        with self.assertRaises(OSError) as raised:
            os.write(fd, b"tamper")
        self.assertIn(raised.exception.errno, (errno.EPERM, errno.EACCES))
        with self.assertRaises(OSError):
            os.ftruncate(fd, 0)

    def test_sealing_works_with_the_python_fcntl_constants(self) -> None:
        fd = self.memfd()
        LinuxPlatformAdapter().seal_executable_fd(fd)
        self.assertSealed(fd)

    def test_sealing_does_not_depend_on_python_exposing_the_constants(self) -> None:
        import fcntl

        fd = self.memfd()
        with mock.patch.dict(sys.modules, {"fcntl": _FcntlWithoutSealConstants(fcntl)}):
            self.assertFalse(hasattr(sys.modules["fcntl"], "F_ADD_SEALS"))
            LinuxPlatformAdapter().seal_executable_fd(fd)
        self.assertSealed(fd)

    def test_unsealable_descriptor_is_reported_as_platform_unsupported(self) -> None:
        read_end, write_end = os.pipe()
        self.addCleanup(os.close, read_end)
        self.addCleanup(os.close, write_end)
        with self.assertRaises(PlatformUnsupportedError):
            LinuxPlatformAdapter().seal_executable_fd(read_end)

    def test_partial_sealing_is_rejected(self) -> None:
        import fcntl

        fd = self.memfd()
        real = fcntl.fcntl
        add_seals = getattr(fcntl, "F_ADD_SEALS", 1033)

        def silently_drop_the_write_seal(descriptor, command, argument=0):
            if command == add_seals:
                argument &= ~getattr(fcntl, "F_SEAL_WRITE", 0x8)
            return real(descriptor, command, argument)

        with mock.patch.object(fcntl, "fcntl", silently_drop_the_write_seal):
            with self.assertRaises(PlatformUnsupportedError):
                LinuxPlatformAdapter().seal_executable_fd(fd)


class _ScriptedDiscovery(FailingDiscoveryFixture):
    """Discovery fixture that raises the scripted errors in order, then reports a healthy install."""

    name = "scripted-discovery"
    binary_name = "scripted-discovery"

    def __init__(self, *errors: Exception) -> None:
        super().__init__()
        self.errors = list(errors)
        self.calls = 0

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities()

    def discover(self) -> AdapterDiscovery:
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return AdapterDiscovery(
            provider=self.name, installed=True, binary_path="/usr/bin/scripted", version="1", authenticated=True,
            auth_method="fixture", capabilities=AdapterCapabilities(), healthy=True,
        )


CHANGED = "Provider configuration or executable changed before launch"


class FirstRunDiscoveryTests(unittest.TestCase):
    def discover(self, *errors: Exception):
        adapter = _ScriptedDiscovery(*errors)
        registry = AdapterRegistry()
        registry.register(adapter, opt_in_approved=True)
        return adapter, registry.safe_discover(adapter.name)

    def test_one_self_inflicted_first_run_change_does_not_hide_an_installed_provider(self) -> None:
        adapter, found = self.discover(ProviderContextError(CHANGED))
        self.assertTrue(found.installed)
        self.assertTrue(found.healthy)
        self.assertEqual(adapter.calls, 2)

    def test_a_change_that_persists_is_still_reported_after_one_retry(self) -> None:
        adapter, found = self.discover(ProviderContextError(CHANGED), ProviderContextError(CHANGED))
        self.assertFalse(found.installed)
        self.assertFalse(found.healthy)
        self.assertIn(CHANGED, found.notes)
        self.assertEqual(adapter.calls, 2)

    def test_other_context_errors_are_not_retried(self) -> None:
        adapter, found = self.discover(ProviderContextError("Provider settings are not trusted"))
        self.assertFalse(found.installed)
        self.assertIn("not trusted", found.notes)
        self.assertEqual(adapter.calls, 1)

    def test_unexpected_faults_are_still_isolated_without_a_retry(self) -> None:
        adapter, found = self.discover(RuntimeError("boom"))
        self.assertFalse(found.installed)
        self.assertIn("(isolated)", found.notes)
        self.assertEqual(adapter.calls, 1)


class GitTimeoutTests(unittest.TestCase):
    def slow_git(self, *args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs.get("timeout", 0))

    def test_a_git_timeout_uses_the_git_error_contract(self) -> None:
        with tempfile.TemporaryDirectory() as root, mock.patch("oksoko.git_utils.subprocess.run", self.slow_git):
            with self.assertRaises(GitTimeoutError) as raised:
                _run_git(["status", "--porcelain"], Path(root))
        self.assertIn("timed out", str(raised.exception))
        self.assertIn("status", str(raised.exception))

    def test_inspecting_a_slow_checkout_reports_git_error_not_a_raw_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as root, mock.patch("oksoko.git_utils.subprocess.run", self.slow_git):
            # The timeout must not be mistaken for "not a Git repository".
            with self.assertRaises(GitTimeoutError):
                inspect_git(Path(root))


class ReservedWindowsNameTests(unittest.TestCase):
    """The reserved-name check must work on every host and must not use the pathlib method removed in 3.15."""

    RESERVED = ("nul", "NUL", "Nul.txt", "con", "prn", "aux", "com1", "COM9", "lpt1", "LPT9", "COM1.log")
    ORDINARY = ("config", "console", "abc", "com10", "lpt10", "foo.txt", "readme")

    def test_reserved_device_names_are_detected(self) -> None:
        for name in self.RESERVED:
            with self.subTest(name=name):
                self.assertTrue(is_reserved_windows_name(name))

    def test_ordinary_names_are_not_reserved(self) -> None:
        for name in self.ORDINARY:
            with self.subTest(name=name):
                self.assertFalse(is_reserved_windows_name(name))

    def test_validators_reject_reserved_names_without_deprecation_warnings(self) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            with self.assertRaises(GitError):
                _windows_delivery_path("docs/nul.txt")
            self.assertEqual(_windows_delivery_path("docs/readme.txt").as_posix(), "docs/readme.txt")
            with self.assertRaises(ValueError):
                _windows_path("C:\\tools\\nul.exe", ".exe")
            self.assertEqual(str(_windows_path("C:\\tools\\run.exe", ".exe")), "C:\\tools\\run.exe")


if __name__ == "__main__":
    unittest.main()
