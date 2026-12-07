"""User-local Windows source wrapper shared by the installer and updater."""

from __future__ import annotations

import os
import re
import stat
import sys
import tempfile
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath

from oksoko import _windows
from oksoko.platform import configured_xdg_path, find_executable_on_path, get_platform

WRAPPER = "oksoko.cmd"
WRAPPER_LIMIT = 16384
_MARKER = "rem OKSOKO-MANAGED-WRAPPER"
_COMMAND = re.compile(r'^"([^"]+)" -I -B -c "[^"]+" ([0-9a-f]+) "%~f0" %\* & .+$', re.MULTILINE)
_LAUNCHER = (
    "import sys; "
    "sys.version_info >= (3, 11) or sys.exit('Pinned Python is unsupported. Run install.ps1 again.'); "
    "sys.path.insert(0, bytes.fromhex(sys.argv.pop(1)).decode('utf-8')); sys.argv[0] = sys.argv.pop(1); "
    "from oksoko.cli import main; raise SystemExit(main())"
)


class WrapperChangedError(ValueError):
    """The live wrapper no longer matches the verified snapshot."""


def wrapper_contents(interpreter: PureWindowsPath, source: PureWindowsPath) -> bytes:
    binary = str(interpreter)
    for path in (interpreter, source):
        if not path.is_absolute() or any(char in str(path) for char in '"\r\n\0'):
            raise ValueError("The pinned Windows paths must be absolute and valid.")
    lines = ["@echo off", _MARKER, "setlocal EnableExtensions DisableDelayedExpansion"]
    finish = "call exit /b %%errorlevel%%"
    if not binary.isascii():
        # cmd reads batch files using the active code page. Keep these lines ASCII
        # and switch before reading the line containing the interpreter path.
        lines.extend((
            "set OKSOKO_CODEPAGE=",
            "for /f \"tokens=2 delims=:\" %%C in ('chcp') do set \"OKSOKO_CODEPAGE=%%C\"",
            "chcp 65001 >nul || exit /b 1",
            "goto launch",
            ":restore_codepage",
            "set \"OKSOKO_EXIT=%errorlevel%\"",
            "if defined OKSOKO_CODEPAGE chcp %OKSOKO_CODEPAGE% >nul",
            "exit /b %OKSOKO_EXIT%",
            ":launch",
        ))
        finish = "call :restore_codepage & call exit /b %%errorlevel%%"
    binary = binary.replace("%", "%%")
    pinned_source = str(source).encode("utf-8").hex()
    # Parse the exit together with the launch. An updater can replace this file
    # while Python runs, and cmd must not read a subsequent line from the new file.
    lines.append(f'"{binary}" -I -B -c "{_LAUNCHER}" {pinned_source} "%~f0" %* & {finish}')
    contents = ("\r\n".join(lines) + "\r\n").encode("utf-8")
    if len(contents) > WRAPPER_LIMIT or any(len(line) >= 8191 for line in lines):
        raise ValueError("The pinned Windows paths are too long for a command wrapper.")
    return contents


def wrapper_paths(contents: bytes) -> tuple[PureWindowsPath, PureWindowsPath]:
    command = _COMMAND.search(contents.decode("utf-8").replace("\r\n", "\n"))
    if command:
        interpreter = PureWindowsPath(command[1].replace("%%", "%"))
        source = PureWindowsPath(bytes.fromhex(command[2]).decode("utf-8"))
        if contents == wrapper_contents(interpreter, source):
            return interpreter, source
    raise ValueError("The file does not match an Oksoko Windows source wrapper.")


def wrapper_path(install_dir: Path | None = None) -> Path:
    if install_dir is not None:
        if not install_dir.is_absolute():
            raise ValueError("The Windows install directory must be absolute.")
        return install_dir / "bin" / WRAPPER
    local = configured_xdg_path(os.environ, "LOCALAPPDATA")
    if local is None:
        raise ValueError("LOCALAPPDATA must point to an absolute user-local directory.")
    return local / "oksoko" / "bin" / WRAPPER


def _is_wrapper_path(path: Path) -> bool:
    return path.is_absolute() and path.name.casefold() == WRAPPER and path.parent.name.casefold() == "bin"


def invoked_wrapper_path() -> Path | None:
    """Identify the wrapper path supplied by the running wrapper's launcher."""
    invoked = Path(sys.argv[0])
    return invoked if _is_wrapper_path(invoked) else None


def installed_wrapper_path() -> Path:
    """Locate a wrapper for callers that can run outside its launcher."""
    if invoked := invoked_wrapper_path():
        return invoked
    if configured := os.environ.get("OKSOKO_INSTALL_DIR"):
        return wrapper_path(Path(configured))
    if executable := find_executable_on_path(WRAPPER):
        candidate = Path(executable)
        if _is_wrapper_path(candidate):
            return candidate
    return wrapper_path()


def ensure_directory(path: Path) -> None:
    platform = get_platform()
    try:
        info = platform.lstat(path)
    except FileNotFoundError:
        if path.parent == path:
            raise
        ensure_directory(path.parent)
        with _windows._pinned_path(path.parent, private=False):
            path.mkdir(exist_ok=True)
        info = platform.lstat(path)
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Expected a Windows directory at {path}")
    platform.verified_acl(path)


@contextmanager
def directory_lock(wrapper: Path):
    # Keep the lock entry between invocations so install, update, and uninstall
    # always coordinate on the same file.
    with _windows._pinned_path(wrapper.parent):
        with _windows.state_lock(wrapper.parent / ".oksoko-wrapper.lock", exclusive=True):
            yield


def read_wrapper(wrapper: Path) -> tuple[bytes, os.stat_result] | None:
    platform = get_platform()
    try:
        info = platform.lstat(wrapper)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"Refusing to modify a linked or non-regular wrapper at {wrapper}")
    fd = platform.open_nofollow(wrapper, os.O_RDONLY)
    with os.fdopen(fd, "rb") as file:
        info = platform.lstat(wrapper)
        return file.read(WRAPPER_LIMIT + 1), info


def relaunch_command(wrapper: Path, argv: Sequence[str]) -> list[str]:
    """Read the verified wrapper and invoke its Python launcher without cmd.exe."""
    current = read_wrapper(wrapper)
    if current is None:
        raise FileNotFoundError(wrapper)
    interpreter, source = wrapper_paths(current[0])
    return [str(interpreter), "-I", "-B", "-c", _LAUNCHER, str(source).encode("utf-8").hex(), str(wrapper), *argv]


def check_wrapper(wrapper: Path, expected: tuple[bytes, os.stat_result] | None) -> None:
    current = read_wrapper(wrapper)
    if current is None and expected is None:
        return
    if current and expected:
        contents, info = current
        original, original_info = expected
        if (contents == original and os.path.samestat(info, original_info)
                and info.st_ctime_ns == original_info.st_ctime_ns):
            return
    raise WrapperChangedError("The installed wrapper changed. Retry through the current wrapper.")


def activate(wrapper: Path, contents: bytes, expected: tuple[bytes, os.stat_result] | None) -> None:
    fd, filename = tempfile.mkstemp(prefix=".oksoko-wrapper-", dir=wrapper.parent)
    temporary = Path(filename)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(contents)
            file.flush()
            os.fsync(file.fileno())
        get_platform().verified_acl(temporary)
        check_wrapper(wrapper, expected)
        _windows.move(temporary, wrapper, replace=expected is not None)
    finally:
        temporary.unlink(missing_ok=True)


def _owned_wrapper(wrapper: Path) -> tuple[bytes, os.stat_result] | None:
    try:
        current = read_wrapper(wrapper)
        if current is not None:
            wrapper_paths(current[0])
        return current
    except (OSError, ValueError) as exc:
        raise ValueError(f"Refusing to modify an unverified Oksoko wrapper at {wrapper}: {exc}") from exc


def run(action: str, *, install_dir: Path | None = None) -> None:
    from oksoko.config import resolve_paths
    from oksoko.state_ownership import preflight, purge_state

    wrapper = wrapper_path(install_dir)
    paths = resolve_paths()
    if action == "install":
        source = Path(__file__).resolve().parents[1]
        contents = wrapper_contents(PureWindowsPath(Path(sys.executable).resolve()), PureWindowsPath(source))
        _owned_wrapper(wrapper)
        ensure_directory(wrapper.parent)
        with directory_lock(wrapper):
            current = _owned_wrapper(wrapper)
            preflight(paths)
            for base in {paths.config_dir.parent, paths.data_dir.parent, paths.state_dir.parent}:
                ensure_directory(base)
            paths.ensure_all()
            if current is None or current[0] != contents:
                activate(wrapper, contents, current)
        print(f"Installed Oksoko wrapper at {wrapper}")
        return

    current = _owned_wrapper(wrapper)

    def uninstall() -> None:
        if action in ("purge", "dry-run"):
            dry_run = action == "dry-run"
            removed = purge_state(paths, dry_run=dry_run)
            for path in removed:
                print(f"{'Would remove' if dry_run else 'Removed'} {path}")
            if not removed:
                print("No Oksoko state to remove.")
            if dry_run:
                print(f"Wrapper unchanged during dry-run: {wrapper}")
                return
        if current is None:
            print(f"{wrapper} was not present (nothing to remove).")
        else:
            check_wrapper(wrapper, current)
            wrapper.unlink()
            print(f"Removed {wrapper}")

    if current is None and action == "uninstall":
        uninstall()
        return
    try:
        get_platform().lstat(wrapper.parent)
    except FileNotFoundError:
        uninstall()
    else:
        with directory_lock(wrapper):
            check_wrapper(wrapper, current)
            uninstall()
