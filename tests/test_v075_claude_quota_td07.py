"""Focused v0.7.5 tests for flexible Claude quota data and TD-07 signals."""
from __future__ import annotations

import json
import math
import os
import sqlite3
import stat
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from test_rc5_stabilization import quota
from oksoko.adapters.base import BoundedJsonObserver, RunRequest
from oksoko.adapters.claude import ClaudeAdapter, ClaudeStreamObserver
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.claude_statusline import (
    MAX_RATE_LIMIT_EVENTS,
    RateLimitAccumulator,
    _window,
    parse_rate_limit_event,
    read_quota,
    write_rate_limit_observation,
    write_statusline,
)
from oksoko.models import Availability, QuotaSnapshot, QuotaWindow, TaskStatus
from oksoko.runner import ProcessResult
from oksoko.store import HEARTBEAT_BUSY_TIMEOUT_MS


class TestFlexibleClaudeWindows(unittest.TestCase):
    def test_utilization_fallback_and_used_percentage_precedence(self):
        used, _, _ = _window({"used_percentage": 30, "utilization": 70, "resets_at": 1})
        self.assertEqual(used, 30)
        used, _, _ = _window({"used_percentage": "bad", "utilization": 70, "resets_at": 1})
        self.assertEqual(used, 70)

    def test_iso_resets_are_timezone_aware_and_normalized(self):
        _, reset_z, dt_z = _window({"used_percentage": 4, "resets_at": "2026-12-19T12:00:00Z"})
        _, reset_offset, dt_offset = _window({"utilization": 4, "resets_at": "2026-12-19T14:00:00+02:00"})
        self.assertEqual(reset_z, reset_offset)
        self.assertEqual(dt_z, dt_offset)
        self.assertEqual(dt_z.tzinfo, timezone.utc)
        for value in ("2026-12-19T12:00:00", "not-a-date", float("inf")):
            with self.subTest(value=value), self.assertRaises((ValueError, OverflowError, OSError)):
                _window({"used_percentage": 10, "resets_at": value})

    def test_invalid_usage_never_accepts_nonfinite_or_bool(self):
        for value in (True, "10", math.nan, math.inf, -1, 101):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _window({"used_percentage": value, "utilization": value, "resets_at": 1})


class TestPassiveRateLimitPilot(unittest.TestCase):
    def test_known_statuses_and_normalized_windows(self):
        for status in ("allowed", "allowed_warning", "rejected"):
            self.assertEqual(parse_rate_limit_event({
                "type": "rate_limit_event", "rate_limit_info": {
                    "status": status, "rateLimitType": "five_hour",
                    "resetsAt": "2026-12-19T12:00:00Z", "utilization": 22,
                }, "private": "secret",
            }), {
                "window": "5h", "status": status, "used_percentage": 22,
                "resets_at": int(datetime(2026, 12, 19, 12, tzinfo=timezone.utc).timestamp()),
            })

    def test_reset_only_does_not_invent_percentage(self):
        result = parse_rate_limit_event({"type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "rateLimitType": "7d", "resets_at": 1800000000,
        }})
        self.assertEqual(set(result), {"window", "status", "resets_at"})

    def test_malformed_oversized_and_unknown_events_are_ignored(self):
        for value in (
            None, {}, {"type": "message"}, {"type": "rate_limit_event", "rate_limit_info": []},
            {"type": "rate_limit_event", "rate_limit_info": {"status": "nope", "rateLimitType": "5h"}},
            {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "rateLimitType": "monthly"}},
            b" " * (64 * 1024 + 1), b"{bad json",
        ):
            with self.subTest(value=repr(value)[:40]):
                self.assertIsNone(parse_rate_limit_event(value))

    def test_parser_redacts_untrusted_fields(self):
        result = parse_rate_limit_event({"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "rateLimitType": "five_hour", "token": "sensitive",
            "email": "person@example.test", "utilization": 1,
        }})
        self.assertNotIn("token", json.dumps(result))
        self.assertNotIn("email", json.dumps(result))


class TestTd07RuntimeQuota(unittest.TestCase):
    """Reuse the project's isolated engine fixtures for runtime execution checks."""

    @staticmethod
    def _fixture_type():
        from test_rc5_stabilization import RC5StabilizationTests
        return RC5StabilizationTests

    def setUp(self):
        self._fixture_type().setUp(self)

    def git(self, *args):
        return self._fixture_type().git(self, *args)

    def engine(self, *args, **kwargs):
        return self._fixture_type().engine(self, *args, **kwargs)

    def run_task(self, *args, **kwargs):
        return self._fixture_type().run_task(self, *args, **kwargs)

    def test_acceptance_buffer_warns_without_blocking_launch(self):
        snapshot = quota("d", 15)
        adapter = FakeAdapter("d", quota_snapshot=snapshot)
        engine = self.engine(adapter)
        engine.config.proactive_warn_pct = 20
        with patch.object(engine.registry, "safe_probe_quota", return_value=snapshot):
            result = self.run_task(engine, idempotency_key="td07-buffer")
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        events = engine.store.list_events(event_type="quota.acceptance_buffer_warning")
        self.assertEqual(len(events), 1)
        self.assertGreaterEqual(events[0]["payload"]["threshold_pct"], 10)

    def test_mid_turn_thresholds_emit_once_and_execution_succeeds(self):
        active = {"value": False}
        healthy = replace(quota("d", 80), observed_at=datetime.now(timezone.utc).isoformat())
        low = replace(quota("d", 10), observed_at=datetime.now(timezone.utc).isoformat())
        adapter = FakeAdapter("d", quota_snapshot=healthy)
        engine = self.engine(adapter)
        engine.config.hard_quota_threshold_pct = 20
        def handler(_request, _call_number):
            active["value"] = True
            adapter.set_quota_snapshot(low)
            return FakeScriptStep(sleep_seconds=0.15)
        adapter._dynamic_handler = handler
        def cached_quota(_provider):
            return low if active["value"] else healthy
        with patch("oksoko.core.LEASE_HEARTBEAT_SECONDS", 0.02), \
                patch.object(engine.store, "get_quota_snapshot", side_effect=cached_quota):
            result = self.run_task(engine, idempotency_key="td07-mid-turn")
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        for event_type in ("quota.mid_turn_warning", "quota.mid_turn_soft_stop",
                           "quota.mid_turn_threshold"):
            events = engine.store.list_events(event_type=event_type)
            self.assertEqual(len(events), 1)
            self.assertFalse(events[0]["payload"]["stopped"])
        self.assertFalse(any(t.name == "oksoko-lease-heartbeat" for t in threading.enumerate()))

    def test_healthy_mid_turn_quota_emits_no_threshold_events(self):
        adapter = FakeAdapter("d", script=[FakeScriptStep(sleep_seconds=0.1)])
        engine = self.engine(adapter)
        healthy = replace(quota("d", 80), observed_at=datetime.now(timezone.utc).isoformat())
        with patch("oksoko.core.LEASE_HEARTBEAT_SECONDS", 0.02), \
                patch.object(engine.store, "get_quota_snapshot", return_value=healthy):
            result = self.run_task(engine, idempotency_key="td07-healthy")
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        self.assertFalse(engine.store.list_events(event_type="quota.mid_turn_warning"))
        self.assertFalse(engine.store.list_events(event_type="quota.mid_turn_threshold"))
        self.assertFalse(any(t.name == "oksoko-lease-heartbeat" for t in threading.enumerate()))

    def test_mid_turn_thresholds_ignore_expired_statusline_windows(self):
        now = datetime.now(timezone.utc)
        healthy = replace(quota("d", 80), observed_at=now.isoformat())
        adapter = FakeAdapter("d", quota_snapshot=healthy)
        engine = self.engine(adapter)
        engine.config.hard_quota_threshold_pct = 20
        reset = (now + timedelta(hours=5)).isoformat()
        future = (now + timedelta(hours=1)).isoformat()
        expired = QuotaWindow("7d", remaining_pct=1, reset_at=future,
                              fresh_until=(now - timedelta(minutes=1)).isoformat())
        rejected = QuotaWindow("5h", reset_at=reset, rejected=True, fresh_until=reset)
        stale_pct = replace(healthy, source="claude_statusline", availability=Availability.EXHAUSTED,
                            fresh_until=reset, windows=(rejected, expired))
        active_pct = replace(stale_pct, windows=(rejected, replace(expired, remaining_pct=10, fresh_until=future)))
        running = threading.Event()
        published = threading.Event()
        sampled = threading.Event()
        append_event = engine.store.append_event

        def handler(_request, _call_number):
            running.set()
            self.assertTrue(published.wait(5))
            return FakeScriptStep()

        def cached_quota(_provider):
            if threading.current_thread().name != "oksoko-lease-heartbeat" or not running.is_set():
                return healthy
            if sampled.is_set():
                return active_pct
            sampled.set()
            return stale_pct

        def record_event(event_type, *args, **kwargs):
            result = append_event(event_type, *args, **kwargs)
            if event_type == "quota.mid_turn_warning":
                published.set()
            return result

        adapter._dynamic_handler = handler
        with patch("oksoko.core.LEASE_HEARTBEAT_SECONDS", 0.02), \
                patch.object(engine.store, "get_quota_snapshot", side_effect=cached_quota), \
                patch.object(engine.store, "append_event", side_effect=record_event):
            result = self.run_task(engine, idempotency_key="td07-statusline-window-freshness")
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        for event_type in ("quota.mid_turn_threshold", "quota.mid_turn_soft_stop", "quota.mid_turn_warning"):
            (row,) = engine.store.list_events(event_type=event_type)
            self.assertEqual(row["payload"]["usable_pct"], 10)

    def test_mid_turn_thresholds_retry_as_one_short_transaction_after_rollback(self):
        low = replace(quota("d", 10), observed_at=datetime.now(timezone.utc).isoformat())
        healthy = replace(quota("d", 80), observed_at=low.observed_at)
        adapter = FakeAdapter("d", quota_snapshot=healthy)
        engine = self.engine(adapter)
        engine.config.hard_quota_threshold_pct = 20
        active = threading.Event()
        committed = threading.Event()
        batches = []
        transaction = engine.store.transaction
        append_event = engine.store.append_event
        active_batches = {}

        @contextmanager
        def record_transaction(*, busy_timeout_ms=None):
            events = []
            with transaction(busy_timeout_ms=busy_timeout_ms) as db:
                active_batches[db] = events
                try:
                    yield db
                finally:
                    del active_batches[db]
                if events:
                    batches.append((busy_timeout_ms, events))
                    if len(batches) == 1:
                        raise sqlite3.OperationalError("database is locked")
            if events:
                committed.set()

        def record_event(event_type, *args, **kwargs):
            if event_type.startswith("quota.mid_turn_"):
                active_batches[kwargs["conn"]].append(event_type)
            return append_event(event_type, *args, **kwargs)

        def handler(_request, _call_number):
            active.set()
            self.assertTrue(committed.wait(5))
            return FakeScriptStep(sleep_seconds=0.06)

        adapter._dynamic_handler = handler
        with patch("oksoko.core.LEASE_HEARTBEAT_SECONDS", 0.02), \
                patch.object(engine.store, "get_quota_snapshot", side_effect=lambda _: low if active.is_set() else healthy), \
                patch.object(engine.store, "transaction", side_effect=record_transaction), \
                patch.object(engine.store, "append_event", side_effect=record_event):
            result = self.run_task(engine, idempotency_key="td07-mid-turn-retry")
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED, result.task.error_message)
        expected = ["quota.mid_turn_threshold", "quota.mid_turn_soft_stop", "quota.mid_turn_warning"]
        self.assertEqual(batches, [(HEARTBEAT_BUSY_TIMEOUT_MS, expected)] * 2)
        for event in expected:
            (row,) = engine.store.list_events(event_type=event)
            self.assertFalse(row["payload"]["stopped"])
            self.assertIn("threshold_pct", row["payload"])
        self.assertFalse(any(t.name == "oksoko-lease-heartbeat" for t in threading.enumerate()))


class TestPassiveRateLimitWiring(unittest.TestCase):
    WRITTEN = "2026-12-17T00:00:00Z"
    NOW = datetime(2026, 12, 17, tzinfo=timezone.utc)
    RESET_5H = int(datetime(2026, 12, 17, 5, tzinfo=timezone.utc).timestamp())
    RESET_7D = int(datetime(2026, 12, 24, tzinfo=timezone.utc).timestamp())

    @staticmethod
    def _event(window: str, status: str, *, used=None, reset=None) -> dict:
        info = {"status": status, "rateLimitType": window}
        if used is not None:
            info["utilization"] = used
        if reset is not None:
            info["resetsAt"] = reset
        return {"type": "rate_limit_event", "rate_limit_info": info}

    def _write_hook(self, state, windows):
        data = BytesIO(json.dumps({"rate_limits": windows, "version": "2.1.42"}).encode())
        output = BytesIO()
        with patch("oksoko.claude_statusline.resolve_paths", **{"return_value.state_dir": state}):
            self.assertEqual(write_statusline("default", False, data, output), 0)
        return output.getvalue()

    def test_accumulator_is_bounded_and_drops_invalid_events(self):
        accumulator = RateLimitAccumulator(limit=2)
        self.assertFalse(accumulator.feed({"type": "rate_limit_event", "rate_limit_info": {}}))
        self.assertTrue(accumulator.feed(self._event("five_hour", "allowed", used=10, reset=self.RESET_5H)))
        self.assertTrue(accumulator.feed(self._event("five_hour", "allowed_warning", used=20, reset=self.RESET_5H)))
        self.assertTrue(accumulator.feed(self._event("seven_day", "rejected", used=99, reset=self.RESET_7D)))
        self.assertEqual(len(accumulator), 2)
        events = accumulator.events
        self.assertEqual([event["used_percentage"] for event in events], [20, 99])
        events[0]["used_percentage"] = 0
        self.assertEqual(accumulator.events[0]["used_percentage"], 20)
        self.assertLessEqual(MAX_RATE_LIMIT_EVENTS, 64)

    def test_writer_uses_private_snapshot_schema_and_profile_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            events = (
                parse_rate_limit_event(self._event("five_hour", "allowed_warning", used=20, reset=self.RESET_5H)),
                parse_rate_limit_event(self._event("seven_day", "rejected", used=50, reset=self.RESET_7D)),
            )
            with patch("oksoko.claude_statusline.utc_now_iso", return_value=self.WRITTEN):
                self.assertTrue(write_rate_limit_observation(state, "default", events))
            snapshot = state / "telemetry" / "claude" / "default.json"
            self.assertEqual(stat.S_IMODE(snapshot.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(snapshot.parent.stat().st_mode), 0o700)
            data = json.loads(snapshot.read_text(encoding="utf-8"))
            self.assertEqual(data, {
                "schema": 1, "source": "claude_statusline", "auth_profile": "default",
                "written_at": self.WRITTEN, "claude_version": None,
                "windows": {
                    "five_hour": {"used_percentage": 20, "resets_at": self.RESET_5H},
                    "seven_day": {"used_percentage": 50, "resets_at": self.RESET_7D, "rejected": True},
                },
            })
            default_profile = ClaudeAdapter().default_profile()
            quota_snapshot = read_quota(state, default_profile, now=self.NOW)
            self.assertEqual([(w.name, w.remaining_pct) for w in quota_snapshot.windows],
                             [("5h", 80), ("7d", 50)])
            self.assertEqual(quota_snapshot.availability, Availability.EXHAUSTED)
            self.assertEqual(quota_snapshot.auth_profile, "default")
            named = replace(default_profile, profile_id="claude-2", auth_profile="claude-2",
                            quota_pool="anthropic:claude-2")
            self.assertFalse(read_quota(state, named, now=self.NOW).windows)
            with self.assertRaises(ValueError):
                write_rate_limit_observation(state, "../escape", events)
            self.assertFalse((state / "telemetry" / "claude" / "..json").exists())

    def test_writer_never_invents_usage_and_preserves_rejection_semantics(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch("oksoko.claude_statusline.utc_now_iso", return_value=self.WRITTEN):
            state = Path(tmp) / "state"
            reset_only = parse_rate_limit_event(self._event("five_hour", "rejected", reset=self.RESET_5H))
            self.assertEqual(set(reset_only), {"window", "status", "resets_at"})
            allowed = parse_rate_limit_event(self._event("five_hour", "allowed", used=10, reset=self.RESET_5H))
            profile = ClaudeAdapter().default_profile()
            self.assertTrue(write_rate_limit_observation(state, "default", (allowed,)))
            self.assertEqual(read_quota(state, profile, now=self.NOW).availability, Availability.AVAILABLE)
            self.assertTrue(write_rate_limit_observation(state, "default", (reset_only,)))
            data = json.loads((state / "telemetry" / "claude" / "default.json").read_text(encoding="utf-8"))
            self.assertEqual(data["windows"], {"five_hour": {"rejected": True, "resets_at": self.RESET_5H}})
            snapshot = read_quota(state, profile, now=self.NOW)
            self.assertEqual(snapshot.availability, Availability.EXHAUSTED)
            self.assertIsNone(snapshot.windows[0].used)
            self.assertIsNone(snapshot.windows[0].remaining_pct)
            self.assertEqual(snapshot.retry_after_seconds, self.RESET_5H - int(self.NOW.timestamp()))

    def test_reset_only_rejection_can_create_snapshot_and_expires_at_reset(self):
        reset_only = parse_rate_limit_event(self._event("five_hour", "rejected", reset=self.RESET_5H))
        profile = ClaudeAdapter().default_profile()
        with tempfile.TemporaryDirectory() as tmp, \
                patch("oksoko.claude_statusline.utc_now_iso", return_value=self.WRITTEN):
            state = Path(tmp) / "new-state"
            self.assertTrue(write_rate_limit_observation(state, "default", (reset_only,)))
            after_ttl = self.NOW + timedelta(hours=1)
            snapshot = read_quota(state, profile, now=after_ttl)
            self.assertEqual(snapshot.availability, Availability.EXHAUSTED)
            self.assertTrue(snapshot.is_fresh(after_ttl))
            reset = datetime.fromtimestamp(self.RESET_5H, timezone.utc)
            for expired in (read_quota(state, profile, now=reset),
                            QuotaSnapshot.from_dict(snapshot.to_dict()).statusline_at(reset)):
                self.assertEqual(expired.availability, Availability.UNKNOWN)
                self.assertFalse(expired.windows)
                self.assertIsNone(expired.retry_after_seconds)

    def test_reset_only_rejection_preserves_other_window_and_its_freshness(self):
        allowed = parse_rate_limit_event(self._event("seven_day", "allowed", used=10, reset=self.RESET_7D))
        reset_only = parse_rate_limit_event(self._event("five_hour", "rejected", reset=self.RESET_5H))
        profile = ClaudeAdapter().default_profile()
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            with patch("oksoko.claude_statusline.utc_now_iso", return_value=self.WRITTEN):
                self.assertTrue(write_rate_limit_observation(state, "default", (allowed,)))
            later = self.NOW + timedelta(minutes=20)
            with patch("oksoko.claude_statusline.utc_now_iso", return_value=later.isoformat()):
                self.assertTrue(write_rate_limit_observation(state, "default", (reset_only,)))
            snapshot = read_quota(state, profile, now=later)
            self.assertEqual(snapshot.availability, Availability.EXHAUSTED)
            self.assertEqual({w.name: w.remaining_pct for w in snapshot.windows}, {"7d": 90, "5h": None})
            fresh = snapshot.statusline_at(self.NOW + timedelta(minutes=31))
            self.assertEqual([w.name for w in fresh.windows], ["5h"])

    def test_concurrent_passive_observers_preserve_both_windows(self):
        events = [
            parse_rate_limit_event(self._event("five_hour", "rejected", reset=self.RESET_5H)),
            parse_rate_limit_event(self._event("seven_day", "allowed", used=10, reset=self.RESET_7D)),
        ]
        with tempfile.TemporaryDirectory() as tmp, \
                patch("oksoko.claude_statusline.utc_now_iso", return_value=self.WRITTEN):
            state = Path(tmp)
            ready = threading.Barrier(2, timeout=5)

            def write(event):
                ready.wait()
                return write_rate_limit_observation(state, "default", [event])

            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(list(pool.map(write, events)), [True, True])
            snapshot = read_quota(state, ClaudeAdapter().default_profile(), now=self.NOW)
            self.assertEqual({w.name: w.remaining_pct for w in snapshot.windows}, {"5h": None, "7d": 90})

    def test_statusline_keeps_missing_rejection_until_reset_without_refreshing_other_windows(self):
        rejected = parse_rate_limit_event(self._event("five_hour", "rejected", reset=self.RESET_5H))
        profile = ClaudeAdapter().default_profile()
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            with patch("oksoko.claude_statusline.utc_now_iso", return_value=self.WRITTEN):
                self.assertTrue(write_rate_limit_observation(state, "default", [rejected]))
            hook_time = self.NOW + timedelta(minutes=5)
            with patch("oksoko.claude_statusline.utc_now_iso", return_value=hook_time.isoformat()):
                self.assertEqual(self._write_hook(state, {
                    "seven_day": {"used_percentage": 10, "resets_at": self.RESET_7D},
                }), "7d 10%\n".encode())
            later = hook_time + timedelta(minutes=20)
            with patch("oksoko.claude_statusline.utc_now_iso", return_value=later.isoformat()):
                self._write_hook(state, {})
            snapshot = read_quota(state, profile, now=later)
            windows = {window.name: window for window in snapshot.windows}
            self.assertEqual(snapshot.availability, Availability.EXHAUSTED)
            self.assertTrue(windows["5h"].rejected)
            self.assertIsNone(windows["5h"].remaining_pct)
            self.assertEqual(windows["7d"].fresh_until, (hook_time + timedelta(minutes=30)).isoformat())
            self.assertEqual([window.name for window in snapshot.statusline_at(later + timedelta(minutes=11)).windows],
                             ["5h"])
            reset = datetime.fromtimestamp(self.RESET_5H, timezone.utc)
            with patch("oksoko.claude_statusline.utc_now_iso", return_value=reset.isoformat()):
                self._write_hook(state, {})
            data = json.loads((state / "telemetry" / "claude" / "default.json").read_text())
            self.assertNotIn("five_hour", data["windows"])
            self.assertEqual(read_quota(state, profile, now=reset).availability, Availability.UNKNOWN)

    def test_only_newer_live_statusline_observation_clears_rejection(self):
        rejected = parse_rate_limit_event(self._event("five_hour", "rejected", reset=self.RESET_5H))
        profile = ClaudeAdapter().default_profile()
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            with patch("oksoko.claude_statusline.utc_now_iso", return_value=self.WRITTEN):
                self.assertTrue(write_rate_limit_observation(state, "default", [rejected]))
            earlier = self.NOW - timedelta(seconds=1)
            later = self.NOW + timedelta(seconds=1)
            for observed, reset, availability in (
                (earlier, self.RESET_5H, Availability.EXHAUSTED),
                (later, int(self.NOW.timestamp()), Availability.EXHAUSTED),
                (later, self.RESET_5H, Availability.AVAILABLE),
            ):
                with self.subTest(observed=observed, reset=reset), \
                        patch("oksoko.claude_statusline.utc_now_iso", return_value=observed.isoformat()):
                    self._write_hook(state, {"five_hour": {"used_percentage": 10, "resets_at": reset}})
                    snapshot = read_quota(state, profile, now=later)
                    self.assertEqual(snapshot.availability, availability)
                    self.assertEqual(snapshot.windows[0].remaining_pct,
                                     90 if availability is Availability.AVAILABLE else None)

    def test_concurrent_statusline_and_passive_writes_merge(self):
        rejected = parse_rate_limit_event(self._event("five_hour", "rejected", reset=self.RESET_5H))
        with tempfile.TemporaryDirectory() as tmp, \
                patch("oksoko.claude_statusline.utc_now_iso", return_value=self.WRITTEN):
            state = Path(tmp)
            ready = threading.Barrier(2, timeout=5)

            def write_passive():
                ready.wait()
                return write_rate_limit_observation(state, "default", [rejected])

            def write_hook():
                ready.wait()
                return self._write_hook(state, {"seven_day": {"used_percentage": 10, "resets_at": self.RESET_7D}})

            with ThreadPoolExecutor(max_workers=2) as pool:
                passive = pool.submit(write_passive)
                hook = pool.submit(write_hook)
                self.assertTrue(passive.result())
                self.assertEqual(hook.result(), b"7d 10%\n")
            snapshot = read_quota(state, ClaudeAdapter().default_profile(), now=self.NOW)
            self.assertEqual({window.name: window.remaining_pct for window in snapshot.windows}, {"5h": None, "7d": 90})

    def test_build_command_default_and_strict_pilot_opt_in(self):
        adapter = ClaudeAdapter()
        request = RunRequest(prompt="Inspect", working_dir=Path("/tmp"), binary_path="/fake/claude")
        for value in ("", "0", "true", "yes", " 1"):
            with self.subTest(pilot=value), patch.dict(os.environ, {"OKSOKO_CLAUDE_STREAM_JSON_PILOT": value}):
                command = adapter.build_command(request)
                self.assertEqual(command[:5], ["/fake/claude", "-p", "--output-format", "json", "--setting-sources"])
                self.assertNotIn("--verbose", command)
                self.assertNotIsInstance(adapter.stdout_observer(), ClaudeStreamObserver)
        with patch.dict(os.environ, {"OKSOKO_CLAUDE_STREAM_JSON_PILOT": "1"}):
            command = adapter.build_command(request)
            self.assertEqual(command[:6], [
                "/fake/claude", "-p", "--output-format", "stream-json", "--verbose", "--setting-sources",
            ])
            self.assertIsInstance(adapter.stdout_observer(), ClaudeStreamObserver)

    def test_observation_profile_mapping_rejects_unsafe_profile_ids(self):
        adapter = ClaudeAdapter()
        roots = (Path("/c"), Path("/d"), Path("/s"))
        request = RunRequest(prompt="Inspect", working_dir=Path("/tmp"), profile_id="claude",
                             expected_state_roots=roots)
        self.assertEqual(adapter._observation_target(request), (Path("/s"), "default"))
        bound = ClaudeAdapter(config_root=Path("/bound"))
        named = replace(request, profile_id="claude-2")
        self.assertEqual(bound._observation_target(named), (Path("/s"), "claude-2"))
        self.assertIsNone(bound._observation_target(replace(request, profile_id="../escape")))
        self.assertIsNone(bound._observation_target(replace(request, profile_id=None)))

    def test_reverse_completion_preserves_newer_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            early = ClaudeStreamObserver(state, "default")
            late = ClaudeStreamObserver(state, "default")
            event = self._event("five_hour", "allowed", used=15, reset=self.RESET_5H)
            with patch("oksoko.claude_statusline.utc_now_iso", return_value=self.WRITTEN):
                raw = json.dumps(event)
                early.feed(raw[:20])
                early.feed(raw[20:] + "\n")
            later = self.NOW + timedelta(minutes=1)
            with patch("oksoko.claude_statusline.utc_now_iso", return_value=later.isoformat()):
                late.feed(json.dumps(self._event("five_hour", "rejected", reset=self.RESET_5H)))
                late.result()
            end = later + timedelta(minutes=1)
            with patch("oksoko.claude_statusline.utc_now_iso", return_value=end.isoformat()):
                early.result()
            snapshot = read_quota(state, ClaudeAdapter().default_profile(), now=end)
            self.assertEqual(snapshot.availability, Availability.EXHAUSTED)

    def test_default_shared_roots_merge_by_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            local, shared = Path(tmp) / "local", Path(tmp) / "shared"
            with patch("oksoko.claude_statusline.utc_now_iso", return_value=self.WRITTEN):
                write_rate_limit_observation(local, "default", [
                    {"window": "5h", "status": "rejected", "resets_at": self.RESET_5H}])
            later = self.NOW + timedelta(minutes=5)
            with patch("oksoko.claude_statusline.utc_now_iso", return_value=later.isoformat()):
                self._write_hook(shared, {"seven_day": {"used_percentage": 10, "resets_at": self.RESET_7D}})
            with patch("oksoko.claude_statusline.shared_default_claude_statusline_state", return_value=shared):
                snapshot = read_quota(local, ClaudeAdapter().default_profile(), now=later)
                self.assertEqual(snapshot.availability, Availability.EXHAUSTED)
                self.assertEqual({w.name for w in snapshot.windows}, {"5h", "7d"})
                self.assertEqual([w.name for w in snapshot.statusline_at(later + timedelta(minutes=31)).windows], ["5h"])

    def test_stream_observer_extracts_result_and_writes_snapshot_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            lines = [
                json.dumps({"type": "system", "subtype": "init", "session_id": "sess-1"}),
                "not json",
                json.dumps(self._event("five_hour", "allowed_warning", used=30, reset=self.RESET_5H)),
                json.dumps(self._event("seven_day", "rejected", reset=self.RESET_7D)),
                json.dumps({
                    "type": "result", "subtype": "success", "is_error": False, "result": "Final answer",
                    "session_id": "sess-1", "usage": {"input_tokens": 2, "output_tokens": 3},
                }),
            ]
            observer = ClaudeStreamObserver(state, "default")
            with patch("oksoko.claude_statusline.utc_now_iso", return_value=self.WRITTEN):
                observer.feed("\n".join(lines).encode() + b"\n")
            with patch("oksoko.adapters.claude.write_rate_limit_observation", wraps=write_rate_limit_observation) as writer, \
                    patch("oksoko.claude_statusline.utc_now_iso", return_value=self.WRITTEN):
                self.assertEqual(observer.result(), (True, None))
                self.assertEqual(observer.result(), (True, None))
                self.assertEqual(writer.call_count, 1)
            summary = observer.output_summary(1024)
            self.assertEqual(summary.text, "Final answer")
            self.assertEqual(summary.session_id, "sess-1")
            self.assertEqual(summary.metadata.get("usage_tokens"), 5)
            self.assertEqual(len(observer.rate_limit_events), 2)
            data = json.loads((state / "telemetry" / "claude" / "default.json").read_text(encoding="utf-8"))
            self.assertEqual(data["windows"], {
                "five_hour": {"used_percentage": 30, "resets_at": self.RESET_5H},
                "seven_day": {"rejected": True, "resets_at": self.RESET_7D},
            })

    def test_default_observer_still_rejects_stream_json_and_pilot_parses_direct_output(self):
        raw = "\n".join([
            json.dumps(self._event("five_hour", "allowed", used=5, reset=self.RESET_5H)),
            json.dumps({
                "type": "result", "subtype": "success", "is_error": False, "result": "Done",
                "session_id": "sess-2", "usage": {"input_tokens": 1, "output_tokens": 1},
            }),
        ]).encode()
        default_observer = BoundedJsonObserver("claude")
        default_observer.feed(raw)
        self.assertEqual(default_observer.result(), (False, None))

        adapter = ClaudeAdapter()
        proc = ProcessResult(returncode=0, stdout=raw.decode(), stderr="", timed_out=False,
                             canceled=False, duration_seconds=0.0, pid=1)
        with patch.dict(os.environ, {"OKSOKO_CLAUDE_STREAM_JSON_PILOT": "1"}):
            result = adapter.parse_output(proc)
        self.assertTrue(result.ok)
        self.assertEqual(result.output_text, "Done")
        self.assertEqual(result.provider_session_id, "sess-2")

        reset_only = json.dumps(self._event("seven_day", "rejected", reset=self.RESET_7D)).encode()
        with tempfile.TemporaryDirectory() as tmp, \
                patch("oksoko.claude_statusline.utc_now_iso", return_value=self.WRITTEN):
            state = Path(tmp) / "state"
            observer = ClaudeStreamObserver(state, "default")
            observer.feed(reset_only)
            self.assertEqual(observer.result(), (False, None))
            snapshot = read_quota(state, adapter.default_profile(), now=self.NOW)
            self.assertEqual(snapshot.availability, Availability.EXHAUSTED)
            self.assertEqual([window.name for window in snapshot.windows], ["7d"])


if __name__ == "__main__":
    unittest.main()
