import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DOCUMENTS = {"AI_INSTALL.md": 2, "skills/oksoko/SKILL.md": 3}
LANGUAGES = {"English": "Zero-Terminal Rule", "Türkçe": "Sıfır-Terminal Kuralı"}
COMMANDS = (
    "oksoko auth signin start --provider <provider> [--profile NAME] --json",
    "oksoko auth signin status <flow_id> --json",
    "oksoko agents profile-create-clean <provider> --confirm",
    "oksoko agents billing-ack <profile> --confirm",
    "oksoko web --open",
    "oksoko web --pair",
)


class ZeroTerminalDocsTests(unittest.TestCase):
    def test_each_language_opens_with_the_zero_terminal_flows(self):
        for document, language_level in DOCUMENTS.items():
            contents = (ROOT / document).read_text(encoding="utf-8")
            language_heading = "#" * language_level
            rule_heading = "#" * (language_level + 1)
            for language, title in LANGUAGES.items():
                with self.subTest(document=document, language=language):
                    _, heading, remainder = contents.partition(f"\n{language_heading} {language}\n\n")
                    self.assertTrue(heading, f"Missing {language} section")
                    section = re.split(rf"^#{{1,{language_level}}} ", remainder, maxsplit=1, flags=re.M)[0]
                    _, rule_title, rule_body = ("\n" + section).partition(f"\n{rule_heading} {title}\n\n")
                    self.assertTrue(rule_title, f"Missing {title} in {language}")
                    rule = re.split(
                        rf"^#{{1,{language_level + 1}}} ",
                        rule_body,
                        maxsplit=1,
                        flags=re.M,
                    )[0]
                    for command in COMMANDS:
                        self.assertIn(f"`{command}`", rule)
                    self.assertIn("`settings_override`", rule)
                    self.assertIn("`billing_unverified`", rule)

    def test_manual_sign_in_instructions_are_absent(self):
        for document in DOCUMENTS:
            with self.subTest(document=document):
                contents = " ".join((ROOT / document).read_text(encoding="utf-8").casefold().split())
                self.assertNotIn("in a system terminal", contents)
                self.assertNotIn("sistem terminalinde", contents)
