"""Regression tests for P1-08..12, P2-01, P2-03, P2-06, P2-07, and P2-11."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from oksoko.adapters.base import AdapterCapabilities, AdapterManifest, classify_cli_error
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine, PolicyViolationError
from oksoko.mcp_server import OksokoMCPServer
from oksoko.memory import DevamMemoryManager
from oksoko.models import (
    AgentProfile,
    Availability,
    CapabilitySupport,
    CheckpointRecord,
    ErrorKind,
    Mode,
    PermissionScope,
    QuotaSnapshot,
    QuotaWindow,
    TaskPriority,
    utc_now_iso,
)
from oksoko.quota import QuotaRouter
from oksoko.runner import ProcessResult
from oksoko.security import SecurityError
from oksoko.store import StateStore


class TestP1SecurityPolicyAndP2Remediation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.proj = self.root / "proj_a"
        self.proj.mkdir()
        self.proj_b = self.root / "proj_b"
        self.proj_b.mkdir()
        self.paths = resolve_paths(self.root / "state")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _snap(self, provider: str, pct: float, *, pool: str | None = None) -> QuotaSnapshot:
        return QuotaSnapshot(
            provider=provider,
            availability=Availability.AVAILABLE,
            observed_at=utc_now_iso(),
            source="manual",
            confidence="high",
            quota_pool=pool,
            windows=(QuotaWindow("5h", remaining_pct=pct),),
        )

    def test_p1_08_and_p2_07_mcp_connection_binding_redacted_status_and_protocol_errors(self) -> None:
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([FakeAdapter("claude"), FakeAdapter("codex")]))
        eng.init_project(self.proj, allowed_providers=["claude", "codex"])
        eng.init_project(self.proj_b, allowed_providers=["claude", "codex"])

        # Bound MCP server to proj_a only
        srv_a = OksokoMCPServer(eng, bound_project_path=self.proj, read_only=False)
        srv_other = OksokoMCPServer(eng, bound_project_path=self.proj, read_only=False)

        for server in (srv_a, srv_other):
            server.handle_message({"jsonrpc": "2.0", "id": 0, "method": "initialize"})

        # 1. Cross-project read MUST be rejected
        cross = srv_a.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "oksoko_status", "arguments": {"project_path": str(self.proj_b)}},
            }
        )
        self.assertTrue(cross["result"]["isError"])
        self.assertIn("UNAUTHORIZED", cross["result"]["content"][0]["text"])

        # 2. Register director on srv_a -> status output MUST NOT leak session_id or fencing_token!
        reg = srv_a.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "oksoko_register_session",
                    "arguments": {"project_path": str(self.proj), "provider": "claude"},
                },
            }
        )
        sess_data = json.loads(reg["result"]["content"][0]["text"])
        st = srv_a.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "oksoko_status", "arguments": {"project_path": str(self.proj)}},
            }
        )
        st_data = json.loads(st["result"]["content"][0]["text"])
        self.assertNotIn("session_id", st_data["lease"])
        self.assertNotIn("fencing_token", st_data["lease"])

        # 3. Another MCP connection cannot hijack srv_a's session_id + fencing_token!
        hijack = srv_other.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "oksoko_checkpoint",
                    "arguments": {
                        "project_path": str(self.proj),
                        "session_id": sess_data["session_id"],
                        "fencing_token": sess_data["fencing_token"],
                        "summary": "hijacked",
                        "next_step": "evil",
                    },
                },
            }
        )
        self.assertTrue(hijack["result"]["isError"])
        self.assertIn("UNAUTHORIZED", hijack["result"]["content"][0]["text"])

        # 4. P2-07: Unknown tool name MUST return JSON-RPC protocol error (-32602), not result/isError!
        unk = srv_a.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "does_not_exist", "arguments": {}},
            }
        )
        self.assertIn("error", unk)
        self.assertEqual(unk["error"]["code"], -32602)

        # 5. P2-07: Wrong argument type (string instead of array) MUST be rejected!
        bad_type = srv_a.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "oksoko_checkpoint",
                    "arguments": {
                        "project_path": str(self.proj),
                        "session_id": sess_data["session_id"],
                        "fencing_token": sess_data["fencing_token"],
                        "summary": "ok",
                        "next_step": "ok",
                        "completed_items": "not-a-list",
                    },
                },
            }
        )
        self.assertIn("error", bad_type)
        self.assertEqual(bad_type["error"]["code"], -32602)

        # 6. Close session cleanly via oksoko_close_session
        closed = srv_a.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "oksoko_close_session",
                    "arguments": {
                        "project_path": str(self.proj),
                        "session_id": sess_data["session_id"],
                        "fencing_token": sess_data["fencing_token"],
                    },
                },
            }
        )
        self.assertFalse(closed["result"]["isError"])

    def test_p1_09_readonly_sandbox_unsupported_rejected_for_read_only_tasks(self) -> None:
        unsafe_ro = FakeAdapter(
            "no-ro",
            capabilities_override=AdapterCapabilities(
                headless_exec=CapabilitySupport.SUPPORTED,
                director_capable=CapabilitySupport.SUPPORTED,
                worker_capable=CapabilitySupport.SUPPORTED,
                readonly_sandbox=CapabilitySupport.UNSUPPORTED,
            ),
        )
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([unsafe_ro]))
        eng.init_project(self.proj, allowed_providers=["no-ro"])
        with self.assertRaises(PolicyViolationError):
            eng.run_managed_task(
                project_path=self.proj,
                prompt="Read only task",
                director_provider="no-ro",
                permission_scope=PermissionScope.READ_ONLY,
            )

    def test_p1_10_untrusted_adapter_defaults_to_deny_and_isolation_required_rejected(self) -> None:
        reg = AdapterRegistry([])
        untrusted = FakeAdapter("ext")
        manifest_no_iso = AdapterManifest(
            adapter_name="ext", source="external", trusted=False, requires_process_isolation=False
        )
        # Default opt_in_approved MUST be False (rejects without explicit approval!)
        with self.assertRaises(SecurityError):
            reg.register(untrusted, manifest=manifest_no_iso)

        # Manifest requiring process isolation MUST be rejected even with opt_in_approved=True in v0.1
        manifest_iso = AdapterManifest(
            adapter_name="ext-iso", source="external", trusted=False, requires_process_isolation=True
        )
        with self.assertRaises(SecurityError):
            reg.register(FakeAdapter("ext-iso"), manifest=manifest_iso, opt_in_approved=True)

    def test_p1_11_concurrent_human_edit_preserved_and_same_second_checkpoints_ordered(self) -> None:
        mgr = DevamMemoryManager(self.paths.locks_dir)
        devam = self.proj / "devam.md"
        devam.write_text("# Human Notes\nInitial note.\n", encoding="utf-8")

        cp1 = CheckpointRecord(
            checkpoint_id="cp-first",
            project_id="p1",
            session_id="s1",
            task_id="t1",
            director_provider="claude",
            workers=[],
            summary="First",
            completed_items=[],
            pending_items=[],
            decisions=[],
            test_evidence=[],
            failed_attempts=[],
            open_issues=[],
            next_step="Step 1",
            git_snapshot={},
            created_at="2026-11-27T12:00:00Z",
        )
        cp2 = CheckpointRecord(
            checkpoint_id="cp-second",
            project_id="p1",
            session_id="s1",
            task_id="t1",
            director_provider="codex",
            workers=[],
            summary="Second",
            completed_items=[],
            pending_items=[],
            decisions=[],
            test_evidence=[],
            failed_attempts=[],
            open_issues=[],
            next_step="Step 2",
            git_snapshot={},
            created_at="2026-11-27T12:00:00Z",
        )

        # Simulate external human editor writing AFTER read and RIGHT BEFORE os.replace!
        injected = {"done": False}

        def _human_race_hook() -> None:
            if not injected["done"]:
                injected["done"] = True
                devam.write_text(
                    devam.read_text(encoding="utf-8") + "\nCONCURRENT_HUMAN_EDIT_MUST_SURVIVE\n",
                    encoding="utf-8",
                )

        mgr.write_checkpoint(self.proj, cp1, _pre_replace_hook=_human_race_hook)
        final_text = devam.read_text(encoding="utf-8")
        self.assertIn("CONCURRENT_HUMAN_EDIT_MUST_SURVIVE", final_text)
        self.assertNotIn("First", final_text)
        self.assertIn("First", mgr.read(self.proj)[0])

        # Same-second checkpoints MUST return cp-second via monotonic rowid ordering!
        store = StateStore(self.paths.db_file)
        proj = store.register_project(self.proj, allowed_providers=["claude", "codex"])
        cp1.project_id = proj.project_id
        cp2.project_id = proj.project_id
        session = store.create_director_session(proj.project_id, "codex", Mode.SOLO)
        for checkpoint in (cp1, cp2):
            checkpoint.session_id = session.session_id
            store.save_checkpoint(checkpoint, expected_session_id=session.session_id,
                                  expected_fencing_token=session.fencing_token)
        self.assertEqual(store.get_latest_checkpoint(proj.project_id).checkpoint_id, "cp-second")

    def test_p1_12_config_rejects_string_false_for_bool_fields(self) -> None:
        with self.assertRaises(ValueError):
            GlobalConfig.from_dict({"allow_paid_api_fallback": "false"})
        with self.assertRaises(ValueError):
            GlobalConfig.from_dict({"auto_failover": "false"})

    def test_p2_01_reserve_enforced_on_explicit_agent_pool_min_consistent_and_fresh_snapshot_kept(self) -> None:
        # 1. Explicit agent below reserve MUST be blocked for NORMAL tasks!
        claude = FakeAdapter("claude", quota_snapshot=self._snap("claude", 3.0))
        eng = OksokoEngine(paths=self.paths, registry=AdapterRegistry([claude]))
        eng.init_project(
            self.proj,
            allowed_providers=["claude"],
            auto_failover=False,
            quota_reserves={"claude": 20.0},
        )
        with self.assertRaises(PolicyViolationError):
            eng.run_managed_task(
                project_path=self.proj,
                prompt="Normal task should respect 20% reserve",
                director_provider="claude",
                priority=TaskPriority.NORMAL,
            )
        self.assertEqual(len(claude.calls), 0)

        # 2. Shared pool with 10% and 90% members -> pool bottleneck is 10%, so independent 50% wins!
        router = QuotaRouter(GlobalConfig())
        snaps = {
            "p_a": self._snap("p_a", 10.0, pool="shared:1"),
            "p_b": self._snap("p_b", 90.0, pool="shared:1"),
            "indep": self._snap("indep", 50.0, pool="indep:1"),
        }
        dec = router.select_provider(
            allowed_providers=["p_a", "p_b", "indep"],
            available_adapters={"p_a", "p_b", "indep"},
            snapshots=snaps,
            quota_pools={"p_a": "shared:1", "p_b": "shared:1", "indep": "indep:1"},
        )
        self.assertEqual(dec.selected_provider, "indep")

        # 3. Fresh manual numeric snapshot MUST NOT be wiped out by a subsequent unknown probe!
        unk_adapter = FakeAdapter("ollama", quota_snapshot=None)
        eng2 = OksokoEngine(paths=resolve_paths(self.root / "state2"), registry=AdapterRegistry([unk_adapter]))
        eng2.set_quota_snapshot(self._snap("ollama", 77.0))
        refreshed = eng2.refresh_quotas(["ollama"])
        self.assertEqual(refreshed["ollama"].bottleneck_remaining_pct(), 77.0)

    def test_p2_03_corrupt_json_exit_0_fails_and_retry_budget_0_runs_once(self) -> None:
        # P2-03: Arbitrary test stdout mentioning HTTP 429 with non-quota stderr MUST NOT be quota_exhausted!
        self.assertEqual(
            classify_cli_error(
                1,
                stdout="FAILED test_http_client.py::test_retry - AssertionError: expected 200 got 429",
                stderr="pytest exited with code 1",
                timed_out=False,
                canceled=False,
            ),
            ErrorKind.PROCESS_ERROR,
        )

        # Corrupt structured JSON with exit code 0 MUST NOT silently succeed!
        bad_proc = ProcessResult(
            returncode=0, stdout="{broken json", stderr="", timed_out=False, canceled=False, duration_seconds=0.1, pid=1
        )
        for adapter in (ClaudeAdapter(), CodexAdapter(), AgyAdapter()):
            res = adapter.parse_output(bad_proc)
            self.assertFalse(res.ok, f"{adapter.name} accepted corrupt JSON as ok!")
            self.assertEqual(res.error_kind, ErrorKind.PROCESS_ERROR)

        # max_retries=0 MUST run at most 1 attempt total (never 2)!
        c1 = FakeAdapter(
            "claude",
            script=[FakeScriptStep(returncode=1, stderr="429 quota exceeded")],
            quota_snapshot=self._snap("claude", 40.0),
        )
        c2 = FakeAdapter("codex", quota_snapshot=self._snap("codex", 80.0))
        eng = OksokoEngine(
            paths=resolve_paths(self.root / "state_r0"),
            registry=AdapterRegistry([c1, c2]),
            config=GlobalConfig(max_retries=0),
        )
        eng.init_project(self.proj, allowed_providers=["claude", "codex"], auto_failover=True)
        out = eng.run_managed_task(project_path=self.proj, prompt="No retries", director_provider="claude")
        self.assertEqual(eng.store.count_attempts(out.task.task_id), 1)
        self.assertEqual(len(c2.calls), 0)

    def test_p2_06_redaction_never_corrupts_stored_event_json(self) -> None:
        store = StateStore(self.paths.db_file)
        store.append_event("test.secret", "tester", {"msg": "prefix API_KEY=secret123"})
        events = store.list_events(limit=5)
        self.assertEqual(len(events), 1)
        self.assertNotIn("secret123", events[0]["payload"]["msg"])
        self.assertIn("[REDACTED]", events[0]["payload"]["msg"])

    def test_p2_11_installer_uses_isolated_python_and_protects_foreign_binary(self) -> None:
        fake_home = self.root / "home_p211"
        bin_dir = fake_home / ".local" / "bin"
        bin_dir.mkdir(parents=True)
        foreign = bin_dir / "oksoko"
        foreign.write_text("#!/bin/sh\necho FOREIGN_BINARY\n", encoding="utf-8")
        foreign.chmod(0o755)

        repo_root = Path(__file__).resolve().parents[1]
        env = os.environ.copy()
        env["HOME"] = str(fake_home)
        # Installer MUST refuse to overwrite foreign binary!
        ins = subprocess.run(
            ["bash", str(repo_root / "scripts" / "install.sh")],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(ins.returncode, 0)
        self.assertIn("FOREIGN_BINARY", foreign.read_text(encoding="utf-8"))

        # Uninstaller MUST refuse to delete foreign binary!
        unins = subprocess.run(
            ["bash", str(repo_root / "scripts" / "uninstall.sh")],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(unins.returncode, 0)
        self.assertTrue(foreign.exists())

        # On clean target, installed wrapper uses `python3 -I` (ignores malicious CWD oksoko.py!)
        foreign.unlink()
        ins_ok = subprocess.run(
            ["bash", str(repo_root / "scripts" / "install.sh")],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(ins_ok.returncode, 0, ins_ok.stderr)
        poison_dir = self.root / "poison_cwd"
        poison_dir.mkdir()
        (poison_dir / "oksoko.py").write_text("raise RuntimeError('HIJACKED_FROM_CWD')\n", encoding="utf-8")
        run_ver = subprocess.run(
            [str(foreign), "--version"],
            cwd=str(poison_dir),
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(run_ver.returncode, 0, run_ver.stderr)
        self.assertIn("oksoko", run_ver.stdout)


if __name__ == "__main__":
    unittest.main()
