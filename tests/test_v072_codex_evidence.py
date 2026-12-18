"""Unit tests for V072-RUNTIME-001: Codex JSONL evidence hardening and safe diagnostics."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

from oksoko.adapters.codex import CodexAdapter, CodexTurnEvidence
from oksoko.models import ErrorKind
from oksoko.runner import MAX_RECORD_BYTES, ProcessProgress, ProcessResult, ProcessRunner


def _proc(stdout: str, *, returncode: int = 0, stderr: str = "", stdout_truncated: bool = False,
          stdout_validation=None, stdout_json=None, output_incomplete: bool = False) -> ProcessResult:
    return ProcessResult(
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        timed_out=False,
        canceled=False,
        duration_seconds=0.1,
        pid=123,
        stdout_validation=stdout_validation,
        stdout_truncated=stdout_truncated,
        stdout_json=stdout_json,
        output_incomplete=output_incomplete,
    )


class CodexEvidenceTests(unittest.TestCase):
    def test_valid_stream_with_all_standard_items_succeeds(self):
        lines = [
            json.dumps({"type": "thread.started", "thread_id": "thr-1"}),
            json.dumps({"type": "turn.started"}),
            json.dumps({"type": "item.started", "item": {"id": "r1", "type": "reasoning", "text": "thinking"}}),
            json.dumps({"type": "item.updated", "item": {"id": "t1", "type": "todo_list", "items": []}}),
            json.dumps({"type": "item.completed", "item": {"id": "r1", "type": "reasoning", "text": "done"}}),
            json.dumps({"type": "item.completed", "item": {"id": "w1", "type": "web_search", "query": "docs"}}),
            json.dumps({"type": "item.completed", "item": {
                "id": "c1", "type": "command_execution", "command": "pytest", "status": "completed", "exit_code": 0,
            }}),
            json.dumps({"type": "item.completed", "item": {
                "id": "m1", "type": "agent_message", "text": "Final verified report",
            }}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 25}}),
        ]
        evidence = CodexTurnEvidence()
        progresses = [evidence.feed(line) for line in lines]
        self.assertEqual(evidence.result(), (True, None))
        self.assertIsNone(evidence.invalid_reason)
        self.assertIn(ProcessProgress.COMMAND_EXECUTION, progresses)
        self.assertIn(ProcessProgress.AGENT_MESSAGE, progresses)
        self.assertEqual(progresses[-1], ProcessProgress.TURN_COMPLETED)

        run = CodexAdapter().parse_output(_proc("\n".join(lines)))
        self.assertTrue(run.ok)
        self.assertEqual(run.error_kind, ErrorKind.NONE)
        self.assertEqual(run.output_text, "Final verified report")
        self.assertEqual(run.raw_metadata["usage_tokens"], 125)
        self.assertNotIn("parse_error", run.raw_metadata)
        self.assertNotIn("parse_error_detail", run.raw_metadata)

    def test_benign_codex_and_response_protocol_events_are_accepted_but_errors_fail_closed(self):
        benign_stream = [
            json.dumps({"type": "thread.started", "thread_id": "thr-2"}),
            json.dumps({"type": "response.created", "id": "resp_1"}),
            json.dumps({"type": "codex.session_meta", "version": "0.172.0"}),
            json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": "OK"}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}),
        ]
        ev = CodexTurnEvidence()
        for line in benign_stream:
            ev.feed(line)
        self.assertEqual(ev.result(), (True, None))
        self.assertIsNone(ev.invalid_reason)

        # response.failed / codex.error / response.* with error payload MUST fail closed.
        for bad_event in (
            {"type": "response.failed", "error": {"message": "server error"}},
            {"type": "codex.error", "message": "fatal codex error"},
            {"type": "response.completed", "error": {"message": "unexpected error"}},
        ):
            with self.subTest(bad_event=bad_event["type"]):
                bad = CodexTurnEvidence()
                bad.feed(json.dumps(bad_event))
                bad.feed(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}))
                ok, err = bad.result()
                self.assertFalse(ok)
                self.assertIsNotNone(err)

    def test_transient_reconnect_recovery_vs_fatal_errors(self):
        # Transient reconnect followed by clean turn.completed recovers.
        recovered = CodexTurnEvidence()
        recovered.feed(json.dumps({"type": "thread.started", "thread_id": "thr-3"}))
        recovered.feed(json.dumps({"type": "error", "message": "Reconnecting... 1/5 (stream disconnected)"}))
        recovered.feed(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": "Done"}}))
        recovered.feed(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 5}}))
        self.assertEqual(recovered.result(), (True, None))

        # Transient reconnect WITHOUT turn.completed MUST still fail closed.
        unrecovered = CodexTurnEvidence()
        unrecovered.feed(json.dumps({"type": "error", "message": "Reconnecting... 1/5 (stream disconnected)"}))
        ok, err = unrecovered.result()
        self.assertFalse(ok)
        self.assertIn("Reconnecting", err or "")

        # Non-reconnecting errors (auth, quota, policy, network, generic) MUST always fail closed.
        for kind, msg in (
            ("error", "429 quota exceeded"),
            ("error", "invalid api key"),
            ("error", "policy refusal"),
            ("error", "stream disconnected before completion"),
            ("error.network", "connection reset"),
            ("turn.failed", "turn failed"),
        ):
            with self.subTest(kind=kind, msg=msg):
                ev = CodexTurnEvidence()
                ev.feed(json.dumps({"type": kind, "message": msg}))
                ev.feed(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}))
                ok, err = ev.result()
                self.assertFalse(ok)
                self.assertIsNotNone(err)

    def test_strict_rejections_and_safe_invalid_reasons(self):
        secret = "sk-proj-SUPERSECRETVALUE1234567890abcdef"
        cases = [
            ("corrupt_json", [f"not json {secret}", '{"type":"turn.completed","usage":{}}'], "invalid_json"),
            ("duplicate_key", ['{"type":"turn.started","type":"turn.started"}', '{"type":"turn.completed","usage":{}}'],
             "duplicate_json_key"),
            ("non_object", [f'["{secret}"]', '{"type":"turn.completed","usage":{}}'], "non_object_json"),
            ("missing_type", [f'{{"payload":"{secret}"}}', '{"type":"turn.completed","usage":{}}'], "missing_event_type"),
            ("unexpected_type", [json.dumps({"type": "error_unknown", "message": secret}), '{"type":"turn.completed","usage":{}}'],
             "unexpected_event_type:<event>"),
            ("unexpected_secret_type", [json.dumps({"type": secret}), '{"type":"turn.completed","usage":{}}'],
             "unexpected_event_type:<event>"),
            ("duplicate_turn_completed", [
                '{"type":"turn.completed","usage":{"input_tokens":1}}',
                '{"type":"turn.completed","usage":{"input_tokens":2}}',
            ], "duplicate_turn_completed"),
            ("missing_usage", ['{"type":"turn.completed"}'], "missing_usage"),
            ("null_usage", ['{"type":"turn.completed","usage":null}'], "missing_usage"),
            ("missing_turn_completed", ['{"type":"thread.started","thread_id":"t1"}'], "missing_turn_completed"),
        ]
        for label, lines, expected_reason in cases:
            with self.subTest(case=label):
                ev = CodexTurnEvidence()
                for line in lines:
                    ev.feed(line)
                ok, err = ev.result()
                self.assertFalse(ok)
                self.assertIsNone(err)
                self.assertEqual(ev.invalid_reason, expected_reason)
                self.assertLessEqual(len(ev.invalid_reason), 48)
                self.assertNotIn(secret, ev.invalid_reason)

                run = CodexAdapter().parse_output(_proc("\n".join(lines)))
                self.assertFalse(run.ok)
                self.assertEqual(run.error_kind, ErrorKind.PROCESS_ERROR)
                self.assertEqual(run.raw_metadata.get("parse_error_detail"), expected_reason)
                self.assertIn(expected_reason, str(run.raw_metadata.get("parse_error")))
                self.assertNotIn(secret, str(run.raw_metadata.get("parse_error")))
                self.assertNotIn(secret, str(run.error_message))

    def test_oversized_record_and_truncated_stream_are_rejected_with_safe_reason(self):
        ev = CodexTurnEvidence()
        ev.feed(None)
        ev.feed('{"type":"turn.completed","usage":{}}')
        self.assertEqual(ev.result(), (False, None))
        self.assertEqual(ev.invalid_reason, "oversized_record")

        ev_big = CodexTurnEvidence()
        ev_big.feed(b"x" * (MAX_RECORD_BYTES + 1))
        self.assertEqual(ev_big.result(), (False, None))
        self.assertEqual(ev_big.invalid_reason, "oversized_record")

        # Truncated stream without streaming observer validation MUST fail closed.
        valid_lines = "\n".join([
            '{"type":"thread.started","thread_id":"t1"}',
            '{"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":1}}',
            "truncated-tail",
        ])
        run = CodexAdapter().parse_output(_proc(valid_lines, stdout_truncated=True))
        self.assertFalse(run.ok)
        self.assertEqual(run.raw_metadata.get("parse_error_detail"), "truncated_stream")

    def test_runner_logs_safe_observer_reason_while_omitting_managed_stdout(self):
        secret = "sk-proj-TOPSECRET9876543210abcdef"
        script = (
            "import json\n"
            f"print(json.dumps({{'type': 'custom_unknown_evt', 'secret': {secret!r}}}))\n"
            "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 1, 'output_tokens': 1}}))\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp) / "logs"
            runner = ProcessRunner(logs_dir)
            observer = CodexTurnEvidence()
            proc = runner.run(
                [sys.executable, "-c", script],
                cwd=Path(tmp),
                timeout_seconds=10,
                log_name="codex-managed-diag",
                on_start=lambda _pid: None,
                stdout_observer=observer,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout_validation, (False, None))
            self.assertEqual(observer.invalid_reason, "unexpected_event_type:<event>")
            log_text = Path(proc.log_path).read_text(encoding="utf-8")
            self.assertIn("observer_invalid_reason=unexpected_event_type:<event>", log_text)
            self.assertNotIn("custom_unknown_evt", log_text)
            self.assertIn("=== STDOUT ===\n[omitted]\n", log_text)
            self.assertNotIn(secret, log_text)


if __name__ == "__main__":
    unittest.main()
