"""Focused checks for the R6 Telegram and panel slice."""

import re
import unittest
from pathlib import Path

from oksoko.cli import build_parser
from oksoko.telegram_bot import _telegram_engine_reason


ROOT = Path(__file__).resolve().parents[1]
JS_ROOT = ROOT / "src/oksoko/ui/static/js"


class R6SliceTests(unittest.TestCase):
    def test_bot_member_and_miniapp_commands_parse(self):
        parser = build_parser()
        self.assertEqual(parser.parse_args(["bot", "member", "list"]).member_action, "list")
        args = parser.parse_args(["bot", "member", "remove", "123"])
        self.assertEqual(args.slot_id, "123")
        args = parser.parse_args(["bot", "miniapp", "url", "off"])
        self.assertEqual((args.field, args.value), ("url", "off"))

    def test_known_and_unknown_telegram_reasons_are_safe_and_actionable(self):
        known = _telegram_engine_reason("quota_exhausted", "codex")
        self.assertIn("kotası", known[0])
        # Signing in again cannot help when the quota is used up.
        self.assertIn("başka bir ajan", known[1])
        self.assertNotIn("oturum", known[1])
        self.assertIn("Codex", _telegram_engine_reason("auth_required", "codex-2")[1])
        unknown = _telegram_engine_reason("some_private_reason", "grok")
        self.assertTrue(unknown[0].startswith("Teknik ayrıntı:"))
        self.assertNotIn("oturum", unknown[1])

    def test_every_literal_translation_call_has_bilingual_catalog_entry(self):
        catalog = (JS_ROOT / "i18n.js").read_text(encoding="utf-8")
        entries = set(re.findall(r"^\s{2}([\w$]+):\s*\[", catalog, re.MULTILINE))
        literals = set()
        for path in JS_ROOT.rglob("*.js"):
            source = path.read_text(encoding="utf-8")
            literals.update(re.findall(r"\bt\(\s*[\"']([^\"']+)[\"']", source))
        missing = sorted(key for key in literals if not key.endswith("_") and key not in entries)
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
