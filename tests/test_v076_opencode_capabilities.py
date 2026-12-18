"""Offline P01 regressions: OpenCode `run --pure` isolation preflight before any inference launch."""

from __future__ import annotations

import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from oksoko.adapters import OpenCodeAccess, OpenCodeAdapter, RunRequest
from oksoko.adapters.base import curated_prelaunch_diagnostic
from oksoko.adapters.opencode import (
    _CAPABILITY_PROBE_TIMEOUT_SECONDS,
    OpenCodeRunCapabilities,
    _capabilities_from_help,
    probe_run_capabilities,
)
from oksoko.models import ErrorKind, PermissionScope
from oksoko.runner import ProcessResult

FREE = "opencode/alpha-free"
OTHER = "opencode/beta-free"
PAID = "opencode/premium"
PROBE = "oksoko.adapters.opencode.run_probe_cmd"
CAPS = "oksoko.adapters.opencode.probe_run_capabilities"

# Layout of real yargs `opencode run --help` output, including wrapped option rows.
_OPTIONS = (
    "  -h, --help        show help                                              [boolean]\n"
    "  -v, --version     show version number                                    [boolean]\n"
    "      --print-logs  print logs to stderr                                   [boolean]\n"
    "      --log-level   log level   [string] [choices: \"DEBUG\", \"INFO\", \"WARN\", \"ERROR\"]\n"
    "      --command     the command to run, use message for args                [string]\n"
    "  -c, --continue    continue the last session                              [boolean]\n"
    "  -s, --session     session id to continue                                  [string]\n"
    "      --share       share the session                                      [boolean]\n"
    "  -m, --model       model to use in the format of provider/model            [string]\n"
    "      --agent       agent to use                                            [string]\n"
    "      --format      format: default (formatted) or json (raw JSON events)\n"
    "                             [string] [choices: \"default\", \"json\"] [default: \"default\"]\n"
    "  -f, --file        file(s) to attach to message                             [array]\n"
    "      --title       title for the session (uses truncated prompt if no value provided)\n"
    "                                                                             [string]\n"
    "      --attach      attach to a running opencode server (e.g., http://localhost:4096)\n"
    "                                                                             [string]\n"
    "      --port        port for the local server (defaults to random port if no value\n"
    "                    provided)                                                [number]\n"
)
_HEADER = (
    "opencode run [message..]\n\nrun opencode with a message\n\n"
    "Positionals:\n  message  message to send                                  [array] [default: []]\n\nOptions:\n"
)
HELP_1X = _HEADER + _OPTIONS + "      --pure        run without external plugins                           [boolean]\n"
HELP_2X = _HEADER + _OPTIONS + "      --standalone  run without loading project configuration (unlike --pure) [boolean]\n"


def fake_cli(version: str, help_text: str, models: str = FREE + "\n" + OTHER + "\n" + PAID):
    calls: list[tuple[list[str], dict]] = []

    def run(argv, **kwargs):
        calls.append((list(argv), kwargs))
        args = argv[1:]
        if args == ["--version"]:
            return 0, version, ""
        if args == ["run", "--help"]:
            return 0, help_text, ""
        if args == ["models"]:
            return 0, models, ""
        return 2, "", "unexpected probe"

    return run, calls


class OpenCodeBinaryTests(unittest.TestCase):
    def test_macos_diagnostic_preserves_isolation(self):
        with patch("oksoko.adapters.opencode.get_platform", return_value=Mock(os_family="macos")):
            for version in ("2.4.6", "2.5.1"):
                caps = _capabilities_from_help(version, 0, HELP_2X)
                self.assertFalse(caps.compatible)
                for label in ("macOS", "Linux Bubblewrap", "opencode_binary", "1.19.6"):
                    self.assertIn(label, caps.reason)
            self.assertTrue(_capabilities_from_help("1.19.6", 0, HELP_1X).compatible)

    def test_absolute_pin_survives_config_reload_and_missing_binary(self):
        from oksoko.config import GlobalConfig, resolve_paths, save_global_config
        from oksoko.core import OksokoEngine

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        paths = resolve_paths(root / "state")
        paths.ensure_all()
        binary = root / "separate cli"
        binary.touch(mode=0o700)
        pin = GlobalConfig.from_dict({"opencode_binary": str(binary)})
        save_global_config(paths, pin)
        engine = OksokoEngine(paths=paths)
        adapter = engine.registry.get("opencode")
        self.assertEqual(adapter._find_binary(), str(binary))
        with patch("oksoko.adapters.base.BaseAdapter._find_binary", return_value="other-cli"):
            binary.unlink()
            engine.registry.discover_optional_clis()
            self.assertIsNone(adapter._find_binary())
            with patch(PROBE) as probe:
                self.assertFalse(adapter.discover().installed)
                probe.assert_not_called()
            save_global_config(paths, GlobalConfig())
            engine.refresh_config()
            self.assertEqual(adapter._find_binary(), "other-cli")
            save_global_config(paths, pin)
            engine.refresh_config()
            self.assertIsNone(adapter._find_binary())

    def test_panel_fallback_honors_missing_pin_and_reports_macos(self):
        from oksoko.config import GlobalConfig
        from oksoko.web import _PanelHandler

        engine = Mock()
        engine.registry.get.return_value = None
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        config = GlobalConfig(opencode_binary=str(root / "missing"))
        with (
            patch("oksoko.web.load_global_config", return_value=config),
            patch("oksoko.web.get_platform", return_value=Mock(os_family="macos")),
            patch("oksoko.adapters.base.BaseAdapter._find_binary") as search,
            patch(PROBE) as probe,
        ):
            status = _PanelHandler._opencode_model_status(engine, "default")
            self.assertTrue(status["macos"])
            self.assertFalse(status["free_available"])
            search.assert_not_called()
            probe.assert_not_called()

    def test_bad_configured_path_is_rejected(self):
        from oksoko.config import GlobalConfig

        for value in ("", False, 1, "relative/opencode", "/bin/x\x00y"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "opencode_binary"):
                GlobalConfig.from_dict({"opencode_binary": value})


class HelpParsingTests(unittest.TestCase):
    def test_real_25_flags_layout_is_diagnostic_only(self):
        help_text = """DESCRIPTION
  Run OpenCode with a message

USAGE
  opencode run [flags] [<message...>]

FLAGS
  --model, -m string   Model
  --agent string       Agent
  --format choice      Format
  --standalone         Run standalone
"""
        caps = _capabilities_from_help("2.5.1", 0, help_text)
        self.assertEqual(caps.status, "incompatible")
        self.assertTrue(caps.standalone_listed)
        for other in (help_text.replace("opencode run", "opencode attach"), help_text + "  --pure   Future flag"):
            self.assertEqual(_capabilities_from_help("2.5.1", 0, other).status, "unverified")

    def test_1x_help_listing_pure_and_launch_options_is_compatible(self):
        caps = _capabilities_from_help("1.19.6", 0, HELP_1X)
        self.assertTrue(caps.compatible)
        self.assertEqual((caps.status, caps.version, caps.standalone_listed), ("compatible", "1.19.6", False))

    def test_2x_help_without_pure_is_incompatible_and_standalone_is_not_equivalent(self):
        caps = _capabilities_from_help("2.5.1", 0, HELP_2X)
        self.assertFalse(caps.compatible)
        self.assertEqual(caps.status, "incompatible")
        self.assertTrue(caps.standalone_listed)
        self.assertIn("OpenCode 2.5.1", caps.reason)
        self.assertIn("run --pure", caps.reason)
        self.assertIn("1.19.6", caps.reason)
        self.assertIn("--standalone is not treated as an equivalent", caps.reason)
        unknown = _capabilities_from_help(None, 0, HELP_2X.replace("--standalone", "--quiet"))
        self.assertEqual(unknown.status, "incompatible")
        self.assertIn("This OpenCode version", unknown.reason)
        self.assertNotIn("standalone", unknown.reason)

    def test_pure_counts_only_as_a_listed_option(self):
        for text in (
            _HEADER + _OPTIONS + "      --no-pure     keep plugins                                           [boolean]\n",
            _HEADER + _OPTIONS + "      --purely      something else                                         [boolean]\n",
            _HEADER + _OPTIONS + "      --quiet       quieter than --pure                                    [boolean]\n",
            _HEADER + _OPTIONS + "  Examples: opencode run --pure hello\n",
        ):
            with self.subTest(text=text.splitlines()[-1]):
                self.assertEqual(_capabilities_from_help("2.5.1", 0, text).status, "incompatible")

    def test_unreadable_help_is_unverified_not_compatible(self):
        cases = (
            (1, HELP_1X),  # ShowHelp with a failed exit is never evidence.
            (0, ""),
            (0, FREE + "\n" + OTHER),
            (0, "error: unknown command run"),
            (0, HELP_1X.replace("      --agent", "      --agentx")),
            (0, HELP_1X.replace("  -m, --model", "  -m, --models")),
        )
        for code, text in cases:
            with self.subTest(code=code, text=text[:40]):
                caps = _capabilities_from_help("1.19.6", code, text)
                self.assertEqual(caps.status, "unverified")
                self.assertFalse(caps.compatible)
                self.assertIn("could not be verified", caps.reason)


ATTACH_HELP = (
    "opencode attach <url>\n\nattach to a running opencode server\n\n"
    "Positionals:\n  url  http://localhost:4096                                       [string] [required]\n\n"
    "Options:\n" + _OPTIONS + "      --pure_value  unrelated value                                         [string]\n"
)


class RunHelpRecognitionTests(unittest.TestCase):
    """P1: only exact option tokens in the Options section of recognized `run` help count."""

    def test_unrelated_command_help_is_never_proof_of_isolation(self):
        for text in (
            ATTACH_HELP,
            ATTACH_HELP.replace("--pure_value", "--pure      "),
            HELP_1X.replace("opencode run [message..]", "opencode attach <url>"),
            HELP_1X.replace("opencode run [message..]", "opencode [command]"),
            "warning: update available\n" + HELP_1X,  # The usage header must come first.
            HELP_1X.replace("Options:\n", "Flags:\n"),
        ):
            with self.subTest(text=text.splitlines()[0]):
                caps = _capabilities_from_help("1.19.6", 0, text)
                self.assertEqual(caps.status, "unverified")
                self.assertFalse(caps.compatible)
                self.assertIn("could not be verified", caps.reason)

    def test_pure_must_be_an_exact_option_token(self):
        for row in (
            "      --pure_value  unrelated value                                         [string]\n",
            "      --pure=yes    unrelated value                                         [string]\n",
            "      --pure,       malformed row                                         [boolean]\n",
            "      --pure.x      unrelated value                                         [string]\n",
            "      -p--pure      malformed row                                         [boolean]\n",
            "      run --pure    usage text inside the options section\n",
        ):
            with self.subTest(row=row.strip()):
                caps = _capabilities_from_help("1.19.6", 0, _HEADER + _OPTIONS + row)
                self.assertEqual(caps.status, "incompatible")

    def test_pure_outside_the_options_section_does_not_count(self):
        pure = "      --pure        run without external plugins                           [boolean]\n"
        for text in (
            _HEADER.replace("Positionals:\n", "Positionals:\n" + pure) + _OPTIONS,
            _HEADER + _OPTIONS + "\nExamples:\n" + pure,
            _HEADER + _OPTIONS + "\nDeprecated:\n" + pure,
            _HEADER + _OPTIONS + "\nSee https://opencode.ai/docs\n" + pure,
        ):
            with self.subTest(tail=text.splitlines()[-2]):
                self.assertEqual(_capabilities_from_help("1.19.6", 0, text).status, "incompatible")

    def test_realistic_1x_help_variants_stay_compatible(self):
        for text in (
            HELP_1X,
            HELP_1X.replace("\n", "\r\n"),
            HELP_1X.replace("opencode run [message..]", "opencode run"),
            "\n\n" + HELP_1X,
            HELP_1X.replace("      --pure        run", "  -p, --pure        run"),
            HELP_1X + "\nExamples:\n  opencode run --pure hello\n",
        ):
            with self.subTest(text=repr(text[:30])):
                self.assertEqual(_capabilities_from_help("1.19.6", 0, text).status, "compatible")

    def test_probe_reads_stdout_help_and_never_mixes_in_stderr(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        binary = str(root / "opencode")
        pure = "      --pure        run without external plugins                           [boolean]\n"

        def cli(stdout: str, stderr: str):
            def run(argv, **kwargs):
                return (0, "1.19.6", "") if argv[1:] == ["--version"] else (0, stdout, stderr)
            return run

        cases = (
            (HELP_2X, pure, "incompatible"),       # A stray stderr row never adds --pure.
            ("", HELP_1X, "compatible"),           # Help on stderr only is still read.
            ("", ATTACH_HELP, "unverified"),
        )
        for stdout, stderr, expected in cases:
            with self.subTest(expected=expected), patch(PROBE, side_effect=cli(stdout, stderr)):
                self.assertEqual(probe_run_capabilities(binary).status, expected)

    def test_attach_help_never_permits_launch(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"HOME": str(root), "PATH": os.defpath}, clear=True))
        binary = root / "opencode"
        binary.write_text("#!/bin/sh\nexit 1\n")
        binary.chmod(0o700)
        adapter = OpenCodeAdapter()
        self.enterContext(patch.object(adapter, "_find_binary", return_value=str(binary)))
        tree = root / "worktree"
        tree.mkdir()
        runner = Mock()
        run, calls = fake_cli("1.19.6", ATTACH_HELP)
        with patch(PROBE, side_effect=run):
            result = adapter.execute(RunRequest("Review", tree, isolated_worktree=tree), runner)
        self.assertFalse(result.ok)
        self.assertEqual(result.raw_metadata["prelaunch_reason"], "metadata_probe_failed")
        runner.run.assert_not_called()
        self.assertNotIn(["models"], [argv[1:] for argv, _ in calls])


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.binary = str(self.root / "opencode")

    def test_probe_runs_only_version_and_run_help_in_a_neutral_bounded_directory(self):
        run, calls = fake_cli("opencode 2.5.1", HELP_2X)
        seen_dirs = []

        def record(argv, **kwargs):
            seen_dirs.append((kwargs["cwd"], kwargs["cwd"].is_dir(), any(kwargs["cwd"].iterdir())))
            return run(argv, **kwargs)

        with patch(PROBE, side_effect=record):
            caps = probe_run_capabilities(self.binary, timeout=7)
        self.assertEqual(caps.status, "incompatible")
        self.assertEqual(caps.version, "2.5.1")
        self.assertEqual([argv for argv, _ in calls], [[self.binary, "--version"], [self.binary, "run", "--help"]])
        for argv, kwargs in calls:
            self.assertNotIn("--model", argv)
            self.assertNotIn("--pure", argv)
            self.assertTrue(kwargs["raise_on_timeout"])
            self.assertLessEqual(kwargs["timeout"], 7)
            self.assertLessEqual(kwargs["max_output_bytes"], 65_536)
            env = kwargs["context"].env
            self.assertEqual(env["HOME"], str(kwargs["cwd"]))
            self.assertEqual(env["OPENCODE_CONFIG_PROJECT_DISABLE"], "1")
            self.assertFalse(any(key.startswith("XDG_") for key in env))
        self.assertLessEqual(calls[0][1]["timeout"], 5)
        self.assertEqual(len({cwd for cwd, _, _ in seen_dirs}), 1)
        self.assertTrue(all(is_dir and not populated for _, is_dir, populated in seen_dirs))
        self.assertFalse(seen_dirs[0][0].exists())
        self.assertFalse(seen_dirs[0][0].is_relative_to(self.root))

    def test_version_forms_and_unparseable_versions(self):
        for output, expected in (("1.19.6", "1.19.6"), ("v2.5.1", "2.5.1"), ("opencode 2.5.1-beta.2", "2.5.1-beta.2"),
                                 ("", None), ("1.19", None), ("1.19.6\n2.5.1", None), (FREE, None)):
            run, _ = fake_cli(output, HELP_1X)
            with self.subTest(output=output), patch(PROBE, side_effect=run):
                caps = probe_run_capabilities(self.binary)
                self.assertEqual((caps.status, caps.version), ("compatible", expected))

    def test_timeouts_and_launch_errors_are_unverified(self):
        for effect in (TimeoutError("slow"), OSError("missing")):
            with self.subTest(effect=type(effect).__name__), patch(PROBE, side_effect=effect):
                caps = probe_run_capabilities(self.binary)
                self.assertEqual(caps.status, "unverified")
        with patch(PROBE, side_effect=TimeoutError("slow")):
            self.assertIn("timed out", probe_run_capabilities(self.binary).reason)

    def test_one_deadline_bounds_both_commands(self):
        run, calls = fake_cli("1.19.6", HELP_1X)
        clock = iter((100.0, 100.0, 104.0))
        with patch(PROBE, side_effect=run), patch("oksoko.adapters.opencode._monotonic", side_effect=lambda: next(clock)):
            caps = probe_run_capabilities(self.binary, timeout=4)
        self.assertEqual(caps.status, "unverified")
        self.assertIn("timed out", caps.reason)
        self.assertEqual([argv[1:] for argv, _ in calls], [["--version"]])
        self.assertEqual(calls[0][1]["timeout"], 4)
        with patch(PROBE) as probe:
            self.assertEqual(probe_run_capabilities(self.binary, timeout=0).status, "unverified")
        probe.assert_not_called()


class AdapterPreflightTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root), "PATH": os.defpath}, clear=True))
        self.binary = self.root / ("opencode.exe" if os.name == "nt" else "opencode")
        self.binary.write_text("#!/bin/sh\nexit 1\n")
        self.binary.chmod(0o700)
        self.tree = self.root / "worktree"
        self.tree.mkdir()
        self.adapter = OpenCodeAdapter()
        self.enterContext(patch.object(self.adapter, "_find_binary", return_value=str(self.binary)))
        self.request = RunRequest("Review", self.tree, isolated_worktree=self.tree)
        self.runner = Mock()
        self.runner.run.side_effect = self.run_cli

    @staticmethod
    def run_cli(argv, *, launch_check, **kwargs):
        launch_check()
        return ProcessResult(0, '{"result":"ok"}', "", False, False, 0, 1)

    def execute(self, cli, request=None):
        with patch(PROBE, side_effect=cli):
            return self.adapter.execute(request or self.request, self.runner)

    def test_v251_private_server_uses_isolated_catalog_and_worker(self):
        help_text = """DESCRIPTION
  Run OpenCode with a message
USAGE
  opencode run [flags] [<message...>]
FLAGS
  --model, -m string   Model
  --agent string       Agent
  --format choice      Format
GLOBAL FLAGS
  --standalone      Run with a private server instead of the background service
"""
        with patch("oksoko.adapters.opencode.get_platform", return_value=Mock(os_family="macos")):
            for version in ("2.4.6", "2.5.1"):
                self.assertTrue(_capabilities_from_help(version, 0, help_text, seatbelt=True).sandboxed_v2)
                self.assertFalse(_capabilities_from_help(version, 0, help_text).compatible)
                self.assertFalse(_capabilities_from_help(version, 0, HELP_2X, seatbelt=True).compatible)
            self.assertFalse(_capabilities_from_help("2.5.2", 0, help_text, seatbelt=True).compatible)
        verify = "oksoko.adapters.opencode.ProcessRunner.verify_readonly_sandbox"
        with patch(verify, side_effect=ValueError("unavailable")):
            self.assertFalse(_capabilities_from_help("2.5.1", 0, help_text).compatible)
        with patch(verify, return_value="/usr/bin/bwrap"), patch(
            "oksoko.adapters.opencode.get_platform", return_value=Mock(os_family="linux"),
        ):
            for version, text in (("2.5.2", help_text), (None, help_text), ("2.5.1", help_text.replace(
                    "--standalone", "--standalone-other")), ("2.5.1", help_text.replace("--model", "--other"))):
                self.assertFalse(_capabilities_from_help(version, 0, text).compatible)
            run, calls = fake_cli("opencode v2.5.1", help_text)
            catalogs = []

            def cli(argv, **kwargs):
                if argv[0] == "/usr/bin/bwrap":
                    catalogs.append(argv)
                    return 0, FREE + "\n" + PAID, ""
                return run(argv, **kwargs)

            with patch(PROBE, side_effect=cli):
                self.assertEqual(self.adapter.discover_free_models(), (FREE,))
            for scope in (PermissionScope.READ_ONLY, PermissionScope.WORKSPACE_WRITE):
                request = replace(self.request, permission_scope=scope, model=FREE, prompt="--auto")
                result = self.execute(cli, request)
                self.assertTrue(result.ok, result.error_message)
                argv = self.runner.run.call_args.args[0]
                self.assertEqual(argv[-4:], ["--model", FREE, "--", "--auto"])
                self.assertNotIn("--pure", argv)
                self.assertIn("--standalone", argv)
                self.assertEqual(argv[argv.index("/work") - 2:argv.index("/work")],
                                 ["--bind" if scope == PermissionScope.WORKSPACE_WRITE else "--ro-bind", str(self.tree)])
                self.assertEqual("--agent" in argv, scope == PermissionScope.READ_ONLY)
                for command in (argv, catalogs[-1]):
                    self.assertEqual(command[0], "/usr/bin/bwrap")
                    self.assertIn("--clearenv", command)
                    self.assertIn("--unshare-pid", command)
                    for key, expected in (("HOME", "/tmp/home"), ("OPENCODE_CONFIG_PROJECT_DISABLE", "1"),
                                          ("OPENCODE_DISABLE_CLAUDE_CODE", "1")):
                        self.assertEqual(command[command.index(key) + 1], expected)
            self.assertEqual(len(catalogs), 3)
            for catalog in catalogs:
                self.assertEqual(catalog[-3:], ["/cli/opencode", "models", "--standalone"])
                self.assertNotIn("/work", catalog)
            self.runner.reset_mock()
            self.assertFalse(self.execute(cli, replace(self.request, model=PAID)).ok)
            self.assertFalse(self.execute(cli, replace(self.request, permission_scope=PermissionScope.WORKSPACE_WRITE,
                                                       model=FREE, isolated_worktree=None)).ok)
            with patch(verify, side_effect=ValueError("removed")):
                self.assertFalse(self.execute(cli).ok)
            self.runner.run.assert_not_called()

    def test_incompatible_cli_is_rejected_before_catalog_session_probe_or_launch(self):
        run, calls = fake_cli("2.5.1", HELP_2X)
        for scope in PermissionScope:
            with self.subTest(scope=scope):
                model = FREE if scope == PermissionScope.WORKSPACE_WRITE else None
                result = self.execute(run, replace(self.request, permission_scope=scope, model=model))
                self.assertFalse(result.ok)
                self.assertEqual(result.error_kind, ErrorKind.PROCESS_ERROR)
                self.assertEqual(result.returncode, -1)
                self.assertIn("2.5.1", result.error_message)
                self.assertIn("run --pure", result.error_message)
                self.assertEqual(
                    (result.raw_metadata["prelaunch_phase"], result.raw_metadata["prelaunch_reason"]),
                    ("isolation", "isolation_required"),
                )
                self.assertTrue(result.raw_metadata["admission_denied"])
                self.assertNotIn("opencode_retryable_model_error", result.raw_metadata)
        self.assertIsNotNone(curated_prelaunch_diagnostic("isolation", "isolation_required"))
        self.runner.run.assert_not_called()
        self.assertNotIn(["models"], [argv[1:] for argv, _ in calls])
        # The definitive answer is cached for the unchanged executable.
        self.assertEqual([argv[1:] for argv, _ in calls], [["--version"], ["run", "--help"]])

    def test_unverified_preflight_is_rejected_and_retried_on_the_next_attempt(self):
        def broken(argv, **kwargs):
            if argv[1:] == ["models"]:
                return 0, FREE, ""
            raise TimeoutError("slow")

        result = self.execute(broken)
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, ErrorKind.PROCESS_ERROR)
        self.assertEqual(
            (result.raw_metadata["prelaunch_phase"], result.raw_metadata["prelaunch_reason"]),
            ("version_probe", "metadata_probe_failed"),
        )
        self.assertIsNotNone(curated_prelaunch_diagnostic("version_probe", "metadata_probe_failed"))
        self.runner.run.assert_not_called()
        run, calls = fake_cli("1.19.6", HELP_1X)
        self.assertTrue(self.execute(run).ok)
        self.assertEqual([argv[1:] for argv, _ in calls], [["--version"], ["run", "--help"], ["models"]])

    def test_compatible_cli_keeps_pure_free_model_pin_and_never_uses_standalone(self):
        both = HELP_2X + "      --pure        run without external plugins                           [boolean]\n"
        for version, help_text in (("1.19.6", HELP_1X), ("2.9.0", both)):
            adapter = OpenCodeAdapter()
            self.adapter = adapter
            run, calls = fake_cli(version, help_text)
            with self.subTest(version=version), patch.object(adapter, "_find_binary", return_value=str(self.binary)):
                result = self.execute(run)
                self.assertTrue(result.ok, result.error_message)
                argv = self.runner.run.call_args.args[0]
                self.assertEqual(argv, [str(self.binary), "run", "--agent", "plan", "--pure", "--format", "json",
                                        "--model", FREE, "--", "Review"])
                self.assertNotIn("--standalone", argv)
                self.assertEqual(result.raw_metadata["opencode_model"], FREE)
                denied = self.execute(run, replace(self.request, model=PAID))
                self.assertEqual(denied.error_kind, ErrorKind.PAID_API)
                write = replace(self.request, permission_scope=PermissionScope.WORKSPACE_WRITE, model=OTHER)
                self.assertTrue(self.execute(run, write).ok)
                self.assertEqual(self.runner.run.call_args.args[0][1:4], ["run", "--pure", "--format"])
                self.assertEqual([argv[1:] for argv, _ in calls].count(["run", "--help"]), 1)

    @unittest.skipUnless(os.name == "posix", "POSIX executable symlinks")
    def test_retargeted_link_cannot_mix_cli_metadata_or_redirect_launch(self):
        alias = self.root / "alias"
        alias.symlink_to(self.binary)
        other = self.root / "other"
        other.touch()
        run, calls = fake_cli("1.19.6", HELP_1X)

        def switch(argv, **kwargs):
            alias.unlink()
            alias.symlink_to(other if argv[1:] == ["--version"] else self.binary)
            return run(argv, **kwargs)

        with patch(PROBE, side_effect=switch):
            self.assertTrue(probe_run_capabilities(str(alias)).compatible)
        self.assertEqual([argv[0] for argv, _ in calls], [str(self.binary)] * 2)
        calls.clear()
        with patch.object(self.adapter, "_find_binary", return_value=str(alias)):
            self.assertTrue(self.execute(switch).ok)
        self.assertEqual([argv[0] for argv, _ in calls], [str(self.binary)] * 3)
        self.assertEqual(self.runner.run.call_args.args[0][0], str(self.binary))

    def test_replacement_during_preflight_never_reaches_catalog(self):
        def swap(*args, **kwargs):
            self.binary.write_text("replacement binary")
            return OpenCodeRunCapabilities("compatible", "1.19.6")

        with patch(CAPS, side_effect=swap), patch(PROBE) as probe:
            result = self.adapter.execute(self.request, self.runner)
        self.assertFalse(result.ok)
        self.runner.run.assert_not_called()
        probe.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "Linux sandbox path layout")
    def test_nested_worker_mounts_worktree_and_keeps_relative_directory(self):
        subdir = self.tree / "packages" / "app"
        subdir.mkdir(parents=True)
        request = replace(self.request, binary_path=str(self.binary), working_dir=subdir, model=FREE,
                          permission_scope=PermissionScope.WORKSPACE_WRITE)
        with (
            patch("oksoko.adapters.opencode.get_platform", return_value=Mock(os_family="linux")),
            patch("oksoko.adapters.opencode.ProcessRunner.verify_readonly_sandbox", return_value="/usr/bin/bwrap"),
        ):
            argv = self.adapter.build_command(request, sandboxed_v2=True)
            self.assertEqual(argv[argv.index("--bind") + 1:argv.index("--bind") + 3], [str(self.tree), "/work"])
            self.assertEqual(argv[argv.index("--chdir") + 1], "/work/packages/app")
            with self.assertRaises(ValueError):
                self.adapter.build_command(replace(request, working_dir=self.root), sandboxed_v2=True)

    @unittest.skipUnless(os.name == "posix", "Requires POSIX directory modes")
    def test_macos_launch_requires_private_home_and_pinned_workspace(self):
        private = self.root / "private"
        private.mkdir(mode=0o700)
        subdir = self.tree / "nested"
        subdir.mkdir()
        request = replace(self.request, binary_path=str(self.binary), working_dir=subdir, model=FREE,
                          permission_scope=PermissionScope.WORKSPACE_WRITE)
        with patch("oksoko.adapters.opencode.get_platform", return_value=Mock(os_family="macos")):
            with self.assertRaises(ValueError):
                self.adapter.build_command(request, sandboxed_v2=True)
            with patch("oksoko.adapters.opencode_macos.os.access", return_value=False), self.assertRaises(OSError):
                self.adapter.build_command(request, sandboxed_v2=True, private_home=private)
            with patch("oksoko.adapters.opencode_macos.os.access", return_value=True):
                for unsafe in (self.tree, self.root):
                    with self.assertRaises(ValueError):
                        self.adapter.build_command(request, sandboxed_v2=True, private_home=unsafe)
                argv = self.adapter.build_command(request, sandboxed_v2=True, private_home=private)
                self.assertIn("WORK=" + str(self.tree), argv)
                self.assertIn("HOME=" + str(private), argv)
                self.assertIn("/usr/bin/sandbox-exec", argv)
                self.assertIn("--standalone", argv)
                self.assertNotIn("--pure", argv)
                with self.assertRaises(ValueError):
                    self.adapter.build_command(replace(request, working_dir=self.root), sandboxed_v2=True,
                                               private_home=private)

    def test_replaced_executable_is_probed_again(self):
        run, calls = fake_cli("1.19.6", HELP_1X)
        self.assertTrue(self.execute(run).ok)
        self.binary.write_text("#!/bin/sh\n# upgraded\nexit 1\n")
        upgraded, upgraded_calls = fake_cli("2.5.1", HELP_2X)
        result = self.execute(upgraded)
        self.assertEqual(result.raw_metadata.get("prelaunch_reason"), "isolation_required")
        self.assertEqual([argv[1:] for argv, _ in upgraded_calls], [["--version"], ["run", "--help"]])
        self.assertEqual(self.runner.run.call_count, 1)

    def test_expired_identity_cannot_authorize_a_cache_hit(self):
        now = [0.0]
        def identity(binary):
            now[0] += 2
            return ("fixture",)
        self.adapter._capability_cache[("fixture",)] = (0.0, OpenCodeRunCapabilities("compatible"))
        with patch("oksoko.adapters.opencode._monotonic", side_effect=lambda: now[0]), \
                patch.object(self.adapter, "_binary_identity", side_effect=identity), patch(PROBE) as probe:
            self.assertFalse(self.adapter.run_capabilities(str(self.binary), timeout=1).compatible)
            self.assertEqual(self.adapter.verified_free_models(timeout=1), (None, ()))
        probe.assert_not_called()

    def test_cache_contention_respects_timeout(self):
        with self.adapter._capability_lock, patch(PROBE) as probe:
            self.assertFalse(self.adapter.run_capabilities(str(self.binary), timeout=0.01).compatible)
        probe.assert_not_called()

    def test_executable_identity_lookup_spends_probe_budget(self):
        clock = [10.0]
        def slow_identity(binary):
            clock[0] += 2
            return ("fixture",)
        with patch("oksoko.adapters.opencode._monotonic", side_effect=lambda: clock[0]), \
                patch.object(self.adapter, "_binary_identity", side_effect=slow_identity), \
                patch(PROBE, return_value=(0, "1.19.6", "")) as probe:
            self.adapter.run_capabilities(str(self.binary), timeout=3)
        self.assertEqual(probe.call_args_list[0].kwargs["timeout"], 1)

    def test_discovery_catalog_uses_only_remaining_attempt_budget(self):
        for elapsed in (4, 5):
            with self.subTest(elapsed=elapsed), patch(
                "oksoko.adapters.opencode._monotonic", side_effect=[0, elapsed, elapsed]
            ), patch.object(self.adapter, "run_capabilities", return_value=OpenCodeRunCapabilities("compatible")), \
                    patch.object(self.adapter, "_free_models", return_value=(FREE,)) as catalog:
                result = self.adapter._discover(str(self.binary), self.tree, {}, probe_timeout=5)
                if elapsed == 4:
                    catalog.assert_called_once_with(str(self.binary), timeout=1, deadline=5, sandboxed_v2=False)
                    self.assertTrue(result.healthy)
                else:
                    catalog.assert_not_called()
                    self.assertFalse(result.healthy)

    def test_discovery_rejects_catalog_returning_after_deadline(self):
        with patch("oksoko.adapters.opencode._monotonic", side_effect=[0, 1, 31]), \
                patch.object(self.adapter, "run_capabilities", return_value=OpenCodeRunCapabilities("compatible")), \
                patch.object(self.adapter, "_free_models", return_value=(FREE,)):
            result = self.adapter._discover(str(self.binary), self.tree, {}, probe_timeout=30)
        self.assertFalse(result.healthy)
        self.assertFalse(result.authenticated)
        self.assertFalse(result.free_models)

    def test_probe_timeout_never_exceeds_the_attempt_budget(self):
        seen = []

        def caps(binary, *, timeout, deadline):
            seen.append(timeout)
            return OpenCodeRunCapabilities("compatible", "1.19.6")

        run, _ = fake_cli("1.19.6", HELP_1X)
        with patch(CAPS, side_effect=caps):
            self.assertTrue(self.execute(run, replace(self.request, timeout_seconds=3)).ok)
            self.adapter = OpenCodeAdapter()
            with patch.object(self.adapter, "_find_binary", return_value=str(self.binary)):
                self.assertTrue(self.execute(run).ok)
        self.assertLessEqual(seen[0], 3)
        self.assertLessEqual(seen[1], _CAPABILITY_PROBE_TIMEOUT_SECONDS)

    def test_discovery_reports_incompatibility_without_listing_models(self):
        run, calls = fake_cli("2.5.1", HELP_2X)
        with patch(PROBE, side_effect=run):
            discovery = self.adapter.discover_for(self.tree)
        self.assertFalse(discovery.healthy)
        self.assertTrue(discovery.installed)
        self.assertEqual(discovery.version, "2.5.1")
        self.assertIn("run --pure", discovery.notes)
        self.assertEqual(discovery.free_models, ())
        self.assertNotIn(["models"], [argv[1:] for argv, _ in calls])

    def test_api_key_environment_blocks_before_any_probe(self):
        with patch.dict(os.environ, {"OPENCODE_API_KEY": "blocked"}), patch(PROBE) as probe, patch(CAPS) as caps:
            result = self.adapter.execute(self.request, self.runner)
        self.assertEqual(result.error_kind, ErrorKind.PAID_API)
        probe.assert_not_called()
        caps.assert_not_called()
        self.runner.run.assert_not_called()

    def test_host_session_probe_path_is_also_gated(self):
        access = Mock(return_value=OpenCodeAccess(
            authenticated=True, billing_mode="free", overage_enabled=False, account_id="acct", version="2.5.1"))
        adapter = OpenCodeAdapter(access_probe=access)
        self.adapter = adapter
        run, _ = fake_cli("2.5.1", HELP_2X)
        with patch.object(adapter, "_find_binary", return_value=str(self.binary)):
            result = self.execute(run, replace(self.request, model="custom/model"))
        self.assertEqual(result.raw_metadata.get("prelaunch_reason"), "isolation_required")
        access.assert_not_called()
        self.runner.run.assert_not_called()

    def test_missing_executable_identity_is_unverified(self):
        with patch(CAPS) as caps:
            result = self.adapter.run_capabilities(str(self.root / "absent"))
        self.assertEqual(result.status, "unverified")
        caps.assert_not_called()


class CatalogGateTests(unittest.TestCase):
    """P2: every live catalog read, including the Panel path, needs a compatible preflight."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root), "PATH": os.defpath}, clear=True))
        self.binary = self.root / ("opencode.exe" if os.name == "nt" else "opencode")
        self.binary.write_text("#!/bin/sh\nexit 1\n")
        self.binary.chmod(0o700)
        self.adapter = self.new_adapter()

    def new_adapter(self) -> OpenCodeAdapter:
        adapter = OpenCodeAdapter()
        self.enterContext(patch.object(adapter, "_find_binary", return_value=str(self.binary)))
        return adapter

    def test_direct_catalog_read_refuses_incompatible_or_unrecognized_cli(self):
        for help_text in (HELP_2X, ATTACH_HELP):
            adapter = self.new_adapter()
            run, calls = fake_cli("2.5.1", help_text)
            with self.subTest(header=help_text.splitlines()[0]), patch(PROBE, side_effect=run):
                self.assertEqual(adapter.discover_free_models(), ())
                self.assertEqual(adapter.verified_free_models(), (None, ()))
                with self.assertRaisesRegex(ValueError, "listed free model"):
                    adapter.validate_model_selection(FREE, None)
                self.assertNotIn(["models"], [argv[1:] for argv, _ in calls])

    def test_unverified_preflight_lists_no_models(self):
        def broken(argv, **kwargs):
            if argv[1:] == ["models"]:
                return 0, FREE, ""
            raise TimeoutError("slow")

        with patch(PROBE, side_effect=broken) as probe:
            self.assertEqual(self.adapter.discover_free_models(), ())
        self.assertNotIn(["models"], [call.args[0][1:] for call in probe.call_args_list])

    def test_compatible_cli_lists_models_bound_to_its_identity(self):
        run, calls = fake_cli("1.19.6", HELP_1X)
        with patch(PROBE, side_effect=run):
            identity, models = self.adapter.verified_free_models()
            self.assertEqual(self.adapter.discover_free_models(), (FREE, OTHER))
        self.assertEqual(models, (FREE, OTHER))
        self.assertIsNotNone(identity)
        self.assertEqual(identity, self.adapter.executable_identity())
        self.assertEqual([argv[1:] for argv, _ in calls].count(["run", "--help"]), 1)

    def test_executable_replaced_during_catalog_read_is_not_trusted(self):
        run, _ = fake_cli("1.19.6", HELP_1X)

        def swap(argv, **kwargs):
            if argv[1:] == ["models"]:
                self.binary.write_text("#!/bin/sh\n# replaced during the catalog read\nexit 1\n")
            return run(argv, **kwargs)

        with patch(PROBE, side_effect=swap):
            self.assertEqual(self.adapter.verified_free_models(), (None, ()))

    def test_preflight_and_catalog_share_the_caller_deadline(self):
        seen: dict[str, float] = {}

        def caps(binary, *, timeout, deadline):
            seen["caps"] = timeout
            return OpenCodeRunCapabilities("compatible", "1.19.6")

        def catalog(argv, **kwargs):
            seen["models"] = kwargs["timeout"]
            return 0, FREE, ""

        with patch(CAPS, side_effect=caps), patch(PROBE, side_effect=catalog):
            self.assertEqual(self.adapter.discover_free_models(timeout=2.0), (FREE,))
        self.assertLessEqual(seen["caps"], 2.0)
        self.assertLessEqual(seen["models"], 2.0)

    def test_api_key_environment_blocks_catalog_before_any_probe(self):
        with patch.dict(os.environ, {"OPENCODE_API_KEY": "blocked"}), patch(PROBE) as probe, patch(CAPS) as caps:
            self.assertEqual(self.adapter.verified_free_models(), (None, ()))
        probe.assert_not_called()
        caps.assert_not_called()

    def panel_status(self, *, fresh: bool = False) -> dict:
        from oksoko.web import _PanelHandler

        engine = Mock()
        engine.registry.get.return_value = self.adapter
        return _PanelHandler._opencode_model_status(engine, FREE, fresh=fresh)

    def test_panel_never_advertises_a_model_that_execution_refuses(self):
        run, calls = fake_cli("2.5.1", HELP_2X)
        with patch(PROBE, side_effect=run):
            status = self.panel_status(fresh=True)
        self.assertEqual((status["pin_available"], status["free_available"], status["free_models"]), (False, False, []))
        self.assertNotIn(["models"], [argv[1:] for argv, _ in calls])

    def test_panel_expires_cached_pin_during_identity_lookup(self):
        self.adapter._panel_free_models_cache = (30.0, ("same",), (FREE,))
        with patch("oksoko.web.time") as clock, \
                patch.object(self.adapter, "executable_identity", return_value=("same",)), \
                patch.object(self.adapter, "verified_free_models", return_value=(("same",), (FREE,))) as refresh:
            clock.monotonic.side_effect = [29.0, 31.0]
            self.assertFalse(self.panel_status()["pin_available"])
            refresh.assert_not_called()
            clock.monotonic.side_effect = [29.0, 30.5, 31.2]
            self.assertFalse(self.panel_status()["pin_available"])
            refresh.assert_called_once_with(timeout=0.5)

    def test_panel_cache_cannot_bypass_api_key_gate(self):
        run, _ = fake_cli("1.19.6", HELP_1X)
        with patch(PROBE, side_effect=run):
            self.assertTrue(self.panel_status()["free_available"])
        with patch.dict(os.environ, {"OPENCODE_API_KEY": "blocked"}), patch(PROBE) as probe:
            self.assertFalse(self.panel_status()["free_available"])
            probe.assert_not_called()

    def test_panel_cache_is_keyed_to_the_verified_executable(self):
        run, calls = fake_cli("1.19.6", HELP_1X)
        with patch(PROBE, side_effect=run):
            first = self.panel_status()
            second = self.panel_status()
        self.assertTrue(first["pin_available"])
        self.assertEqual(first, second)
        self.assertEqual([argv[1:] for argv, _ in calls].count(["models"]), 1)
        # An upgrade to a CLI without --pure invalidates the cached catalog immediately.
        self.binary.write_text("#!/bin/sh\n# upgraded\nexit 1\n")
        upgraded, upgraded_calls = fake_cli("2.5.1", HELP_2X)
        with patch(PROBE, side_effect=upgraded):
            after = self.panel_status()
        self.assertEqual((after["pin_available"], after["free_available"]), (False, False))
        self.assertEqual([argv[1:] for argv, _ in upgraded_calls], [["--version"], ["run", "--help"]])


@unittest.skipUnless(os.name == "posix", "POSIX executable fixture")
class ScriptedCliTests(unittest.TestCase):
    """Run real fixture executables through the real probe primitive. No provider or network is used."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root), "PATH": os.defpath}, clear=True))
        self.tree = self.root / "worktree"
        self.tree.mkdir()
        self.log = self.root / "invocations.log"
        self.binary = self.root / "bin" / "opencode"
        self.binary.parent.mkdir()
        self.adapter = OpenCodeAdapter()
        self.enterContext(patch.object(self.adapter, "_find_binary", return_value=str(self.binary)))
        self.runner = Mock()
        self.runner.run.side_effect = AdapterPreflightTests.run_cli

    def install(self, version: str, help_text: str) -> None:
        help_file = self.root / f"help-{version}.txt"
        help_file.write_text(help_text)
        # Like 2.5.1, an unknown `run` option prints help and fails (ShowHelp) instead of running.
        pure_check = "" if "--pure " in help_text else (
            'for arg in "$@"; do [ "$arg" = --pure ] && { cat "%s" >&2; exit 1; }; done\n' % help_file)
        self.binary.write_text(
            "#!/bin/sh\n"
            f"printf '%s|%s\\n' \"$PWD\" \"$*\" >> '{self.log}'\n"
            f"case \"$1\" in\n"
            f"  --version) printf '%s\\n' '{version}' ;;\n"
            f"  models) printf '%s\\n' '{FREE}' '{PAID}' ;;\n"
            f"  run) if [ \"$2\" = --help ]; then cat '{help_file}'; exit 0; fi\n"
            f"       {pure_check}       printf 'launched\\n' >> '{self.log}'; exit 1 ;;\n"
            "  *) exit 2 ;;\n"
            "esac\n"
        )
        self.binary.chmod(0o700)

    def invocations(self) -> list[tuple[str, str]]:
        if not self.log.exists():
            return []
        return [tuple(line.split("|", 1)) for line in self.log.read_text().splitlines() if "|" in line]

    def test_installed_2x_cli_is_rejected_before_any_inference(self):
        self.install("2.5.1", HELP_2X)
        result = self.adapter.execute(RunRequest("Review", self.tree), self.runner)
        self.assertFalse(result.ok)
        self.assertEqual(result.raw_metadata["prelaunch_reason"], "isolation_required")
        self.assertIn("2.5.1", result.error_message)
        self.runner.run.assert_not_called()
        calls = self.invocations()
        self.assertEqual([args for _, args in calls], ["--version", "run --help"])
        self.assertTrue(all(Path(cwd) != self.tree and not Path(cwd).is_relative_to(self.root) for cwd, _ in calls))
        self.assertNotIn("launched", self.log.read_text())

    def test_installed_1x_cli_passes_preflight_and_pins_a_free_model(self):
        self.install("1.19.6", HELP_1X)
        result = self.adapter.execute(RunRequest("Review", self.tree), self.runner)
        self.assertTrue(result.ok, result.error_message)
        self.assertEqual(result.raw_metadata["opencode_model"], FREE)
        argv = self.runner.run.call_args.args[0]
        self.assertEqual(argv[argv.index("--model") + 1], FREE)
        self.assertIn("--pure", argv)
        self.assertEqual([args for _, args in self.invocations()], ["--version", "run --help", "models"])
        self.assertTrue(self.adapter.discover_for(self.tree).healthy)
        self.assertEqual([args for _, args in self.invocations()].count("run --help"), 1)


if __name__ == "__main__":
    unittest.main()
