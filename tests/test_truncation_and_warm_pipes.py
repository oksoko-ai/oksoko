"""Offline regression checks for answer validation and warm Codex startup."""

import unittest
from unittest.mock import Mock, patch

from oksoko import warm_codex
from oksoko.models import PermissionScope
from oksoko.runner import OUTPUT_TRUNCATION_MARKER
from oksoko.verification import is_truncated_answer, validate_work_result


class TruncationTests(unittest.TestCase):
    def test_inline_literal_in_explanation(self):
        for quote in ("`", "'", '"'):
            answer = f"The marker {quote}[truncated]{quote} indicates missing text."
            with self.subTest(answer=answer):
                self.assertTrue(validate_work_result("Explain the marker", answer).passed)
        self.assertFalse(is_truncated_answer('The literal "[truncated]" means that text is missing.'))

    def test_quoted_marker_with_prose_is_not_evidence_of_a_complete_answer(self):
        definition = "The marker `[truncated]` indicates missing text."
        for answer in (
            '"[truncated]" remaining risks were omitted.',
            "Partial review '[truncated]' continues here.",
            "The marker `[truncated]` indicates remaining risks were omitted.",
            "The marker `[truncated]` indicates missing text from this answer.",
            "The marker `[truncated]' indicates missing text.",
            "Remaining risks were omitted. " + definition,
            definition + " Remaining risks were omitted.",
            definition + '\n"[truncated]" more text',
            "Partial review" + OUTPUT_TRUNCATION_MARKER + "Next section",
        ):
            with self.subTest(answer=answer):
                report = validate_work_result("List the risks", answer)
                self.assertFalse(report.passed)
                self.assertEqual(report.category, "truncated")

    def test_ambiguous_or_real_cuts_still_require_review(self):
        explanation = "The marker `[truncated]` indicates missing text."
        for answer in (
            "[truncated] more text",
            "Partial result `[truncated]`",
            "Partial result '[truncated]'\nNext section",
            "Mismatched `[truncated]' in prose",
            "Partial `[truncated by Oksoko: 25 chars]` in prose",
            "Partial [truncated] before " + explanation,
            explanation + " [truncated]",
            explanation + " ... (omitted)",
            explanation + OUTPUT_TRUNCATION_MARKER,
            explanation + " …[truncated by Oksoko: 25 chars]",
            explanation + "\n```python",
        ):
            with self.subTest(answer=answer):
                report = validate_work_result("Explain the marker", answer)
                self.assertFalse(report.passed)
                self.assertEqual(report.category, "truncated")
        self.assertTrue(is_truncated_answer(explanation, joined=explanation + OUTPUT_TRUNCATION_MARKER))
        self.assertTrue(is_truncated_answer(explanation + "\n...", exhaustive=True))


class WarmPipeTests(unittest.TestCase):
    def test_unsupported_nonblocking_pipe_aborts_before_io_and_reaps_server(self):
        for error in (AttributeError, OSError, ValueError):
            with (
                self.subTest(error=error),
                patch.object(warm_codex, "_spawn") as spawn,
                patch.object(warm_codex, "get_platform") as platform,
                patch.object(warm_codex, "os") as os_api,
                patch.object(warm_codex.threading.Thread, "start") as start,
            ):
                proc = spawn.return_value
                os_api.set_blocking.side_effect = error
                with self.assertRaisesRegex(warm_codex.WarmCodexError, "nonblocking pipe support"):
                    warm_codex._AppServer(Mock(), PermissionScope.READ_ONLY, 1.0)
                os_api.set_blocking.assert_called_once_with(proc.stdin.fileno.return_value, False)
                start.assert_not_called()
                platform.return_value.terminate_process_group.assert_called_once_with(proc.pid, grace_seconds=0.2)
                proc.wait.assert_called_once()
                proc.stdin.close.assert_called_once()
                proc.stdout.close.assert_called_once()
