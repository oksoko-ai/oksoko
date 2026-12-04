"""Write and read the opt-in Claude Code status-line snapshot."""

from __future__ import annotations

import json
import math
import os
import re
import stat
import tempfile
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import BinaryIO, Iterator

from oksoko.config import resolve_paths, shared_default_claude_statusline_state
from oksoko.models import AgentProfile, Availability, QuotaModelType, QuotaSnapshot, QuotaWindow, parse_iso, utc_now_iso

SOURCE = "claude_statusline"
MAX_BYTES = 64 * 1024
_PROFILE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_VERSION = re.compile(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}")
_WINDOWS = {"five_hour": "5h", "seven_day": "7d"}


def valid_statusline_profile(profile: str) -> bool:
    return _PROFILE.fullmatch(profile) is not None


def _snapshot_name(profile: str) -> str:
    if not valid_statusline_profile(profile):
        raise ValueError("Invalid status-line profile")
    return f"{profile}.json"


@contextmanager
def _directory(state_dir: Path, *, create: bool = False) -> Iterator[tuple[Path, int]]:
    if ".claude" in state_dir.parts:
        raise ValueError("Invalid telemetry state directory")
    if create:
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        fd = os.open(state_dir, flags)
        stack.callback(os.close, fd)
        for part in (None, "telemetry", "claude"):
            if part is not None:
                if create:
                    try:
                        os.mkdir(part, mode=0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                fd = os.open(part, flags, dir_fd=fd)
                stack.callback(os.close, fd)
            info = os.fstat(fd)
            if (info.st_uid != os.geteuid() or info.st_mode & 0o022
                    or (create and part is not None and stat.S_IMODE(info.st_mode) != 0o700)):
                raise ValueError("Unsafe telemetry directory")
        yield state_dir / "telemetry" / "claude", fd


def _reject_constant(_value: str) -> None:
    raise ValueError("Non-finite JSON number")


def _window(data: object) -> tuple[int | float, int, datetime]:
    if not isinstance(data, dict):
        raise ValueError("Invalid quota window")
    used = data.get("used_percentage")
    reset = data.get("resets_at")
    # The range comparison also rejects NaN and infinities.
    if type(used) not in (int, float) or not 0 <= used <= 100 or type(reset) is not int:
        raise ValueError("Invalid quota window fields")
    return used, reset, datetime.fromtimestamp(reset, timezone.utc)


def _atomic_write(state_dir: Path, name: str, snapshot: dict) -> None:
    with _directory(state_dir, create=True) as (directory, dir_fd):
        fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".snapshot-")
        tmp_name = Path(tmp_path).name
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(snapshot, stream, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            os.fsync(dir_fd)
        finally:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except FileNotFoundError:
                pass


def write_statusline(profile: str, passthrough: bool, stdin: BinaryIO, stdout: BinaryIO) -> int:
    raw = None
    output = b"Claude quota unavailable\n"
    try:
        raw = stdin.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("Status-line input is too large")
        name = _snapshot_name(profile)
        data = json.loads(raw, parse_constant=_reject_constant)
        if not isinstance(data, dict):
            raise ValueError("Invalid status-line input")
        limits = data.get("rate_limits")
        if limits is None:
            limits = {}
        if not isinstance(limits, dict):
            raise ValueError("Invalid rate limits")
        windows = {}
        display = []
        for key, label in _WINDOWS.items():
            value = limits.get(key)
            if value is None or (isinstance(value, dict) and
                                 (value.get("used_percentage") is None or value.get("resets_at") is None)):
                continue
            used, reset, _ = _window(value)
            windows[key] = {"used_percentage": used, "resets_at": reset}
            display.append(f"{label} {int(used)}%")
        version = data.get("version")
        _atomic_write(resolve_paths().state_dir, name, {
            "schema": 1,
            "source": SOURCE,
            "auth_profile": profile,
            "written_at": utc_now_iso(),
            "claude_version": version if isinstance(version, str) and _VERSION.fullmatch(version) else None,
            "windows": windows,
        })
        if display:
            output = (" · ".join(display) + "\n").encode("utf-8")
    except (OSError, ValueError, OverflowError, RuntimeError):
        pass
    if passthrough and raw is not None and len(raw) <= MAX_BYTES:
        output = raw
    try:
        pending = memoryview(output)
        while pending:
            written = stdout.write(pending)
            if not written:
                break
            pending = pending[written:]
        stdout.flush()
    except OSError:
        pass
    return 0


def _read_snapshot(state_dir: Path, name: str) -> object:
    with _directory(state_dir) as (_, dir_fd):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o022 or info.st_nlink != 1):
                raise ValueError("Unsafe telemetry file")
            raw = stream.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ValueError("Telemetry file is too large")
    return json.loads(raw, parse_constant=_reject_constant)


def _ttl_seconds() -> int:
    try:
        ttl = int(os.environ.get("OKSOKO_CLAUDE_STATUSLINE_TTL_SECONDS", "300"))
    except ValueError:
        return 300
    return ttl if 60 <= ttl <= 1800 else 300


def read_quota(state_dir: Path, profile: AgentProfile, *, now: datetime | None = None) -> QuotaSnapshot:
    return _read_profile(state_dir, profile.profile_id, profile.auth_profile, profile.effective_quota_pool,
                         now=now or datetime.now(timezone.utc), allow_stale=False)


def read_last_reading(
    state_dir: Path, profile_id: str, auth_profile: str, quota_pool: str, *, now: datetime | None = None,
) -> QuotaSnapshot:
    """Return the last status-line reading for display, even past its TTL.

    A reading older than the TTL keeps its unexpired windows but is never fresh,
    so it must not be used for admission or routing.
    """
    return _read_profile(state_dir, profile_id, auth_profile, quota_pool,
                         now=now or datetime.now(timezone.utc), allow_stale=True)


def _read_profile(state_dir: Path, profile_id: str, account: str, quota_pool: str, *,
                  now: datetime, allow_stale: bool) -> QuotaSnapshot:
    local = _read(state_dir, profile_id, account, quota_pool, now=now, allow_stale=allow_stale)
    if (profile_id, account) != ("claude", "default"):
        return local
    shared_root = shared_default_claude_statusline_state()
    if shared_root is None or shared_root == state_dir:
        return local
    shared = _read(shared_root, profile_id, account, quota_pool, now=now, allow_stale=allow_stale)
    if shared.windows:
        shared_at = parse_iso(shared.observed_at)
        local_at = parse_iso(local.observed_at) if local.windows else None
        if shared_at is not None and (local_at is None or shared_at > local_at):
            return shared
    return local


def _read(state_dir: Path, profile_id: str, account: str, quota_pool: str, *,
          now: datetime, allow_stale: bool) -> QuotaSnapshot:
    scope = {
        "quota_model": QuotaModelType.SUBSCRIPTION,
        "quota_pool": quota_pool,
        "auth_profile": account,
        "account_scope": account,
    }

    def unknown(reason: str, message: str | None = None) -> QuotaSnapshot:
        return QuotaSnapshot(profile_id, Availability.UNKNOWN, source=f"{SOURCE}:{reason}",
                             confidence="unknown", observed_at=now.isoformat(), error_message=message, **scope)

    try:
        data = _read_snapshot(state_dir, _snapshot_name(account))
    except (FileNotFoundError, json.JSONDecodeError, UnicodeError, RecursionError):
        return unknown("missing")
    except (OSError, ValueError):
        return unknown("invalid")

    if (not isinstance(data, dict) or type(data.get("schema")) is not int or data["schema"] != 1
            or data.get("source") != SOURCE or data.get("auth_profile") != account
            or not isinstance(data.get("windows"), dict)):
        return unknown("invalid")
    written_at = data.get("written_at")
    observed = parse_iso(written_at)
    if observed is None:
        return unknown("invalid")
    windows = []
    try:
        for key, value in data["windows"].items():
            if key not in _WINDOWS:
                raise ValueError("Unknown quota window")
            used, _, reset = _window(value)
            if reset > now:
                windows.append(QuotaWindow(_WINDOWS[key], remaining_pct=100 - used, used=used,
                                           reset_at=reset.strftime("%Y-%m-%dT%H:%M:%SZ")))
    except (OSError, ValueError, OverflowError):
        return unknown("invalid")

    age = (now - observed).total_seconds()
    if age < -60:
        return unknown("clock_skew", "Status-line observation is more than 60 seconds in the future")
    ttl = _ttl_seconds()
    if age > ttl:
        if not allow_stale:
            return unknown("stale")
        return QuotaSnapshot(
            profile_id, Availability.AVAILABLE if windows else Availability.UNKNOWN, observed_at=written_at,
            ttl_seconds=0, fresh_until=(observed + timedelta(seconds=ttl)).isoformat(),
            source=f"{SOURCE}:stale", confidence="low", windows=tuple(windows), **scope,
        )
    snapshot = QuotaSnapshot(
        profile_id, Availability.UNKNOWN, observed_at=written_at,
        ttl_seconds=math.ceil(ttl - age), fresh_until=(observed + timedelta(seconds=ttl)).isoformat(),
        source=SOURCE, confidence="unknown", windows=tuple(windows), **scope,
    )
    return snapshot.statusline_at(now)
