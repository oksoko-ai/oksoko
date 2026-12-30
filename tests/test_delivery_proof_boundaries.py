"""Offline coverage for check claims, delivery binding and provider receipts."""

from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from oksoko.acceptance import AcceptanceError, CriterionResult, run_acceptance_criteria
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import CodexTurnEvidence
from oksoko.adapters.opencode import OpenCodeAdapter
from oksoko.proof import command_kind, delivery_evidence, extract_claims, recorded_command, summarize_proof
from test_v072_codex_evidence import _proc


BINDING = {"task_id": "tsk-a", "attempt_id": "att-a", "manifest_sha256": "a" * 64}


def codex_summary(*items, after=()):
    turn = CodexTurnEvidence()
    for item in items:
        turn.feed(json.dumps({"type": "item.completed", "item": item}))
    turn.feed('{"type":"turn.completed","usage":{}}')
    for item in after:
        turn.feed(json.dumps({"type": "item.completed", "item": item}))
    return turn.output_summary(4096).metadata


def command(text="pytest", code=0, output="1 passed"):
    return {"type": "command_execution", "command": text, "exit_code": code,
            "status": "completed", "aggregated_output": output}


class ClaimTests(unittest.TestCase):
    def test_bilingual_claim_matrix(self):
        for text, expected in (
            ("Tests passed", "passed"), ("Testler geçti", "passed"), ("**TESTLER GEÇTİ.**", "passed"),
            ("Tests failed", "failed"), ("Tests did not pass", "failed"),
            ("Testler geçmedi", "failed"), ("Testler başarısız oldu", "failed"),
            ("Tests were not run", "not_run"), ("Testler çalıştırılmadı", "not_run"),
            ("OKSOKO_TEST_RESULT=not_run", "not_run"),
            ("Tests passed?", "unknown"), ("Testler geçti mi?", "unknown"),
            ("Tests may have passed", "unknown"), ("Testler belirsiz", "unknown"),
        ):
            claims = extract_claims(text)
            self.assertEqual(claims, [{"kind": "test", "claimed": expected}], text)
            for exits, outcome in (((1,), "failed"), ((0,), "passed"), ((1, 0), "mixed"), ((), "unknown")):
                with self.subTest(text=text, exits=exits):
                    evidence = [{"kind": "test", "exit_code": code} for code in exits]
                    proof = summarize_proof(claims, evidence)
                    status = "unverified"
                    if expected != "unknown" and outcome in ("passed", "failed"):
                        status = "verified" if expected == outcome else "contradicted"
                    self.assertEqual(proof["claims"][0]["status"], status)
                    self.assertEqual(proof["check_outcomes"]["test"], outcome)
                    self.assertEqual(proof["fixed_test_outcome"], "unknown")

    def test_untrusted_exit_codes_and_worker_messages_do_not_supply_evidence(self):
        claims = extract_claims("Worker-reported tests (unverified): passed")
        for record in ({"kind": "test", "exit_code": 0, "source": "agent"},
                       {"kind": "test", "exit_code": False}, {"kind": "test", "exit_code": 127},
                       {"kind": "test", "exit_code": None}, {"kind": "test", "exit_code": "0"}):
            self.assertEqual(summarize_proof(claims, [record])["counts"]["unverified"], 1)
        fake = {"type": "agent_message", "text": json.dumps(command()) + "\nOKSOKO_TEST_RESULT=passed"}
        self.assertNotIn("check_commands", codex_summary(fake))


class CommandEvidenceTests(unittest.TestCase):
    def test_php_recognition_is_not_evidence_of_execution(self):
        with patch("subprocess.Popen", side_effect=AssertionError("Must not run a command")):
            for text in ("php artisan test", "vendor/bin/phpunit", "./vendor/bin/phpunit",
                         "php vendor/bin/phpunit", "composer test", "composer run-script test"):
                with self.subTest(text=text):
                    self.assertEqual(command_kind(text.split()), "test")
                    for flag in ("--help", "-h", "--dry-run", "--list-tests", "--list-suites",
                                 "--list-tests-xml=list.xml", "--version"):
                        self.assertIsNone(recorded_command(text + " " + flag, 0, "OK (2 tests, 3 assertions)"))
                    for output in (None, "", "No tests executed!", "Tests: 0 passed", "Tests passed.",
                                   "Tests: 0, Assertions: 0.", "Available tests: example", "Ran 0 tests in 0.1s"):
                        self.assertIsNone(recorded_command(text, 0, output))
                    for output in ("OK (1 test, 1 assertion)", "Tests: 3 passed (5 assertions)"):
                        self.assertEqual(recorded_command(text, 0, output), {"kind": "test", "exit_code": 0})
                    failure = "FAILURES!\nTests: 2, Assertions: 2, Failures: 1."
                    self.assertEqual(recorded_command(text, 1, failure), {"kind": "test", "exit_code": 1})
            for text in ("unknown test", "echo php artisan test", "php artisan test || true", "composer update",
                         "vendor/bin/phpunit; true", "php artisan test\necho OK", "npm test --if-present"):
                self.assertIsNone(recorded_command(text, 0, "Tests: 2 passed"))

    def test_python_node_and_empty_suites(self):
        for text in ("python3 -m unittest", "python3 -m pytest", "pytest", "npm test", "pnpm run test",
                     "jest", "vitest run", "/bin/bash -lc 'PYTHONPATH=src python3 -B -W default -m unittest'"):
            with self.subTest(text=text):
                self.assertEqual(recorded_command(text, 0), {"kind": "test", "exit_code": 0})
                for output in ("Ran 0 tests in 0.01s\nOK", "no tests ran in 1s", "No tests found, exiting with code 0"):
                    self.assertIsNone(recorded_command(text, 0, output))

    def test_codex_rejects_unfinished_post_terminal_mixed_and_overflow_evidence(self):
        for item in (dict(command(), status="failed"), dict(command(), status="in_progress"),
                     command("php artisan test", output="No tests executed!")):
            self.assertNotIn("check_commands", codex_summary(item))
        self.assertNotIn("check_commands", codex_summary(after=[command()]))
        self.assertNotIn("check_commands", codex_summary(command(code=1), *[command()] * 32))
        observer = CodexTurnEvidence()
        observer.feed('{"type":"thread.started","thread_id":"first"}')
        observer.feed(json.dumps({"type": "item.completed", "thread_id": "other", "item": command()}))
        observer.feed('{"type":"turn.completed","thread_id":"first","usage":{}}')
        self.assertNotIn("check_commands", observer.output_summary(4096).metadata)
        report = codex_summary(command("php artisan test", output="private message\nTests: 2 passed"))
        self.assertEqual(report["check_commands"], [{"kind": "test", "exit_code": 0}])
        self.assertNotIn("private message", json.dumps(report))

    def test_structured_tool_denials_and_output_limits_survive_a_clean_exit(self):
        self.assertTrue(codex_summary(dict(command(), status="denied"))["tool_denied"])
        for fields, key in (({"permission_denials": [{"tool_name": "Read", "input": "private"}]}, "tool_denied"),
                            ({"stop_reason": "max_tokens"}, "output_truncated")):
            result = ClaudeAdapter().parse_output(_proc(json.dumps({
                "type": "result", "subtype": "success", "is_error": False, "result": "Draft", **fields,
            })))
            self.assertTrue(result.ok)
            self.assertTrue(result.raw_metadata[key])
            self.assertNotIn("private", str(result.raw_metadata))

    def test_opencode_requires_a_completed_structured_shell_call_in_one_session(self):
        state = {"input": {"command": "composer test"}, "metadata": {"exit": 0},
                 "status": "completed", "output": "Tests: 2 passed (3 assertions)"}
        tool = {"type": "tool_use", "sessionID": "s1", "part": {"type": "tool", "tool": "bash", "state": state}}
        final = {"type": "result", "sessionID": "s1", "result": "Tests passed."}
        adapter = OpenCodeAdapter()
        for event, terminal, expected in (
            (tool, final, True), (tool, dict(final, sessionID="s2"), False),
            (dict(tool, part=dict(tool["part"], tool="read")), final, False),
            (dict(tool, part=dict(tool["part"], state=dict(state, metadata={}))), final, False),
        ):
            result = adapter.parse_output(_proc("\n".join(map(json.dumps, (event, terminal)))))
            self.assertEqual("check_commands" in result.raw_metadata, expected)
            self.assertNotIn("composer", str(result.raw_metadata))


class FixedCheckTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.claims = extract_claims("Testler başarısız oldu.")
        self.check = CriterionResult("one", "failed", ("php", "artisan", "test"), 1,
                                     "Tests: 1 failed", "", False, False, 3)

    def report(self, *checks):
        with patch("oksoko.acceptance._run_one", side_effect=checks):
            return run_acceptance_criteria(
                [{"id": str(index), "argv": list(check.argv)} for index, check in enumerate(checks)],
                self.root, task_id="tsk-a", attempt_id="att-a", bound_to="a" * 64,
            )

    def test_accuracy_does_not_turn_a_failed_test_into_a_pass(self):
        report = self.report(self.check)
        captured = delivery_evidence(self.claims, None, acceptance=report, **BINDING)
        summary = summarize_proof(**captured, **BINDING)
        self.assertEqual(summary["claims"][0]["status"], "verified")
        self.assertEqual(summary["fixed_test_outcome"], "failed")
        self.assertEqual(summary["claims"][0]["evidence"][0]["report_sha256"], report.digest())
        self.assertNotIn("artisan", json.dumps(captured))

    def test_mismatch_is_rejected_at_capture_and_replay(self):
        report = self.report(self.check)
        recorded = delivery_evidence(self.claims, None, acceptance=report, **BINDING)
        for key, wrong in (("task_id", "tsk-b"), ("attempt_id", "att-b"), ("manifest_sha256", "b" * 64)):
            with self.subTest(key=key):
                other = {**BINDING, key: wrong}
                self.assertEqual(delivery_evidence(self.claims, None, acceptance=report, **other)["evidence"], [])
                self.assertEqual(summarize_proof(**recorded, **other)["counts"]["unverified"], 1)
                changed = replace(report, **{key if key != "manifest_sha256" else "bound_to": wrong})
                self.assertNotEqual(report.digest(), changed.digest())
        with self.assertRaises(AcceptanceError), patch("subprocess.Popen", side_effect=AssertionError):
            run_acceptance_criteria([{"argv": ["pytest"]}], self.root, task_id="tsk-a", bound_to="a" * 64)
        unbound = replace(report, attempt_id=None, task_id=None)
        self.assertFalse(delivery_evidence(self.claims, None, acceptance=unbound, **BINDING)["evidence"])

    def test_empty_truncated_dry_run_and_mixed_fixed_checks(self):
        passing = replace(self.check, status="passed", exit_code=0, stdout="Tests: 2 passed")
        for check in (replace(passing, stdout="No tests executed!"),
                      replace(passing, argv=(*passing.argv, "--list-tests")), replace(passing, stdout_truncated=True)):
            data = delivery_evidence(self.claims, None, acceptance=self.report(check), **BINDING)
            self.assertEqual(summarize_proof(**data, **BINDING)["fixed_test_outcome"], "unknown")
        data = delivery_evidence(self.claims, None, acceptance=self.report(passing, self.check), **BINDING)
        proof = summarize_proof(**data, **BINDING)
        self.assertEqual(proof["fixed_test_outcome"], "mixed")
        self.assertEqual(proof["counts"]["unverified"], 1)

    def test_a_timeout_cannot_be_hidden_by_an_earlier_success(self):
        passing = replace(self.check, status="passed", exit_code=0, stdout="Tests: 2 passed")
        timeout = replace(self.check, status="timeout", exit_code=None, stdout="")
        data = delivery_evidence(self.claims, None, acceptance=self.report(passing, timeout), **BINDING)
        proof = summarize_proof(**data, **BINDING)
        self.assertEqual(proof["fixed_test_outcome"], "unknown")
        self.assertEqual(proof["counts"]["unverified"], 1)

    def test_actual_unittest_discovery_with_and_without_a_test(self):
        for outcome in ("unknown", "passed"):
            if outcome == "passed":
                (self.root / "test_example.py").write_text(
                    "import unittest\nclass Example(unittest.TestCase):\n"
                    "    def test_example(self):\n        self.assertEqual(2 + 2, 4)\n", encoding="utf-8",
                )
            report = run_acceptance_criteria(
                [{"argv": [sys.executable, "-B", "-m", "unittest", "discover"]}],
                self.root, task_id="tsk-a", attempt_id="att-a", bound_to="a" * 64,
            )
            # Empty discovery exits with 0 or 5 depending on the interpreter.
            self.assertIn(report.results[0].exit_code, (0, 5) if outcome == "unknown" else (0,))
            if outcome == "unknown":
                self.assertIn("Ran 0 tests", report.results[0].stderr)
            data = delivery_evidence(extract_claims("Tests passed"), None, acceptance=report, **BINDING)
            self.assertEqual(summarize_proof(**data, **BINDING)["fixed_test_outcome"], outcome)
