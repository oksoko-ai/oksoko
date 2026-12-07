"""Offline regressions for the v0.5.5 audit hardening."""

import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from oksoko import __version__
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.context import NativeContext, ProviderContextError
from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths, save_global_config
from oksoko.core import OksokoEngine, WorkerUnavailable
from oksoko.models import Availability, QuotaSnapshot, QuotaWindow, TaskPriority
from oksoko.setup_wizard import SetupError, TelegramSetupWizard, telegram_get_me
from oksoko.state_ownership import StateOwnershipError, classify_state_root, ensure_roots, preflight
from oksoko.telegram_bot import config_path


class AuditFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()


class ClaudeProbeIsolationTests(AuditFixture):
    def setUp(self):
        super().setUp()
        self.project = self.root / "project"
        self.settings = self.project / ".claude" / "settings.json"
        self.settings.parent.mkdir(parents=True)
        (self.project / ".mcp.json").write_text('{"mcpServers":{"fixture":{}}}', encoding="utf-8")
        self.home = self.root / "home"
        self.home.mkdir()

    def project_context(self):
        self.settings.write_text('{"hooks":{"SessionStart":[]},"mcpServers":{"fixture":{}}}', encoding="utf-8")
        return NativeContext.capture(
            "claude", self.project, sys.executable, {"HOME": str(self.home)}, project_root=self.project,
        )

    def test_both_probes_use_neutral_cwd_and_keep_pinned_environment(self):
        context = self.project_context()
        neutral = Path.home() if os.name == "nt" else Path("/")
        popen = subprocess.Popen

        def launch(argv, **kwargs):
            self.assertEqual(kwargs["cwd"], neutral)
            self.assertEqual(kwargs["env"]["HOME"], str(self.home))
            output = "Claude fixture" if argv[1:] == ["--version"] else '{"loggedIn":true,"authMethod":"claude.ai"}'
            return popen([sys.executable, "-I", "-c", f"print({output!r})"], **kwargs)

        with patch("oksoko.adapters.base.subprocess.Popen", side_effect=launch) as started:
            discovery = ClaudeAdapter().discover_native(context)

        self.assertEqual([call.args[0] for call in started.call_args_list], [
            [context.binary, "--version"], [context.binary, "auth", "status"],
        ])
        self.assertEqual(discovery.version, "Claude fixture")
        self.assertTrue(discovery.authenticated)
        self.assertEqual(discovery.billing.mode, "subscription")
        self.assertEqual(context.cwd, self.project)

    def test_project_settings_are_still_verified_between_and_after_probes(self):
        for mutate_after in (1, 2):
            with self.subTest(probe=mutate_after):
                context = self.project_context()
                popen = subprocess.Popen
                launches = 0

                def launch(argv, **kwargs):
                    nonlocal launches
                    launches += 1
                    if launches == mutate_after:
                        self.settings.write_text('{"env":{"FIXTURE":"changed"}}', encoding="utf-8")
                    return popen([sys.executable, "-I", "-c", "print('fixture')"], **kwargs)

                with patch("oksoko.adapters.base.subprocess.Popen", side_effect=launch):
                    with self.assertRaisesRegex(ProviderContextError, "changed"):
                        ClaudeAdapter().discover_native(context)
                self.assertEqual(launches, mutate_after)


@unittest.skipIf(os.name == "nt", "POSIX mode bits")
class StateRootPermissionsTests(AuditFixture):
    def test_preflight_rejects_each_writable_root_even_with_a_valid_owner_marker(self):
        paths = resolve_paths(self.root / "oksoko")
        ensure_roots(paths)
        for kind in ("config", "data", "state"):
            directory = getattr(paths, f"{kind}_dir")
            for mode in (0o720, 0o702, 0o777):
                with self.subTest(kind=kind, mode=oct(mode)):
                    directory.chmod(mode)
                    try:
                        self.assertEqual(classify_state_root(directory, kind).classification, "unsafe")
                        with self.assertRaisesRegex(StateOwnershipError, "unverified state directories"):
                            preflight(paths)
                    finally:
                        directory.chmod(0o700)
        self.assertEqual([root.classification for root in preflight(paths)], ["owned"] * 3)

    def test_legacy_readable_root_is_accepted_but_writable_empty_root_is_unsafe(self):
        directory = self.root / "data"
        directory.mkdir()
        directory.chmod(0o775)
        self.assertEqual(classify_state_root(directory, "data").classification, "unsafe")
        directory.chmod(0o755)
        (directory / "state.db").touch()
        self.assertEqual(classify_state_root(directory, "data").classification, "legacy")


class ExplicitQuotaTests(AuditFixture):
    def setUp(self):
        super().setUp()
        self.paths = resolve_paths(self.root / "oksoko")
        self.adapter = FakeAdapter("fixture")
        self.adapter.explicit_dispatch_only = True
        save_global_config(self.paths, GlobalConfig(hard_quota_threshold_pct=25))
        self.engine = OksokoEngine(paths=self.paths, registry=AdapterRegistry([self.adapter]))
        self.project = self.root / "project"
        self.project.mkdir()
        self.record = self.engine.init_project(self.project, allowed_providers=["fixture"], quota_reserves={"fixture": 5})

    def snapshot(self, remaining, *, age=0):
        return QuotaSnapshot(
            "fixture", Availability.AVAILABLE, windows=(QuotaWindow("5h", remaining),),
            observed_at=(datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat(),
        )

    def test_explicit_director_rejects_missing_stale_and_below_threshold_telemetry(self):
        for observation, message in (
            (None, "requires fresh quota telemetry"),
            (self.snapshot(100, age=600), "requires fresh quota telemetry"),
            (self.snapshot(29), "below hard quota threshold"),
        ):
            with self.subTest(observation=observation):
                if observation is not None:
                    self.engine.set_quota_snapshot(observation)
                with self.assertRaisesRegex(WorkerUnavailable, message):
                    self.engine.run_managed_task(
                        project_path=self.project, prompt="Summarize the project", director_provider="fixture",
                    )
                self.assertEqual(self.adapter.calls, [])

    def test_launch_checks_usable_capacity_and_honors_equality_and_critical_priority(self):
        for remaining, priority, admitted in (
            (29, TaskPriority.NORMAL, False),
            (30, TaskPriority.NORMAL, True),
            (24, TaskPriority.CRITICAL, False),
            (25, TaskPriority.CRITICAL, True),
        ):
            with self.subTest(remaining=remaining, priority=priority):
                snapshots = {"fixture": self.snapshot(remaining)}
                if admitted:
                    self.engine._admit_launch("fixture", self.record, priority, snapshots)
                else:
                    with self.assertRaisesRegex(WorkerUnavailable, "below hard quota threshold"):
                        self.engine._admit_launch("fixture", self.record, priority, snapshots)

    def test_unset_threshold_preserves_deferred_admission(self):
        self.engine.config.hard_quota_threshold_pct = None
        self.engine._admit_launch("fixture", self.record, TaskPriority.NORMAL, {})


class TelegramProbeDeadlineTests(AuditFixture):
    token = "12345678:" + "A" * 35

    def test_timeout_kills_probe_and_allows_immediate_retry_without_saving(self):
        package = self.root / "oksoko"
        package.mkdir()
        (package / "__init__.py").touch()
        child = package / "setup_wizard.py"
        child.write_text(
            "import time\n"
            "def _telegram_get_me(token, timeout):\n"
            "    if timeout < 1:\n"
            "        time.sleep(10)\n"
            "    return token == '12345678:' + 'A' * 35\n",
            encoding="utf-8",
        )
        paths = resolve_paths(self.root / "app")
        wizard = TelegramSetupWizard(paths)
        data = {"token": self.token, "allowed_user_ids": [123]}
        with patch("oksoko.setup_wizard.__file__", str(child)):
            with patch("oksoko.setup_wizard.TELEGRAM_TIMEOUT", 0.2):
                with self.assertRaisesRegex(SetupError, "^error.setup_telegram_timeout$") as caught:
                    wizard.save({**data, "acknowledged": True})
                self.assertEqual(caught.exception.status, 504)
                self.assertIsNone(caught.exception.__context__)
            self.assertFalse(config_path(paths).exists())
            self.assertTrue(wizard.check(data)["connected"])

    def test_probe_passes_token_only_on_stdin_and_discards_child_output(self):
        with patch("oksoko.setup_wizard.subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertFalse(telegram_get_me("invalid", 5))
            run.assert_not_called()
            self.assertTrue(telegram_get_me(self.token, 5))
        args, kwargs = run.call_args
        self.assertNotIn(self.token, " ".join(args[0]))
        self.assertEqual(kwargs["input"], self.token.encode("ascii"))
        self.assertEqual(kwargs["timeout"], 5)
        self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)


class SecurityDocumentationTests(unittest.TestCase):
    def test_documents_supported_windows_and_shipped_network_surfaces(self):
        root = Path(__file__).resolve().parents[1]
        limitations = (root / "KNOWN_LIMITATIONS.md").read_text(encoding="utf-8")
        security = (root / "docs" / "SECURITY.md").read_text(encoding="utf-8")
        self.assertIn("Windows x86_64", limitations)
        self.assertNotIn("Windows is not targeted", limitations)
        for expected in (f"v{__version__}", "Panel and Telegram Mini App", "127.0.0.1", "outbound HTTPS long polling", "initData"):
            self.assertIn(expected, security)
        for stale in ("No TCP/HTTP server is started", "Future Telegram Bot", "Future Native Web UI"):
            self.assertNotIn(stale, security)
