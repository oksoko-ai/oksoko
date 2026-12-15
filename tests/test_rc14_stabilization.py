"""Regression tests for RC13 independent audit findings (RC13-01..RC13-10)."""

from __future__ import annotations

import io
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import test_rc5_stabilization as fixtures
from oksoko import __version__, git_utils
from oksoko.adapters.base import RunRequest, run_probe_cmd
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.context import NativeContext, ProviderContextError
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import build_parser
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine, SubtaskSpec
from oksoko.git_utils import GitError, create_isolated_worktree
from oksoko.mcp_server import OksokoMCPServer, render_integration_dry_run
from oksoko.models import Availability, Mode, PermissionScope, QuotaSnapshot, QuotaWindow, TaskStatus
from oksoko.platform import get_platform
from oksoko.quota import QuotaRouter
from oksoko.security import redact_data, redact_secrets
from oksoko.store import StateStore, StoreError


class RC14StabilizationTests(unittest.TestCase):
    setUp = fixtures.RC5StabilizationTests.setUp
    git = fixtures.RC5StabilizationTests.git
    engine = fixtures.RC5StabilizationTests.engine

    def test_rc13_01_partial_clone_and_ssh_command_blocked(self):
        origin = self.root / "origin"
        origin.mkdir()
        self.git(origin, "init", "-q")
        self.git(origin, "config", "user.name", "RC14 Test")
        self.git(origin, "config", "user.email", "rc14@example.invalid")
        self.git(origin, "config", "uploadpack.allowFilter", "true")
        (origin / "README.md").write_text("hello\n", encoding="utf-8")
        self.git(origin, "add", "README.md")
        self.git(origin, "commit", "-q", "-m", "init")

        partial = self.root / "partial"
        subprocess.run(
            ["git", "clone", "-q", "--filter=blob:none", "--no-checkout", f"file://{origin}", str(partial)],
            check=True,
        )
        marker = self.root / "ssh_ran.txt"
        ssh_stub = self.root / "ssh_stub.sh"
        ssh_stub.write_text(f"#!/bin/sh\necho ran > {shlex.quote(str(marker))}\nexit 1\n", encoding="utf-8")
        ssh_stub.chmod(0o755)
        self.git(partial, "remote", "set-url", "origin", "ssh://invalid.invalid/repo.git")
        self.git(partial, "config", "core.sshCommand", str(ssh_stub))

        reserved = False

        def reserve(_handle):
            nonlocal reserved
            reserved = True

        with self.assertRaisesRegex(GitError, "Partial or promisor"):
            create_isolated_worktree(partial, self.root / "wt", "task-rc14-01", reserve=reserve)
        self.assertFalse(marker.exists())
        self.assertFalse(reserved)

        # Normal full clone continues to create isolated worktrees cleanly.
        handle = create_isolated_worktree(self.repo, self.root / "wt-ok", "task-rc14-01-ok")
        self.assertTrue(handle.worktree_path.is_dir())

    def test_rc13_02_run_managed_task_retries_release_session_on_sqlite_busy(self):
        engine = self.engine(FakeAdapter("codex"))
        orig_release = engine.store.release_session
        calls = {"n": 0}

        def flaky_release(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return orig_release(*args, **kwargs)

        with patch.object(engine.store, "release_session", side_effect=flaky_release):
            out = engine.run_managed_task(
                project_path=self.repo,
                prompt="succeed then busy release",
                mode=Mode.SOLO,
                permission_scope=PermissionScope.READ_ONLY,
            )
        self.assertEqual(out.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(engine.store.get_session(out.task.session_id).status, "completed")
        self.assertGreaterEqual(calls["n"], 2)

    def _write_group_probe(self, pid_file: Path, startup_delay: float = 0.0) -> Path:
        """Probe script that publishes its process group atomically before spawning a grandchild.

        The pgid file is written (temp file + fsync + os.replace) before the grandchild
        is spawned and before the probe sleeps, so a timeout kill can never leave the
        test without a readable pgid once the probe has started running.
        """
        probe_py = self.root / f"probe_{pid_file.stem}.py"
        probe_py.write_text(
            "import os, subprocess, sys, time\n"
            f"time.sleep({startup_delay!r})\n"
            f"target = {str(pid_file)!r}\n"
            "tmp = target + '.tmp'\n"
            "with open(tmp, 'w') as handle:\n"
            "    handle.write(str(os.getpgrp()))\n"
            "    handle.flush()\n"
            "    os.fsync(handle.fileno())\n"
            "os.replace(tmp, target)\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)'], "
            "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "time.sleep(5)\n",
            encoding="utf-8",
        )
        return probe_py

    def _assert_probe_group_killed(self, pid_file: Path, startup_delay: float, timeout: float) -> None:
        probe_py = self._write_group_probe(pid_file, startup_delay)
        started = time.monotonic()
        rc, _, _ = run_probe_cmd([sys.executable, str(probe_py)], timeout=timeout)
        elapsed = time.monotonic() - started
        self.assertEqual(rc, -1)
        # Real timeout termination: well before the 5 s sleeps would have ended.
        self.assertLess(elapsed, 4.0)
        group_id = int(pid_file.read_text(encoding="utf-8"))
        self.assertFalse(get_platform().is_process_group_alive(group_id))

    def test_rc13_03_run_probe_cmd_isolates_pgid_and_bounds_output(self):
        self._assert_probe_group_killed(self.root / "gc.pid", startup_delay=0.0, timeout=0.8)

        rc_big, _, err_big = run_probe_cmd(
            [sys.executable, "-c", "print('A' * 1024)"],
            timeout=5,
            max_output_bytes=128,
        )
        self.assertEqual(rc_big, -1)
        self.assertIn("maximum byte limit", err_big)

    def test_rc13_03_run_probe_cmd_survives_350ms_startup_delay_before_pgid_publish(self):
        # The probe publishes its pgid only after a 350 ms startup delay. The timeout
        # (1.5 s) leaves a deterministic margin over that delay, so the pgid file always
        # exists when the timeout kill fires, and the kill must still be a real one.
        self._assert_probe_group_killed(self.root / "delayed.pid", startup_delay=0.35, timeout=1.5)

    def test_rc13_04_readonly_mcp_quota_performs_zero_sqlite_writes(self):
        paths = resolve_paths(self.root / "ro-state")
        engine_rw = OksokoEngine(paths=paths, registry=AdapterRegistry([FakeAdapter("codex")]))
        engine_rw.init_project(self.repo, allowed_providers=["codex"])

        ro_store = StateStore(paths.db_file, read_only=True)
        with self.assertRaises(sqlite3.OperationalError):
            with ro_store.transaction() as tx:
                tx.execute("DELETE FROM quota_snapshots")

        engine_ro = OksokoEngine(
            paths=paths,
            registry=AdapterRegistry([FakeAdapter("codex")]),
            read_only=True,
        )
        srv = OksokoMCPServer(engine_ro, bound_project_path=self.repo, read_only=True)
        srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        with closing(sqlite3.connect(paths.db_file)) as conn:
            before = conn.execute("SELECT COUNT(*) FROM quota_snapshots").fetchone()[0]
            resp = srv.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "oksoko_quota", "arguments": {}}})
            after = conn.execute("SELECT COUNT(*) FROM quota_snapshots").fetchone()[0]
        self.assertFalse(resp["result"]["isError"])
        self.assertEqual(before, 0)
        self.assertEqual(after, 0)

    def test_rc13_05_and_10_secret_redaction_and_nested_json_headers(self):
        self.assertNotIn("ASIAIOSFODNN7EXAMPLE", redact_secrets("key=ASIAIOSFODNN7EXAMPLE"))
        self.assertNotIn("supersecretphrase", redact_secrets("passphrase=supersecretphrase"))
        self.assertNotIn("sess123456", redact_secrets("session_cookie=sess123456"))
        self.assertEqual(redact_data({"session_cookie": "abc"})["session_cookie"], "[REDACTED]")
        self.assertNotIn("dTpwdw==", redact_secrets("Basic dTpwdw=="))
        self.assertEqual(redact_secrets("Basic validation and Basic configuration"), "Basic validation and Basic configuration")
        url_out = redact_secrets("https://alice:p@ssword@example.com/repo.git")
        self.assertNotIn("ssword", url_out)
        self.assertIn("example.com/repo.git", url_out)

        nested = json.loads(redact_secrets('{"Authorization": {"scheme": "x"}, "ok": "yes"}'))
        self.assertEqual(nested, {"Authorization": "[REDACTED]", "ok": "yes"})
        null_hdr = json.loads(redact_secrets('{"authorization": null, "status": "ok"}'))
        self.assertEqual(null_hdr["status"], "ok")

    def test_rc13_06_quota_reset_at_bounds_and_past_window_shadowing(self):
        now = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
        far = QuotaSnapshot(
            provider="codex",
            availability=Availability.EXHAUSTED,
            confidence="high",
            source="test",
            windows=(QuotaWindow(name="w", remaining_pct=0.0, reset_at="9999-12-31T23:59:59Z"),),
        )
        self.assertEqual(QuotaRouter.next_retry_at_iso({"codex": far}, ["codex"], now=now), "2026-11-30T12:00:00Z")

        past_iso = (now - timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        fut_iso = (now + timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
        mixed = QuotaSnapshot(
            provider="codex",
            availability=Availability.EXHAUSTED,
            confidence="high",
            source="test",
            windows=(
                QuotaWindow(name="old", remaining_pct=0.0, reset_at=past_iso),
                QuotaWindow(name="new", remaining_pct=0.0, reset_at=fut_iso),
            ),
        )
        self.assertEqual(QuotaRouter.next_retry_at_iso({"codex": mixed}, ["codex"], now=now), fut_iso)

    def test_rc13_07_team_rebind_updates_director_provider_before_worker_loop(self):
        paths = resolve_paths(self.root / "rebind-state")
        eng1 = OksokoEngine(paths=paths, registry=AdapterRegistry([
            FakeAdapter("claude"),
            FakeAdapter("codex", script=[FakeScriptStep(returncode=1, stdout="", stderr="rate limit exceeded 429")]),
        ]))
        eng1.init_project(self.repo, allowed_providers=["claude", "codex"], auto_failover=False)
        sub = [SubtaskSpec(description="sub1", provider="codex", permission_scope=PermissionScope.READ_ONLY, mandatory=True, timeout_seconds=30, idempotency_key="s1")]
        out1 = eng1.run_managed_task(project_path=self.repo, prompt="team root", mode=Mode.TEAM, permission_scope=PermissionScope.READ_ONLY, subtasks=sub, timeout_seconds=60, idempotency_key="tr-1")
        self.assertEqual(out1.task.status, TaskStatus.PAUSED_QUOTA)

        with closing(sqlite3.connect(paths.db_file)) as conn:
            conn.execute("DELETE FROM quota_snapshots WHERE provider = 'codex'")
            conn.commit()

        eng2 = OksokoEngine(paths=paths, registry=AdapterRegistry([
            FakeAdapter("claude", installed=False),
            FakeAdapter("codex", script=[FakeScriptStep(returncode=1, stdout="", stderr="worker fail")]),
        ]))
        out2 = eng2.run_managed_task(project_path=self.repo, prompt="team root", mode=Mode.TEAM, permission_scope=PermissionScope.READ_ONLY, subtasks=sub, timeout_seconds=60, idempotency_key="tr-1")
        after = eng2.store.get_task(out1.task.task_id)
        self.assertEqual(out2.session.provider, "codex")
        self.assertIsNotNone(after)
        self.assertEqual(after.director_provider, "codex")

    def test_rc13_08_mcp_wrapper_interpreter_symlink_is_pinned(self):
        state_dir = self.root / "wrap-state"
        paths = resolve_paths(state_dir)
        paths.ensure_all()
        home = self.root / "wrap-home"
        home.mkdir()

        py_link = self.root / "venv_py"
        os.symlink(sys.executable, py_link)
        wrapper = self.root / "oksoko"
        launcher = (
            "import sys; "
            "sys.version_info >= (3, 11) or sys.exit('Pinned Python is unsupported. Run install.sh again.'); "
            "sys.path.insert(0, sys.argv.pop(1)); sys.argv[0] = sys.argv.pop(1); "
            "from oksoko.cli import main; raise SystemExit(main())"
        )
        src_root = Path(__file__).resolve().parents[1] / "src"
        wrapper.write_text(
            "\n".join([
                "#!/bin/sh",
                "# OKSOKO-MANAGED-WRAPPER",
                f"if [ ! -x {shlex.quote(str(py_link))} ]; then",
                "  printf '%s\\n' 'Pinned Python is unavailable. Run install.sh again.' >&2",
                "  exit 127",
                "fi",
                f'exec {shlex.quote(str(py_link))} -I -B -c {shlex.quote(launcher)} {shlex.quote(str(src_root))} "$0" "$@"',
            ]) + "\n",
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        with patch.dict(os.environ, {"OKSOKO_HOME": str(state_dir)}, clear=False):
            rendered = render_integration_dry_run(oksoko_bin=str(wrapper), project_path=str(self.repo))
        # Managed Claude loads no MCP servers (--strict-mcp-config); Codex still runs the verified
        # Oksoko entry from its user config, so the wrapper's interpreter is pinned there.
        (home / ".codex").mkdir()
        (home / ".codex" / "config.toml").write_text(rendered["codex_cli (~/.codex/config.toml)"], encoding="utf-8")

        fake_claude = self.root / "bin" / "codex"
        fake_claude.parent.mkdir()
        fake_claude.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        fake_claude.chmod(0o755)

        ctx = NativeContext.capture(
            "codex", self.repo, str(fake_claude),
            {"PATH": str(fake_claude.parent), "HOME": str(home), "OKSOKO_HOME": str(state_dir)},
            project_root=self.repo,
            expected_state_roots=(paths.config_dir, paths.data_dir, paths.state_dir),
        )
        tmp_l = self.root / "venv_py_new"
        os.symlink("/bin/sh", tmp_l)
        os.replace(tmp_l, py_link)
        with self.assertRaises(ProviderContextError):
            ctx.verify()

    def test_rc13_09_mcp_protocol_edges(self):
        engine = self.engine(FakeAdapter("codex"))
        srv = OksokoMCPServer(engine, bound_project_path=self.repo, read_only=True)

        out1 = io.BytesIO()
        srv.serve_stdio(io.BytesIO(b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":NaN}}\n'), out1)
        nan_resp = json.loads(out1.getvalue().decode("utf-8").strip())
        self.assertEqual(nan_resp["error"]["code"], -32700)

        srv.handle_message({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}})
        with patch.object(engine, "is_managed_worker_context", side_effect=sqlite3.OperationalError("locked")):
            r_list = srv.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        self.assertEqual(r_list["error"]["code"], -32603)

        r_nul = srv.handle_message({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "oksoko_status", "arguments": {"project_path": "/tmp/a\x00b"}}})
        self.assertEqual(r_nul["error"]["code"], -32602)

        r_empty = srv.handle_message({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "oksoko_status", "arguments": {"project_path": "  "}}})
        self.assertEqual(r_empty["error"]["code"], -32602)

    def test_rc13_10_cli_help_docs_and_version_sync(self):
        help_text = build_parser().format_help()
        self.assertIn("agents", help_text)
        cli_src = (Path(__file__).resolve().parents[1] / "src" / "oksoko" / "cli.py").read_text(encoding="utf-8")
        self.assertIn("billing-ack", cli_src)
        pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(pyproject["project"]["version"], __version__)
        version_out = io.StringIO()
        with self.assertRaises(SystemExit) as exc, redirect_stdout(version_out):
            build_parser().parse_args(["--version"])
        self.assertEqual(exc.exception.code, 0)
        self.assertEqual(version_out.getvalue().strip(), f"oksoko {__version__}")

    def test_codex_user_mcp_servers_isolated_at_exec_while_preserving_guards(self):
        # (a) User-level MCP servers are disabled for `codex exec` at launch time.
        argv = CodexAdapter().build_command(RunRequest("hi", self.repo))
        self.assertEqual(argv[1:5], ["exec", "-c", "mcp_servers={}", "--json"])

        home = self.root / "codex-mcp-home"
        (home / ".codex").mkdir(parents=True)
        bin_dir = self.root / "codex-mcp-bin"
        bin_dir.mkdir()
        fake_codex = bin_dir / "codex"
        fake_codex.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_codex.chmod(0o755)
        config = home / ".codex" / "config.toml"

        with patch.dict(os.environ, {"HOME": str(home), "PATH": f"{bin_dir}:/usr/bin:/bin"}, clear=True):
            # (b) Third-party user MCP servers are tolerated; they are isolated at exec time instead.
            config.write_text('[mcp_servers.firebase]\ncommand = "/bin/echo"\nargs = ["hi"]\n', encoding="utf-8")
            self.assertIsNotNone(CodexAdapter().native_context(self.repo, project_root=self.repo))

            # (c) A writable Oksoko MCP entry must still be rejected.
            config.write_text(
                '[mcp_servers.oksoko]\ncommand = "/bin/echo"\nargs = ["mcp-serve", "--allow-write"]\n',
                encoding="utf-8",
            )
            with self.assertRaises(ProviderContextError):
                CodexAdapter().native_context(self.repo, project_root=self.repo)

            # (c) Paid API-key auth must still be rejected.
            config.write_text('preferred_auth_method = "apikey"\n', encoding="utf-8")
            with self.assertRaises(ProviderContextError):
                CodexAdapter().native_context(self.repo, project_root=self.repo)
