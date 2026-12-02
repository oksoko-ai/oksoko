"""Managed dispatch only probes the current project allowlist."""

from unittest import TestCase
from unittest.mock import patch

import test_rc5_stabilization as fixtures
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.models import TaskStatus


class DiscoveryScopeTests(TestCase):
    setUp = fixtures.RC5StabilizationTests.setUp
    git = fixtures.RC5StabilizationTests.git
    engine = fixtures.RC5StabilizationTests.engine

    def test_run_probes_only_allowlisted_providers(self):
        director = FakeAdapter("local")
        outside = FakeAdapter("outside")
        engine = self.engine(director, outside, register=False)
        engine.init_project(self.repo, allowed_providers=["local"])
        with patch.object(outside, "discover", wraps=outside.discover) as discover, patch.object(
            outside, "probe_quota", wraps=outside.probe_quota,
        ) as quota:
            result = engine.run_managed_task(project_path=self.repo, prompt="fixture")
            self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
            discover.assert_not_called()
            quota.assert_not_called()
            engine.doctor()
            discover.assert_called()

    def test_failover_candidates_unchanged(self):
        director = FakeAdapter("local", script=[FakeScriptStep(returncode=1, stderr="429 rate limit")],
                               quota_snapshot=fixtures.quota("local", 85))
        fallback = FakeAdapter("fallback", quota_snapshot=fixtures.quota("fallback", 55))
        outside = FakeAdapter("outside", quota_snapshot=fixtures.quota("outside", 97))
        engine = self.engine(director, fallback, outside, register=False)
        engine.init_project(self.repo, allowed_providers=["local", "fallback"], auto_failover=True)
        with patch.object(outside, "discover", wraps=outside.discover) as discover:
            result = engine.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="local")
        self.assertEqual((result.task.status, result.director_provider), (TaskStatus.SUCCEEDED, "fallback"))
        discover.assert_not_called()
