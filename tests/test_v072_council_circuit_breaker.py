"""Regression tests for V072-RUNTIME-002: chair synthesis parse_error circuit breaker."""

from __future__ import annotations

import io
import json
import re
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from oksoko.adapters.base import RunResult
from oksoko.cli import main
from oksoko.council import Council, council_outcome
from oksoko.models import ErrorKind, PermissionScope
from test_v068_council_command import CouncilCommandCase


def _decision(finding_id: str, disposition: str = "accepted") -> str:
    return json.dumps({"id": finding_id, "disposition": disposition})


def _finding(description: str, evidence: str = "", number: str = "01") -> str:
    return f"F-{number} | solution.txt:1 | high | {description} | review evidence\n{evidence}"


class CouncilParseErrorCircuitBreakerTests(CouncilCommandCase):
    def _large_reports(self) -> dict[str, str]:
        filler = "evidence line for synthesis partitioning\n" * 240
        return {
            "alpha": _finding("First issue", filler, "01"),
            "beta": _finding("Second issue", filler, "01"),
            "gamma": _finding("Third issue", filler, "01"),
        }

    def _run_with_chair_behavior(self, reports: dict[str, str], chair_outcomes: list[str], *, fix: bool = False):
        """Simulate a multi-packet council where chair calls follow `chair_outcomes` ('ok' or 'parse_error')."""
        self.chair_calls = []
        self.writer_calls = 0
        council = Council(self.engine, self.repo)
        review_count = 0

        def delegate(*args, spec, _council_evidence=None, **kwargs):
            nonlocal review_count
            if spec.permission_scope == PermissionScope.WORKSPACE_WRITE:
                self.writer_calls += 1
                return {"task_id": "write-1", "status": "needs_review", "deliverable_manifest": {"ok": True}}
            if review_count < len(reports):
                review_count += 1
                return {
                    "task_id": f"rev-{review_count}",
                    "status": "succeeded",
                    "final_message": reports[spec.provider],
                }
            idx = len(self.chair_calls)
            outcome = chair_outcomes[idx] if idx < len(chair_outcomes) else "parse_error"
            self.chair_calls.append((idx + 1, outcome, spec.description))
            task_id = f"chair-{idx + 1}"
            if outcome == "parse_error":
                if _council_evidence is not None:
                    _council_evidence["result"] = RunResult(
                        provider=spec.provider,
                        ok=False,
                        output_text="",
                        error_kind=ErrorKind.PROCESS_ERROR,
                        error_message="Missing or invalid Codex turn completion (invalid_json)",
                        returncode=0,
                        raw_metadata={
                            "parse_error": "Missing or invalid Codex turn completion (invalid_json)",
                            "parse_error_detail": "invalid_json",
                        },
                    )
                return {
                    "task_id": task_id,
                    "status": "failed",
                    "error_kind": ErrorKind.PROCESS_ERROR.value,
                    "error_message": "Missing or invalid Codex turn completion (invalid_json)",
                }
            ids = list(dict.fromkeys(re.findall(r"(?:alpha|beta|gamma):F-\d+", spec.description)))
            output = "\n".join(_decision(fid) for fid in ids) or "Index received"
            return {"task_id": task_id, "status": "succeeded", "final_message": output}

        with (patch.object(council, "_eligible", side_effect=lambda names, **kw: (names, {})),
              patch.object(self.engine, "delegate_subtask", side_effect=delegate)):
            return council.run("Review solution", members=list(reports), chair="alpha",
                               auditor="gamma" if fix else None, fix=fix)

    def test_two_consecutive_parse_errors_trip_breaker_and_preserve_partial_decisions(self):
        reports = self._large_reports()
        # Call 1 (index packet): ok
        # Call 2 (packet 2 - alpha:F-01): ok -> records valid decision
        # Call 3 (packet 3 - beta:F-01 attempt 0): parse_error (consecutive=1)
        # Call 4 (packet 3 - beta:F-01 attempt 1): parse_error (consecutive=2) -> STOP!
        # Remaining packets (gamma:F-01, etc.) must NOT be called.
        summary = self._run_with_chair_behavior(
            reports,
            ["ok", "ok", "parse_error", "parse_error", "parse_error", "parse_error"],
            fix=False,
        )
        # Must stop after 2 successful calls + 2 consecutive parse_error calls (4 total, not 15!).
        self.assertEqual(len(self.chair_calls), 4)
        self.assertEqual([o for _, o, _ in self.chair_calls], ["ok", "ok", "parse_error", "parse_error"])
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["synthesis_status"], "incomplete")
        self.assertTrue(summary["unresolved_loss"])
        self.assertEqual(summary["stop_code"], "synthesis_parse_error")
        self.assertIn("2 consecutive", summary["reason"])
        # Earlier valid decision is preserved!
        self.assertEqual(summary["finding_tracking"]["alpha:F-01"]["disposition"], "accepted")
        # Missing findings are explicitly recorded.
        missing = summary["missing_findings"]
        self.assertTrue(missing["not_delivered"] or missing["unaddressed"])
        self.assertIn("gamma:F-01", missing["not_delivered"])
        # --strict exits 3 on incomplete synthesis!
        outcome = council_outcome(summary)
        self.assertFalse(outcome["decisions_complete"])
        self.assertFalse(outcome["complete"])
        with redirect_stdout(io.StringIO()):
            strict_exit = main(
                ["--project", str(self.repo), "council", "status", summary["id"], "--strict"],
                engine=self.engine,
            )
        self.assertEqual(strict_exit, 3)

    def test_two_consecutive_parse_errors_across_different_packets_trip_breaker_and_block_fix(self):
        reports = self._large_reports()
        # Use a chair sequence where moving from packet 2 to packet 3 does NOT reset consecutive_parse_errors:
        # Call 1 (index): ok
        # Call 2 (packet 2): ok (alpha:F-01 accepted)
        # Call 3 (packet 3 attempt 0): parse_error (consecutive=1)
        # Call 4 (packet 3 attempt 1): parse_error (consecutive=2) -> trips breaker
        # With fix=True, writer must NEVER be invoked!
        summary = self._run_with_chair_behavior(
            reports,
            ["ok", "ok", "parse_error", "parse_error", "ok", "ok"],
            fix=True,
        )
        self.assertEqual(len(self.chair_calls), 4)
        self.assertEqual(self.writer_calls, 0)
        self.assertEqual(summary["status"], "stopped")
        self.assertEqual(summary["synthesis_status"], "incomplete")
        self.assertTrue(summary["unresolved_loss"])
        self.assertEqual(summary["stop_code"], "synthesis_parse_error")
        self.assertEqual(summary["finding_tracking"]["alpha:F-01"]["disposition"], "accepted")

    def test_single_parse_error_followed_by_success_resets_counter(self):
        reports = self._large_reports()
        # Pattern: ok (index), parse_error, ok (packet 2), parse_error, ok (packet 3), parse_error, ok (packet 4)
        # Never 2 consecutive parse_errors -> must complete all packets validly!
        summary = self._run_with_chair_behavior(
            reports,
            ["ok", "parse_error", "ok", "parse_error", "ok", "parse_error", "ok"],
            fix=False,
        )
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["synthesis_status"], "valid")
        self.assertFalse(summary["unresolved_loss"])
        self.assertNotIn("stop_code", summary)
        for fid in ("alpha:F-01", "beta:F-01", "gamma:F-01"):
            self.assertEqual(summary["finding_tracking"][fid]["disposition"], "accepted")
        with redirect_stdout(io.StringIO()):
            strict_exit = main(
                ["--project", str(self.repo), "council", "status", summary["id"], "--strict"],
                engine=self.engine,
            )
        self.assertEqual(strict_exit, 0)

    def test_consecutive_parse_error_does_not_reset_across_packet_boundary(self):
        reports = self._large_reports()
        # Verify moving from one packet to the next does NOT reset consecutive_parse_errors.
        # Force packet 3 to only have 1 attempt by exhausting retries_left on earlier packets,
        # or by having packet 2 succeed, packet 3 fail on attempt 0 (1), succeed on attempt 1 (0)...
        # Wait: even simpler, test that after 8 retries are consumed (1 parse_error + 1 ok per retry),
        # the next packet's single parse_error + following packet's first parse_error = 2 consecutive across packets!
        # Let's build 11 findings across reports so there are > 10 packets.
        filler = "evidence line for cross-packet test\n" * 240
        many_reports = {
            "alpha": "\n".join(_finding(f"Alpha {i}", filler, f"{i:02d}") for i in range(1, 6)),
            "beta": "\n".join(_finding(f"Beta {i}", filler, f"{i:02d}") for i in range(1, 6)),
            "gamma": "\n".join(_finding(f"Gamma {i}", filler, f"{i:02d}") for i in range(1, 3)),
        }
        # 1 index ok + 8 packets of (parse_error, ok) consuming all 8 retries_left (never 2 consecutive),
        # then packet 10: parse_error (retries_left==0 so moves to packet 11!),
        # then packet 11: parse_error -> 2 consecutive across packet 10 and packet 11 -> TRIPS!
        outcomes = ["ok"] + ["parse_error", "ok"] * 8 + ["parse_error", "parse_error", "ok", "ok"]
        summary = self._run_with_chair_behavior(many_reports, outcomes, fix=False)
        self.assertEqual(len(self.chair_calls), 1 + 16 + 2)
        self.assertEqual(summary["synthesis_status"], "incomplete")
        self.assertTrue(summary["unresolved_loss"])
        self.assertEqual(summary["stop_code"], "synthesis_parse_error")
        # Earlier packets' decisions were preserved.
        self.assertEqual(summary["finding_tracking"]["alpha:F-01"]["disposition"], "accepted")


if __name__ == "__main__":
    unittest.main()
