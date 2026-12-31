"""Offline shared-work admission and durable provider evidence."""

from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

import test_work_panel as panel

from oksoko.adapters.agy import AgyAdapter
from oksoko.store import reported_counts


class WorkEvidenceTests(TestCase):
    setUp = panel.WorkPanelTests.setUp
    make_service = panel.WorkPanelTests.make_service
    data = staticmethod(panel.WorkPanelTests.data)
    execute = panel.WorkPanelTests.execute

    def test_excluded_model_has_an_actionable_reason_without_dispatch(self):
        with patch.object(AgyAdapter, "native_context", return_value=None):
            work = self.make_service(providers=[AgyAdapter()])
            job = work.submit(None, self.data(mode="auto", model="gemini-4-neon-medium"))
            with patch.object(work.engine, "run_managed_task") as dispatch:
                work._run(work._claim())
            dispatch.assert_not_called()
            saved = work.get(job["id"])
            self.assertEqual(saved["status"], "failed")
            self.assertIn("sandbox is disabled", saved["error"])
            self.assertEqual(saved["metrics"], [])

    def test_shared_metrics_are_per_attempt_and_survive_reopen(self):
        adapter = self.adapters[0]
        original = adapter.parse_output
        usage = dict(input_tokens=1000, cached_input_tokens=810, output_tokens=12)
        adapter.parse_output = lambda proc: replace(original(proc), raw_metadata=usage)
        work = self.make_service(providers=[adapter])
        request = self.data()
        job = self.execute(work, work.submit(None, request))
        self.assertTrue(job["metrics"])
        for row in job["metrics"] + job["who_did_the_work"]:
            self.assertEqual({key: row[key] for key in usage}, usage)
        calls = len(adapter.calls)
        self.assertEqual(work.submit(None, request)["id"], job["id"])
        self.assertEqual(work.get(job["id"])["metrics"], job["metrics"])
        self.assertEqual(len(adapter.calls), calls)

    def test_subsets_and_separate_counts(self):
        for bad in (False, -1, 11, 1 << 60):
            self.assertEqual(reported_counts(dict(input_tokens=10, cached_input_tokens=bad)), {"input_tokens": 10})
        separate = dict(input_tokens=1, cache_read_input_tokens=90, cache_creation_input_tokens=0)
        self.assertEqual(reported_counts(separate), separate)

    def test_four_unavailable_profiles_do_not_expand_the_allowlist(self):
        lost = [panel.FakeAdapter(name, quota_snapshot=panel.QuotaSnapshot(
            name, panel.Availability.AUTH_REQUIRED, confidence="high",
        )) for name in ("alpha", "beta", "gamma", "delta")]
        survivor = panel.measured_fake("survivor")
        outsider = panel.measured_fake("outside")
        work = self.make_service(providers=[*lost, survivor])
        work.engine.registry.register(outsider)
        allowed = list(work.engine.config.allowed_providers)
        request = self.data("Summarize: Deployment completed.", mode="auto")
        job = self.execute(work, work.submit(None, request))
        self.assertEqual(work.submit(None, request)["id"], job["id"])
        self.assertEqual(len(survivor.calls), 1)
        self.assertEqual(work.get(job["id"])["result"], job["result"])
        self.assertTrue(all(not a.calls for a in [*lost, outsider]))
        self.assertEqual(allowed, work.engine.config.allowed_providers)

    def test_no_admitted_alternative_stops_without_a_call(self):
        lost = panel.FakeAdapter("expired", quota_snapshot=panel.QuotaSnapshot(
            "expired", panel.Availability.AUTH_REQUIRED, confidence="high",
        ))
        work = self.make_service(providers=[lost])
        job = work.submit(None, self.data("Summarize: Deployment completed.", mode="auto"))
        work._run(work._claim())
        saved = work.get(job["id"])
        self.assertNotEqual(saved["status"], "succeeded")
        self.assertTrue(saved["error"])
        self.assertFalse(lost.calls)
