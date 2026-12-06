"""Regression tests for v0.5.2 (issues #4, #5, #6)."""

from __future__ import annotations

import io
import json
import os
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from oksoko.adapters.base import AdapterCapabilities, AdapterDiscovery, BillingEvidence
from oksoko.adapters.context import ProviderSettingsOverrideError
from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import _print_agents, _print_doctor, main as cli_main
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine
from oksoko.models import Availability, QuotaSnapshot, QuotaWindow, WorkspaceType
from oksoko.store import CheckpointedReadBusyError, StateStore


class TestV052RouteAndDoctor(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.project = self.root / "proj"
        self.project.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_issue_6_doctor_and_agents_show_refused_settings_override(self) -> None:
        class RefusedCodex(FakeAdapter):
            def discover(self) -> AdapterDiscovery:
                raise ProviderSettingsOverrideError("Provider settings contain an active billing or command override")

        registry = AdapterRegistry([RefusedCodex("codex")], opt_in_approved=True)
        disc = registry.safe_discover("codex")
        payload = disc.to_dict()
        self.assertTrue(payload["settings_override_blocked"])
        self.assertEqual(payload["refusal_reason"], "settings_override")
        self.assertFalse(payload["installed"])

        doc_buf = io.StringIO()
        with redirect_stdout(doc_buf):
            _print_doctor({
                "platform": {"os_family": "linux", "arch": "x86_64", "service_manager": "systemd"},
                "paths": {"db_file": "/tmp/state.db"},
                "policy": {"routing_policy": "MAX_QUOTA", "allow_paid_api_fallback": False},
                "adapters": [payload],
            })
        doc_out = doc_buf.getvalue()
        self.assertIn("refused", doc_out)
        self.assertIn("(settings override)", doc_out)
        self.assertNotIn("missing", doc_out)

        agents_buf = io.StringIO()
        with redirect_stdout(agents_buf):
            _print_agents([payload])
        agents_out = agents_buf.getvalue()
        self.assertIn("status=refused (settings override)", agents_out)
        self.assertNotIn("installed=False", agents_out)

    def test_issue_5_checkpointed_read_waits_for_transient_wal(self) -> None:
        db_path = self.root / "state.db"
        StateStore(db_path)
        wal_path = db_path.with_name(db_path.name + "-wal")
        wal_path.write_bytes(b"transient-wal")

        def clear_wal() -> None:
            time.sleep(0.12)
            wal_path.unlink(missing_ok=True)

        t = threading.Thread(target=clear_wal, daemon=True)
        t.start()
        try:
            with StateStore.checkpointed_read(db_path, client="Route explanation", wait_seconds=1.5, poll_interval_seconds=0.02) as store:
                self.assertEqual(store.list_tasks(), [])
        finally:
            t.join(timeout=2)

        # Without wait_seconds, still fails immediately when WAL exists.
        wal_path.write_bytes(b"stuck-wal")
        try:
            with self.assertRaises(CheckpointedReadBusyError):
                with StateStore.checkpointed_read(db_path, client="Route explanation", wait_seconds=0.0):
                    pass
        finally:
            wal_path.unlink(missing_ok=True)

    def test_issue_4_route_explain_distinguishes_unprobed_and_supports_probe(self) -> None:
        paths = resolve_paths(self.home)
        claude = FakeAdapter("claude")
        registry = AdapterRegistry([claude])
        engine = OksokoEngine(paths=paths, registry=registry)
        engine.init_project(
            self.project,
            allowed_providers=["claude"],
            workspace_type=WorkspaceType.GENERAL_CHAT,
            auto_failover=False,
        )
        engine.store.save_quota_snapshot(QuotaSnapshot(
            provider="claude",
            availability=Availability.AVAILABLE,
            windows=[QuotaWindow(name="7d", remaining_pct=82.0)],
            quota_pool="anthropic:default",
        ))

        # Simulate unprobed passive discovery (no cached billing evidence).
        with patch.object(registry, "passive_routing_discovery", return_value=(True, None, None)):
            offline = engine.explain_route(self.project, probe=False)
        self.assertFalse(offline["probed"])
        self.assertIsNone(offline["selected_provider"])
        self.assertIn("--probe", offline["reason"])
        self.assertNotIn("No eligible agent available", offline["reason"])
        self.assertEqual(offline["candidates"][0]["admission_status"], "billing_unprobed")
        self.assertEqual(offline["candidates"][0]["usable_pct"], 82.0)

        # With probe=True, runs read-only safe_discover and selects claude.
        probed_disc = AdapterDiscovery(
            provider="claude",
            installed=True,
            binary_path="/usr/bin/claude",
            version="2.1.0",
            authenticated=True,
            auth_method="claude.ai (pro)",
            capabilities=claude.capabilities(),
            billing=BillingEvidence(mode="subscription", summary="Claude.ai subscription", provenance="test").for_context("acct-1"),
            healthy=True,
        )
        with patch.object(registry, "safe_discover", return_value=probed_disc):
            probed = engine.explain_route(self.project, probe=True)
        self.assertTrue(probed["probed"])
        self.assertEqual(probed["selected_provider"], "claude")
        self.assertTrue(probed["candidates"][0]["eligible"])


if __name__ == "__main__":
    unittest.main()
