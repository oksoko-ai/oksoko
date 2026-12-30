"""Bilingual intent and cold-start routing, using only offline adapters."""

import unittest
from unittest.mock import patch

import test_v089_smart_launch as launch
import test_work_panel as panel
from oksoko.adapters.base import ModelOption
from oksoko.models import PermissionScope
from oksoko.outcomes import outcome_category
from oksoko.smart_routing import estimate_difficulty


class IntentTests(unittest.TestCase):
    def test_primary_deliverable(self):
        cases = {
            "fix": ("Giriş hatasını düzelt", "Giriş hatasını incele ve düzelt", "Düzelt ve özetle",
                    "Review and fix the login error", "Fix login and report the result"),
            "report": ("Giriş hatasını raporla", "Report the login bug"),
            "review": ("Giriş hatasını incele, düzeltme", "Review only, do not fix", "Review the fix",
                       "Review the proposed schema change", "Review README, do not update it"),
            "analysis": ("Giriş hatasını analiz et", "Analyze why login fails"),
            "test": ("Giriş hatası için test yaz", "Add regression tests for login", "Girişi test et"),
            "comparison": ("İki yöntemi kıyasla", "Compare two approaches"),
            "summary": ("Değişiklikleri özetle", "Write a summary"),
            "documentation": ("README yazım hatasını düzelt", "Update the documentation"),
            "feature": ("Yeni özellik ekle", "Implement login"),
            "schema": ("Veritabanı şemasını değiştir", "Migrate customer data", "Verileri taşı"),
        }
        for expected, prompts in cases.items():
            for prompt in prompts:
                with self.subTest(prompt=prompt):
                    self.assertEqual(outcome_category(prompt), "analysis:" + expected)
                    self.assertEqual(outcome_category(prompt, "custom"), "custom:" + expected)

    def test_risk_and_scope_independent_of_length(self):
        small = "Fix README typo"
        large = "Migrate DB data"
        self.assertEqual(len(small), len(large))
        self.assertEqual(estimate_difficulty(small).level, "low")
        self.assertEqual(estimate_difficulty(small + " details" * 2000).level, "low")
        self.assertEqual(estimate_difficulty(large).level, "high")
        assessment = estimate_difficulty("Unknown dependencies across UI and API, migrate production data")
        self.assertEqual(set(assessment.factors),
                         {"dependencies", "multiple areas", "wide scope", "data risk", "uncertainty"})


class LaunchTests(unittest.TestCase):
    setUp = launch.SmartLaunchTests.setUp
    git = launch.SmartLaunchTests.git
    cli = launch.SmartLaunchTests.cli

    def test_cold_team_and_scope(self):
        data = self.cli("run", "--agent", "director", "--delegate", "worker:Fix README typo", "Migrate user data")
        self.assertEqual(launch.launched(self.director), (None, "high"))
        self.assertEqual(launch.launched(self.worker), (None, "low"))
        for adapter in (self.director, self.worker):
            self.assertEqual(adapter.calls[-1].permission_scope, PermissionScope.READ_ONLY)
        self.assertIn("data risk", data["selection"][0])
        self.assertIn("documentation", data["selection"][1])
        self.assertNotIn("%", str(data["selection"]))

    def test_preview_limits_and_explicit_choice(self):
        preview = self.engine.explain_route(self.repo, prompt="Migrate user data")
        self.assertEqual(preview["planned_effort"], "high")
        self.assertIsNone(preview["verified_work_items"])
        self.assertFalse(self.director.calls)
        data = self.cli("run", "--agent", "director", "--effort", "low", "Migrate user data")
        effort = data["effort"][0]
        self.assertEqual((effort["recommended"], effort["sent"], effort["reported"]), ("high", "low", None))
        with patch.object(self.director, "model_catalog", return_value=(ModelOption("default", ("low",)),)):
            self.cli("run", "--agent", "director", "Migrate user data")
            self.assertEqual(launch.launched(self.director), (None, None))
        self.cli("config", "--routing-policy", "MAX_QUOTA")
        self.cli("run", "--agent", "director", "Migrate user data")
        self.assertEqual(launch.launched(self.director), (None, None))


class AutoTests(unittest.TestCase):
    setUp = panel.WorkPanelTests.setUp
    make_service = panel.WorkPanelTests.make_service
    execute = panel.WorkPanelTests.execute

    def test_original_request_drives_team(self):
        work = self.make_service(providers=self.adapters[:1])
        job = work.submit(None, panel.WorkPanelTests.data("Giriş hatasını düzelt ve özetle", mode="auto"))
        result = self.execute(work, job)
        self.assertEqual({row["role"] for row in result["metrics"]}, {"director", "worker"})
        for request in self.adapters[0].calls:
            self.assertEqual(request.effort, "medium")
            self.assertEqual(request.permission_scope, PermissionScope.CHAT_ONLY)
