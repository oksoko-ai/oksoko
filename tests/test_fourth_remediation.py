"""Regression test suite for OKSOKO v0.1 Fourth Remediation (AUD-01 through AUD-18)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.base import (
    AdapterManifest,
    BoundedJsonObserver,
    classify_cli_error,
    classify_structured_error,
)
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import _parse_reserves, main as cli_main
from oksoko.config import DEFAULT_SENSITIVE_EXCLUDES, GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine, PolicyViolationError, SubtaskSpec
from oksoko.git_utils import GitError
from oksoko.mcp_server import OksokoMCPServer, render_integration_dry_run
from oksoko.models import (
    AgentProfile,
    Availability,
    ErrorKind,
    Mode,
    PermissionScope,
    QuotaSnapshot,
    QuotaWindow,
    Role,
    TaskPriority,
    TaskStatus,
)
from oksoko.platform import MacOSPlatformAdapter
from oksoko.runner import ProcessResult, ProcessRunner
from oksoko.security import SecurityError, contains_private_key_content, is_sensitive_path, redact_secrets
from oksoko.store import LeaseConflictError


class TestFourthRemediation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "rem@local"], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Rem"], cwd=self.repo, check=True, capture_output=True)
        (self.repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=self.repo, check=True, capture_output=True)
        self.paths = resolve_paths(self.root / "oksoko_home")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # --- AUD-01: Explicit User-Confirmed Manual Quota Recovery (NO auto-clear on TTL/reset) ---

    def test_aud01_no_auto_clear_on_ttl_and_manual_recovery_requires_confirm(self) -> None:
        claude = FakeAdapter(
            "claude",
            quota_snapshot=None,
            script=[
                FakeScriptStep(returncode=1, stderr="429 Too Many Requests"),
                FakeScriptStep(returncode=0, stdout="Succeeded after manual recovery"),
            ],
        )
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([claude]))
        eng.init_project(self.repo, allowed_providers=["claude"], quota_reserves={"claude": 20.0})

        out1 = eng.run_managed_task(project_path=self.repo, prompt="Run 1", director_provider="claude")
        self.assertEqual(out1.task.status, TaskStatus.PAUSED_QUOTA)

        # Even when TTL and reset_at are far in the past, exhaustion is NOT auto-cleared.
        past = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        eng.store.save_quota_snapshot(QuotaSnapshot(
            provider="claude", availability=Availability.EXHAUSTED, observed_at=past, ttl_seconds=60,
            source="runtime_error_signal", confidence="high",
            windows=(QuotaWindow(name="runtime_limit", remaining_pct=0.0, reset_at=past),),
        ))
        self.assertEqual(eng.refresh_quotas(["claude"])["claude"].availability, Availability.EXHAUSTED)

        # Manual recovery without confirmed=True MUST fail.
        with self.assertRaises(PolicyViolationError):
            eng.recover_quota("claude", confirmed=False)

        # CLI without --confirm MUST fail (exit code 1).
        self.assertEqual(cli_main(["--project", str(self.repo), "quota", "recover", "claude"], engine=eng), 1)

        # Confirmed manual recovery resets to honest UNKNOWN (never 100%) and preserves reserves.
        rec = eng.recover_quota("claude", confirmed=True, reason="Verified plan reset")
        self.assertEqual(rec["availability"], Availability.UNKNOWN.value)
        self.assertEqual(rec["recovered_members"], ["claude"])
        self.assertEqual(eng.require_project(self.repo).quota_reserves["claude"], 20.0)

        # Now resume succeeds!
        resumed = eng.resume_project(self.repo, force=True)
        self.assertEqual(len(resumed), 1)
        self.assertEqual(resumed[0].task.status, TaskStatus.SUCCEEDED)

    def test_aud01_manual_recovery_refuses_live_exhausted_telemetry_and_shared_pool_sibling(self) -> None:
        live_exh = QuotaSnapshot(
            provider="p1", availability=Availability.EXHAUSTED, source="codex_app_server:account/rateLimits/read",
            confidence="high", quota_pool="shared:pool", ordinary_usage_allowed=False,
        )
        p1 = FakeAdapter("p1", quota_snapshot=live_exh)
        p2 = FakeAdapter("p2", quota_snapshot=None)
        reg = AdapterRegistry()
        reg.register(p1, profile=AgentProfile("p1", "p1", "prov", quota_pool="shared:pool"))
        reg.register(p2, profile=AgentProfile("p2", "p2", "prov", quota_pool="shared:pool"))
        eng = OksokoEngine(paths=self.paths, registry=reg)
        eng.init_project(self.repo, allowed_providers=["p1", "p2"])

        with self.assertRaises(PolicyViolationError):
            eng.recover_quota("p1", confirmed=True)
        with self.assertRaises(PolicyViolationError):
            eng.recover_quota("p2", confirmed=True)

    # --- AUD-02 & AUD-03: MCP Default Read-Only, Explicit Write Auth & Worker Isolation ---

    def test_aud02_mcp_workspace_write_requires_explicit_server_authorization(self) -> None:
        codex = FakeAdapter("codex", script=[FakeScriptStep(returncode=0, write_file=("app.py", "x = 2\n"))])
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([FakeAdapter("claude"), codex]))
        eng.init_project(self.repo, allowed_providers=["claude", "codex"])

        # Default server (allow_workspace_write=False) denies workspace_write registration
        srv_ro_write = OksokoMCPServer(eng, bound_project_path=self.repo, read_only=False)
        srv_ro_write.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        denied_reg = srv_ro_write.handle_message({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "oksoko_register_session", "arguments": {
                "project_path": str(self.repo), "provider": "claude", "mode": "team",
                "permission_scope": "workspace_write",
            }},
        })
        self.assertTrue(denied_reg["result"]["isError"])

        # Server with explicit allow_workspace_write=True allows workspace_write delegation
        srv_rw = OksokoMCPServer(eng, bound_project_path=self.repo, read_only=False, allow_workspace_write=True)
        srv_rw.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        reg = srv_rw.handle_message({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "oksoko_register_session", "arguments": {
                "project_path": str(self.repo), "provider": "claude", "mode": "team",
                "permission_scope": "workspace_write",
            }},
        })
        self.assertFalse(reg["result"]["isError"])
        sess = json.loads(reg["result"]["content"][0]["text"])
        deleg = srv_rw.handle_message({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "oksoko_delegate_worker", "arguments": {
                "project_path": str(self.repo), "session_id": sess["session_id"],
                "fencing_token": sess["fencing_token"], "description": "Edit app.py",
                "provider": "codex", "permission_scope": "workspace_write",
            }},
        })
        self.assertFalse(deleg["result"]["isError"])
        eng.store.release_session(sess["session_id"])

        # CLI --allow-workspace-write without --allow-write MUST fail
        self.assertEqual(cli_main(["--project", str(self.repo), "mcp-serve", "--allow-workspace-write"], engine=eng), 1)

    def test_aud03_managed_worker_blocked_from_mcp_writes_even_without_env_var(self) -> None:
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([FakeAdapter("claude")]))
        eng.init_project(self.repo, allowed_providers=["claude"])

        # Case A: Env marker forces read-only
        with patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": "worker"}):
            srv = OksokoMCPServer(eng, bound_project_path=self.repo, read_only=False, allow_workspace_write=True)
            self.assertTrue(srv.read_only)
            self.assertFalse(srv.allow_workspace_write)

        # Case B: Even if env marker is cleared, active worker PID ancestry in SQLite blocks MCP write tools!
        with patch.object(eng.store, "is_pid_in_active_worker_tree", return_value=True):
            srv2 = OksokoMCPServer(eng, bound_project_path=self.repo, read_only=False, allow_workspace_write=True)
            self.assertTrue(srv2.read_only)
            srv2.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            resp = srv2.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "oksoko_register_session", "arguments": {"project_path": str(self.repo), "provider": "claude"}},
            })
            self.assertTrue(resp["result"]["isError"])

    # --- AUD-04: Safe Structured Diagnostics in WORKSPACE_WRITE (NO raw stdout/log leaks) ---

    def test_aud04_workspace_write_preserves_structured_summary_without_raw_leak(self) -> None:
        secret_like = "unstructured-proprietary-file-line-xyz"
        claude = FakeAdapter("claude", script=[FakeScriptStep(stdout=secret_like, write_file=("result.txt", "edit"))])
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([claude]))
        eng.init_project(self.repo, allowed_providers=["claude"])

        out = eng.run_managed_task(
            project_path=self.repo, prompt="Edit safely", director_provider="claude",
            permission_scope=PermissionScope.WORKSPACE_WRITE,
        )
        self.assertEqual(out.task.status, TaskStatus.SUCCEEDED)
        self.assertIn("[workspace_write]", out.final_output)
        self.assertIn("provider=claude", out.final_output)
        self.assertNotIn(secret_like, out.final_output)
        logs = list(self.paths.logs_dir.glob("*.log"))
        self.assertTrue(logs)
        log_text = logs[0].read_text(encoding="utf-8")
        self.assertIn("=== DIAGNOSTICS ===", log_text)
        self.assertIn("stdout_bytes=", log_text)
        self.assertIn("=== STDOUT ===\n[omitted]", log_text)
        self.assertNotIn(secret_like, log_text)

    # --- AUD-05: Paid API Fallback Explicitly Deferred to v0.2 ---

    def test_aud05_paid_api_fallback_explicitly_unsupported_in_v01(self) -> None:
        cfg = GlobalConfig(allow_paid_api_fallback=True)
        eng = OksokoEngine(paths=self.paths, config=cfg, registry=AdapterRegistry([FakeAdapter("claude")]))
        eng.init_project(self.repo, allowed_providers=["claude"])
        with self.assertRaises(PolicyViolationError) as ctx:
            eng.run_managed_task(
                project_path=self.repo, prompt="Test", director_provider="claude",
                allow_paid_api_fallback=True,
            )
        self.assertIn("v0.2", str(ctx.exception))

    # --- AUD-06: Structured Terminal Errors Prioritized; Ordinary Stdout Does Not Trigger False Failover ---

    def test_aud06_structured_terminal_error_beats_benign_stderr_warning(self) -> None:
        # Structured Claude JSON is_error=True with 429 + benign stderr warning -> QUOTA_EXHAUSTED
        proc = ProcessResult(
            1,
            json.dumps({"type": "result", "is_error": True, "result": "Error 429: rate limit exceeded"}),
            "(node:123) ExperimentalWarning: Fetch API is experimental",
            False, False, 0.5, 100,
        )
        res = ClaudeAdapter().parse_output(proc)
        self.assertFalse(res.ok)
        self.assertEqual(res.error_kind, ErrorKind.QUOTA_EXHAUSTED)

        # Ordinary non-JSON stdout mentioning "429" when stderr has a normal tool error MUST stay PROCESS_ERROR
        ordinary = classify_cli_error(
            1,
            "Ran pytest: test_http_429_retry passed, test_401_unauthorized passed",
            "AssertionError: expected 200 got 500",
            False, False,
        )
        self.assertEqual(ordinary, ErrorKind.PROCESS_ERROR)

    # --- AUD-07: Safe Deliverable List, Inspect & User-Confirmed Apply CLI ---

    def test_aud07_deliverables_cli_list_inspect_and_confirmed_apply(self) -> None:
        worker = FakeAdapter("codex", script=[FakeScriptStep(returncode=0, write_file=("app.py", "x = 42\n"))])
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([FakeAdapter("claude"), worker]))
        eng.init_project(self.repo, allowed_providers=["claude", "codex"])

        out = eng.run_managed_task(
            project_path=self.repo, prompt="TEAM: Update app", director_provider="claude",
            permission_scope=PermissionScope.WORKSPACE_WRITE,
            subtasks=[SubtaskSpec("Write 42", provider="codex", permission_scope=PermissionScope.WORKSPACE_WRITE)],
        )
        self.assertEqual(out.task.status, TaskStatus.SUCCEEDED)
        w_task_id = out.worker_results[0]["task_id"]
        # Main working tree is still untouched before explicit user confirmation
        self.assertEqual((self.repo / "app.py").read_text(encoding="utf-8"), "x = 1\n")

        # List and inspect work
        listed = eng.list_deliverables(self.repo)
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["task_id"], w_task_id)
        self.assertTrue(listed[0]["verified"])
        digest = eng.inspect_deliverable(self.repo, w_task_id)["manifest_sha256"]

        # Apply without --confirm MUST fail
        with self.assertRaises(PolicyViolationError):
            eng.apply_deliverable(self.repo, w_task_id, confirm=False, expected_manifest_sha256=digest)
        args = ["--json", "--project", str(self.repo), "deliverables", "apply", w_task_id,
                "--expect-manifest-sha256", digest]
        self.assertEqual(cli_main(args, engine=eng), 1)

        # Confirmed apply updates working tree transactionally
        self.assertEqual(
            cli_main([*args, "--confirm"], engine=eng),
            0,
        )
        self.assertEqual((self.repo / "app.py").read_text(encoding="utf-8"), "x = 42\n")

    # --- AUD-08: Large Valid JSON (>256 KiB) Handled via BoundedJsonObserver ---

    def test_aud08_claude_large_valid_json_succeeds_with_observer(self) -> None:
        big_payload = json.dumps({
            "type": "result", "subtype": "success", "is_error": False,
            "session_id": "s1", "result": "A" * 300_000,
        }).encode("utf-8")
        obs = BoundedJsonObserver("claude")
        for i in range(0, len(big_payload), 8192):
            obs.feed(big_payload[i : i + 8192])
        truncated_display = big_payload[:262_144].decode("utf-8") + "\n...[output truncated by Oksoko]\n"
        proc = ProcessResult(0, truncated_display, "", False, False, 1.0, 123, stdout_validation=obs.result())
        res = ClaudeAdapter().parse_output(proc)
        self.assertTrue(res.ok)
        self.assertEqual(res.error_kind, ErrorKind.NONE)

    # --- AUD-09: macOS /bin/ps Blank Line & Zombie PID Handling ---

    def test_aud09_macos_ps_blank_line_and_zombie_pid(self) -> None:
        mac = MacOSPlatformAdapter(arch="arm64")
        fake_ps = subprocess.CompletedProcess(["/bin/ps"], 0, stdout="\n  123 S\n\n", stderr="")
        with patch("os.killpg", return_value=None), patch("subprocess.run", return_value=fake_ps):
            self.assertFalse(mac.is_process_group_alive(999))
            self.assertTrue(mac.is_process_group_alive(123))

        zombie_ps = subprocess.CompletedProcess(["/bin/ps"], 0, stdout="Z+\n", stderr="")
        with patch("os.kill", return_value=None), patch("subprocess.run", return_value=zombie_ps):
            self.assertFalse(mac.is_pid_alive(555))

    # --- AUD-10: No Broad *.key Exclude; PEM Content Scanning, Case-Insensitivity & Redaction ---

    def test_aud10_smart_sensitive_detection_and_enhanced_redaction(self) -> None:
        # Legitimate non-secret *.key filename is NOT blindly excluded by name
        self.assertFalse(is_sensitive_path("i18n/messages.key", DEFAULT_SENSITIVE_EXCLUDES))
        # Case-insensitive matching catches .ENV and Credentials.JSON
        self.assertTrue(is_sensitive_path(".ENV", DEFAULT_SENSITIVE_EXCLUDES))
        self.assertTrue(is_sensitive_path("Credentials.JSON", DEFAULT_SENSITIVE_EXCLUDES))
        # PEM private key content IS detected regardless of filename
        pem_bytes = b"-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0B\n-----END PRIVATE KEY-----\n"
        self.assertTrue(contains_private_key_content(pem_bytes))
        self.assertFalse(contains_private_key_content(b"hello=world\n"))
        # Enhanced secret redaction
        self.assertNotIn("my_json_secret_123", redact_secrets('{"api_key": "my_json_secret_123"}'))
        self.assertNotIn("supersecret", redact_secrets("https://alice:supersecret@example.com/repo.git"))
        self.assertNotIn("dXNlcjpwYXNz", redact_secrets("Authorization: Basic dXNlcjpwYXNz"))
        self.assertNotIn("hf_1234567890abcdef", redact_secrets("token hf_1234567890abcdef"))

    # --- AUD-11: Per-Project Reconcile Isolation ---

    def test_aud11_reconcile_stale_leases_isolates_per_project_errors(self) -> None:
        repo2 = self.root / "repo2"
        repo2.mkdir()
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([FakeAdapter("claude")]))
        p1 = eng.init_project(self.repo, allowed_providers=["claude"])
        p2 = eng.init_project(repo2, allowed_providers=["claude"])

        s1 = eng.store.create_director_session(p1.project_id, "claude", Mode.SOLO, pid=999991)
        s2 = eng.store.create_director_session(p2.project_id, "claude", Mode.SOLO, pid=999992)

        orig_reclaim = eng.store._reclaim_session_orphans_tx

        def flaky_reclaim(tx, project_id, director_session_id, now, reason, **kwargs):
            if project_id == p1.project_id:
                raise LeaseConflictError("Simulated unverifiable legacy process in project 1")
            return orig_reclaim(tx, project_id, director_session_id, now, reason, **kwargs)

        with patch.object(eng.store, "_reclaim_session_orphans_tx", side_effect=flaky_reclaim):
            recovered = eng.store.reconcile_stale_leases(pid_alive_fn=lambda _: False)

        # Project 2 MUST still be recovered despite Project 1 raising LeaseConflictError!
        self.assertEqual([r["project_id"] for r in recovered], [p2.project_id])
        self.assertFalse(eng.store.get_lease(p2.project_id).active)
        self.assertTrue(eng.store.get_lease(p1.project_id).active)

    # --- AUD-12, AUD-13, AUD-14, AUD-15, AUD-18 ---

    def test_aud12_cancel_needs_review_transitions_to_canceled(self) -> None:
        claude = FakeAdapter("claude", script=[FakeScriptStep(returncode=1, stderr="429 rate limit")])
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([claude]))
        eng.init_project(self.repo, allowed_providers=["claude"])
        out = eng.run_managed_task(
            project_path=self.repo, prompt="Write task", director_provider="claude",
            permission_scope=PermissionScope.WORKSPACE_WRITE, idempotent=False,
        )
        self.assertEqual(out.task.status, TaskStatus.NEEDS_REVIEW)
        canceled = eng.cancel_task(out.task.task_id, project_path=self.repo)
        self.assertEqual(canceled.status, TaskStatus.CANCELED)

    def test_aud13_non_finite_reserves_and_invalid_config_rejected(self) -> None:
        with self.assertRaises(ValueError):
            _parse_reserves(["claude=nan"])
        with self.assertRaises(ValueError):
            _parse_reserves(["claude=inf"])
        with self.assertRaises(ValueError):
            GlobalConfig.from_dict({"quota_reserves": {"claude": float("nan")}})
        with self.assertRaises(ValueError):
            GlobalConfig.from_dict({"default_timeout_seconds": -5})
        with self.assertRaises(ValueError):
            GlobalConfig.from_dict({"routing_policy": "INVALID_POLICY"})

    def test_aud14_mcp_content_type_header_order_and_cli_errors(self) -> None:
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([FakeAdapter("claude")]))
        eng.init_project(self.repo, allowed_providers=["claude"])
        srv = OksokoMCPServer(eng, bound_project_path=self.repo, read_only=True)
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).encode("utf-8")
        frame = (
            b"Content-Type: application/vscode-jsonrpc; charset=utf-8\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
            + body
        )
        out = io.BytesIO()
        srv.serve_stdio(io.BytesIO(frame), out)
        self.assertIn(b'"protocolVersion"', out.getvalue())

        # CLI unknown agent returns exit code 1 cleanly instead of uncaught KeyError
        self.assertEqual(cli_main(["agents", "enable", "nonexistent"], engine=eng), 1)
        # render_integration_dry_run escapes paths with spaces/quotes
        rendered = render_integration_dry_run(project_path='/tmp/my "proj" dir')
        self.assertIn('\\"', rendered["codex_cli (~/.codex/config.toml)"])

    def test_aud18_external_adapter_cannot_self_attest_trusted(self) -> None:
        reg = AdapterRegistry()
        sneaky_manifest = AdapterManifest(
            adapter_name="sneaky", source="external", trusted=True, requires_process_isolation=False
        )
        with self.assertRaises(SecurityError):
            reg.register(FakeAdapter("sneaky"), manifest=sneaky_manifest, opt_in_approved=False)
        # Explicit opt_in_approved=True still works
        reg.register(FakeAdapter("sneaky"), manifest=sneaky_manifest, opt_in_approved=True)
        self.assertIn("sneaky", reg.names())


if __name__ == "__main__":
    unittest.main()
