"""Codex user MCP isolation and validation for managed workers."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.codex import CodexAdapter, _query_codex_app_server
from oksoko.adapters.base import RunRequest
from oksoko.adapters.context import NativeContext, ProviderContextError, SOURCE_MCP_LAUNCHER


class CodexUserMCPContextTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = self.root / "project"
        self.other = self.root / "other"
        self.project.mkdir()
        self.other.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.codex_home = self.home / ".codex"
        self.codex_home.mkdir()
        self.config = self.codex_home / "config.toml"
        self.binary = self.root / "codex"
        self.binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.binary.chmod(0o755)
        self.env = {"HOME": str(self.home)}
        self.enterContext(patch.dict(os.environ, self.env, clear=True))

    def write_user_entry(self, tail):
        args = ["-I", "-B", "-c", SOURCE_MCP_LAUNCHER, str(Path(__file__).resolve().parents[1] / "src"), *tail]
        self.config.write_text(
            '[mcp_servers.oksoko]\ncommand = "' + sys.executable + '"\nargs = ['
            + ", ".join('"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"' for value in args)
            + "]\n", encoding="utf-8")

    def write_wrapper_entry(self, tail, notes=()):
        from oksoko.adapters import context
        wrapper = self.root / "oksoko"
        interp = str(Path(sys.executable).resolve())
        src = str(context._RUNNING_SOURCE_ROOT)
        import shlex
        lines = [
            "#!/bin/sh", "# OKSOKO-MANAGED-WRAPPER", *notes,
            f"if [ ! -x {shlex.quote(interp)} ]; then",
            "  printf '%s\\n' 'Pinned Python is unavailable. Run install.sh again.' >&2",
            "  exit 127", "fi",
            f'exec {shlex.quote(interp)} -I -B -c {shlex.quote(context._WRAPPER_MCP_LAUNCHER)} {shlex.quote(src)} "$0" "$@"',
        ]
        wrapper.write_text("\n".join(lines) + "\n", encoding="utf-8")
        wrapper.chmod(0o755)
        self.config.write_text(
            '[mcp_servers.oksoko]\ncommand = "' + str(wrapper) + '"\nargs = ['
            + ", ".join('"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"' for value in tail)
            + "]\n", encoding="utf-8")

    def capture(self, *, project=None):
        return NativeContext.capture("codex", self.project, str(self.binary), self.env, project_root=project)

    def test_accepts_isolated_user_external_and_other_project_entries(self):
        tails = [
            ["mcp-serve", "--multi-project", "--external-workflows", "--external-owner-key-file", str(self.root / "owner.key")],
            ["mcp-serve", "--multi-project", "--read-only"],
            ["--project", str(self.other), "mcp-serve", "--read-only"],
        ]
        for tail in tails:
            with self.subTest(tail=tail):
                self.write_user_entry(tail)
                self.assertIsNotNone(self.capture(project=self.project))

    def test_rejects_write_unknown_and_relative_owner_options(self):
        tails = [
            ["--project", str(self.project), "mcp-serve", "--read-only", "--allow-write"],
            ["--project", str(self.project), "mcp-serve", "--allow-workspace-write"],
            ["--project", str(self.project), "mcp-serve", "--mystery"],
            ["--project", str(self.project), "anything"],
            ["mcp-serve", "--multi-project", "--external-workflows", "--external-owner-key-file", "relative.key"],
        ]
        for tail in tails:
            with self.subTest(tail=tail):
                self.write_user_entry(tail)
                with self.assertRaises(ProviderContextError):
                    self.capture(project=self.project)

    @unittest.skipIf(os.name == "nt", "POSIX shell wrapper")
    def test_accepts_managed_wrapper_multi_project_external_arguments(self):
        for tail in (["mcp-serve", "--multi-project", "--read-only"],
                     ["mcp-serve", "--multi-project", "--external-workflows",
                      "--external-owner-key-file", str(self.root / "owner.key")]):
            with self.subTest(tail=tail):
                self.write_wrapper_entry(tail)
                self.assertIsNotNone(self.capture(project=self.project))

    @unittest.skipIf(os.name == "nt", "POSIX shell wrapper")
    def test_accepts_the_wrapper_of_an_installation_without_a_service_manager(self):
        tail, prefix = ["mcp-serve", "--multi-project", "--read-only"], "# OKSOKO-DESKTOP-DATA="
        self.write_wrapper_entry(tail, [prefix + '"/custom/share"'])
        self.assertIsNotNone(self.capture(project=self.project))
        for notes in ([prefix + '"relative"'], [prefix + "7"], [prefix + "{"], ["# Another note"], ["touch /tmp/x"],
                      [prefix + '"/custom/share"'] * 2, [prefix + '"/custom/share"\rtouch /tmp/x']):
            with self.subTest(notes=notes):
                self.write_wrapper_entry(tail, notes)
                with self.assertRaises(ProviderContextError):
                    self.capture(project=self.project)

    def test_app_server_spawn_disables_user_mcp_servers(self):
        with patch("oksoko.adapters.codex.subprocess.Popen", side_effect=OSError("offline")) as popen:
            self.assertIsNone(_query_codex_app_server(str(self.binary), "model/list", {}))
        self.assertEqual(popen.call_args.args[0], [str(self.binary), "-c", "mcp_servers={}", "app-server"])

    def test_rejects_project_and_system_codex_mcp_configuration(self):
        entry = '[mcp_servers.oksoko]\ncommand = "/bin/echo"\nargs = ["mcp-serve"]\n'
        (self.project / ".codex").mkdir()
        (self.project / ".codex" / "config.toml").write_text(entry, encoding="utf-8")
        with self.assertRaises(ProviderContextError):
            self.capture(project=self.project)

        from oksoko.adapters import context as native_context
        real_stamp, real_read = native_context._stamp, native_context._read_settings
        def stamp(path, **kwargs):
            if str(path) == "/etc/codex/config.toml":
                return (1, 2, 3)
            return real_stamp(path, **kwargs)
        def read(path, **kwargs):
            if str(path) == "/etc/codex/config.toml":
                return {"mcp_servers": {"oksoko": {"command": "/bin/echo", "args": ["mcp-serve"]}}}
            return real_read(path, **kwargs)
        with patch.object(native_context, "_stamp", side_effect=stamp), patch.object(
            native_context, "_read_settings", side_effect=read
        ):
            with self.assertRaises(ProviderContextError):
                self.capture(project=self.project)
        self.write_user_entry(["mcp-serve", "--multi-project", "--allow-write"])
        with self.assertRaises(ProviderContextError):
            self.capture(project=self.project)

    def test_codex_exec_disables_all_user_mcp_servers(self):
        argv = CodexAdapter().build_command(RunRequest("hello", self.project))
        self.assertEqual(argv[1:5], ["exec", "-c", "mcp_servers={}", "--json"])


if __name__ == "__main__":
    unittest.main()
