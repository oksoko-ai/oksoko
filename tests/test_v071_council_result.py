"""The default exit code describes execution. Strict mode also requires complete review."""

import io
from contextlib import redirect_stdout

from oksoko.adapters.fake import FakeScriptStep
from oksoko.cli import main
from test_v068_council_command import CouncilCommandCase


class CouncilResultTests(CouncilCommandCase):
    def test_incomplete_success_is_visible_and_strict_is_opt_in(self):
        result = self.council("run", "Review", "--members", "alpha,beta")
        self.assertEqual(result["status"], "completed")
        outcome = result["outcome"]
        self.assertTrue(outcome["execution_complete"])
        self.assertTrue(outcome["participation_complete"])
        self.assertTrue(outcome["coverage_complete"])
        self.assertFalse(outcome["decisions_complete"])
        self.assertFalse(outcome["complete"])
        strict = self.council("status", result["id"], "--strict", expected=3)
        self.assertEqual(strict, result)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["--project", str(self.repo), "council", "status", result["id"]],
                                  engine=self.engine), 0)
        self.assertIn("INCOMPLETE", out.getvalue())

    def test_complete_strict_and_failed_run_exit(self):
        self.alpha.enqueue(FakeScriptStep(stdout="first"))
        self.beta.enqueue(FakeScriptStep(stdout="second"))
        self.alpha.enqueue(FakeScriptStep(stdout='{"id":"alpha:SEG-1","disposition":"accepted"}\n'
                                                '{"id":"beta:SEG-1","disposition":"accepted"}'))
        result = self.council("run", "Review", "--members", "alpha,beta", "--strict")
        self.assertTrue(result["outcome"]["complete"])
        stopped = self.council("run", "Review", "--members", "alpha", "--strict", expected=1)
        self.assertFalse(stopped["outcome"]["execution_complete"])

    def test_failed_member_is_distinct_from_successful_quorum(self):
        self.gamma.enqueue(FakeScriptStep(returncode=1, stderr="fixture error"))
        result = self.council("run", "Review", "--strict", expected=3)
        self.assertEqual(result["status"], "completed")
        self.assertFalse(result["outcome"]["participation_complete"])
        self.assertEqual(result["outcome"]["rounds"]["1"], {"requested": 3, "reported": 2})
