"""Workspace-isolated validation of PDF, Office, image, audio, and video files.

The validator only reads: it confines paths to a workspace root, checks size,
extension, and magic header, and inspects ZIP metadata without extracting. It
never executes a binary. Optional local tools are discovered by scanning PATH
entries for executable files and are never run.
"""

from __future__ import annotations

import hashlib
import os
import stat
import time
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

from oksoko.security import SecurityError

__all__ = [
    "MEDIA_TOOLS",
    "MediaLimits",
    "MediaPipelineError",
    "MediaReport",
    "ToolDiscovery",
    "discover_media_tools",
    "validate_media_file",
]

MEDIA_TOOLS = ("ffmpeg", "ffprobe", "magick", "whisper", "pdftotext")
_HEADER_BYTES = 64
_ZIP_MAGIC = (b"PK\x03\x04", b"PK\x05\x06")
_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


class MediaPipelineError(SecurityError):
    """A media file was rejected by confinement, size, type, or resource checks."""


@dataclass(frozen=True)
class MediaLimits:
    """Resource caps. max_bytes applies per kind; unlisted kinds use default_max_bytes."""

    default_max_bytes: int = 64 * 1024 * 1024
    max_bytes: dict[str, int] = field(default_factory=lambda: {
        "pdf": 50 * 1024 * 1024, "office": 50 * 1024 * 1024, "image": 25 * 1024 * 1024,
        "audio": 200 * 1024 * 1024, "video": 1024 * 1024 * 1024,
    })
    max_zip_entries: int = 2000
    max_zip_uncompressed_bytes: int = 256 * 1024 * 1024
    max_zip_ratio: int = 200
    timeout_seconds: float = 10.0
    """Wall-clock cap for one validation, and the cap a caller should pass to any tool it runs."""

    def limit_for(self, kind: str) -> int:
        return self.max_bytes.get(kind, self.default_max_bytes)


# extension -> (kind, MIME type, magic check). Magic checks look at the first bytes.
def _starts(*prefixes: bytes) -> Callable[[bytes], bool]:
    return lambda head: any(head.startswith(p) for p in prefixes)


def _riff(form: bytes) -> Callable[[bytes], bool]:
    return lambda head: head[:4] == b"RIFF" and head[8:12] == form


def _ftyp(head: bytes) -> bool:
    return head[4:8] == b"ftyp"


def _mp3(head: bytes) -> bool:
    return head.startswith(b"ID3") or (len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0)


_EBML = b"\x1a\x45\xdf\xa3"
_OOXML = "application/vnd.openxmlformats-officedocument."
_TYPES: dict[str, tuple[str, str, Callable[[bytes], bool]]] = {
    ".pdf": ("pdf", "application/pdf", _starts(b"%PDF-")),
    ".docx": ("office", _OOXML + "wordprocessingml.document", _starts(*_ZIP_MAGIC)),
    ".xlsx": ("office", _OOXML + "spreadsheetml.sheet", _starts(*_ZIP_MAGIC)),
    ".pptx": ("office", _OOXML + "presentationml.presentation", _starts(*_ZIP_MAGIC)),
    ".odt": ("office", "application/vnd.oasis.opendocument.text", _starts(*_ZIP_MAGIC)),
    ".doc": ("office", "application/msword", _starts(_OLE_MAGIC)),
    ".xls": ("office", "application/vnd.ms-excel", _starts(_OLE_MAGIC)),
    ".ppt": ("office", "application/vnd.ms-powerpoint", _starts(_OLE_MAGIC)),
    ".png": ("image", "image/png", _starts(b"\x89PNG\r\n\x1a\n")),
    ".jpg": ("image", "image/jpeg", _starts(b"\xff\xd8\xff")),
    ".jpeg": ("image", "image/jpeg", _starts(b"\xff\xd8\xff")),
    ".gif": ("image", "image/gif", _starts(b"GIF87a", b"GIF89a")),
    ".webp": ("image", "image/webp", _riff(b"WEBP")),
    ".bmp": ("image", "image/bmp", _starts(b"BM")),
    ".wav": ("audio", "audio/wav", _riff(b"WAVE")),
    ".mp3": ("audio", "audio/mpeg", _mp3),
    ".flac": ("audio", "audio/flac", _starts(b"fLaC")),
    ".ogg": ("audio", "audio/ogg", _starts(b"OggS")),
    ".m4a": ("audio", "audio/mp4", _ftyp),
    ".mp4": ("video", "video/mp4", _ftyp),
    ".mov": ("video", "video/quicktime", _ftyp),
    ".webm": ("video", "video/webm", _starts(_EBML)),
    ".mkv": ("video", "video/x-matroska", _starts(_EBML)),
    ".avi": ("video", "video/x-msvideo", _riff(b"AVI ")),
}


@dataclass(frozen=True)
class MediaReport:
    """Facts about a validated file. relative_path is workspace-relative."""

    relative_path: str
    kind: str
    mime_type: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class ToolDiscovery:
    """A discovered (never executed) optional tool."""

    name: str
    available: bool
    path: str | None = None
    reason: str = ""


def _confine(workspace_root: Path | str, relative_path: str) -> tuple[Path, Path]:
    """Return (root, candidate) after rejecting traversal and any symlink component."""
    if not isinstance(relative_path, str) or not relative_path or "\x00" in relative_path:
        raise MediaPipelineError("Media path must be a non-empty relative string")
    if "\\" in relative_path or relative_path.startswith("/") or Path(relative_path).is_absolute():
        raise MediaPipelineError("Media path must be relative to the workspace")
    parts = relative_path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise MediaPipelineError("Media path must not contain empty, '.', or '..' components")
    root = Path(workspace_root)
    try:
        if stat.S_ISLNK(root.lstat().st_mode):
            raise MediaPipelineError("Workspace root must not be a symlink")
        resolved_root = root.resolve(strict=True)
    except OSError as exc:
        raise MediaPipelineError("Workspace root is not accessible") from exc
    if not resolved_root.is_dir():
        raise MediaPipelineError("Workspace root is not a directory")
    current = resolved_root
    for part in parts:
        current = current / part
        try:
            mode = current.lstat().st_mode
        except OSError as exc:
            raise MediaPipelineError("Media file does not exist in the workspace") from exc
        if stat.S_ISLNK(mode):
            raise MediaPipelineError("Media path must not traverse a symlink")
    return resolved_root, current


def _inspect_zip(source: IO[bytes], limits: MediaLimits, deadline: float, clock: Callable[[], float]) -> None:
    """Check ZIP central-directory metadata only; nothing is extracted or decompressed."""
    try:
        with zipfile.ZipFile(source) as archive:
            infos = archive.infolist()
            if len(infos) > limits.max_zip_entries:
                raise MediaPipelineError("Office archive has too many entries")
            total = 0
            for info in infos:
                if clock() > deadline:
                    raise MediaPipelineError("Media validation exceeded its time limit")
                name = info.filename
                if name.startswith("/") or ".." in name.split("/") or "\\" in name:
                    raise MediaPipelineError("Office archive contains an unsafe entry name")
                if info.flag_bits & 0x1:
                    raise MediaPipelineError("Encrypted Office archives are not supported")
                total += info.file_size
                if total > limits.max_zip_uncompressed_bytes:
                    raise MediaPipelineError("Office archive expands beyond the size limit")
                if info.compress_size and info.file_size // info.compress_size > limits.max_zip_ratio:
                    raise MediaPipelineError("Office archive compression ratio is suspicious")
    except zipfile.BadZipFile as exc:
        raise MediaPipelineError("Office file is not a valid ZIP container") from exc


def validate_media_file(
    workspace_root: Path | str,
    relative_path: str,
    *,
    limits: MediaLimits | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> MediaReport:
    """Validate one file inside a workspace. Raises MediaPipelineError on rejection."""
    limits = limits or MediaLimits()
    deadline = clock() + limits.timeout_seconds
    root, candidate = _confine(workspace_root, relative_path)
    suffix = candidate.suffix.lower()
    spec = _TYPES.get(suffix)
    if spec is None:
        raise MediaPipelineError("Unsupported media file extension")
    kind, mime, magic_ok = spec

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(candidate, flags)
    except OSError as exc:
        raise MediaPipelineError("Media file cannot be opened without following links") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise MediaPipelineError("Media path is not a regular file")
        if info.st_size == 0:
            raise MediaPipelineError("Media file is empty")
        if info.st_size > limits.limit_for(kind):
            raise MediaPipelineError(f"Media file exceeds the {kind} size limit")
        if root not in candidate.resolve(strict=True).parents:
            raise MediaPipelineError("Media path escapes the workspace")
        digest = hashlib.sha256()
        head = b""
        read = 0
        with os.fdopen(fd, "rb", closefd=False) as handle:
            while chunk := handle.read(1024 * 1024):
                if not head:
                    head = chunk[:_HEADER_BYTES]
                    if not magic_ok(head):
                        raise MediaPipelineError(f"File header does not match its {suffix} extension")
                read += len(chunk)
                if read > limits.limit_for(kind):
                    raise MediaPipelineError(f"Media file exceeds the {kind} size limit")
                if clock() > deadline:
                    raise MediaPipelineError("Media validation exceeded its time limit")
                digest.update(chunk)
            if suffix in (".docx", ".xlsx", ".pptx", ".odt"):
                handle.seek(0)
                _inspect_zip(handle, limits, deadline, clock)
    finally:
        os.close(fd)
    return MediaReport(relative_path, kind, mime, info.st_size, digest.hexdigest())


def discover_media_tools(
    path: str | Iterable[str] | None = None,
    *,
    names: Iterable[str] = MEDIA_TOOLS,
    workspace_root: Path | str | None = None,
) -> dict[str, ToolDiscovery]:
    """Locate optional tools on PATH read-only. Nothing is executed or required.

    A candidate is skipped when it lives under the workspace, in a relative or
    group/world-writable directory, or is not a regular executable file, since
    those locations can hold untrusted binaries.
    """
    if path is None:
        entries = os.environ.get("PATH", "").split(os.pathsep)
    elif isinstance(path, str):
        entries = path.split(os.pathsep)
    else:
        entries = list(path)
    workspace = Path(workspace_root).resolve() if workspace_root is not None else None
    found: dict[str, ToolDiscovery] = {}
    for name in names:
        result = ToolDiscovery(name, False, reason="not found")
        for entry in entries:
            if not entry or not os.path.isabs(entry):
                continue
            directory = Path(entry)
            candidate = directory / name
            try:
                real = candidate.resolve(strict=True)
                dir_mode = directory.stat().st_mode
                mode = real.stat().st_mode
            except OSError:
                continue
            if not stat.S_ISREG(mode) or not os.access(real, os.X_OK):
                continue
            if workspace is not None and (real == workspace or workspace in real.parents):
                result = ToolDiscovery(name, False, reason="inside workspace; ignored as untrusted")
                continue
            if dir_mode & (stat.S_IWGRP | stat.S_IWOTH) and not dir_mode & stat.S_ISVTX:
                result = ToolDiscovery(name, False, reason="writable directory; ignored as untrusted")
                continue
            result = ToolDiscovery(name, True, str(candidate))
            break
        found[name] = result
    return found
