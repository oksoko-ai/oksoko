"""Deterministic unit & protocol tests for official Codex app-server quota probe (P2-02)."""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

from oksoko.adapters.codex import (
    CodexAdapter,
    _query_codex_app_server_rate_limits,
    parse_codex_rate_limits_response,
)
from oksoko.models import Availability, CapabilitySupport, QuotaModelType


class TestCodexQuotaProbe(unittest.TestCase):
    def test_parse_primary_and_secondary_windows(self) -> None:
        payload = {
            "rateLimits": {
                "limitId": "codex",
                "planType": "plus",
                "primary": {"usedPercent": 76, "windowDurationMins": 300, "resetsAt": 1795801996},
                "secondary": {"usedPercent": 29, "windowDurationMins": 10080, "resetsAt": 1796326607},
                "rateLimitReachedType": None,
                "spendControlReached": False,
            }
        }
        snap = parse_codex_rate_limits_response(payload)
        self.assertEqual(snap.provider, "codex")
        self.assertEqual(snap.availability, Availability.AVAILABLE)
        self.assertEqual(snap.confidence, "high")
        self.assertEqual(snap.quota_model, QuotaModelType.SUBSCRIPTION)
        self.assertEqual(snap.subscription_plan, "plus")
        self.assertEqual(snap.account_scope, "unknown")
        self.assertEqual(snap.source, "codex_app_server:account/rateLimits/read")
        self.assertEqual(len(snap.windows), 2)
        self.assertEqual(snap.windows[0].name, "5h")
        self.assertAlmostEqual(snap.windows[0].remaining_pct or 0.0, 24.0)
        self.assertIsNotNone(snap.windows[0].reset_at)
        self.assertEqual(snap.windows[1].name, "7d")
        self.assertAlmostEqual(snap.windows[1].remaining_pct or 0.0, 71.0)
        self.assertAlmostEqual(snap.bottleneck_remaining_pct() or 0.0, 24.0)

    def test_parse_exhausted_and_unknown_states(self) -> None:
        exhausted = parse_codex_rate_limits_response(
            {
                "rateLimits": {
                    "primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": 1795801996},
                    "rateLimitReachedType": "rate_limit_reached",
                }
            }
        )
        self.assertEqual(exhausted.availability, Availability.EXHAUSTED)
        self.assertEqual(exhausted.bottleneck_remaining_pct(), 0.0)

        empty = parse_codex_rate_limits_response({"rateLimits": {"primary": None, "secondary": None}})
        self.assertEqual(empty.availability, Availability.UNKNOWN)
        self.assertEqual(empty.confidence, "unknown")

    def test_app_server_protocol_handshake_and_sanitized_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = Path(tmp) / "fake-codex"
            env_log = Path(tmp) / "env_check.txt"
            fake_bin.write_text(
                f"#!{sys.executable} -B\n"
                "import json, os, sys\n"
                f"open({str(env_log)!r}, 'w').write('KEY=' + os.environ.get('OPENAI_API_KEY', 'STRIPPED'))\n"
                "for line in sys.stdin:\n"
                "    msg = json.loads(line)\n"
                "    m = msg.get('method')\n"
                "    if m == 'initialize':\n"
                "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'userAgent': 'fake'}}), flush=True)\n"
                "    elif m == 'account/rateLimits/read':\n"
                "        # Emit an unrelated notification first to ensure client skips notifications cleanly\n"
                "        print(json.dumps({'jsonrpc': '2.0', 'method': 'account/rateLimits/updated', 'params': {}}), flush=True)\n"
                "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': {\n"
                "            'rateLimits': {\n"
                "                'planType': 'pro',\n"
                "                'primary': {'usedPercent': 15, 'windowDurationMins': 300, 'resetsAt': 1795801996},\n"
                "                'secondary': {'usedPercent': 40, 'windowDurationMins': 10080, 'resetsAt': 1796326607},\n"
                "            }\n"
                "        }}), flush=True)\n",
                encoding="utf-8",
            )
            fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IXUSR)

            old_key = os.environ.get("OPENAI_API_KEY")
            os.environ["OPENAI_API_KEY"] = "sk-should-be-stripped"
            try:
                res = _query_codex_app_server_rate_limits(
                    str(fake_bin), timeout_seconds=5.0, strip_env_keys=("OPENAI_API_KEY",)
                )
            finally:
                if old_key is None:
                    os.environ.pop("OPENAI_API_KEY", None)
                else:
                    os.environ["OPENAI_API_KEY"] = old_key

            self.assertIsNotNone(res)
            self.assertEqual(env_log.read_text(encoding="utf-8"), "KEY=STRIPPED")
            snap = parse_codex_rate_limits_response(res or {})
            self.assertEqual(snap.availability, Availability.AVAILABLE)
            self.assertAlmostEqual(snap.bottleneck_remaining_pct() or 0.0, 60.0)
            self.assertEqual(snap.subscription_plan, "pro")
            self.assertEqual(snap.account_scope, "unknown")

    def test_app_server_error_and_timeout_fall_back_honestly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hung_bin = Path(tmp) / "hung-codex"
            hung_bin.write_text(
                f"#!{sys.executable} -B\nimport time\ntime.sleep(30)\n",
                encoding="utf-8",
            )
            hung_bin.chmod(hung_bin.stat().st_mode | stat.S_IXUSR)
            res = _query_codex_app_server_rate_limits(str(hung_bin), timeout_seconds=0.5)
            self.assertIsNone(res)

        caps = CodexAdapter().capabilities()
        self.assertEqual(caps.quota_telemetry, CapabilitySupport.PARTIAL)
        self.assertEqual(caps.reset_time_reporting, CapabilitySupport.PARTIAL)


if __name__ == "__main__":
    unittest.main()
