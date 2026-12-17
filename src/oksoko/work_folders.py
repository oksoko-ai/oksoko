"""Folder selection and private read-only context for panel chat and work."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import unicodedata
from collections.abc import Collection
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from oksoko.adapters.opencode import opencode_user_paths
from oksoko.git_utils import sensitive_deliverable_path
from oksoko.panel_i18n import translate
from oksoko.platform import PlatformUnsupportedError, UnsafePathError, WindowsPlatform, get_platform
from oksoko.security import contains_private_key_content, redact_secrets
from oksoko.store import StateStore, StoreError

_ROOT_ENV = "OKSOKO_WEB_PROJECT_ROOT"
_EXCLUDES = [
    "node_modules", "dist", "build", "coverage", "vendor", "__pycache__",
    "firebase-export-*", "*-backups", "brag-output*", "secrets", "credentials", "service-account*",
    "agents.md", "agents.override.md", "claude.md", "claude.local.md", "gemini.md", "gemini.local.md",
    "opencode.json", "opencode.jsonc", "mcp.json", "managed-mcp.json", "mcp_config.json",
    "config.toml", "managed_config.toml", "requirements.toml", "hooks.json",
    "settings.json", "settings.local.json", "managed-settings.json", "system-defaults.json", "launch.json",
    "auth.json", "oauth_creds.json", "token.json", "application_default_credentials.json", "kimi-code-env-*.json",
]
_PROVIDER_PATH_ENV = ("OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR", "CODEX_HOME", "CLAUDE_CONFIG_DIR",
                      "KIMI_SHARE_DIR", "KIMI_CODE_HOME", "GOOGLE_APPLICATION_CREDENTIALS")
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


def project_root_for_folder(path: Path, registered: Collection[Path]) -> Path | None:
    """Find the innermost registered project containing a selected folder."""
    return next((parent for parent in (path, *path.parents) if parent in registered), None)


def _provider_path_key(path: Path) -> Path:
    # Protect the same spelling variants on case- and normalization-insensitive filesystems.
    return Path(unicodedata.normalize("NFC", str(path)).casefold())


@dataclass
class _SnapshotFilters:
    projects: dict[Path, tuple[str, str | None]]
    identities: dict[str, set[str]]
    provider_paths: set[Path]
    provider_names: set[str]
    fingerprint: str


class WorkFolders:
    def __init__(
        self, excludes: list[str], state_roots: tuple[Path, ...], store: StateStore | None = None,
    ) -> None:
        self.root = Path(os.environ.get(_ROOT_ENV) or Path.home() / "projects")
        self.excludes = [*_EXCLUDES, *excludes]
        self.provider_path_names = {Path(value).name.casefold() for key in _PROVIDER_PATH_ENV
                                    if (value := os.environ.get(key))}
        self.state_roots = state_roots
        self.store = store

    def _allowed(self, path: str) -> bool:
        name = path.rsplit("/", 1)[-1]
        return (
            bool(name) and not name.startswith(".") and "\\" not in name
            and all(character.isprintable() for character in name)
            and name.casefold() not in self.provider_path_names
            and redact_secrets(name) == name and not sensitive_deliverable_path(path, self.excludes)
        )

    @contextmanager
    def _open(self, path: str, *, root: Path | None = None) -> Iterator[tuple[int | Path, os.stat_result]]:
        root = self.root if root is None else root
        parts = path.split("/") if path else []
        if not root.is_absolute() or len(path) > 1024 or len(parts) > 32 or any(
            not self._allowed("/".join(parts[:index + 1])) for index in range(len(parts))
        ):
            raise FolderError("Klasör proje dizinine ait olmalı.")
        platform = get_platform()
        with ExitStack() as stack:
            try:
                if isinstance(platform, WindowsPlatform):
                    root = platform.resolve_long_path(root)
                    directory = platform.resolve_long_path(root / path) if parts else root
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
                    directory = platform.open_directory(root)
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

    def _overlaps_state(self, selected: Path) -> bool:
        platform = get_platform()
        roots = (root.resolve() for root in self.state_roots) if isinstance(platform, WindowsPlatform) else self.state_roots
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
                    selected = Path(entry.path) if isinstance(directory, Path) else self.root.resolve() / path
                    if self._overlaps_state(selected):
                        continue
                    folders.append({"path": path, "name": entry.name})
        return {"parent": parent, "folders": sorted(folders, key=lambda item: item["name"].casefold())}

    def _bind_at(self, path: str, root: Path) -> tuple[Path, str]:
        if not path:
            raise FolderError("Bir proje klasörü seçin.")
        with self._open(path, root=root) as (directory, info):
            selected = directory if isinstance(directory, Path) else root / path
            if self._overlaps_state(selected):
                raise FolderError("Oksoko veri klasörü iş bağlamı olarak kullanılamaz.")
            return selected, self._identity(info)

    def _project_binding(self, selected: Path) -> tuple[str, bool]:
        if self.store is None:
            return "", False
        projects = {path: (project_id, True) for project_id, path, _ in self.store.list_project_directories()}
        for project_id, path, _ in reversed(self.store.archived_project_directories()):
            projects.setdefault(path, (project_id, False))
        root = project_root_for_folder(selected, projects)
        return projects[root] if root is not None else ("", True)

    def bind(self, path: str) -> dict[str, str]:
        if not self.root.is_absolute():
            raise FolderError("The workflow folder root must be absolute.")
        root = self.root.resolve()
        selected, identity = self._bind_at(path, root)
        return {"path": path, "identity": identity, "root": str(root), "canonical_path": str(selected),
                "project_id": self._project_binding(selected)[0]}

    def history_binding_status(self, binding: dict[str, str]) -> str:
        """Resolve stored work independently of the current picker root."""
        try:
            root = Path(binding["root"])
            selected, identity = self._bind_at(binding["path"], root)
            if (str(selected) != binding["canonical_path"] or root.resolve() != root
                    or identity != binding["identity"]):
                return "unresolved"
            project_id = binding["project_id"]
            current_id, active = self._project_binding(selected)
            if project_id and self.store and self.store.get_project(project_id) is None:
                return "forgotten"
            if current_id != project_id or not active:
                return "unresolved"
            if project_id and self.store:
                project = self.store.get_project(project_id)
                origin = Path(project.canonical_path)
                recorded = self.store.recorded_project_directory_identity(project_id, origin)
                if recorded is None or StateStore._directory_identity(origin) != recorded:
                    return "unresolved"
            return "verified"
        except (FolderError, StoreError, OSError, RuntimeError, KeyError, TypeError, ValueError):
            return "unresolved"

    def backfill_binding(self, binding: dict[str, str], origin_project: str | None) -> dict[str, str] | None:
        """Backfill only an original root or a directory proved by the recorded project and folder identity."""
        if self.store is None or "project_id" in binding:
            return None
        candidates: set[Path] = set()
        if binding.get("root"):
            candidates.add(Path(binding["root"]))
        archived = self.store.archived_project_directories()
        if origin_project is not None:
            records = [*self.store.list_project_directories(), *archived]
            relative = Path(binding["path"])
            for project_id, original, recorded in records:
                if project_id != origin_project or recorded is None or StateStore._directory_identity(original) != recorded:
                    continue
                # The original project can be the selected directory or any ancestor of it.
                for index in range(len(relative.parts) + 1):
                    prefix = relative.parts[:index]
                    root = original
                    for _ in prefix:
                        root = root.parent
                    if root.joinpath(*prefix) == original:
                        candidates.add(root)
        verified = []
        for root in candidates:
            try:
                selected, identity = self._bind_at(binding["path"], root)
            except FolderError:
                continue
            if identity != binding["identity"] or root.resolve() != root:
                continue
            # A root and inode can survive forget and re-registration. Without a
            # saved project ID they cannot prove which registration owned the report.
            if origin_project is None and any(selected.is_relative_to(path) or identity == recorded
                                              for _, path, recorded in archived):
                continue
            project_id, _ = self._project_binding(selected)
            if origin_project is None or project_id == origin_project:
                verified.append({**binding, "root": str(root), "canonical_path": str(selected), "project_id": project_id})
        return verified[0] if len(verified) == 1 else None

    def check(self, binding: dict[str, str]) -> None:
        if binding.get("root") != str(self.root.resolve()) or self.history_binding_status(binding) != "verified":
            raise FolderError("The workflow folder binding changed or could not be verified. Start a new workflow.")

    def _snapshot_filters(self, selected: Path) -> _SnapshotFilters:
        if self.store is None:
            raise FolderError(translate("en", "error.folder_context_changed"))
        platform = get_platform()
        projects = {}
        identities: dict[str, set[str]] = {}
        user_projects = []
        state_roots = tuple(root.resolve() for root in self.state_roots)
        active = self.store.list_project_directories()
        active_paths = {path for _, path, _ in active}
        archived = [record for record in self.store.archived_project_directories() if record[1] not in active_paths]
        for project_id, path, recorded in (*archived, *active):
            current = StateStore._directory_identity(path)
            projects[path] = (project_id, recorded or current)
            for identity in {recorded, current} - {None}:
                identities.setdefault(identity, set()).add(project_id)
            # The job's own stage registrations do not change its source filters.
            if not any(platform.path_is_within(path, root) for root in state_roots):
                user_projects.append((project_id, str(path), recorded, current))

        configured = [Path(value) for key in _PROVIDER_PATH_ENV if (value := os.environ.get(key))]
        provider_names = self.provider_path_names | {path.name.casefold() for path in configured}
        source_key = _provider_path_key(selected)
        provider_paths = {
            candidate for path in (*configured, *opencode_user_paths(os.environ))
            for candidate in (_provider_path_key(path.absolute()), _provider_path_key(path.resolve()))
            if candidate.is_relative_to(source_key) or source_key.is_relative_to(candidate)
        }
        fingerprint = hashlib.sha256(json.dumps([
            sorted(user_projects), sorted(map(str, provider_paths)), sorted(provider_names), self.excludes,
        ]).encode("utf-8")).hexdigest()
        return _SnapshotFilters(projects, identities, provider_paths, provider_names, fingerprint)

    def _check_snapshot_root(
        self, source: int | Path, info: os.stat_result, selected: Path, project_id: str | None,
        filters: _SnapshotFilters,
    ) -> None:
        platform = get_platform()
        source_key = _provider_path_key(selected)
        if any(source_key.is_relative_to(path) for path in filters.provider_paths):
            raise FolderError(translate("en", "error.folder_empty"))
        root = project_root_for_folder(selected, filters.projects)
        boundary_error = translate("en", "error.folder_project_boundary")
        owner, expected_identity = filters.projects[root] if root is not None else (None, None)
        if owner != project_id:
            raise FolderError(boundary_error)
        # Inspect the opened folder and its ancestors for aliases of registered directories.
        with ExitStack() as resources:
            for path in (selected, *selected.parents):
                identity = self._identity(info)
                owners = filters.identities.get(identity, set())
                if not info.st_ino or owners - {project_id} or (path == root and identity != expected_identity):
                    raise FolderError(boundary_error)
                if path == root or path == path.parent:
                    break
                if isinstance(source, Path):
                    info = platform.lstat(path.parent)
                else:
                    source = platform.open_directory("..", dir_fd=source)
                    resources.callback(os.close, source)
                    info = os.fstat(source)

    def _copy_context(
        self, source: int | Path, selected: Path, destination: Path, filters: _SnapshotFilters,
    ) -> int:
        """Copy regular project text from pinned directories without following links."""
        platform = get_platform()
        budget = {"files": 0, "bytes": 0, "entries": 0}

        def visit(directory: int | Path, target: Path, prefix: str, depth: int) -> None:
            with os.scandir(directory) as entries:
                for entry in entries:
                    budget["entries"] += 1
                    if budget["entries"] > _MAX_ENTRIES:
                        raise FolderError("Klasör çok büyük. Daha dar bir alt klasör seçin.")
                    path = f"{prefix}/{entry.name}" if prefix else entry.name
                    absolute = selected / path
                    if (not self._allowed(path) or entry.name.casefold() in filters.provider_names
                            or absolute in filters.projects
                            or (filters.provider_paths and _provider_path_key(absolute) in filters.provider_paths)):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        with ExitStack() as resources:
                            try:
                                if isinstance(platform, WindowsPlatform):
                                    child = Path(entry.path)
                                    info = resources.enter_context(platform.pin_directory(child, private=False))
                                else:
                                    child = platform.open_directory(entry.name, dir_fd=directory)
                                    resources.callback(os.close, child)
                                    info = os.fstat(child)
                            except (OSError, UnsafePathError):
                                continue
                            if not info.st_ino or self._identity(info) in filters.identities:
                                continue
                            if depth >= 24:
                                raise FolderError("Klasör ağacı çok derin. Daha dar bir alt klasör seçin.")
                            visit(child, target / entry.name, path, depth + 1)
                    elif entry.is_file(follow_symlinks=False):
                        copy_text(directory, entry.name, target)

        def copy_text(directory: int | Path, name: str, target: Path) -> None:
            lowered = name.casefold()
            if Path(lowered).suffix not in _TEXT_SUFFIXES and lowered not in _TEXT_NAMES:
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
                raise FolderError("Klasör çok büyük. Daha dar bir alt klasör seçin.")
            target.mkdir(parents=True, mode=0o700, exist_ok=True)
            with open(target / name, "xb", opener=_private_file) as output:
                output.write(content)

        visit(source, destination, "", 0)
        return budget["files"]

    def snapshot(
        self, binding: dict[str, str], destination: Path, *, project_id: str | None = None,
        reuse_only: bool = False,
    ) -> None:
        self.check(binding)
        with self._open(binding["path"]) as (source, info):
            selected = source if isinstance(source, Path) else self.root.resolve() / binding["path"]
            if self._identity(info) != binding["identity"] or self._overlaps_state(selected):
                raise FolderError("İşin seçildiği klasör değişti. Yeni bir iş başlatın.")
            self._snapshot(source, info, selected, project_id, destination, cached=True, reuse_only=reuse_only)

    def snapshot_project(self, project: Path, identity: str | None, destination: Path, project_id: str) -> None:
        """Snapshot the canonical registered path independently of the folder picker root."""
        if not project.is_absolute() or not project.name:
            raise FolderError("Invalid registered project folder.")
        with self._open("/".join(project.parts[1:]), root=Path(project.anchor)) as (source, info):
            selected = source if isinstance(source, Path) else project
            if self._overlaps_state(selected) or (identity is not None and self._identity(info) != identity):
                raise FolderError("The registered project folder cannot be used for context.")
            self._snapshot(source, info, selected, project_id, destination)

    def _snapshot(
        self, source: int | Path, info: os.stat_result, selected: Path, project_id: str | None, destination: Path,
        *, cached: bool = False, reuse_only: bool = False,
    ) -> None:
        filters = self._snapshot_filters(selected)
        self._check_snapshot_root(source, info, selected, project_id, filters)
        changed = translate("en", "error.folder_context_changed")
        stamp = destination.with_name(".snapshot-filters")
        if cached and os.path.lexists(destination):
            platform = get_platform()
            try:
                if stat.S_ISDIR(platform.lstat(destination).st_mode):
                    fd = platform.open_nofollow(stamp, os.O_RDONLY, nonblocking=True)
                    with os.fdopen(fd, "rb") as stored:
                        stamp_info = os.fstat(fd)
                        if (stat.S_ISREG(stamp_info.st_mode) and stamp_info.st_nlink == 1
                                and stored.read(65) == filters.fingerprint.encode("ascii")):
                            return
            except (OSError, UnsafePathError):
                pass
            raise FolderError(changed)
        if reuse_only:
            raise FolderError(changed)
        with tempfile.TemporaryDirectory(prefix=".folder-", dir=destination.parent) as directory:
            copy = Path(directory) / "project"
            copy.mkdir(mode=0o700)
            if not self._copy_context(source, selected, copy, filters):
                raise FolderError("Klasörde okunabilecek proje veya belge dosyası bulunamadı.")
            if filters != self._snapshot_filters(selected):
                raise FolderError(changed)
            self._check_snapshot_root(source, info, selected, project_id, filters)
            if cached:
                pending_stamp = Path(directory) / "filters"
                with open(pending_stamp, "x", encoding="ascii", opener=_private_file) as output:
                    output.write(filters.fingerprint)
                os.replace(pending_stamp, stamp)
            os.rename(copy, destination)


def _private_file(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)
