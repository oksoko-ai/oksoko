"""Regressions for formal Turkish sentences and short UI labels."""

import ast
import json
import re
import unittest
from pathlib import Path
from unittest.mock import patch

from oksoko.panel_i18n import get_catalog, translate_service_text
from oksoko.telegram_bot import msg
from oksoko.telegram_miniapp import _render_html
import test_work_panel as work_fixture


SOURCE = Path(__file__).resolve().parents[1] / "src" / "oksoko"
OLD_IMPERATIVES = (
    "İşi daha kısa anlat.",
    "bu mesajı yanıtla.",
    "tekrar gönder.",
    "Panelden yeni kod al.",
    "Bilgisayardaki panelden onayla.",
    "tekrar aç.",
    "Yenile'ye bas.",
    "Sayısal kimlikleri virgülle ayır.",
    "JavaScript’i etkinleştir.",
    "Önce işaretli sorunları çöz.",
    "Tekrar dene.",
    "Geçerli bir çalışma biçimi seç.",
    "Geçerli bir dosya ekle.",
    "Yeni bir iş başlat.",
    "Hangisini seçiyorsun?",
)
OLD_IMPERATIVE = re.compile(
    r"(?<!\w)(?:" + "|".join(map(re.escape, OLD_IMPERATIVES)) + r")",
    re.IGNORECASE,
)


def string_literals(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return (
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    )


class TurkishAddressTests(unittest.TestCase):
    def test_sentences_have_no_old_singular_address(self):
        # Use the live panel catalog so legacy lookup keys are excluded.
        sources = {
            "panel_i18n.py": get_catalog("tr").values(),
            "ui/static/js/i18n.js": [(SOURCE / "ui/static/js/i18n.js").read_text(encoding="utf-8")],
        }
        for name in ("telegram_bot.py", "telegram_miniapp.py", "telegram_pairing.py", "work.py", "work_folders.py"):
            sources[name] = string_literals(SOURCE / name)
        for name, strings in sources.items():
            with self.subTest(source=name):
                self.assertEqual(
                    [match.group() for text in strings for match in OLD_IMPERATIVE.finditer(text)],
                    [],
                )

    def test_labels_keep_short_forms(self):
        self.assertEqual(msg("btn_stop"), "Durdur")
        self.assertEqual(msg("btn_start"), "Başlat · sadece oku")
        self.assertEqual(msg("btn_start_write"), "Başlat · değişiklik")
        self.assertEqual(msg("btn_retry"), "Yeniden dene")
        self.assertEqual(msg("btn_confirm_rerun"), "Riski anladım · yeniden çalıştır")
        panel = get_catalog("tr")
        self.assertEqual(panel["panel.lock"], "Kilitle")
        self.assertEqual(panel["workflow.council"], "Farklı görüşleri topla")
        self.assertEqual(panel["phase.critic"], "Çözümü eleştir")
        self.assertEqual(translate_service_text("en", "Çözümü eleştir"), "Critique the solution")
        miniapp = _render_html("test").decode("utf-8")
        self.assertIn(">Yenile</button>", miniapp)
        self.assertIn('read_only: "sadece oku"', miniapp)

    def test_sentences_quote_exact_labels(self):
        self.assertIn(f'{msg("btn_stop")} düğmesine basabilirsiniz', msg("greeting"))
        for key in ("failed_next", "failed_next_start", "next_step_start"):
            self.assertIn(f'{msg("btn_retry")} düğmesine basın', msg(key))
        self.assertIn("Yenile'ye basın.", _render_html("test").decode("utf-8"))
        catalog = (SOURCE / "ui/static/js/i18n.js").read_text(encoding="utf-8")
        self.assertIn('assignShort: ["Assign Work", "İş Ver"]', catalog)
        self.assertIn("Sohbet ve İş Ver salt okunurdur.", catalog)
        self.assertIn("Projeler → Proje işleri → İş Ata → Yazma seçin.", catalog)

    def test_saved_work_sentences_are_localized_with_formal_address(self):
        for old, formal, english in (
            ("Geçerli bir çalışma biçimi seç.", "Geçerli bir çalışma biçimi seçin.", "Choose a valid workflow."),
            ("İş tamamlanamadı. Yeniden deneyebilirsin.", "İş tamamlanamadı. Yeniden deneyebilirsiniz.",
             "The job failed. You can try again."),
            ("Bu çalışma biçimi için 2 farklı ajan gerekiyor. Tek ajanla Analiz ekibi seçeneğini kullanabilirsin.",
             "Bu çalışma biçimi için 2 farklı ajan gerekiyor. Tek ajanla Analiz ekibi seçeneğini kullanabilirsiniz.",
             "This workflow needs 2 different agents. You can use Analysis team with one agent."),
        ):
            with self.subTest(text=old):
                self.assertEqual(translate_service_text("tr", old), formal)
                self.assertEqual(translate_service_text("en", old), english)
                self.assertEqual(translate_service_text("en", formal), english)

    def test_saved_formal_phase_label_is_restored_when_a_stage_recovers(self):
        fixture = work_fixture.WorkPanelTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        work = fixture.make_service()
        job = work.submit(None, fixture.data())
        work._claim()
        old_steps = [
            {"phase": "team", "label": "Alt görevleri yürütün ve birleştirin", "status": "running"},
            {"phase": "team", "label": "Alt görev 1", "status": "running"},
        ]
        with work.conversations._database() as connection:
            connection.execute(
                "UPDATE panel_work SET phase = 'team', steps = ? WHERE id = ?",
                (json.dumps(old_steps), job["id"]),
            )
        short_label = "Alt görevleri yürüt ve birleştir"
        self.assertEqual([step["label"] for step in work.get(job["id"])["steps"]], [short_label, "Alt görev 1"])

        result = {"director_provider": "one", "worker_results": [{"status": "succeeded", "provider": "two"}]}
        with patch.object(work, "_recover_stage", return_value=("queued", None, result)):
            self.assertFalse(work._recover())
        self.assertEqual(work.get(job["id"])["steps"], [
            {"phase": "team", "label": short_label, "status": "succeeded", "provider": "one"},
            {"phase": "team", "label": "Alt görev 1", "status": "succeeded", "provider": "two"},
        ])
