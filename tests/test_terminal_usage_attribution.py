"""Offline fixtures for provider-reported usage on a single launch."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from oksoko.adapters.base import BoundedJsonObserver, RunRequest, reported_usage_tokens
from oksoko.adapters.claude import ClaudeStreamObserver
from oksoko.adapters.codex import CodexAdapter, CodexTurnEvidence
from oksoko.mcp_attribution import task_evidence
from oksoko.models import Role, TaskStatus
from oksoko.runner import ProcessResult, ProcessRunner, _TerminalReport, capture_terminal_report


CODEX = {"input_tokens": 1000, "cached_input_tokens": 810, "output_tokens": 12}
CLAUDE = {"input_tokens": 40, "cache_read_input_tokens": 810, "cache_creation_input_tokens": 150,
          "output_tokens": 12}


def turn(usage):
    return json.dumps({"type": "turn.completed", "usage": usage}).encode()


def claude_result(usage):
    return json.dumps({"type": "result", "subtype": "success", "is_error": False,
                       "session_id": "fixture", "result": "Done", "usage": usage}).encode()


class TerminalUsageTests(unittest.TestCase):
    def test_codex_reads_are_part_of_input_and_replaying_the_record_is_idempotent(self):
        report = _TerminalReport(CodexTurnEvidence())
        raw = turn({**CODEX, "total_tokens": 1012, "private": "discard-me"})
        for _ in range(2):
            report._read(raw, event_stream=True)
            self.assertEqual(report.result(), CODEX)
        self.assertEqual(reported_usage_tokens(CODEX, provider="codex"), 1012)

    def test_only_explicit_bounded_counters_survive(self):
        for key in CODEX:
            for bad in (None, True, False, -1, 1.5, "810", 2**60, [], {}):
                with self.subTest(key=key, bad=bad):
                    report = _TerminalReport(CodexTurnEvidence())
                    report._read(turn({**CODEX, key: bad}), event_stream=True)
                    self.assertNotIn(key, report.result())
                    self.assertIn("output_tokens" if key != "output_tokens" else "input_tokens", report.result())
        for usage in ({}, {"input_tokens": 0, "output_tokens": 0}, dict.fromkeys(CODEX, 0)):
            report = _TerminalReport(CodexTurnEvidence())
            report._read(turn(usage), event_stream=True)
            self.assertEqual(report.result(), usage)
        self.assertIsNone(reported_usage_tokens({"input_tokens": 2**60 - 1, "output_tokens": 1}))

    def test_untrusted_labels_and_nonterminal_usage_are_not_captured(self):
        report = _TerminalReport(CodexTurnEvidence())
        report._read(b'{"type":"thread.started","model":"unsafe value","usage":{"input_tokens":55}}',
                     event_stream=True)
        report._read(b'{"type":"response.completed","usage":{"input_tokens":999}}', event_stream=True)
        report._read(turn(CODEX), event_stream=True)
        report._read(b'{"type":"thread.started","model":"later"}', event_stream=True)
        self.assertEqual(report.result(), CODEX)

    def test_codex_read_aliases_must_agree_and_fit_input(self):
        pair = {"input_tokens": 1000, "output_tokens": 12}
        for usage, expected in (
            ({**pair, "input_tokens_details": {"cached_tokens": 810}}, CODEX),
            ({**CODEX, "input_tokens_details": {"cached_tokens": 810}}, CODEX),
            ({**CODEX, "input_tokens_details": {"cached_tokens": 800}}, pair),
            ({**CODEX, "input_tokens_details": {"cached_tokens": False}}, pair),
            ({**pair, "cached_input_tokens": 1001}, pair),
            ({**pair, "cache_creation_input_tokens": 100, "cached_tokens": 10}, pair),
        ):
            with self.subTest(usage=usage):
                report = _TerminalReport(CodexTurnEvidence())
                report._read(turn(usage), event_stream=True)
                self.assertEqual(report.result(), expected)
        self.assertIsNone(reported_usage_tokens({**CODEX, "total_tokens": 1822}, provider="codex"))

    def test_duplicate_keys_and_conflicting_turns_do_not_produce_adapter_usage(self):
        duplicate = b'{"type":"turn.completed","usage":{"cached_input_tokens":0,"cached_input_tokens":5}}'
        for raw in (duplicate, turn(CODEX) + b"\n" + turn({"output_tokens": 2})):
            report = _TerminalReport(CodexTurnEvidence())
            for line in raw.splitlines():
                report.feed(line)
            self.assertEqual(report.result(), {})
            parsed = CodexAdapter().parse_output(ProcessResult(0, raw.decode(), "", False, False, 0, 1))
            self.assertFalse(parsed.ok)
            self.assertFalse(set(parsed.raw_metadata) & {*CODEX, "usage_tokens"})

    def test_claude_reads_and_writes_are_separate_from_uncached_input(self):
        for usage, total in ((CLAUDE, 1012), ({**CLAUDE, "cache_creation_input_tokens": 0}, 862),
                             ({"input_tokens": 40, "output_tokens": 12, "cache_creation_input_tokens": 150}, None)):
            observer = BoundedJsonObserver("claude")
            report = _TerminalReport(observer)
            raw = claude_result(usage)
            report.feed(raw[:20])
            report.feed(raw[20:])
            self.assertEqual(observer.result(), (True, None))
            self.assertEqual(report.result(), usage)
            self.assertEqual(report.result(), usage)
            self.assertFalse(report.buffer)
            self.assertEqual(observer.output_summary(1024).metadata.get("usage_tokens"), total)

    def test_resumed_json_session_does_not_bill_the_entire_session_again(self):
        from oksoko.adapters.claude import ClaudeAdapter

        observer = ClaudeAdapter()._request_observer(SimpleNamespace(resume_session_id="prior"))
        report = _TerminalReport(observer)
        report.feed(claude_result(CLAUDE))
        self.assertEqual(observer.result(), (True, None))
        summary = observer.output_summary(1024)
        self.assertNotIn("usage_tokens", summary.metadata)
        self.assertEqual(report.result(summary), {})

    def test_invalid_claude_cache_counters_do_not_replace_valid_siblings(self):
        for key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
            for bad in (None, -1, True, 2**60, "0"):
                observer = BoundedJsonObserver("claude")
                report = _TerminalReport(observer)
                report.feed(claude_result({**CLAUDE, key: bad}))
                self.assertEqual(observer.result(), (True, None))
                summary = observer.output_summary(1024)
                self.assertEqual(report.result(summary), {k: v for k, v in CLAUDE.items() if k != key})
                self.assertNotIn("usage_tokens", summary.metadata)

    def test_stream_ignores_nonterminal_usage_and_pool_observations(self):
        observer = ClaudeStreamObserver()
        report = _TerminalReport(observer)
        raw = b'{"type":"assistant","usage":{"input_tokens":9000}}\n{"type":"rate_limit_event"}\n'
        report.feed(raw + claude_result(CLAUDE))
        for _ in range(2):
            self.assertEqual(observer.result(), (True, None))
            summary = observer.output_summary(1024)
            self.assertEqual(report.result(summary), CLAUDE)
            metadata = summary.metadata
            self.assertEqual({key: metadata[key] for key in CLAUDE}, CLAUDE)
            self.assertEqual(metadata["usage_tokens"], 1012)

    def test_multiple_claude_results_do_not_fabricate_per_attempt_usage(self):
        observer = ClaudeStreamObserver()
        report = _TerminalReport(observer)
        report.feed(claude_result(CLAUDE) + b"\n" + claude_result({**CLAUDE, "input_tokens": 5000}))
        self.assertEqual(observer.result(), (True, None))
        summary = observer.output_summary(1024)
        self.assertEqual(summary.text, "Done")
        self.assertEqual(report.result(summary), {})
        self.assertFalse(set(summary.metadata) & {*CLAUDE, "usage_tokens"})

    def test_local_cli_capture_omits_private_values_and_resumed_session_totals(self):
        raw = b"\n".join((
            b'{"type":"thread.started","thread_id":"fixture"}', b'{"type":"turn.started"}',
            b'{"type":"response.completed","usage":{"input_tokens":9999}}',
            b'{"type":"item.completed","item":{"type":"agent_message","text":"Done"}}',
            turn({**CODEX, "private": "discard-me"}),
        ))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner = ProcessRunner(root / "logs")
            adapter = CodexAdapter()
            for resume in (None, "fixture"):
                request = RunRequest("fixture", root, resume_session_id=resume, model="plan", effort="low")
                with capture_terminal_report(True) as report:
                    proc = runner.run(
                        [sys.executable, "-c", "import sys; print(sys.argv[1])", raw.decode()],
                        cwd=root, stdout_observer=adapter._request_observer(request),
                        log_name="fixture", on_start=lambda pid: None, timeout_seconds=10,
                    )
                parsed = adapter.parse_output(proc)
                self.assertTrue(parsed.ok)
                self.assertEqual(report, {} if resume else CODEX)
                self.assertEqual(parsed.raw_metadata.get("usage_tokens"), None if resume else 1012)
                self.assertEqual({k: v for k, v in parsed.raw_metadata.items() if k in CODEX}, report)
                self.assertNotIn("discard-me", str(parsed.raw_metadata))
                self.assertNotIn("discard-me", Path(proc.log_path).read_text(encoding="utf-8"))


class UsageAttributionTests(unittest.TestCase):
    def evidence(self, *reports):
        task = SimpleNamespace(task_id="task", project_id="project", role=Role.WORKER, status=TaskStatus.SUCCEEDED,
                               execution_spec={}, assigned_provider="fixture")
        store = Mock()
        store.list_events.return_value = []
        store.list_attributed_attempts.return_value = [
            dict(attempt_id=f"attempt-{index}", attempt_number=index, provider="fixture", model="planned",
                 effort="high", started_at=None, finished_at=None, status=status, launch_acknowledged=launched,
                 report=report if isinstance(report, str) else json.dumps(report),
                 before_quota=json.dumps({"observed_at": "2026-01-01T00:00:00Z", "input_tokens": 99999,
                                          "windows": [{"name": "daily", "remaining_pct": 65}]}))
            for index, (launched, status, report) in enumerate(reports, 1)
        ]
        result = task_evidence(store, task)
        self.assertEqual(result, task_evidence(store, task))
        self.assertNotIn("99999", json.dumps(result))
        return result

    def test_retries_keep_only_acknowledged_attempt_evidence(self):
        result = self.evidence((False, "failed", CODEX), (True, "canceled", CODEX), (True, "succeeded", CLAUDE))
        self.assertEqual(result["acknowledged_launches"], 2)
        self.assertIsNone(result["provider_call_count"])
        refused, first, retry = result["attempts"]
        self.assertEqual(refused["reported_tokens"]["input"], "unknown")
        self.assertEqual(refused["reported_cache"]["read"], "unknown")
        self.assertEqual(first["reported_tokens"], {"input": 1000, "output": 12})
        self.assertEqual(first["reported_cache"], {"read": 810, "write": "unknown", "included_in_input": True})
        self.assertEqual(retry["reported_cache"], {"read": 810, "write": 150, "included_in_input": False})
        self.assertEqual(retry["reported"], {"profile": None, "model": None, "effort": None})
        self.assertEqual(retry["account_quota_observations"][0]["windows"][0]["remaining_pct"], 65)

    def test_unknown_legacy_and_conflicting_cache_evidence(self):
        for report in ({"input_tokens": 7}, {**CODEX, "cached_input_tokens": 1001},
                       {**CODEX, "cache_read_input_tokens": 100}, {"cache_creation_input_tokens": True},
                       '{"cached_input_tokens":2,"cached_input_tokens":3}'):
            with self.subTest(report=report):
                attempt, = self.evidence((True, "succeeded", report))["attempts"]
                self.assertEqual(attempt["reported_cache"], {"read": "unknown", "write": "unknown",
                                                             "included_in_input": None})
        attempt, = self.evidence((True, "succeeded", {"cache_creation_input_tokens": 0}))["attempts"]
        self.assertEqual(attempt["reported_cache"], {"read": "unknown", "write": 0, "included_in_input": False})
