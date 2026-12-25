"""Regression tests for CODEX-01: path-aware Codex `duplicate_json_key` observer hardening."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

from oksoko.adapters.codex import CodexAdapter, CodexTurnEvidence, safe_json_key_path
from oksoko.models import ErrorKind
from oksoko.runner import ProcessProgress, ProcessResult, ProcessRunner

SECRET = "sk-proj-SUPERSECRETVALUE1234567890abcdef"
OPAQUE_SECRET = "opaque_secret_token_xyz"
THREAD = '{"type":"thread.started","thread_id":"thr-dup"}'
MESSAGE = '{"type":"item.completed","item":{"id":"m1","type":"agent_message","text":"Done"}}'
COMPLETED = '{"type":"turn.completed","usage":{"input_tokens":3,"output_tokens":2}}'


def _proc(stdout: str) -> ProcessResult:
    return ProcessResult(
        returncode=0, stdout=stdout, stderr="", timed_out=False, canceled=False,
        duration_seconds=0.1, pid=123,
    )


def _feed(lines: list[str]) -> tuple[CodexTurnEvidence, list[object]]:
    evidence = CodexTurnEvidence()
    return evidence, [evidence.feed(line) for line in lines]


class ProtectedDuplicateKeyTests(unittest.TestCase):
    def assert_fails_closed(self, line: str, expected_path: str) -> None:
        lines = [THREAD, line, MESSAGE, COMPLETED]
        evidence, _ = _feed(lines)
        self.assertEqual(evidence.result(), (False, None))
        self.assertEqual(evidence.invalid_reason, "duplicate_json_key")
        self.assertEqual(evidence.duplicate_key_path, expected_path)
        summary = evidence.output_summary(4096)
        self.assertEqual(summary.metadata["invalid_reason"], "duplicate_json_key")
        self.assertEqual(summary.metadata["duplicate_key_path"], expected_path)
        self.assertNotIn("tolerated_duplicate_keys", summary.metadata)

        run = CodexAdapter().parse_output(_proc("\n".join(lines)))
        self.assertFalse(run.ok)
        self.assertEqual(run.error_kind, ErrorKind.PROCESS_ERROR)
        self.assertEqual(run.raw_metadata["parse_error_detail"], "duplicate_json_key")
        self.assertEqual(run.raw_metadata["parse_error_location"], expected_path)
        self.assertIn(f"duplicate_json_key at {expected_path}", run.raw_metadata["parse_error"])
        for text in (str(run.raw_metadata), str(run.error_message), str(summary.metadata)):
            self.assertNotIn(SECRET, text)

    def test_top_level_envelope_duplicates_fail_closed(self):
        cases = {
            "$.type": '{"type":"item.completed","type":"turn.completed","usage":{}}',
            "$.thread_id": '{"type":"thread.started","thread_id":"a","thread_id":"b"}',
            "$.session_id": '{"type":"thread.started","session_id":"a","session_id":"b"}',
            "$.error": '{"type":"error","error":{"message":"quota"},"error":null}',
            "$.usage": '{"type":"turn.completed","usage":{"input_tokens":1},"usage":{"input_tokens":2}}',
            "$.item": '{"type":"item.completed","item":{"id":"x"},"item":{"id":"y"}}',
            # Even unread top-level fields of benign events stay strict.
            "$.metadata": '{"type":"codex.session_meta","metadata":1,"metadata":2}',
        }
        for path, line in cases.items():
            with self.subTest(path=path):
                self.assert_fails_closed(line, path)

    def test_item_object_duplicates_fail_closed(self):
        cases = {
            "$.item.type": '{"type":"item.completed","item":{"id":"m","type":"reasoning","type":"agent_message",'
                           '"text":"forged"}}',
            "$.item.text": '{"type":"item.completed","item":{"id":"m","type":"agent_message","text":"a","text":"b"}}',
            "$.item.id": '{"type":"item.completed","item":{"id":"a","id":"b","type":"agent_message","text":"t"}}',
            "$.item.exit_code": '{"type":"item.completed","item":{"id":"c","type":"command_execution",'
                                '"command":"pytest","status":"completed","exit_code":1,"exit_code":0}}',
            "$.item.status": '{"type":"item.completed","item":{"id":"c","type":"command_execution",'
                             '"command":"pytest","status":"failed","status":"completed","exit_code":0}}',
            # Unknown item fields are still part of the protected item object.
            "$.item.<key>": '{"type":"item.completed","item":{"id":"c","type":"reasoning","extra":1,"extra":2}}',
            "$.item.error.message": '{"type":"item.completed","item":{"id":"c","type":"mcp_tool_call",'
                                    '"error":{"message":"a","message":"b"}}}',
            "$.item.changes[0].path": '{"type":"item.completed","item":{"id":"f","type":"file_change",'
                                      '"status":"completed","changes":[{"path":"a","path":"b"}]}}',
        }
        for path, line in cases.items():
            with self.subTest(path=path):
                self.assert_fails_closed(line, path)

    def test_error_and_usage_subtree_duplicates_fail_closed(self):
        cases = {
            "$.error.message": '{"type":"error","error":{"message":"quota exceeded","message":"Reconnecting"}}',
            "$.error.details.code": '{"type":"turn.failed","error":{"details":{"code":"a","code":"b"}}}',
            "$.usage.output_tokens": '{"type":"turn.completed","usage":{"input_tokens":1,"output_tokens":9,'
                                     '"output_tokens":0}}',
            "$.usage.input_tokens_details.cached_tokens": '{"type":"turn.completed","usage":{"input_tokens":1,'
                                                          '"input_tokens_details":{"cached_tokens":1,'
                                                          '"cached_tokens":2}}}',
        }
        for path, line in cases.items():
            with self.subTest(path=path):
                self.assert_fails_closed(line, path)

    def test_protected_duplicate_wins_over_earlier_tolerated_one_in_same_record(self):
        line = ('{"type":"item.completed","item":{"id":"m","type":"mcp_tool_call",'
                '"arguments":{"q":1,"q":2},"status":"completed","status":"failed"}}')
        self.assert_fails_closed(line, "$.item.status")

    def test_first_protected_duplicate_path_is_kept(self):
        evidence, _ = _feed([
            '{"type":"turn.started","type":"turn.started"}',
            '{"type":"error","error":{"message":"a","message":"b"}}',
        ])
        self.assertEqual(evidence.invalid_reason, "duplicate_json_key")
        self.assertEqual(evidence.duplicate_key_path, "$.type")

    def test_other_invalid_reason_does_not_get_a_duplicate_path(self):
        evidence, _ = _feed(['not json', '{"type":"turn.started","type":"turn.started"}', COMPLETED])
        self.assertEqual(evidence.invalid_reason, "invalid_json")
        self.assertIsNone(evidence.duplicate_key_path)
        self.assertNotIn("duplicate_key_path", evidence.output_summary(4096).metadata)


class TolerantNestedDuplicateKeyTests(unittest.TestCase):
    BENIGN = [
        ('{"type":"item.completed","item":{"id":"t1","type":"mcp_tool_call","server":"docs","tool":"search",'
         '"status":"completed","arguments":{"query":"a","query":"b"},'
         '"result":{"content":[{"type":"text","type":"text","text":"r"}]}}}'),
        '{"type":"codex.session_meta","metadata":{"source":"cli","source":"exec"}}',
        '{"type":"item.updated","item":{"id":"td","type":"todo_list","items":[{"text":"a","text":"b"}]}}',
    ]

    def test_benign_nested_duplicates_do_not_fail_a_clean_turn(self):
        lines = [THREAD, *self.BENIGN, MESSAGE, COMPLETED]
        evidence, progresses = _feed(lines)
        self.assertEqual(evidence.result(), (True, None))
        self.assertIsNone(evidence.invalid_reason)
        self.assertIsNone(evidence.duplicate_key_path)
        self.assertIn(ProcessProgress("mcp_tool_call"), progresses)
        self.assertEqual(progresses[-1], ProcessProgress.TURN_COMPLETED)
        expected = [
            {"event_type": "item.completed", "path": "$.item.arguments.<key>"},
            {"event_type": "item.completed", "path": "$.item.result.content[0].type"},
            {"event_type": "<event>", "path": "$.metadata.<key>"},
            {"event_type": "item.updated", "path": "$.item.items[0].text"},
        ]
        self.assertEqual(evidence.tolerated_duplicate_keys, expected)
        self.assertEqual(evidence.tolerated_duplicate_key_count, 4)
        summary = evidence.output_summary(4096)
        self.assertEqual(summary.metadata["tolerated_duplicate_keys"], expected)
        self.assertEqual(summary.metadata["tolerated_duplicate_key_count"], 4)

        run = CodexAdapter().parse_output(_proc("\n".join(lines)))
        self.assertTrue(run.ok)
        self.assertEqual(run.error_kind, ErrorKind.NONE)
        self.assertEqual(run.output_text, "Done")
        self.assertNotIn("parse_error", run.raw_metadata)
        self.assertEqual(run.raw_metadata["tolerated_duplicate_keys"], expected)
        self.assertEqual(run.raw_metadata["tolerated_duplicate_key_count"], 4)

    # Written by codex-cli 0.172.0 for each web search.
    WEB_SEARCH = [
        '{"type":"item.started","item":{"id":"item_1","type":"web_search","id":"exec-99dc922e","query":"",'
        '"action":{"type":"other"}}}',
        '{"type":"item.completed","item":{"id":"item_1","type":"web_search","id":"exec-99dc922e",'
        '"query":"https://docs.python.org","action":{"type":"open_page","url":"https://docs.python.org"},'
        '"results":[{"type":"text_result","title":"json"}]}}',
    ]

    def test_web_search_items_with_two_ids_do_not_fail_a_clean_turn(self):
        lines = [THREAD, *self.WEB_SEARCH, MESSAGE, COMPLETED]
        evidence, progresses = _feed(lines)
        self.assertEqual(evidence.result(), (True, None))
        self.assertEqual(progresses[1:3], [None, None])
        self.assertEqual(evidence.tolerated_duplicate_keys, [
            {"event_type": "item.started", "path": "$.item.id"},
            {"event_type": "item.completed", "path": "$.item.id"},
        ])
        run = CodexAdapter().parse_output(_proc("\n".join(lines)))
        self.assertTrue(run.ok)
        self.assertEqual((run.error_kind, run.output_text), (ErrorKind.NONE, "Done"))

    def test_only_the_repeated_id_of_a_web_search_is_tolerated(self):
        cases = {
            "$.item.type": '{"type":"item.completed","item":{"id":"a","type":"agent_message","id":"b",'
                           '"type":"web_search","text":"forged"}}',
            "$.item.status": '{"type":"item.completed","item":{"id":"a","type":"web_search","id":"b",'
                             '"status":"failed","status":"completed"}}',
            "$.item": '{"type":"item.completed","item":{"id":"a","type":"agent_message","text":"x"},'
                      '"item":{"id":"a","type":"web_search","id":"b"}}',
            "$.item.id": '{"type":"item.completed","item":{"id":"a","type":"mcp_tool_call","id":"b"}}',
            "$.item.error.code": '{"type":"item.completed","item":{"id":"a","type":"web_search","id":"b",'
                                 '"error":{"code":1,"code":2}}}',
        }
        for path, line in cases.items():
            with self.subTest(path=path):
                evidence, _ = _feed([THREAD, line, MESSAGE, COMPLETED])
                self.assertEqual(evidence.result(), (False, None))
                self.assertEqual(evidence.duplicate_key_path, path)
        for item in ('{"id":"a","id":"b"}', '{"id":"a","id":"b","type":["web_search"]}', '["web_search"]'):
            with self.subTest(item=item):
                evidence, _ = _feed([THREAD, '{"type":"item.completed","item":' + item + '}', MESSAGE, COMPLETED])
                self.assertEqual(evidence.result()[0], item.startswith("["))

    def test_clean_stream_records_no_duplicate_diagnostics(self):
        evidence, _ = _feed([THREAD, MESSAGE, COMPLETED])
        self.assertEqual(evidence.result(), (True, None))
        self.assertNotIn("tolerated_duplicate_keys", evidence.output_summary(4096).metadata)
        run = CodexAdapter().parse_output(_proc("\n".join([THREAD, MESSAGE, COMPLETED])))
        self.assertNotIn("tolerated_duplicate_keys", run.raw_metadata)

    def test_tolerated_duplicate_does_not_mask_terminal_errors_or_missing_completion(self):
        evidence, _ = _feed([THREAD, self.BENIGN[1]])
        self.assertEqual(evidence.result(), (False, None))
        self.assertEqual(evidence.invalid_reason, "missing_turn_completed")

        failed, _ = _feed([THREAD, '{"type":"response.failed","meta":{"a":1,"a":2},"error":{"message":"boom"}}',
                           COMPLETED])
        ok, err = failed.result()
        self.assertFalse(ok)
        self.assertIn("boom", err or "")

    def test_nested_duplicate_value_is_never_used_as_protocol_evidence(self):
        # A duplicated `type` under arguments must not turn a reasoning item into a message.
        evidence, progresses = _feed([
            THREAD,
            '{"type":"item.completed","item":{"id":"r","type":"reasoning","arguments":{"type":"x","type":"agent_message"},'
            '"payload":{"text":"a","text":"forged"}}}',
            COMPLETED,
        ])
        self.assertEqual(evidence.result(), (True, None))
        self.assertEqual(evidence.output_summary(4096).text, "")
        self.assertIsNone(progresses[1])

    def test_tolerated_diagnostics_are_bounded(self):
        many = '{"type":"codex.meta","meta":{' + ",".join(
            f'"k{i}":{{"v":1,"v":2}}' for i in range(40)) + '}}'
        evidence, _ = _feed([THREAD, many, MESSAGE, COMPLETED])
        self.assertEqual(evidence.result(), (True, None))
        self.assertEqual(evidence.tolerated_duplicate_key_count, 40)
        self.assertEqual(len(evidence.tolerated_duplicate_keys), 16)
        self.assertEqual(evidence.tolerated_duplicate_keys[0]["path"], "$.<key>.<key>.<key>")

    def test_deeply_nested_tolerated_duplicate_is_located_without_recursion(self):
        depth = 400
        line = ('{"type":"codex.meta","meta":' + '{"n":' * depth + '{"d":1,"d":2}' + "}" * depth + "}")
        evidence, _ = _feed([THREAD, line, MESSAGE, COMPLETED])
        self.assertEqual(evidence.result(), (True, None))
        path = evidence.tolerated_duplicate_keys[0]["path"]
        self.assertTrue(path.startswith("$.<key>.<key>.<key>"))
        self.assertTrue(path.endswith("..."))
        self.assertLessEqual(len(path), 128)


class SafeDiagnosticPathTests(unittest.TestCase):
    def test_path_formatting(self):
        self.assertEqual(safe_json_key_path(()), "$")
        self.assertEqual(safe_json_key_path(("item", "arguments", 0, "query")), "$.item.arguments[0].<key>")

    def test_unsafe_key_names_are_masked(self):
        for unsafe in (SECRET, OPAQUE_SECRET, "ghp_" + "A" * 36, "user's private note", "a" * 33, "naïve", "x.y", "", "1abc",
                       "line\nbreak", "$.item"):
            with self.subTest(unsafe=unsafe):
                self.assertEqual(safe_json_key_path(("metadata", unsafe)), "$.metadata.<key>")

    def test_secret_key_names_and_values_never_reach_diagnostics(self):
        benign = json.dumps({"type": "codex.meta", "meta": {}})[:-3] + (
            f'{{"{SECRET}":{{"token":"{SECRET}","token":"{SECRET}"}},"{SECRET}":1}}}}')
        protected = f'{{"type":"error","error":{{"{SECRET}":"{SECRET}","{SECRET}":"{SECRET}"}}}}'
        evidence, _ = _feed([THREAD, benign, MESSAGE, COMPLETED])
        self.assertEqual(evidence.result(), (True, None))
        self.assertEqual(evidence.tolerated_duplicate_keys, [
            {"event_type": "<event>", "path": "$.<key>.<key>"},
            {"event_type": "<event>", "path": "$.<key>.<key>.<key>"},
        ])
        lines = [THREAD, benign, protected, COMPLETED]
        evidence, _ = _feed(lines)
        self.assertEqual(evidence.invalid_reason, "duplicate_json_key")
        self.assertEqual(evidence.duplicate_key_path, "$.error.<key>")
        run = CodexAdapter().parse_output(_proc("\n".join(lines)))
        for text in (str(run.raw_metadata), str(run.error_message), str(evidence.output_summary(4096).metadata)):
            self.assertNotIn(SECRET, text)
            self.assertNotIn("SUPERSECRET", text)

    def test_opaque_secrets_are_masked_in_success_and_failure_diagnostics(self):
        benign = f'{{"type":"codex.{OPAQUE_SECRET}","metadata":{{"{OPAQUE_SECRET}":1,"{OPAQUE_SECRET}":2}}}}'
        protected = f'{{"type":"error","error":{{"{OPAQUE_SECRET}":1,"{OPAQUE_SECRET}":2}}}}'
        expected = [{"event_type": "<event>", "path": "$.metadata.<key>"}]
        for extra, ok, path in (([], True, None), ([protected], False, "$.error.<key>")):
            with self.subTest(ok=ok):
                lines = [THREAD, benign, *extra, MESSAGE, COMPLETED]
                evidence, _ = _feed(lines)
                self.assertEqual(evidence.result(), (ok, None))
                self.assertEqual(evidence.duplicate_key_path, path)
                self.assertEqual(evidence.tolerated_duplicate_keys, expected)
                summary = evidence.output_summary(4096)
                self.assertEqual(summary.metadata.get("duplicate_key_path"), path)
                run = CodexAdapter().parse_output(_proc("\n".join(lines)))
                self.assertEqual(run.ok, ok)
                self.assertEqual(run.raw_metadata.get("parse_error_location"), path)
                self.assertEqual(run.raw_metadata["tolerated_duplicate_keys"], expected)
                for diagnostic in (summary.metadata, run.raw_metadata, run.error_message):
                    self.assertNotIn(OPAQUE_SECRET, str(diagnostic))

    def test_runner_log_keeps_stable_reason_and_omits_raw_values(self):
        script = (
            "print('{\"type\":\"thread.started\",\"thread_id\":\"t\"}')\n"
            f"print('{{\"type\":\"item.completed\",\"item\":{{\"id\":\"m\",\"type\":\"agent_message\","
            f"\"text\":\"{SECRET}\",\"text\":\"forged\"}}}}')\n"
            "print('{\"type\":\"turn.completed\",\"usage\":{\"input_tokens\":1,\"output_tokens\":1}}')\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            observer = CodexTurnEvidence()
            proc = ProcessRunner(Path(tmp) / "logs").run(
                [sys.executable, "-c", script], cwd=Path(tmp), timeout_seconds=10,
                log_name="codex-dup-diag", on_start=lambda _pid: None, stdout_observer=observer,
            )
            self.assertEqual(proc.stdout_validation, (False, None))
            self.assertEqual(observer.duplicate_key_path, "$.item.text")
            log_text = Path(proc.log_path).read_text(encoding="utf-8")
            self.assertIn("observer_invalid_reason=duplicate_json_key\n", log_text)
            self.assertNotIn(SECRET, log_text)
            run = CodexAdapter().parse_output(proc)
            self.assertEqual(run.raw_metadata["parse_error_location"], "$.item.text")
            self.assertNotIn(SECRET, str(run.raw_metadata))


if __name__ == "__main__":
    unittest.main()
