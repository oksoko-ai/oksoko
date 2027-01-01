"""Verify and replace the installer-generated, user-local source launcher."""

from __future__ import annotations

import ast
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from oksoko import client_integrations, windows_install, windows_services
from oksoko.config import resolve_paths
from oksoko.platform import configured_xdg_path, find_executable_on_path, get_platform
from oksoko.updates import _REPOSITORY, UpdateError, parse_version, resolve_release

_GIT_URL = f"https://github.com/{_REPOSITORY}.git"
_OBJECT_ID = re.compile(r"[0-9a-f]{40}")
_WRAPPER = "oksoko"
_WRAPPER_LIMIT = 16384
_LAUNCHER = (
    "import sys; "
    "sys.version_info >= (3, 11) or sys.exit('Pinned Python is unsupported. Run install.sh again.'); "
    "sys.path.insert(0, sys.argv.pop(1)); sys.argv[0] = sys.argv.pop(1); "
    "from oksoko.cli import main; raise SystemExit(main())"
)
_MANUAL = "Use the original installation method to update this Oksoko installation."
_NO_GIT = "Install system Git before applying an Oksoko update."
_SERVICE = "Service-managed Oksoko requires an update through its service deployment procedure."
_WINDOWS_SERVICE = (
    "Task Scheduler starts the Oksoko Panel or bot from this source, or could not be checked. An in-place update "
    "would leave them on the old version. Run scripts\\uninstall.ps1 -RemoveServices from this source and then the "
    "installer of the new release. Your data stays."
)


@dataclass(frozen=True)
class _Installation:
    home: Path
    wrapper: Path
    interpreter: Path
    source: Path
    contents: bytes
    wrapper_stat: os.stat_result
    windows: bool = False
    desktop_data: str | None = None


def _checked_desktop_data(value: object) -> str:
    if not isinstance(value, str) or not Path(value).is_absolute() or any(c in value for c in "\n\r\0"):
        raise UpdateError("The source wrapper contains an invalid foreground desktop data path.")
    return value


def _wrapper_contents(interpreter: Path, source: Path, *, desktop_data: str | None = None) -> bytes:
    # Match the complete source wrapper produced by scripts/install.sh.
    binary = shlex.quote(str(interpreter))
    lines = [
        "#!/bin/sh",
        "# OKSOKO-MANAGED-WRAPPER",
        f"if [ ! -x {binary} ]; then",
        "  printf '%s\\n' 'Pinned Python is unavailable. Run install.sh again.' >&2",
        "  exit 127",
        "fi",
        f'exec {binary} -I -B -c {shlex.quote(_LAUNCHER)} {shlex.quote(str(source))} "$0" "$@"',
    ]
    if desktop_data is not None:
        lines.insert(2, "# OKSOKO-DESKTOP-DATA=" + json.dumps(_checked_desktop_data(desktop_data)))
    return ("\n".join(lines) + "\n").encode("utf-8")


_UNSAFE = "The source wrapper or update storage has unsafe ownership or permissions."


class UnsafeDirectoryError(UpdateError):
    """An installation directory that its owner must repair before an in-place update."""


class _MissingGitError(UpdateError):
    """The source updater needs system Git."""


class _ActivationRefused(UpdateError):
    """Activation stopped before replacing the wrapper."""


def _owned_directory(info: os.stat_result, *, private: bool = False) -> None:
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & (0o077 if private else 0o022):
        raise UnsafeDirectoryError(_UNSAFE + permission_hint())


def permission_hint(depth: int | None = None) -> str:
    """Name the directories that other accounts own or can write to, and how to close them.

    ``depth`` limits it to the first directories on the way to the wrapper.
    """
    commands, foreign = [], []
    for name, unsafe, change in (
        ("~", 0o022, "go-w"), ("~/.local", 0o022, "go-w"), ("~/.local/bin", 0o022, "go-w"),
        ("~/.local/share", 0o022, "go-w"), ("~/.local/share/oksoko-updates", 0o077, "go-rwx"),
    )[:depth]:
        try:
            info = (Path.home().resolve() / name.removeprefix("~").removeprefix("/")).lstat()
        except (OSError, RuntimeError):
            continue
        if stat.S_ISDIR(info.st_mode) and info.st_uid != os.geteuid():
            foreign.append(name)
        elif stat.S_ISDIR(info.st_mode) and info.st_mode & unsafe:
            commands.append(f"chmod {change} {name}")
    hint = ""
    if foreign:
        hint = " Another account owns " + ", ".join(foreign) + ". Make your account the owner, or ask an administrator."
    if commands:
        hint += " Other accounts can access an installation directory. Run: " + " && ".join(commands)
    return hint


def apply_blocker() -> str | None:
    """Return what the owner must repair before this installation can update in place."""
    try:
        installation = _installation()
        _require_git()
        _storage(installation, create=False)
    except (UnsafeDirectoryError, _MissingGitError) as exc:
        return str(exc)
    except (OSError, ValueError, RuntimeError):
        return None  # Another kind of installation.
    return None


def _service_managed(home: Path, source: Path) -> bool:
    if source.is_relative_to((home / ".local/share/oksoko-panel/releases").resolve()):
        return True
    units = ("oksoko.service", "oksoko-bot.service", "oksoko-panel.service")
    if sys.platform.startswith("linux"):
        try:
            groups = Path("/proc/self/cgroup").read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            groups = []
        paths = [path for line in groups if (path := line.split(":", 2)[-1]).startswith("/") and path != "/"]
        if any(unit in path.split("/") for path in paths for unit in units):
            return True
        # A terminal runs its shells in a scope of their own. A process directly in a service, or without
        # a readable control group, can belong to an installation under another unit name.
        in_service = any(path.rstrip("/").endswith(".service") for path in paths)
        if os.environ.get("INVOCATION_ID") and (in_service or not paths):
            return True
    if any(
        "oksoko" in os.environ.get(name, "").lower() for name in ("LAUNCH_JOBKEY_LABEL", "XPC_SERVICE_NAME")
    ):
        return True
    # The installation can have run with another XDG_CONFIG_HOME or XDG_DATA_HOME than this process.
    homes = (configured_xdg_path(os.environ, "XDG_CONFIG_HOME"), home / ".config",
             configured_xdg_path(os.environ, "XDG_DATA_HOME"), home / ".local/share")
    directories = (*(base / "systemd/user" for base in homes if base is not None), *(
        Path(base) / scope for base in ("/etc/systemd", "/usr/lib/systemd", "/lib/systemd")
        for scope in ("system", "user")
    ))
    if any(os.path.lexists(directory / unit) for directory in directories for unit in units):
        return True
    if systemctl := find_executable_on_path("systemctl"):
        # The user manager knows a unit wherever it is. A failure or an empty answer tells nothing.
        try:
            found = subprocess.run([systemctl, "--user", "show", "--property=FragmentPath", "--value", *units],
                                   stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=False)
        except (OSError, subprocess.SubprocessError):
            pass
        else:
            if found.returncode == 0 and found.stdout.strip():
                return True
    return any(os.path.lexists(directory / plist) for directory in (
        home / "Library/LaunchAgents", Path("/Library/LaunchAgents"), Path("/Library/LaunchDaemons"),
    ) for plist in ("io.oksoko.panel.plist", "org.oksoko.oksoko.plist", "com.oksoko.oksoko.plist"))


def _windows_service_managed() -> bool:
    """Tell whether a scheduled task runs Oksoko. Without an answer of Task Scheduler, assume one."""
    try:
        return any(windows_services.service_status(service) != "missing" for service in ("panel", "bot"))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return True


def _read_wrapper(directory_fd: int) -> tuple[bytes, os.stat_result]:
    platform = get_platform()
    fd = platform.open_nofollow(_WRAPPER, os.O_RDONLY, dir_fd=directory_fd, nonblocking=True)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
                or info.st_mode & 0o7022 or not info.st_mode & stat.S_IXUSR):
            raise UpdateError("The existing wrapper is not an owned Oksoko executable. " + _MANUAL)
        return file.read(_WRAPPER_LIMIT + 1), info


@contextmanager
def _wrapper_directory(home: Path):
    platform = get_platform()
    with ExitStack() as stack:
        directory_fd = None
        for depth, directory in enumerate((home, ".local", "bin"), 1):
            try:
                directory_fd = platform.open_directory(directory, dir_fd=directory_fd)
            except PermissionError as exc:
                if hint := permission_hint(depth):  # For example a directory of another account
                    raise UnsafeDirectoryError(_UNSAFE + hint) from exc
                raise
            stack.callback(os.close, directory_fd)
            _owned_directory(os.fstat(directory_fd))
        yield directory_fd


def _installation(*, bootstrap: bool = False) -> _Installation:
    if os.name == "nt":
        return _windows_installation(bootstrap=bootstrap)
    if sys.platform not in ("linux", "darwin") or os.geteuid() == 0 or os.getuid() != os.geteuid():
        raise UpdateError("In-place updates require an owned user-local source wrapper. " + _MANUAL)

    home = Path.home().resolve(strict=True)
    source = Path(__file__).resolve().parents[1]
    wrapper = home / ".local/bin" / _WRAPPER
    if not bootstrap:
        if _service_managed(home, source):
            raise UpdateError(_SERVICE)
        invoked = Path(sys.argv[0]).absolute()
        if invoked.name != _WRAPPER or invoked.parent.resolve() != wrapper.parent:
            raise UpdateError("Run update apply through the installer-generated ~/.local/bin/oksoko source wrapper. " + _MANUAL)

    try:
        with _wrapper_directory(home) as directory_fd:
            contents, info = _read_wrapper(directory_fd)
        lines = contents.decode("utf-8").splitlines()
        desktop_data = None
        prefix = "# OKSOKO-DESKTOP-DATA="
        if len(lines) >= 3 and lines[2].startswith(prefix):
            desktop_data = _checked_desktop_data(json.loads(lines[2][len(prefix):]))
        command = shlex.split(lines[-1])
        interpreter, installed_source = Path(command[1]), Path(command[6])
        if (len(contents) <= _WRAPPER_LIMIT and interpreter.is_absolute() and installed_source.is_absolute()
                and contents == _wrapper_contents(interpreter, installed_source, desktop_data=desktop_data)
                and interpreter.resolve(strict=True) == Path(sys.executable).resolve(strict=True)):
            installed_source = installed_source.resolve(strict=True)
            if bootstrap or installed_source == source:
                if _service_managed(home, installed_source):
                    raise UpdateError(_SERVICE)
                if installed_source.name != "src":
                    raise UpdateError("In-place updates require an Oksoko source checkout. " + _MANUAL)
                _declared_version(installed_source.parent)
                return _Installation(
                    home, wrapper, interpreter, installed_source, contents, info, desktop_data=desktop_data,
                )
    except UnsafeDirectoryError:
        # The wrapper check can fail before we reach the Git check. Only suggest chmod if Git is available.
        _require_git()
        raise
    except UpdateError:
        raise
    except (OSError, ValueError, IndexError, RuntimeError, SyntaxError) as exc:
        raise UpdateError("Could not verify the installed Oksoko source wrapper. " + _MANUAL) from exc
    raise UpdateError("The existing wrapper does not match this Oksoko source installation. " + _MANUAL)


def _windows_installation(*, bootstrap: bool = False) -> _Installation:
    try:
        wrapper = windows_install.installed_wrapper_path() if bootstrap else windows_install.invoked_wrapper_path()
        if wrapper is None:
            raise UpdateError("Run update apply through the installer-generated user-local oksoko.cmd. " + _MANUAL)
        current = windows_install.read_wrapper(wrapper)
        if current is not None:
            contents, info = current
            pinned_python, pinned_source = windows_install.wrapper_paths(contents)
            interpreter = Path(pinned_python)
            source = Path(pinned_source).resolve(strict=True)
            if (source.name == "src"
                    and interpreter.resolve(strict=True) == Path(sys.executable).resolve(strict=True)
                    and (bootstrap or source == Path(__file__).resolve().parents[1])):
                if _windows_service_managed():
                    raise UpdateError(_WINDOWS_SERVICE)
                _declared_version(source.parent)
                return _Installation(wrapper.parents[1], wrapper, interpreter, source, contents, info, windows=True)
    except UpdateError:
        raise
    except (OSError, ValueError, RuntimeError, SyntaxError) as exc:
        raise UpdateError("Could not verify the installed Oksoko source wrapper. " + _MANUAL) from exc
    raise UpdateError("The existing wrapper does not match this Oksoko source installation. " + _MANUAL)


def _find_git() -> str | None:
    if os.name == "nt":
        return find_executable_on_path("git.exe")
    return shutil.which("git", path=os.defpath)


def _require_git() -> str:
    git = _find_git()
    if git is None:
        raise _MissingGitError(_NO_GIT)
    return git


def supports_apply(*, bootstrap: bool = False) -> bool:
    try:
        installation = _installation(bootstrap=True) if bootstrap else _installation()
        _require_git()
        _storage(installation, create=False)
    except (OSError, ValueError, RuntimeError):
        return False
    return True


def _git(git: str, repo: Path, *args: str, timeout: int = 15) -> bytes:
    # Fresh HOME and repository plus an allowlisted environment prevent URL rewriting,
    # netrc and credential helpers, inherited Git configuration, hooks, and filters.
    git_home = str(repo.parent / "git-home")
    env = {
        "HOME": git_home, "XDG_CONFIG_HOME": git_home, "CURL_HOME": git_home,
        "PATH": os.defpath, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1", "GIT_NO_REPLACE_OBJECTS": "1",
    }
    disabled_config = "/dev/null"
    if os.name == "nt":
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        disabled_config = (Path(git_home) / "disabled-config").as_posix()
        env.update({
            "SystemRoot": system_root, "USERPROFILE": git_home, "APPDATA": git_home,
            "LOCALAPPDATA": git_home, "TMP": git_home, "TEMP": git_home,
            "PATH": os.pathsep.join((str(Path(git).parent), str(Path(system_root) / "System32"))),
            "GIT_CONFIG_GLOBAL": disabled_config,
        })
    try:
        with subprocess.Popen(
            [git, "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
             "-c", "http.followRedirects=false", "-c", "http.sslVerify=true",
             "-c", "credential.helper=", "-c", f"core.hooksPath={disabled_config}",
             "-c", f"core.attributesFile={disabled_config}", "-c", "submodule.recurse=false", *args],
            cwd=repo, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=os.name != "nt",
        ) as process:
            try:
                output, _ = process.communicate(timeout=timeout)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                if os.name == "nt":
                    process.kill()
                else:
                    get_platform().terminate_process_group(process.pid, grace_seconds=0.2)
                raise
            if process.returncode:
                raise UpdateError(f"Git could not complete {args[0]} for the official Oksoko release.")
            return output
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpdateError(f"Git could not complete {args[0]} for the official Oksoko release.") from exc


def _stage_source(git: str, repo: Path, version: str) -> str:
    ref = f"refs/tags/v{version}"
    peeled_ref = ref + "^{}"
    _git(git, repo, "init", "--quiet", "--template=")
    advertised = _git(git, repo, "ls-remote", "--exit-code", "--", _GIT_URL, ref, peeled_ref)
    objects = {}
    for line in advertised.decode("ascii").splitlines():
        sha, separator, advertised_ref = line.partition("\t")
        if not separator or advertised_ref not in (ref, peeled_ref) or advertised_ref in objects or not _OBJECT_ID.fullmatch(sha):
            raise UpdateError("GitHub returned an unexpected release tag reference.")
        objects[advertised_ref] = sha
    tag = objects.get(ref)
    if tag is None:
        raise UpdateError("The published release has no matching Git tag.")
    commit = objects.get(peeled_ref, tag)

    _git(git, repo, "fetch", "--quiet", "--no-tags", "--depth=1", "--no-recurse-submodules",
         "--", _GIT_URL, f"{ref}:{ref}", timeout=90)
    if (_git(git, repo, "rev-parse", "--verify", ref + "^{object}").strip() != tag.encode("ascii")
            or _git(git, repo, "rev-parse", "--verify", ref + "^{commit}").strip() != commit.encode("ascii")):
        raise UpdateError("The official release tag changed during download.")
    # Validate the content-addressed commit and all reachable staged objects.
    _git(git, repo, "fsck", "--strict", "--no-reflogs", commit, timeout=45)
    tree = _git(git, repo, "ls-tree", "-r", "-z", commit)
    if any(entry and not entry.startswith((b"100644 ", b"100755 ")) for entry in tree.split(b"\0")):
        raise UpdateError("The verified release contains links or submodules.")
    _git(git, repo, "checkout", "--quiet", "--detach", commit)
    if _git(git, repo, "rev-parse", "--verify", "HEAD").strip() != commit.encode("ascii"):
        raise UpdateError("The staged checkout does not match the verified release commit.")
    return commit


def _declared_version(repo: Path) -> str:
    package = repo / "src/oksoko"
    with (repo / "pyproject.toml").open("rb") as file:
        project = tomllib.load(file).get("project", {})
    module = ast.parse((package / "__init__.py").read_bytes())
    assignments = [node.value for node in module.body if isinstance(node, ast.Assign)
                   and any(isinstance(target, ast.Name) and target.id == "__version__" for target in node.targets)]
    version = project.get("version") if isinstance(project, dict) else None
    if (not isinstance(project, dict) or project.get("name") != "oksoko" or not isinstance(version, str)
            or len(assignments) != 1 or not isinstance(assignments[0], ast.Constant)
            or assignments[0].value != version or not (package / "cli.py").is_file()):
        raise UpdateError("The Oksoko source does not declare a verifiable release version.")
    parse_version(version)
    return version


def _verify_version(repo: Path, version: str) -> None:
    if _declared_version(repo) != version:
        raise UpdateError("The staged Oksoko source does not declare the requested version.")


def _storage(installation: _Installation, *, create: bool) -> Path:
    if installation.windows:
        storage = installation.wrapper.parents[1] / "updates"
        if create:
            windows_install.ensure_directory(storage)
        else:
            platform = get_platform()
            try:
                info = platform.lstat(storage)
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISDIR(info.st_mode):
                    raise UpdateError("The update storage is not a directory.")
                platform.verified_acl(storage)
        return storage
    share = installation.home / ".local/share"
    storage = share / "oksoko-updates"
    for directory in (share, storage):
        if create:
            directory.mkdir(mode=0o700, exist_ok=True)
        try:
            _owned_directory(directory.lstat(), private=directory == storage)
        except FileNotFoundError:
            if create:
                raise
            break
    return storage


def _write_wrapper(fd: int, contents: bytes, mode: int) -> None:
    with os.fdopen(fd, "wb") as file:
        if os.name != "nt":
            os.fchmod(file.fileno(), mode)
        file.write(contents)
        file.flush()
        os.fsync(file.fileno())


def _activate(installation: _Installation, directory_fd: int | None, source: Path) -> None:
    if installation.windows:
        windows_install.activate(
            installation.wrapper, windows_install.wrapper_contents(installation.interpreter, source),
            (installation.contents, installation.wrapper_stat),
        )
        return
    temporary = None
    replacing = False
    try:
        contents = _wrapper_contents(installation.interpreter, source, desktop_data=installation.desktop_data)
        fd, filename = tempfile.mkstemp(prefix=".oksoko-update-", dir=installation.wrapper.parent)
        temporary = Path(filename)
        _write_wrapper(fd, contents, stat.S_IMODE(installation.wrapper_stat.st_mode))
        with _wrapper_directory(installation.home) as live_fd:
            contents, info = _read_wrapper(live_fd)
            if (not os.path.samestat(os.fstat(directory_fd), os.fstat(live_fd))
                    or contents != installation.contents
                    or not os.path.samestat(info, installation.wrapper_stat)
                    or info.st_ctime_ns != installation.wrapper_stat.st_ctime_ns):
                raise UpdateError("The installed wrapper changed during the update. Retry through the current wrapper.")
            replacing = True
            os.replace(temporary.name, _WRAPPER, src_dir_fd=live_fd, dst_dir_fd=live_fd)
    except (OSError, ValueError, UpdateError) as exc:
        if replacing:
            raise
        raise _ActivationRefused(str(exc)) from exc
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


@contextmanager
def _locked_wrapper(installation: _Installation):
    if installation.windows:
        with windows_install.directory_lock(installation.wrapper):
            windows_install.check_wrapper(installation.wrapper, (installation.contents, installation.wrapper_stat))
            yield None
        return
    with _wrapper_directory(installation.home) as directory_fd:
        try:
            get_platform().lock_directory(directory_fd, exclusive=True, blocking=False)
        except BlockingIOError as exc:
            raise UpdateError("Another Oksoko update is already in progress.") from exc
        contents, info = _read_wrapper(directory_fd)
        if contents != installation.contents or not os.path.samestat(info, installation.wrapper_stat):
            raise UpdateError("The installed wrapper changed. Retry through the current wrapper.")
        yield directory_fd


def _install_release(version: str, *, bootstrap: bool = False) -> dict:
    """Stage a verified release and retain the previous source and wrapper for rollback."""
    try:
        installation = _installation(bootstrap=True) if bootstrap else _installation()
        git = _require_git()
        with _locked_wrapper(installation) as directory_fd:
            if parse_version(version) <= parse_version(_declared_version(installation.source.parent)):
                raise UpdateError("Choose a stable release newer than the installed Oksoko version.")
            _storage(installation, create=False)
            resolve_release(version)
            storage = _storage(installation, create=True)
            release = Path(tempfile.mkdtemp(prefix=f"v{version}-", dir=storage))
            keep = False
            try:
                repo = release / "source"
                repo.mkdir()
                (release / "git-home").mkdir(mode=0o700)
                commit = _stage_source(git, repo, version)
                _verify_version(repo, version)
                backup = release / ("previous-wrapper.cmd" if installation.windows else "previous-wrapper")
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                fd = os.open(backup, flags | getattr(os, "O_BINARY", 0), 0o700)
                _write_wrapper(fd, installation.contents, stat.S_IMODE(installation.wrapper_stat.st_mode))
                # Once activation starts, retain the source even if the process is interrupted.
                keep = True
                try:
                    _activate(installation, directory_fd, repo / "src")
                except (_ActivationRefused, windows_install.WrapperChangedError):
                    keep = False
                    raise
            finally:
                if not keep:
                    if installation.windows:
                        from oksoko.git_utils import _rmtree_readonly

                        _rmtree_readonly(release)
                    else:
                        shutil.rmtree(release)
        # Audit the activated release outside the wrapper lock. A diagnostic
        # failure must never turn a completed installation into a failed one.
        try:
            integrations = client_integrations.summarize_upgrade_integrations(
                resolve_paths(), home=None if installation.windows else installation.home,
                skill_source=repo / "src/oksoko/assets/skills/oksoko/SKILL.md",
                oksoko_bin=str(installation.wrapper),
            )
        except Exception:
            integrations = client_integrations.unavailable_upgrade_integrations()
        return {
            "status": "applied", "version": version, "commit": commit,
            "wrapper_path": str(installation.wrapper), "rollback_path": str(backup),
            "client_integrations": integrations,
        }
    except windows_install.WrapperChangedError as exc:
        raise UpdateError(str(exc)) from exc
    except UpdateError:
        raise
    except (OSError, SyntaxError, ValueError, RuntimeError) as exc:
        raise UpdateError("Could not stage or activate the verified Oksoko release. Check the local installation and retry.") from exc
