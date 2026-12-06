"""Offline-first release status and explicit updates of owned source wrappers."""

from __future__ import annotations

import http.client
import json
import os
import queue
import re
import sqlite3
import ssl
import stat
import tempfile
import threading
import time
from pathlib import Path

from oksoko import __version__
from oksoko.config import OksokoPaths
from oksoko.platform import get_platform
from oksoko.store import StoreError, has_managed_worker_marker, is_managed_worker_readonly

_REPOSITORY = "oksoko-ai/oksoko"
_RELEASE_PREFIX = f"https://github.com/{_REPOSITORY}/releases/tag/v"
_API_PREFIX = f"/repos/{_REPOSITORY}/releases"
_VERSION = re.compile(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}")
_HTTP_TIMEOUT = 12
_RESPONSE_LIMIT = 256 * 1024
_CACHE_LIMIT = 1024
_CACHE_TTL = 24 * 60 * 60
_REQUEST_LOCK = threading.Lock()


class UpdateError(ValueError):
    """An update could not be safely checked or applied."""


def parse_version(value: object) -> tuple[int, ...]:
    if not isinstance(value, str) or not _VERSION.fullmatch(value):
        raise UpdateError("Expected a stable version in MAJOR.MINOR.PATCH format.")
    return tuple(map(int, value.split(".")))


def require_update_control(paths: OksokoPaths) -> None:
    try:
        managed = is_managed_worker_readonly(paths.db_file)
    except (StoreError, sqlite3.DatabaseError, OSError, ValueError) as exc:
        raise UpdateError("Could not verify this is an owner session. Retry when Oksoko state is idle.") from exc
    if managed:
        raise UpdateError("Managed workers cannot refresh or apply Oksoko updates.")


def _read_release(endpoint: str) -> str:
    # Use HTTPS directly. No proxy discovery, authentication, cookies, or redirects.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    connection = http.client.HTTPSConnection("api.github.com", timeout=_HTTP_TIMEOUT, context=context)
    try:
        connection.request("GET", endpoint, headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "Oksoko-Updater",
        })
        with connection.getresponse() as response:
            if response.status != 200:
                raise UpdateError("The official GitHub release could not be read.")
            body = response.read(_RESPONSE_LIMIT + 1)
    finally:
        connection.close()
    if len(body) > _RESPONSE_LIMIT:
        raise UpdateError("The official GitHub release response was too large.")
    release = json.loads(body)
    if not isinstance(release, dict) or release.get("draft") is not False or release.get("prerelease") is not False:
        raise UpdateError("GitHub did not return a published stable release.")
    tag = release.get("tag_name")
    if not isinstance(tag, str) or not tag.startswith("v"):
        raise UpdateError("The official GitHub release tag is invalid.")
    version = tag[1:]
    parse_version(version)
    if release.get("html_url") != _RELEASE_PREFIX + version:
        raise UpdateError("The official GitHub release URL did not match the tag.")
    return version


def resolve_release(version: str | None = None) -> str:
    """Read only the official latest release or the exact requested stable release."""
    if version is not None:
        parse_version(version)
    endpoint = _API_PREFIX + ("/latest" if version is None else f"/tags/v{version}")
    if not _REQUEST_LOCK.acquire(blocking=False):
        raise UpdateError("An Oksoko release request is already in progress.")
    result = queue.Queue(maxsize=1)

    def request() -> None:
        latest = None
        try:
            latest = _read_release(endpoint)
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            pass
        finally:
            _REQUEST_LOCK.release()
            result.put(latest)

    # Socket timeouts do not bound DNS or the total time spent reading a response.
    # One daemon request may continue after the caller's deadline. It cannot write state.
    try:
        threading.Thread(target=request, daemon=True).start()
    except RuntimeError as exc:
        _REQUEST_LOCK.release()
        raise UpdateError("Could not start the official release request.") from exc
    try:
        latest = result.get(timeout=_HTTP_TIMEOUT)
    except queue.Empty as exc:
        raise UpdateError("The official GitHub release request timed out.") from exc
    if latest is None or (version is not None and version != latest):
        raise UpdateError("Could not verify the published stable release on the official GitHub repository.")
    return latest


def _cache_path(paths: OksokoPaths, *, create: bool = False) -> Path:
    platform = get_platform()
    directory = paths.state_dir / "telemetry"
    for root in (paths.state_dir, directory):
        if create:
            root.mkdir(mode=0o700, parents=root == paths.state_dir, exist_ok=True)
        info = platform.lstat(root)
        if not stat.S_ISDIR(info.st_mode) or not platform.verify_owned_path(root, info):
            raise UpdateError("Unsafe update cache directory.")
        if os.name == "posix" and info.st_mode & 0o022:
            raise UpdateError("Unsafe update cache permissions.")
    return directory / "update-status.json"


def _cached_version(paths: OksokoPaths) -> str | None:
    try:
        path = _cache_path(paths)
        platform = get_platform()
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        with os.fdopen(platform.open_nofollow(path, flags, nonblocking=True), "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return None
            if not platform.verify_owned_path(path, info):
                return None
            data = handle.read(_CACHE_LIMIT + 1)
        if len(data) > _CACHE_LIMIT:
            return None
        cached = json.loads(data)
        if not isinstance(cached, dict) or type(cached.get("checked_at")) is not int:
            return None
        if not 0 <= time.time() - cached["checked_at"] <= _CACHE_TTL:
            return None
        version = cached.get("latest_version")
        parse_version(version)
        return version
    except (OSError, ValueError, OverflowError, RecursionError):
        return None


def _write_cache(paths: OksokoPaths, latest: str) -> None:
    temporary = None
    try:
        path = _cache_path(paths, create=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as handle:
            temporary = Path(handle.name)
            json.dump({"checked_at": int(time.time()), "latest_version": latest}, handle)
        os.replace(temporary, path)
    except (OSError, ValueError):
        pass
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def get_update_status(paths: OksokoPaths, *, refresh: bool = False) -> dict:
    """Return a bounded status report. Use only local evidence by default."""
    from oksoko.update_install import supports_apply

    latest = None
    if refresh:
        try:
            require_update_control(paths)
        except UpdateError:
            pass
        else:
            try:
                latest = resolve_release()
            except UpdateError:
                pass
            else:
                _write_cache(paths, latest)
    else:
        latest = _cached_version(paths)

    status = "unknown"
    try:
        if latest is not None:
            status = "available" if parse_version(latest) > parse_version(__version__) else "current"
    except UpdateError:
        latest = None
    return {
        "status": status,
        "current_version": __version__,
        "latest_version": latest,
        "release_url": _RELEASE_PREFIX + latest if latest is not None else None,
        "apply_supported": not has_managed_worker_marker() and supports_apply(),
    }


def apply_update(paths: OksokoPaths, version: str, *, confirm: bool = False) -> dict:
    """Install a specific newer stable release after explicit owner confirmation."""
    from oksoko.update_install import _install_release

    if not confirm:
        raise UpdateError("Pass --confirm to apply an Oksoko update.")
    if parse_version(version) <= parse_version(__version__):
        raise UpdateError("Choose a stable release newer than the running Oksoko version.")
    require_update_control(paths)
    return _install_release(version)
