"""Offline workflow routing and answer checks through shared work submission."""

import json
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_v088_validation_and_autopilot as workflows
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.models import PermissionScope
from oksoko.outcomes import outcome_category
from oksoko.smart_routing import estimate_difficulty
from oksoko.work_execution import WorkExecution


class AutoSingleAnswerTests(unittest.TestCase):
    setUp = workflows.WorkExecutionAndBoundedAutopilotTests.setUp
    make_service = workflows.WorkExecutionAndBoundedAutopilotTests.make_service
    run_claimed = workflows.WorkExecutionAndBoundedAutopilotTests._run_claimed

    def submit(self, work, text, *, chat_id=None, **options):
        return work.submit(chat_id, {"mode": "auto", "request_id": uuid4().hex, "text": text, **options})

    def test_bilingual_requests_use_one_managed_agent_call_and_record_the_route(self):
        cases = (
            ("Add 17 and 25. Only write the result.", "42", "arithmetic"),
            ("Sadece sonucu yaz: 17 ile 25'i topla.", "42", "arithmetic"),
            ("Yalnızca 18 ile 23 toplamının sonucunu tek sayı olarak yaz.", "41", "arithmetic"),
            ("13 × 6 işleminin sonucu nedir?", "78", "arithmetic"),
            ("Subtract 15 from 3.", "-12", "arithmetic"),
            ("6 ÇARPI 9 kaç eder?", "54", "arithmetic"),
            ('Repeat "Good morning!"', "Good morning!", "literal"),
            ('"İyi akşamlar" aynen yaz.', "İyi akşamlar", "literal"),
        )
        def respond(_request, _attempt):
            return FakeScriptStep(stdout=expected)

        first = FakeAdapter("first", dynamic_handler=respond)
        second = FakeAdapter("second", dynamic_handler=respond)
        work = self.make_service([first, second])
        for request, expected, kind in cases:
            with self.subTest(request=request):
                for adapter in (first, second):
                    adapter.calls.clear()
                self.assertEqual(outcome_category(request), f"analysis:{kind}")
                self.assertEqual(estimate_difficulty(request).level, "low")
                job = self.submit(work, request)
                done = self.run_claimed(work, job["id"])
                self.assertEqual((done["status"], done["result"]), ("succeeded", expected), done)
                call, = first.calls + second.calls
                self.assertEqual(call.permission_scope, PermissionScope.CHAT_ONLY)
                self.assertFalse(call.allow_paid_api_fallback)
                inputs = call.prompt.split("\n\nINPUTS\n", 1)[1].splitlines()[0]
                self.assertEqual(json.loads(inputs)["request"], request)
                self.assertEqual([step["phase"] for step in done["steps"]], ["author"])
                self.assertIn(f"standalone {kind} request", done["selection"])
                self.assertEqual(done["verification"][-1], {"label": "Exact answer", "passed": True})

    def test_empty_and_incorrect_agent_answers_fail(self):
        agent = FakeAdapter("agent", script=[
            FakeScriptStep(stdout=""), FakeScriptStep(stdout="19"), FakeScriptStep(stdout="Goodbye"),
        ])
        work = self.make_service([agent])
        for request in ("8 * 3", "10 + 8", 'Say "Hello"'):
            with self.subTest(request=request):
                done = self.run_claimed(work, self.submit(work, request)["id"])
                self.assertEqual(done["status"], "failed", done)
                self.assertIsNone(done["result"])
                self.assertIn("one author stage", done["selection"])
                if request != "8 * 3":
                    self.assertEqual(done["verification"][-1], {"label": "Exact answer", "passed": False})
        self.assertEqual(len(agent.calls), 3)

    def test_context_and_workflow_requirements_keep_managed_team_route(self):
        first = FakeAdapter("first", script=[FakeScriptStep(stdout="5")])
        second = FakeAdapter("second", script=[FakeScriptStep(stdout="5")])
        work = self.make_service([first, second])
        self.projects.joinpath("example").mkdir()
        starter = self.submit(work, "2 + 3")
        self.assertEqual(self.run_claimed(work, starter["id"])["status"], "succeeded")
        cases = (
            ("8 + 4!", {}),
            ("Rapor yaz", {}),
            ("Girişi düzelt", {}),
            ("Projeyi denetle", {}),
            ("Compare both perspectives", {}),
            ("Önceki sonuçla devam et", {"chat_id": starter["chat_id"]}),
            ("2 + 3", {"chat_id": starter["chat_id"]}),
            ("2 + 3", {"folder": "example"}),
            ("2 + 3", {"attachment": {"name": "notes.txt", "text": "Use this input."}}),
            ("2 + 3", {"mode": "analysis"}),
            ("2 + 3", {"mode": "council"}),
            ("Use two agents to compute 2 + 3", {}),
            ("Use a calculator to compute 2 + 3", {}),
            ("Add 2 and 3. Require independent review.", {}),
            ("2 + 3 and delete the project", {}),
            ("2 + 3; print('extra')", {}),
            ("Sadece sonucu yaz.", {}),
        )
        for request, options in cases:
            with self.subTest(request=request, options=options):
                self.submit(work, request, **options)
                claimed = work._claim()
                with patch.object(WorkExecution, "_team", return_value=("Team result", [])) as team:
                    work._run(claimed)
                team.assert_called_once_with(council=options.get("mode") == "council")
        self.assertEqual(len(first.calls + second.calls), 1)

    def test_saved_plan_is_reused_with_its_dependencies(self):
        def respond(request, _attempt):
            if request.working_dir.name == "plan" and request.permission_scope == PermissionScope.CHAT_ONLY:
                return FakeScriptStep(stdout=plan)
            return FakeScriptStep(stdout="Managed workflow result")

        plan = json.dumps({"steps": [
            {"id": "first", "instruction": "Read the question"},
            {"id": "second", "instruction": "Check the result", "depends_on": ["first"]},
        ]})
        agent = FakeAdapter("agent", dynamic_handler=respond)
        work = self.make_service([agent])
        job = self.submit(work, "2 + 3")
        claimed = work._claim()
        expected_plan = WorkExecution(work, claimed)._plan()
        work._recover()
        reopened = work._claim()
        self.assertEqual(reopened["phase"], "plan")
        execution = WorkExecution(work, reopened)
        self.assertEqual(execution._plan(), expected_plan)
        self.assertEqual(expected_plan[1].depends_on, ("first",))
        with patch.object(execution, "_stage", wraps=execution._stage) as stage:
            output, _ = execution.run()
        self.assertEqual(output, "Managed workflow result")
        team, = [call for call in stage.call_args_list if call.args[0] == "team"]
        self.assertEqual(team.kwargs["workers"][1].depends_on, ("first",))
        self.assertEqual([call.working_dir.name for call in agent.calls].count("plan"), 1)

    def test_saved_plan_without_a_current_phase_still_takes_precedence(self):
        agent = FakeAdapter("agent")
        work = self.make_service([agent])
        job = self.submit(work, "2 + 3")
        work.save_stage(job["id"], "plan", {
            "director_provider": "agent", "task_id": "saved-plan", "worker_results": [], "complete": True,
            "output": '{"steps":["Solve the arithmetic","Check the arithmetic"]}',
        })
        claimed = work._claim()
        self.assertIsNone(claimed["phase"])
        with patch.object(WorkExecution, "_team", return_value=("Team result", [])) as team:
            work._run(claimed)
        team.assert_called_once_with(council=False)
        self.assertFalse(agent.calls)
