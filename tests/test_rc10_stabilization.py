"""RC10 targeted stabilization regressions (F-01 through F-09 and P4 F-10b/c/d/e)."""

from __future__ import annotations

import ast
import json
import os
import re
import shlex
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import test_rc5_stabilization as fixtures
from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.billing import BillingEvidence, claude_billing, codex_billing
from oksoko.cli import main as cli_main
from oksoko.config import GlobalConfig, OksokoPaths, resolve_paths
from oksoko.core import OksokoEngine, PolicyViolationError, SubtaskSpec, requires_original_prompt
from oksoko.git_utils import (
    capture_worktree_deliverable,
    create_isolated_worktree,
    inspect_git,
    restore_deliverable,
)
from oksoko.mcp_server import OksokoMCPServer
from oksoko.models import Availability, Mode, PermissionScope, QuotaSnapshot, QuotaWindow, TaskStatus
from oksoko.runner import build_sanitized_env
from oksoko.security import redact_data, redact_secrets
from oksoko.state_ownership import StateOwnershipError, ensure_roots, purge_state, runtime_guard
from oksoko.store import is_managed_worker_readonly


SOURCE = Path(__file__).resolve().parents[1]


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "RC10 Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "rc10@example.invalid"], cwd=repo, check=True)
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    (repo / "keep.txt").write_text("v1\n", encoding="utf-8")
    os.chmod(repo / "keep.txt", 0o644)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)


def _write_fake_claude(bin_dir: Path, auth_payload: dict, calls_file: Path) -> Path:
    script = bin_dir / "claude"
    script.write_text(
        f"#!{sys.executable} -B\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "if args == ['--version']:\n"
        "    print('claude 2.0.0-fake')\n"
        "    raise SystemExit(0)\n"
        "if args == ['auth', 'status']:\n"
        f"    print(json.dumps({auth_payload!r}))\n"
        "    raise SystemExit(0)\n"
        f"with open({str(calls_file)!r}, 'a', encoding='utf-8') as fh:\n"
        "    fh.write('called\\n')\n"
        "print(json.dumps({'type': 'result', 'result': 'ok', 'session_id': 's-fake'}))\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _write_fake_agy(bin_dir: Path, calls_file: Path, env_dump: Path) -> Path:
    script = bin_dir / "agy"
    script.write_text(
        f"#!{sys.executable} -B\n"
        "import json, os, sys\n"
        "args = sys.argv[1:]\n"
        "if args == ['--version']:\n"
        "    print('agy 1.5.18-fake')\n"
        "    raise SystemExit(0)\n"
        "if args[-1] in ('-p=/usage', '-p=/credits'):\n"
        f"    with open({str(env_dump)!r}, 'w', encoding='utf-8') as fh:\n"
        "        json.dump(dict(os.environ), fh)\n"
        "    print(json.dumps({'status': 'ERROR'}))\n"
        "    raise SystemExit(0)\n"
        f"with open({str(calls_file)!r}, 'a', encoding='utf-8') as fh:\n"
        "    fh.write('called\\n')\n"
        "print(json.dumps({'response': 'should-never-run'}))\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


class PythonCompatibilityTests(unittest.TestCase):
    """F-01 and F-10b: Python 3.11 syntax compatibility across all .py and shell scripts."""

    @staticmethod
    def _assert_no_pep701_fstrings(code: str, label: str) -> None:
        import io
        import tokenize

        if not hasattr(tokenize, "FSTRING_START"):
            return
        stack: list[str] = []
        for tok in tokenize.generate_tokens(io.StringIO(code).readline):
            if tok.type == tokenize.FSTRING_START:
                quote = tok.string[-3:] if tok.string.endswith(('"""', "'''")) else tok.string[-1]
                stack.append(quote)
            elif tok.type == tokenize.FSTRING_END and stack:
                stack.pop()
            elif stack and tok.type == tokenize.STRING:
                outer = stack[-1]
                if len(outer) == 1 and outer in tok.string:
                    raise AssertionError(f"PEP 701 quote reuse inside f-string in {label}:{tok.start[0]}")

    def test_all_python_and_shell_embedded_code_parses_as_python_311(self):
        for py_file in sorted(SOURCE.rglob("*.py")):
            with self.subTest(path=str(py_file.relative_to(SOURCE))):
                src_text = py_file.read_text(encoding="utf-8")
                ast.parse(src_text, filename=str(py_file), feature_version=(3, 11))
                self._assert_no_pep701_fstrings(src_text, str(py_file.relative_to(SOURCE)))

        snippets: list[tuple[str, str]] = []
        for sh in sorted((SOURCE / "scripts").glob("*.sh")):
            text = sh.read_text(encoding="utf-8")
            for idx, m in enumerate(re.finditer(r"python3[^\n]*?-c '(.*?)'", text, re.S)):
                snippets.append((f"{sh.name}:python3#{idx + 1}", m.group(1)))
            for variable in ("PYTHON_BIN", "candidate"):
                pattern = rf"\$\{{{variable}\}}[^\n]*?-c '(.*?)'"
                for idx, m in enumerate(re.finditer(pattern, text, re.S)):
                    snippets.append((f"{sh.name}:{variable}#{idx + 1}", m.group(1)))
            heredoc = r"<<'(?P<marker>PY_[A-Z_]+)'\n(?P<code>.*?)\n(?P=marker)(?=\n|$)"
            for match in re.finditer(heredoc, text, re.S):
                snippets.append((f"{sh.name}:{match['marker']}", match["code"]))

        self.assertGreaterEqual(len(snippets), 5)
        for label, code in snippets:
            with self.subTest(snippet=label):
                ast.parse(code, filename=label, feature_version=(3, 11))
                self._assert_no_pep701_fstrings(code, label)

    def test_uninstall_version_check_uses_isolated_no_bytecode_and_purge_works(self):
        uninstall_text = (SOURCE / "scripts/uninstall.sh").read_text(encoding="utf-8")
        self.assertIn("python3 -I -B -c", uninstall_text)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            home.mkdir()
            state_home = root / "state"
            env = {
                "PATH": os.environ["PATH"],
                "HOME": str(home),
                "OKSOKO_HOME": str(state_home),
                "TMPDIR": str(root),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            inst = subprocess.run(["bash", str(SOURCE / "scripts/install.sh")], env=env, capture_output=True, text=True)
            self.assertEqual(inst.returncode, 0, inst.stderr)
            dry = subprocess.run(
                ["bash", str(SOURCE / "scripts/uninstall.sh"), "--purge-state", "--dry-run"],
                env=env, capture_output=True, text=True,
            )
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertIn("Would remove ", dry.stdout)
            self.assertTrue((home / ".local/bin/oksoko").is_file())
            real = subprocess.run(
                ["bash", str(SOURCE / "scripts/uninstall.sh"), "--purge-state"],
                env=env, capture_output=True, text=True,
            )
            self.assertEqual(real.returncode, 0, real.stderr)
            self.assertIn("Removed ", real.stdout)
            self.assertFalse((home / ".local/bin/oksoko").exists())
            self.assertFalse((state_home / "data").exists())


class GitHookSafetyTests(unittest.TestCase):
    """F-02 and F-10c: disable Git hooks across default, repo, and global core.hooksPath without mutating config."""

    def test_hooks_blocked_across_default_repo_and_global_hooks_paths(self):
        for mode in ("default", "repo_config", "global_config"):
            with self.subTest(hooks_mode=mode), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                fake_home = root / "home"
                fake_home.mkdir()
                repo = root / "repo"
                _init_git_repo(repo)

                marker = root / "hook_ran"
                hooks_dir = repo / ".git/hooks" if mode == "default" else root / f"hooks_{mode}"
                hooks_dir.mkdir(parents=True, exist_ok=True)
                for hook_name in ("post-checkout", "reference-transaction"):
                    hook_file = hooks_dir / hook_name
                    hook_file.write_text(
                        f"#!/bin/sh\necho {hook_name} >> {shlex.quote(str(marker))}\necho bad > polluted.txt\n",
                        encoding="utf-8",
                    )
                    hook_file.chmod(0o755)

                global_cfg = fake_home / ".gitconfig"
                if mode == "repo_config":
                    subprocess.run(["git", "config", "core.hooksPath", str(hooks_dir)], cwd=repo, check=True)
                elif mode == "global_config":
                    global_cfg.write_text(f"[core]\n\thooksPath = {hooks_dir}\n", encoding="utf-8")

                # Stage a user change and snapshot .git/config, .gitconfig, hooks, and .git/index.
                (repo / "staged_user.txt").write_text("user staged\n", encoding="utf-8")
                subprocess.run(["git", "add", "staged_user.txt"], cwd=repo, check=True)
                cfg_before = (repo / ".git/config").read_bytes()
                idx_before = (repo / ".git/index").read_bytes()
                global_before = global_cfg.read_bytes() if global_cfg.exists() else None
                hooks_before = {p.name: p.read_bytes() for p in hooks_dir.iterdir()}

                with patch.dict(os.environ, {"HOME": str(fake_home)}):
                    snap = inspect_git(repo)
                    self.assertTrue(snap.is_git_repo)
                    wt = create_isolated_worktree(repo, root / "wts", "tsk-hook-1")
                    self.assertFalse((wt.worktree_path / "polluted.txt").exists())
                    (wt.worktree_path / "keep.txt").write_text("v2-from-worker\n", encoding="utf-8")
                    bundle = capture_worktree_deliverable(wt, root / "deliv/tsk-hook-1", "tsk-hook-1")

                    wt2 = create_isolated_worktree(repo, root / "wts", "tsk-hook-2")
                    self.assertTrue(wt2.worktree_path.is_dir())

                    applied = restore_deliverable(bundle.deliverable_dir, repo)
                    self.assertEqual(applied, ["keep.txt"])
                    self.assertEqual((repo / "keep.txt").read_text(encoding="utf-8"), "v2-from-worker\n")
                    self.assertEqual((repo / "keep.txt").stat().st_mode & 0o777, 0o644)

                self.assertFalse(marker.exists(), f"Git hook executed under mode={mode}")
                self.assertEqual((repo / ".git/config").read_bytes(), cfg_before)
                self.assertEqual((repo / ".git/index").read_bytes(), idx_before)
                if global_before is not None:
                    self.assertEqual(global_cfg.read_bytes(), global_before)
                self.assertEqual({p.name: p.read_bytes() for p in hooks_dir.iterdir()}, hooks_before)


class PaidBillingSafetyTests(unittest.TestCase):
    """F-03 and F-10d: Claude apiProvider/provider/Foundry/Bedrock/Vertex/Console + Codex paid suffixes + E2E fake CLI."""

    def test_claude_and_codex_paid_and_conflicting_classification_matrix(self):
        claude_cases = [
            ({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "bedrock"}, "paid_api"),
            ({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "aws-bedrock"}, "paid_api"),
            ({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "vertex"}, "paid_api"),
            ({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "vertexAI"}, "paid_api"),
            ({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "foundry"}, "paid_api"),
            ({"loggedIn": True, "authMethod": "claude.ai", "provider": "azure-foundry"}, "paid_api"),
            ({"loggedIn": True, "authMethod": "claude.ai", "billingProvider": "console"}, "paid_api"),
            ({"loggedIn": True, "authMethod": "claude.ai", "billing": "api_key"}, "paid_api"),
            ({"loggedIn": True, "authMethod": "claude.ai", "billing": {"mode": "payg"}}, "paid_api"),
            ({"loggedIn": True, "authMethod": "claude.ai", "apiKeySource": "ANTHROPIC_API_KEY"}, "paid_api"),
            ({"loggedIn": True, "authMethod": "claude.ai", "useFoundry": True}, "paid_api"),
            ({"loggedIn": True, "authMethod": "claude.ai", "useBedrock": True}, "paid_api"),
            ({"loggedIn": True, "authMethod": "claude.ai", "useVertex": True}, "paid_api"),
            ({"loggedIn": True, "authMethod": "oauth_token", "apiProvider": "bedrock", "accountId": "acct-1"}, "paid_api"),
            ({"loggedIn": False, "apiProvider": "foundry"}, "paid_api"),
            # Conflicting / unknown providers must NEVER auto-pass as subscription:
            ({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "custom-proxy"}, "unknown"),
            ({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": ["firstParty"]}, "unknown"),
            ({"loggedIn": True, "authMethod": "claude.ai", "billing": {"mode": "other"}}, "unknown"),
            # Legitimate first-party Claude.ai subscription:
            ({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"}, "subscription"),
            ({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "first_party", "apiKeySource": "none"}, "subscription"),
            ({"loggedIn": True, "authMethod": "claude.ai", "provider": "anthropic"}, "subscription"),
        ]
        for payload, expected in claude_cases:
            with self.subTest(claude=payload):
                self.assertEqual(claude_billing(payload).mode, expected)

        # Provider change under same accountId invalidates binding digest:
        prof = ClaudeAdapter().default_profile()
        b1 = claude_billing({"loggedIn": True, "authMethod": "other", "apiProvider": "proxy-a", "accountId": "acct-1"}).binding(prof)
        b2 = claude_billing({"loggedIn": True, "authMethod": "other", "apiProvider": "proxy-b", "accountId": "acct-1"}).binding(prof)
        self.assertIsNotNone(b1)
        self.assertIsNotNone(b2)
        self.assertNotEqual(b1, b2)

        # Codex F-10d:
        for text, expected in (
            ("Logged in using ChatGPT API", "paid_api"),
            ("Logged in using ChatGPT (API key)", "paid_api"),
            ("Logged in using ChatGPT - Console", "paid_api"),
            ("Logged in using ChatGPT", "subscription"),
            ("Logged in using ChatGPT (Pro)", "subscription"),
        ):
            with self.subTest(codex=text):
                self.assertEqual(codex_billing(text, True).mode, expected)

    def test_foundry_and_cloud_routing_env_stripped_after_overrides(self):
        overrides = {
            "CLAUDE_CODE_USE_FOUNDRY": "1",
            "ANTHROPIC_FOUNDRY_API_KEY": "k",
            "ANTHROPIC_FOUNDRY_BASE_URL": "https://foundry.invalid",
            "ANTHROPIC_FOUNDRY_RESOURCE": "res",
            "ANTHROPIC_BEDROCK_BASE_URL": "https://bedrock.invalid",
            "ANTHROPIC_VERTEX_BASE_URL": "https://vertex.invalid",
            "ANTHROPIC_VERTEX_PROJECT_ID": "proj",
            "ANTHROPIC_BASE_URL": "https://proxy.invalid",
            "CLOUD_ML_REGION": "us-east5",
            "OPENAI_BASE_URL": "https://openai-proxy.invalid",
            "GOOGLE_APPLICATION_CREDENTIALS": "/tmp/adc.json",
            "GOOGLE_GEMINI_BASE_URL": "https://gemini-proxy.invalid",
            "AGY_ADC_AUTH": "true",
            "SAFE_CUSTOM_VAR": "keep",
        }
        cleaned = build_sanitized_env(env_overrides=overrides)
        self.assertEqual(cleaned.get("SAFE_CUSTOM_VAR"), "keep")
        for forbidden in overrides:
            if forbidden != "SAFE_CUSTOM_VAR":
                self.assertNotIn(forbidden, cleaned)

    def test_e2e_fake_claude_cli_paid_cloud_never_executes_across_all_entry_points(self):
        for provider_name in ("bedrock", "vertex", "foundry"):
            with self.subTest(apiProvider=provider_name), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                repo = root / "repo"
                _init_git_repo(repo)
                fake_bin = root / "bin"
                fake_bin.mkdir()
                calls_file = root / "claude_calls.txt"
                _write_fake_claude(
                    fake_bin,
                    {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": provider_name, "accountId": "acct-paid"},
                    calls_file,
                )
                good = FakeAdapter("good", quota_snapshot=fixtures.quota("good", 80))
                paths = resolve_paths(root / "okhome")
                home = root / "home"
                home.mkdir()
                env = {"HOME": str(home), "TMPDIR": str(root), "PATH": f"{fake_bin}{os.pathsep}{os.defpath}"}
                with patch.dict(os.environ, env, clear=True):
                    eng = OksokoEngine(paths=paths, registry=AdapterRegistry([ClaudeAdapter(), good]))
                    eng.init_project(repo, allowed_providers=["claude", "good"], auto_failover=True, auto_resume=True)

                    # Direct run, TEAM worker, handover, billing-ack all refused:
                    with self.assertRaisesRegex(PolicyViolationError, "paid API or Console"):
                        eng.run_managed_task(project_path=repo, prompt="direct", director_provider="claude")
                    with self.assertRaisesRegex(PolicyViolationError, "paid API or Console"):
                        eng.run_managed_task(
                            project_path=repo, prompt="team", director_provider="good",
                            mode=Mode.TEAM, subtasks=[SubtaskSpec("sub", "claude")],
                        )
                    with self.assertRaisesRegex(PolicyViolationError, "paid API or Console"):
                        eng.handover(repo, "claude")
                    with self.assertRaises(PolicyViolationError):
                        eng.acknowledge_billing("claude", confirm=True, revoke=False)

                    # Auto route skips paid claude and picks good:
                    auto = eng.run_managed_task(project_path=repo, prompt="auto")
                    self.assertEqual(auto.director_provider, "good")

                    # Proactive handover & failover after 429 & resume never touch paid claude:
                    good.set_quota_snapshot(fixtures.quota("good", 2))
                    near = eng.run_managed_task(project_path=repo, prompt="near", director_provider="good")
                    self.assertEqual(near.director_provider, "good")
                    good.set_quota_snapshot(fixtures.quota("good", 90))
                    good.enqueue(FakeScriptStep(returncode=1, stderr="429 rate limit exceeded"))
                    paused = eng.run_managed_task(project_path=repo, prompt="failover", director_provider="good").task
                    self.assertEqual(paused.status, TaskStatus.PAUSED_QUOTA)
                    self.assertEqual(eng.resume_project(repo, force=True, preferred_provider="claude"), [])

                    # MCP register_session refuses paid claude:
                    mcp = OksokoMCPServer(eng, bound_project_path=repo, read_only=False)
                    mcp.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                    reg_resp = mcp.handle_message({
                        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                        "params": {"name": "oksoko_register_session", "arguments": {
                            "project_path": str(repo), "provider": "claude",
                        }},
                    })
                    self.assertTrue(reg_resp["result"]["isError"])

                self.assertFalse(calls_file.exists(), f"Paid claude ({provider_name}) was invoked!")


class RedactionConsistencyAndPerformanceTests(unittest.TestCase):
    """F-04: hyphenated keys, authorization=, linear timing, DB/WAL/checkpoint/log/MCP cleanliness & prompt integrity."""

    def test_hyphenated_and_authorization_eq_redacted_and_authorization_url_preserved(self):
        cases = [
            ('curl -H "X-Api-Key: secret_value_999" https://example.test', "secret_value_999"),
            ('curl -H "X-Api-Key: Custom secret_value_999" https://example.test', "secret_value_999"),
            ("curl -H 'X-Private-Key: Scheme secret_value_999' https://example.test", "secret_value_999"),
            ('{"api-key": "secret_value_999"}', "secret_value_999"),
            ("private-key: priv_secret_777", "priv_secret_777"),
            ("access-key=acc_secret_666", "acc_secret_666"),
            ("auth-key=auth_secret_555", "auth_secret_555"),
            ("tool --api-key=flag_secret_444 run", "flag_secret_444"),
            ("authorization=opaque_secret_888", "opaque_secret_888"),
            ("PROXY_AUTHORIZATION=proxy_secret_333", "proxy_secret_333"),
            ("Proxy-Authorization=proxy_dash_222", "proxy_dash_222"),
            ('authorization="Custom spaced_secret_111"', "spaced_secret_111"),
        ]
        for sample, secret in cases:
            with self.subTest(sample=sample):
                masked = redact_secrets(sample)
                self.assertNotIn(secret, masked)
                self.assertEqual(redact_secrets(masked), masked)
                self.assertEqual(redact_data({"text": sample})["text"], masked)

        # Structured dict consistency:
        struct = redact_data({
            "X-Api-Key": "secret_value_999",
            "api-key": "secret_value_999",
            "private-key": "priv_secret_777",
            "access-key": "acc_secret_666",
            "authorization": "opaque_secret_888",
            "Proxy-Authorization": "proxy_dash_222",
        })
        self.assertTrue(all(v == "[REDACTED]" for v in struct.values()))

        # Benign URL key preserved:
        self.assertEqual(
            redact_secrets("authorization_url: https://example.invalid"),
            "authorization_url: https://example.invalid",
        )

    SCALING_SIZES = (64 * 1024, 256 * 1024)
    SCALING_TRIALS = 5
    SCALING_MAX_SECONDS = 0.5
    SCALING_MAX_RATIO = 6.0

    def assert_scales_linearly(self, func, unit, *, clock=None):
        """Warm up both sizes, then take paired interleaved trials and compare per-size medians."""
        # Processor time: another program on the machine must not count as a slow pattern.
        timer = time.process_time if clock is None else clock
        small_size, large_size = self.SCALING_SIZES
        small = (unit * (small_size // len(unit) + 1))[:small_size]
        large = (unit * (large_size // len(unit) + 1))[:large_size]
        # Warm up both sizes so regex caches, allocator growth, and imports stay out of samples.
        func(small)
        func(large)
        small_times, large_times = [], []
        for _ in range(self.SCALING_TRIALS):
            t0 = timer()
            func(small)
            small_times.append(timer() - t0)
            t0 = timer()
            func(large)
            large_times.append(timer() - t0)
        median_small = statistics.median(small_times)
        median_large = statistics.median(large_times)
        self.assertLessEqual(
            median_large, self.SCALING_MAX_SECONDS,
            f"median large time {median_large:.4f}s exceeds limit; samples={large_times}",
        )
        ratio = median_large / max(median_small, 1e-6)
        self.assertLessEqual(
            ratio, self.SCALING_MAX_RATIO,
            f"scaling ratio {ratio:.2f} exceeds limit; small={small_times} large={large_times}",
        )
        return median_small, median_large

    def test_hyphenated_adversarial_inputs_remain_linear(self):
        for name, unit in (
            ("hyphen_run", "x-api-key-fragment-"),
            ("auth_eq_spam", "authorization= "),
            ("quoted_x_api", '"X-Api-Key: sample '),
        ):
            with self.subTest(name=name):
                self.assert_scales_linearly(redact_secrets, unit)

    def test_scaling_helper_catches_synthetic_quadratic_function(self):
        def make_clock(small_durations, large_durations):
            # Interleaved (start, end) timestamps per paired trial; warmup runs before any clock read.
            now = 0.0
            ticks = []
            for s_dur, l_dur in zip(small_durations, large_durations):
                ticks.append(now)
                now += s_dur
                ticks.append(now)
                ticks.append(now)
                now += l_dur
                ticks.append(now)
            it = iter(ticks)
            return lambda: next(it)

        def make_work_clock(small_size):
            # Deterministic clock advancing proportionally to synthetic O(n) or O(n^2) work units.
            state = {"now": 0.0, "calls": []}

            def record(units, size):
                state["calls"].append(size)
                state["now"] += units

            return (lambda: state["now"]), record, state["calls"]

        # 1. Warmup runs both small and large before measurement; 4x linear work is accepted.
        clock, record, calls = make_work_clock(self.SCALING_SIZES[0])

        def linear_work(text):
            record(0.01 * (len(text) / self.SCALING_SIZES[0]), len(text))

        med_s, med_l = self.assert_scales_linearly(linear_work, "x-api-key-fragment-", clock=clock)
        self.assertEqual(calls[:2], list(self.SCALING_SIZES))
        self.assertEqual(len(calls), 2 + 2 * self.SCALING_TRIALS)
        self.assertAlmostEqual(med_s, 0.01, places=6)
        self.assertAlmostEqual(med_l, 0.04, places=6)

        # 2. Exact 6x scaling boundary is accepted (power-of-two seconds avoid float rounding drift).
        med_s, med_l = self.assert_scales_linearly(
            lambda _text: None,
            "x-api-key-fragment-",
            clock=make_clock([0.015625] * 5, [0.09375] * 5),
        )
        self.assertEqual(med_l / med_s, 6.0)

        # 3. Scaling strictly above 6x is rejected.
        with self.assertRaisesRegex(AssertionError, "scaling ratio"):
            self.assert_scales_linearly(
                lambda _text: None,
                "x-api-key-fragment-",
                clock=make_clock([0.01] * 5, [0.061] * 5),
            )

        # 4. 16x synthetic quadratic growth is rejected.
        q_clock, q_record, _ = make_work_clock(self.SCALING_SIZES[0])

        def quadratic_work(text):
            scale = len(text) / self.SCALING_SIZES[0]
            q_record(0.01 * scale * scale, len(text))

        with self.assertRaisesRegex(AssertionError, "scaling ratio"):
            self.assert_scales_linearly(quadratic_work, "x-api-key-fragment-", clock=q_clock)

        # 5. Absolute 0.5s ceiling is enforced even when the ratio is well below 6x.
        with self.assertRaisesRegex(AssertionError, "median large time"):
            self.assert_scales_linearly(
                lambda _text: None,
                "x-api-key-fragment-",
                clock=make_clock([0.15] * 5, [0.51] * 5),
            )

        # 6. Median absorbs isolated outlier spikes while still catching persistent slowdowns.
        med_s, med_l = self.assert_scales_linearly(
            lambda _text: None,
            "x-api-key-fragment-",
            clock=make_clock([0.01, 0.01, 0.01, 0.01, 0.09], [0.04, 0.04, 0.04, 0.04, 0.30]),
        )
        self.assertAlmostEqual(med_s, 0.01, places=6)
        self.assertAlmostEqual(med_l, 0.04, places=6)

        with self.assertRaisesRegex(AssertionError, "scaling ratio"):
            self.assert_scales_linearly(
                lambda _text: None,
                "x-api-key-fragment-",
                clock=make_clock([0.01] * 5, [0.04, 0.04, 0.07, 0.07, 0.07]),
            )

    def test_sqlite_wal_checkpoint_logs_mcp_zero_leak_and_prompt_integrity(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = root / "repo"
            _init_git_repo(proj)
            paths = resolve_paths(root / "okhome")
            secret_a = "synth_xapi_secret_alpha"
            secret_b = "synth_auth_secret_beta"
            a = FakeAdapter("a", quota_snapshot=QuotaSnapshot("a", Availability.EXHAUSTED, source="fake", confidence="high",
                                                              windows=(QuotaWindow("5h", 0.0),)))
            eng = OksokoEngine(paths=paths, registry=AdapterRegistry([a]))
            eng.init_project(proj, allowed_providers=["a"])
            t1 = eng.run_managed_task(
                project_path=proj,
                prompt=f"Inspect X-Api-Key: {secret_a} and authorization={secret_b}",
                idempotency_key="sec-k1",
            ).task
            self.assertTrue(requires_original_prompt(t1))

            # Inspect raw SQLite + WAL + MCP status for zero plaintext secret leak:
            raw_bytes = paths.db_file.read_bytes()
            wal = paths.db_file.with_name("state.db-wal")
            if wal.exists():
                raw_bytes += wal.read_bytes()
            self.assertNotIn(secret_a.encode(), raw_bytes)
            self.assertNotIn(secret_b.encode(), raw_bytes)

            mcp = OksokoMCPServer(eng, bound_project_path=proj, read_only=True)
            mcp.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            st_resp = mcp.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "oksoko_status", "arguments": {"project_path": str(proj)}},
            })
            st_text = json.dumps(st_resp)
            self.assertNotIn(secret_a, st_text)
            self.assertNotIn(secret_b, st_text)

            # Prompt integrity: resume blocks and colliding resubmission with different secret is refused:
            a.set_quota_snapshot(fixtures.quota("a", 95))
            eng.set_quota_snapshot(fixtures.quota("a", 95))
            self.assertEqual(eng.resume_project(proj, force=True), [])
            with self.assertRaises(PolicyViolationError):
                eng.run_managed_task(
                    project_path=proj,
                    prompt="Inspect X-Api-Key: different_secret and authorization=other_secret",
                    idempotency_key="sec-k1",
                )
            self.assertEqual(len(a.calls), 0)


class StructuralWorkingPathTests(unittest.TestCase):
    """F-05: separate structural working_dir/working_subdir from free-text redaction and reject corrupted paths."""

    def test_team_replay_and_resume_with_secret_pattern_subdir_and_project_path(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = root / "api_key=proj"
            _init_git_repo(proj)
            subdir = proj / "token=abc"
            subdir.mkdir()
            paths = resolve_paths(root / "okhome")

            d = FakeAdapter("d", quota_snapshot=fixtures.quota("d", 85))
            w = FakeAdapter("w", quota_snapshot=fixtures.quota("w", 85))
            eng = OksokoEngine(paths=paths, registry=AdapterRegistry([d, w]))
            eng.init_project(proj, allowed_providers=["d", "w"])

            out = eng.run_managed_task(
                project_path=proj,
                prompt="TEAM: check subdir",
                director_provider="d",
                mode=Mode.TEAM,
                working_subdir="token=abc",
                idempotency_key="team-path-1",
                subtasks=[SubtaskSpec("worker step", "w")],
            )
            self.assertEqual(out.task.status, TaskStatus.SUCCEEDED)
            self.assertEqual(out.task.execution_spec["working_subdir"], "token=abc")
            self.assertEqual(out.task.execution_spec["working_dir"], out.task.working_dir)
            self.assertEqual(w.calls[0].working_dir, subdir.resolve())
            self.assertEqual(d.calls[0].working_dir, subdir.resolve())

            # Idempotent replay returns cached SUCCEEDED without launching new calls:
            replay = eng.run_managed_task(
                project_path=proj,
                prompt="TEAM: check subdir",
                director_provider="d",
                mode=Mode.TEAM,
                working_subdir="token=abc",
                idempotency_key="team-path-1",
                subtasks=[SubtaskSpec("worker step", "w")],
            )
            self.assertEqual(replay.task.status, TaskStatus.SUCCEEDED)
            self.assertEqual(len(d.calls), 1)
            self.assertEqual(len(w.calls), 1)

            # Queued TEAM task resumes cleanly into exact token=abc subdir:
            d.set_quota_snapshot(fixtures.quota("d", 0))
            w.set_quota_snapshot(fixtures.quota("w", 0))
            eng.set_quota_snapshot(d.probe_quota())
            eng.set_quota_snapshot(w.probe_quota())
            queued = eng.run_managed_task(
                project_path=proj,
                prompt="TEAM: queued subdir",
                mode=Mode.TEAM,
                working_subdir="token=abc",
                idempotency_key="team-path-2",
                subtasks=[SubtaskSpec("queued worker", "w")],
            ).task
            self.assertEqual(queued.status, TaskStatus.PAUSED_QUOTA)
            d.set_quota_snapshot(fixtures.quota("d", 95))
            w.set_quota_snapshot(fixtures.quota("w", 85))
            eng.set_quota_snapshot(fixtures.quota("d", 95))
            eng.set_quota_snapshot(fixtures.quota("w", 85))
            resumed = eng.resume_project(proj, force=True)
            self.assertEqual(len(resumed), 1)
            self.assertEqual(resumed[0].task.status, TaskStatus.SUCCEEDED)
            self.assertEqual(d.calls[1].working_dir, subdir.resolve())

            # External CLI presentation remains redacted without mutating internal DB identity:
            buf = StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["--project", str(proj), "--json", "status"], engine=eng)
            self.assertEqual(rc, 0)
            self.assertNotIn("api_key=proj", buf.getvalue())

    def test_corrupted_stored_working_path_rejected_before_provider_launch(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = root / "repo"
            _init_git_repo(proj)
            (proj / "token=abc").mkdir()
            paths = resolve_paths(root / "okhome")
            d = FakeAdapter("d", quota_snapshot=fixtures.quota("d", 0))
            w = FakeAdapter("w", quota_snapshot=fixtures.quota("w", 0))
            eng = OksokoEngine(paths=paths, registry=AdapterRegistry([d, w]))
            eng.init_project(proj, allowed_providers=["d", "w"])
            queued = eng.run_managed_task(
                project_path=proj, prompt="TEAM: corrupt test",
                mode=Mode.TEAM, working_subdir="token=abc", idempotency_key="corrupt-1",
                subtasks=[SubtaskSpec("step", "w")],
            ).task
            self.assertEqual(queued.status, TaskStatus.PAUSED_QUOTA)

            # Simulate legacy RC9 corruption of execution_spec working_subdir/working_dir:
            corrupt_spec = dict(queued.execution_spec)
            corrupt_spec["working_subdir"] = "token=[REDACTED]"
            corrupt_spec["working_dir"] = str(proj / "token=[REDACTED]")
            conn = sqlite3.connect(str(paths.db_file))
            try:
                conn.execute(
                    "UPDATE tasks SET execution_spec_json = ? WHERE task_id = ?",
                    (json.dumps(corrupt_spec), queued.task_id),
                )
                conn.commit()
            finally:
                conn.close()

            d.set_quota_snapshot(fixtures.quota("d", 95))
            w.set_quota_snapshot(fixtures.quota("w", 90))
            eng.set_quota_snapshot(fixtures.quota("d", 95))
            eng.set_quota_snapshot(fixtures.quota("w", 90))

            # Replay refused before launch:
            with self.assertRaisesRegex(PolicyViolationError, "working directory"):
                eng.run_managed_task(
                    project_path=proj, prompt="TEAM: corrupt test", director_provider="d",
                    mode=Mode.TEAM, working_subdir="token=abc", idempotency_key="corrupt-1",
                    subtasks=[SubtaskSpec("step", "w")],
                )

            # Resume quarantines corrupted TEAM task with ZERO provider calls:
            resumed = eng.resume_project(proj, force=True)
            self.assertEqual(len(resumed), 1)
            self.assertEqual(resumed[0].task.status, TaskStatus.NEEDS_REVIEW)
            self.assertEqual(len(d.calls), 0)
            self.assertEqual(len(w.calls), 0)


class AntigravityFailClosedTests(unittest.TestCase):
    """F-06: AgyAdapter remains fail-closed without fabricated account IDs and docs state this explicitly."""

    def test_agy_fail_closed_across_all_paths_and_adc_env_stripped(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            _init_git_repo(repo)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            calls_file = root / "agy_calls.txt"
            env_dump = root / "agy_env.json"
            _write_fake_agy(fake_bin, calls_file, env_dump)
            paths = resolve_paths(root / "okhome")

            with patch.dict(os.environ, {
                "PATH": f"{fake_bin}:{os.environ['PATH']}",
                "AGY_ADC_AUTH": "true",
                "GOOGLE_APPLICATION_CREDENTIALS": "/tmp/fake-adc.json",
                "GOOGLE_GEMINI_BASE_URL": "https://gemini.invalid",
            }):
                adapter = AgyAdapter()
                disc = adapter.discover()
                self.assertTrue(disc.installed)
                self.assertFalse(disc.authenticated)
                self.assertIn("usage or credits could not be verified", disc.notes)
                self.assertEqual(disc.billing.mode, "unknown")
                self.assertIsNone(disc.billing.binding(adapter.default_profile()))
                probed_env = json.loads(env_dump.read_text(encoding="utf-8"))
                self.assertNotIn("AGY_ADC_AUTH", probed_env)
                self.assertNotIn("GOOGLE_APPLICATION_CREDENTIALS", probed_env)
                self.assertNotIn("GOOGLE_GEMINI_BASE_URL", probed_env)

                eng = OksokoEngine(paths=paths, registry=AdapterRegistry([adapter]),
                                    config=GlobalConfig(os_readonly_sandbox=True))
                eng.init_project(repo, allowed_providers=["agy"])
                with self.assertRaises(PolicyViolationError):
                    eng.acknowledge_billing("agy", confirm=True, revoke=False)
                with self.assertRaises(PolicyViolationError):
                    eng.run_managed_task(project_path=repo, prompt="try agy", director_provider="agy")
                with self.assertRaises(PolicyViolationError):
                    eng.handover(repo, "agy")
                auto = eng.run_managed_task(project_path=repo, prompt="auto agy")
                self.assertEqual(auto.task.status, TaskStatus.BLOCKED)

            self.assertFalse(calls_file.exists())

    def test_docs_state_agy_fail_closed_billing_status(self):
        for rel in ("README.md", "docs/ADAPTERS.md", "docs/USAGE.md", "docs/INSTALLATION.md", "KNOWN_LIMITATIONS.md"):
            text = (SOURCE / rel).read_text(encoding="utf-8").lower()
            with self.subTest(doc=rel):
                self.assertIn("agy", text)
                self.assertIn("fail-closed", text)


class ControlPlaneAndSplitXdgTests(unittest.TestCase):
    """F-07, F-08, F-09, and F-10e: dry-run purity, worker ancestry guard, split-XDG locking, unknown capabilities."""

    def test_integrate_dry_run_and_paths_have_zero_filesystem_side_effects(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            home.mkdir()
            proj = root / "proj"
            proj.mkdir()
            fresh_state = root / "fresh_state"
            env = {
                "PATH": os.environ["PATH"],
                "HOME": str(home),
                "OKSOKO_HOME": str(fresh_state),
                "PYTHONPATH": str(SOURCE / "src"),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            for cmd in (["--project", str(proj), "--json", "integrate", "--dry-run"], ["--json", "paths"]):
                p = subprocess.run([sys.executable, "-B", "-m", "oksoko", *cmd], env=env, capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertFalse(fresh_state.exists(), f"{cmd} created state directory")

            # Also verify readonly worker check creates nothing when DB does not exist:
            self.assertFalse(is_managed_worker_readonly(fresh_state / "data/state.db"))
            self.assertFalse(fresh_state.exists())

    def test_managed_worker_with_unset_env_blocked_on_paths_and_integrate(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = root / "proj"
            proj.mkdir()
            paths = resolve_paths(root / "okhome")
            fake_bin = root / "bin"
            fake_bin.mkdir()
            result_file = root / "worker_probe.json"
            fixture_home = root / "provider-home"
            fixture_home.mkdir()
            (fake_bin / "codex").write_text(
                f"#!{sys.executable} -B\n"
                "import json, os, subprocess, sys\n"
                "args = sys.argv[1:]\n"
                "if args == ['--version']: print('codex 0.1.0-fake'); raise SystemExit(0)\n"
                "if args == ['login', 'status']: print('Logged in using ChatGPT'); raise SystemExit(0)\n"
                "if args and args[0] == 'app-server':\n"
                "    for line in sys.stdin:\n"
                "        msg = json.loads(line)\n"
                "        mid = msg.get('id')\n"
                "        if msg.get('method') == 'initialize':\n"
                "            print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'ok': True}}), flush=True)\n"
                "        elif msg.get('method') == 'account/rateLimits/read':\n"
                "            print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {\n"
                "                'ordinaryUsageAllowed': True, 'accountId': 'a1',\n"
                "                'rateLimits': {'primary': {'usedPercent': 10, 'windowDurationMins': 300}}\n"
                "            }}), flush=True)\n"
                "    raise SystemExit(0)\n"
                "if os.environ.get('OKSOKO_MANAGED_ROLE') == 'worker':\n"
                "    env = dict(os.environ)\n"
                "    env.pop('OKSOKO_MANAGED_ROLE', None)\n"
                f"    env['PYTHONPATH'] = {str(SOURCE / 'src')!r}\n"
                f"    env['OKSOKO_HOME'] = {str(root / 'okhome')!r}\n"
                "    env['PYTHONDONTWRITEBYTECODE'] = '1'\n"
                f"    p_paths = subprocess.run([sys.executable, '-B', '-m', 'oksoko', '--project', {str(proj)!r}, '--json', 'paths'], env=env, capture_output=True, text=True)\n"
                f"    p_int = subprocess.run([sys.executable, '-B', '-m', 'oksoko', '--project', {str(proj)!r}, '--json', 'integrate', '--dry-run'], env=env, capture_output=True, text=True)\n"
                f"    p_status = subprocess.run([sys.executable, '-B', '-m', 'oksoko', '--project', {str(proj)!r}, '--json', 'status'], env=env, capture_output=True, text=True)\n"
                f"    open({str(result_file)!r}, 'w').write(json.dumps({{'paths_rc': p_paths.returncode, 'integrate_rc': p_int.returncode, 'status_rc': p_status.returncode}}))\n"
                "print(json.dumps({'type': 'thread.started', 'thread_id': 't1'}))\n"
                "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'ok'}}))\n"
                "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 1}}))\n",
                encoding="utf-8",
            )
            (fake_bin / "codex").chmod(0o755)
            fixture_env = {
                "HOME": str(fixture_home),
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "OKSOKO_HOME": str(root / "okhome"),
            }
            with patch.dict(os.environ, fixture_env, clear=True):
                eng = OksokoEngine(paths=paths, registry=AdapterRegistry([CodexAdapter()]))
                eng.init_project(proj, allowed_providers=["codex"])
                eng.run_managed_task(
                    project_path=proj, prompt="TEAM: worker guard", director_provider="codex",
                    mode=Mode.TEAM, subtasks=[SubtaskSpec("sub", "codex")],
                )
            data = json.loads(result_file.read_text(encoding="utf-8"))
            self.assertNotEqual(data["paths_rc"], 0)
            self.assertNotEqual(data["integrate_rc"], 0)
            self.assertNotEqual(data["status_rc"], 0)

    def test_split_xdg_purge_and_active_runtime_mutual_exclusion(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = OksokoPaths(root / "cfg/oksoko", root / "gone/data/oksoko", root / "st/oksoko")
            ensure_roots(paths)

            # Active runtime holds shared locks on all parents; deleting data_dir.parent must NOT let purge bypass lock!
            with runtime_guard(paths):
                shutil.rmtree(root / "gone")
                with self.assertRaisesRegex(StateOwnershipError, "already in use"):
                    purge_state(paths, dry_run=True)
                with self.assertRaisesRegex(StateOwnershipError, "already in use"):
                    purge_state(paths, dry_run=False)

            # Exclusive lock on remaining existing parents blocks new runtime from starting:
            with runtime_guard(paths, exclusive=True):
                with self.assertRaisesRegex(StateOwnershipError, "already in use"):
                    ensure_roots(paths)

            # With no active runtime, dry-run creates nothing and real purge removes owned empty roots cleanly:
            planned = purge_state(paths, dry_run=True)
            self.assertTrue(planned)
            self.assertFalse((root / "gone").exists())
            self.assertTrue(paths.config_dir.is_dir())
            self.assertTrue(paths.state_dir.is_dir())

            removed = purge_state(paths, dry_run=False)
            self.assertEqual(removed, planned)
            self.assertFalse(paths.config_dir.exists())
            self.assertFalse(paths.state_dir.exists())
            self.assertFalse((root / "gone").exists())

            # Symlink-aliased parent directories deduplicate by (dev, ino) without self-deadlock on LOCK_EX:
            real_base = root / "real_base"
            real_base.mkdir()
            alias_base = root / "alias_base"
            alias_base.symlink_to(real_base, target_is_directory=True)
            sub_dir = real_base / "shared"
            sub_dir.mkdir()
            aliased_paths = OksokoPaths(real_base / "shared/cfg", alias_base / "shared/dat", real_base / "shared/st")
            ensure_roots(aliased_paths)
            self.assertTrue(purge_state(aliased_paths, dry_run=False))

    def test_agents_capabilities_unknown_target_returns_error(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = resolve_paths(root / "okhome")
            eng = OksokoEngine(paths=paths, registry=AdapterRegistry([FakeAdapter("a")]))
            err = StringIO()
            out = StringIO()
            with redirect_stderr(err), redirect_stdout(out):
                rc = cli_main(["--json", "agents", "capabilities", "nonexistent"], engine=eng)
            self.assertNotEqual(rc, 0)
            self.assertIn("Unknown agent/adapter", err.getvalue())
            self.assertEqual(out.getvalue(), "")


class AuditorHardeningTests(unittest.TestCase):
    """Regressions for edge cases caught during parallel independent RC10 audit."""

    def test_quoted_header_inner_quotes_and_empty_json_header_redaction(self):
        # HIGH-2: inner quotes inside quoted headers must not leak trailing secret bytes.
        sample = 'curl -H "X-Api-Key: \'scheme\' real_secret_999" https://example.test'
        masked = redact_secrets(sample)
        self.assertNotIn("real_secret_999", masked)
        self.assertEqual(masked, 'curl -H "X-Api-Key: [REDACTED]" https://example.test')
        self.assertEqual(redact_secrets(masked), masked)

        # HIGH-2: empty quoted header inside JSON must keep valid JSON structure.
        empty_json = '{"msg": "X-Api-Key: ", "ok": true}'
        masked_json = redact_secrets(empty_json)
        parsed = json.loads(masked_json)
        self.assertTrue(parsed["ok"])
        self.assertEqual(redact_secrets(masked_json), masked_json)

        # LOW-1: redact_data and redact_secrets both preserve benign authorization_url.
        self.assertEqual(
            redact_data({"authorization_url": "https://example.invalid"})["authorization_url"],
            "https://example.invalid",
        )
        self.assertEqual(redact_data({"authorization": "secret_val"})["authorization"], "[REDACTED]")
        self.assertEqual(redact_data({"Proxy-Authorization": "secret_val"})["Proxy-Authorization"], "[REDACTED]")

    def test_nested_billing_flags_acronyms_and_codex_payg_classification(self):
        prof = ClaudeAdapter().default_profile()
        # HIGH-3: nested dict paid boolean keys -> paid_api; malformed non-string billing -> no binding (with valid >=3-char accountId).
        self.assertEqual(
            claude_billing({"loggedIn": True, "authMethod": "claude.ai", "billing": {"useBedrock": True}, "accountId": "acct-1"}).mode,
            "paid_api",
        )
        self.assertEqual(
            claude_billing({"loggedIn": True, "authMethod": "claude.ai", "billing": {"apiKey": True}, "accountId": "acct-1"}).mode,
            "paid_api",
        )
        malformed = claude_billing({"loggedIn": True, "authMethod": "claude.ai", "billing": {"plan": "pro"}, "accountId": "acct-1"})
        self.assertEqual(malformed.mode, "unknown")
        self.assertIsNone(malformed.binding(prof))

        # MEDIUM-1: truthy non-bool and snake_case cloud flags -> paid_api.
        for flag_payload in (
            {"loggedIn": True, "authMethod": "claude.ai", "useBedrock": "1"},
            {"loggedIn": True, "authMethod": "claude.ai", "useVertex": 1},
            {"loggedIn": True, "authMethod": "claude.ai", "useFoundry": "true"},
            {"loggedIn": True, "authMethod": "claude.ai", "use_bedrock": True},
            {"loggedIn": True, "authMethod": "claude.ai", "use_foundry": "yes"},
        ):
            with self.subTest(flag_payload=flag_payload):
                self.assertEqual(claude_billing(flag_payload).mode, "paid_api")

        # MEDIUM-2: acronym camelCase cloud providers -> paid_api.
        for prov in ("AWSBedrock", "GCPVertex", "APIConsole"):
            with self.subTest(apiProvider=prov):
                self.assertEqual(
                    claude_billing({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": prov, "accountId": "acct-1"}).mode,
                    "paid_api",
                )

        # MEDIUM-3 & EDGE-2: Codex PAYG, PayAsYouGo, Azure OpenAI, mixed 'no API key; pay as you go' -> paid_api;
        # benign 'no API key' warning alone -> subscription.
        for text, expected in (
            ("Logged in using ChatGPT (PAYG)", "paid_api"),
            ("Logged in using ChatGPT (PayAsYouGo)", "paid_api"),
            ("Logged in using ChatGPT\nProvider: Azure OpenAI", "paid_api"),
            ("Logged in using ChatGPT\nNote: no API key; pay as you go billing", "paid_api"),
            ("Logged in using ChatGPT\nNote: no API key; usage billing active", "paid_api"),
            ("Logged in using ChatGPT\nWarning: no API key configured", "subscription"),
        ):
            with self.subTest(codex=text):
                self.assertEqual(codex_billing(text, True).mode, expected)

    def test_resume_quarantines_legacy_none_subdir_task_without_stalling_queue(self):
        # MEDIUM-4 & EDGE-1: legacy working_subdir=None on subdir task and working_subdir="" on root task must not crash resume loop.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = root / "repo"
            _init_git_repo(proj)
            (proj / "sub").mkdir()
            paths = resolve_paths(root / "okhome")
            d = FakeAdapter("d", quota_snapshot=fixtures.quota("d", 0))
            eng = OksokoEngine(paths=paths, registry=AdapterRegistry([d]))
            eng.init_project(proj, allowed_providers=["d"])
            t_bad = eng.run_managed_task(
                project_path=proj, prompt="SOLO: bad legacy subdir",
                mode=Mode.SOLO, working_subdir="sub", idempotency_key="legacy-bad",
            ).task
            t_empty = eng.run_managed_task(
                project_path=proj, prompt="SOLO: bad empty subdir",
                mode=Mode.SOLO, idempotency_key="legacy-empty",
            ).task
            t_good = eng.run_managed_task(
                project_path=proj, prompt="SOLO: healthy next task",
                mode=Mode.SOLO, idempotency_key="healthy-next",
            ).task
            # Mutate t_bad -> working_subdir=None (subdir) and t_empty -> working_subdir="" (root):
            bad_spec = dict(t_bad.execution_spec)
            bad_spec["working_subdir"] = None
            empty_spec = dict(t_empty.execution_spec)
            empty_spec["working_subdir"] = ""
            conn = sqlite3.connect(str(paths.db_file))
            try:
                conn.execute("UPDATE tasks SET execution_spec_json = ? WHERE task_id = ?",
                             (json.dumps(bad_spec), t_bad.task_id))
                conn.execute("UPDATE tasks SET execution_spec_json = ? WHERE task_id = ?",
                             (json.dumps(empty_spec), t_empty.task_id))
                conn.commit()
            finally:
                conn.close()

            d.set_quota_snapshot(fixtures.quota("d", 90))
            eng.set_quota_snapshot(fixtures.quota("d", 90))
            resumed = eng.resume_project(proj, force=True)
            self.assertEqual(len(resumed), 1)
            self.assertEqual(resumed[0].task.task_id, t_good.task_id)
            self.assertEqual(resumed[0].task.status, TaskStatus.SUCCEEDED)

    def test_readonly_worker_check_fails_closed_on_sqlite_database_error(self):
        # MEDIUM-5: initialized DB returning DatabaseError must fail closed, not return False.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = resolve_paths(root / "okhome")
            eng = OksokoEngine(paths=paths, registry=AdapterRegistry([FakeAdapter("a")]))
            eng.init_project(root / "proj" if (root / "proj").mkdir() or True else root / "proj", allowed_providers=["a"])
            with patch("oksoko.store.sqlite3.connect", side_effect=sqlite3.OperationalError("database is locked")):
                with self.assertRaises(sqlite3.DatabaseError):
                    is_managed_worker_readonly(paths.db_file)
            # Empty/schema-less SQLite DB still returns False safely:
            empty_db = root / "empty.db"
            sqlite3.connect(str(empty_db)).close()
            self.assertFalse(is_managed_worker_readonly(empty_db))

    def test_runtime_guard_single_pass_prevents_concurrent_creation_lock_drop(self):
        # HIGH-1: if a parent appears right after _lstat returns None, single-pass partition still locks it.
        from oksoko import state_ownership as so

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "okhome"
            paths = resolve_paths(base)
            real_lstat = so._lstat
            seen_first_none = False

            def race_lstat(path: Path):
                nonlocal seen_first_none
                res = real_lstat(path)
                if path == base and res is None and not seen_first_none:
                    seen_first_none = True
                    # Simulate concurrent Process B creating base & Process C taking LOCK_EX!
                    base.mkdir(parents=True, exist_ok=True)
                return res

            with patch.object(so, "_lstat", side_effect=race_lstat):
                with runtime_guard(paths, exclusive=False):
                    # Verify runtime_guard actually acquired LOCK_SH on base (so LOCK_EX must fail!):
                    fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        with self.assertRaises(OSError):
                            so.get_platform().lock_directory(fd, exclusive=True, blocking=False)
                    finally:
                        os.close(fd)

