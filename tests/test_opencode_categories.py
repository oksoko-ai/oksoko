"""OpenCode history compatibility with the bilingual outcome classifier."""

import tempfile
import unittest
from pathlib import Path

from oksoko.opencode_models import OpenCodeModelHistory, rank_free_models
from oksoko.outcomes import outcome_category


class OpenCodeCategoryTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.history = OpenCodeModelHistory(Path(root))
        self.models = ("opencode/alpha-free", "opencode/beta-free")

    def test_new_categories_round_trip_with_existing_history(self):
        legacy = ["analysis:" + kind for kind in ("comparison", "summary", "review", "analysis")]
        for category in legacy:
            self.history.record(self.models[0], category, "council", ok=True, duration_seconds=1)
        requests = {
            "schema": "Update the schema",
            "documentation": "Belgeleri güncelle",
            "fix": "Fix the login bug",
            "test": "Testleri yaz",
            "report": "Report the findings",
            "feature": "Özellik ekle",
        }
        for kind, prompt in requests.items():
            with self.subTest(kind=kind):
                category = outcome_category(prompt)
                self.assertEqual(category, "analysis:" + kind)
                self.history.record(self.models[1], category, "council", ok=True, duration_seconds=1)
        self.assertEqual([row["category"] for row in self.history.read()],
                         legacy + ["analysis:" + kind for kind in requests])

    def test_ranking_is_specific_to_category_and_role(self):
        self.history.record(self.models[1], "analysis:fix", "council", ok=True, duration_seconds=1)
        rows = self.history.read()
        self.assertEqual(rank_free_models(self.models, rows, "analysis:fix", "council"), self.models[::-1])
        self.assertEqual(rank_free_models(self.models, rows, "analysis:test", "council"), self.models)
        self.assertEqual(rank_free_models(self.models, rows, "analysis:fix", "worker"), self.models)

    def test_unknown_categories_are_rejected(self):
        for category in ("analysis:unknown", "analysis:fix the bug", "team:fix", "fix"):
            with self.subTest(category=category), self.assertRaises(ValueError):
                self.history.record(self.models[0], category, "council", ok=True, duration_seconds=1)
