"""Exercise Codex final messages through managed Council dispatch and recovery."""

import json
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.fake import FakeScriptStep
from oksoko.council import Council
from test_v068_council_command import CouncilCommandCase, round_two_evaluation
from test_v071_council_round2 import synthesis
from test_v072_codex_evidence import _proc


SESSION = "fixture-provider-session"
FIRST_REPORT = "The panel shows three buttons."
SECOND_REPORT = "The setup has two phases."
WITHDRAWAL = "I withdraw the draft evaluation."


def codex_turn(*messages):
    events = [{"type": "thread.started", "thread_id": SESSION}]
    events.extend({"type": "item.completed", "item": {
        "type": "agent_message", "id": f"message-{index}", "text": message,
    }} for index, message in enumerate(messages))
    events.append({"type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 2}})
    return "\n".join(json.dumps(event) for event in events) + "\n"


class CouncilFinalMessageTests(CouncilCommandCase):
    def setUp(self):
        super().setUp()
        codex = CodexAdapter()
        self.enterContext(patch.object(self.alpha, "stdout_observer", codex.stdout_observer))
        self.enterContext(patch.object(self.alpha, "parse_output", codex.parse_output))

    def test_bare_completion_keeps_cli_output_but_yields_no_council_report(self):
        # A successful protocol envelope remains available to ordinary CLI callers.
        raw = codex_turn().splitlines()[-1]
        parsed = CodexAdapter().parse_output(_proc(raw))
        self.assertTrue(parsed.ok)
        self.assertEqual(parsed.output_text, raw)
        self.assertEqual(parsed.raw_metadata["usage_tokens"], 5)

        self.alpha.enqueue(FakeScriptStep(stdout=codex_turn()))
        self.beta._dynamic_handler = lambda req, count: FakeScriptStep(
            stdout=SECOND_REPORT if count == 1 else synthesis(req.prompt),
        )
        self.gamma.enqueue(FakeScriptStep(stdout="The indicator is green."))
        summary = Council(self.engine, self.repo).run("Compare panels.", chair="beta")
        member = summary["round_members"]["1"][0]
        self.assertEqual(member["provider"], "alpha")
        self.assertEqual(member["code"], "missing_report")
        self.assertNotIn("alpha", [row["provider"] for row in summary["round_reports"]["1"]])
        task = self.engine.store.get_task(member["task_id"])
        self.assertTrue(self.engine.store.completion_verified(task.task_id))
        self.assertFalse(task.result_summary)
        self.assertNotIn(SESSION, json.dumps(summary))

    def test_completed_round_two_uses_the_same_response_with_or_without_interruption(self):
        evaluation = round_two_evaluation(FIRST_REPORT, SECOND_REPORT)
        for messages, expected in (((evaluation, WITHDRAWAL), WITHDRAWAL),
                                   (("Review in progress.", evaluation), evaluation),
                                   ((evaluation, ""), None)):
            for interrupted in (False, True):
                with self.subTest(expected=expected, interrupted=interrupted):
                    self.alpha.enqueue(FakeScriptStep(stdout=codex_turn(FIRST_REPORT)))
                    self.alpha.enqueue(FakeScriptStep(stdout=codex_turn(*messages)))
                    self.beta.enqueue(FakeScriptStep(stdout=SECOND_REPORT))
                    self.beta.enqueue(FakeScriptStep(stdout=evaluation))
                    if expected == evaluation and not interrupted:
                        self.beta.enqueue(FakeScriptStep(stdout=synthesis("r2-1:SEG-1 r2-2:SEG-1")))
                    before = len(self.alpha.calls)
                    council = Council(self.engine, self.repo)
                    ids = []

                    def run():
                        return council.run("Compare panels.", members=["alpha", "beta"], chair="beta",
                                           rounds=2, on_start=ids.append)

                    if interrupted:
                        report = council._report

                        def stop_after_worker(*args, **kwargs):
                            result = report(*args, **kwargs)
                            if args[0]["phase"] == "round_2" and args[2]["provider"] == "alpha":
                                raise KeyboardInterrupt
                            return result

                        with (patch.object(council, "_report", side_effect=stop_after_worker),
                              self.assertRaises(KeyboardInterrupt)):
                            run()
                        summary = Council(self.engine, self.repo).retry(ids[0])
                    else:
                        summary = run()

                    part = summary["round_members"]["2"][0]["round_2_parts"]["all"]
                    receipt = Path(summary["directory"]) / "round-2-r2-1-all.md"
                    self.assertEqual(part["evaluation"], "evaluated" if expected == evaluation else "missing")
                    self.assertEqual(receipt.read_text(encoding="utf-8") if receipt.exists() else None, expected)
                    task = self.engine.store.get_task(part["task_id"])
                    attempt, = self.engine.store.list_attempts(task.task_id)
                    self.assertEqual(attempt["output_summary"], expected)
                    self.assertEqual(task.result_summary or None, expected)
                    self.assertEqual(len(self.alpha.calls) - before, 2)
