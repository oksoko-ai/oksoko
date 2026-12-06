"""Offline provider discovery and multi-candidate Tournament coverage."""

from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import _run_work_command, build_parser
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationError, ConversationService
from oksoko.core import OksokoEngine, QuotaAdmissionDenied
from oksoko.onboarding import discover_optional_providers
from oksoko.work import WorkService
from oksoko.work_execution import StageResult, WorkExecution


class OptionalProviderDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict("os.environ", {"LOCALAPPDATA": str(self.home / "local-appdata")}))
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.find = self.enterContext(patch("oksoko.onboarding.find_executable_on_path", return_value=None))
        self.enterContext(patch.object(subprocess, "Popen", side_effect=AssertionError("launched a process")))

    def test_detects_launchers_and_ide_only_without_reading_files(self):
        codex = self.home / "tools" / "codex"
        self.find.side_effect = lambda name: str(codex) if name == "codex" else None
        bundle = self.home / "Applications" / "Antigravity IDE.app"
        launcher = bundle / "Contents" / "Resources" / "app" / "bin" / "antigravity-ide"
        grok = self.home / ".grok" / "bin" / "grok"
        for path in (launcher, bundle / "Contents" / "Info.plist", grok):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch(mode=0o755)

        with patch("oksoko.onboarding.sys.platform", "darwin"), patch.object(
            Path, "open", side_effect=AssertionError("opened a file"),
        ):
            options = discover_optional_providers("codex")["providers"]
            self.assertEqual(set(options), {"claude", "codex", "agy", "grok"})
            self.assertEqual(options["codex"]["cli_path"], str(codex))
            self.assertEqual(options["grok"]["source"], "default install")
            self.assertEqual(options["agy"]["client_status"], "ide_only")
            self.assertEqual(options["agy"]["ide_path"], str(bundle))
            self.assertEqual(options["agy"]["next_action"], "offer_cli_install")
            self.assertIsNone(options["agy"]["cli_path"])
            self.find.side_effect = lambda name: str(self.home / "tools" / name) if name == "agy" else None
            agy = discover_optional_providers()["providers"]["agy"]
            self.assertEqual(agy["client_status"], "cli_found")
            self.assertIsNone(agy["ide_path"])

    def test_install_guidance_for_each_host_and_policy_fallback(self):
        self.enterContext(patch("oksoko.onboarding._antigravity_ide", return_value=None))
        expected = {
            "darwin": ("Homebrew", "Homebrew", "macOS", "macOS"),
            "linux": ("Linux", "Linux", "Linux", "Linux"),
            "win32": ("PowerShell", "Windows", "PowerShell", "Git for Windows"),
        }
        for host, guidance in expected.items():
            with self.subTest(host=host), patch("oksoko.onboarding.sys.platform", host):
                options = discover_optional_providers()["providers"]
                for name, phrase in zip(("claude", "codex", "agy", "grok"), guidance, strict=True):
                    option = options[name]
                    self.assertEqual(option["client_status"], "cli_missing")
                    self.assertIn(phrase, option["guidance"])
                    self.assertTrue(option["install_url"].startswith("https://"))
        with patch("oksoko.onboarding.sys.platform", "linux"):
            self.find.side_effect = PermissionError
            report = discover_optional_providers("claude", installation_blocked=True)
        self.assertEqual(report["fallback"], {"action": "continue_with_initiating_client", "client": "claude"})
        for option in report["providers"].values():
            self.assertEqual((option["blocker"], option["next_action"]), ("device_policy", "skip"))
            self.assertIsNone(option["guidance"])

    def test_windows_and_linux_detect_ide_off_path(self):
        local_appdata = self.home / "local-appdata"
        ide_paths = {
            "linux": self.home / ".local" / "share" / "antigravity-ide" / "bin" / "antigravity-ide",
            "win32": local_appdata / "Programs" / "Antigravity IDE" / "Antigravity IDE.exe",
        }
        for host, launcher in ide_paths.items():
            launcher.parent.mkdir(parents=True)
            launcher.touch(mode=0o755)
            with self.subTest(host=host), patch("oksoko.onboarding.sys.platform", host):
                agy = discover_optional_providers()["providers"]["agy"]
                self.assertEqual(agy["client_status"], "ide_only")
                self.assertEqual(agy["ide_path"], str(launcher))


class TournamentTests(unittest.TestCase):
    def setUp(self):
        self.paths = resolve_paths(Path(self.enterContext(tempfile.TemporaryDirectory())))

    def make_work(self, handler=None, *, count=5):
        adapters = [FakeAdapter(f"fixture-agent-{index}", dynamic_handler=handler) for index in range(count)]
        work = WorkService(ConversationService(OksokoEngine(
            paths=self.paths, config=GlobalConfig(allowed_providers=[adapter.name for adapter in adapters],
                                                  max_retries=0),
            registry=AdapterRegistry(adapters),
        )), start=False)
        self.addCleanup(work.close)
        return work

    @staticmethod
    def request(request_id, **options):
        return {"text": "Compare the possible approaches", "mode": "tournament", "request_id": request_id, **options}

    @staticmethod
    def handler(rubrics, received):
        def answer(request, _):
            stage = request.working_dir.name
            label = stage[-1].upper()
            if stage.startswith("candidate-"):
                return FakeScriptStep(stdout=f"Evidence from answer {label}. " + "detail " * 1100)
            materials = json.loads(request.prompt.rsplit("\n", 1)[1])
            received[label] = (materials, request.prompt)
            votes = rubrics[label]
            if votes is None:
                return FakeScriptStep(stdout="invalid judge response")
            return FakeScriptStep(stdout=json.dumps({"checks": [
                {"criterion_id": criterion, "passed": passed, "reason": "Fixture rubric verdict.",
                 "evidence": f"Evidence from answer {label}." if passed else ""}
                for criterion, passed in zip(("scope", "grounding", "uncertainty"), votes, strict=True)
            ]}))
        return answer

    def run_job(self, work, job_id):
        job = work._claim()
        self.assertEqual(job["id"], job_id)
        work._run(job)
        result = work.get(job_id)
        self.assertEqual(result["status"], "succeeded", result)
        return result

    def test_four_candidate_handoffs_and_winner_survive_quota_resume(self):
        received = {}
        handler = self.handler({
            "A": (True, True, False), "B": (False, True, True),
            "C": (False, False, True), "D": (True, True, True),
        }, received)
        work = self.make_work(handler)
        job = work.submit(None, self.request("four", candidate_count=4))
        run = work.engine.run_managed_task

        def pause(**options):
            if options["project_path"].name == "candidate-c":
                raise QuotaAdmissionDenied("fixture quota pause")
            return run(**options)

        with patch.object(work.engine, "run_managed_task", side_effect=pause):
            work._run(work._claim())
        self.assertEqual(work.get(job["id"])["status"], "paused_quota")
        self.assertEqual(list(received), ["A", "B"])
        roles = work.completed_stage(job["id"], "roles")
        work.close()
        received.clear()
        work = self.make_work(handler)
        work.resume(job["id"])
        result = self.run_job(work, job["id"])
        self.assertEqual(list(received), ["C", "D"])
        self.assertEqual(work.completed_stage(job["id"], "roles"), roles)
        self.assertEqual(result["candidate_count"], 4)
        self.assertIn("D yanıtı daha fazla ölçütü karşıladı. A 2/3, B 2/3, C 1/3, D 3/3.", result["result"])
        self.assertEqual(len(result["verification"]), 12)
        self.assertEqual([step["phase"] for step in result["steps"]],
                         [f"{stage}-{label}" for label in "abcd" for stage in ("candidate", "judge")])
        self.assertLessEqual(len(result["result"]), 16_000)
        for label, (materials, prompt) in received.items():
            self.assertEqual(set(materials), {"candidate_label", "criteria", "answer"})
            self.assertEqual(materials["candidate_label"], f"Candidate {label}")
            self.assertIn(f"## Yanıt {label}\n{materials['answer']}", result["result"])
            self.assertNotIn("fixture-agent-", prompt)

    def test_three_candidate_tie_ineligible_equal_score_and_no_winner(self):
        qualified = (True, True, False)
        ineligible = (True, False, True)
        scenarios = (
            ((qualified, ineligible, qualified), "Berabere. A, C yanıtları"),
            ((ineligible, ineligible, qualified), "C yanıtı kapsam ve dayanak"),
            ((ineligible, ineligible, ineligible), "Kazanan belirlenmedi."),
            ((qualified, None, qualified), "Karşılaştırılabilir bir kazanan belirlenmedi."),
        )
        for index, (votes, expected) in enumerate(scenarios):
            with self.subTest(votes=votes):
                received = {}
                handler = self.handler(dict(zip("ABC", votes, strict=True)), received)
                work = self.make_work(count=4)
                job = work.submit(None, self.request(str(index), candidate_count=3))

                def fixture_stage(stage, prompt, *, allowed, pinned):
                    output = handler(SimpleNamespace(working_dir=Path(stage), prompt=prompt), 0).stdout
                    return StageResult(pinned, stage, output, []), output

                with patch.object(WorkExecution, "_stage", side_effect=fixture_stage):
                    result = self.run_job(work, job["id"])
                self.assertIn(expected, result["result"])
                self.assertEqual([materials["candidate_label"] for materials, _ in received.values()],
                                 ["Candidate A", "Candidate B", "Candidate C"])

    def test_candidate_count_validation_legacy_default_and_idempotency(self):
        work = self.make_work()
        request = self.request("legacy")
        default = work.submit(None, request)
        with work.conversations._database() as connection:
            connection.execute("ALTER TABLE panel_work DROP COLUMN candidate_count")
        work.close()
        reader = WorkService(ConversationService(work.engine, read_only=True), start=False)
        self.addCleanup(reader.close)
        self.assertEqual(reader.get(default["id"])["candidate_count"], 2)
        work = self.make_work()
        self.assertEqual(work.submit(None, {**request, "candidate_count": 2})["id"], default["id"])
        with self.assertRaises(ConversationError) as conflict:
            work.submit(None, {**request, "candidate_count": 3})
        self.assertEqual(conflict.exception.status, 409)
        for invalid in (None, False, 1, 5, "3", 3.0):
            with self.subTest(invalid=invalid), self.assertRaises(ConversationError) as error:
                work.submit(None, self.request("invalid", candidate_count=invalid))
            self.assertEqual(error.exception.status, 400)
        with self.assertRaises(ConversationError) as error:
            work.submit(None, self.request("analysis", mode="analysis", candidate_count=2))
        self.assertEqual(error.exception.status, 400)
        work = self.make_work(count=4)
        with self.assertRaises(ConversationError) as error:
            work.submit(None, self.request("not-enough-agents", candidate_count=4))
        self.assertEqual(error.exception.status, 409)

    def test_cli_submits_candidate_count(self):
        work = self.make_work()
        args = build_parser().parse_args([
            "--json", "work", "submit", "--mode", "tournament", "--candidate-count", "3", "Compare options.",
        ])
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(_run_work_command(work.engine, args), 0)
        submitted = json.loads(output.getvalue())
        self.assertEqual(work.get(submitted["id"])["candidate_count"], 3)
