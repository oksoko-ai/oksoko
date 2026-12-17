"""Offline acceptance tests for Claude's opt-in status-line quota telemetry."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from oksoko import claude_statusline
from oksoko.adapters.base import AdapterDiscovery
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import parse_codex_rate_limits_response
from oksoko.adapters.registry import AdapterRegistry
from oksoko.billing import BillingEvidence
from oksoko.cli import main
from oksoko.config import SHARED_DEFAULT_STATUSLINE_STATE_ENV, GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine
from oksoko.models import Availability, CapabilitySupport, QuotaModelType, QuotaSnapshot, QuotaWindow
from oksoko.quota import QuotaRouter, merge_quota_observation


NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
EPOCH = int(NOW.timestamp())
WRITTEN = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")


class TestClaudeStatuslineQuota(unittest.TestCase):
    def setUp(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            "OKSOKO_HOME": tmp, "OKSOKO_CLAUDE_STATUSLINE_TTL_SECONDS": "300",
            "OKSOKO_MANAGED_ROLE": "",
        }))
        self.paths = resolve_paths()
        self.directory = self.paths.state_dir / "telemetry" / "claude"
        self.file = self.directory / "default.json"
        self.router = QuotaRouter(GlobalConfig())
        self.adapter = ClaudeAdapter()
        self.discovery = self.enterContext(patch.object(self.adapter, "discover_for", return_value=AdapterDiscovery(
            provider="claude", installed=True, binary_path="/fake/claude", version="2.1.42",
            authenticated=True, auth_method="claude.ai", capabilities=self.adapter.capabilities(),
        )))
        self.enterContext(patch("oksoko.adapters.claude.read_quota",
                                side_effect=lambda state, profile: claude_statusline.read_quota(state, profile, now=NOW)))
        self.enterContext(patch("oksoko.claude_statusline.utc_now_iso", return_value=WRITTEN))

    @staticmethod
    def payload() -> dict:
        return {"version": "2.1.42", "rate_limits": {
            "five_hour": {"used_percentage": 23.5, "resets_at": EPOCH + 600},
            "seven_day": {"used_percentage": 41.2, "resets_at": EPOCH + 1200},
        }}

    def run_hook(self, data: dict | bytes, profile: str = "default", *, passthrough: bool = False) -> bytes:
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        output = io.BytesIO()
        args = ["claude-statusline", "--profile", profile]
        if passthrough:
            args.append("--passthrough")
        with patch("sys.stdin", SimpleNamespace(buffer=io.BytesIO(raw))), \
                patch("sys.stdout", SimpleNamespace(buffer=output)):
            result = main(args)
        self.assertEqual(result, 0)
        return output.getvalue()

    def write_fixture(self, *, profile: str = "default", **fields) -> Path:
        for directory in (self.paths.state_dir, self.directory.parent, self.directory):
            directory.mkdir(exist_ok=True, mode=0o700)
        path = self.directory / f"{profile}.json"
        path.write_text(json.dumps({
            "schema": 1, "source": "claude_statusline", "auth_profile": profile,
            "written_at": WRITTEN, "claude_version": "2.1.42",
            "windows": self.payload()["rate_limits"], **fields,
        }), encoding="utf-8")
        path.chmod(0o600)
        return path

    def route(self, **snapshots: QuotaSnapshot):
        return self.router.select_provider(
            allowed_providers=list(snapshots), available_adapters=set(snapshots), snapshots=snapshots, now=NOW,
        )

    def test_01_writer_keeps_only_allowlisted_fields(self) -> None:
        data = self.payload()
        limits = {key: dict(value) for key, value in data["rate_limits"].items()}
        data.update(dict.fromkeys(
            ("cwd", "transcript_path", "session_id", "workspace", "cost", "email", "token"), "private",
        ))
        data["rate_limits"]["spend_limit"] = {"used_percentage": 99}
        data["rate_limits"]["five_hour"]["token"] = "private"
        self.assertEqual(self.run_hook(data).decode(), "5h 23% · 7d 41%\n")
        self.assertEqual(json.loads(self.file.read_bytes()), {
            "schema": 1, "source": "claude_statusline", "auth_profile": "default", "written_at": WRITTEN,
            "claude_version": "2.1.42", "windows": limits,
        })

    def test_02_writer_handles_missing_and_null_windows(self) -> None:
        five = self.payload()["rate_limits"]["five_hour"]
        for limits, expected in (
            ({}, {}), ({"rate_limits": None}, {}), ({"rate_limits": {"five_hour": None}}, {}),
            ({"rate_limits": {"five_hour": {"used_percentage": None}}}, {}),
            ({"rate_limits": {"five_hour": five}}, {"five_hour": five}),
        ):
            with self.subTest(limits=limits):
                self.run_hook(limits)
                self.assertEqual(json.loads(self.file.read_bytes())["windows"], expected)

    def test_writer_keeps_valid_window_when_sibling_is_malformed(self) -> None:
        five = {"utilization": 24.5, "resets_at": "2026-11-30T12:10:00Z"}
        self.assertEqual(self.run_hook({"rate_limits": {
            "five_hour": five,
            "seven_day": {"used_percentage": 10, "resets_at": "2026-11-30T12:00:00"},
            "unknown": {"used_percentage": 99, "resets_at": EPOCH},
        }}).decode(), "5h 24%\n")
        self.assertEqual(json.loads(self.file.read_bytes())["windows"], {
            "five_hour": {"used_percentage": 24.5, "resets_at": EPOCH + 600},
        })

    def test_reader_keeps_valid_window_when_sibling_is_malformed(self) -> None:
        self.write_fixture(windows={
            "five_hour": {"utilization": 24.5, "resets_at": EPOCH + 600},
            "seven_day": {"used_percentage": 10, "resets_at": "invalid"},
            "unknown": {"used_percentage": 99, "resets_at": EPOCH + 600},
        })
        snap = claude_statusline.read_quota(self.paths.state_dir, self.adapter.default_profile(), now=NOW)
        self.assertEqual([(window.name, window.remaining_pct) for window in snap.windows], [("5h", 75.5)])

    def test_03_writer_rejects_oversize_and_invalid_json(self) -> None:
        for raw in (b"{}" + b" " * (64 * 1024 - 1), b"{?", b"null", b"[]", b"\xff", b'{"unexpected": NaN}'):
            with self.subTest(length=len(raw)):
                self.assertTrue(self.run_hook(raw))
                self.assertFalse(self.file.exists())
        self.run_hook(b"{}" + b" " * (64 * 1024 - 2))
        self.assertTrue(self.file.is_file())

    def test_04_failed_replace_leaves_previous_snapshot_and_cleans_up(self) -> None:
        self.run_hook(self.payload())
        previous = self.file.read_bytes()
        with patch("oksoko.claude_statusline.os.replace", side_effect=OSError("interrupted")):
            self.run_hook({})
        self.assertEqual(self.file.read_bytes(), previous)
        self.assertEqual(list(self.directory.iterdir()), [self.file])

    def test_05_private_modes_and_invalid_profile_ids(self) -> None:
        for profile in ("../x", "", "x" * 65):
            with self.subTest(profile=profile):
                self.run_hook(self.payload(), profile)
                self.assertFalse(self.paths.state_dir.exists())
        self.run_hook(self.payload(), "x" * 64)
        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.directory / ("x" * 64 + ".json")).stat().st_mode), 0o600)

    def test_06_passthrough_preserves_original_bytes(self) -> None:
        raw = b'{ "extra": "\\u00f6", "rate_limits": null }\r\n'
        argv = [sys.executable, "-B", "-m", "oksoko", "claude-statusline", "--profile", "default", "--passthrough"]
        proc = subprocess.run(argv, input=raw, capture_output=True, check=True)
        self.assertEqual(proc.stdout, raw)
        self.assertEqual(proc.stderr, b"")
        self.assertTrue(self.file.is_file())
        self.assertEqual(self.run_hook(raw, passthrough=True), raw)

        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        with os.fdopen(write_fd, "wb") as closed_pipe:
            proc = subprocess.run(argv, input=raw, stdout=closed_pipe, stderr=subprocess.PIPE, check=True)
        self.assertEqual(proc.stderr, b"")

    def test_07_fresh_windows_have_medium_confidence_and_profile_scope(self) -> None:
        observed = NOW - timedelta(seconds=100)
        self.write_fixture(written_at=observed.isoformat())
        snap = self.adapter.probe_quota()
        self.assertEqual(snap.source, "claude_statusline")
        self.assertEqual(snap.availability, Availability.AVAILABLE)
        self.assertEqual(snap.confidence, "medium")
        self.assertEqual(snap.quota_model, QuotaModelType.SUBSCRIPTION)
        self.assertEqual(snap.auth_profile, "default")
        self.assertEqual(snap.account_scope, "default")
        self.assertEqual(snap.quota_pool, "anthropic:default")
        self.assertEqual(snap.observed_at, observed.isoformat())
        self.assertEqual(snap.ttl_seconds, 200)
        self.assertTrue(QuotaSnapshot.from_dict(snap.to_dict()).is_fresh(NOW + timedelta(seconds=199)))
        self.assertEqual([(w.name, w.remaining_pct, w.reset_at) for w in snap.windows], [
            ("5h", 76.5, "2026-11-30T12:10:00Z"), ("7d", 58.8, "2026-11-30T12:20:00Z"),
        ])
        caps = self.adapter.capabilities()
        self.assertEqual(caps.quota_telemetry, CapabilitySupport.PARTIAL)
        self.assertEqual(caps.reset_time_reporting, CapabilitySupport.PARTIAL)

    def test_08_one_window_has_low_confidence_and_reserve_applies(self) -> None:
        self.write_fixture(windows={"seven_day": {"used_percentage": 81, "resets_at": EPOCH + 300}})
        snap = self.adapter.probe_quota()
        self.assertEqual(snap.confidence, "low")
        self.assertEqual([(w.name, w.remaining_pct) for w in snap.windows], [("7d", 19)])
        self.router.config.quota_reserves = {"claude": 20}
        self.assertEqual(self.route(claude=snap).candidates[0]["status"], "reserved_for_critical")

    def test_09_ttl_and_clock_skew_give_unknown(self) -> None:
        for offset, reason in ((-301, "stale"), (61, "clock_skew")):
            with self.subTest(offset=offset):
                self.write_fixture(written_at=(NOW + timedelta(seconds=offset)).isoformat())
                snap = self.adapter.probe_quota()
                self.assertEqual(snap.source, f"claude_statusline:{reason}")
                self.assertEqual(snap.availability, Availability.UNKNOWN)
                self.assertEqual(self.route(claude=snap).candidates[0]["status"], "stale_or_unknown")
        self.write_fixture(written_at=(NOW + timedelta(seconds=60)).isoformat())
        self.assertEqual(self.route(claude=self.adapter.probe_quota()).candidates[0]["status"], "known_fresh")
        self.write_fixture(written_at=(NOW - timedelta(seconds=61)).isoformat())
        with patch.dict(os.environ, {"OKSOKO_CLAUDE_STATUSLINE_TTL_SECONDS": "60"}):
            self.assertEqual(self.adapter.probe_quota().source, "claude_statusline:stale")

    def test_09b_last_reading_survives_ttl_for_display_only(self) -> None:
        self.write_fixture(written_at=(NOW - timedelta(seconds=900)).isoformat())
        last = claude_statusline.read_last_reading(
            self.paths.state_dir, "claude", "default", "anthropic:default", now=NOW)
        self.assertEqual(last.source, "claude_statusline:stale")
        self.assertFalse(last.is_fresh(NOW))
        self.assertEqual(last.bottleneck_remaining_pct(), 58.8)
        self.assertEqual(self.route(claude=last).candidates[0]["status"], "stale_or_unknown")
        stored = QuotaSnapshot("claude", Availability.UNKNOWN, source="claude_statusline:stale",
                               auth_profile="default", observed_at=NOW.isoformat())
        from oksoko.store import StateStore
        from oksoko import telegram_miniapp
        StateStore(self.paths.db_file).save_quota_snapshot(stored)
        items, _ = telegram_miniapp.read_quota_state(self.paths, now=NOW)
        self.assertEqual(items[0]["availability"], "stale")
        self.assertEqual(items[0]["remaining_pct"], 58.8)

    def test_shared_default_reading_uses_latest_valid_windows_and_preserves_ttl(self) -> None:
        shared = self.paths.state_dir.parent / "shared"
        for path in (shared, shared / "telemetry", shared / "telemetry" / "claude"):
            path.mkdir(mode=0o700)
        path = shared / "telemetry" / "claude" / "default.json"
        recent = self.write_fixture(written_at=(NOW - timedelta(seconds=30)).isoformat(),
                                    windows={"seven_day": {"used_percentage": 80, "resets_at": EPOCH + 600}})
        path.write_bytes(recent.read_bytes())
        path.chmod(0o600)
        self.write_fixture(written_at=(NOW - timedelta(seconds=60)).isoformat())

        profile = self.adapter.default_profile()
        with patch.dict(os.environ, {SHARED_DEFAULT_STATUSLINE_STATE_ENV: str(shared), "CLAUDE_CONFIG_DIR": ""}):
            fresh = self.adapter.probe_quota()
            self.assertEqual(fresh.bottleneck_remaining_pct(), 20)
            self.assertTrue(fresh.is_fresh(NOW))
            later = NOW + timedelta(seconds=330)
            self.assertFalse(claude_statusline.read_quota(
                self.paths.state_dir, profile, now=later).windows)
            last = claude_statusline.read_last_reading(
                self.paths.state_dir, "claude", "default", profile.effective_quota_pool, now=later)
            self.assertEqual(last.bottleneck_remaining_pct(), 20)
            self.assertFalse(last.is_fresh(later))
            named = replace(profile, profile_id="claude-2", auth_profile="claude-2")
            self.assertFalse(claude_statusline.read_quota(self.paths.state_dir, named, now=NOW).windows)
            with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(shared)}):
                self.assertEqual(self.adapter.probe_quota().bottleneck_remaining_pct(), 58.8)
            self.write_fixture()
            self.assertEqual(self.adapter.probe_quota().bottleneck_remaining_pct(), 58.8)

    def test_10_expired_windows_are_dropped(self) -> None:
        windows = self.payload()["rate_limits"]
        windows["five_hour"]["resets_at"] = EPOCH
        self.write_fixture(windows=windows)
        snap = self.adapter.probe_quota()
        self.assertEqual([w.name for w in snap.windows], ["7d"])
        self.assertEqual(snap.confidence, "low")
        windows["seven_day"]["resets_at"] = EPOCH - 1
        self.write_fixture(windows=windows)
        self.assertEqual(self.adapter.probe_quota().availability, Availability.UNKNOWN)

    def test_11_exhaustion_and_runtime_hold_precedence(self) -> None:
        windows = self.payload()["rate_limits"]
        windows["five_hour"]["resets_at"] = EPOCH + 30
        windows["seven_day"]["resets_at"] = EPOCH + 95
        windows["seven_day"]["used_percentage"] = 100
        self.write_fixture(windows=windows)
        snap = self.adapter.probe_quota()
        self.assertEqual(snap.availability, Availability.EXHAUSTED)
        self.assertEqual(snap.retry_after_seconds, 95)
        self.assertEqual(self.router.next_retry_at_iso({"claude": snap}, ["claude"], now=NOW),
                         "2026-11-30T12:01:35Z")
        runtime = replace(snap, source="runtime_error_signal", confidence="high", account_scope="unknown",
                          windows=(QuotaWindow("runtime_limit", remaining_pct=0, reset_at="2026-11-30T12:01:00Z"),))
        self.assertIs(merge_quota_observation(snap, runtime, NOW), runtime)
        self.assertIs(merge_quota_observation(runtime, snap, NOW), runtime)
        after = NOW + timedelta(seconds=96)
        decision = self.router.select_provider(allowed_providers=["claude"], available_adapters={"claude"},
                                               snapshots={"claude": snap}, now=after)
        self.assertEqual(decision.candidates[0]["status"], "stale_or_unknown")
        self.assertEqual(merge_quota_observation(runtime, snap, after).availability, Availability.UNKNOWN)

    def test_12_invalid_values_unsafe_files_and_missing_data(self) -> None:
        self.assertEqual(self.adapter.probe_quota().source, "claude_statusline:missing")
        for used, reset in ((-1, EPOCH), (101, EPOCH), (float("nan"), EPOCH), (True, EPOCH),
                            (30, str(EPOCH)), (30, True)):
            with self.subTest(used=used, reset=reset):
                self.write_fixture(windows={"five_hour": {"used_percentage": used, "resets_at": reset}})
                self.assertEqual(self.adapter.probe_quota().source, "claude_statusline:invalid")
        self.write_fixture(profile="claude-2").replace(self.file)
        self.assertEqual(self.adapter.probe_quota().source, "claude_statusline:invalid")
        self.write_fixture().chmod(0o620)
        self.assertEqual(self.adapter.probe_quota().availability, Availability.UNKNOWN)
        self.file.unlink()
        self.file.symlink_to(self.write_fixture(profile="claude-2"))
        self.assertEqual(self.adapter.probe_quota().availability, Availability.UNKNOWN)
        self.file.unlink()
        self.write_fixture().write_bytes(b"?" * (64 * 1024 + 1))
        self.assertEqual(self.adapter.probe_quota().availability, Availability.UNKNOWN)

    def test_13_discovery_and_billing_take_precedence(self) -> None:
        self.write_fixture()
        discovery = self.discovery.return_value
        for fields, availability in (
            ({"installed": False}, Availability.OFFLINE),
            ({"authenticated": False}, Availability.AUTH_REQUIRED),
            ({"authenticated": None}, Availability.AUTH_REQUIRED),
            ({"billing": BillingEvidence(mode="paid_api")}, Availability.AUTH_REQUIRED),
        ):
            with self.subTest(fields=fields):
                self.discovery.return_value = replace(discovery, **fields)
                with patch("oksoko.adapters.claude.read_quota") as reader:
                    self.assertEqual(self.adapter.probe_quota().availability, availability)
                    reader.assert_not_called()

    def test_14_named_profiles_keep_separate_snapshots_pools_and_doctor_snippets(self) -> None:
        self.write_fixture()
        self.write_fixture(profile="claude-2", windows={
            "five_hour": {"used_percentage": 97, "resets_at": EPOCH + 300},
        })
        registry = AdapterRegistry([self.adapter])
        profile = replace(self.adapter.default_profile(), profile_id="claude-2", auth_profile="claude-2",
                          quota_pool="claude:claude-2")
        registry.register(self.adapter, profile=profile)
        wrapper = self.paths.state_dir.parent.resolve() / "local bin" / "oksoko"
        wrapper.parent.mkdir()
        wrapper.touch()
        link = wrapper.parent.parent / "oksoko"
        link.symlink_to(wrapper)
        with patch.object(registry, "safe_discover", side_effect=lambda name: replace(
            self.discovery.return_value, profile=registry.get_profile(name),
        )):
            engine = OksokoEngine(paths=self.paths, registry=registry)
            with patch("oksoko.core.shutil.which", return_value=str(link)):
                snippets = engine.doctor()["claude_statusline"]
            with patch("oksoko.core.shutil.which", return_value=None):
                fallback = engine.doctor()["claude_statusline"]
        escaped_wrapper = str(wrapper).replace(" ", "\\ ")
        for name in ("default", "claude-2"):
            self.assertEqual(snippets[name]["statusLine"], {
                "type": "command", "command": f"{escaped_wrapper} claude-statusline --profile {name}",
            })
            self.assertEqual(fallback[name]["statusLine"], {
                "type": "command", "command": f"oksoko claude-statusline --profile {name}",
            })
        snapshots = {name: registry.safe_probe_quota(name) for name in ("claude", "claude-2")}
        pools = self.router.summarize_quota_pools(providers=list(snapshots), snapshots=snapshots, now=NOW)
        self.assertEqual(pools["anthropic:default"]["bottleneck_remaining_pct"], 58.8)
        self.assertEqual(pools["claude:claude-2"]["bottleneck_remaining_pct"], 3)
        self.assertEqual(snapshots["claude-2"].account_scope, "claude-2")

    def test_15_normalized_routing_compares_claude_and_codex(self) -> None:
        self.write_fixture()
        claude = self.adapter.probe_quota()
        for used, winner in ((80, "claude"), (10, "codex")):
            with self.subTest(used=used):
                codex = parse_codex_rate_limits_response({"rateLimits": {
                    "primary": {"usedPercent": used, "windowDurationMins": 300, "resetsAt": EPOCH + 600},
                }})
                decision = self.route(claude=claude, codex=replace(codex, observed_at=WRITTEN))
                self.assertEqual(decision.selected_provider, winner)
                self.assertEqual(decision.confidence, "normalized_known")

    def test_16_reader_source_uses_only_local_telemetry(self) -> None:
        source = Path(claude_statusline.__file__).read_text(encoding="utf-8")
        self.assertNotRegex(source, r"~/\.claude|\.credentials|CLAUDE_CONFIG_DIR|\brequests\b|\burllib\b|\bsocket\b")
        self.assertNotRegex(source, r"\bsubprocess\b|https?://")
