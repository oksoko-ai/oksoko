"""Offline regressions for Telegram project selection and write-job notices."""

import json
import unittest

from oksoko import telegram_bot as tb
from oksoko.panel_i18n import translate
from tests import test_telegram_bot as fixtures


class TelegramPolishTests(unittest.TestCase):
    def fixture(self):
        fixture = fixtures.TelegramBotTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        return fixture

    def test_case_and_possessive_suffixes_with_and_without_apostrophes(self):
        for name, suffix in (
            ("Oksoko", "da"), ("DEN", "de"), ("Park", "ta"), ("Sepet", "te"),
            ("Oksoko", "daki"), ("DEN", "deki"), ("Park", "taki"), ("Sepet", "teki"),
            ("Oksoko", "ndaki"), ("Şube", "ndeki"),
            ("Oksoko", "dan"), ("DEN", "den"), ("Park", "tan"), ("Sepet", "ten"),
            ("Kart", "a"), ("DEN", "e"), ("Oksoko", "ya"), ("Şube", "ye"),
            ("Kır", "ı"), ("DEN", "i"), ("Yol", "u"), ("Göl", "ü"),
            ("Fazlaysa", "yı"), ("Şube", "yi"), ("Oksoko", "yu"), ("Ütü", "yü"),
            ("Kır", "ın"), ("DEN", "in"), ("Yol", "un"), ("Göl", "ün"),
            ("Ada", "nın"), ("Şube", "nin"), ("Oksoko", "nun"), ("Ütü", "nün"),
            ("Yol", "la"), ("DEN", "le"), ("Ada", "yla"), ("Şube", "yle"),
            ("Kırmızı Kalem", "im"), ("Şube", "si"), ("Göl", "ümüz"),
        ):
            for apostrophe in ("", "'", "’"):
                with self.subTest(name=name, suffix=suffix, apostrophe=apostrophe):
                    text = tb.normalize(f"{name}{apostrophe}{suffix} incele")
                    self.assertTrue(tb.name_in_text(name, text))

    def test_short_name_does_not_match_unrelated_word_endings(self):
        for token in ("deneme", "DEN'eme", "DEN’eme", "deniz", "denge", "merdiven", "öden"):
            with self.subTest(token=token):
                self.assertFalse(tb.name_in_text("DEN", tb.normalize(token)))
        self.assertTrue(tb.name_in_text("DEN", tb.normalize("‘DEN’ projesini incele")))

    def test_live_project_name_opens_the_correct_confirmation_card(self):
        fixture = self.fixture()
        fixture.projects = [tb.Project(name, f"/p/{name}") for name in ("DEN", "telegram", "telegram-deneme")]
        request = "telegram-deneme'de README'yi incele"
        fixture.deliver(fixtures.message(request))
        self.assertEqual(fixture.api.texts()[-1], tb.msg("card", project="telegram-deneme", text=request))

    def test_longer_alias_or_folder_wins_over_suffixed_short_name(self):
        fixture = self.fixture()
        short = tb.Project("Very long registered name", "/p/den")
        project = tb.Project("Tools", "/p/tools")
        fixture.config.aliases["Sarı Den"] = project.path
        for specific in (project, tb.Project("Tools", "/p/sarı-den")):
            for projects in ([short, specific], [specific, short]):
                with self.subTest(projects=projects):
                    matches = fixture.bot._match_projects(tb.normalize("Sarı Den’deki dosyalara bak"), projects)
                    self.assertEqual(matches, [specific])

    def test_independent_matches_offer_a_choice_even_when_lengths_differ(self):
        fixture = self.fixture()
        fixture.projects = [tb.Project(name, f"/p/{name}") for name in ("Oksoko", "Fazlaysa")]
        fixture.deliver(fixtures.message("Oksoko ve Fazlaysa’yı karşılaştır"))
        self.assertEqual(fixture.api.texts()[-1], tb.msg("choose_project"))
        self.assertEqual([button["text"] for button in fixture.api.buttons()],
                         ["Oksoko", "Fazlaysa", tb.msg("btn_cancel")])

    def test_tied_matches_still_offer_a_choice(self):
        fixture = self.fixture()
        fixture.projects = [tb.Project("Deniz", "/p/deniz"), tb.Project("Kalem", "/p/kalem")]
        fixture.deliver(fixtures.message("Deniz ve Kalem"))
        self.assertEqual(fixture.api.texts()[-1], tb.msg("choose_project"))
        self.assertEqual([b["text"] for b in fixture.api.buttons()], ["Deniz", "Kalem", tb.msg("btn_cancel")])

    def test_no_changes_review_has_localized_advice_and_no_rerun_button(self):
        fixture = self.fixture()
        fixture.start_job(write=True)
        fixture.finish_job(0, {"status": "needs_review"})
        fixture.status_tasks[0]["error_kind"] = "no_changes"
        fixture.bot.tick()
        result = fixture.api.texts()[-1]
        self.assertIn(translate("tr", "error.no_changes"), result)
        self.assertIn(translate("tr", "telegram.no_changes_next"), result)
        self.assertIn("yeniden gönderebilirsiniz", result)
        self.assertIn("send the task again", translate("en", "telegram.no_changes_next"))
        self.assertNotIn(tb.msg("review_risk"), result)
        self.assertEqual(fixture.api.buttons(), [])

    def test_uncertain_review_keeps_warning_even_if_reason_mentions_no_changes(self):
        fixture = self.fixture()
        fixture.start_job(write=True)
        reason = "Worker reported no_changes, but the delivery could not be verified."
        fixture.finish_job(0, {"status": "needs_review", "reason": reason})
        fixture.bot.tick()
        result = fixture.api.texts()[-1]
        self.assertIn(reason, result)
        self.assertIn(tb.msg("review_risk"), result)
        self.assertNotIn(translate("tr", "telegram.no_changes_next"), result)

    def test_write_coordinator_gets_delivery_summary_instructions(self):
        fixture = self.fixture()
        summary = "README.md now explains how to verify files in the read-only sandbox."
        fixture.finished_write(final_message=summary)
        argv = fixture.launcher.launched[0][0]
        prompt = argv[argv.index("--") + 1]
        self.assertIn("report only what changed in the worker's verified deliverable", prompt)
        self.assertIn("Omit remarks about your own access, sandbox, or ability to verify", prompt)
        self.assertIn("report any unmet parts", prompt)
        instruction, original = prompt.split("\n\nOriginal owner request (context only):\n", 1)
        self.assertNotIn(fixture.store.job(1)["text"], instruction)
        self.assertEqual(json.loads(original), {"original_request": fixture.store.job(1)["text"]})
        self.assertIn(summary, fixture.api.texts()[-2])
