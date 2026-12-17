"""Offline deterministic tests for the fail-closed OpenCode CLI adapter."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters import AdapterRegistry, OpenCodeAccess, OpenCodeAdapter, RunRequest, default_registry
from oksoko.adapters.opencode import OpenCodeRunCapabilities
from oksoko.models import ErrorKind, PermissionScope
from oksoko.runner import ProcessResult
from oksoko.security import SecurityError


class _FakeRunner:
    def __init__(self, stdout: str = "", returncode: int = 0) -> None:
        self.stdout = stdout
        self.returncode = returncode
        self.calls: list[dict] = []

    def run(self, argv, **kwargs):
        self.calls.append({"argv": list(argv), **kwargs})
        launch_check = kwargs.get("launch_check")
        if launch_check is not None:
            launch_check()
        observer = kwargs.get("stdout_observer")
        validation = None
        stdout_json = None
        if observer is not None:
            observer.feed(self.stdout.encode("utf-8"))
            validation = observer.result()
            stdout_json = observer.output_summary(65536)
        return ProcessResult(
            returncode=self.returncode,
            stdout=self.stdout,
            stderr="",
            timed_out=False,
            canceled=False,
            duration_seconds=0.1,
            pid=1234,
            stdout_validation=validation,
            stdout_json=stdout_json,
        )


class OpenCodeAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve(strict=True)
        self.binary = self.root / "opencode"
        self.binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.binary.chmod(0o700)
        # The fixture models a 1.x CLI whose `run --help` lists --pure (v0.7.6 isolation preflight).
        self.enterContext(patch("oksoko.adapters.opencode.probe_run_capabilities",
                                return_value=OpenCodeRunCapabilities("compatible", "1.19.6")))

    def test_contract_and_default_registry_discovery(self) -> None:
        adapter = OpenCodeAdapter()
        self.assertFalse(adapter.explicit_dispatch_only)
        self.assertEqual(adapter.manifest().contract_version, "1.0")

        with patch("oksoko.adapters.base.find_executable_on_path", side_effect=lambda n: str(self.binary) if n == "opencode" else None):
            reg = default_registry()
            self.assertIsNotNone(reg.get("opencode"))
            validation = reg.validate_adapter("opencode")
            self.assertTrue(validation["valid"], validation)
            disc = reg.get("opencode").discover()
            self.assertTrue(disc.installed)
            self.assertFalse(disc.healthy)  # Stock adapter requires a verified free catalog.

    def test_api_key_environment_is_blocked_fail_closed(self) -> None:
        adapter = OpenCodeAdapter(
            access_probe=lambda *_: OpenCodeAccess(
                authenticated=True, billing_mode="free", overage_enabled=False, account_id="acct-1", version="1.2.0"
            )
        )
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "sk-or-secret"}, clear=False), \
                patch.object(adapter, "_find_binary", return_value=str(self.binary)):
            disc = adapter.discover_for(self.root)
            self.assertEqual(disc.billing.mode, "paid_api")
            self.assertFalse(disc.healthy)
            res = adapter.execute(
                RunRequest(prompt="audit", working_dir=self.root, permission_scope=PermissionScope.READ_ONLY),
                _FakeRunner(),
            )
            self.assertFalse(res.ok)
            self.assertEqual(res.error_kind, ErrorKind.PAID_API)

    def test_build_command_validates_scope_model_and_prompt(self) -> None:
        adapter = OpenCodeAdapter()
        req = RunRequest(
            prompt="Inspect repository",
            working_dir=self.root,
            permission_scope=PermissionScope.READ_ONLY,
            model="opencode/savant-1.4-free",
            binary_path=str(self.binary),
        )
        argv = adapter.build_command(req)
        self.assertEqual(
            argv,
            [str(self.binary), "run", "--agent", "plan", "--pure", "--format", "json", "--model",
             "opencode/savant-1.4-free", "--", "Inspect repository"],
        )

        # Workspace write, paid fallback, and flag-shaped models are rejected.
        for bad in (
            RunRequest(prompt="x", working_dir=self.root, permission_scope=PermissionScope.WORKSPACE_WRITE),
            RunRequest(prompt="x", working_dir=self.root, permission_scope=PermissionScope.READ_ONLY, allow_paid_api_fallback=True),
            RunRequest(prompt="x", working_dir=self.root, permission_scope=PermissionScope.READ_ONLY, model="--evil"),
            RunRequest(prompt="x", working_dir=self.root, model="openai/gpt"),
            RunRequest(prompt="   ", working_dir=self.root, permission_scope=PermissionScope.READ_ONLY),
        ):
            with self.assertRaises((ValueError, SecurityError)):
                adapter.build_command(bad)

    def test_verified_free_session_executes_and_redacts_secrets(self) -> None:
        token = "ghp_" + "A" * 36
        probe = lambda *_: OpenCodeAccess(
            authenticated=True,
            billing_mode="free",
            overage_enabled=False,
            account_id="acct-free-1",
            version="1.4.0",
            active_model="subq/savant-1.4",
        )
        adapter = OpenCodeAdapter(access_probe=probe)
        runner = _FakeRunner(
            stdout=json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": f"Clean report leaked={token}"}) + "\n"
        )
        clean_env = {k: v for k, v in os.environ.items() if "API_KEY" not in k.upper()}
        with patch.dict(os.environ, clean_env, clear=True), \
                patch.object(adapter, "_find_binary", return_value=str(self.binary)):
            res = adapter.execute(
                RunRequest(
                    prompt="Audit repo",
                    working_dir=self.root,
                    permission_scope=PermissionScope.READ_ONLY,
                    model="subq/savant-1.4",
                ),
                runner,
            )
        self.assertTrue(res.ok, res.error_message)
        self.assertNotIn(token, res.output_text)
        self.assertIn("[REDACTED_GH_TOKEN]", res.output_text)
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(
            runner.calls[0]["argv"],
            [str(self.binary), "run", "--agent", "plan", "--pure", "--format", "json", "--model",
             "subq/savant-1.4", "--", "Audit repo"],
        )

    def test_overage_or_probe_change_before_launch_is_denied(self) -> None:
        states = iter([
            OpenCodeAccess(authenticated=True, billing_mode="free", overage_enabled=False, account_id="a1", version="1.4.0"),
            OpenCodeAccess(authenticated=True, billing_mode="paid_api", overage_enabled=True, account_id="a1", version="1.4.0"),
        ])
        adapter = OpenCodeAdapter(access_probe=lambda *_: next(states))
        runner = _FakeRunner(stdout=json.dumps({"result": "ok"}) + "\n")
        clean_env = {k: v for k, v in os.environ.items() if "API_KEY" not in k.upper()}
        with patch.dict(os.environ, clean_env, clear=True), \
                patch.object(adapter, "_find_binary", return_value=str(self.binary)):
            res = adapter.execute(
                RunRequest(prompt="Audit repo", working_dir=self.root, permission_scope=PermissionScope.READ_ONLY),
                runner,
            )
        self.assertFalse(res.ok)
        self.assertEqual(res.error_kind, ErrorKind.AUTH_REQUIRED)


if __name__ == "__main__":
    unittest.main()
