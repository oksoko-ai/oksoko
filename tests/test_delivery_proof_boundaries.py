"""Offline coverage for check claims, delivery binding and provider receipts."""

from dataclasses import replace
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from oksoko.acceptance import AcceptanceError, CriterionResult, run_acceptance_criteria
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import CodexTurnEvidence
from oksoko.adapters.opencode import OpenCodeAdapter
from oksoko.core import _capture_proof
from oksoko.outcomes import _fixed_tests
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
        self.check = CriterionResult("one", "failed", ("pytest",), 1,
                                     "1 failed in 0.02s", "", False, False, 3)
        self.passing = replace(self.check, status="passed", exit_code=0, stdout="2 passed in 0.02s")

    def report(self, *checks):
        with patch("oksoko.acceptance._run_one", side_effect=checks):
            return run_acceptance_criteria(
                [{"id": str(index), "argv": list(check.argv)} for index, check in enumerate(checks)],
                self.root, task_id="tsk-a", attempt_id="att-a", bound_to="a" * 64,
            )

    def test_stream_command_before_edit_cannot_verify_delivery(self):
        metadata = codex_summary(
            command("php artisan test", output="Tests: 2 passed"),
            {"type": "file_change", "status": "completed", "changes": [{"path": "app.php", "kind": "update"}]},
            {"type": "agent_message", "text": "Tests passed."},
        )
        claims = extract_claims("Tests passed.")
        proof = _capture_proof("tsk-a", "att-a", "a" * 64, claims, metadata["check_commands"])
        observation, = proof["evidence"]
        self.assertEqual(observation["source"], "attempt")
        self.assertNotIn("manifest_sha256", observation)
        for record in (observation, dict(observation, **BINDING)):
            summary = summarize_proof(claims, [record], **BINDING)
            self.assertEqual(summary["counts"]["unverified"], 1)
            self.assertEqual(summary["check_outcomes"]["test"], "unknown")

    def test_completion_alone_cannot_train_routing(self):
        for argv, output in (
            ("go test ./...", "ok  example  0.01s [no tests to run]"),
            ("go test ./...", "ok  example  (cached)"),
            ("composer test", "OK (2 tests, 2 assertions)"),
            ("npm test", "1 passed"),
            ("pytest", "log message: 1 passed yesterday"), ("pytest", "1 passed\nFAILED"),
            ("python3 -m unittest", "Ran 1 test in 0.1s\nOK (skipped=1)"),
            ("pytest", ""), ("pytest", "1 failed, 2 passed in 0.1s"),
            ("python3 -m unittest", "Ran 1 test in 0.1s\nFAILED (failures=1)"),
            ("php artisan test", "Tests: 1 failed, 2 passed"),
            ("vendor/bin/phpunit", "Tests: 2, Assertions: 2, Skipped: 2."),
        ):
            with self.subTest(argv=argv, output=output):
                check = replace(self.check, argv=tuple(argv.split()), status="passed", exit_code=0, stdout=output)
                report = self.report(check)
                proof = _capture_proof("tsk-a", "att-a", "a" * 64, extract_claims("Tests passed."),
                                       None, report, answer_present=True)
                self.assertTrue(proof["acceptance"]["passed"])
                payload = {"to": "succeeded", "manifest_sha256": "a" * 64, "proof": proof}
                self.assertIsNone(_fixed_tests(payload, BINDING))
                summary = summarize_proof(proof["claims"], proof["evidence"], **BINDING)
                self.assertEqual(summary["check_outcomes"]["test"], "unknown")

    def test_fixed_learning_requires_consistent_native_receipts(self):
        passed, failed = self.passing, self.check
        empty = replace(passed, argv=("go", "test"), stdout="[no tests to run]")
        for checks, verdict in (
            ((passed,), True), ((failed,), False), ((passed, failed), None), ((passed, empty), None),
            ((failed, passed), None), ((failed, empty), None),
            ((replace(passed, argv=("go", "test", "-v"), stdout="--- PASS: TestOne (0.00s)\nPASS"),), True),
        ):
            with self.subTest(checks=checks):
                proof = _capture_proof("tsk-a", "att-a", "a" * 64, self.claims, None,
                                       self.report(*checks), answer_present=True)
                payload = {"to": "succeeded", "manifest_sha256": "a" * 64, "proof": proof}
                self.assertIs(_fixed_tests(payload, BINDING), verdict)
                for check in proof["acceptance"]["checks"]:
                    check.pop("evidence_kind", None)
                self.assertIsNone(_fixed_tests(payload, BINDING))

    def assert_untrusted(self, report, kind="test", outcome="unknown"):
        claims = [{"kind": kind, "claimed": claim} for claim in ("passed", "failed")]
        proof = _capture_proof("tsk-a", "att-a", "a" * 64, claims, None, report, answer_present=True)
        payload = {"to": "succeeded", "manifest_sha256": "a" * 64, "proof": proof}
        self.assertIsNone(_fixed_tests(payload, BINDING))
        summary = summarize_proof(claims, proof["evidence"], **BINDING)
        self.assertEqual(summary["check_outcomes"][kind], outcome)
        self.assertEqual(summary["counts"], {"unverified": 2, "verified": 0, "contradicted": 0})
        self.assertNotIn(report.results[0].stdout, json.dumps(proof))
        if outcome == "failed":
            ref, = summary["claims"][0]["evidence"]
            self.assertEqual((ref["source"], ref["exit_code"], ref["report_sha256"]),
                             ("acceptance", 1, report.digest()))

    def test_project_scripts_can_report_convincing_results_without_running_tests(self):
        for command, output in (
            ("php artisan test", "Tests: 2 passed"),
            ("php ./artisan test", "Tests: 2 passed (4 assertions)"),
            ("vendor/bin/phpunit", "OK (2 tests, 3 assertions)"),
            ("./vendor/bin/phpunit", "OK (2 tests, 3 assertions)"),
            ("php vendor/bin/phpunit", "OK (2 tests, 3 assertions)"),
            ("composer test", "OK (2 tests, 3 assertions)"),
            ("npm test", "2 passed"), ("make test", "2 passed"),
            ("./pytest", "2 passed"), ("bin/python3 -m pytest", "2 passed"),
            ("node_modules/.bin/jest", "Tests: 2 passed"),
            ("./go test -v", "--- PASS: TestOne (0.00s)\nPASS"),
            ("npm run build", "Build succeeded"), ("make lint", "Lint clean"), ("./ruff check", "Lint clean"),
        ):
            with self.subTest(command=command):
                check = replace(self.passing, argv=tuple(command.split()), stdout=output)
                report = self.report(check)
                self.assertTrue(report.passed)
                self.assert_untrusted(report, command_kind(check.argv))
        for command, output in (
            ("php artisan test", "Tests: 1 failed"),
            ("vendor/bin/phpunit", "FAILURES!\nTests: 2, Assertions: 3, Failures: 1."),
        ):
            with self.subTest(command=command):
                check = replace(self.check, argv=tuple(command.split()), stdout=output)
                self.assert_untrusted(self.report(check), outcome="failed")

    @unittest.skipUnless(os.name == "posix", "Uses a local executable fixture")
    def test_checkout_executable_cannot_impersonate_a_native_runner(self):
        binary = self.root / "pytest"
        binary.write_text("#!/bin/sh\necho '2 passed in 0.01s'\n", encoding="utf-8")
        binary.chmod(0o700)
        for name, path in ((str(binary), os.defpath), ("./pytest", os.defpath),
                           ("pytest", str(self.root)), ("pytest", ".")):
            with self.subTest(name=name, path=path):
                report = run_acceptance_criteria(
                    [{"argv": [name]}], self.root, env={"PATH": path},
                    task_id="tsk-a", attempt_id="att-a", bound_to="a" * 64,
                )
                self.assertTrue(report.passed)
                self.assert_untrusted(report)

    def test_checkout_module_cannot_impersonate_unittest(self):
        for subdir in ("src", "."):
            with self.subTest(subdir=subdir):
                module = self.root / subdir / "unittest.py"
                module.parent.mkdir(exist_ok=True)
                module.write_text("print('Ran 2 tests in 0.01s\\nOK')\n", encoding="utf-8")
                report = run_acceptance_criteria(
                    [{"argv": [sys.executable, "-B", "-m", "unittest"]}], self.root,
                    task_id="tsk-a", attempt_id="att-a", bound_to="a" * 64,
                    env={"PYTHONPATH": "src"} if subdir == "src" else None,
                )
                self.assertTrue(report.passed)
                self.assert_untrusted(report)

    def test_incomplete_and_project_checks_cannot_lend_credit_to_a_subset(self):
        script = replace(self.passing, argv=("php", "artisan", "test"), stdout="Tests: 2 passed")
        timeout = replace(self.check, status="timeout", exit_code=None, stdout="")
        for extra in (script, timeout):
            for native in (self.check, self.passing):
                with self.subTest(extra=extra.argv, status=native.status):
                    report = self.report(native, extra)
                    outcome = "failed" if native.exit_code else "unknown"
                    self.assert_untrusted(report, outcome=outcome)
                    captured = delivery_evidence(self.claims, None, acceptance=report, **BINDING)
                    ref, = captured["evidence"]
                    self.assertEqual((ref["check_index"], ref["exit_code"]), (1, native.exit_code))
                    self.assertIs(ref["trusted"], False)

    def test_later_checks_do_not_establish_whether_the_worker_ran_tests(self):
        for check in (self.check, self.passing):
            with self.subTest(status=check.status):
                captured = delivery_evidence(extract_claims("Tests were not run."), None,
                                             acceptance=self.report(check), **BINDING)
                summary = summarize_proof(**captured, **BINDING)
                self.assertEqual(summary["check_outcomes"]["test"], check.status)
                self.assertEqual(summary["claims"][0]["status"], "unverified")

    def test_accuracy_does_not_turn_a_failed_test_into_a_pass(self):
        report = self.report(self.check)
        captured = delivery_evidence(self.claims, None, acceptance=report, **BINDING)
        summary = summarize_proof(**captured, **BINDING)
        self.assertEqual(summary["claims"][0]["status"], "verified")
        self.assertEqual(summary["fixed_test_outcome"], "failed")
        self.assertEqual(summary["claims"][0]["evidence"][0]["report_sha256"], report.digest())
        self.assertNotIn("pytest", json.dumps(captured))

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
        passing = self.passing
        for check in (replace(passing, stdout="No tests executed!"),
                      replace(passing, argv=(*passing.argv, "--list-tests")), replace(passing, stdout_truncated=True)):
            data = delivery_evidence(self.claims, None, acceptance=self.report(check), **BINDING)
            self.assertEqual(summarize_proof(**data, **BINDING)["fixed_test_outcome"], "unknown")
        data = delivery_evidence(self.claims, None, acceptance=self.report(passing, self.check), **BINDING)
        proof = summarize_proof(**data, **BINDING)
        self.assertEqual(proof["fixed_test_outcome"], "mixed")
        self.assertEqual(proof["counts"]["unverified"], 1)

    def test_a_timeout_cannot_be_hidden_by_an_earlier_success(self):
        passing = self.passing
        timeout = replace(self.check, status="timeout", exit_code=None, stdout="")
        data = delivery_evidence(self.claims, None, acceptance=self.report(passing, timeout), **BINDING)
        proof = summarize_proof(**data, **BINDING)
        self.assertEqual(proof["fixed_test_outcome"], "unknown")
        self.assertEqual(proof["counts"]["unverified"], 1)

    def test_actual_unittest_discovery_with_and_without_a_test(self):
        (self.root / "unittest.ini").touch()  # A configuration file cannot shadow a module.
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
