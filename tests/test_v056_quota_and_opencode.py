"""Offline regressions for v0.5.6 quota display, routing, and OpenCode output."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from oksoko import claude_statusline
from oksoko.adapters import AdapterRegistry, RunRequest
from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.opencode import OpenCodeAdapter
from oksoko.cli import main
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine
from oksoko.models import Availability, ErrorKind, PermissionScope, QuotaSnapshot, RoutingPolicy
from oksoko.quota import QuotaRouter
from oksoko.runner import OUTPUT_TRUNCATION_MARKER, ProcessResult


def usage_group(name, *buckets):
    return {
        "name": name,
        "description": f"Models within this group: {name}",
        "buckets": [
            {"window": window, "remaining_fraction": fraction, "reset_time": reset}
            for window, fraction, reset in buckets
        ],
    }


class AgyQuotaTests(unittest.TestCase):
    reset = "2035-01-01T00:00:00Z"

    def setUp(self):
        self.adapter = AgyAdapter()
        self.profile = self.adapter.default_profile()

    def snapshot(self, model, *groups):
        return self.adapter._snapshot(self.adapter._groups({"groups": list(groups)}), model, self.profile)

    def test_default_and_unset_use_single_real_pool(self):
        placeholder = usage_group("Gemini Models", ("5h", 1, 0))
        real = usage_group("Other Models", ("weekly", 0.75, self.reset))
        for model in (None, "default"):
            with self.subTest(model=model):
                snap = self.snapshot(model, placeholder, real)
                self.assertEqual(snap.availability, Availability.AVAILABLE)
                self.assertEqual(snap.effective_quota_pool, "agy:default:Other Models")
                self.assertEqual(snap.bottleneck_remaining_pct(), 75)
                self.assertEqual(snap.windows, snap.model_pools[snap.effective_quota_pool])

    def test_default_uses_tightest_window_across_pools_and_routes_ahead_of_unknown(self):
        gemini = usage_group("Gemini Models", ("5h", 0.75, self.reset))
        other = usage_group("Other Models", ("5h", 0.9, self.reset), ("weekly", 0.4, self.reset))
        snap = self.snapshot("default", gemini, other)
        self.assertEqual(snap.availability, Availability.AVAILABLE)
        self.assertEqual(snap.effective_quota_pool, "agy:default:Other Models")
        self.assertEqual(snap.bottleneck_remaining_pct(), 40)
        self.assertEqual(snap.windows, snap.model_pools[snap.effective_quota_pool])
        route = QuotaRouter(GlobalConfig()).select_provider(
            allowed_providers=["claude", "agy"], available_adapters={"claude", "agy"},
            snapshots={"agy": snap, "claude": QuotaSnapshot("claude", Availability.UNKNOWN)},
            policy=RoutingPolicy.MAX_QUOTA,
        )
        self.assertEqual(route.selected_provider, "agy")
        self.assertEqual({item["provider"]: item["status"] for item in route.candidates},
                         {"agy": "known_fresh", "claude": "stale_or_unknown"})

        exhausted = usage_group("Other Models", ("weekly", 0, self.reset))
        snap = self.snapshot("default", gemini, exhausted)
        self.assertEqual(snap.availability, Availability.EXHAUSTED)
        self.assertEqual(snap.bottleneck_remaining_pct(), 0)

    def test_epoch_zero_pool_is_unknown_in_agent_and_deduplicated_output(self):
        paths = resolve_paths(Path(self.enterContext(tempfile.TemporaryDirectory())) / "state")
        engine = OksokoEngine(paths=paths, registry=AdapterRegistry([self.adapter]))
        for reset in ("1970-01-01T00:00:00Z", 0, "0"):
            with self.subTest(reset=reset):
                data = {"groups": [usage_group("Gemini Models", ("5h", 1, reset), ("weekly", 1, reset))]}
                with patch.object(self.adapter, "native_context", return_value=Mock()), \
                        patch.object(self.adapter, "_probe", return_value=(0, data)):
                    summary = engine.quota_summary()
                agent = summary["quotas"]["agy"]
                pool = summary["quota_pools"][agent["quota_pool"]]
                self.assertEqual((agent["availability"], agent["confidence"], agent["windows"]),
                                 ("unknown", "unknown", []))
                self.assertEqual((pool["availability"], pool["bottleneck_remaining_pct"], pool["windows"]),
                                 ("unknown", None, []))

    def test_placeholder_window_is_removed_from_mixed_pool(self):
        group = usage_group("Gemini Models", ("5h", 1, "1970-01-01T00:00:00Z"), ("weekly", 0.4, self.reset))
        snap = self.snapshot("gemini-models", group)
        self.assertEqual(snap.availability, Availability.AVAILABLE)
        self.assertEqual([(window.name, window.remaining_pct) for window in snap.windows], [("weekly", 40)])


class ClaudeQuotaCliTests(unittest.TestCase):
    def test_stale_display_keeps_only_unexpired_windows_and_leaves_routing_unknown(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"OKSOKO_HOME": str(root / "oksoko"),
                                                 "OKSOKO_CLAUDE_STATUSLINE_TTL_SECONDS": "300"}))
        self.enterContext(patch.object(claude_statusline, "shared_default_claude_statusline_state", return_value=None))
        now = datetime(2030, 1, 2, 12, tzinfo=timezone.utc)
        observed = (now - timedelta(hours=6)).isoformat()
        self.enterContext(patch("oksoko.cli.datetime", wraps=datetime)).now.return_value = now
        self.enterContext(patch("oksoko.core.datetime", wraps=datetime)).now.return_value = now
        self.enterContext(patch.object(claude_statusline, "utc_now_iso", return_value=observed))
        paths = resolve_paths()
        adapter = FakeAdapter("claude")
        engine = OksokoEngine(paths=paths, registry=AdapterRegistry([adapter]))
        profile = engine.registry.get_profile("claude")
        self.enterContext(patch.object(adapter, "probe_quota", side_effect=lambda: claude_statusline.read_quota(
            paths.state_dir, profile, now=now,
        )))

        def quota_output(*flags):
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main([*flags, "--project", str(root), "quota"], engine=engine), 0)
            return output.getvalue()

        for five_hour_offset, expected in ((60, "5h=95%, 7d=68%"), (-1, "7d=68%")):
            with self.subTest(five_hour_offset=five_hour_offset):
                limits = {
                    "five_hour": {"used_percentage": 5, "resets_at": int(now.timestamp()) + five_hour_offset},
                    "seven_day": {"used_percentage": 32, "resets_at": int(now.timestamp()) + 1200},
                }
                claude_statusline.write_statusline(
                    "default", False, io.BytesIO(json.dumps({"rate_limits": limits}).encode()), io.BytesIO(),
                )
                human = quota_output()
                self.assertIn("availability=unknown", human)
                self.assertIn(f"windows=[{expected} (stale, 6h ago)]", human)
                if five_hour_offset < 0:
                    self.assertNotIn("5h=", human)

                quota = json.loads(quota_output("--json"))["quotas"]["claude"]
                self.assertEqual((quota["availability"], quota["windows"]), ("unknown", []))
                last = quota["last_reading"]
                self.assertEqual((last["stale"], last["observed_at"], last["age_seconds"]), (True, observed, 21600))
                self.assertEqual([w["name"] for w in last["windows"]],
                                 ["5h", "7d"] if five_hour_offset > 0 else ["7d"])
                stored = engine.store.get_quota_snapshot("claude")
                self.assertEqual((stored.availability, stored.windows), (Availability.UNKNOWN, ()))
                route = engine.router.select_provider(
                    allowed_providers=["claude"], available_adapters={"claude"}, snapshots={"claude": stored}, now=now,
                )
                self.assertEqual(route.candidates[0]["status"], "stale_or_unknown")


class OpenCodeOutputTests(unittest.TestCase):
    def setUp(self):
        self.adapter = OpenCodeAdapter()

    @staticmethod
    def process(stdout="", **fields):
        return ProcessResult(0, stdout, "", False, False, 0.1, pid=None, **fields)

    @staticmethod
    def jsonl(*events):
        return "\r\n".join(json.dumps(event, ensure_ascii=False) for event in events)

    def test_read_only_command(self):
        argv = self.adapter.build_command(RunRequest(
            prompt="Inspect", working_dir=Path.cwd(), binary_path="opencode",
            permission_scope=PermissionScope.READ_ONLY,
        ))
        self.assertEqual(argv, ["opencode", "run", "--agent", "plan", "--pure", "--format", "json", "--", "Inspect"])

    def test_stream_assembles_only_assistant_text_and_redacts_across_records(self):
        token = "ghp_" + "A" * 36
        events = self.jsonl(
            {"type": "step_start", "sessionID": "ses_fixture", "part": {"type": "step-start"}},
            {"type": "text", "sessionID": "ses_fixture", "part": {"type": "text", "text": f"Café {token[:12]}"}},
            {"type": "tool_use", "part": {"type": "tool", "text": "tool transcript"}},
            {"type": "reasoning", "part": {"type": "reasoning", "text": "private reasoning"}},
            {"type": "step_start", "part": {"type": "step-start"}},
            {"type": "part", "part": {"type": "text", "text": token[:12]}},
            {"type": "part", "part": {"type": "text", "text": token[12:] + "\nDone."}},
            {"type": "step_finish", "part": {"type": "step-finish", "reason": "stop"}},
        )
        observer = self.adapter.stdout_observer()
        raw = events.encode()
        for offset in range(0, len(raw), 3):
            observer.feed(raw[offset:offset + 3])
        result = self.adapter.parse_output(self.process(
            stdout_validation=observer.result(), stdout_json=observer.output_summary(65536),
        ))
        self.assertTrue(result.ok)
        self.assertEqual(result.output_text, "[REDACTED_GH_TOKEN]\nDone.")
        self.assertEqual(result.provider_session_id, "ses_fixture")

    def test_result_text_takes_precedence_and_single_object_remains_supported(self):
        terminal = {"type": "result", "result": "Final.", "usage": {"input_tokens": 13, "output_tokens": 7}}
        for stdout in (json.dumps(terminal, indent=2), self.jsonl({"type": "text", "text": "Draft."}, terminal)):
            with self.subTest(stdout=stdout):
                result = self.adapter.parse_output(self.process(stdout))
                self.assertTrue(result.ok)
                self.assertEqual(result.output_text, "Final.")
                self.assertEqual(result.raw_metadata, {"usage_tokens": 20})

    def test_nested_error_overrides_partial_text_even_on_zero_exit(self):
        token = "ghp_" + "A" * 36
        stdout = self.jsonl(
            {"type": "text", "sessionID": "ses_fixture", "part": {"type": "text", "text": "partial"}},
            {"type": "error", "error": {"name": "APIError",
                                       "data": {"statusCode": 429, "message": f"Rate limit exceeded ({token})"}}},
        )
        result = self.adapter.parse_output(self.process(stdout))
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, ErrorKind.QUOTA_EXHAUSTED)
        self.assertEqual(result.output_text, "")
        self.assertIsNone(result.provider_session_id)
        self.assertNotIn(token, result.error_message)
        self.assertIn("[REDACTED_GH_TOKEN]", result.error_message)

    def test_redacts_before_output_truncation_and_rejects_invalid_or_oversized_transcripts(self):
        token = "ghp_" + "A" * 36
        observer = self.adapter.stdout_observer()
        observer.feed(self.jsonl(
            {"type": "text", "text": "Answer: " + token},
            {"type": "step_finish", "part": {"type": "step-finish", "reason": "stop"}},
        ))
        self.assertEqual(observer.result(), (True, None))
        self.assertEqual(observer.output_summary(12).text, "Answer: [RED" + OUTPUT_TRUNCATION_MARKER)

        for tail in ("\n{\"type\":", "\n" + " " * 256):
            with self.subTest(tail=tail[:16]):
                observer = self.adapter.stdout_observer()
                observer.MAX_PARSE_BYTES = 128
                observer.feed(self.jsonl({"type": "text", "text": "partial"}) + tail)
                self.assertEqual(observer.result(), (False, None))
                self.assertIsNone(observer.output_summary(65536))


if __name__ == "__main__":
    unittest.main()
