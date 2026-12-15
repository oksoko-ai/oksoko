"""Validate and extract media in private, workspace-local directories."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

from oksoko.platform import get_platform
from oksoko.security import SecurityError

__all__ = [
    "MEDIA_TOOLS",
    "MediaExtractor",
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
    """A media file or extraction was rejected."""

    def __init__(self, message: str, *, code: str = "invalid_media", tool: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.tool = tool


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
    max_output_bytes: int = 16 * 1024 * 1024

    # Optional display cap for complete UTF-8 text. Binary and JSON results must stay intact.
    max_text_bytes: int | None = None
    max_zip_directory_bytes: int = 1024 * 1024

    def __post_init__(self) -> None:
        caps = (self.default_max_bytes, *self.max_bytes.values(), self.max_zip_entries,
                self.max_zip_uncompressed_bytes, self.max_zip_ratio, self.max_output_bytes, self.max_zip_directory_bytes)
        if any(type(cap) is not int or cap <= 0 for cap in caps):
            raise ValueError("Media byte and archive caps must be positive integers")
        if self.max_text_bytes is not None and (type(self.max_text_bytes) is not int or self.max_text_bytes <= 0):
            raise ValueError("Invalid media text limit")
        if type(self.timeout_seconds) not in (float, int) or not 0 < self.timeout_seconds <= 86400:
            raise ValueError("Invalid media timeout")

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


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _reject_link_components(path: Path) -> None:
    for component in (*reversed(path.parents), path):
        if _is_link(component.lstat()):
            raise MediaPipelineError("Media path must not traverse a symlink or reparse point")


def _confine(workspace_root: Path | str, relative_path: str) -> tuple[Path, Path]:
    """Return (root, candidate) after rejecting traversal and any symlink component."""
    if not isinstance(relative_path, str) or not relative_path or "\x00" in relative_path:
        raise MediaPipelineError("Media path must be a non-empty relative string")
    if any(char in relative_path for char in "\\:") or Path(relative_path).is_absolute():
        raise MediaPipelineError("Media path must be relative to the workspace")
    parts = relative_path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise MediaPipelineError("Media path must not contain empty, '.', or '..' components")
    root = Path(workspace_root).absolute()
    try:
        _reject_link_components(root)
        resolved_root = root.resolve(strict=True)
    except OSError as exc:
        raise MediaPipelineError("Workspace root is not accessible") from exc
    if not resolved_root.is_dir():
        raise MediaPipelineError("Workspace root is not a directory")
    current = resolved_root
    for part in parts:
        current = current / part
        try:
            info = current.lstat()
        except OSError as exc:
            raise MediaPipelineError("Media file does not exist in the workspace") from exc
        if _is_link(info):
            raise MediaPipelineError("Media path must not traverse a symlink or reparse point")
    return resolved_root, current


class _BoundedArchiveReader:
    """Cap ZipFile's initial central-directory allocation before it constructs ZipInfo objects."""

    def __init__(self, source, limit):
        self.source = source
        self.limit = limit
        self.seek = source.seek
        self.tell = source.tell
        self.seekable = source.seekable

    def read(self, size=-1):
        if size > self.limit:
            raise MediaPipelineError("Office archive directory exceeds its byte limit")
        data = self.source.read(self.limit + 1 if size < 0 else size)
        if len(data) > self.limit:
            raise MediaPipelineError("Office archive read exceeds its byte limit")
        return data


def _inspect_zip(source: IO[bytes], limits: MediaLimits, deadline: float, clock: Callable[[], float]) -> None:
    """Check ZIP central-directory metadata only; nothing is extracted or decompressed."""
    try:
        with zipfile.ZipFile(_BoundedArchiveReader(source, limits.max_zip_directory_bytes)) as archive:
            _check_zip_members(archive, limits, deadline, clock)
    except zipfile.BadZipFile as exc:
        raise MediaPipelineError("Office file is not a valid ZIP container") from exc


def _check_zip_members(archive: zipfile.ZipFile, limits: MediaLimits, deadline: float,
                       clock: Callable[[], float]) -> None:
    infos = archive.infolist()
    if len(infos) > limits.max_zip_entries:
        raise MediaPipelineError("Office archive has too many entries")
    total = 0
    for info in infos:
        if clock() > deadline:
            raise MediaPipelineError("Media validation exceeded its time limit", code="timeout")
        name = info.filename
        if name.startswith("/") or ".." in name.split("/") or "\\" in name:
            raise MediaPipelineError("Office archive contains an unsafe entry name")
        if info.flag_bits & 0x1:
            raise MediaPipelineError("Encrypted Office archives are not supported")
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise MediaPipelineError("Unsupported Office compression method")
        total += info.file_size
        if total > limits.max_zip_uncompressed_bytes:
            raise MediaPipelineError("Office archive expands beyond the size limit")
        if info.file_size > info.compress_size * limits.max_zip_ratio:
            raise MediaPipelineError("Office archive compression ratio is suspicious")


def _open_media(path: Path) -> int:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        _reject_link_components(path)
        return os.open(path, flags | getattr(os, "O_BINARY", 0))
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, directory_flags)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, directory_flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return os.open(path.name, flags, dir_fd=fd)
    finally:
        os.close(fd)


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

    try:
        fd = _open_media(candidate)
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
                    raise MediaPipelineError("Media validation exceeded its time limit", code="timeout")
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


# Apply the file limit in a fresh interpreter before exec. This avoids using
# preexec_fn in a process that can have multiple Oksoko threads.
_LIMITED_EXEC = """
import os, resource, sys
size = int(sys.argv[1])
_, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
size = min(size, hard) if hard != resource.RLIM_INFINITY else size
resource.setrlimit(resource.RLIMIT_FSIZE, (size, size))
os.execv(sys.argv[2], sys.argv[2:])
"""
_FFMPEG_INPUT = (
    "-protocol_whitelist", "file,pipe",
    "-format_whitelist", "wav,mp3,flac,ogg,mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi",
)
_IMAGE_CODERS = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".gif": "GIF", ".webp": "WEBP", ".bmp": "BMP"}
_MAGICK_POLICY = """<policymap>
  <policy domain="delegate" rights="none" pattern="*" />
  <policy domain="filter" rights="none" pattern="*" />
  <policy domain="path" rights="none" pattern="@*" />
  <policy domain="resource" name="width" value="16KP" />
  <policy domain="resource" name="height" value="16KP" />
  <policy domain="resource" name="memory" value="128MiB" />
  <policy domain="resource" name="map" value="128MiB" />
  <policy domain="resource" name="disk" value="0" />
  <policy domain="resource" name="list-length" value="32" />
</policymap>
"""


def _run_media_process(argv: list[str], *, cwd: Path, env: dict[str, str], shell: bool,
                       timeout: float, max_output_bytes: int) -> subprocess.CompletedProcess:
    if os.name != "posix" or shell:
        raise MediaPipelineError("A bounded media process runner is unavailable on this platform",
                                 code="unsupported_platform", tool=Path(argv[0]).name)
    with tempfile.TemporaryFile(dir=cwd) as stdout:
        command = [sys.executable, "-I", "-S", "-c", _LIMITED_EXEC, str(max_output_bytes + 1), *argv]
        with subprocess.Popen(command, cwd=cwd, env=env, shell=False, stdin=subprocess.DEVNULL,
                              stdout=stdout, stderr=subprocess.DEVNULL, start_new_session=True) as child:
            try:
                child.wait(timeout=timeout)
            finally:
                try:
                    get_platform().terminate_process_group(child.pid, grace_seconds=0.1)
                except OSError:
                    pass
                child.wait()
        stdout.seek(0)
        return subprocess.CompletedProcess(argv, child.returncode, stdout.read(max_output_bytes + 1))


def _trusted_tool_path(path: str | Path, root: Path, *, executable: bool) -> Path:
    """Validate a tool path; ValueError messages name the failed check but never include paths."""
    candidate = Path(path)
    if not candidate.is_absolute():
        raise ValueError("tool path is not absolute")
    if ".." in candidate.parts:
        raise ValueError("tool path contains a '..' component")
    if candidate == root or root in candidate.parents:
        raise ValueError("tool path is inside the workspace root")
    _reject_link_components(candidate)
    mode = candidate.stat().st_mode
    if not stat.S_ISREG(mode):
        raise ValueError("tool path is not a regular file")
    if mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise ValueError(f"tool file is group/world-writable (mode {stat.S_IMODE(mode):04o})")
    if executable and not os.access(candidate, os.X_OK):
        raise ValueError("tool file is not executable")
    for parent in candidate.parents:
        mode = parent.stat().st_mode
        if mode & (stat.S_IWGRP | stat.S_IWOTH) and not mode & stat.S_ISVTX:
            raise ValueError(
                "non-sticky group/world-writable parent directory "
                f"(mode {stat.S_IMODE(mode):04o})"
            )
        if executable and (os.pathsep in str(parent) or not str(parent)):
            raise ValueError("parent directory path contains the PATH separator")
    return candidate


class _OfficeText:
    """Streaming XMLParser target. Never construct an XML tree or expand a DTD."""

    def __init__(self, limit: int, archive_limit: int):
        self.limit = limit
        self.output = bytearray()
        self.shared_table = False
        self.strings: list[bytes] = []
        self.shared = bytearray()
        self.index = ""
        self.shared_cell = False
        self.capture = ""
        self.depth = 0
        self.archive_limit = archive_limit

    def doctype(self, *args):
        raise MediaPipelineError("Office XML must not contain a DTD")

    def start(self, tag, attrs):
        self.depth += 1
        if self.depth > 256:
            raise MediaPipelineError("Office XML nesting exceeds its limit")
        name = tag.rsplit("}", 1)[-1]
        if name == "c":
            self.shared_cell = attrs.get("t") == "s"
        if name in ("t", "v"):
            self.capture = name
            self.index = ""

    def _append(self, data):
        dest = self.shared if self.shared_table else self.output
        dest.extend(data[:max(0, self.limit - len(dest))])

    def data(self, text):
        if self.capture == "v" and self.shared_cell:
            if len(self.index) + len(text) > 12:
                raise MediaPipelineError("Invalid shared string index")
            self.index += text
        elif self.capture:
            self._append(text.encode("utf-8"))

    def end(self, tag):
        self.depth -= 1
        name = tag.rsplit("}", 1)[-1]
        if name == "v" and self.shared_cell:
            if not self.index.isdecimal() or int(self.index) >= len(self.strings):
                raise MediaPipelineError("Invalid shared string index")
            self._append(self.strings[int(self.index)])
        if name in ("v", "t"):
            self.capture = ""
        if self.shared_table and name == "si":
            # Bound table overhead as well as decompressed XML bytes.
            if len(self.strings) >= min(1_000_000, self.archive_limit // 4):
                raise MediaPipelineError("Office shared string table exceeds its limit")
            self.strings.append(bytes(self.shared))
            self.shared.clear()
        if not self.shared_table and name in ("p", "c"):
            self._append(b"\n")

    def close(self):
        return None


class MediaExtractor:
    """Extract Office XML locally or run optional tools against a validated snapshot.

    Configure per-category input limits with MediaLimits.max_bytes. For text,
    max_text_bytes truncates at a UTF-8 boundary. External tool output above
    max_output_bytes fails closed, including binary and structured results.

    Whisper requires an operator-trusted local OpenAI Whisper checkpoint.
    The default runner uses POSIX process groups and hard file-size limits.
    A replacement runner takes argv, cwd, env, shell, timeout, and max_output_bytes.
    """

    def __init__(self, workspace_root: Path | str, *, limits: MediaLimits | None = None,
                 binary_resolver: Callable[[str], str | Path | None] | None = None,
                 process_runner: Callable = _run_media_process,
                 whisper_model: str | Path | None = None) -> None:
        self.workspace_root = Path(workspace_root)
        self.limits = limits or MediaLimits()
        timeout = self.limits.timeout_seconds
        output = self.limits.max_output_bytes
        if (type(timeout) not in (int, float) or not 0 < timeout <= 86400 or not math.isfinite(timeout)
                or type(output) is not int or not 0 < output <= 1024 * 1024 * 1024):
            raise ValueError("Invalid media extraction limits")
        self.binary_resolver = binary_resolver
        self.process_runner = process_runner
        self.whisper_model = whisper_model

    def _binary(self, name: str, root: Path) -> Path:
        try:
            path = (self.binary_resolver(name) if self.binary_resolver is not None
                    else discover_media_tools(names=(name,), workspace_root=root)[name].path)
            if path is not None:
                return _trusted_tool_path(path, root, executable=True)
        except ValueError as exc:
            detail = f": {exc}" if str(exc) else ""
            raise MediaPipelineError(f"Unsafe executable path for {name}{detail}", code="unsafe_tool", tool=name) from None
        except (OSError, TypeError, MediaPipelineError):
            raise MediaPipelineError(f"Unsafe executable path for {name}", code="unsafe_tool", tool=name) from None
        raise MediaPipelineError(f"Required media tool is not installed: {name}", code="missing_tool", tool=name)

    def _remaining(self, deadline: float, tool: str | None = None) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise MediaPipelineError("Media extraction exceeded its time limit", code="timeout", tool=tool)
        return remaining

    def _snapshot(self, source: Path, destination: Path, report: MediaReport, deadline: float) -> None:
        digest = hashlib.sha256()
        size = 0
        with os.fdopen(_open_media(source), "rb") as original, destination.open("xb") as copy:
            info = os.fstat(original.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise MediaPipelineError("Media extraction requires a regular file without hard links")
            while chunk := original.read(1024 * 1024):
                self._remaining(deadline)
                size += len(chunk)
                if size > report.size_bytes:
                    raise MediaPipelineError("Media input changed during extraction")
                digest.update(chunk)
                copy.write(chunk)
        if size != report.size_bytes or digest.hexdigest() != report.sha256:
            raise MediaPipelineError("Media input changed during extraction")

    def _run(self, name: str, binary: Path, args: list[str], directory: Path, deadline: float, *,
             output: Path | None = None, path: Path | None = None) -> bytes:
        limit = self.limits.max_output_bytes
        env = {
            "HOME": str(directory), "TMPDIR": str(directory), "TEMP": str(directory), "TMP": str(directory),
            "XDG_CACHE_HOME": str(directory), "XDG_CONFIG_HOME": str(directory),
            "PATH": os.defpath if path is None else os.pathsep.join((str(path), os.defpath)),
            "LC_ALL": "C", "PYTHONUTF8": "1",
        }
        if name == "magick":
            env.update(MAGICK_CONFIGURE_PATH=str(directory), MAGICK_TEMPORARY_PATH=str(directory))
        try:
            result = self.process_runner([str(binary), *args], cwd=directory, env=env, shell=False,
                                         timeout=self._remaining(deadline, name), max_output_bytes=limit)
        except subprocess.TimeoutExpired:
            raise MediaPipelineError("Media extraction exceeded its time limit", code="timeout", tool=name) from None
        except (OSError, subprocess.SubprocessError):
            raise MediaPipelineError(f"Could not start {name}", code="tool_failed", tool=name) from None
        self._remaining(deadline, name)
        if len(result.stdout) > limit or result.returncode == -getattr(signal, "SIGXFSZ", 25):
            raise MediaPipelineError("Media output exceeds its byte limit", code="output_limit", tool=name)
        if output is not None:
            try:
                info = output.lstat()
            except OSError:
                info = None
            if info is not None:
                if _is_link(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise MediaPipelineError("Media tool produced an unsafe output file", code="invalid_output", tool=name)
                if info.st_size > limit:
                    raise MediaPipelineError("Media output exceeds its byte limit", code="output_limit", tool=name)
        if result.returncode:
            raise MediaPipelineError(f"{name} could not extract the media", code="tool_failed", tool=name)
        if output is None:
            return result.stdout
        try:
            with os.fdopen(_open_media(output), "rb") as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise MediaPipelineError("Media tool produced an unsafe output file", code="invalid_output", tool=name)
                data = handle.read(limit + 1)
        except OSError:
            raise MediaPipelineError(f"{name} did not produce a readable output file",
                                     code="invalid_output", tool=name) from None
        if len(data) > limit:
            raise MediaPipelineError("Media output exceeds its byte limit", code="output_limit", tool=name)
        self._remaining(deadline, name)
        return data

    @contextmanager
    def _prepare(self, relative_path: str, kinds: tuple[str, ...], tools: tuple[str, ...]):
        deadline = time.monotonic() + self.limits.timeout_seconds
        root, source = _confine(self.workspace_root, relative_path)
        report = validate_media_file(root, relative_path, limits=self.limits)
        self._remaining(deadline)
        if report.kind not in kinds:
            raise MediaPipelineError("This media type does not support the requested extraction")
        binaries = [self._binary(name, root) for name in tools]
        try:
            with tempfile.TemporaryDirectory(prefix=".oksoko-media-", dir=root) as temp:
                directory = Path(temp)
                snapshot = directory / ("input" + source.suffix.lower())
                self._snapshot(source, snapshot, report, deadline)
                yield directory, snapshot, binaries, deadline
        except OSError:
            raise MediaPipelineError("Could not use the workspace media directory", code="workspace_io") from None

    def extract_office_text(self, relative_path: str) -> str:
        """Extract the text of OOXML document, slide or worksheet parts in numeric order."""
        with self._prepare(relative_path, ("office",), ()) as (_, source, _, deadline):
            patterns = {".docx": r"word/document\.xml", ".pptx": r"ppt/slides/slide(\d{1,9})\.xml",
                        ".xlsx": r"xl/worksheets/sheet(\d{1,9})\.xml"}
            if source.suffix not in patterns:
                raise MediaPipelineError("Text extraction requires a DOCX, XLSX or PPTX archive")
            target = _OfficeText(min(self.limits.max_text_bytes or self.limits.max_output_bytes,
                                     self.limits.max_output_bytes), self.limits.max_zip_uncompressed_bytes)
            try:
                with source.open("rb") as stream, zipfile.ZipFile(
                    _BoundedArchiveReader(stream, self.limits.max_zip_directory_bytes)
                ) as archive:
                    _check_zip_members(archive, self.limits, deadline, time.monotonic)
                    parts = []
                    for name in archive.namelist():
                        match = re.fullmatch(patterns[source.suffix], name)
                        if match:
                            parts.append((int(match.group(1)) if match.groups() else 0, name))
                    if not parts or len(archive.namelist()) != len(set(archive.namelist())):
                        raise MediaPipelineError("Missing or ambiguous Office document parts")
                    names = [name for _, name in sorted(parts)]
                    if source.suffix == ".xlsx" and "xl/sharedStrings.xml" in archive.namelist():
                        names.insert(0, "xl/sharedStrings.xml")
                    for name in names:
                        target.shared_table = name == "xl/sharedStrings.xml"
                        parser = ET.XMLParser(target=target)
                        with archive.open(name) as member:
                            while chunk := member.read(16384):
                                self._remaining(deadline)
                                parser.feed(chunk)
                            parser.close()
                        self._remaining(deadline)
            except (ET.ParseError, zipfile.BadZipFile, zlib.error, ValueError, LookupError,
                    RuntimeError, EOFError):
                raise MediaPipelineError("Invalid Office document data") from None
            return target.output.decode("utf-8", errors="ignore").rstrip("\n")

    def extract_pdf_text(self, relative_path: str) -> str:
        with self._prepare(relative_path, ("pdf",), ("pdftotext",)) as (directory, source, binaries, deadline):
            data = self._run("pdftotext", binaries[0], ["-enc", "UTF-8", str(source), "-"], directory, deadline)
        return self._text(data, "pdftotext")

    def probe_media(self, relative_path: str) -> dict:
        with self._prepare(relative_path, ("audio", "video"), ("ffprobe",)) as (directory, source, binaries, deadline):
            data = self._run("ffprobe", binaries[0], ["-v", "error", *_FFMPEG_INPUT,
                             "-show_format", "-show_streams", "-of", "json", str(source)], directory, deadline)
        return self._json(data, "ffprobe")

    def _audio(self, binary: Path, source: Path, output: Path, deadline: float) -> bytes:
        return self._run("ffmpeg", binary, ["-nostdin", "-v", "error", *_FFMPEG_INPUT, "-i", str(source),
                         "-map", "0:a:0", "-map_metadata", "-1", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
                         "-f", "wav", str(output)], source.parent, deadline, output=output)

    def extract_audio(self, relative_path: str) -> bytes:
        """Extract the first audio stream as mono 16 kHz PCM WAV."""
        with self._prepare(relative_path, ("audio", "video"), ("ffmpeg",)) as (directory, source, binaries, deadline):
            return self._audio(binaries[0], source, directory / "audio.wav", deadline)

    def transcribe_audio(self, relative_path: str) -> str:
        with self._prepare(relative_path, ("audio", "video"), ("whisper", "ffmpeg")) as (
            directory, source, (whisper, ffmpeg), deadline,
        ):
            try:
                if self.whisper_model is None:
                    raise ValueError
                model = _trusted_tool_path(self.whisper_model, directory.parent, executable=False)
            except (OSError, ValueError, MediaPipelineError):
                raise MediaPipelineError("Whisper requires a trusted local model checkpoint",
                                         code="invalid_model", tool="whisper") from None
            # Whisper invokes ffmpeg itself. Use the validated executable even
            # when the operator's PATH contains another copy.
            if ffmpeg.name != "ffmpeg":
                raise MediaPipelineError("Whisper requires a validated executable named ffmpeg",
                                         code="unsafe_tool", tool="ffmpeg")
            audio = directory / "audio.wav"
            self._audio(ffmpeg, source, audio, deadline)
            data = self._run("whisper", whisper, ["--model", str(model), "--device", "cpu", "--threads", "1",
                             "--output_dir", str(directory), "--output_format", "txt", "--verbose", "False",
                             "--", str(audio)], directory, deadline, output=directory / "audio.txt", path=ffmpeg.parent)
        return self._text(data, "whisper")

    def _image(self, relative_path: str, output_format: str | None) -> bytes:
        with self._prepare(relative_path, ("image",), ("magick",)) as (directory, source, binaries, deadline):
            (directory / "policy.xml").write_text(_MAGICK_POLICY, encoding="ascii")
            image = f"{_IMAGE_CODERS[source.suffix]}:./{source.name}[0]"
            if output_format is None:
                args = ["identify", "-ping", "-format", '{"format":"%m","width":%w,"height":%h}', image]
            else:
                args = [image, "-strip", f"{output_format}:-"]
            return self._run("magick", binaries[0], args, directory, deadline)

    def inspect_image(self, relative_path: str) -> dict:
        """Read the format and dimensions of the first frame."""
        return self._json(self._image(relative_path, None), "magick")

    def convert_image(self, relative_path: str, *, output_format: str = "png") -> bytes:
        """Convert the first frame to PNG, JPEG, or WebP and strip metadata."""
        formats = {"png": "PNG", "jpeg": "JPEG", "jpg": "JPEG", "webp": "WEBP"}
        if not isinstance(output_format, str) or output_format not in formats:
            raise MediaPipelineError("Unsupported image output format")
        return self._image(relative_path, formats[output_format])

    def _text(self, data: bytes, tool: str) -> str:
        try:
            if self.limits.max_text_bytes and len(data) > self.limits.max_text_bytes:
                return data[:self.limits.max_text_bytes].decode("utf-8", errors="ignore")
            return data.decode("utf-8")
        except UnicodeError:
            raise MediaPipelineError(f"{tool} produced invalid UTF-8", code="invalid_output", tool=tool) from None

    @staticmethod
    def _json(data: bytes, tool: str) -> dict:
        try:
            value = json.loads(data)
            if isinstance(value, dict):
                return value
        except (ValueError, RecursionError):
            pass
        raise MediaPipelineError(f"{tool} produced invalid metadata", code="invalid_output", tool=tool)
