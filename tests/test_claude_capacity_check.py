"""Offline tests for the explicit, report-only Claude capacity check (`oksoko quota check-claude`)."""

from __future__ import annotations

import gc
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.context import ProviderContextError
from oksoko.adapters.registry import AdapterRegistry
from oksoko.claude_statusline import parse_rate_limit_event, read_quota, write_rate_limit_observation
from oksoko.cli import main
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine, QuotaAdmissionDenied, WorkerUnavailable
from oksoko.models import AgentProfile, Availability, QuotaSnapshot, QuotaWindow, TaskPriority
from oksoko.platform import get_platform
from oksoko.runner import ProcessResult


def _event(status: str, *, window="five_hour", used=None, reset=None) -> dict:
    info = {"status": status, "rateLimitType": window}
    if used is not None:
        info["utilization"] = used
    if reset is not None:
        info["resetsAt"] = reset
    return {"type": "rate_limit_event", "rate_limit_info": info}


def _result(text=".", *, error=False) -> dict:
    return {"type": "result", "subtype": "error" if error else "success", "is_error": error, "result": text}


def _lines(*items) -> str:
    return "".join(json.dumps(item) + "\n" for item in items)


class _CapacityFixture(unittest.TestCase):
    """Dedicated projectless fixture (no tests of its own); it shares nothing with other test modules."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(
            dir=os.environ.get("LOCALAPPDATA") if os.name == "nt" else None,
            ignore_cleanup_errors=os.name == "nt",
        )
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        state_base = self.root / "state"
        if os.name == "nt":
            # Windows runtime_guard verifies the ACL of an existing directory, so create it privately first.
            get_platform().ensure_private_directory(state_base)
        self.adapter = ClaudeAdapter()
        self.engine = OksokoEngine(paths=resolve_paths(state_base), registry=AdapterRegistry([self.adapter]))
        # Cleanups run LIFO: this runs before temporary.cleanup.
        self.addCleanup(self._release_engine)
        self.reset = int(time.time()) + 3600
        self.state = self.engine._expected_state_roots()[2]
        self.calls: list[dict] = []
        self.binary = "/fake/claude"
        self.env: dict[str, str] = {}
        self.context = SimpleNamespace(binary=self.binary, cwd=None, env=self.env, verify=Mock())
        self.discovery = SimpleNamespace(
            healthy=True, authenticated=True, billing=SimpleNamespace(mode="subscription"), quota_account=None,
        )

    def _release_engine(self):
        # Engine runtime locks must be released before Windows can remove the state directory.
        self.engine = self.state = None
        gc.collect()

    def _sibling_hold(self, account: str, name: str = "sibling") -> None:
        """Store a fresh runtime hold for another profile in a separately configured pool."""
        if self.engine.registry.get(name) is None:
            # Registered (never launched) so it has the same agent family but its own configured pool.
            self.engine.registry.register(
                ClaudeAdapter(), profile=AgentProfile(name, "claude", "anthropic", auth_profile=name, quota_pool=f"anthropic:{name}"),
            )
        now = datetime.now(timezone.utc)
        reset_at = (now + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.engine.store.save_quota_snapshot(QuotaSnapshot(
            name, Availability.EXHAUSTED, source="runtime_error_signal", confidence="high",
            account_scope=account, quota_pool=f"anthropic:{name}", auth_profile=name, ttl_seconds=900,
            windows=(QuotaWindow("runtime_limit", 0.0, reset_at=reset_at),),
        ))

    # -- helpers ---------------------------------------------------------------------------
    def _prepare(self, directory, *, project_root, expected_state_roots):
        self.assertEqual(directory, project_root)
        self.assertEqual(list(directory.iterdir()), [])
        self.context.cwd = directory
        self.context.binary, self.context.env = self.binary, self.env
        return self.context

    def _runner(self, events=(), terminal=None, *, timed_out=False, before=None, after=None, raw=None,
                returncode=None, stderr="", chunks=None):
        terminal = _result() if terminal is None else terminal

        def run(argv, **kwargs):
            self.calls.append({"argv": argv, **kwargs})
            if before:
                before()
            kwargs["launch_check"]()
            observer = kwargs["stdout_observer"]
            for chunk in (chunks if chunks is not None else [raw if raw is not None else _lines(*events, terminal)]):
                observer.feed(chunk)
            if after:
                after()
            from oksoko.adapters.base import StderrClassifier
            classifier = StderrClassifier()
            classifier.feed(stderr.encode("utf-8"))
            diagnostic = None if timed_out else classifier.result()
            return ProcessResult(
                returncode if returncode is not None else (1 if timed_out else 0), "", "", timed_out, False, 0, 1,
                stderr_error_kind=diagnostic.kind if diagnostic else None,
                stderr_retry_after_seconds=diagnostic.retry_after_seconds if diagnostic else None,
                stderr_refresh_failed=bool(diagnostic and diagnostic.refresh_failed),
                stdout_validation=observer.result(), stdout_json=observer.output_summary(4096),
            )

        return SimpleNamespace(run=run)

    def _check(self, runner=None, provider="claude"):
        unknown = QuotaSnapshot("claude", Availability.UNKNOWN)
        if runner is not None:
            self.engine.runner = runner
        with patch.object(self.engine.registry, "safe_probe_quota", return_value=unknown), \
             patch.object(self.adapter, "native_context", side_effect=self._prepare), \
             patch.object(self.adapter, "discover_native", return_value=self.discovery):
            return self.engine.check_claude_capacity(provider)

    def _cli(self, *args):
        with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()):
            code = main(["--json", *args], engine=self.engine)
        return code, json.loads(output.getvalue())

    def _hold(self):
        snapshot = self.engine.store.get_quota_snapshot("claude")
        return snapshot is not None and snapshot.availability == Availability.EXHAUSTED

    def _assert_nothing_recorded(self, report):
        self.assertFalse(report["quota_recorded"])
        self.assertEqual(report["evidence_scope"], "report_only")
        self.assertIsNone(self.engine.store.get_quota_snapshot("claude"))
        passive = read_quota(self.state, self.adapter.default_profile())
        self.assertEqual(passive.windows, ())
        self.assertNotIn(passive.availability, (Availability.EXHAUSTED, Availability.AVAILABLE))
        self.assertEqual(self.engine.store.list_projects(), [])



class ClaudeCapacityCheckTests(_CapacityFixture):
    # -- success without usage ---------------------------------------------------------------
    def test_allowed_reset_only_event_proves_success_without_a_percentage(self):
        report = self._check(self._runner([_event("allowed", reset=self.reset)]))
        self.assertEqual(report["status"], "accepted")
        self.assertEqual(len(self.calls), 1)
        event = report["rate_limit_events"][0]
        self.assertEqual((event["window"], event["status"]), ("5h", "allowed"))
        self.assertEqual(set(event), {"window", "status", "resets_at"})
        self.assertEqual(event["resets_at"], datetime.fromtimestamp(self.reset, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        self._assert_nothing_recorded(report)
        self.assertFalse(self.context.cwd.exists())

    def test_command_is_tool_free_isolated_and_bounded(self):
        self._check(self._runner())
        call = self.calls[0]
        argv = call["argv"]
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "user")
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("--no-session-persistence", argv)
        self.assertEqual(argv[argv.index("--mcp-config") + 1], '{"mcpServers":{}}')
        self.assertEqual(call["stdin_text"], "Reply with a single period only.\n")
        self.assertLessEqual(call["timeout_seconds"], 60)
        self.assertFalse(call["retain_raw_output"])
        self.assertTrue(callable(call["on_start"]))  # the runner's launch gate is established
        self.assertEqual(call["prepared_env"]["DISABLE_AUTOUPDATER"], "1")

    def test_cli_runs_without_a_registered_project_and_exit_codes_follow_status(self):
        self.engine.runner = self._runner([_event("allowed", reset=self.reset)])
        unknown = QuotaSnapshot("claude", Availability.UNKNOWN)
        with patch.object(self.engine.registry, "safe_probe_quota", return_value=unknown), \
             patch.object(self.adapter, "native_context", side_effect=self._prepare), \
             patch.object(self.adapter, "discover_native", return_value=self.discovery):
            code, data = self._cli("quota", "check-claude", "claude")
            self.assertEqual((code, data["status"], data["provider"]), (0, "accepted", "claude"))
            self.engine.runner = self._runner(terminal=_result("", error=True))
            code, data = self._cli("quota", "check-claude")
            self.assertEqual((code, data["status"]), (1, "unverified"))
        self.assertEqual(self.engine.store.list_projects(), [])

    # -- numbers are reported raw and never recorded --------------------------------------------
    def test_provider_number_is_reported_raw_and_not_recorded_or_converted(self):
        report = self._check(self._runner([_event("allowed_warning", used=92, reset=self.reset)]))
        self.assertEqual(report["status"], "accepted")
        event = report["rate_limit_events"][0]
        self.assertEqual(event["reported_utilization"], 92)
        self.assertNotIn("used_percentage", event)
        self.assertNotIn("remaining_percentage", event)
        self._assert_nothing_recorded(report)

    def test_success_never_invents_a_number_for_other_windows(self):
        report = self._check(self._runner([
            _event("allowed", window="seven_day", reset=self.reset),
            _event("allowed", used=0.4, reset=self.reset),
        ]))
        by_window = {event["window"]: event for event in report["rate_limit_events"]}
        self.assertNotIn("reported_utilization", by_window["7d"])
        self.assertEqual(by_window["5h"]["reported_utilization"], 0.4)
        self._assert_nothing_recorded(report)

    # -- exact classifications ------------------------------------------------------------------
    def test_explicit_rejection_is_reported_but_never_persisted_or_retried(self):
        report = self._check(self._runner(
            [_event("rejected", reset=self.reset)], _result("5-hour limit reached", error=True),
        ))
        self.assertEqual(report["status"], "quota_rejected")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(report["rate_limit_events"][0]["status"], "rejected")
        self.assertFalse(self._hold())
        self._assert_nothing_recorded(report)

    def test_timeout_with_a_rejected_event_is_unverified_without_evidence(self):
        report = self._check(self._runner([_event("rejected", reset=self.reset)], _result("", error=True), timed_out=True))
        self.assertEqual(report["status"], "unverified")
        self.assertTrue(report["timed_out"])
        self.assertEqual(report["rate_limit_events"], [])
        self.assertEqual(len(self.calls), 1)
        self._assert_nothing_recorded(report)

    def test_rejected_event_with_a_successful_reply_is_conflicting(self):
        report = self._check(self._runner([_event("rejected", reset=self.reset)]))
        self.assertEqual((report["status"], report["error_kind"]), ("unverified", "conflicting_result"))
        self.assertEqual(report["rate_limit_events"], [])
        self._assert_nothing_recorded(report)

    def test_allowed_event_with_an_unexpected_reply_is_unverified(self):
        report = self._check(self._runner([_event("allowed", used=10, reset=self.reset)], _result("hello")))
        self.assertEqual((report["status"], report["error_kind"]), ("unverified", "unexpected_reply"))
        self.assertEqual(report["rate_limit_events"], [])
        self._assert_nothing_recorded(report)

    def test_missing_terminal_result_is_unverified(self):
        report = self._check(self._runner(raw=_lines(_event("allowed", reset=self.reset))))
        self.assertEqual(report["status"], "unverified")
        self.assertEqual(report["rate_limit_events"], [])

    def test_unclassified_failure_is_unverified(self):
        report = self._check(self._runner(terminal=_result("boom", error=True)))
        self.assertEqual(report["status"], "unverified")
        self.assertEqual(len(self.calls), 1)
        self._assert_nothing_recorded(report)

    # -- adversarial stream structure (independent of the exit code) --------------------------------
    def _assert_unverified(self, report, kind):
        self.assertEqual((report["status"], report["error_kind"]), ("unverified", kind))
        self.assertEqual(report["rate_limit_events"], [])
        self._assert_nothing_recorded(report)

    def test_rejection_without_any_terminal_result_is_not_a_confirmed_rejection(self):
        for code in (0, 1):
            with self.subTest(returncode=code):
                report = self._check(self._runner(raw=_lines(_event("rejected", reset=self.reset)), returncode=code))
                self._assert_unverified(report, "missing_terminal_result")

    def test_rejection_with_a_successful_terminal_is_conflicting_even_on_nonzero_exit(self):
        for code in (0, 1):
            with self.subTest(returncode=code):
                report = self._check(self._runner([_event("rejected", reset=self.reset)], returncode=code))
                self._assert_unverified(report, "conflicting_result")

    def test_malformed_terminal_result_is_never_a_rejection_or_success(self):
        malformed = {"type": "result", "subtype": "success", "is_error": False, "result": 5}
        for events in ((), (_event("rejected", reset=self.reset),)):
            with self.subTest(events=len(events)):
                report = self._check(self._runner(events, malformed))
                self._assert_unverified(report, "invalid_terminal_result")

    def test_quota_error_followed_by_a_successful_terminal_is_conflicting(self):
        raw = _lines(_event("rejected", reset=self.reset), _result("5-hour limit reached", error=True), _result())
        self._assert_unverified(self._check(self._runner(raw=raw)), "conflicting_result")

    def test_duplicate_successful_terminals_are_conflicting(self):
        self._assert_unverified(self._check(self._runner(raw=_lines(_result(), _result()))), "conflicting_result")

    def test_a_rejection_evicted_from_the_bounded_event_list_still_conflicts(self):
        events = [_event("rejected", reset=self.reset)] + [_event("allowed", reset=self.reset)] * 40
        report = self._check(self._runner(events))
        self._assert_unverified(report, "conflicting_result")

    def test_an_undecodable_record_that_may_be_a_terminal_result_is_ambiguous(self):
        raw = _lines(_event("allowed", reset=self.reset)) + '{"type": "result", "type": "result"}\n' + _lines(_result())
        self._assert_unverified(self._check(self._runner(raw=raw)), "conflicting_result")

    def test_unterminated_final_record_is_still_counted(self):
        raw = _lines(_result()) + json.dumps(_result())  # no trailing newline on the second
        self._assert_unverified(self._check(self._runner(raw=raw)), "conflicting_result")

    def test_classified_policy_refusal_beside_a_valid_reply_is_unverified_and_exits_one(self):
        runner = self._runner([_event("allowed", reset=self.reset)], stderr="content_policy_violation")
        report = self._check(runner)
        self.assertEqual(report["status"], "unverified")
        self.assertEqual(report["error_kind"], "policy_refusal")
        self.assertEqual(report["rate_limit_events"], [])
        self._assert_nothing_recorded(report)
        self.engine.runner = runner
        with patch.object(self.engine.registry, "safe_probe_quota", return_value=QuotaSnapshot("claude", Availability.UNKNOWN)), \
             patch.object(self.adapter, "native_context", side_effect=self._prepare), \
             patch.object(self.adapter, "discover_native", return_value=self.discovery):
            code, payload = self._cli("quota", "check-claude")
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "unverified")
        self.assertEqual(payload["rate_limit_events"], [])

    def test_malformed_error_terminals_are_never_confirmed_rejections(self):
        contradictory = {"type": "result", "subtype": "error", "is_error": False, "result": "5-hour limit reached"}
        no_subtype = {"type": "result", "is_error": True, "result": "5-hour limit reached"}
        for terminal in (contradictory, no_subtype):
            with self.subTest(terminal=terminal):
                report = self._check(self._runner([_event("rejected", reset=self.reset)], terminal))
                self.assertEqual(report["status"], "unverified")
                self.assertEqual(report["rate_limit_events"], [])
                self._assert_nothing_recorded(report)

    def test_any_undecodable_record_is_ambiguous_wherever_it_appears(self):
        good = _lines(_event("allowed", reset=self.reset), _result())
        cases = {
            "before": '{"type":"ra\n' + good,
            "after": good + "not json\n",
            "unterminated_fragment": good + '{"type":"ra',
            "bare_garbage_before": "garbage\n" + good,
        }
        for name, raw in cases.items():
            with self.subTest(case=name):
                self._assert_unverified(self._check(self._runner(raw=raw)), "conflicting_result")
        with self.subTest(case="split_chunks"):
            pieces = ['{"type":', '"ra\n', *good.split("\n")[0:1], "\n", good.split("\n")[1][:10], good.split("\n")[1][10:] + "\n"]
            self._assert_unverified(self._check(self._runner(chunks=pieces)), "conflicting_result")
        with self.subTest(case="split_junk_after"):
            self._assert_unverified(self._check(self._runner(chunks=[good, '{"ty', 'pe":"ra'])), "conflicting_result")

    def test_valid_final_record_without_newline_and_blank_lines_remain_accepted(self):
        raw = "\n" + json.dumps(_event("allowed", reset=self.reset)) + "\n\n  \n" + json.dumps(_result())
        report = self._check(self._runner(raw=raw))
        self.assertEqual(report["status"], "accepted")
        report = self._check(self._runner(chunks=[raw[:25], raw[25:]]))
        self.assertEqual(report["status"], "accepted")

    def test_interrupted_run_with_a_complete_looking_stream_is_unverified(self):
        report = self._check(self._runner(timed_out=True))
        self.assertEqual(report["status"], "unverified")

    def test_nonzero_exit_with_a_successful_terminal_is_not_accepted(self):
        report = self._check(self._runner([_event("allowed", reset=self.reset)], returncode=3))
        self.assertEqual(report["status"], "unverified")

    # -- account identity at the launch gate --------------------------------------------------------
    def _with_identity(self, account, seat=None):
        self.discovery.quota_account = (account, seat)

    def test_same_account_sibling_hold_in_another_pool_at_launch_blocks_an_unmeasured_profile(self):
        self._with_identity("claude:org:shared")
        with self.assertRaises(QuotaAdmissionDenied):
            self._check(self._runner(before=lambda: self._sibling_hold("claude:org:shared")))
        self.assertEqual(len(self.calls), 1)  # reached the launch gate only
        self.assertIsNone(self.engine.store.get_quota_snapshot("claude"))  # nothing written for the profile

    def test_same_account_sibling_hold_before_the_check_blocks_before_launch(self):
        self._with_identity("claude:org:shared")
        self._sibling_hold("claude:org:shared")
        with self.assertRaises(QuotaAdmissionDenied):
            self._check(self._runner())
        self.assertEqual(self.calls, [])

    def test_different_account_sibling_hold_does_not_block(self):
        self._with_identity("claude:org:mine")
        report = self._check(self._runner([_event("allowed", reset=self.reset)],
                                          before=lambda: self._sibling_hold("claude:org:other")))
        self.assertEqual(report["status"], "accepted")

    def test_without_a_verified_identity_the_configured_pool_fallback_is_kept(self):
        self.assertIsNone(self.discovery.quota_account)
        report = self._check(self._runner([_event("allowed", reset=self.reset)],
                                          before=lambda: self._sibling_hold("claude:org:shared")))
        self.assertEqual(report["status"], "accepted")  # no verified link: same as ordinary routing
        with self.assertRaises(QuotaAdmissionDenied):  # a hold in the profile's own pool still blocks
            self._check(self._runner(before=lambda: self.engine._mark_provider_exhausted("claude", 600, "held")))

    def test_initial_and_launch_context_identities_must_agree(self):
        initial = QuotaSnapshot("claude", Availability.UNKNOWN, account_scope="claude:org:one")
        for native in (("claude:org:two", None), None):
            with self.subTest(native=native):
                self.discovery.quota_account = native
                with patch.object(self.engine.registry, "safe_probe_quota", return_value=initial), \
                     patch.object(self.adapter, "native_context", side_effect=self._prepare), \
                     patch.object(self.adapter, "discover_native", return_value=self.discovery):
                    self.engine.runner = self._runner()
                    with self.assertRaises(WorkerUnavailable):
                        self.engine.check_claude_capacity("claude")
        self.assertEqual(self.calls, [])

    def test_matching_initial_and_launch_identities_are_accepted(self):
        initial = QuotaSnapshot("claude", Availability.UNKNOWN, account_scope="claude:org:one", seat_scope="s")
        self.discovery.quota_account = ("claude:org:one", "s")
        self.engine.runner = self._runner([_event("allowed", reset=self.reset)])
        with patch.object(self.engine.registry, "safe_probe_quota", return_value=initial), \
             patch.object(self.adapter, "native_context", side_effect=self._prepare), \
             patch.object(self.adapter, "discover_native", return_value=self.discovery):
            self.assertEqual(self.engine.check_claude_capacity("claude")["status"], "accepted")

    def test_stored_hold_for_another_verified_account_is_not_applied_to_the_launch_account(self):
        self._with_identity("claude:org:new")
        self.engine.store.save_quota_snapshot(QuotaSnapshot(
            "claude", Availability.UNKNOWN, account_scope="claude:org:old", source="claude_statusline",
        ))
        with self.assertRaises(WorkerUnavailable):
            self.engine._require_no_quota_hold("claude", identity=("claude:org:new", None))

    def test_in_memory_snapshot_never_overwrites_a_newer_stored_hold(self):
        self.engine._mark_provider_exhausted("claude", 600, "held")
        stale = QuotaSnapshot("claude", Availability.AVAILABLE, source="probe")
        with self.assertRaises(QuotaAdmissionDenied):
            self.engine._require_no_quota_hold("claude", stale)

    def test_an_existing_rejection_observation_is_untouched_by_a_later_success(self):
        event = parse_rate_limit_event(_event("rejected", reset=self.reset))
        self.assertTrue(write_rate_limit_observation(self.state, "default", [event]))
        before = read_quota(self.state, self.adapter.default_profile())
        report = self._check(self._runner([_event("allowed", reset=self.reset)]))
        self.assertEqual(report["status"], "accepted")
        after = read_quota(self.state, self.adapter.default_profile())
        self.assertEqual(before.availability, Availability.EXHAUSTED)
        self.assertEqual(after.availability, Availability.EXHAUSTED)
        self.assertEqual(after.windows, before.windows)

    def test_existing_passive_rejection_is_what_admission_sees(self):
        # The real passive probe (not a mocked unknown) reads the rejected observation; the
        # fixture's discovery is stubbed so no installed Claude command can run.
        event = parse_rate_limit_event(_event("rejected", reset=self.reset))
        self.assertTrue(write_rate_limit_observation(self.state, "default", [event]))
        with patch.object(self.adapter, "discover_for", return_value=SimpleNamespace(
                installed=True, authenticated=True, billing=SimpleNamespace(mode="subscription"),
                quota_account=None)), \
             patch.object(self.adapter, "native_context", side_effect=self._prepare), \
             patch.object(self.adapter, "discover_native", return_value=self.discovery):
            self.engine.runner = self._runner()
            with self.assertRaises(QuotaAdmissionDenied):
                self.engine.check_claude_capacity("claude")
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.engine.store.get_quota_snapshot("claude"))
        self.assertEqual(read_quota(self.state, self.adapter.default_profile()).availability, Availability.EXHAUSTED)

    # -- admission and launch gate --------------------------------------------------------------
    def test_disabled_and_non_claude_profiles_never_launch(self):
        self.engine.disable_adapter("claude", persist=False)
        with self.assertRaises(WorkerUnavailable):
            self._check(self._runner())
        with self.assertRaises(WorkerUnavailable):
            self._check(self._runner(), provider="missing")
        self.assertEqual(self.calls, [])

    def test_stored_hold_blocks_before_any_launch(self):
        self.engine._mark_provider_exhausted("claude", 600, "held")
        with self.assertRaises(QuotaAdmissionDenied):
            self._check(self._runner())
        self.assertEqual(self.calls, [])

    def test_paid_api_and_unauthenticated_profiles_never_launch(self):
        for authenticated, mode in ((True, "paid_api"), (False, "subscription")):
            with self.subTest(mode=mode, authenticated=authenticated):
                self.discovery = SimpleNamespace(
                    healthy=True, authenticated=authenticated, billing=SimpleNamespace(mode=mode),
                )
                with self.assertRaises(WorkerUnavailable):
                    self._check(self._runner())
        self.assertEqual(self.calls, [])

    def test_hold_that_appears_before_launch_blocks_the_process(self):
        with self.assertRaises(QuotaAdmissionDenied):
            self._check(self._runner(before=lambda: self.engine._mark_provider_exhausted("claude", 600, "held")))
        self.assertEqual(len(self.calls), 1)  # reached the launch gate, never produced a result
        self.assertFalse(self.context.cwd.exists())

    def test_registry_replacement_before_launch_is_refused(self):
        replacement = ClaudeAdapter()

        def replace_registration():
            self.engine.registry.unregister("claude")
            self.engine.registry.register(replacement)

        with self.assertRaises(WorkerUnavailable):
            self._check(self._runner(before=replace_registration))

    def test_registry_replacement_during_the_request_discards_the_result(self):
        replacement = ClaudeAdapter()

        def replace_registration():
            self.engine.registry.unregister("claude")
            self.engine.registry.register(replacement)

        report = self._check(self._runner(
            [_event("rejected", reset=self.reset)], _result("5-hour limit reached", error=True),
            after=replace_registration,
        ))
        self.assertEqual((report["status"], report["error_kind"]), ("unverified", "profile_changed"))
        self.assertEqual(report["rate_limit_events"], [])
        self.assertFalse(self._hold())

    def test_disabling_during_the_request_discards_the_result(self):
        report = self._check(self._runner(
            [_event("allowed", used=50, reset=self.reset)],
            after=lambda: self.engine.disable_adapter("claude", persist=False),
        ))
        self.assertEqual((report["status"], report["error_kind"]), ("unverified", "profile_changed"))
        self.assertEqual(report["rate_limit_events"], [])

    def test_changed_provider_context_at_launch_is_refused(self):
        self.context.verify.side_effect = [None, ProviderContextError("changed")]
        with self.assertRaises(WorkerUnavailable):
            self._check(self._runner())
        self.assertEqual(len(self.calls), 1)

    def test_changed_provider_context_after_the_request_discards_the_result(self):
        self.context.verify.side_effect = [None, None, ProviderContextError("changed")]
        report = self._check(self._runner([_event("allowed", reset=self.reset)]))
        self.assertEqual((report["status"], report["error_kind"]), ("unverified", "profile_changed"))
        self.assertEqual(report["rate_limit_events"], [])

    # -- no hidden probes -------------------------------------------------------------------------
    def test_quota_display_and_preflight_never_run_a_model_request(self):
        runner = Mock()
        self.engine.runner = runner
        project = self.root / "project"
        project.mkdir()
        self.engine.init_project(project, allowed_providers=["claude"])
        offline = SimpleNamespace(
            installed=False, authenticated=None, billing=SimpleNamespace(mode="unknown"), quota_account=None,
            healthy=False, version=None,
        )
        # Discovery is stubbed so neither display nor preflight can execute an installed Claude command.
        with patch.object(self.adapter, "discover_for", return_value=offline), \
             patch.object(self.adapter, "discover", return_value=offline), \
             patch.object(self.adapter, "discover_native", return_value=offline), \
             patch.object(self.adapter, "native_context", return_value=None):
            self.engine.quota_summary(persist=False)
            self.engine.quota_summary(project, persist=False)
            self.engine.explain_route(project, probe=True)
            self.engine.explain_route(project)
        runner.run.assert_not_called()

    def test_ordinary_unknown_quota_is_still_eligible_for_dispatch(self):
        unknown = QuotaSnapshot("claude", Availability.UNKNOWN)
        project = self.root / "project"
        project.mkdir()
        record = self.engine.init_project(project, allowed_providers=["claude"])
        decision = self.engine._route(
            allowed_providers=["claude"], available_adapters={"claude"}, apply_billing=False,
            explicit_provider=True, snapshots={"claude": unknown}, quota_pools=self.engine._quota_pools_map(),
            refresh_shared_seats=False,
        )
        self.assertEqual(decision.selected_provider, "claude")
        # The real launch admission, not only the router, accepts unknown quota.
        self.engine._admit_launch("claude", record, TaskPriority.NORMAL, {"claude": unknown})
        self.engine._require_no_quota_hold("claude", unknown)  # the manual gate agrees: unknown is not a hold


@unittest.skipIf(os.name == "nt", "POSIX executable fixture")
class ClaudeCapacityCheckRealRunnerTests(_CapacityFixture):
    """Runs the check through the real bounded runner against a disposable executable."""

    SCRIPT = """#!{python}
import json, os, sys
sys.stdin.read()
with open({log!r}, "a") as handle:
    handle.write(json.dumps({{"cwd": os.getcwd(), "autoupdate": os.environ.get("DISABLE_AUTOUPDATER"),
                              "argv": sys.argv[1:]}}) + "\\n")
mode = {mode!r}
if mode == "stderr_quota":
    sys.stderr.write("Error: 429 rate limit exceeded, usage limit reached\\n")
    sys.exit(1)
print(json.dumps({events!r}[0])) if {events!r} else None
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "result": "."}}))
"""

    def _script(self, mode="ok", events=()):
        self.log = self.root / "invocations.log"
        path = self.root / "claude-fixture"
        path.write_text(self.SCRIPT.format(python=sys.executable, log=str(self.log), mode=mode, events=list(events)))
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        self.binary, self.env = str(path), {"PATH": os.environ.get("PATH", "")}

    def _invocations(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_real_runner_accepts_a_reply_with_one_invocation_in_an_empty_directory(self):
        self._script(events=[_event("allowed", reset=self.reset)])
        report = self._check()
        self.assertEqual(report["status"], "accepted")
        runs = self._invocations()
        self.assertEqual(len(runs), 1)
        self.assertEqual(Path(runs[0]["cwd"]).name[:len("oksoko-claude-capacity-")], "oksoko-claude-capacity-")
        self.assertEqual(runs[0]["autoupdate"], "1")
        self.assertGreaterEqual(self.context.verify.call_count, 3)  # initial, launch gate, pre-commit
        self._assert_nothing_recorded(report)

    def test_real_runner_classifies_stderr_only_quota_rejection(self):
        self._script(mode="stderr_quota")
        report = self._check()
        self.assertEqual((report["status"], report["error_kind"]), ("quota_rejected", "quota_exhausted"))
        self.assertEqual(len(self._invocations()), 1)
        self._assert_nothing_recorded(report)

    def test_real_runner_never_runs_when_a_hold_exists(self):
        self._script()
        self.engine._mark_provider_exhausted("claude", 600, "held")
        with self.assertRaises(QuotaAdmissionDenied):
            self._check()
        self.assertEqual(self._invocations(), [])


@unittest.skipIf(os.name == "nt", "POSIX executable fixture")
class ClaudeCapacityCheckNativeDiscoveryTests(_CapacityFixture):
    """No mocks of context, discovery or probing: a disposable `claude` on PATH answers every command.

    This exercises the real native context construction, credential sanitization, version/auth
    discovery, the initial passive probe and the bounded runner. It never runs a real Claude.
    """

    SENTINEL = "sk-sentinel-secret-must-never-reach-the-child"
    SECRET_KEYS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY")
    SCRIPT = """#!{python}
import json, os, sys
args = sys.argv[1:]
leaked = [k for k in {keys!r} if os.environ.get(k)]
with open({log!r}, "a") as handle:
    handle.write(json.dumps({{"argv": args, "leaked": leaked, "cwd": os.getcwd()}}) + "\\n")
def org():
    count = 0
    if args[:2] == ["auth", "status"]:
        try:
            count = int(open({counter!r}).read())
        except OSError:
            pass
        open({counter!r}, "w").write(str(count + 1))
    return "org-other" if {switch!r} and count >= 1 else "org-test"
if args == ["--version"]:
    print("2.1.339 (Claude Code)")
elif args[:2] == ["auth", "status"]:
    print(json.dumps({{"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
                       "subscriptionType": "max", "orgId": org(), "email": "user@example.test"}}))
elif "-p" in args:
    required = ["--output-format", "--verbose", "--no-session-persistence", "--tools", "--strict-mcp-config"]
    if any(flag not in args for flag in required):
        sys.stderr.write("error: unknown option\\n")
        sys.exit(2)
    sys.stdin.read()
    print(json.dumps({{"type": "rate_limit_event", "rate_limit_info": {{
        "status": "allowed", "rateLimitType": "five_hour", "resetsAt": {reset}}}}}))
    print(json.dumps({{"type": "result", "subtype": "success", "is_error": False,
                       "result": "." if not leaked else "leaked " + ",".join(leaked)}}))
else:
    sys.exit(3)
"""

    def _install(self, *, switch=False):
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.log, counter = self.root / "invocations.log", self.root / "auth-count"
        path = self.bin_dir / "claude"
        path.write_text(self.SCRIPT.format(
            python=sys.executable, log=str(self.log), counter=str(counter), switch=switch,
            keys=list(self.SECRET_KEYS), reset=self.reset,
        ))
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        environment = {"PATH": f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}", "HOME": str(self.root / "home")}
        environment.update({key: self.SENTINEL for key in self.SECRET_KEYS})
        patcher = patch.dict(os.environ, environment)
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.root / "home").mkdir()

    def _invocations(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_normal_discovery_and_sanitization_run_and_the_check_is_accepted(self):
        self._install()
        report = self.engine.check_claude_capacity("claude")
        self.assertEqual(report["status"], "accepted")
        runs = self._invocations()
        model_runs = [run for run in runs if "-p" in run["argv"]]
        self.assertEqual(len(model_runs), 1)
        self.assertTrue(all(run["leaked"] == [] for run in runs), runs)  # credentials stripped everywhere
        self.assertNotIn(self.SENTINEL, json.dumps(report))
        self.assertTrue(Path(model_runs[0]["cwd"]).name.startswith("oksoko-claude-capacity-"))
        self.assertFalse(report["quota_recorded"])
        self.assertIsNone(self.engine.store.get_quota_snapshot("claude"))
        self.assertEqual(self.engine.store.list_projects(), [])

    def test_account_switch_between_probe_and_launch_context_never_launches(self):
        self._install(switch=True)
        with self.assertRaises(WorkerUnavailable):
            self.engine.check_claude_capacity("claude")
        self.assertEqual([run for run in self._invocations() if "-p" in run["argv"]], [])

    def test_same_account_sibling_hold_blocks_with_real_discovery(self):
        self._install()
        self._sibling_hold(self._account_from_fixture())
        with self.assertRaises(QuotaAdmissionDenied):
            self.engine.check_claude_capacity("claude")
        self.assertEqual([run for run in self._invocations() if "-p" in run["argv"]], [])

    def _account_from_fixture(self):
        discovery = self.adapter.discover()
        self.assertIsNotNone(discovery.quota_account)
        return discovery.quota_account[0]


if __name__ == "__main__":
    unittest.main()
