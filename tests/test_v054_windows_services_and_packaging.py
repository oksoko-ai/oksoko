"""Offline tests for current-user Task Scheduler and Windows install packaging."""

import os
import re
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from importlib import resources
from pathlib import Path, PureWindowsPath
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

from oksoko import windows_services as services
from oksoko.ui.assets import ASSET_PATHS

ROOT = Path(__file__).resolve().parents[1]
SID = "S-1-5-21-123-456-789-1001"
EXE = PureWindowsPath(r"C:\Program Files\Oksoko\panel.exe")
CMD = PureWindowsPath(r"C:\Users\Sample User\Oksoko\bot.cmd")
CMD_EXE = PureWindowsPath(r"C:\Windows\System32\cmd.exe")
DEFINITION = PureWindowsPath(r"C:\Users\Sample User\task.xml")
NS = {"": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
LOGO_ASSET = "assets/oksoko-symbol-transparent.png"
FAVICON_ASSET = "assets/favicon.ico"
APPLE_TOUCH_ASSET = "assets/apple-touch-icon.png"
SKILL_ASSET = "assets/skills/oksoko/SKILL.md"
PUBLIC_ASSETS = {
    Path(LOGO_ASSET), Path(FAVICON_ASSET), Path(APPLE_TOUCH_ASSET), Path(SKILL_ASSET),
    *(Path("ui/static", relative) for relative, _ in ASSET_PATHS.values()),
}
MISSING = 0x80070002
NOT_RUNNING = 0x8004130B


def completed(code=0, stdout=b"", stderr=b""):
    return subprocess.CompletedProcess([], code, stdout, stderr)


class WindowsArgvTests(unittest.TestCase):
    def test_exact_argv_for_both_services(self):
        for service, name in (("panel", "OksokoPanel"), ("bot", "OksokoTelegramBot")):
            with self.subTest(service=service):
                for operation, argv, options in (
                    ("/Create", services.build_create_task_argv(service, DEFINITION), ["/XML", str(DEFINITION)]),
                    ("/Query", services.build_query_task_argv(service), ["/FO", "CSV", "/NH"]),
                    ("/Run", services.build_run_task_argv(service), []),
                    ("/End", services.build_end_task_argv(service), []),
                    ("/Delete", services.build_delete_task_argv(service), ["/F"]),
                ):
                    self.assertEqual(argv, ["schtasks.exe", operation, "/TN", f"\\{name}", *options, "/HRESULT"])

    def test_all_builders_reject_non_service_task_names(self):
        for name in ("", "PANEL", "OksokoPanel", r"\OksokoPanel", "*", "bot /F", "panel\n", "panel&whoami"):
            for builder in (
                lambda service: services.build_create_task_argv(service, DEFINITION),
                services.build_query_task_argv, services.build_run_task_argv,
                services.build_end_task_argv, services.build_delete_task_argv,
            ):
                with self.subTest(name=name, builder=builder), self.assertRaises(ValueError):
                    builder(name)

    def test_rejects_unsafe_executable_and_definition_paths(self):
        for suffix, builder in (
            (".exe", lambda path: services.build_task_xml("panel", path, SID)),
            (".xml", lambda path: services.build_create_task_argv("panel", path)),
        ):
            for char in '"<>|&^%!()*?;`$\t\r\n\x00\x1f\x7f\x85':
                with self.subTest(suffix=suffix, char=char), self.assertRaisesRegex(ValueError, "Unsafe"):
                    builder(f"C:\\task{char}name{suffix}")
            for path in (
                f"task{suffix}", f"C:task{suffix}", f"\\task{suffix}",
                f"\\\\host\\share\\task{suffix}", f"\\\\?\\C:\\task{suffix}",
                f"C:\\folder\\..\\task{suffix}", f"C:\\task{suffix}:stream",
                f"C:\\NUL{suffix}", f"C:\\task{suffix}\\", r"C:\task.ps1",
            ):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    builder(path)
        for principal in ("SYSTEM", "S-1-5-18", "S-1-5-19", "S-1-5-20"):
            with self.assertRaises(ValueError):
                services.build_task_xml("panel", EXE, principal)
        with self.assertRaises(ValueError):
            services.build_task_xml("bot", CMD, SID, command_processor=EXE)

    def test_limited_user_logon_definition_has_no_credentials_or_timeout(self):
        xml = services.build_task_xml("panel", EXE, SID)
        task = ET.fromstring(xml)
        self.assertEqual(task.findtext("RegistrationInfo/URI", namespaces=NS), r"\OksokoPanel")
        self.assertEqual(task.findtext("Triggers/LogonTrigger/UserId", namespaces=NS), SID)
        for tag, value in (("UserId", SID), ("LogonType", "InteractiveToken"), ("RunLevel", "LeastPrivilege")):
            self.assertEqual(task.findtext(f"Principals/Principal/{tag}", namespaces=NS), value)
        self.assertEqual(task.findtext("Settings/AllowStartOnDemand", namespaces=NS), "true")
        self.assertEqual(task.findtext("Settings/MultipleInstancesPolicy", namespaces=NS), "IgnoreNew")
        self.assertEqual(task.findtext("Settings/ExecutionTimeLimit", namespaces=NS), "PT0S")
        self.assertEqual(task.findtext("Actions/Exec/Command", namespaces=NS), str(EXE))
        self.assertIsNone(task.find("Actions/Exec/Arguments", NS))
        self.assertNotIn("Password", xml.decode("utf-16"))

    def test_cmd_wrapper_is_one_quoted_action_and_supports_on_demand(self):
        task = ET.fromstring(services.build_task_xml(
            "bot", CMD, SID, on_logon=False, command_processor=CMD_EXE,
        ))
        self.assertIsNone(task.find("Triggers", NS))
        self.assertEqual(task.findtext("Actions/Exec/Command", namespaces=NS), str(CMD_EXE))
        self.assertEqual(task.findtext("Actions/Exec/Arguments", namespaces=NS), f'/d /v:off /s /c ""{CMD}""')


class WindowsServiceTests(unittest.TestCase):
    def setUp(self):
        self.defn = services.build_task_xml("panel", EXE, SID)
        self.owned = completed(stdout=self.defn)

    def test_install_imports_ephemeral_xml_and_does_not_force_replacement(self):
        paths = []

        def run(argv, **options):
            self.assertEqual(argv[0], "schtasks.exe")
            self.assertEqual(options, {
                "shell": False, "stdin": subprocess.DEVNULL, "capture_output": True, "timeout": 30, "check": False,
            })
            if argv[1] == "/Query":
                return completed(MISSING - 2**32)
            self.assertEqual(argv[1], "/Create")
            self.assertNotIn("/F", argv)
            xml = Path(argv[argv.index("/XML") + 1])
            paths.append(xml)
            self.assertEqual(xml.read_bytes(), self.defn)
            self.assertNotIn(str(EXE), argv)
            return completed()

        self.assertTrue(services.install_service("panel", EXE, runner=run, user_sid=SID))
        self.assertEqual(len(paths), 1)
        self.assertFalse(paths[0].exists())

    def test_repeat_install_is_idempotent_and_different_definition_requires_removal(self):
        runner = Mock(return_value=self.owned)
        self.assertFalse(services.install_service("panel", EXE, runner=runner, user_sid=SID))
        with self.assertRaisesRegex(services.WindowsServiceError, "Remove the existing"):
            services.install_service("panel", EXE, on_logon=False, runner=runner, user_sid=SID)
        self.assertEqual([call.args[0][1] for call in runner.call_args_list], ["/Query", "/Query"])

    def test_start_stop_and_uninstall_verify_ownership_before_mutation(self):
        runner = Mock(side_effect=[
            self.owned, completed(), self.owned, completed(NOT_RUNNING),
            self.owned, completed(), completed(), completed(MISSING),
        ])
        services.start_service("panel", runner=runner, user_sid=SID)
        services.stop_service("panel", runner=runner, user_sid=SID)
        self.assertTrue(services.uninstall_service("panel", runner=runner, user_sid=SID))
        self.assertFalse(services.uninstall_service("panel", runner=runner, user_sid=SID))
        self.assertEqual([call.args[0][1] for call in runner.call_args_list],
                         ["/Query", "/Run", "/Query", "/End", "/Query", "/End", "/Delete", "/Query"])

    def test_foreign_task_is_preserved(self):
        unverified = (
            self.defn.decode("utf-16").replace(SID, SID + "9").encode("utf-16"),
            self.defn.decode("utf-16").replace("LeastPrivilege", "HighestAvailable").encode("utf-16"),
            self.defn.decode("utf-16").replace("Oksoko managed background service", "Other task").encode("utf-16"),
        )
        for output in unverified:
            runner = Mock(return_value=completed(stdout=output))
            for operation in (services.start_service, services.stop_service, services.uninstall_service):
                with self.assertRaisesRegex(services.WindowsServiceError, "unverified"):
                    operation("panel", runner=runner, user_sid=SID)
                self.assertEqual(runner.call_args.args[0][1], "/Query")

    def test_scheduler_errors_do_not_disclose_native_diagnostics(self):
        runner = Mock(return_value=completed(0x80070005, stderr=b"fixture diagnostic with sensitive material"))
        with self.assertRaisesRegex(services.WindowsServiceError, r"^schtasks\.exe /Query failed \(0x80070005\)\.$"):
            services.service_status("panel", runner=runner, user_sid=SID)
        self.assertEqual(runner.call_count, 1)
        runner = Mock(side_effect=FileNotFoundError("fixture sensitive detail"))
        with self.assertRaisesRegex(services.WindowsServiceError, r"^Could not execute schtasks\.exe /Query\.$"):
            services.start_service("panel", runner=runner, user_sid=SID)

    def test_all_operations_fail_closed_off_windows_and_with_missing_native_schtasks(self):
        operations = (
            lambda: services.install_service("panel", EXE), lambda: services.uninstall_service("panel"),
            lambda: services.start_service("panel"), lambda: services.stop_service("panel"),
            lambda: services.service_status("panel"),
        )
        with patch.object(services.subprocess, "run") as run:
            with patch.object(services.sys, "platform", "linux"):
                for operation in operations:
                    with self.assertRaisesRegex(services.WindowsServiceError, "native Windows"):
                        operation()
            with tempfile.TemporaryDirectory() as directory:
                with (
                    patch.object(services.sys, "platform", "win32"),
                    patch.object(services, "_system_directory", return_value=Path(directory)),
                ):
                    for operation in operations:
                        with self.assertRaisesRegex(services.WindowsServiceError, "schtasks.exe is unavailable"):
                            operation()
            run.assert_not_called()

    def test_status_parses_csv_and_preserves_unknown_or_missing(self):
        for field, expected in (("Running", "running"), ("Ready", "ready"), ("Disabled", "disabled"),
                                ("Queued", "queued"), ("Bereit", "unknown")):
            csv_row = f'"\\OksokoPanel","Nov 5, 2026","{field}"\r\n'
            runner = Mock(side_effect=[
                completed(stdout=self.defn.decode("utf-16").encode("utf-8")),
                completed(stdout=csv_row.encode("utf-16")),
            ])
            self.assertEqual(services.service_status("panel", runner=runner, user_sid=SID), expected)
            self.assertEqual(runner.call_args.args[0], services.build_query_task_argv("panel"))
        for invalid in (
            "", '"\\Wrong","N/A","Running"', '"\\OksokoPanel","N/A","Running',
            '"\\OksokoPanel","Running"', '"\\OksokoPanel","N/A","Ready"\n"\\OksokoPanel","N/A","Running"',
        ):
            self.assertEqual(services.parse_task_status("panel", invalid), "unknown")
        for responses in ([completed(MISSING)], [self.owned, completed(MISSING)]):
            self.assertEqual(services.service_status("panel", runner=Mock(side_effect=responses), user_sid=SID),
                             "missing")

    def test_source_entry_points_use_existing_cli_without_credentials(self):
        with patch("oksoko.cli.main", return_value=0) as main:
            self.assertEqual(services._run_source_service("panel"), 0)
            main.assert_called_once_with(["web"])
            main.reset_mock()
            self.assertEqual(services._run_source_service("bot"), 0)
            main.assert_called_once_with(["bot", "run"])


class DistributionTests(unittest.TestCase):
    def test_build_metadata_and_explicit_package_assets(self):
        with (ROOT / "pyproject.toml").open("rb") as file:
            metadata = tomllib.load(file)
        project = metadata["project"]
        self.assertIn("Operating System :: Microsoft :: Windows", project["classifiers"])
        self.assertEqual(project["dependencies"], [])
        self.assertEqual(project["requires-python"], ">=3.11")
        self.assertTrue((ROOT / project["readme"]).is_file())
        self.assertTrue((ROOT / "LICENSE").is_file())
        self.assertEqual(project["scripts"]["oksoko"], "oksoko.cli:main")
        self.assertEqual(metadata["build-system"]["build-backend"], "setuptools.build_meta")
        packaging = metadata["tool"]["setuptools"]
        self.assertFalse(packaging["include-package-data"])
        self.assertFalse(packaging["packages"]["find"]["namespaces"])
        self.assertEqual(packaging["package-data"], {"oksoko": [
            LOGO_ASSET, FAVICON_ASSET, APPLE_TOUCH_ASSET, SKILL_ASSET, "ui/static/*.html", "ui/static/css/*.css",
            "ui/static/js/*.js", "ui/static/js/views/*.js", "ui/static/js/components/*.js",
        ]})
        package = ROOT / "src" / "oksoko"
        self.assertEqual({
            path.relative_to(package)
            for pattern in packaging["package-data"]["oksoko"]
            for path in package.glob(pattern) if path.is_file()
        }, PUBLIC_ASSETS)
        logo = resources.files("oksoko").joinpath(*LOGO_ASSET.split("/")).read_bytes()
        self.assertTrue(logo.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_package_tree_has_no_private_files(self):
        package = ROOT / "src" / "oksoko"
        for path in package.rglob("*"):
            relative = path.relative_to(package)
            if "__pycache__" in relative.parts:
                continue
            self.assertFalse(path.is_symlink(), relative)
            self.assertFalse(any(part.startswith(".") for part in relative.parts), relative)
            if path.is_file():
                self.assertTrue(path.suffix == ".py" or relative in PUBLIC_ASSETS, relative)


class PowerShellTests(unittest.TestCase):
    def test_optional_services_and_python_are_wired_and_dry_run_is_read_only(self):
        install = (ROOT / "scripts" / "install.ps1").read_text(encoding="utf-8")
        uninstall = (ROOT / "scripts" / "uninstall.ps1").read_text(encoding="utf-8")
        helper = (ROOT / "scripts" / "windows-python.ps1").read_text(encoding="utf-8")
        self.assertIn("[switch]$InstallServices", install)
        self.assertIn("[switch]$InstallPython", install)
        self.assertIn("-InstallPython:$InstallPython", install)
        self.assertIn("[switch]$RemoveServices", uninstall)
        self.assertIn("$RemoveServices -and -not $DryRun", uninstall)
        self.assertIn("$DryRun -and -not $PurgeState", uninstall)
        for script in (install, uninstall):
            self.assertIn("'windows-python.ps1'", script)
            self.assertIn("-Services $services", script)
        self.assertIn("--source winget --scope user", helper)
        self.assertIn("InstallLauncherAllUsers=0", helper)
        self.assertIn("WinGet is unavailable", helper)
        self.assertIn("sys.version_info >= (3, 11)", helper)
        self.assertIn("current-user installation", helper)
        self.assertNotRegex(install + uninstall + helper, r"(?i)-Verb\s+RunAs|--scope\s+machine|Invoke-Expression")
        match = re.search(r"(?ms)^    \$entry = @'\n(.*?)^'@$", helper)
        self.assertIsNotNone(match)
        compile(match[1], "windows-python.ps1 embedded Python", "exec")
        self.assertLess(match[1].index("remove_source_services()"), match[1].index("run(sys.argv[2])"))
        self.assertGreater(match[1].index("install_source_services(Path"), match[1].index("run(sys.argv[2])"))

    def test_native_powershell_parser_when_available(self):
        executable = shutil.which("pwsh") or shutil.which("powershell")
        if executable is None:
            self.skipTest("PowerShell parser is unavailable")
        command = """
$files = 'install.ps1', 'uninstall.ps1', 'windows-python.ps1'
foreach ($file in $files) {
    $tokens = $errors = $null
    $path = Join-Path $env:OKSOKO_TEST_POWERSHELL_SCRIPTS $file
    $null = [System.Management.Automation.Language.Parser]::ParseFile($path, [ref]$tokens, [ref]$errors)
    if ($errors) {
        $errors | ForEach-Object { [Console]::Error.WriteLine($_.Message) }
        exit 1
    }
}
"""
        result = subprocess.run(
            [executable, "-NoProfile", "-NonInteractive", "-Command", command],
            env={**os.environ, "OKSOKO_TEST_POWERSHELL_SCRIPTS": str(ROOT / "scripts")},
            capture_output=True, text=True, timeout=30, shell=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
