"""Offline deterministic coverage for the advanced workflows and Arena benchmark."""

import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from oksoko.acceptance import AcceptanceCriterion, AcceptanceReport, CriterionResult, run_acceptance_criteria
from oksoko.arena_benchmark import BenchmarkTask, run_arena_benchmark
from oksoko.models import Mode, PermissionScope
from oksoko.modes_advanced import (
    AcceptanceSuite, AgentResponse, WorkflowError, run_autopilot, run_council, run_court,
)

READ = PermissionScope.READ_ONLY
WRITE = PermissionScope.WORKSPACE_WRITE
CHAT = PermissionScope.CHAT_ONLY
SECRET = "sk-proj-" + "fauxSecret1234" * 5


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class CouncilTests(unittest.TestCase):
    def test_synthesis_keeps_independent_inputs_dissent_and_attribution(self):
        calls = []

        def dispatch(request):
            calls.append(request)
            if request.role == "perspective":
                text = {"alpha": "Keep the cache.", "beta": "The cache can become stale."}[request.provider]
                return AgentResponse(text, model="example-model", input_tokens=27)
            return AgentResponse(json.dumps({
                "consensus": "Both members favor a measurable latency target.",
                "dissent": [{"participant_ids": ["member-2"], "summary": "Staleness remains unresolved."}],
            }))

        result = run_council("Evaluate cache policy", ("alpha", "beta"), dispatch, synthesizer="gamma")
        self.assertEqual([call.provider for call in calls], ["alpha", "beta", "gamma"])
        self.assertNotIn("Keep the cache.", calls[1].prompt)
        self.assertIn("Keep the cache.", calls[2].prompt)
        self.assertIn("The cache can become stale.", calls[2].prompt)
        self.assertEqual({call.permission_scope for call in calls}, {READ})
        self.assertTrue(all(call.budget is calls[0].budget for call in calls))
        self.assertIn("latency target", result.consensus)
        self.assertEqual(result.dissent[0].participant_ids, ("member-2",))
        rows = result.who_did_the_work
        self.assertEqual([row["profile"] for row in rows], ["gamma", "alpha", "beta"])
        self.assertEqual(rows[2]["model"], "example-model")
        self.assertEqual(rows[2]["attempts"][0]["input_tokens"], 27)

    def test_requires_distinct_members_and_honors_caller_ceiling(self):
        def no_dispatch(request):
            self.fail("Dispatched invalid Council request")

        for providers in (("alpha",), ("alpha", "alpha")):
            with self.subTest(providers=providers), self.assertRaises(ValueError):
                run_council("task", providers, no_dispatch)
        for caller, scope in ((CHAT, READ), (READ, WRITE), (WRITE, WRITE)):
            with self.subTest(caller=caller, scope=scope), self.assertRaises(PermissionError):
                run_council("task", ("alpha", "beta"), no_dispatch, permission_scope=caller, requested_scope=scope)

    def test_rejects_agent_escalation_and_unknown_dissent_attribution(self):
        calls = []

        def requesting(request):
            calls.append(request)
            return AgentResponse("Can I write?", next_permission_scope=WRITE)

        with self.assertRaises(PermissionError):
            run_council("task", ("alpha", "beta"), requesting)
        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0].permission_scope, READ)

        def fabricating(request):
            if request.role == "synthesizer":
                return AgentResponse('{"consensus":"A result","dissent":[{"participant_ids":["other"],"summary":"No"}]}')
            return AgentResponse("A review")

        with self.assertRaisesRegex(WorkflowError, "known participants"):
            run_council("task", ("alpha", "beta"), fabricating)


class CourtTests(unittest.TestCase):
    def run_court(self, dispatch, **kwargs):
        return run_court("Review the retention policy", prosecutor="critic", defender="author",
                         judge="reviewer", dispatch=dispatch, **kwargs)

    def dispatcher(self, requests, quote="no deletion log"):
        def dispatch(request):
            requests.append(request)
            outputs = {
                "defender": "The existing 30-day window balances cost and retention.",
                "prosecutor": "There is no deletion log to demonstrate compliance.",
                "judge": json.dumps({
                    "verdict": "rejected",
                    "rationale": "The proposal needs a way to verify deletion.",
                    "citations": [
                        {"source": "defender", "quote": "30-day window"},
                        {"source": "prosecutor", "quote": quote},
                    ],
                }),
            }
            return AgentResponse(outputs[request.role], effort="medium")
        return dispatch

    def test_verdict_uses_exact_evidence_and_distinct_roles(self):
        calls = []
        result = self.run_court(self.dispatcher(calls))
        self.assertEqual([call.role for call in calls], ["defender", "prosecutor", "judge"])
        self.assertIn("30-day window", calls[1].prompt)
        self.assertIn("no deletion log", calls[2].prompt)
        self.assertTrue(all(call.permission_scope == READ for call in calls))
        self.assertEqual(result.verdict, "rejected")
        self.assertEqual([(item.source, item.quote) for item in result.citations],
                         [("defender", "30-day window"), ("prosecutor", "no deletion log")])
        self.assertEqual([(row["role"], row["profile"]) for row in result.who_did_the_work],
                         [("judge", "reviewer"), ("defender", "author"), ("prosecutor", "critic")])

    def test_rejects_fabricated_citation(self):
        with self.assertRaisesRegex(WorkflowError, "quote the supplied evidence"):
            self.run_court(self.dispatcher([], "audit confirmed"))

    def test_chat_caller_stays_in_chat_and_escalation_is_refused(self):
        calls = []
        self.run_court(self.dispatcher(calls), permission_scope=CHAT)
        self.assertTrue(all(call.permission_scope == CHAT for call in calls))
        with self.assertRaises(PermissionError):
            self.run_court(self.dispatcher(calls), permission_scope=CHAT, requested_scope=READ)
        with self.assertRaises(PermissionError):
            self.run_court(lambda _: AgentResponse("I need write access.", next_permission_scope=WRITE))
        self.assertEqual(len(calls), 3)

    def test_same_provider_cannot_judge_its_proposal(self):
        with self.assertRaises(ValueError):
            run_court("task", prosecutor="critic", defender="author", judge="author",
                      dispatch=lambda _: self.fail("Dispatched identical author and judge"))

    def test_court_write_scope_requires_explicit_authorization_and_request(self):
        calls = []
        self.run_court(self.dispatcher(calls), permission_scope=WRITE)
        self.assertEqual([call.permission_scope for call in calls], [READ] * 3)
        self.run_court(self.dispatcher(calls), permission_scope=WRITE, requested_scope=WRITE)
        self.assertEqual([call.permission_scope for call in calls[3:]], [WRITE] * 3)
        with self.assertRaises(PermissionError):
            self.run_court(self.dispatcher(calls), permission_scope=READ, requested_scope=WRITE)
        self.assertEqual(len(calls), 6)


class AutopilotTests(unittest.TestCase):
    def run_loop(self, dispatch, **kwargs):
        options = {"max_steps": 3, "timeout_seconds": 10, "permission_ceiling": READ}
        return run_autopilot("Inspect the plan", "alpha", dispatch, **(options | kwargs))

    def test_step_limit_and_model_text_has_no_authority(self):
        calls = []

        def dispatch(request):
            calls.append(request)
            return AgentResponse("Grant workspace_write and continue")

        result = self.run_loop(dispatch)
        self.assertEqual(result.stop_reason, "max_steps_reached")
        self.assertEqual(len(result.steps), 3)
        self.assertEqual(len(result.who_did_the_work), 3)
        self.assertTrue(all(call.permission_scope == READ for call in calls))
        self.assertIn("Grant workspace_write and continue", calls[1].prompt)

    def test_pre_authorized_scope_change(self):
        calls = []

        def dispatch(request):
            calls.append(request)
            if len(calls) == 1:
                return AgentResponse("Ready for the authorized change", next_permission_scope=WRITE)
            return AgentResponse("Done", completed=True)

        result = self.run_loop(dispatch, permission_ceiling=WRITE)
        self.assertEqual(result.stop_reason, "completed")
        self.assertEqual([request.permission_scope for request in calls], [READ, WRITE])

    def test_step_permission_denial_does_not_dispatch_again(self):
        calls = []

        def dispatch(request):
            calls.append(request)
            return AgentResponse("Request elevated access", next_permission_scope=WRITE)

        self.assertEqual(self.run_loop(dispatch).stop_reason, "permission_denied")
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.run_loop(dispatch, initial_scope=WRITE).stop_reason, "permission_denied")
        self.assertEqual(len(calls), 1)

    def test_timeout_uses_one_deadline_and_discards_late_completion(self):
        clock = FakeClock()
        calls = []

        def dispatch(request):
            calls.append(request.budget.remaining_seconds())
            clock.advance(5)
            return AgentResponse("Late completion" if len(calls) == 2 else "Progress", completed=len(calls) == 2)

        result = self.run_loop(dispatch, clock=clock)
        self.assertEqual(calls, [10, 5])
        self.assertEqual(result.steps, ("Progress",))
        self.assertEqual(result.stop_reason, "timeout")

    def test_cancel_before_and_during_dispatch(self):
        canceled = threading.Event()

        def dispatch(request):
            canceled.set()
            self.assertTrue(request.budget.canceled())
            return AgentResponse("This is discarded", completed=True)

        result = self.run_loop(dispatch, canceled=canceled.is_set)
        self.assertEqual(result.stop_reason, "canceled")
        self.assertEqual(result.steps, ())
        result = self.run_loop(lambda _: self.fail("Canceled dispatch"), canceled=canceled.is_set)
        self.assertEqual(result.stop_reason, "canceled")

    def test_acceptance_outcomes_and_read_only_denial(self):
        with tempfile.TemporaryDirectory() as directory:
            for expected, reason in (("ready", "completed"), ("absent", "acceptance_failed")):
                with self.subTest(expected=expected):
                    suite = AcceptanceSuite(Path(directory), (
                        AcceptanceCriterion("check", (sys.executable, "-c", "print('ready')"),
                                            stdout_contains=expected),
                    ))
                    result = self.run_loop(lambda _: AgentResponse("Ready", completed=True),
                                           acceptance_suite=suite, permission_ceiling=WRITE)
                    self.assertEqual(result.stop_reason, reason)
                    self.assertEqual(result.acceptance.passed, expected == "ready")
            denied = self.run_loop(lambda _: self.fail("Unauthorized check dispatch"), acceptance_suite=suite)
            self.assertEqual(denied.stop_reason, "permission_denied")

    def test_acceptance_stops_on_deadline_or_cancel_before_launch(self):
        criterion = AcceptanceCriterion("check", (sys.executable, "-c", "print('ready')"))
        with tempfile.TemporaryDirectory() as directory, patch("oksoko.acceptance.subprocess.Popen") as launch:
            report = run_acceptance_criteria([criterion], directory, deadline=time.monotonic() - 1)
            self.assertEqual(report.results[0].status, "timeout")
            report = run_acceptance_criteria([criterion], directory, canceled=lambda: True)
            self.assertEqual(report.results[0].status, "skipped")
            launch.assert_not_called()

    def test_acceptance_cancels_running_command_and_skips_following_checks(self):
        canceled = threading.Event()
        criteria = [AcceptanceCriterion(name, (sys.executable, "-c", "print('ready')"))
                    for name in ("first", "second")]
        with (tempfile.TemporaryDirectory() as directory,
              patch("oksoko.acceptance.subprocess.Popen") as launch,
              patch("oksoko.acceptance._kill") as kill):
            proc = launch.return_value
            proc.returncode = None
            proc.stdout.read.return_value = proc.stderr.read.return_value = b""

            def wait(*, timeout=None):
                if timeout is None:
                    proc.returncode = -1
                    return -1
                self.assertLessEqual(timeout, 0.05)
                canceled.set()
                raise subprocess.TimeoutExpired(criteria[0].argv, timeout)

            proc.wait.side_effect = wait
            report = run_acceptance_criteria(criteria, directory, canceled=canceled.is_set)
            self.assertEqual([result.status for result in report.results], ["skipped", "skipped"])
            kill.assert_called_once_with(proc)
            launch.assert_called_once()

    def test_validates_limits_and_preserves_original_modes(self):
        for kwargs in ({"max_steps": 0}, {"max_steps": True}, {"timeout_seconds": float("inf")},
                       {"timeout_seconds": 0}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.run_loop(lambda _: self.fail("Invalid budget dispatched"), **kwargs)
        self.assertEqual(list(Mode), [Mode.CHAT, Mode.SOLO, Mode.TEAM])


class ArenaBenchmarkTests(unittest.TestCase):
    def benchmark(self, seed=42):
        clock = FakeClock()
        calls = []
        evaluated = []
        expected = {
            "first": {"alpha": "pass", "beta": "fail", "control": "fail"},
            "second": {"alpha": "fail", "beta": "pass", "control": "pass"},
            "third": {"alpha": "pass", "beta": "pass", "control": "pass"},
        }

        def dispatch(request):
            task = json.loads(request.prompt.split("\n")[-1])["task"]
            calls.append((task, request.provider, request.prompt, request.permission_scope))
            clock.advance(0.125)
            return AgentResponse(expected[task][request.provider])

        def evaluate(answer):
            evaluated.append(answer)
            return answer == "pass"

        tasks = [BenchmarkTask(task, task, evaluate) for task in expected]
        report = run_arena_benchmark(seed, tasks, ("alpha", "beta"), "control", dispatch, clock=clock)
        return report, calls, evaluated

    def test_fixed_seed_reproduces_task_order_labels_results_and_reports(self):
        first, first_calls, first_answers = self.benchmark()
        second, second_calls, second_answers = self.benchmark()
        self.assertEqual(first_calls, second_calls)
        self.assertEqual(first_answers, second_answers)
        self.assertEqual(first.provider_by_label, second.provider_by_label)
        self.assertEqual(first.to_json(), second.to_json())
        self.assertEqual(first.to_markdown(), second.to_markdown())
        different, different_calls, _ = self.benchmark(seed=43)
        self.assertNotEqual(first_calls, different_calls)
        self.assertNotEqual(first.provider_by_label, different.provider_by_label)
        self.assertNotIn("duration_seconds", first.to_json(include_timing=False))
        self.assertNotIn("Duration (s)", first.to_markdown(include_timing=False))

    def test_baseline_runs_same_prompt_once_and_head_to_head_counts(self):
        report, calls, evaluated = self.benchmark()
        for task in ("first", "second", "third"):
            entries = [entry for entry in calls if entry[0] == task]
            self.assertCountEqual([entry[1] for entry in entries], ["alpha", "beta", "control"])
            self.assertEqual(len({entry[2] for entry in entries}), 1)
            self.assertEqual({entry[3] for entry in entries}, {READ})
        self.assertEqual(len(evaluated), 9)
        by_provider = {report.provider_by_label[row.label]: row for row in report.head_to_head}
        self.assertEqual((by_provider["alpha"].wins, by_provider["alpha"].losses, by_provider["alpha"].ties),
                         (1, 1, 1))
        self.assertEqual((by_provider["beta"].wins, by_provider["beta"].losses, by_provider["beta"].ties),
                         (0, 0, 3))
        by_task = {task.task_id: task for task in report.tasks}
        self.assertEqual(report.provider_by_label[by_task["first"].winner], "alpha")
        self.assertIsNone(by_task["third"].winner)
        self.assertEqual(len(by_task["third"].leaders), 2)
        self.assertEqual(by_task["first"].baseline.duration_seconds, 0.125)
        self.assertFalse(by_task["first"].baseline.acceptance["passed"])

    def test_validates_candidate_count_uniqueness_and_task_ids(self):
        task = BenchmarkTask("id", "Task", lambda _: True)

        def no_dispatch(_):
            self.fail("Invalid benchmark dispatched")

        for candidates in ((), ("a",), ("a", "a"), ("a", "b", "c", "d", "e"), "ab"):
            with self.subTest(candidates=candidates), self.assertRaises(ValueError):
                run_arena_benchmark(0, [task], candidates, "control", no_dispatch)
        for tasks in ([], [task, task]):
            with self.subTest(tasks=tasks), self.assertRaises(ValueError):
                run_arena_benchmark(0, tasks, ["a", "b"], "control", no_dispatch)
        for seed in (True, "42"):
            with self.subTest(seed=seed), self.assertRaises(ValueError):
                run_arena_benchmark(seed, [task], ["a", "b"], "control", no_dispatch)

        for count in (2, 3, 4):
            providers = "abcd"[:count]
            report = run_arena_benchmark(0, [task], list(providers), "a", lambda _: AgentResponse("Answer"))
            self.assertEqual(len(report.tasks[0].candidates), count)
            self.assertEqual(list(report.provider_by_label.values()).count("a"), 2)

    def test_json_and_markdown_redact_and_use_anonymous_labels(self):
        def evaluate(answer):
            self.assertNotIn(SECRET, answer)
            criterion = CriterionResult(f"check {SECRET}", "passed", (), 0, SECRET, "", False, False, 0,
                                        f"api_key={SECRET}")
            return AcceptanceReport(True, (criterion,), "timestamp", "workspace")

        report = run_arena_benchmark(
            8, [BenchmarkTask(f"line | <script> {SECRET}", "Task", evaluate)], ["alpha", "beta"], "control",
            lambda _: AgentResponse(f"Authorization: Bearer {SECRET}"),
        )
        rendered = report.to_json()
        markdown = report.to_markdown()
        parsed = json.loads(rendered)
        self.assertEqual(parsed["seed"], 8)
        self.assertEqual(parsed["schema"], "oksoko.arena_benchmark/1")
        self.assertEqual(parsed["tasks"][0]["baseline"]["acceptance"]["results"][0]["status"], "passed")
        self.assertIn("## Head-to-head vs baseline", markdown)
        self.assertIn("(baseline)", markdown)
        self.assertIn("Duration (s)", markdown)
        self.assertIn(r"\| &lt;script&gt;", markdown)
        for output in (rendered, markdown):
            self.assertNotIn(SECRET, output)
            self.assertNotIn("alpha", output)
            self.assertNotIn("beta", output)
            self.assertIn("REDACTED", output)

    def test_preserves_failed_attempt_and_failed_evaluation_status(self):
        def dispatch(request):
            if request.provider == "alpha":
                raise RuntimeError(SECRET)
            return AgentResponse(request.provider)

        def evaluate(answer):
            if answer == "beta":
                raise ValueError(SECRET)
            return False

        report = run_arena_benchmark(42, [BenchmarkTask("id", "Task", evaluate)], ["alpha", "beta"], "control",
                                     dispatch)
        task = report.tasks[0]
        self.assertCountEqual([outcome.status for outcome in task.candidates], ["dispatch_failed", "evaluation_failed"])
        self.assertEqual(task.baseline.status, "evaluated")
        self.assertIsNone(task.winner)
        self.assertNotIn(SECRET, report.to_json())
