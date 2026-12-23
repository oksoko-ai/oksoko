"""Offline Windows regressions for registering and inspecting Codex profiles."""

from __future__ import annotations

import ctypes
import io
import json
import os
import stat
import struct
import subprocess
import tempfile
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from oksoko import _windows, auth_profiles
from oksoko.adapters import context
from oksoko.auth_profiles import AuthProfileError, AuthProfileSpec, validate_config_root
from oksoko.cli import main
from oksoko.platform import UnsafePathError, WindowsPlatform


class WindowsProfileRootTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.home / ".codex-alt"
        self.root.mkdir()
        self.spec = AuthProfileSpec("codex-alt", "codex", str(self.root))
        metadata = list(self.root.stat())
        metadata[0] = stat.S_IFDIR | 0o777
        metadata[4] = -1
        platform = WindowsPlatform()
        self.lstat = self.enterContext(patch.object(platform, "lstat", return_value=os.stat_result(metadata)))
        self.acl = self.enterContext(patch.object(platform, "verified_acl", return_value=b"verified"))
        self.enterContext(patch.object(auth_profiles, "get_platform", return_value=platform))
        self.enterContext(patch.object(auth_profiles, "os", SimpleNamespace(name="nt", path=os.path, getuid=lambda: 1)))

    def test_profile_add_validation_uses_acl_instead_of_mode_or_uid(self):
        self.assertEqual(validate_config_root(self.spec, home=self.home), self.root)
        self.acl.assert_called_once_with(self.root)

    def test_profile_root_rejects_unsafe_acl(self):
        self.acl.side_effect = UnsafePathError("unverified owner")
        with self.assertRaisesRegex(AuthProfileError, "unsafe Windows owner or ACL"):
            validate_config_root(self.spec, home=self.home)

    def test_profile_root_checks_original_path_for_reparse_points(self):
        self.lstat.side_effect = UnsafePathError("Windows reparse point")
        with patch.object(Path, "resolve", side_effect=AssertionError("resolve followed a reparse point")):
            with self.assertRaisesRegex(AuthProfileError, "reparse point"):
                validate_config_root(self.spec, home=self.home)
        self.lstat.assert_called_once_with(self.root)
        self.acl.assert_not_called()


class WindowsSandboxAclTests(unittest.TestCase):
    READ_EXECUTE = 0x001200A9  # FILE_GENERIC_READ | FILE_GENERIC_EXECUTE
    OWNER = struct.pack("<BB6sI", 1, 1, b"\x00\x00\x00\x00\x00\x05", 1000)
    SANDBOX = OWNER[:-4] + struct.pack("<I", 1001)
    UNKNOWN = OWNER[:-4] + struct.pack("<I", 1002)
    SYSTEM = OWNER[:-4] + struct.pack("<I", 18)

    def check_acl(self, sid, mask, *, ancestor=False, private=True, directory=True,
                  resolved_domain="TESTHOST", sid_type=4, owner=None, system=False):
        ace = struct.pack("<BBHI", 0, 0, 8 + len(sid), mask) + sid
        acl = ctypes.create_string_buffer(struct.pack("<BBHHH", 2, 0, 8 + len(ace), 1, 0) + ace)
        file_owner = ctypes.create_string_buffer(owner or self.OWNER)
        token_owner = ctypes.create_string_buffer(self.OWNER)

        def security_info(_handle, _kind, _requested, owner_out, _group, dacl_out, _sacl, descriptor_out):
            owner_out._obj.value = ctypes.addressof(file_owner)
            dacl_out._obj.value = descriptor_out._obj.value = ctypes.addressof(acl)
            return 0

        def equal_sid(left, right):
            return ctypes.string_at(left, len(self.OWNER)) == ctypes.string_at(right, len(self.OWNER))

        def get_ace(dacl, _index, out):
            out._obj.value = dacl.value + 8
            return True

        def computer_name(buffer, _size):
            buffer.value = "TESTHOST"
            return True

        def lookup(system, name, sid_out, _sid_size, domain, _domain_size, use):
            self.assertIsNone(system)
            self.assertEqual(name, r"TESTHOST\CodexSandboxUsers")
            sid_out.raw = self.SANDBOX
            domain.value = resolved_domain
            use._obj.value = sid_type
            return True

        trusted = [token_owner]
        # Match _trusted_sids: LocalSystem is a trusted principal but not a private-state owner.
        machine = [token_owner, ctypes.create_string_buffer(self.SYSTEM)] if system else trusted
        security = {
            "GetSecurityInfo": security_info, "EqualSid": equal_sid, "GetAce": get_ace,
            "LookupAccountNameW": lookup,
        }
        kernel = {"GetComputerNameW": computer_name, "LocalFree": lambda _descriptor: None}
        with (
            patch.object(
                _windows,
                "_trusted_sids",
                side_effect=lambda *, shared_directory=False: nullcontext(
                    (machine if shared_directory else trusted, machine, machine, machine),
                ),
            ),
            patch.object(_windows, "_security_api", side_effect=lambda name, *_args: security[name]),
            patch.object(_windows, "kernel", side_effect=lambda name, *_args: kernel[name]),
            patch.object(_windows, "_sid_string", return_value="S-1-5-21-1002"),
        ):
            self.assertEqual(_windows._private_acl(
                1, ancestor=ancestor, private=private, directory=directory,
            ), ace)

    def test_read_execute_sandbox_ace_is_accepted_for_directories_and_shared_files(self):
        self.check_acl(self.SANDBOX, self.READ_EXECUTE)
        self.check_acl(self.SANDBOX, self.READ_EXECUTE, ancestor=True)
        self.check_acl(self.SANDBOX, self.READ_EXECUTE, directory=False, private=False)

    def test_sandbox_write_delete_and_ownership_grants_are_rejected(self):
        for options in ({}, {"ancestor": True}, {"directory": False, "private": False}):
            for right in (0x2, 0x4, 0x10, 0x40, 0x100, 0x10000, 0x40000, 0x80000, 0x10000000, 0x40000000):
                with self.subTest(options=options, right=hex(right)), self.assertRaises(UnsafePathError):
                    self.check_acl(self.SANDBOX, self.READ_EXECUTE | right, **options)

    def test_system_owned_shared_directory_is_accepted_without_relaxing_other_checks(self):
        shared = {"private": False, "system": True}
        self.check_acl(self.OWNER, 0x001F01FF, owner=self.SYSTEM, **shared)
        self.check_acl(self.SANDBOX, self.READ_EXECUTE, owner=self.SYSTEM, **shared)
        for options in ({"private": True}, {"directory": False}, {"directory": False, "private": True}):
            with self.subTest(options=options), self.assertRaisesRegex(UnsafePathError, "unverified owner"):
                self.check_acl(self.OWNER, 0x001F01FF, owner=self.SYSTEM, **{**shared, **options})
        with self.assertRaisesRegex(UnsafePathError, "unverified owner"):
            self.check_acl(self.OWNER, 0x001F01FF, owner=self.UNKNOWN, **shared)
        with self.assertRaisesRegex(UnsafePathError, "unverified principal"):
            self.check_acl(self.UNKNOWN, self.READ_EXECUTE | 0x2, owner=self.SYSTEM, **shared)

    def test_private_files_and_unknown_principals_keep_existing_protection(self):
        for sid, options in (
            (self.SANDBOX, {"directory": False}),
            (self.UNKNOWN, {}),
            (self.SANDBOX, {"resolved_domain": "OTHERDOMAIN"}),
            (self.SANDBOX, {"sid_type": 1}),
        ):
            with self.subTest(options=options, sid=sid), self.assertRaisesRegex(UnsafePathError, "unverified principal"):
                self.check_acl(sid, self.READ_EXECUTE, **options)
        with self.assertRaisesRegex(UnsafePathError, "unverified owner"):
            self.check_acl(self.SANDBOX, self.READ_EXECUTE, owner=self.UNKNOWN)
        with self.assertRaisesRegex(UnsafePathError, "unverified principal"):
            self.check_acl(self.UNKNOWN, self.READ_EXECUTE | 0x2, directory=False, private=False)


class WindowsSettingsReadTests(unittest.TestCase):
    def test_only_nonsecret_settings_request_shared_acl_checks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            platform = WindowsPlatform()
            with (
                patch.object(context, "os", SimpleNamespace(name="nt", O_RDONLY=os.O_RDONLY,
                                                            fdopen=os.fdopen, fstat=os.fstat)),
                patch.object(context, "get_platform", return_value=platform),
                patch.object(platform, "open_nofollow", side_effect=lambda path, flags, **_kw: os.open(path, flags)) as open_file,
            ):
                for name, private in (("config.toml", False), ("settings.json", False), (".mcp.json", False),
                                      ("auth.json", True), (".credentials.json", True), (".claude.json", True)):
                    with self.subTest(name=name):
                        path = root / name
                        path.write_bytes(b"{}")
                        self.assertEqual(context._read_regular_bytes(path), b"{}")
                        open_file.assert_called_with(path, os.O_RDONLY, nonblocking=True, private=private)


@unittest.skipUnless(os.name == "nt", "requires native Windows ACLs")
class NativeWindowsIssue16Tests(unittest.TestCase):
    def setUp(self):
        self.home = Path.home().resolve()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(
            prefix="oksoko-issue16-", dir=self.home, ignore_cleanup_errors=True,
        )))

    def test_profile_add_accepts_a_normal_user_profile_directory(self):
        profile = self.root / ".codex-alt"
        profile.mkdir()
        state_home = self.root / "state"
        WindowsPlatform().ensure_private_directory(state_home)
        with (
            patch.dict(os.environ, {"OKSOKO_HOME": str(state_home)}),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            result = main(["--json", "agents", "profile-add", "codex-alt", "--provider", "codex",
                           "--config-root", str(profile), "--confirm"])
        self.assertEqual(result, 0, stderr.getvalue())
        self.assertEqual(Path(json.loads(stdout.getvalue())["config_root"]), profile)

    def grant(self, path, sid, rights):
        icacls = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
        result = subprocess.run([str(icacls), str(path), "/grant:r", f"*{sid}:{rights}"],
                                capture_output=True, shell=False, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_settings_allow_shared_reads_but_reject_shared_writes(self):
        path = self.root / "config.toml"
        path.write_bytes(b'model = "example"')
        self.grant(path, "S-1-5-32-545", "RX")  # BUILTIN\Users
        self.assertEqual(context._read_regular_bytes(path), b'model = "example"')
        self.grant(path, "S-1-5-32-545", "M")
        with self.assertRaisesRegex(UnsafePathError, "unverified principal"):
            context._read_regular_bytes(path)

    def test_real_sandbox_group_if_installed(self):
        sid = _windows._codex_sandbox_sid()
        if sid is None:
            self.skipTest("CodexSandboxUsers is absent from this machine")
        sandbox = _windows._sid_string(ctypes.addressof(sid))
        spec = AuthProfileSpec("codex-alt", "codex", str(self.root))
        self.grant(self.root, sandbox, "RX")
        self.assertEqual(validate_config_root(spec, home=self.home), self.root)
        self.grant(self.root, sandbox, "M")
        with self.assertRaisesRegex(AuthProfileError, "unsafe Windows owner or ACL"):
            validate_config_root(spec, home=self.home)
