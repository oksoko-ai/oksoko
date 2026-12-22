"""Settings conflicts name the setting without its value, and isolation rules stay explicit."""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from oksoko.adapters.context import (
    _CLAUDE_FORBIDDEN_SETTINGS, _CODEX_FORBIDDEN_SETTINGS, NativeContext, ProviderSettingsOverrideError, _reject_overrides,
)
from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import _print_agents, _print_doctor
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine, ProviderAdmissionDenied, SubtaskSpec
from oksoko.models import Mode, TaskStatus
from oksoko.panel_i18n import translate, translate_service_text
from oksoko.web import PanelJobs, Submission, _PanelHandler, _agent_reason_text

ROOT = Path(__file__).resolve().parents[1]
SECRET = "private-marker-7f3a"


class SettingNameTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_only_known_names_are_reported(self):
        settings = {"notify": [SECRET], "hooks": {"x": SECRET}, SECRET: SECRET, "model": SECRET}
        with self.assertRaises(ProviderSettingsOverrideError) as caught:
            _reject_overrides(settings, _CODEX_FORBIDDEN_SETTINGS, statusline=False)
        self.assertEqual(caught.exception.settings, ("hooks", "notify"))
        self.assertTrue(str(caught.exception).endswith(": hooks, notify"))
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertEqual(ProviderSettingsOverrideError(settings=[SECRET]).settings, ())
        _reject_overrides({"notify": [], "model": "x"}, _CODEX_FORBIDDEN_SETTINGS, statusline=False)
        with self.assertRaises(ProviderSettingsOverrideError) as caught:
            _reject_overrides({"statusLine": {"command": SECRET}}, _CLAUDE_FORBIDDEN_SETTINGS, statusline=True)
        self.assertEqual(caught.exception.settings, ("statusLine",))

    def test_native_configuration_is_reported_by_name(self):
        home = self.root / "home"
        (home / ".codex").mkdir(parents=True)
        (home / ".codex/config.toml").write_text(f'notify = ["{SECRET}"]\n', encoding="utf-8")
        (home / ".claude").mkdir()
        (home / ".claude/settings.json").write_text(json.dumps({"apiKeyHelper": SECRET}), encoding="utf-8")
        for provider, name in (("codex", "notify"), ("claude", "apiKeyHelper")):
            with self.subTest(provider=provider), self.assertRaises(ProviderSettingsOverrideError) as caught:
                NativeContext.capture(provider, Path("/"), sys.executable, {"HOME": str(home)})
            self.assertEqual(caught.exception.settings, (name,))
            self.assertNotIn(SECRET, str(caught.exception))

    def test_cli_core_and_panel_show_the_name(self):
        project = self.root / "project"
        project.mkdir()
        adapter = FakeAdapter("codex")
        engine = OksokoEngine(paths=resolve_paths(self.root / "state"), registry=AdapterRegistry([adapter]))
        engine.init_project(project, allowed_providers=["codex"])
        refusal = ProviderSettingsOverrideError(settings=["notify"])
        with patch.object(adapter, "discover", side_effect=refusal):
            payload = engine.registry.safe_discover("codex").to_dict()
            with self.assertRaises(ProviderAdmissionDenied) as denied:
                engine.run_managed_task(project_path=project, prompt="Review", director_provider="codex")
            job = Submission("web-fixture", engine.require_project(project).project_id, "Review", "codex")
            error, values = PanelJobs._dispatch(SimpleNamespace(engine=engine), job)
        self.assertEqual(payload["settings_override_names"], ["notify"])
        self.assertIn("Conflicting settings: notify.", str(denied.exception))
        self.assertFalse(adapter.calls)
        for lang in ("en", "tr"):
            self.assertIn("notify", translate(lang, error, **values))
        output = io.StringIO()
        with redirect_stdout(output):
            _print_agents([payload])
            _print_doctor({"paths": {"db_file": "state.db"}, "adapters": [payload],
                           "policy": {"routing_policy": "MAX_QUOTA", "allow_paid_api_fallback": False}})
        self.assertIn("status=refused (settings override) conflicting=notify", output.getvalue())
        self.assertIn("command override: notify", output.getvalue())

    def test_worker_refusal_is_translated_with_the_name(self):
        reason = translate("en", "error.admission_settings_named", settings="hooks, notify")
        self.assertEqual(translate_service_text("tr", reason),
                         "Yerel ajan ayarları çakışıyor: hooks, notify. Oksoko için ayrı bir profil oluşturun.")

    def test_agent_card_and_verification_name_the_setting(self):
        self.assertEqual(_agent_reason_text("tr", "codex", "settings_override", "verify", settings=["notify"]),
                         "Çakışan yerel ajan ayarı: notify. Temiz bir profil oluşturun.")
        self.assertEqual(_agent_reason_text("en", "codex", "settings_override", "verify"),
                         translate("en", "agent.reason.settings_override"))
        item = {"name": "codex", "agent": "codex", "reason": "settings_override", "installed": None,
                "authenticated": None, "conflicting_settings": ["notify"]}
        row, = _PanelHandler._localized_verify({"providers": [item]}, "en")["providers"]
        self.assertEqual(row["message"], "Conflicting local agent setting: notify. Create a clean profile.")


class IsolationTextTests(unittest.TestCase):
    def test_skill_routes_separate_copies_to_team_workers(self):
        skill = (ROOT / "skills/oksoko/SKILL.md").read_text(encoding="utf-8")
        self.assertEqual(skill, (ROOT / "src/oksoko/assets/skills/oksoko/SKILL.md").read_text(encoding="utf-8"))
        for text in ("run --mode team --scope workspace_write --delegate-agent PROFILE",
                     "Never switch to SOLO `workspace_write` because isolation fails.",
                     "SOLO `workspace_write` kipine geçmeyin.", "Never run `git init`, commit, stash",
                     "kendiliğinizden `git init`, commit, stash"):
            self.assertIn(text, skill)
        self.assertNotIn("--mode solo --scope workspace_write --agent PROFILE` for the isolated delivery", skill)

    def test_solo_edits_the_folder_and_team_leaves_it_alone(self):
        import test_v068_no_change_write as fixture
        from oksoko.adapters.fake import FakeScriptStep

        case = fixture.NoChangeWriteTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        head = case.git("rev-parse", "HEAD")
        case.worker.enqueue(FakeScriptStep(write_file=("tracked.txt", "worker\n")))
        outcome = case.run_task(mode=Mode.TEAM, subtasks=[SubtaskSpec("Edit", "worker", fixture.WRITE)])
        self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual((case.repo / "tracked.txt").read_text(encoding="utf-8"), "base\n")
        case.director.enqueue(FakeScriptStep(write_file=("tracked.txt", "solo\n")))
        case.run_task()
        self.assertEqual((case.repo / "tracked.txt").read_text(encoding="utf-8"), "solo\n")
        self.assertEqual(case.git("rev-parse", "HEAD"), head)


if __name__ == "__main__":
    unittest.main()
