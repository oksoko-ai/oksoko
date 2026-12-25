"""Find the files that make up an installed provider CLI.

The rules follow published packages, not guesses: the Codex standalone archives for Linux, macOS
and Windows, the `@openai/codex` and `@anthropic-ai/claude-code` npm packages, and plain npm
packages. Everything here reads metadata only. A layout that is not recognized is reported as such
and adds no requirement; the entry executable is always checked by the caller.
"""

from __future__ import annotations

import json
import os
import platform as host_platform
import re
import stat
import sys
from collections import deque
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any

from oksoko.platform import find_executable_on_path

SINGLE_FILE = "single_file"
NPM_PACKAGE = "npm_package"
CODEX_PACKAGE = "codex_package"
CODEX_NPM_PACKAGE = "codex_npm_package"
UNRECOGNIZED_PACKAGE = "unrecognized_package"

_MANIFEST_LIMIT = 256 * 1024
_MAX_PACKAGE_DEPTH = 6
_MAX_SYMLINK_HOPS = 40
_MIN_NODE_SIZE = 16 * 1024 * 1024
CODEX_MANIFEST = "codex-package.json"
# Every published package with these directories beside bin/ also has the manifest.
_CODEX_DIRECTORIES = ("codex-resources", "codex-path")
# For each declared directory. A larger package is started, but gives no installation evidence.
_MAX_SIDE_FILES = 4096
_MAX_SIDE_DIRECTORIES = 4096
_CODE_MODE_HOST = "codex-code-mode-host"
_EXEC_SERVER = "codex-exec-server"
# The published archives of these versions carry both helpers, also if the manifest does not declare them.
# Only the npm packages come without the exec server.
_KNOWN_VERSIONS = frozenset({"0.172.0", "0.179.0", "0.180.0"})
_VERSION = re.compile(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.+-]+)?")
# The npm directory of these packages. On Windows, npm starts them through a .cmd shim outside node_modules.
_NPM_NAMES = {"codex": ("@openai", "codex"), "claude": ("@anthropic-ai", "claude-code")}
_CODEX_NPM_TARGETS = {
    ("linux", "x64"): "x86_64-unknown-linux-musl", ("linux", "arm64"): "aarch64-unknown-linux-musl",
    ("darwin", "x64"): "x86_64-apple-darwin", ("darwin", "arm64"): "aarch64-apple-darwin",
    ("win32", "x64"): "x86_64-pc-windows-msvc", ("win32", "arm64"): "aarch64-pc-windows-msvc",
}


@dataclass(frozen=True)
class InstallLayout:
    """Files beside the entry executable."""

    kind: str
    # Regular executables the CLI needs. For a valid link this is the target and the link is watched.
    required: tuple[Path, ...] = ()
    # Files that identify the installation. A change before launch stops it; absence is allowed.
    watched: tuple[Path, ...] = ()
    # Every directory of the packages that the CLI needs. One that is replaced before launch stops it.
    directories: tuple[Path, ...] = ()
    # The native Codex executables behind an npm launcher. They are also required.
    natives: tuple[Path, ...] = ()
    # Whether every manifest could be read and ``watched`` holds every file of the declared directories.
    complete: bool = True
    # Every directory that was searched, also in packages that are not needed. A change of its entries during the
    # last check stops the launch.
    walked_directories: tuple[Path, ...] = ()

    def members(self, entry: Path) -> tuple[Path, ...]:
        """Return the files that identify the installation around ``entry``."""
        return tuple(dict.fromkeys((entry, *self.required, *self.watched)))


def _read_start(path: Path, size: int) -> bytes | None:
    """Return the first bytes of a regular file, or None. It follows no link and never waits, for example at a pipe."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return None
        with os.fdopen(os.open(path, flags), "rb") as stream:
            return stream.read(size) if stat.S_ISREG(os.fstat(stream.fileno()).st_mode) else None
    except OSError:
        return None


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate key")
    return value


def _read_manifest(path: Path, *, unique: bool = False) -> dict[str, Any] | None:
    """Return a small regular JSON object, or None. ``unique`` refuses repeated keys."""
    data = _read_start(path, _MANIFEST_LIMIT + 1)
    try:
        value = (json.loads(data, object_pairs_hook=_unique if unique else None)
                 if data is not None and len(data) <= _MANIFEST_LIMIT else None)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _is_unreadable(path: Path) -> bool:
    """Tell whether a manifest is there but is not read, for example because it is a link or too large."""
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    data = _read_start(path, _MANIFEST_LIMIT + 1)
    return data is None or len(data) > _MANIFEST_LIMIT


def _npm_manifest(root: Path) -> Path | None:
    """Return where the npm manifest of a Codex package in a vendor directory belongs."""
    return root.parent.parent / "package.json" if root.parent.name == "vendor" else None


def is_npm_vendor(root: Path) -> bool:
    """Tell whether a Codex package lies in the vendor directory of its npm package.

    The packages for the platforms are versions of that package under another directory name, so their manifests
    have its name, too. Node follows a linked manifest, so this does as well. The layout is incomplete then and
    gives no evidence.
    """
    path = _npm_manifest(root)
    manifest = _read_manifest(Path(os.path.realpath(path))) if path is not None else None
    return manifest is not None and manifest.get("name") == "@openai/codex"


def _declared(root: Path, value: object) -> Path | None:
    """Resolve a declared package path. Only plain relative paths inside the package are valid."""
    if not isinstance(value, str) or not value or any(char in value for char in "\\:\0"):
        return None
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        return None
    return root.joinpath(*path.parts)


def _side_files(directory: Path) -> tuple[tuple[Path, ...], tuple[Path, ...], bool]:
    """Return the files and links below a package directory, the directories, and whether that is all of them.

    A linked directory is followed. One that cannot be read leaves the list incomplete.
    """
    found: list[Path] = []
    seen: dict[str, None] = {}
    errors: list[OSError] = []
    for base, folders, names in os.walk(directory, followlinks=True, onerror=errors.append):
        real = os.path.realpath(base)
        if real in seen:  # Two links can lead to one directory, or a link back to its parent.
            folders.clear()
            continue
        seen[real] = None
        folders.sort()
        links = (name for name in folders if Path(base, name).is_symlink())
        found += sorted(Path(base, name) for name in (*names, *links))
        if len(found) > _MAX_SIDE_FILES or len(seen) - 1 + len(folders) > _MAX_SIDE_DIRECTORIES:
            return tuple(found[:_MAX_SIDE_FILES]), tuple(map(Path, seen)), False
    return tuple(found), tuple(map(Path, seen)), not errors


@dataclass(frozen=True)
class ExecutableChain:
    invoked: Path
    resolved: Path
    entries: dict[Path, os.stat_result]
    links: dict[Path, str]


def executable_chain(raw_path: Path, *, require_executable: bool = True) -> ExecutableChain:
    """Follow links one component at a time, preserving the name used to invoke the program."""
    if not raw_path.is_absolute():
        raise ValueError("Relative provider executable")
    entries: dict[Path, os.stat_result] = {}
    links: dict[Path, str] = {}
    hops = 0

    def resolve(path: Path, *, executable: bool) -> Path:
        nonlocal hops
        if executable:  # The parent has already been resolved.
            current, pending = path.parent, deque([path.name])
        else:
            current, pending = Path(path.anchor), deque(path.parts[1:])
            entries[current] = current.lstat()
        while pending:
            component = pending.popleft()
            if component == "..":
                current = current.parent
                continue
            candidate = current / component
            info = entries[candidate] = candidate.lstat()
            if stat.S_ISLNK(info.st_mode):
                hops += 1
                if hops > _MAX_SYMLINK_HOPS:
                    raise ValueError("Provider executable symlink chain too deep")
                target = links[candidate] = os.readlink(candidate)
                target_path = Path(target)
                if target_path.is_absolute():
                    current = Path(target_path.anchor)
                    entries[current] = current.lstat()
                    pending.extendleft(reversed(target_path.parts[1:]))
                else:
                    pending.extendleft(reversed(target_path.parts))
                continue
            if executable and not pending:
                if not stat.S_ISREG(info.st_mode) or (require_executable and not os.access(raw_path, os.X_OK)):
                    raise ValueError("Unverifiable provider executable")
                return candidate
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("Unverifiable provider executable path")
            current = candidate
        if executable:
            raise ValueError("Provider executable path resolves to a directory")
        return current

    try:
        invoked = resolve(raw_path.parent, executable=False) / raw_path.name
        resolved = resolve(invoked, executable=True)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise ValueError("Unverifiable provider executable path") from exc
    return ExecutableChain(invoked, resolved, entries, links)


def _is_codex_package(root: Path, entry: Path) -> bool:
    """Tell whether ``root`` is a Codex package, also if its manifest is damaged or lost."""
    return os.path.lexists(root / CODEX_MANIFEST) or (
        entry.parent.name == "bin" and any((root / name).is_dir() for name in _CODEX_DIRECTORIES))


def _codex_package(root: Path, entry: Path, *, npm: bool = False) -> InstallLayout:
    """Describe a Codex package. ``npm`` means that the npm launcher starts it, whatever its manifest says."""
    marker, npm_manifest = root / CODEX_MANIFEST, _npm_manifest(root)
    # The npm manifest decides whether the exec server may be absent, so it is part of the installation.
    manifests = (marker, npm_manifest) if npm_manifest is not None else (marker,)
    suffix = ".exe" if entry.suffix.lower() == ".exe" else ""
    host, server = (entry.with_name(f"{name}{suffix}") for name in (_CODE_MODE_HOST, _EXEC_SERVER))
    readable = not any(map(_is_unreadable, manifests))
    unknown = InstallLayout(UNRECOGNIZED_PACKAGE, watched=(*manifests, host, server), complete=readable)
    if not _is_codex_package(root, entry):
        return unknown  # Older npm packages have no manifest.
    npm = npm or is_npm_vendor(root)  # The npm packages ship and declare no exec server.
    # A damaged manifest proves nothing, so expect every helper of layout 1 and give no evidence.
    damaged = (InstallLayout(UNRECOGNIZED_PACKAGE, (host,), (*manifests, server), complete=False) if npm else
               InstallLayout(UNRECOGNIZED_PACKAGE, (host, server), manifests, complete=False))
    manifest = _read_manifest(marker, unique=True)
    if manifest is None:
        return damaged
    layout, variant = manifest.get("layoutVersion"), manifest.get("variant")
    if type(layout) is not int or layout < 1 or not isinstance(variant, str) or not variant:
        return damaged
    if layout != 1 or variant != "codex":
        return replace(unknown, complete=False)  # Nobody knows which other files belong to it.
    declared = {key: _declared(root, manifest[key]) for key in ("execServer", "resourcesDir", "pathDir")
                if key in manifest}
    entrypoint, version = _declared(root, manifest.get("entrypoint")), manifest.get("version")
    # A package that names another entry point than the one it has does not describe itself.
    if (entrypoint != entry or None in declared.values()
            or not isinstance(version, str) or not _VERSION.fullmatch(version)):
        return damaged
    required = []
    known = version in _KNOWN_VERSIONS
    if "execServer" in declared:
        required.append(declared.pop("execServer"))
    elif known and not npm:
        required.append(server)
    directories = [entry.parent, *declared.values()]
    # A linked directory counts with its link and its target.
    watched = [*manifests, host, *(path for path in directories if path.is_symlink())]
    directories = [Path(os.path.realpath(path)) if path.is_symlink() else path for path in directories]
    if known:
        required.append(host)
    complete = readable
    for directory in tuple(directories):
        files, below, whole = _side_files(directory)
        watched.extend(files)
        directories.extend(below)
        complete = complete and whole
    skip = {entry, *required}
    dirs = tuple(dict.fromkeys(directories))
    return InstallLayout(CODEX_PACKAGE, tuple(dict.fromkeys(required)),
                         tuple(path for path in dict.fromkeys(watched) if path not in skip),
                         dirs, complete=complete, walked_directories=dirs)


def _npm_root(provider: str, entry: Path) -> tuple[Path, str] | None:
    """Return the npm package of an entry. Its directory in node_modules can be a link to a checkout elsewhere.

    Outside node_modules, for example after `npm link`, the manifest describes the entry only if its ``bin`` names it.
    """
    known = _NPM_NAMES.get(provider)
    inside = "node_modules" in entry.parts
    for directory in list(entry.parents)[:_MAX_PACKAGE_DEPTH]:
        if directory.name == "node_modules":
            return None
        if known and directory.parts[-3:] == ("node_modules", *known):
            return directory, "/".join(known)  # Also with a damaged or lost manifest, the package needs its files.
        manifest = _read_manifest(directory / "package.json")
        if manifest is not None and isinstance(manifest.get("name"), str):
            name, programs = manifest["name"], manifest.get("bin")
            if not isinstance(programs, dict):  # npm accepts a string, or an object of strings.
                programs = {name: programs} if isinstance(programs, str) else {}
            real = os.path.realpath(entry)
            named = any((path := _declared(directory, value)) is not None and os.path.realpath(path) == real
                        for value in programs.values())
            return (directory, name) if inside or known and name == "/".join(known) or named else None
    return None


def _node_architecture() -> str | None:
    """Return the architecture of the Node on PATH, or None when it is unclear, for example behind a script."""
    node = find_executable_on_path("node")
    try:
        # A version manager can put its own program there under this name. It says nothing about the Node behind it.
        if node is None or (binary := Path(node).resolve(strict=True)).name not in ("node", "nodejs"):
            return None
        # Some do so with a native program, which is far smaller than Node itself.
        if binary.stat().st_size < _MIN_NODE_SIZE:
            return None
    except (OSError, RuntimeError):
        return None
    head = _read_start(binary, 20) or b""
    if head[:6] == b"\x7fELF\x02\x01" and len(head) == 20:
        return {62: "x64", 183: "arm64"}.get(int.from_bytes(head[18:20], "little"))
    if head[:4] == b"\xcf\xfa\xed\xfe":  # Mach-O for one architecture. A universal file does not tell.
        return {0x01000007: "x64", 0x0100000C: "arm64"}.get(int.from_bytes(head[4:8], "little"))
    return None


def _is_program(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.stat().st_mode) and os.access(path, os.X_OK)
    except OSError:
        return False


def _is_file(path: Path) -> bool:
    """Like Path.is_file(), which since Python 3.14 also hides a directory that cannot be read."""
    try:
        return stat.S_ISREG(path.stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _inspected(binary: Path, manifest: Path | None) -> InstallLayout | None:
    """Return the layout around a native executable, or None if one of its files cannot be inspected."""
    try:
        layout = _codex_package(binary.parent.parent, binary, npm=True)
        for path in (binary, *((manifest,) if manifest else ()), *layout.required, *layout.watched,
                     *layout.walked_directories):
            try:
                path.lstat()
            except (FileNotFoundError, NotADirectoryError):
                pass
    except (OSError, RuntimeError):
        return None
    return layout


def _codex_npm_binaries(root: Path) -> tuple[list[tuple[Path, Path | None, bool]], list[Path], bool]:
    """Return each native executable the npm launcher can start, its package manifest and whether it is needed.

    The second value names the other files that decide which one it is: absent ones that would take precedence, and
    the manifest under the path that the launcher looks up, if links lead to the package. The last one tells
    whether every package could be inspected. One that is not for this Node may be unreadable.

    The launcher uses the architecture of Node, which can differ from that of this Python. If packages for
    both are installed, both belong to the installation, but only the one for this Node is needed. If that is
    unclear, every installed one is. Node looks for a package in every node_modules directory from the launcher
    upwards. Without one, or if it cannot look there, the launcher uses its own vendor directory. An installation
    without the executable for this Node, or without any, is broken, so that path is returned anyway and the
    caller refuses it.
    """
    system = "linux" if sys.platform.startswith("linux") else sys.platform
    machine = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(
        host_platform.machine().lower())
    architectures = sorted((arch for host, arch in _CODEX_NPM_TARGETS if host == system),
                           key=lambda arch: arch != machine)

    absent: list[Path] = []

    def native(vendor: Path, arch: str) -> Path:
        name = "codex.exe" if system == "win32" else "codex"
        folder = vendor / _CODEX_NPM_TARGETS[system, arch]
        binary, older = folder / "bin" / name, folder / "codex" / name  # Older packages use the second one.
        if _is_file(binary) or not _is_file(older):
            return binary
        absent.append(binary)
        return older

    def installed(arch: str) -> tuple[Path, Path | None, bool] | None:
        nonlocal readable
        denied = None
        for directory in (root / "bin", root, *root.parents):
            if directory.name == "node_modules":
                continue
            package = directory / "node_modules" / "@openai" / f"codex-{system}-{arch}"
            try:
                there = _is_file(package / "package.json")
            except OSError as exc:
                denied, readable = exc, False  # Node fails here, too. The launcher then uses its own directory.
                break
            if there:
                looked_up, package = package, package.resolve(strict=True)
                if looked_up != package:
                    absent.append(looked_up / "package.json")  # Another file is here if a link on the way changes.
                return native(package / "vendor", arch), package / "package.json", needed in (None, arch)
            # Node passes over a link to nowhere here. Like every manifest that is there but not read, it
            # leaves the installation unproven.
            readable = readable and not os.path.lexists(package / "package.json")
            absent.append(package / "package.json")
        binary = native(root / "vendor", arch)
        if _is_file(binary):
            return binary, None, needed in (None, arch)
        if denied is not None:
            raise denied
        return (binary, None, True) if arch == needed else None

    needed = _node_architecture()
    found: list[tuple[Path, Path | None, bool]] = []
    readable = True
    for arch in architectures:
        try:
            package = installed(arch)
        except (OSError, RuntimeError):
            if arch == needed:
                raise
            readable = False
        else:
            if package is not None:
                found.append(package)
    if not found and architectures:
        found.append((native(root / "vendor", architectures[0]), None, True))
    return found, absent, readable


def _windows_shim_root(provider: str, entry: Path) -> tuple[Path, str] | None:
    if entry.suffix.lower() not in (".cmd", ".bat", ".ps1") or provider not in _NPM_NAMES:
        return None
    root = entry.parent.joinpath("node_modules", *_NPM_NAMES[provider])
    # The directory tells which package it is. Its manifest can be damaged.
    return (root, "/".join(_NPM_NAMES[provider])) if root.is_dir() else None


def describe_install(provider: str, entry: Path) -> InstallLayout:
    """Describe the installation around a resolved entry executable.

    Unknown or broken content gives a weaker description, never an error. An OSError means that
    the location itself cannot be inspected.
    """
    layout = _describe(provider, entry)
    # Discovery and launch both require a regular executable. Keep its original name and every
    # intermediate link among the watched files, even when a link leads outside the package.
    required = {path: path for path in layout.required}
    watched = dict.fromkeys(layout.watched)
    directories = dict.fromkeys(layout.directories)
    for path in (*layout.required, *layout.watched):
        if not path.is_symlink() and (path not in required or Path(os.path.realpath(path)) == path):
            continue
        try:
            chain = executable_chain(path, require_executable=path in required)
        except (OSError, ValueError):
            # A broken required link stays under its original name for the launch diagnostic.
            if path not in required and os.path.lexists(target := Path(os.path.realpath(path))):
                watched[target] = None
            continue
        if not chain.links:  # The real path can differ only in spelling.
            continue
        watched.update(dict.fromkeys(chain.links))
        if path in required:
            required[path] = chain.resolved
            for directory, info in chain.entries.items():
                if stat.S_ISDIR(info.st_mode):
                    directories[directory] = None
        else:
            watched[chain.resolved] = None
    programs = tuple(dict.fromkeys(required.values()))
    return replace(layout, required=programs, directories=tuple(directories),
                   watched=tuple(p for p in watched if p != entry and p not in programs))


def _describe(provider: str, entry: Path) -> InstallLayout:
    if provider == "codex":
        root = entry.parent.parent
        if _is_codex_package(root, entry):
            return _codex_package(root, entry)
    package = _npm_root(provider, entry) or _windows_shim_root(provider, entry)
    if package is None and provider == "codex" and entry.parts[-2:] == ("bin", "codex.js"):
        manifest = entry.parent.parent / "package.json"
        # Outside node_modules this can also be a script of the owner, with a manifest of its own or without one.
        # Only a damaged manifest means the package, as in node_modules: it needs its native executable, but gives
        # no evidence.
        if "node_modules" in entry.parts or not os.path.lexists(manifest) or _read_manifest(manifest) is not None:
            return InstallLayout(UNRECOGNIZED_PACKAGE, watched=(manifest,), complete=False)
        package = entry.parent.parent, "@openai/codex"
    if package is None:
        return InstallLayout(SINGLE_FILE)
    looked_up, name = package
    root = Path(os.path.realpath(looked_up))  # Node starts from where a link leads. Only a shim is not resolved yet.
    watched = tuple(dict.fromkeys((root / "package.json", looked_up / "package.json")))
    natives, absent, inspected = (_codex_npm_binaries(root) if provider == "codex" and name == "@openai/codex"
                                  else ([], [], True))
    # Without a valid manifest the package still needs its files, but nothing proves which package it is.
    readable = all((_read_manifest(path) or {}).get("name") == name for path in watched)
    if natives:
        inners = [_inspected(binary, manifest) for binary, manifest, _ in natives]
        usable = [needed and inner is not None and all(map(_is_program, (binary, *inner.required)))
                  and all(map(os.path.isdir, inner.directories)) for (binary, _, needed), inner in zip(natives, inners)]
        # If the Node is unclear, a package that cannot run must not stop one that can. Which of them Node
        # selects is then open, so the layout gives no installation evidence.
        unclear = any(usable) and any(needed and not runs for (_, _, needed), runs in zip(natives, usable))
        if unclear:
            natives = [(binary, manifest, runs) for (binary, manifest, _), runs in zip(natives, usable)]
        required, side, directories, walked_directories = [], [], [], []
        complete = inspected and readable and not unclear
        for (binary, manifest, needed), inner in zip(natives, inners):
            if inner is None:
                if not needed:
                    complete = False  # Another package runs, so this one only leaves the installation unproven.
                    continue
                inner = _codex_package(binary.parent.parent, binary, npm=True)
            complete = complete and inner.complete and (manifest is None or _read_manifest(manifest) is not None)
            if needed:
                required += [binary, *inner.required]
                directories += inner.directories
            walked_directories += inner.walked_directories
            side += [binary, *([manifest] if manifest else ()), *inner.required, *inner.watched]
        return InstallLayout(
            CODEX_NPM_PACKAGE, tuple(dict.fromkeys(required)),
            tuple(path for path in dict.fromkeys((*watched, *side, *absent)) if path not in required),
            tuple(dict.fromkeys(directories)), tuple(binary for binary, _, needed in natives if needed), complete,
            tuple(dict.fromkeys(walked_directories)))
    if provider == "claude" and name == "@anthropic-ai/claude-code":
        # The package installs its native executable here; on POSIX this is the entry itself.
        native = root / "bin" / "claude.exe"
        if native != entry:
            watched = (*watched, native)
    return InstallLayout(NPM_PACKAGE, watched=watched, complete=readable)
