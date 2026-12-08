"""Folder selection and private read-only context for panel work."""

from __future__ import annotations

import os
import stat
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Iterator

from oksoko.config import DEFAULT_SENSITIVE_EXCLUDES
from oksoko.platform import PlatformUnsupportedError, UnsafePathError, WindowsPlatform, get_platform
from oksoko.security import contains_private_key_content, is_sensitive_path, redact_secrets

_ROOT_ENV = "OKSOKO_WEB_PROJECT_ROOT"
_EXCLUDES = [
    *DEFAULT_SENSITIVE_EXCLUDES, "node_modules", "dist", "build", "coverage", "vendor", "__pycache__",
    "firebase-export-*", "*-backups", "brag-output*", "secrets", "credentials", "service-account*",
]
_AGENT_CONFIG = {"agents.md", "agents.override.md", "claude.md", "gemini.md", "gemini.local.md", "claude.local.md"}
_TEXT_SUFFIXES = {
    ".md", ".mdx", ".txt", ".rst", ".py", ".js", ".jsx", ".ts", ".tsx", ".json",
    ".toml", ".yaml", ".yml", ".ini", ".cfg", ".xml", ".html", ".css", ".scss",
    ".sql", ".sh", ".go", ".rs", ".rb", ".java", ".kt", ".swift", ".c", ".h",
    ".cpp", ".cs", ".php", ".vue", ".svelte", ".ex", ".exs", ".tf", ".proto", ".dart",
}
_TEXT_NAMES = {"dockerfile", "makefile", "license", "readme", "changelog", "firestore.rules", "storage.rules"}
_MAX_FILE = 512 * 1024
_MAX_BYTES = 40 * 1024 * 1024
_MAX_FILES = 4_000
_MAX_ENTRIES = 30_000


class FolderError(Exception):
    """The requested folder cannot be used as work context."""


class WorkFolders:
    def __init__(self, excludes: list[str], state_roots: tuple[Path, ...]) -> None:
        self.root = Path(os.environ.get(_ROOT_ENV) or Path.home() / "projects")
        self.excludes = [*_EXCLUDES, *excludes]
        self.state_roots = state_roots

    def _allowed(self, path: str) -> bool:
        name = path.rsplit("/", 1)[-1]
        return (
            bool(name) and not name.startswith(".") and "\\" not in name
            and all(character.isprintable() for character in name)
            and redact_secrets(name) == name and not is_sensitive_path(path, self.excludes)
        )

    @contextmanager
    def _open(self, path: str) -> Iterator[tuple[int | Path, os.stat_result]]:
        parts = path.split("/") if path else []
        if not self.root.is_absolute() or len(path) > 1024 or len(parts) > 32 or any(
            not self._allowed("/".join(parts[:index + 1])) for index in range(len(parts))
        ):
            raise FolderError("Klasör proje dizinine ait olmalı.")
        platform = get_platform()
        with ExitStack() as stack:
            try:
                if isinstance(platform, WindowsPlatform):
                    root = platform.resolve_long_path(self.root)
                    directory = platform.resolve_long_path(self.root / path) if parts else root
                    if not directory.is_relative_to(root):
                        raise FolderError("Klasör proje dizinine ait olmalı.")
                    relative = directory.relative_to(root)
                    if parts and (not relative.parts or any(
                        not self._allowed(parent.as_posix())
                        for parent in (relative, *relative.parents) if parent.parts
                    )):
                        raise FolderError("Klasör proje dizinine ait olmalı.")
                    info = stack.enter_context(platform.pin_directory(directory, private=False))
                else:
                    directory = platform.open_directory(self.root)
                    stack.callback(os.close, directory)
                    for part in parts:
                        directory = platform.open_directory(part, dir_fd=directory)
                        stack.callback(os.close, directory)
                    info = os.fstat(directory)
            except (UnsafePathError, PlatformUnsupportedError) as exc:
                raise FolderError(str(exc)) from exc
            except OSError:
                raise FolderError("Klasör bulunamadı veya açılamadı.") from None
            yield directory, info

    @staticmethod
    def _identity(info: os.stat_result) -> str:
        return f"{info.st_dev}:{info.st_ino}"

    def _overlaps_state(self, path: str, directory: int | Path) -> bool:
        platform = get_platform()
        selected = directory if isinstance(directory, Path) else self.root.resolve() / path
        roots = (root.resolve() for root in self.state_roots) if isinstance(directory, Path) else self.state_roots
        return any(platform.path_is_within(selected, root) or platform.path_is_within(root, selected)
                   for root in roots)

    def list(self, parent: str) -> dict:
        if not parent:
            platform = get_platform()
            if platform.os_family == "windows":
                try:
                    exists = stat.S_ISDIR(platform.lstat(self.root).st_mode)
                except FileNotFoundError:
                    exists = False
                except (UnsafePathError, OSError) as exc:
                    raise FolderError(str(exc)) from exc
            else:
                exists = self.root.is_dir()
            if not exists:
                # Name the missing root so the panel can explain the empty picker.
                return {"parent": "", "folders": [], "missing_root": str(self.root)}
        platform = get_platform()
        with self._open(parent) as (directory, _), os.scandir(directory) as entries:
            folders = []
            for entry in entries:
                path = f"{parent}/{entry.name}" if parent else entry.name
                if self._allowed(path) and entry.is_dir(follow_symlinks=False):
                    if isinstance(platform, WindowsPlatform):
                        try:
                            if not stat.S_ISDIR(platform.lstat(Path(entry.path)).st_mode):
                                continue
                        except (OSError, UnsafePathError):
                            continue
                    selected = Path(entry.path) if isinstance(directory, Path) else directory
                    if self._overlaps_state(path, selected):
                        continue
                    folders.append({"path": path, "name": entry.name})
        return {"parent": parent, "folders": sorted(folders, key=lambda item: item["name"].casefold())}

    def bind(self, path: str) -> dict[str, str]:
        if not path:
            raise FolderError("Bir proje klasörü seç.")
        with self._open(path) as (directory, info):
            if self._overlaps_state(path, directory):
                raise FolderError("Oksoko veri klasörü iş bağlamı olarak kullanılamaz.")
            return {"path": path, "identity": self._identity(info)}

    def check(self, binding: dict[str, str]) -> None:
        if self.bind(binding["path"]) != binding:
            raise FolderError("İşin seçildiği klasör değişti. Yeni bir iş başlat.")

    def _copy_context(self, source: int | Path, destination: Path) -> int:
        """Copy regular project text from pinned directories without following links."""
        platform = get_platform()
        budget = {"files": 0, "bytes": 0, "entries": 0}

        def visit(directory: int | Path, target: Path, prefix: str, depth: int) -> None:
            with os.scandir(directory) as entries:
                for entry in entries:
                    budget["entries"] += 1
                    if budget["entries"] > _MAX_ENTRIES:
                        raise FolderError("Klasör çok büyük. Daha dar bir alt klasör seç.")
                    path = f"{prefix}/{entry.name}" if prefix else entry.name
                    if not self._allowed(path):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if depth >= 24:
                            raise FolderError("Klasör ağacı çok derin. Daha dar bir alt klasör seç.")
                        with ExitStack() as resources:
                            try:
                                if isinstance(platform, WindowsPlatform):
                                    child = Path(entry.path)
                                    resources.enter_context(platform.pin_directory(child, private=False))
                                else:
                                    child = platform.open_directory(entry.name, dir_fd=directory)
                                    resources.callback(os.close, child)
                            except (OSError, UnsafePathError):
                                continue
                            visit(child, target / entry.name, path, depth + 1)
                    elif entry.is_file(follow_symlinks=False):
                        copy_text(directory, entry.name, target)

        def copy_text(directory: int | Path, name: str, target: Path) -> None:
            lowered = name.casefold()
            if lowered in _AGENT_CONFIG or (Path(lowered).suffix not in _TEXT_SUFFIXES and lowered not in _TEXT_NAMES):
                return
            try:
                path, parent_fd = (directory / name, None) if isinstance(directory, Path) else (name, directory)
                file = platform.open_nofollow(path, os.O_RDONLY, dir_fd=parent_fd, nonblocking=True)
                with os.fdopen(file, "rb") as stream:
                    initial = os.fstat(stream.fileno())
                    if not stat.S_ISREG(initial.st_mode) or initial.st_nlink != 1 or initial.st_size > _MAX_FILE:
                        return
                    content = stream.read(_MAX_FILE + 1)
                    final = os.fstat(stream.fileno())
            except (OSError, UnsafePathError):
                return
            if (len(content) > _MAX_FILE or len(content) != initial.st_size or final.st_nlink != 1
                    or initial.st_mtime_ns != final.st_mtime_ns or b"\0" in content):
                return
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError:
                return
            if contains_private_key_content(content):
                return
            content = redact_secrets(text).encode("utf-8")
            budget["files"] += 1
            budget["bytes"] += len(content)
            if budget["files"] > _MAX_FILES or budget["bytes"] > _MAX_BYTES:
                raise FolderError("Klasör çok büyük. Daha dar bir alt klasör seç.")
            target.mkdir(parents=True, mode=0o700, exist_ok=True)
            with open(target / name, "xb", opener=_private_file) as output:
                output.write(content)

        visit(source, destination, "", 0)
        return budget["files"]

    def snapshot(self, binding: dict[str, str], destination: Path) -> None:
        with self._open(binding["path"]) as (source, info):
            if self._identity(info) != binding["identity"]:
                raise FolderError("İşin seçildiği klasör değişti. Yeni bir iş başlat.")
            if destination.is_dir():
                return
            with tempfile.TemporaryDirectory(prefix=".folder-", dir=destination.parent) as directory:
                copy = Path(directory) / "project"
                copy.mkdir(mode=0o700)
                if not self._copy_context(source, copy):
                    raise FolderError("Klasörde okunabilecek proje veya belge dosyası bulunamadı.")
                os.rename(copy, destination)


def _private_file(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)
