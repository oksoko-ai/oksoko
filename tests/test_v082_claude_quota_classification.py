"""Offline Claude terminal rejections and SOLO replay safety."""

import gc
import json
import os
import unittest
from unittest.mock import patch

import test_rc5_stabilization as fixtures
from oksoko.adapters.claude import ClaudeAdapter, ClaudeStreamObserver
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.models import Availability, ErrorKind, Mode, PermissionScope, TaskStatus
from oksoko.platform import get_platform
from oksoko.runner import ProcessResult


SPEND = "You’ve hit your individual spend limit · resets Jan 1, 9am (Etc/UTC)"
EVENT = {"type": "rate_limit_event", "rate_limit_info": {
    "status": "rejected", "rateLimitType": "five_hour", "resetsAt": 1800000000,
}}


def terminal(text=SPEND, **extra):
    return json.dumps({"type": "result", "subtype": "success", "is_error": True, "result": text, **extra})


def parse(stdout="", stderr="", **kwargs):
    return ClaudeAdapter().parse_output(ProcessResult(1, stdout, stderr, False, False, 0, 1, **kwargs))


class ClaudeTerminalTests(unittest.TestCase):
    def test_native_rejection_is_not_an_answer(self):
        for fields in ({}, {"error": "rate_limit"}, {"error": {"type": "rate_limit_error"}},
                       {"subtype": "error_during_execution"}):
            with self.subTest(fields=fields):
                result = parse(terminal(**fields))
                self.assertEqual(result.error_kind, ErrorKind.QUOTA_EXHAUSTED)
                self.assertFalse(result.output_text)
                self.assertFalse(result.raw_metadata.get("result_produced"))
                self.assertNotIn(SPEND, repr(result))
                self.assertIsNone(result.retry_after_seconds)
                self.assertIn("classification_evidence", result.raw_metadata)

    def test_native_diagnostics(self):
        for message in (SPEND, "You've reached your usage limit. Resets at 9am",
                        "Rate limit exceeded", "Individual spend limit reached · resets 4pm"):
            for stdout, stderr in ((terminal(message), ""), (message, ""), ("", message)):
                with self.subTest(message=message, stderr=bool(stderr)):
                    self.assertEqual(parse(stdout, stderr).error_kind, ErrorKind.QUOTA_EXHAUSTED)
        self.assertEqual(parse(terminal("", error="rate_limit")).error_kind, ErrorKind.QUOTA_EXHAUSTED)

    def test_claude_code_limit_notices(self):
        reset = " · resets Jan 1 at 9am (Etc/UTC)"
        for message in (
            *(f"You've hit your {name}limit{reset}" for name in (
                "", "session ", "weekly ", "Opus ", "Sonnet ", "Fable 5 ", "usage ", "usage credit ",
                "individual spend ", "individual usage ", "org's monthly usage ")),
            f"You’ve hit your session limit{reset} · progress saved",
            "You've hit your monthly spend limit · raise it at claude.ai/settings/usage",
            "You've hit your org's monthly spend limit · run /usage-credits to ask your admin for a higher limit",
            "You've hit your monthly spend limit. Run /usage-credits to manage your limit and keep using "
            "Fable 5 or switch models to continue this chat.",
            "You've hit your monthly spend limit. /model to switch models.",
            "You've reached your Fable 5 limit.",
            f"You're out of usage credits{reset} · progress saved",
            "Your org is out of usage · contact your admin",
        ):
            for stdout, stderr in ((terminal(message), ""), ("", message)):
                with self.subTest(message=message, stderr=bool(stderr)):
                    result = parse(stdout, stderr)
                    self.assertEqual(result.error_kind, ErrorKind.QUOTA_EXHAUSTED)
                    self.assertFalse(result.raw_metadata.get("result_produced"))

    def test_api_error_status_reports_a_limit_with_unknown_wording(self):
        result = parse(terminal("Please slow down", api_error_status=429))
        self.assertEqual(result.error_kind, ErrorKind.QUOTA_EXHAUSTED)
        self.assertEqual(result.raw_metadata["classification_evidence"], "error_code")
        for status in (None, 400, 500, 529, "429"):
            with self.subTest(status=status):
                self.assertEqual(parse(terminal("Tool failed", api_error_status=status)).error_kind,
                                 ErrorKind.PROCESS_ERROR)
        self.assertEqual(parse(terminal("authentication_error", api_error_status=429)).error_kind,
                         ErrorKind.AUTH_REQUIRED)
        success = json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "done",
                              "api_error_status": None})
        self.assertEqual(ClaudeAdapter().parse_output(
            ProcessResult(0, success, "", False, False, 0, 1)).error_kind, ErrorKind.NONE)

    def test_terminal_quota_error_uses_stderr_retry_hint_if_missing_from_json(self):
        for stdout, stderr, cached_retry, expected in (
            (terminal(), "Retry-After: 42", 90, 42),
            (terminal(), "", 90, 90),
            (terminal("Rate limit exceeded. Retry-After: 12"), "Retry-After: 42", 90, 12),
        ):
            with self.subTest(stderr=stderr, expected=expected):
                result = parse(stdout, stderr, stderr_retry_after_seconds=cached_retry)
                self.assertEqual(result.error_kind, ErrorKind.QUOTA_EXHAUSTED)
                self.assertEqual(result.retry_after_seconds, expected)

        result = parse(terminal("Tool failed"), "Retry-After: 42", stderr_retry_after_seconds=90)
        self.assertEqual(result.error_kind, ErrorKind.PROCESS_ERROR)
        self.assertIsNone(result.retry_after_seconds)

    def test_error_envelopes_and_partial_results(self):
        envelope = json.dumps({"type": "error", "error": {"type": "rate_limit_error", "message": "masked"}})
        for result in (parse(envelope), parse(stderr=envelope)):
            self.assertEqual(result.error_kind, ErrorKind.QUOTA_EXHAUSTED)
            self.assertNotIn("masked", repr(result))
        for result in (parse(terminal("private answer\n" + SPEND)),
                       parse(terminal("private answer", is_error=False), SPEND)):
            self.assertEqual(result.error_kind, ErrorKind.QUOTA_EXHAUSTED)
            self.assertTrue(result.raw_metadata["result_produced"])
            self.assertNotIn("private answer", repr(result))

    def test_refusals_veto_quota(self):
        for message, expected in (
            ("authentication_error", ErrorKind.AUTH_REQUIRED), ("401 login required", ErrorKind.AUTH_REQUIRED),
            ("content_policy_violation", ErrorKind.POLICY_REFUSAL),
            ("Blocked by safety policy", ErrorKind.POLICY_REFUSAL),
        ):
            for stdout, stderr in ((terminal(message, error="rate_limit"), ""),
                                   (terminal(error=message), ""), (terminal(), message)):
                with self.subTest(message=message, stderr=bool(stderr)):
                    self.assertEqual(parse(stdout, stderr).error_kind, expected)

    def test_ambiguous_output_and_passive_events(self):
        for message in ("", "resets in 5 minutes", "Tool limit reached", "Inspect rate limit settings",
                        "Could not read the individual spend limit", "usage limit configuration",
                        "You've hit your tool limit · resets 3pm", "You've hit your recursion limit",
                        "You've hit your weekly limit when testing the parser",
                        "Your seat type doesn't include usage"):
            with self.subTest(message=message):
                self.assertEqual(parse(terminal(message)).error_kind, ErrorKind.PROCESS_ERROR)
                self.assertEqual(parse(message).error_kind, ErrorKind.PROCESS_ERROR)
        contradictory = terminal(is_error=False, subtype="error")
        self.assertEqual(parse(contradictory).error_kind, ErrorKind.PROCESS_ERROR)
        observer = ClaudeStreamObserver()
        observer.feed(json.dumps(EVENT))
        self.assertEqual(observer.result(), (False, None))
        self.assertNotIn("used_percentage", observer.rate_limit_events[0])
        self.assertEqual(parse(json.dumps(EVENT)).error_kind, ErrorKind.PROCESS_ERROR)

    def test_success_and_incomplete_output_do_not_trigger_quota(self):
        reply = terminal(is_error=False)
        self.assertTrue(ClaudeAdapter().parse_output(ProcessResult(0, reply, "", False, False, 0, 1)).ok)
        self.assertEqual(parse(terminal(), output_incomplete=True).error_kind, ErrorKind.PROCESS_ERROR)
        self.assertEqual(parse(terminal(), stderr_error_kind=ErrorKind.AUTH_REQUIRED).error_kind,
                         ErrorKind.AUTH_REQUIRED)

    def test_stream_preserves_prior_answer_without_retaining_content(self):
        stream = "\n".join((json.dumps(EVENT), terminal("private answer", is_error=False), terminal()))
        with patch.dict(os.environ, {"OKSOKO_CLAUDE_STREAM_JSON_PILOT": "1"}):
            result = parse(stream)
        self.assertEqual(result.error_kind, ErrorKind.QUOTA_EXHAUSTED)
        self.assertTrue(result.raw_metadata["result_produced"])
        self.assertNotIn("private answer", repr(result))


class ClaudeSoloTests(unittest.TestCase):
    setUp = fixtures.RC5StabilizationTests.setUp
    git = fixtures.RC5StabilizationTests.git
    engine = fixtures.RC5StabilizationTests.engine

    def run_solo(self, stdout, scope=PermissionScope.READ_ONLY):
        adapter = FakeAdapter("claude", script=[FakeScriptStep(returncode=1, stdout=stdout)])
        claude = ClaudeAdapter()
        adapter.binary_name = "claude"
        adapter.stdout_observer = claude.stdout_observer
        adapter.parse_output = claude.parse_output
        if os.name == "nt":
            get_platform().ensure_private_directory(self.root / "state")
        engine = self.engine(adapter)
        self.addCleanup(gc.collect)
        outcome = engine.run_managed_task(project_path=self.repo, prompt="Inspect fixture", mode=Mode.SOLO,
                                          permission_scope=scope, idempotent=False)
        self.assertEqual(len(adapter.calls), 1)
        self.assertEqual(outcome.task.error_kind, ErrorKind.QUOTA_EXHAUSTED)
        return outcome, engine

    def test_read_only_pauses_without_inventing_percentage(self):
        outcome, engine = self.run_solo(terminal())
        self.assertEqual(outcome.task.status, TaskStatus.PAUSED_QUOTA)
        snapshot = engine.store.get_quota_snapshot("claude")
        self.assertEqual(snapshot.availability, Availability.EXHAUSTED)
        self.assertIsNone(snapshot.bottleneck_remaining_pct())

    def test_started_write_requires_review(self):
        outcome, _ = self.run_solo(terminal(error="rate_limit"), PermissionScope.WORKSPACE_WRITE)
        self.assertEqual(outcome.task.status, TaskStatus.NEEDS_REVIEW)

    def test_separate_answer_requires_review(self):
        outcome, _ = self.run_solo(terminal("private answer", error="rate_limit"))
        self.assertEqual(outcome.task.status, TaskStatus.NEEDS_REVIEW)
        self.assertFalse(outcome.final_output)
