"""Offline coverage for named profile registration, verification, and removal."""

from __future__ import annotations

import gc
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.auth_flow import AuthFlowService
from oksoko.cli import main as cli_main
from oksoko.config import load_global_config, set_billing_ack
from oksoko.core import REGISTRATION_UNKNOWN, OksokoEngine, PolicyViolationError
from oksoko.models import Availability, Mode, QuotaSnapshot, TaskStatus, utc_now_iso
from oksoko.onboarding import OnboardingError, OnboardingService
from oksoko.platform import get_platform


class NamedProfileLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(
            dir=os.environ.get("LOCALAPPDATA") if os.name == "nt" else None,
            ignore_cleanup_errors=os.name == "nt",
        ))).resolve()
        self.home = self.base / "home"
        self.home.mkdir()
        self.project_path = self.base / "project"
        self.project_path.mkdir()
        state_base = self.base / "oksoko"
        if os.name == "nt":
            get_platform().ensure_private_directory(state_base)
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.dict(os.environ, {
            "OKSOKO_HOME": str(state_base), "OKSOKO_MANAGED": "", "OKSOKO_MANAGED_ROLE": "",
        }))
        self.addCleanup(self.release_engines)
        self.enterContext(patch("oksoko.cli._setup_check", return_value={}))
        self.enterContext(patch.object(
            CodexAdapter, "native_context", side_effect=AssertionError("Real CLI context requested"),
        ))
        self.a = self.make_root("account-a")
        self.b = self.make_root("account-b")
        self.replacement = self.make_root("replacement")
        native = self.make_root(".codex")
        self.sentinels = {}
        for root in (self.a, self.b, self.replacement, native):
            marker = root / "auth.json"
            data = f"synthetic marker for {root.name}".encode()
            marker.write_bytes(data)
            self.sentinels[marker] = data
        self.fakes = {
            self.a: FakeAdapter("codex-a"),
            self.b: FakeAdapter("codex-b"),
            self.replacement: FakeAdapter("codex-b"),
        }
        self.add_profile("codex-a", self.a)
        self.add_profile("codex-b", self.b)
        self.engine = OksokoEngine()
        self.project = self.engine.init_project(
            self.project_path, allowed_providers=["codex-a", "codex-b"], routing_policy="SUBSCRIPTION_ONLY",
            auto_failover=False,
        )
        self.onboarding = OnboardingService(self.engine, None)

        def execute(adapter, request, runner, **kwargs):
            return self.fakes[adapter.config_root].execute(request, runner, **kwargs)

        self.enterContext(patch.object(CodexAdapter, "execute", autospec=True, side_effect=execute))
        self.enterContext(patch.object(self.engine.registry, "safe_discover", side_effect=self.discover))
        self.enterContext(patch.object(
            AdapterRegistry, "safe_probe_quota", autospec=True,
            side_effect=lambda registry, name: registry.bind_quota_observation(
                name, QuotaSnapshot(name, Availability.AVAILABLE, source="fixture"),
            ),
        ))
        self.enterContext(patch.object(
            self.engine, "discover_onboarding_billing", side_effect=lambda name: (self.discover(name), None),
        ))

    def release_engines(self):
        # Engine runtime locks must be released before Windows can remove the state directory.
        self.onboarding = self.engine = None
        self.fakes = {}
        gc.collect()

    def make_root(self, name):
        root = self.home / name
        if os.name == "nt":
            get_platform().ensure_private_directory(root)
        else:
            root.mkdir(mode=0o700)
        return root

    def discover(self, name, **kwargs):
        root = self.engine.registry.get(name).config_root
        return self.fakes[root].discover()

    def cli(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = cli_main(["--json", "agents", *args])
        self.assertEqual(status, 0, stderr.getvalue())
        return json.loads(stdout.getvalue())

    def add_profile(self, name, root):
        return self.cli("profile-add", name, "--provider", "codex", "--config-root", str(root), "--confirm")

    def remove_b(self):
        self.assertEqual(self.cli("profile-remove", "codex-b", "--confirm"), {"name": "codex-b", "removed": True})

    def provider(self, service, name):
        status = service.status(include_discovery=True, project=self.project)
        return next(item for item in status["providers"] if item["name"] == name)

    def verify(self, name):
        result, = self.onboarding.verify({"providers": [name]}, project=self.project)["providers"]
        self.assertTrue(result["routing_allowed"], result)

    def run_b(self, prompt):
        return self.engine.run_managed_task(
            project_path=self.project_path, prompt=prompt, director_provider="codex-b", mode=Mode.SOLO,
        )

    def assert_files_unchanged(self):
        self.assertEqual({path: path.read_bytes() for path in self.sentinels}, self.sentinels)
        self.assertEqual(self.engine.store.get_project(self.project.project_id), self.project)

    def test_explicit_task_removal_and_new_root_reauthorization(self):
        self.verify("codex-a")
        self.verify("codex-b")
        binding = self.engine.registration_binding("codex-b")
        original_a = self.engine.registry.get("codex-a")
        original_b = self.engine.registry.get("codex-b")
        result = self.run_b("Run the first fixture")
        self.assertEqual((result.task.status, result.director_provider), (TaskStatus.SUCCEEDED, "codex-b"))
        self.assertEqual(len(self.fakes[self.b].calls), 1)
        attempts = self.engine.store.list_attempts(result.task.task_id)
        self.assertTrue(attempts)
        checkpoints = self.engine.store.list_task_checkpoints(self.project.project_id, result.task.task_id)
        fake_ack = {"binding": "a" * 64, "confirmed_at": utc_now_iso()}
        for name in ("codex-a", "codex-b"):
            set_billing_ack(self.engine.paths, name, fake_ack)

        self.remove_b()
        # Check status before a task or verification request can refresh the registry.
        missing = self.provider(self.onboarding, "codex-b")
        self.assertTrue(missing["allowed"])
        self.assertEqual((missing["admitted"], missing["reason"]), (False, "unknown_profile"))
        self.assertIsNone(self.engine.registry.get("codex-b"))
        self.assertEqual(self.engine.registration_binding("codex-b"), REGISTRATION_UNKNOWN)
        self.assertEqual(load_global_config(self.engine.paths).billing_acks, {"codex-a": fake_ack})
        with self.assertRaisesRegex(PolicyViolationError, "codex-b.*disabled"):
            self.run_b("Refuse the removed fixture")
        self.assertEqual(len(self.fakes[self.b].calls), 1)

        self.add_profile("codex-b", self.replacement)
        self.engine.refresh_config()
        self.assertIsNot(self.engine.registry.get("codex-b"), original_b)
        self.assertEqual(self.engine.registry.get("codex-b").config_root, self.replacement)
        self.assertNotEqual(self.engine.registration_binding("codex-b"), binding)
        stale = self.provider(self.onboarding, "codex-b")
        self.assertEqual((stale["admitted"], stale["reason"]), (False, "verification_stale"))
        self.assertEqual(self.onboarding.routing_evidence(["codex-b"], {}), {})
        self.verify("codex-b")
        result_b = self.run_b("Run the replacement fixture")
        self.assertEqual((result_b.task.status, result_b.director_provider), (TaskStatus.SUCCEEDED, "codex-b"))
        self.assertEqual(len(self.fakes[self.replacement].calls), 1)

        self.assertIs(self.engine.registry.get("codex-a"), original_a)
        self.assertTrue(self.provider(self.onboarding, "codex-a")["admitted"])
        self.assertEqual(self.fakes[self.a].calls, [])
        self.assertEqual(self.engine.store.get_task(result.task.task_id), result.task)
        self.assertEqual(self.engine.store.list_attempts(result.task.task_id), attempts)
        self.assertEqual(
            self.engine.store.list_task_checkpoints(self.project.project_id, result.task.task_id), checkpoints,
        )
        self.assert_files_unchanged()

    def test_identical_recreation_between_refreshes_invalidates_cached_evidence(self):
        self.verify("codex-a")
        self.verify("codex-b")
        original = self.engine.registry.get("codex-b")
        binding = self.engine.registration_binding("codex-b")
        restarted = OnboardingService(OksokoEngine(), None)
        self.assertTrue(self.provider(restarted, "codex-b")["admitted"])
        self.remove_b()
        self.add_profile("codex-b", self.b)
        self.engine.refresh_config()

        self.assertEqual(self.onboarding.routing_evidence(["codex-a", "codex-b"], {}).keys(), {"codex-a"})
        self.assertIsNot(self.engine.registry.get("codex-b"), original)
        self.assertNotEqual(self.engine.registration_binding("codex-b"), binding)
        restarted = OnboardingService(OksokoEngine(), None)
        self.assertFalse(self.provider(restarted, "codex-b")["admitted"])
        self.assertTrue(self.provider(restarted, "codex-a")["admitted"])
        self.verify("codex-b")
        self.assertTrue(self.provider(self.onboarding, "codex-b")["admitted"])
        self.assert_files_unchanged()

    def test_verification_refreshes_profile_before_discovery(self):
        self.remove_b()
        with self.assertRaises(OnboardingError):
            self.verify("codex-b")
        self.add_profile("codex-b", self.replacement)
        self.verify("codex-b")
        self.assertEqual(self.engine.registry.get("codex-b").config_root, self.replacement)

    def test_signin_verification_rejects_a_profile_removed_during_discovery(self):
        def discover(name):
            result = self.discover(name), None
            self.remove_b()
            return result

        with patch.object(self.engine, "discover_onboarding_billing", side_effect=discover):
            verdict = self.onboarding.verify_signin("codex", "codex-b")
        self.assertEqual(verdict, {"signed_in": False, "admitted": False, "code": "unknown_profile"})
        self.assertIsNone(self.engine.registry.get("codex-b"))

    def test_cli_signin_verification_refreshes_a_recreated_named_profile(self):
        service = AuthFlowService(self.engine)
        self.remove_b()
        self.add_profile("codex-b", self.replacement)

        self.assertTrue(service._verify_native("codex", "codex-b"))
        self.assertEqual(self.engine.registry.get("codex-b").config_root, self.replacement)
