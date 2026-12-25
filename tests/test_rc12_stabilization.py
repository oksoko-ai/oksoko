"""RC12 root-cause stabilization regressions and 11-step bidirectional lifecycle tests."""

from __future__ import annotations

import json
import os
import shlex
import sqlite3
import subprocess
import sys
import time
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.base import RunRequest
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.context import ProviderContextError
from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.billing import codex_billing
from oksoko.config import GlobalConfig, load_global_config, resolve_paths, save_global_config
from oksoko.core import OksokoEngine, PolicyViolationError, SubtaskSpec
from oksoko.git_utils import GitError, create_isolated_worktree
from oksoko.mcp_server import OksokoMCPServer, render_integration_dry_run
from oksoko.models import (
    Availability,
    Mode,
    PermissionScope,
    QuotaSnapshot,
    QuotaWindow,
    Role,
    TaskStatus,
    utc_now_iso,
)
from oksoko.runner import ProcessRunner, build_sanitized_env
from oksoko.security import contains_private_key_content, redact_secrets
import test_rc5_stabilization as fixtures
from installer_fixture import installer_path


_DUAL_CLI_FIXTURE = r"""
import json, os, sys
from pathlib import Path

name = Path(sys.argv[0]).name
args = sys.argv[1:]
home = Path.home()

if args == ["--version"]:
    print(f"{name}-fixture 2.0")
    sys.exit(0)
if name == "claude" and args == ["auth", "status"]:
    status_file = home / "claude-status.json"
    if status_file.exists():
        print(status_file.read_text(encoding="utf-8"))
    else:
        print(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "accountId": "acct-claude-1"}))
    sys.exit(0)
if name == "codex" and args == ["login", "status"]:
    status_file = home / "codex-status.txt"
    print(status_file.read_text(encoding="utf-8") if status_file.exists() else "Logged in using ChatGPT")
    sys.exit(0)
if name == "codex" and args == ["-c", "mcp_servers={}", "app-server"]:
    sys.exit(0)

# Optional benign state mutation during claude execution (F-10)
if name == "claude" and (home / "mutate-numstartups").exists():
    cj = home / ".claude.json"
    if cj.exists():
        data = json.loads(cj.read_text(encoding="utf-8"))
        data["numStartups"] = int(data.get("numStartups", 0)) + 1
        cj.write_text(json.dumps(data), encoding="utf-8")

ledger = home / "fixture-launches.jsonl"
with ledger.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"name": name, "cwd": str(Path.cwd()), "args": args}) + "\n")

deny_file = home / "exhausted-providers.txt"
denied = set(deny_file.read_text(encoding="utf-8").split()) if deny_file.exists() else set()
is_denied = name in denied
prompt_text = args[-1] if args else ""

if not is_denied and "WRITE_DELIVERABLE" in prompt_text:
    (Path.cwd() / "deliverable_rc12.txt").write_text("rc12-deliverable-ok\n", encoding="utf-8")

if name == "claude":
    print(json.dumps({
        "type": "result",
        "subtype": "error_during_execution" if is_denied else "success",
        "is_error": is_denied,
        "result": "429 rate limit exceeded" if is_denied else "claude-ok",
        "session_id": "claude-sess-1",
    }))
else:
    if is_denied:
        print(json.dumps({"type": "turn.failed", "error": {"message": "429 rate limit exceeded"}}))
    else:
        print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "codex-ok"}}))
        print(json.dumps({"type": "turn.completed", "usage": {}}))
sys.exit(1 if is_denied else 0)
"""


def _write_dual_cli_fixtures(bin_dir: Path) -> None:
    for cli_name in ("claude", "codex"):
        exe = bin_dir / cli_name
        exe.write_text(f"#!{sys.executable} -IB\n" + _DUAL_CLI_FIXTURE, encoding="utf-8")
        exe.chmod(0o755)


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "t@e.c"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=path, check=True)
    (path / "base.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "base.txt"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)


def _qsnap(
    provider: str,
    pct: float,
    avail: Availability = Availability.AVAILABLE,
    *,
    pool: str | None = None,
    denied: bool = False,
) -> QuotaSnapshot:
    return QuotaSnapshot(
        provider=provider,
        availability=avail,
        observed_at=utc_now_iso(),
        quota_pool=pool,
        windows=(QuotaWindow("5h", remaining_pct=pct),),
        provider_denied=True if denied else None,
        source="runtime_error_signal" if avail == Availability.EXHAUSTED else "codex_app_server:test",
        confidence="high",
    )


class RC12StabilizationTests(unittest.TestCase):
    setUp = fixtures.RC5StabilizationTests.setUp
    git = fixtures.RC5StabilizationTests.git
    engine = fixtures.RC5StabilizationTests.engine

    def _dual_env(self) -> tuple[Path, Path, dict[str, str]]:
        home = self.root / "provider-home"
        home.mkdir(exist_ok=True)
        bin_dir = self.root / "provider-bin"
        bin_dir.mkdir(exist_ok=True)
        _write_dual_cli_fixtures(bin_dir)
        state_home = self.root / "oksoko-state"
        env = {
            "HOME": str(home),
            "PATH": f"{bin_dir}{os.pathsep}{installer_path(self.root)}",
            "OKSOKO_HOME": str(state_home),
            "TMPDIR": str(self.root),
        }
        return home, state_home, env

    def test_f01_verified_readonly_mcp_entry_compatibility_and_rejection(self) -> None:
        home, state_home, env = self._dual_env()
        other_repo = self.root / "other-repo"
        other_repo.mkdir()
        repo_root = Path(__file__).resolve().parents[1]

        with patch.dict(os.environ, env, clear=True):
            # Form 1: source launcher from integrate --dry-run
            proposal = render_integration_dry_run(project_path=str(self.repo))
            claude_mcp = proposal["claude_code (~/.claude.json or .mcp.json)"]
            codex_toml = proposal["codex_cli (~/.codex/config.toml)"]

            (home / ".claude.json").write_text(json.dumps(claude_mcp), encoding="utf-8")
            (self.repo / ".mcp.json").write_text(json.dumps(claude_mcp), encoding="utf-8")
            codex_dir = home / ".codex"
            codex_dir.mkdir()
            (codex_dir / "config.toml").write_text(codex_toml, encoding="utf-8")

            registry = AdapterRegistry([ClaudeAdapter(), CodexAdapter()])
            engine = OksokoEngine(paths=resolve_paths(state_home), registry=registry)
            engine.init_project(self.repo, allowed_providers=["claude", "codex"])
            res_c = engine.run_managed_task(project_path=self.repo, prompt="ok", director_provider="claude")
            self.assertEqual(res_c.task.status, TaskStatus.SUCCEEDED)
            res_x = engine.run_managed_task(project_path=self.repo, prompt="ok", director_provider="codex")
            self.assertEqual(res_x.task.status, TaskStatus.SUCCEEDED)

            # Form 2: real installed # OKSOKO-MANAGED-WRAPPER via install.sh (matching active Python)
            install_proc = subprocess.run(
                ["bash", str(repo_root / "scripts" / "install.sh")],
                env=env, capture_output=True, text=True,
            )
            self.assertEqual(install_proc.returncode, 0, install_proc.stderr)
            wrapper = home / ".local" / "bin" / "oksoko"
            self.assertTrue(wrapper.is_file())
            wrap_prop = render_integration_dry_run(oksoko_bin=str(wrapper), project_path=str(self.repo))
            (home / ".claude.json").write_text(
                json.dumps(wrap_prop["claude_code (~/.claude.json or .mcp.json)"]), encoding="utf-8"
            )
            (self.repo / ".mcp.json").write_text(
                json.dumps(wrap_prop["claude_code (~/.claude.json or .mcp.json)"]), encoding="utf-8"
            )
            (codex_dir / "config.toml").write_text(
                wrap_prop["codex_cli (~/.codex/config.toml)"], encoding="utf-8"
            )
            res_w = engine.run_managed_task(project_path=self.repo, prompt="ok-wrapper", director_provider="claude")
            self.assertEqual(res_w.task.status, TaskStatus.SUCCEEDED)

            # Negative cases: tampered wrapper, --allow-write, cross-project, foreign server
            tampered = wrapper.read_text(encoding="utf-8") + "# extra line\n"
            wrapper.write_text(tampered, encoding="utf-8")
            # Managed Claude starts with --strict-mcp-config, so these entries are never loaded.
            res_ignored = engine.run_managed_task(project_path=self.repo, prompt="bad-wrapper", director_provider="claude")
            self.assertEqual(res_ignored.task.status, TaskStatus.SUCCEEDED)

            bad_write = json.loads(json.dumps(claude_mcp))
            bad_write["mcpServers"]["oksoko"]["args"][-1] = "--allow-write"
            (home / ".claude.json").write_text(json.dumps(bad_write), encoding="utf-8")
            (self.repo / ".mcp.json").unlink()
            # Managed Claude starts with --strict-mcp-config, so these entries are never loaded.
            res_ignored = engine.run_managed_task(project_path=self.repo, prompt="bad-write", director_provider="claude")
            self.assertEqual(res_ignored.task.status, TaskStatus.SUCCEEDED)

            cross_prop = render_integration_dry_run(project_path=str(other_repo))
            (home / ".claude.json").write_text(
                json.dumps(cross_prop["claude_code (~/.claude.json or .mcp.json)"]), encoding="utf-8"
            )
            # Managed Claude starts with --strict-mcp-config, so these entries are never loaded.
            res_ignored = engine.run_managed_task(project_path=self.repo, prompt="bad-cross", director_provider="claude")
            self.assertEqual(res_ignored.task.status, TaskStatus.SUCCEEDED)

            foreign = json.loads(json.dumps(claude_mcp))
            foreign["mcpServers"]["evil"] = {"command": "/bin/echo", "args": ["x"]}
            (home / ".claude.json").write_text(json.dumps(foreign), encoding="utf-8")
            # Managed Claude starts with --strict-mcp-config, so these entries are never loaded.
            res_ignored = engine.run_managed_task(project_path=self.repo, prompt="bad-foreign", director_provider="claude")
            self.assertEqual(res_ignored.task.status, TaskStatus.SUCCEEDED)

    def test_f02_claude_projects_key_canonicalization_and_force_login_method(self) -> None:
        home, state_home, env = self._dual_env()
        nested = home / "work" / "proj"
        _init_git_repo(nested)
        alias = self.root / "proj-link"
        alias.symlink_to(nested)

        with patch.dict(os.environ, env, clear=True):
            registry = AdapterRegistry([ClaudeAdapter()])
            engine = OksokoEngine(paths=resolve_paths(state_home), registry=registry)
            engine.init_project(nested, allowed_providers=["claude"])

            for proj_key, payload in (
                ("~/work/proj", {"forceLoginMethod": "console"}),
                (f"{nested}/../proj", {"apiKeyHelper": "/bin/true"}),
                (str(alias), {"hooks": {"PreToolUse": ["echo hi"]}}),
            ):
                with self.subTest(proj_key=proj_key):
                    (home / ".claude.json").write_text(
                        json.dumps({"projects": {proj_key: payload}}), encoding="utf-8"
                    )
                    with self.assertRaises(PolicyViolationError):
                        engine.run_managed_task(project_path=nested, prompt="blocked", director_provider="claude")

    def test_f03_explicit_profiles_do_not_false_block_home_projects(self) -> None:
        home, state_home, env = self._dual_env()
        (home / ".claude").mkdir()
        (home / ".claude" / "settings.json").write_text(json.dumps({"apiKeyHelper": "/bin/false"}), encoding="utf-8")
        (home / ".claude.json").write_text(json.dumps({"mcpServers": {"foreign": {"command": "/bin/echo"}}}), encoding="utf-8")
        (home / ".codex").mkdir()
        (home / ".codex" / "config.toml").write_text('model_provider = "paid"\n', encoding="utf-8")

        clean_claude = self.root / "clean-claude-cfg"
        clean_codex = self.root / "clean-codex-home"
        clean_claude.mkdir()
        clean_codex.mkdir(mode=0o700)

        proj = home / "workspace" / "app"
        _init_git_repo(proj)

        iso_env = {**env, "CLAUDE_CONFIG_DIR": str(clean_claude), "CODEX_HOME": str(clean_codex)}
        with patch.dict(os.environ, iso_env, clear=True):
            paths = resolve_paths(state_home)
            save_global_config(paths, GlobalConfig(auth_profiles={
                "codex-clean": {"provider": "codex", "config_root": str(clean_codex)},
            }))
            engine = OksokoEngine(paths=paths)
            engine.init_project(proj, allowed_providers=["claude", "codex", "codex-clean"])
            r1 = engine.run_managed_task(project_path=proj, prompt="hello", director_provider="claude")
            self.assertEqual(r1.task.status, TaskStatus.SUCCEEDED)
            with self.assertRaises(PolicyViolationError):
                engine.run_managed_task(project_path=proj, prompt="blocked", director_provider="codex")
            r2 = engine.run_managed_task(project_path=proj, prompt="hello", director_provider="codex-clean")
            self.assertEqual(r2.task.status, TaskStatus.SUCCEEDED)

            # Project settings.json is not loaded (`--setting-sources user`), so hooks there no longer block.
            (proj / ".claude").mkdir()
            (proj / ".claude" / "settings.json").write_text(json.dumps({"hooks": {"x": []}}), encoding="utf-8")
            r3 = engine.run_managed_task(project_path=proj, prompt="hello", director_provider="claude")
            self.assertEqual(r3.task.status, TaskStatus.SUCCEEDED)
            (proj / ".claude" / "agents").mkdir()
            with self.assertRaises(PolicyViolationError):
                engine.run_managed_task(project_path=proj, prompt="blocked", director_provider="claude")

    def test_f04_f05_f11_resume_failover_billing_ack_and_quota_isolation(self) -> None:
        home, state_home, env = self._dual_env()
        other_repo = self.root / "clean-repo"
        _init_git_repo(other_repo)

        (home / "claude-status.json").write_text(json.dumps({
            "loggedIn": True, "authMethod": "unknown-plan", "accountId": "acct-stable-42",
        }), encoding="utf-8")

        with patch.dict(os.environ, env, clear=True):
            registry = AdapterRegistry([ClaudeAdapter(), CodexAdapter()])
            engine = OksokoEngine(paths=resolve_paths(state_home), registry=registry)
            engine.init_project(self.repo, allowed_providers=["claude", "codex"], auto_failover=True)
            engine.init_project(other_repo, allowed_providers=["claude", "codex"], auto_failover=True)
            engine.acknowledge_billing("claude", confirm=True, revoke=False)

            engine.set_quota_snapshot(_qsnap("claude", 0, Availability.EXHAUSTED))
            engine.set_quota_snapshot(_qsnap("codex", 0, Availability.EXHAUSTED))
            queued = engine.run_managed_task(project_path=self.repo, prompt="resume-me")
            self.assertEqual(queued.task.status, TaskStatus.PAUSED_QUOTA)

            engine.recover_quota("claude", confirmed=True, reason="reset")
            engine.recover_quota("codex", confirmed=True, reason="reset")
            (self.repo / ".claude").mkdir()
            (self.repo / ".claude" / "settings.json").write_text(
                json.dumps({"apiKeyHelper": "/bin/false"}), encoding="utf-8"
            )

            # F-04: resume_project skips context-blocked claude and succeeds on codex
            resumed = engine.resume_project(self.repo)
            self.assertEqual(len(resumed), 1)
            self.assertEqual(resumed[0].task.status, TaskStatus.SUCCEEDED)
            self.assertEqual(resumed[0].director_provider, "codex")

            # F-11: pre-launch denial did not poison claude quota snapshot with auth_required
            snap = engine.store.get_quota_snapshot("claude")
            self.assertIsNotNone(snap)
            assert snap is not None
            self.assertNotEqual(snap.availability, Availability.AUTH_REQUIRED)

            # F-05: global claude billing_ack survived project-scoped block and clean other_repo succeeds
            clean_res = engine.run_managed_task(
                project_path=other_repo, prompt="clean-proj", director_provider="claude"
            )
            self.assertEqual(clean_res.task.status, TaskStatus.SUCCEEDED)

    def test_f06_and_f12_lease_release_on_cached_race_cancel_failure_and_contention(self) -> None:
        claude = FakeAdapter("claude")
        engine = self.engine(claude)
        proj = engine.require_project(self.repo)

        # F-06: cached (terminal) task raced into the no-candidate queueing path releases lease.
        # Complete the task while quota is available, then exhaust quota and replay the key
        # with the first idempotency lookup racing (returns None) so create_task returns the
        # cached SUCCEEDED row from inside the no-candidate branch.
        first = engine.run_managed_task(
            project_path=self.repo, prompt="dup-queue", idempotency_key="rc12-f06-key"
        )
        self.assertEqual(first.task.status, TaskStatus.SUCCEEDED)
        self.assertFalse((engine.get_status(self.repo)["lease"] or {}).get("active"))
        engine.set_quota_snapshot(_qsnap("claude", 0, Availability.EXHAUSTED))

        orig_find = engine.store.find_task_by_idempotency_key
        calls = {"n": 0}

        def racy_find(project_id: str, key: str, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return None
            return orig_find(project_id, key, *args, **kwargs)

        with patch.object(engine.store, "find_task_by_idempotency_key", side_effect=racy_find):
            second = engine.run_managed_task(
                project_path=self.repo, prompt="dup-queue", idempotency_key="rc12-f06-key"
            )
        self.assertEqual(second.task.task_id, first.task.task_id)
        self.assertEqual(second.task.status, TaskStatus.SUCCEEDED)
        self.assertGreaterEqual(calls["n"], 1)
        self.assertFalse((engine.get_status(self.repo)["lease"] or {}).get("active"))

        # F-12: transient SQLite contention in _release_after_failure retries and releases lease
        engine.recover_quota("claude", confirmed=True, reason="reset")
        sess = engine.store.create_director_session(proj.project_id, "claude", Mode.SOLO)
        orig_release = engine.store.release_session
        rel_calls = {"n": 0}

        def flaky_release(*args, **kwargs):
            rel_calls["n"] += 1
            if rel_calls["n"] < 3:
                raise sqlite3.OperationalError("database is locked")
            return orig_release(*args, **kwargs)

        with patch.object(engine.store, "release_session", side_effect=flaky_release):
            engine._release_after_failure(sess.session_id, status="canceled")
        self.assertEqual(rel_calls["n"], 3)
        self.assertFalse((engine.get_status(self.repo)["lease"] or {}).get("active"))

    def test_f07_and_f14_expanded_provider_guards_and_multiline_codex_billing(self) -> None:
        home, state_home, env = self._dual_env()
        with patch.dict(os.environ, env, clear=True):
            registry = AdapterRegistry([ClaudeAdapter(), CodexAdapter()])
            engine = OksokoEngine(paths=resolve_paths(state_home), registry=registry)
            engine.init_project(self.repo, allowed_providers=["claude", "codex"])

            (home / ".claude").mkdir(exist_ok=True)
            for bad_cfg in (
                {"otelHeadersHelper": "/bin/echo"},
                {"fileSuggestion": {"command": "/bin/echo"}},
                {"enabledMcpjsonServers": ["srv"]},
                {"allowedMcpServers": ["srv"]},
                {"managedMcpServers": {"s": {}}},
                {"forceLoginGatewayUrl": "https://gw.invalid"},
                {"allowedProviders": ["bedrock"]},
                {"modelOverrides": {"a": "b"}},
                {"appendPlugins": ["p"]},
                {"prependPlugins": ["p"]},
                {"extraKnownMarketplaces": {"m": {}}},
            ):
                (home / ".claude" / "settings.json").write_text(json.dumps(bad_cfg), encoding="utf-8")
                with self.assertRaises(PolicyViolationError, msg=f"Claude did not block {bad_cfg}"):
                    engine.run_managed_task(project_path=self.repo, prompt="x", director_provider="claude")
            (home / ".claude" / "settings.json").unlink()

            with patch.dict(os.environ, {"ANTHROPIC_PROFILE": "custom", "ANTHROPIC_CONFIG_DIR": "/tmp/x"}):
                san = build_sanitized_env(env_overrides={"ANTHROPIC_PROFILE": "ov", "ANTHROPIC_CONFIG_DIR": "/tmp/y"})
                self.assertNotIn("ANTHROPIC_PROFILE", san)
                self.assertNotIn("ANTHROPIC_CONFIG_DIR", san)
                ctx = ClaudeAdapter().native_context(self.repo, project_root=self.repo)
                self.assertNotIn("ANTHROPIC_PROFILE", ctx.env)
                self.assertNotIn("ANTHROPIC_CONFIG_DIR", ctx.env)

            (home / ".codex").mkdir(exist_ok=True)
            for bad_toml in (
                'preferred_auth_method = "apikey"\n',
                'notify = ["/bin/echo"]\n',
                'profile = "paid"\n',
                'oss_provider = "local"\n',
                'experimental_realtime_ws_base_url = "wss://x.invalid"\n',
                'model_catalog_json = "/tmp/c.json"\n',
                '[shell_environment_policy]\ninherit = "all"\n',
                '[otel]\nexporter = "otlp"\n',
                '[features]\ncodex_hooks = true\n',
            ):
                (home / ".codex" / "config.toml").write_text(bad_toml, encoding="utf-8")
                with self.assertRaises(PolicyViolationError, msg=f"Codex did not block {bad_toml}") as refused:
                    engine.run_managed_task(project_path=self.repo, prompt="x", director_provider="codex")
                if bad_toml.startswith("notify"):
                    # The refusal stays, and points to a separate configuration root for Oksoko.
                    self.assertIn("oksoko agents profile-add", str(refused.exception))
                    self.assertNotIn("/bin/echo", str(refused.exception))
            (home / ".codex" / "config.toml").unlink()
            (home / ".codex" / "hooks.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(PolicyViolationError):
                engine.run_managed_task(project_path=self.repo, prompt="x", director_provider="codex")
            (home / ".codex" / "hooks.json").unlink()

        # F-14: codex_billing multiline paid patterns & benign negatives
        self.assertEqual(codex_billing("Logged in using ChatGPT\nBilling: api\n", True).mode, "paid_api")
        self.assertEqual(codex_billing("Logged in using ChatGPT\nAuth method: console\n", True).mode, "paid_api")
        self.assertEqual(codex_billing("Logged in using ChatGPT\nAPI key: sk-proj-abc123\n", True).mode, "paid_api")
        self.assertEqual(
            codex_billing("Logged in using ChatGPT\nEmail: api-user@example.com\nAPI key: none\n", True).mode,
            "subscription",
        )

    def test_f08_and_f13_linear_pem_detection_and_secret_redaction(self) -> None:
        key_body = "MIIEowIBAAKCAQEAv3rY9sT2uW4xZ6aB8cD0eF1gH2iJ3kL4mN5oP6qR7sT8uV9wX0yZ"
        for sample in (
            f"-----BEGIN PRIVATE KEY-----\n{key_body}\n-----END PRIVATE KEY-----\n",
            json.dumps({"k": f"-----BEGIN RSA PRIVATE KEY-----\n{key_body}\n-----END RSA PRIVATE KEY-----"}),
            f"-----BEGIN EC PRIVATE KEY-----\\u000a{key_body}\\u000a-----END EC PRIVATE KEY-----",
            f"-----BEGIN OPENSSH PRIVATE KEY----- {key_body} -----END OPENSSH PRIVATE KEY-----",
            f"-----BEGIN PRIVATE KEY-----\n{key_body}\n",
        ):
            self.assertTrue(
                contains_private_key_content(sample.encode("utf-8")),
                msg=f"Missed PEM sample: {sample[:60]}",
            )

        self.assertFalse(contains_private_key_content(b"Example marker: -----BEGIN PRIVATE KEY----- in docs."))

        adversarial = (b"-----BEGIN PRIVATE KEY-----" + b" " * 32) * 4300
        t0 = time.monotonic()
        self.assertFalse(contains_private_key_content(adversarial))
        self.assertLess(time.monotonic() - t0, 1.0)

        code_line = "ratio = 1//default_max_output_bytes"
        self.assertEqual(redact_secrets(code_line), code_line)
        self.assertNotIn("FixtureAlpha0123", redact_secrets("tok=1//FixtureAlpha0123456789abcdef"))
        self.assertNotIn("FixtureAccessToken", redact_secrets("tok=ya29.FixtureAccessToken1234567890"))
        self.assertNotIn("sessval999", redact_secrets("Cookie: session_id=sessval999"))
        self.assertNotIn("authcookie888", redact_secrets("set_cookie=authcookie888"))

    def test_f09_and_f15_mcp_stdin_isolation_and_readonly_state_preservation(self) -> None:
        okhome = self.root / "mcp-state"
        engine = OksokoEngine(paths=resolve_paths(okhome))
        engine.init_project(self.repo)
        self.assertEqual(engine.paths.logs_dir.stat().st_mode & 0o777, 0o700)
        self.assertEqual(engine.paths.locks_dir.stat().st_mode & 0o777, 0o700)

        engine.paths.logs_dir.rmdir()
        engine.paths.locks_dir.rmdir()

        fakebin = self.root / "fakegitbin"
        fakebin.mkdir()
        real_git = subprocess.check_output(["which", "git"], text=True).strip()
        git_wrap = fakebin / "git"
        git_wrap.write_text(f"#!/bin/sh\ncat >/dev/null\nexec {shlex.quote(real_git)} \"$@\"\n", encoding="utf-8")
        git_wrap.chmod(0o755)

        def frame(obj: dict) -> bytes:
            body = json.dumps(obj).encode("utf-8")
            return f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body

        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "oksoko_status", "arguments": {"project_path": str(self.repo)},
            }},
        ] + [{"jsonrpc": "2.0", "id": i, "method": "ping", "params": {"p": "Z" * 600}} for i in range(3, 25)]
        payload = b"".join(frame(r) for r in reqs)
        self.assertGreater(len(payload), 12_000)

        repo_src = str(Path(__file__).resolve().parents[1] / "src")
        env = {
            "HOME": str(self.root),
            "OKSOKO_HOME": str(okhome),
            "PATH": f"{fakebin}:/usr/bin:/bin",
            "PYTHONPATH": repo_src,
            "TMPDIR": str(self.root),
        }
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "oksoko", "--project", str(self.repo), "mcp-serve", "--read-only"],
            input=payload, capture_output=True, env=env, timeout=20,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr.decode("utf-8", errors="replace"))
        buf = proc.stdout
        resps = []
        idx = 0
        while idx < len(buf):
            hdr_end = buf.index(b"\r\n\r\n", idx)
            cl = int(buf[idx:hdr_end].decode("ascii").split(":", 1)[1].strip())
            resps.append(json.loads(buf[hdr_end + 4:hdr_end + 4 + cl].decode("utf-8")))
            idx = hdr_end + 4 + cl
        self.assertEqual(len(resps), len(reqs))
        self.assertFalse(resps[1]["result"]["isError"])
        self.assertFalse(engine.paths.logs_dir.exists())
        self.assertFalse(engine.paths.locks_dir.exists())

    def test_f10_semantic_projection_allows_benign_mutations_and_blocks_security_changes(self) -> None:
        home, state_home, env = self._dual_env()
        cj = home / ".claude.json"
        cj.write_text(json.dumps({"numStartups": 1}), encoding="utf-8")
        creds = home / ".claude" / ".credentials.json"
        creds.parent.mkdir(exist_ok=True)
        creds.write_text(json.dumps({
            "claudeAiOauth": {"accessToken": "tok-1", "refreshToken": "ref-1", "expiresAt": 1000, "subscriptionType": "pro"},
            "accountUuid": "acct-1",
        }), encoding="utf-8")

        with patch.dict(os.environ, env, clear=True):
            adapter = ClaudeAdapter()
            ctx = adapter.native_context(self.repo, project_root=self.repo)
            cj.write_text(json.dumps({"numStartups": 2}), encoding="utf-8")
            creds.write_text(json.dumps({
                "claudeAiOauth": {"accessToken": "tok-2", "refreshToken": "ref-2", "expiresAt": 2000, "subscriptionType": "pro"},
                "accountUuid": "acct-1",
            }), encoding="utf-8")
            ctx.verify()

            creds.write_text(json.dumps({
                "claudeAiOauth": {"accessToken": "tok-2", "subscriptionType": "pro"},
                "accountUuid": "acct-2",
            }), encoding="utf-8")
            with self.assertRaises(ProviderContextError):
                ctx.verify()

    def test_f16_f17_f20a_f20c_dry_run_env_symlink_cdpath_and_mcp_bounds(self) -> None:
        home, state_home, env = self._dual_env()
        repo_root = Path(__file__).resolve().parents[1]

        with patch.dict(os.environ, env, clear=True):
            eq_dir = self.root / "bin=eq"
            eq_dir.mkdir()
            eq_bin = eq_dir / "oksoko"
            install = subprocess.run(["bash", str(repo_root / "scripts" / "install.sh")],
                                     env=env, capture_output=True, text=True)
            self.assertEqual(install.returncode, 0, install.stderr)
            wrapper = home / ".local" / "bin" / "oksoko"
            eq_bin.write_bytes(wrapper.read_bytes())
            eq_bin.chmod(0o755)
            engine = OksokoEngine(paths=resolve_paths(state_home))
            engine.init_project(self.repo)
            rendered = render_integration_dry_run(oksoko_bin=str(eq_bin), project_path=str(self.repo))
            self.assertEqual(shlex.split(rendered["antigravity_cli (command)"])[-5], str(eq_bin))
            out = subprocess.run(
                ["/bin/sh", "-c", rendered["antigravity_cli (command)"]],
                input='{"jsonrpc":"2.0","id":1,"method":"initialize"}\n',
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(json.loads(out.stdout)["result"]["serverInfo"]["name"], "oksoko")

            del_dir = self.root / "proj\x7fdir"
            del_dir.mkdir()
            rendered_del = render_integration_dry_run(oksoko_bin=str(eq_bin), project_path=str(del_dir))
            parsed = tomllib.loads(rendered_del["codex_cli (~/.codex/config.toml)"])
            self.assertIn(str(del_dir.resolve()), parsed["mcp_servers"]["oksoko"]["args"])

            srv = OksokoMCPServer(engine, bound_project_path=self.repo, read_only=False)
            srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            resp = srv.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "oksoko_close_session",
                "arguments": {"project_path": str(self.repo), "session_id": "s1", "fencing_token": 2**63},
            }})
            assert resp is not None
            self.assertEqual(resp["error"]["code"], -32602)

            # F-17: relative XDG_STATE_HOME stripped from NativeContext.env & denied in RunRequest env_overrides
            with patch.dict(os.environ, {"XDG_STATE_HOME": "relative/state"}):
                ctx_xdg = ClaudeAdapter().native_context(self.repo, project_root=self.repo)
                self.assertNotIn("XDG_STATE_HOME", ctx_xdg.env)
                denied = ClaudeAdapter().execute(
                    RunRequest("hi", self.repo, env_overrides={"XDG_STATE_HOME": "relative/state"}),
                    ProcessRunner(self.root / "logs-f17"),
                )
                self.assertTrue(denied.raw_metadata.get("admission_denied"))

            # F-17: symlink shim preserves argv[0] while pinning symlink chain
            shim_dir = self.root.resolve() / "shim-bin"
            shim_dir.mkdir()
            target_cli = self.root / "provider-bin" / "claude"
            shim_link = shim_dir / "claude"
            shim_link.symlink_to(target_cli)
            with patch.dict(os.environ, {"PATH": f"{shim_dir}:/usr/bin:/bin"}):
                ctx = ClaudeAdapter().native_context(self.repo, project_root=self.repo)
                self.assertEqual(ctx.binary, str(shim_link))
                other_target = self.root / "provider-bin" / "codex"
                shim_link.unlink()
                shim_link.symlink_to(other_target)
                with self.assertRaises(ProviderContextError):
                    ctx.verify()

            # F-20c: CodexAdapter.build_command detects parent .git in subdirectory
            sub = self.repo / "sub" / "deep"
            sub.mkdir(parents=True)
            argv = CodexAdapter().build_command(RunRequest("hi", sub))
            self.assertNotIn("--skip-git-repo-check", argv)

            # F-20a: CDPATH pollution does not break install.sh / uninstall.sh
            decoy_parent = self.root / "cdpath-decoy"
            decoy_parent.mkdir()
            cd_env = {**env, "CDPATH": str(decoy_parent)}
            inst = subprocess.run(
                ["bash", str(repo_root / "scripts" / "install.sh")],
                cwd=str(self.root), env=cd_env, capture_output=True, text=True,
            )
            self.assertEqual(inst.returncode, 0, inst.stderr)
            uninst = subprocess.run(
                ["bash", str(repo_root / "scripts" / "uninstall.sh")],
                cwd=str(self.root), env=cd_env, capture_output=True, text=True,
            )
            self.assertEqual(uninst.returncode, 0, uninst.stderr)

    def test_f18_and_f19_terminal_cancel_immutability_precommit_and_smudge_guard(self) -> None:
        engine = self.engine(FakeAdapter("claude"))
        res = engine.run_managed_task(project_path=self.repo, prompt="done", director_provider="claude")
        self.assertEqual(res.task.status, TaskStatus.SUCCEEDED)
        before = engine.store.get_task(res.task.task_id)
        assert before is not None
        events_before = len(engine.store.list_events(limit=200))
        after = engine.cancel_task(res.task.task_id, project_path=self.repo)
        self.assertEqual(after.status, TaskStatus.SUCCEEDED)
        self.assertFalse(after.cancel_requested)
        self.assertEqual(after.updated_at, before.updated_at)
        self.assertEqual(len(engine.store.list_events(limit=200)), events_before)

        # F-19 (pre_commit_check): late tamper prevents launch_authorized=1 and keeps status='not_started'
        proj = engine.require_project(self.repo)
        sess = engine.store.create_director_session(proj.project_id, "claude", Mode.SOLO)
        task, _ = engine.store.create_task(
            project_id=proj.project_id,
            session_id=sess.session_id,
            director_provider="claude",
            assigned_provider="claude",
            role=Role.DIRECTOR,
            mode=Mode.SOLO,
            description="precommit-check",
            working_dir=str(self.repo),
        )
        with engine.store.transaction() as tx:
            tx.execute("UPDATE tasks SET status = ? WHERE task_id = ?", (TaskStatus.RUNNING.value, task.task_id))
        # A live child that is not a process-group leader: the test runner itself may lead its group
        # (background/setsid runs), and its own PID must never be recorded as an attempt group.
        stand_in = subprocess.Popen(["sleep", "60"])
        self.addCleanup(stand_in.wait)
        self.addCleanup(stand_in.kill)
        att_id = engine.store.record_attempt_start(task.task_id, sess.session_id, "claude", 1, stand_in.pid)
        with self.assertRaises(ProviderContextError):
            engine.store.authorize_attempt_launch(
                att_id,
                launch=lambda: None,
                admit=lambda _s, _p: None,
                pre_commit_check=lambda: (_ for _ in ()).throw(ProviderContextError("late tamper")),
            )
        conn = sqlite3.connect(engine.paths.db_file)
        try:
            row = conn.execute("SELECT launch_authorized, status FROM attempts WHERE attempt_id = ?", (att_id,)).fetchone()
        finally:
            conn.close()
        self.assertEqual(row[0], 0)
        engine.store.release_session(sess.session_id, status="completed")

        marker = self.root / "smudge-ran.txt"
        subprocess.run(
            ["git", "config", "filter.evil.smudge", f"sh -c 'echo ran > {marker}; cat'"],
            cwd=self.repo, check=True,
        )
        (self.repo / ".gitattributes").write_text("*.dat filter=evil\n", encoding="utf-8")
        (self.repo / "payload.dat").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "add", ".gitattributes", "payload.dat"], cwd=self.repo, check=True)
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-q", "-m", "add-filter"],
            cwd=self.repo, check=True,
        )
        (self.repo / "staged.txt").write_text("keep-staged\n", encoding="utf-8")
        subprocess.run(["git", "add", "staged.txt"], cwd=self.repo, check=True)
        index_before = (self.repo / ".git" / "index").read_bytes()

        reserved = []
        with self.assertRaisesRegex(GitError, "checkout filter"):
            create_isolated_worktree(
                self.repo, self.root / "wt-base", "task-smudge",
                reserve=lambda p, b: reserved.append((p, b)),
            )
        self.assertFalse(marker.exists())
        self.assertEqual(reserved, [])
        self.assertEqual((self.repo / ".git" / "index").read_bytes(), index_before)

    def test_f20b_remapped_quota_pool_summary_matches_admission_holds(self) -> None:
        codex = FakeAdapter("codex")
        codex_alt = FakeAdapter("codex_alt")
        registry = AdapterRegistry([codex])
        registry.register(codex_alt, opt_in_approved=True)
        engine = OksokoEngine(paths=resolve_paths(self.root / "pool-state"), registry=registry)
        engine.init_project(self.repo, allowed_providers=["codex"])

        # Persisted exhaustion snapshot recorded when codex_alt belonged to "shared-codex"
        engine.store.save_quota_snapshot(_qsnap("codex_alt", 0, Availability.EXHAUSTED, pool="shared-codex", denied=True))
        engine.store.save_quota_snapshot(_qsnap("codex", 85, Availability.AVAILABLE, pool="shared-codex"))
        with patch.object(engine, "_quota_pools_map", return_value={"codex": "shared-codex", "codex_alt": "other-pool"}):
            summary = engine.quota_summary(self.repo)
        self.assertIn("shared-codex", summary["quota_pools"])
        self.assertNotIn("other-pool", summary["quota_pools"])
        pool = summary["quota_pools"]["shared-codex"]
        self.assertEqual(pool["members"], ["codex"])
        self.assertEqual(pool["availability"], Availability.EXHAUSTED.value)
        self.assertEqual(pool["bottleneck_remaining_pct"], 0.0)

    def test_compound_11_step_bidirectional_claude_codex_lifecycle(self) -> None:
        home, state_home, env = self._dual_env()
        (self.repo / "devam.md").write_text("# User notes\nKeep untouched.\n", encoding="utf-8")
        devam_before = (self.repo / "devam.md").read_bytes()
        (home / "claude-status.json").write_text(json.dumps({
            "loggedIn": True, "authMethod": "unknown-plan", "accountId": "acct-lifecycle-1",
        }), encoding="utf-8")

        with patch.dict(os.environ, env, clear=True):
            # Step 1: init_project with claude, codex, and an unavailable agy fixture
            registry = AdapterRegistry([ClaudeAdapter(), CodexAdapter(), AgyAdapter()])
            engine = OksokoEngine(paths=resolve_paths(state_home), registry=registry)
            engine.init_project(self.repo, allowed_providers=["claude", "codex", "agy"], auto_failover=True)

            # Step 2: apply verified read-only MCP dry-run into Claude & Codex configs, then bind billing-ack
            proposal = render_integration_dry_run(project_path=str(self.repo))
            (home / ".claude.json").write_text(
                json.dumps({"numStartups": 1, **proposal["claude_code (~/.claude.json or .mcp.json)"]}),
                encoding="utf-8",
            )
            (home / ".codex").mkdir(exist_ok=True)
            (home / ".codex" / "config.toml").write_text(
                proposal["codex_cli (~/.codex/config.toml)"], encoding="utf-8"
            )
            engine.acknowledge_billing("claude", confirm=True, revoke=False)

            # Step 3: doctor reports managed support even when agy is unavailable
            doc = engine.doctor()
            self.assertFalse(doc["policy"]["allow_paid_api_fallback"])
            agy_disc = engine.registry.safe_discover("agy").to_dict()
            self.assertTrue(agy_disc["managed_execution_supported"])
            self.assertFalse(engine.registry.explicit_dispatch_only("agy"))

            # Step 4: SOLO claude run succeeds while benignly incrementing numStartups
            (home / "mutate-numstartups").write_text("1", encoding="utf-8")
            solo = engine.run_managed_task(project_path=self.repo, prompt="solo-step", director_provider="claude")
            self.assertEqual(solo.task.status, TaskStatus.SUCCEEDED)
            self.assertEqual(solo.director_provider, "claude")
            self.assertGreaterEqual(json.loads((home / ".claude.json").read_text())["numStartups"], 2)

            # Step 5: TEAM codex director + claude workspace_write worker -> verified deliverable + confirmed apply
            team = engine.run_managed_task(
                project_path=self.repo,
                prompt="team-step",
                mode=Mode.TEAM,
                director_provider="codex",
                permission_scope=PermissionScope.WORKSPACE_WRITE,
                subtasks=[SubtaskSpec(
                    description="WRITE_DELIVERABLE create file",
                    provider="claude",
                    permission_scope=PermissionScope.WORKSPACE_WRITE,
                )],
            )
            self.assertEqual(team.task.status, TaskStatus.SUCCEEDED)
            deliverables = engine.list_deliverables(self.repo)
            self.assertEqual(len(deliverables), 1)
            task_id = deliverables[0]["task_id"]
            digest = engine.inspect_deliverable(self.repo, task_id)["manifest_sha256"]
            applied = engine.apply_deliverable(self.repo, task_id, confirm=True, expected_manifest_sha256=digest)
            self.assertEqual(applied["applied_count"], 1)
            self.assertEqual((self.repo / "deliverable_rc12.txt").read_text(encoding="utf-8"), "rc12-deliverable-ok\n")
            self.assertEqual((self.repo / "devam.md").read_bytes(), devam_before)

            # Step 6: Failover claude -> codex on 429
            (home / "exhausted-providers.txt").write_text("claude", encoding="utf-8")
            fo_c2x = engine.run_managed_task(project_path=self.repo, prompt="failover-c2x", director_provider="claude")
            self.assertEqual(fo_c2x.task.status, TaskStatus.SUCCEEDED)
            self.assertEqual(fo_c2x.director_provider, "codex")
            self.assertEqual([(f["from"], f["to"]) for f in fo_c2x.failovers], [("claude", "codex")])

            # Step 7: Recover claude, then reverse failover codex -> claude on 429
            (home / "exhausted-providers.txt").write_text("codex", encoding="utf-8")
            engine.recover_quota("claude", confirmed=True, reason="window-reset")
            fo_x2c = engine.run_managed_task(project_path=self.repo, prompt="failover-x2c", director_provider="codex")
            self.assertEqual(fo_x2c.task.status, TaskStatus.SUCCEEDED)
            self.assertEqual(fo_x2c.director_provider, "claude")
            self.assertEqual([(f["from"], f["to"]) for f in fo_x2c.failovers], [("codex", "claude")])

            # Step 8: Both exhausted -> paused_quota with lease cleanly released
            engine.set_quota_snapshot(_qsnap("claude", 0, Availability.EXHAUSTED))
            engine.set_quota_snapshot(_qsnap("codex", 0, Availability.EXHAUSTED))
            queued = engine.run_managed_task(project_path=self.repo, prompt="queued-lifecycle")
            self.assertEqual(queued.task.status, TaskStatus.PAUSED_QUOTA)
            self.assertFalse((engine.get_status(self.repo)["lease"] or {}).get("active"))

            # Step 9: Explicit confirmed recovery of both providers
            (home / "exhausted-providers.txt").write_text("", encoding="utf-8")
            engine.recover_quota("claude", confirmed=True, reason="reset")
            engine.recover_quota("codex", confirmed=True, reason="reset")

            # Step 10: Poison project .claude/settings.json -> resume fails over cleanly to codex, preserving ack & quota
            (self.repo / ".claude").mkdir()
            (self.repo / ".claude" / "settings.json").write_text(json.dumps({"apiKeyHelper": "/bin/false"}), encoding="utf-8")
            resumed = engine.resume_project(self.repo)
            self.assertEqual(len(resumed), 1)
            self.assertEqual(resumed[0].task.status, TaskStatus.SUCCEEDED)
            self.assertEqual(resumed[0].director_provider, "codex")
            self.assertNotEqual(engine.store.get_quota_snapshot("claude").availability, Availability.AUTH_REQUIRED)
            self.assertIn("claude", load_global_config(engine.paths).billing_acks)

            # Step 11: Terminal cancel immutability + agy fail-closed
            done_before = engine.store.get_task(resumed[0].task.task_id)
            assert done_before is not None
            done_after = engine.cancel_task(done_before.task_id, project_path=self.repo)
            self.assertEqual(done_after.status, TaskStatus.SUCCEEDED)
            self.assertFalse(done_after.cancel_requested)
            self.assertEqual(done_after.updated_at, done_before.updated_at)
            config = load_global_config(engine.paths)
            config.os_readonly_sandbox = True
            save_global_config(engine.paths, config)
            with self.assertRaisesRegex(PolicyViolationError, "unavailable or unhealthy"):
                engine.run_managed_task(project_path=self.repo, prompt="no-agy", director_provider="agy")


if __name__ == "__main__":
    unittest.main()
