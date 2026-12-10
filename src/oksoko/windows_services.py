"""Current-user Task Scheduler registration for the Oksoko panel and bot."""

from __future__ import annotations

import csv
import ctypes
import io
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
from ctypes import wintypes
from pathlib import Path, PureWindowsPath
from typing import Callable
from xml.etree import ElementTree as ET

from oksoko.platform import is_reserved_windows_name

_TASKS = {"panel": "OksokoPanel", "bot": "OksokoTelegramBot"}
_NAMESPACE = "http://schemas.microsoft.com/windows/2004/02/mit/task"
_NS = {"": _NAMESPACE}
_MARKER = "Oksoko managed background service"
_MISSING = 0x80070002  # HRESULT_FROM_WIN32(ERROR_FILE_NOT_FOUND)
_NOT_RUNNING = 0x8004130B  # SCHED_E_TASK_NOT_RUNNING
_STATES = {"ready", "running", "disabled", "queued"}
_SOURCE_ENTRY = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    "from oksoko.windows_services import _run_source_service; "
    "raise SystemExit(_run_source_service(sys.argv[2]))"
)

Runner = Callable[..., subprocess.CompletedProcess[bytes]]


class WindowsServiceError(RuntimeError):
    """Task Scheduler is unavailable or refused the requested action."""


def _task_name(service: str) -> str:
    if not isinstance(service, str) or service not in _TASKS:
        raise ValueError("Windows service must be panel or bot.")
    return _TASKS[service]


def _windows_path(value: str | os.PathLike[str], *suffixes: str) -> PureWindowsPath:
    raw = os.fspath(value)
    forbidden = '"<>|&^%!()*?;`$'
    if (
        not isinstance(raw, str)
        or any(char in forbidden or unicodedata.category(char) in {"Cc", "Cs"} for char in raw)
    ):
        raise ValueError("Unsafe Windows service path.")
    path = PureWindowsPath(raw)
    if (
        not re.fullmatch(r"[A-Za-z]:", path.drive)
        or not path.is_absolute()
        or any(part.endswith((".", " ")) or ":" in part or part in {".", ".."}
               or is_reserved_windows_name(part) for part in re.split(r"[\\/]", raw[3:]) if part)
        or (suffixes and (path.suffix.lower() not in suffixes or raw.endswith(("\\", "/"))))
    ):
        raise ValueError("Expected an absolute local Windows service path with the required extension.")
    return path


def _argv(operation: str, service: str, *options: str) -> list[str]:
    return ["schtasks.exe", operation, "/TN", f"\\{_task_name(service)}", *options, "/HRESULT"]


def build_create_task_argv(service: str, xml_path: str | os.PathLike[str]) -> list[str]:
    """Import a task definition produced by this module without forcing replacement."""
    return _argv("/Create", service, "/XML", str(_windows_path(xml_path, ".xml")))


def build_query_task_argv(service: str) -> list[str]:
    return _argv("/Query", service, "/FO", "CSV", "/NH")


def build_run_task_argv(service: str) -> list[str]:
    return _argv("/Run", service)


def build_end_task_argv(service: str) -> list[str]:
    return _argv("/End", service)


def build_delete_task_argv(service: str) -> list[str]:
    return _argv("/Delete", service, "/F")


def _definition(service: str, user_sid: str, command: PureWindowsPath,
                arguments: str, *, on_logon: bool) -> bytes:
    name = _task_name(service)
    if (
        not isinstance(user_sid, str)
        or not re.fullmatch(r"S-1-(?:[0-9]{1,15}-){1,15}[0-9]{1,10}", user_sid)
        or user_sid in {"S-1-5-18", "S-1-5-19", "S-1-5-20"}
    ):
        raise ValueError("Expected a Windows user SID.")
    task = ET.Element("Task", {"version": "1.2", "xmlns": _NAMESPACE})
    registration = ET.SubElement(task, "RegistrationInfo")
    ET.SubElement(registration, "Description").text = f"{_MARKER} {name}"
    ET.SubElement(registration, "URI").text = f"\\{name}"
    if on_logon:
        triggers = ET.SubElement(task, "Triggers")
        trigger = ET.SubElement(triggers, "LogonTrigger")
        ET.SubElement(trigger, "UserId").text = user_sid
    principals = ET.SubElement(task, "Principals")
    principal = ET.SubElement(principals, "Principal", id="CurrentUser")
    for tag, value in (("UserId", user_sid), ("LogonType", "InteractiveToken"), ("RunLevel", "LeastPrivilege")):
        ET.SubElement(principal, tag).text = value
    settings = ET.SubElement(task, "Settings")
    for tag, value in (
        ("MultipleInstancesPolicy", "IgnoreNew"),
        ("DisallowStartIfOnBatteries", "false"),
        ("StopIfGoingOnBatteries", "false"),
        ("AllowStartOnDemand", "true"),
        ("ExecutionTimeLimit", "PT0S"),
    ):
        ET.SubElement(settings, tag).text = value
    actions = ET.SubElement(task, "Actions", Context="CurrentUser")
    action = ET.SubElement(actions, "Exec")
    ET.SubElement(action, "Command").text = str(command)
    if arguments:
        ET.SubElement(action, "Arguments").text = arguments
    return ET.tostring(task, encoding="utf-16", xml_declaration=True)


def build_task_xml(
    service: str, executable: str | os.PathLike[str], user_sid: str, *,
    on_logon: bool = True, command_processor: str | os.PathLike[str] | None = None,
) -> bytes:
    """Build a limited interactive task for a local .exe or a trusted .cmd wrapper."""
    command = _windows_path(executable, ".cmd", ".exe")
    arguments = ""
    if command.suffix.lower() == ".cmd":
        if command_processor is None:
            raise ValueError("A cmd.exe path is required for a .cmd service wrapper.")
        arguments = f'/d /v:off /s /c ""{command}""'
        command = _windows_path(command_processor, ".exe")
        if command.name.lower() != "cmd.exe":
            raise ValueError("The Windows command processor must be cmd.exe.")
    return _definition(service, user_sid, command, arguments, on_logon=on_logon)


def _system_directory() -> Path:
    from oksoko._windows import kernel

    buffer = ctypes.create_unicode_buffer(32768)
    size = kernel("GetSystemDirectoryW", wintypes.UINT, wintypes.LPWSTR, wintypes.UINT)(buffer, len(buffer))
    if not 0 < size < len(buffer):
        raise WindowsServiceError("The Windows system directory is unavailable.")
    return Path(buffer.value)


def _current_user_sid() -> str:
    from oksoko._windows import _security_api, _trusted_sids, kernel

    with _trusted_sids() as (leaf_owners, _, _, _):
        sid = wintypes.LPWSTR()
        convert = _security_api(
            "ConvertSidToStringSidW", wintypes.BOOL, ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR),
        )
        if not convert(leaf_owners[0], ctypes.byref(sid)):
            raise WindowsServiceError("The current Windows user SID is unavailable.")
        try:
            return sid.value
        finally:
            kernel("LocalFree", ctypes.c_void_p, ctypes.c_void_p)(sid)


def _scheduler_text(output: bytes | str, encoding: str) -> str:
    if isinstance(output, str):
        return output.lstrip("\ufeff")
    if output.startswith((b"\xff\xfe", b"\xfe\xff")):
        return output.decode("utf-16")
    if output.startswith(b"<\x00") or output.startswith(b'"\x00'):
        return output.decode("utf-16-le")
    return output.decode(encoding)


class _Scheduler:
    def __init__(self, runner: Runner | None, user_sid: str | None):
        if runner is None:
            if sys.platform != "win32":
                raise WindowsServiceError("Windows background services require native Windows.")
            self.system = _system_directory()
            self.executable = self.system / "schtasks.exe"
            if not self.executable.is_file():
                raise WindowsServiceError("schtasks.exe is unavailable in the Windows system directory.")
            self.runner = subprocess.run
            self.sid = _current_user_sid()
            self.encoding = os.device_encoding(1) or "oem"
        else:
            self.system = PureWindowsPath(r"C:\Windows\System32")
            self.executable = "schtasks.exe"
            self.runner = runner
            self.sid = user_sid or "S-1-5-21-0-0-0-1000"
            self.encoding = "utf-8-sig"

    def call(self, argv: list[str], *, allowed: tuple[int, ...] = ()) -> subprocess.CompletedProcess[bytes]:
        try:
            result = self.runner(
                [str(self.executable), *argv[1:]], shell=False, stdin=subprocess.DEVNULL,
                capture_output=True, timeout=30, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            raise WindowsServiceError(f"Could not execute schtasks.exe {argv[1]}.") from None
        code = result.returncode & 0xFFFFFFFF
        if code != 0 and code not in allowed:
            # Scheduler diagnostics can contain arbitrary task arguments or paths.
            raise WindowsServiceError(f"schtasks.exe {argv[1]} failed (0x{code:08X}).")
        return result

    def owned_task(self, service: str) -> ET.Element | None:
        result = self.call(_argv("/Query", service, "/XML"), allowed=(_MISSING,))
        if result.returncode:
            return None
        try:
            # Redirected schtasks output can use the console code page even
            # when the exported XML declaration says UTF-16.
            task = ET.fromstring(_scheduler_text(result.stdout, self.encoding).strip())
        except (ET.ParseError, ValueError):
            raise WindowsServiceError("Task Scheduler returned an unreadable task definition.") from None
        fields = {
            "RegistrationInfo/Description": f"{_MARKER} {_task_name(service)}",
            "Principals/Principal/UserId": self.sid,
            "Principals/Principal/LogonType": "InteractiveToken",
        }
        run_level = task.findtext("Principals/Principal/RunLevel", default="LeastPrivilege", namespaces=_NS)
        if run_level != "LeastPrivilege" or any(
            task.findtext(field, namespaces=_NS) != expected for field, expected in fields.items()
        ):
            raise WindowsServiceError(f"Refusing to manage an unverified {_task_name(service)} task.")
        return task

    def install(self, service: str, definition: bytes) -> bool:
        existing = self.owned_task(service)
        if existing is not None:
            requested = ET.fromstring(definition)
            checked = (
                "Triggers/LogonTrigger/UserId", "Actions/Exec/Command", "Actions/Exec/Arguments",
            )
            if all(existing.findtext(field, default="", namespaces=_NS)
                   == requested.findtext(field, default="", namespaces=_NS) for field in checked):
                return False
            raise WindowsServiceError(f"Remove the existing {_task_name(service)} task before changing its definition.")
        with tempfile.TemporaryDirectory(prefix="oksoko-task-") as directory:
            xml = Path(directory) / "task.xml"
            xml.write_bytes(definition)
            # Use the same argv layout for native execution and offline injected runners.
            argv = _argv("/Create", service, "/XML", str(xml))
            if isinstance(self.executable, Path):
                argv = build_create_task_argv(service, xml)
            self.call(argv)
        return True


def install_service(service: str, executable: str | os.PathLike[str], *, on_logon: bool = True,
                    runner: Runner | None = None, user_sid: str | None = None) -> bool:
    """Register a local program, returning whether a new task was created."""
    _task_name(service)
    command = _windows_path(executable, ".cmd", ".exe")
    scheduler = _Scheduler(runner, user_sid)
    if runner is None and not Path(command).is_file():
        raise ValueError("The Windows service executable does not exist.")
    definition = build_task_xml(
        service, command, scheduler.sid, on_logon=on_logon,
        command_processor=scheduler.system / "cmd.exe",
    )
    return scheduler.install(service, definition)


def uninstall_service(service: str, *, runner: Runner | None = None, user_sid: str | None = None) -> bool:
    """Stop and remove the current user's verified task, if present."""
    _task_name(service)
    scheduler = _Scheduler(runner, user_sid)
    if scheduler.owned_task(service) is None:
        return False
    scheduler.call(build_end_task_argv(service), allowed=(_NOT_RUNNING, _MISSING))
    result = scheduler.call(build_delete_task_argv(service), allowed=(_MISSING,))
    return result.returncode == 0


def start_service(service: str, *, runner: Runner | None = None, user_sid: str | None = None) -> None:
    """Request an immediate run of the current user's verified task."""
    _task_name(service)
    scheduler = _Scheduler(runner, user_sid)
    if scheduler.owned_task(service) is None:
        raise WindowsServiceError(f"The {_task_name(service)} task is not installed.")
    scheduler.call(build_run_task_argv(service))


def stop_service(service: str, *, runner: Runner | None = None, user_sid: str | None = None) -> None:
    """Stop a running instance of the current user's verified task, if present."""
    _task_name(service)
    scheduler = _Scheduler(runner, user_sid)
    if scheduler.owned_task(service) is not None:
        scheduler.call(build_end_task_argv(service), allowed=(_NOT_RUNNING, _MISSING))


def parse_task_status(service: str, output: str) -> str:
    """Read the matching CSV row. Localized or unfamiliar states are unknown."""
    task_name = _task_name(service).casefold()
    try:
        matches = [
            row[2].strip().casefold() for row in csv.reader(io.StringIO(output.lstrip("\ufeff")), strict=True)
            if len(row) == 3 and row[0].lstrip("\\").casefold() == task_name
        ]
    except csv.Error:
        return "unknown"
    return matches[0] if len(matches) == 1 and matches[0] in _STATES else "unknown"


def service_status(service: str, *, runner: Runner | None = None, user_sid: str | None = None) -> str:
    """Return missing, ready, running, queued, disabled, or unknown."""
    _task_name(service)
    scheduler = _Scheduler(runner, user_sid)
    if scheduler.owned_task(service) is None:
        return "missing"
    result = scheduler.call(build_query_task_argv(service), allowed=(_MISSING,))
    if result.returncode:
        return "missing"
    try:
        output = _scheduler_text(result.stdout, scheduler.encoding)
    except UnicodeError:
        return "unknown"
    return parse_task_status(service, output)


def install_source_services(source: Path, services: tuple[str, ...] = tuple(_TASKS)) -> None:
    """Register the source installer's fixed service entry points (both by default)."""
    for service in services:
        _task_name(service)
    scheduler = _Scheduler(None, None)
    python = Path(sys.executable).resolve()
    pythonw = python.with_name("pythonw.exe")
    command = _windows_path(pythonw if pythonw.is_file() else python, ".exe")
    source_path = _windows_path(source.resolve())
    for service in services:
        arguments = subprocess.list2cmdline(["-I", "-B", "-c", _SOURCE_ENTRY, str(source_path), service])
        definition = _definition(service, scheduler.sid, command, arguments, on_logon=True)
        scheduler.install(service, definition)


def remove_source_services() -> None:
    for service in _TASKS:
        uninstall_service(service)


def _run_source_service(service: str) -> int:
    from oksoko.cli import main

    _task_name(service)
    return main(["web"] if service == "panel" else ["bot", "run"])
