"""Keep offline and Turkish installation guidance aligned with the CLI."""

import unittest
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[1]


class DocsConsistencyTests(unittest.TestCase):
    def test_install_script_recommends_offline_inspection(self):
        installer = (SOURCE / "scripts/install.sh").read_text()
        self.assertNotIn("doctor", installer)
        self.assertIn("--version", installer)
        self.assertIn(" paths", installer)

    def test_bilingual_install_lists_all_read_only_tools(self):
        for section in (SOURCE / "AI_INSTALL.md").read_text().split("## Türkçe", 1):
            for name in (
                "oksoko_status", "oksoko_quota", "oksoko_trace", "oksoko_route_explain", "oksoko_read_memory",
            ):
                self.assertIn(f"`{name}`", section)

    def test_bilingual_purge_uses_side_effect_free_inspection(self):
        for section in (SOURCE / "AI_INSTALL.md").read_text().split("## Türkçe"):
            self.assertIn("`oksoko paths`", section)
            self.assertIn("--purge-state --dry-run", section)
