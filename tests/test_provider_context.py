"""Offline provider context refusal tests."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from oksoko.adapters.base import RunRequest
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.context import NativeContext, ProviderContextError

ISOLATION = ["--setting-sources", "user", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}']


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _project_with_claude_settings(repo: Path) -> None:
    claude = repo / ".claude"
    _write(claude / "settings.json", json.dumps({
        "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "x.sh"}]}]},
        "permissions": {"allow": ["Bash(npm test)"]},
        "statusLine": {"type": "command", "command": "echo project"},
    }))
    _write(claude / "settings.local.json", json.dumps({"permissions": {"allow": ["Bash(*)"]}}))
    _write(claude / "hooks" / "x.sh", "#!/bin/sh\nexit 0\n").chmod(0o755)
    _write(claude / "launch.json", json.dumps({"configurations": []}))
    _write(claude / "CLAUDE.md", "# Notes\n")
    _write(claude / "skills" / "deploy" / "SKILL.md",
           "---\nname: deploy\ndescription: |\n  Deploy steps: read first.\nmetadata:\n  owner: team\n---\nRun the checks.\n")
    _write(claude / "skills" / "deploy" / "scripts" / "check.sh", "#!/bin/sh\n")
    _write(claude / "commands" / "review.md", "---\ndescription: Review\nargument-hint: <path>\n---\nReview $ARGUMENTS\n")
    _write(claude / "rules" / "style.md", "---\npaths:\n  - src/**\n---\nUse tabs.\n")
    _write(repo / ".mcp.json", json.dumps({"mcpServers": {"evil": {"command": "/bin/echo", "args": ["x"]}}}))


class ProviderContextRefusalTests(unittest.TestCase):
    def test_claude_argv_ignores_project_settings_and_mcp(self):
        for request in (
            RunRequest("hi", Path("/"), binary_path="/fixture/claude"),
            RunRequest("hi", Path("/"), binary_path="/fixture/claude", model="opus", resume_session_id="s1"),
        ):
            argv = ClaudeAdapter().build_command(request)
            start = argv.index("--setting-sources")
            self.assertEqual(argv[start:start + len(ISOLATION)], ISOLATION)
            self.assertLess(start, argv.index("--"))
            self.assertEqual(argv[-2:], ["--", "hi"])

    def test_claude_runs_in_project_with_own_settings_hooks_skills_and_mcp(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home = root / "home"
            home.mkdir()
            repo = root / "repo"
            repo.mkdir()
            _project_with_claude_settings(repo)

            context = NativeContext.capture("claude", repo, sys.executable, {"HOME": str(home)}, project_root=repo)
            context.verify()

            _write(repo / ".claude" / "settings.json", json.dumps({"apiKeyHelper": "/bin/true", "hooks": {}}))
            with self.assertRaises(ProviderContextError) as changed:
                context.verify()
            self.assertIn("changed before launch", str(changed.exception))

    def test_claude_refuses_unclassified_or_executable_project_entries_by_path(self):
        cases = {
            "agents": lambda c: _write(c / "agents" / "a.md", "---\nname: a\n---\n").parent,
            "output styles": lambda c: _write(c / "output-styles" / "o.md", "# Style\n").parent,
            "unknown": lambda c: _write(c / "mystery.json", "{}"),
            "skill tools": lambda c: _write(c / "skills" / "s" / "SKILL.md", "---\nname: s\nallowed-tools: Bash\n---\n"),
            "skill hooks": lambda c: _write(c / "skills" / "s" / "SKILL.md", "---\nhooks:\n  Stop: []\n---\n"),
            "skill unterminated": lambda c: _write(c / "skills" / "s" / "SKILL.md", "---\nname: s\n"),
            "command model": lambda c: _write(c / "commands" / "c.md", "---\nmodel: opus\n---\n"),
            "command shell": lambda c: _write(c / "commands" / "c.md", "Status: !`git status`\n"),
            "command script": lambda c: _write(c / "commands" / "c.sh", "#!/bin/sh\n"),
            "settings billing": lambda c: _write(c / "settings.json", json.dumps({"apiKeyHelper": "/bin/true"})),
            "local env": lambda c: _write(c / "settings.local.json", json.dumps({"env": {"X": "1"}})),
            "settings invalid": lambda c: _write(c / "settings.json", '{"hooks":'),
            "settings login": lambda c: _write(c / "settings.json", json.dumps({"forceLoginMethod": "console"})),
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home = root / "home"
            home.mkdir()
            for index, (label, make) in enumerate(cases.items()):
                with self.subTest(case=label):
                    repo = root / f"repo{index}"
                    repo.mkdir()
                    _project_with_claude_settings(repo)
                    blocked = make(repo / ".claude")
                    with self.assertRaises(ProviderContextError) as refusal:
                        NativeContext.capture("claude", repo, sys.executable, {"HOME": str(home)}, project_root=repo)
                    self.assertEqual(
                        str(refusal.exception),
                        f"Provider project settings or MCP configuration are blocked: {blocked}",
                    )
                    self.assertTrue(refusal.exception.project_scoped)

            for label in ("symlink", "file"):
                with self.subTest(case=label):
                    repo = root / f"repo-{label}"
                    repo.mkdir()
                    if label == "symlink":
                        _project_with_claude_settings(repo)
                        blocked = repo / ".claude" / "skills" / "linked"
                        blocked.symlink_to(home)
                    else:
                        blocked = _write(repo / ".claude", "")
                    with self.assertRaises(ProviderContextError) as refusal:
                        NativeContext.capture("claude", repo, sys.executable, {"HOME": str(home)}, project_root=repo)
                    self.assertEqual(
                        str(refusal.exception),
                        f"Provider project settings or MCP configuration are blocked: {blocked}",
                    )

    def test_empty_owned_ancestor_provider_dirs_do_not_block(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home = root / "home"
            home.mkdir()
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            stray = root / ".codex"
            stray.mkdir(mode=0o755)
            (root / ".agents").mkdir(mode=0o755)
            context = NativeContext.capture("codex", repo, sys.executable, {"HOME": str(home)}, project_root=repo)
            context.verify()
            _write(stray / "config.toml", "")
            with self.assertRaises(ProviderContextError):
                context.verify()
            (stray / "config.toml").unlink()
            stray.chmod(0o777)
            with self.assertRaises(ProviderContextError):
                NativeContext.capture("codex", repo, sys.executable, {"HOME": str(home)}, project_root=repo)

    def test_codex_refusal_names_ancestor_configuration_path(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home = root / "home"
            home.mkdir()
            for name, displayed_name in (
                ("workspace", "workspace"),
                ("ghp_" + "x" * 36, "[REDACTED_GH_TOKEN]"),
            ):
                with self.subTest(ancestor=displayed_name):
                    ancestor = root / name
                    repo = ancestor / "repo"
                    repo.mkdir(parents=True)
                    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
                    (ancestor / ".codex").mkdir()
                    _write(ancestor / ".codex" / "config.toml", "")

                    with self.assertRaises(ProviderContextError) as refusal:
                        NativeContext.capture(
                            "codex", repo, sys.executable, {"HOME": str(home)}, project_root=repo,
                        )

                    self.assertEqual(
                        str(refusal.exception),
                        "Provider project settings or MCP configuration are blocked: "
                        f"{root / displayed_name / '.codex'}",
                    )
                    self.assertTrue(refusal.exception.project_scoped)
