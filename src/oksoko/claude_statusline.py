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
from oksoko.models import AgentProfile, Availability, QuotaModelType, QuotaSnapshot, QuotaWindow, parse_iso
from oksoko.platform import PlatformAdapter, WindowsPlatform, get_platform

SOURCE = "claude_statusline"
STALE_SOURCE = f"{SOURCE}:stale"
MAX_BYTES = 64 * 1024
_PROFILE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_VERSION = re.compile(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}")
_WINDOWS = {"five_hour": "5h", "seven_day": "7d"}
_EVENT_WINDOWS = {
    "five_hour": "5h", "5h": "5h", "seven_day": "7d", "7d": "7d",
}
_EVENT_SNAPSHOT_WINDOWS = {"5h": "five_hour", "7d": "seven_day"}
MAX_RATE_LIMIT_EVENTS = 32


def utc_now_iso() -> str:
    # Distinguish observations made by both writers within the same second.
    return datetime.now(timezone.utc).isoformat()


def parse_rate_limit_event(event: object) -> dict | None:
    """Normalize a bounded Claude stream-json quota event without retaining its payload."""
    try:
        if isinstance(event, bytes):
            if len(event) > MAX_BYTES:
                return None
            event = json.loads(event, parse_constant=_reject_constant)
        elif isinstance(event, str):
            if len(event.encode("utf-8")) > MAX_BYTES:
                return None
            event = json.loads(event, parse_constant=_reject_constant)
        if not isinstance(event, dict) or event.get("type") != "rate_limit_event":
            return None
        info = event.get("rate_limit_info")
        if not isinstance(info, dict):
            return None
        status = info.get("status")
        if status not in {"allowed", "allowed_warning", "rejected"}:
            return None
        label = info.get("rateLimitType", info.get("window", info.get("rate_limit_type")))
        if not isinstance(label, str) or label not in _EVENT_WINDOWS:
            return None
        result = {"window": _EVENT_WINDOWS[label], "status": status}
        used = info.get("used_percentage", info.get("utilization"))
        if type(used) in (int, float) and 0 <= used <= 100:
            result["used_percentage"] = used
        reset_value = info.get("resetsAt", info.get("resets_at"))
        if reset_value is not None:
            reset, _ = _reset_time(reset_value)
            result["resets_at"] = reset
        return result
    except (ValueError, TypeError, OverflowError, OSError, UnicodeError, RecursionError):
        return None


class RateLimitAccumulator:
    """Bounded passive collection of normalized Claude rate-limit events."""

    def __init__(self, limit: int = MAX_RATE_LIMIT_EVENTS) -> None:
        self._limit = max(1, min(int(limit), MAX_RATE_LIMIT_EVENTS))
        self._events: list[dict] = []

    def feed(self, event: object, *, observed_at: str | None = None) -> bool:
        normalized = parse_rate_limit_event(event)
        if normalized is None:
            return False
        if len(self._events) >= self._limit:
            del self._events[0]
        if observed_at is not None:
            normalized["observed_at"] = observed_at
        self._events.append(normalized)
        return True

    @property
    def events(self) -> tuple[dict, ...]:
        return tuple(dict(event) for event in self._events)

    def __bool__(self) -> bool:
        return bool(self._events)

    def __len__(self) -> int:
        return len(self._events)


def write_rate_limit_observation(state_dir: Path, profile: str, events: object) -> bool:
    """Update the observed windows, preserving explicit rejections without inventing usage."""
    name = _snapshot_name(profile)
    try:
        iterator = iter(events)  # type: ignore[arg-type]
    except TypeError:
        return False
    updates: dict[str, dict] = {}
    written_at = utc_now_iso()
    for index, event in enumerate(iterator):
        if index >= MAX_RATE_LIMIT_EVENTS:
            break
        if not isinstance(event, dict):
            continue
        window = event.get("window")
        status = event.get("status")
        if not isinstance(window, str) or window not in _EVENT_SNAPSHOT_WINDOWS:
            continue
        if status not in ("allowed", "allowed_warning", "rejected"):
            continue
        key = _EVENT_SNAPSHOT_WINDOWS[window]
        used = event.get("used_percentage")
        has_usage = type(used) in (int, float) and 0 <= used <= 100
        if not has_usage and status != "rejected":
            continue
        try:
            reset, _ = _reset_time(event.get("resets_at"))
        except (ValueError, OverflowError, OSError):
            continue
        observed = parse_iso(event.get("observed_at", written_at))
        if observed is None or observed > datetime.fromisoformat(written_at) + timedelta(seconds=60):
            continue
        if key in updates:
            previous = updates[key]
            prior = parse_iso(previous.get("observed_at", written_at))
            if observed < prior or (observed == prior and previous.get("rejected")):
                continue
        updates[key] = {"resets_at": reset}
        if observed != parse_iso(written_at):
            updates[key]["observed_at"] = observed.isoformat()
        if has_usage:
            updates[key]["used_percentage"] = used
        if status == "rejected":
            updates[key]["rejected"] = True
    if not updates:
        return False
    snapshot = {
        "schema": 1,
        "source": SOURCE,
        "auth_profile": profile,
        "written_at": written_at,
        "claude_version": None,
        "windows": updates,
    }
    _write_snapshot(state_dir, name, snapshot)
    return True


def _write_snapshot(state_dir: Path, name: str, snapshot: dict) -> None:
    platform = get_platform()
    # Both observation sources update the same profile snapshot.
    if isinstance(platform, WindowsPlatform):
        with _windows_directory(platform, state_dir, create=True) as directory:
            lock_path = directory / ".rate-limit.lock"
            fd = platform.open_nofollow(lock_path, os.O_RDWR | os.O_CREAT)
            with os.fdopen(fd, "r+b") as lock:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("Unsafe telemetry lock")
                platform.lock_file(lock)
                try:
                    _merge_rate_limit_windows(state_dir, name, snapshot)
                finally:
                    platform.unlock_file(lock)
    else:
        with _posix_directory(platform, state_dir, create=True) as (_, dir_fd):
            platform.lock_directory(dir_fd, exclusive=True)
            _merge_rate_limit_windows(state_dir, name, snapshot)


def statusline_supported() -> bool:
    """Managed Claude accepts the status-line hook only where its POSIX shell form is verified."""
    return os.name != "nt"


def valid_statusline_profile(profile: str) -> bool:
    return _PROFILE.fullmatch(profile) is not None


# Reporting text for a profile without a status-line reading. It names no path, profile
# value or setting content, and never suggests that Oksoko edits Claude settings itself.
MISSING_UNSUPPORTED = (
    "Claude status-line measurement is unsupported on this platform; quota stays unknown."
    " Do not add a statusLine to Claude settings, managed Claude refuses it."
)
MISSING_DEFAULT = (
    "No Claude status-line reading for the default profile; quota stays unknown."
    " To measure it, add the statusLine shown by `oksoko doctor` to your Claude user settings yourself"
    " and use Claude interactively."
)
MISSING_ISOLATED = (
    "No Claude status-line reading for this isolated auth profile; quota stays unknown."
    " Readings from the default Claude profile are never used for it. To measure it, add the statusLine"
    " shown by `oksoko doctor` for this profile to the isolated profile's own settings yourself"
    " and use Claude interactively with that configuration."
)


def missing_statusline_message(account: str) -> str:
    """Explain a missing reading without exposing paths, values or settings."""
    if not statusline_supported():
        return MISSING_UNSUPPORTED
    return MISSING_DEFAULT if account == "default" else MISSING_ISOLATED


def _snapshot_name(profile: str) -> str:
    if not valid_statusline_profile(profile):
        raise ValueError("Invalid status-line profile")
    return f"{profile}.json"


@contextmanager
def _posix_directory(
    platform: PlatformAdapter, state_dir: Path, *, create: bool = False,
) -> Iterator[tuple[Path, int]]:
    if ".claude" in state_dir.parts:
        raise ValueError("Invalid telemetry state directory")
    if create:
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with ExitStack() as stack:
        fd = platform.open_directory(state_dir)
        stack.callback(os.close, fd)
        for part in (None, "telemetry", "claude"):
            if part is not None:
                if create:
                    try:
                        os.mkdir(part, mode=0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                fd = platform.open_directory(part, dir_fd=fd)
                stack.callback(os.close, fd)
            info = os.fstat(fd)
            if (not platform.is_owned_by_current_user(info) or info.st_mode & 0o022
                    or (create and part is not None and stat.S_IMODE(info.st_mode) != 0o700)):
                raise ValueError("Unsafe telemetry directory")
        yield state_dir / "telemetry" / "claude", fd


@contextmanager
def _windows_directory(platform: WindowsPlatform, state_dir: Path, *, create: bool = False) -> Iterator[Path]:
    from oksoko._windows import _pinned_path

    state_dir = platform.canonical_state_path(state_dir)
    if any(part.casefold() == ".claude" for part in state_dir.parts):
        raise ValueError("Invalid telemetry state directory")

    # Locate the nearest existing ancestor without following junctions or links.
    root = state_dir
    missing = []
    while True:
        try:
            info = platform.lstat(root)
            break
        except FileNotFoundError:
            if not create or root == root.parent:
                raise
            missing.append(root)
            root = root.parent
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("Unsafe telemetry directory")

    directory = state_dir / "telemetry" / "claude"
    with ExitStack() as stack:
        stack.enter_context(_pinned_path(root, ancestor_only=bool(missing)))
        # Also reject aliases such as DOS short names for the Claude config directory.
        if any(part.casefold() == ".claude" for part in root.resolve(strict=True).parts):
            raise ValueError("Invalid telemetry state directory")
        for path in (*reversed(missing), directory.parent, directory):
            try:
                info = platform.lstat(path)
            except FileNotFoundError:
                if not create:
                    raise
                path.mkdir(mode=0o700, exist_ok=True)
                info = platform.lstat(path)
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("Unsafe telemetry directory")
            stack.enter_context(_pinned_path(path))
        yield directory


def _reject_constant(_value: str) -> None:
    raise ValueError("Non-finite JSON number")


def _window(data: object) -> tuple[int | float, int, datetime]:
    if not isinstance(data, dict):
        raise ValueError("Invalid quota window")
    used = data.get("used_percentage")
    if type(used) not in (int, float) or not 0 <= used <= 100:
        used = data.get("utilization")
    if type(used) not in (int, float) or not 0 <= used <= 100:
        raise ValueError("Invalid quota window fields")
    reset, reset_dt = _reset_time(data.get("resets_at"))
    return used, reset, reset_dt


def _reset_time(reset_value: object) -> tuple[int, datetime]:
    if type(reset_value) in (int, float) and math.isfinite(reset_value):
        reset_dt = datetime.fromtimestamp(reset_value, timezone.utc)
    elif isinstance(reset_value, str):
        reset_dt = datetime.fromisoformat(
            reset_value[:-1] + "+00:00" if reset_value.endswith("Z") else reset_value
        )
        if reset_dt.tzinfo is None or reset_dt.utcoffset() is None:
            raise ValueError("Reset timestamp must include a timezone")
        reset_dt = reset_dt.astimezone(timezone.utc)
    else:
        raise ValueError("Invalid reset timestamp")
    # Keep the stored schema compatible with existing status-line snapshots.
    return int(reset_dt.timestamp()), reset_dt


def _snapshot_time(data: object, account: str) -> datetime:
    if (not isinstance(data, dict) or type(data.get("schema")) is not int or data["schema"] != 1
            or data.get("source") != SOURCE or data.get("auth_profile") != account
            or not isinstance(data.get("windows"), dict)
            or (observed := parse_iso(data.get("written_at"))) is None):
        raise ValueError("Invalid status-line snapshot")
    return observed


def _snapshot_window(value: object, written_at: datetime) -> tuple[int | float | None, datetime, bool, datetime]:
    if not isinstance(value, dict) or type(rejected := value.get("rejected", False)) is not bool:
        raise ValueError("Invalid status-line window")
    observed = parse_iso(value["observed_at"]) if "observed_at" in value else written_at
    if observed is None:
        raise ValueError("Invalid status-line window timestamp")
    if rejected and not ({"used_percentage", "utilization"} & value.keys()):
        _, reset = _reset_time(value.get("resets_at"))
        return None, reset, True, observed
    used, _, reset = _window(value)
    return used, reset, rejected, observed


def _merge_rate_limit_windows(state_dir: Path, name: str, snapshot: dict) -> None:
    observed_at = datetime.fromisoformat(snapshot["written_at"])
    updates = snapshot["windows"]
    try:
        previous = _read_snapshot(state_dir, name)
        previous_at = _snapshot_time(previous, snapshot["auth_profile"])
    except (OSError, ValueError, RecursionError):
        pass
    else:
        now = observed_at
        if observed_at < previous_at <= observed_at + timedelta(seconds=60):
            now = previous_at
            snapshot["written_at"] = previous["written_at"]
            for update in updates.values():
                update.setdefault("observed_at", observed_at.isoformat())
        for key, value in previous["windows"].items():
            if key not in _WINDOWS:
                continue
            try:
                used, reset, rejected, observed = _snapshot_window(value, previous_at)
            except (ValueError, OverflowError, OSError):
                continue
            if reset <= now or (observed - now).total_seconds() > 60:
                continue
            update = updates.get(key)
            if update is not None:
                _, update_reset = _reset_time(update["resets_at"])
                # An active rejection wins a timestamp tie against an allowed reading.
                clears_rejection = rejected and not update.get("rejected")
                update_at = parse_iso(update.get("observed_at")) or observed_at
                newer = update_at > observed or (update_at == observed and not clears_rejection)
                if newer and update_reset > now:
                    continue
            updates[key] = {"resets_at": int(reset.timestamp()), "observed_at": observed.isoformat()}
            if used is not None:
                updates[key]["used_percentage"] = used
            if rejected:
                updates[key]["rejected"] = True
    _atomic_write(state_dir, name, snapshot)


def _atomic_write(state_dir: Path, name: str, snapshot: dict) -> None:
    platform = get_platform()
    if isinstance(platform, WindowsPlatform):
        _write_windows_snapshot(platform, state_dir, name, snapshot)
        return
    with _posix_directory(platform, state_dir, create=True) as (directory, dir_fd):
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


def _write_windows_snapshot(platform: WindowsPlatform, state_dir: Path, name: str, snapshot: dict) -> None:
    from oksoko._windows import move

    with _windows_directory(platform, state_dir, create=True) as directory:
        target = directory / name
        try:
            info = platform.lstat(target)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Unsafe telemetry file")
            platform.verified_acl(target)

        fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".snapshot-")
        temporary = Path(tmp_path)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                # Check the inherited ACL before writing any telemetry.
                platform.verified_acl(temporary)
                json.dump(snapshot, stream, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            move(temporary, target, replace=True)
        finally:
            temporary.unlink(missing_ok=True)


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
            if value is None:
                continue
            try:
                used, reset, _ = _window(value)
            except (ValueError, OverflowError, OSError):
                continue
            windows[key] = {"used_percentage": used, "resets_at": reset}
            display.append(f"{label} {int(used)}%")
        version = data.get("version")
        _write_snapshot(resolve_paths().state_dir, name, {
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
    platform = get_platform()
    with ExitStack() as stack:
        if isinstance(platform, WindowsPlatform):
            directory = stack.enter_context(_windows_directory(platform, state_dir))
            path = directory / name
            info = platform.lstat(path)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Unsafe telemetry file")
            fd = platform.open_nofollow(path, os.O_RDONLY)
        else:
            _, dir_fd = stack.enter_context(_posix_directory(platform, state_dir))
            fd = platform.open_nofollow(name, os.O_RDONLY, dir_fd=dir_fd, nonblocking=True)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Unsafe telemetry file")
            if not isinstance(platform, WindowsPlatform) and (
                    not platform.is_owned_by_current_user(info) or info.st_mode & 0o022):
                raise ValueError("Unsafe telemetry file")
            raw = stream.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ValueError("Telemetry file is too large")
    return json.loads(raw, parse_constant=_reject_constant)


def _ttl_seconds() -> int:
    try:
        ttl = int(os.environ.get("OKSOKO_CLAUDE_STATUSLINE_TTL_SECONDS", "1800"))
    except ValueError:
        return 1800
    return ttl if 60 <= ttl <= 1800 else 1800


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
    roots = [state_dir]
    if (profile_id, account) == ("claude", "default"):
        shared = shared_default_claude_statusline_state()
        if shared is not None and shared != state_dir:
            roots.append(shared)
    scope = {
        "quota_model": QuotaModelType.SUBSCRIPTION,
        "quota_pool": quota_pool,
        "auth_profile": account,
        "account_scope": account,
    }

    def unknown(reason: str, message: str | None = None) -> QuotaSnapshot:
        return QuotaSnapshot(profile_id, Availability.UNKNOWN, source=f"{SOURCE}:{reason}",
                             confidence="unknown", observed_at=now.isoformat(), error_message=message, **scope)

    ttl = _ttl_seconds()
    selected: dict[str, tuple[datetime, bool, QuotaWindow]] = {}
    invalid_window = False
    failure = None
    latest = None
    for root in roots:
        try:
            data = _read_snapshot(root, _snapshot_name(account))
            observed = _snapshot_time(data, account)
            if (observed - now).total_seconds() > 60:
                failure = failure or unknown("clock_skew", "Status-line observation is more than 60 seconds in the future")
                continue
        except (FileNotFoundError, json.JSONDecodeError, UnicodeError, RecursionError):
            failure = failure or unknown("missing", missing_statusline_message(account))
            continue
        except (OSError, ValueError):
            failure = failure or unknown("invalid")
            continue
        for key, value in data["windows"].items():
            if key not in _WINDOWS:
                continue
            try:
                used, reset, rejected, at = _snapshot_window(value, observed)
                if (at - now).total_seconds() > 60:
                    raise ValueError("Status-line window is in the future")
                fresh_until = reset if rejected else at + timedelta(seconds=ttl)
            except (ValueError, OverflowError, OSError):
                invalid_window = True
                continue
            if reset <= now or (key in selected and selected[key][:2] >= (at, rejected)):
                continue
            selected[key] = (at, rejected, QuotaWindow(
                _WINDOWS[key], remaining_pct=100 - used if used is not None else None,
                used=used, reset_at=reset.strftime("%Y-%m-%dT%H:%M:%SZ"),
                rejected=rejected, fresh_until=fresh_until.isoformat(),
            ))
        if latest is None or observed > latest:
            latest = observed
            written_at = data["written_at"]
    if latest is None:
        return failure or unknown("missing", missing_statusline_message(account))
    windows = [entry[2] for entry in selected.values()]
    try:
        deadline = max([latest + timedelta(seconds=ttl)] + [parse_iso(w.fresh_until) for w in windows])
    except OverflowError:
        return unknown("invalid")
    if invalid_window and not windows:
        return unknown("invalid")

    if now > deadline:
        if not allow_stale:
            return unknown("stale")
        return QuotaSnapshot(
            profile_id, Availability.AVAILABLE if windows else Availability.UNKNOWN, observed_at=written_at,
            ttl_seconds=0, fresh_until=deadline.isoformat(),
            source=STALE_SOURCE, confidence="low", windows=tuple(windows), **scope,
        )
    snapshot = QuotaSnapshot(
        profile_id, Availability.UNKNOWN, observed_at=written_at,
        ttl_seconds=math.ceil((deadline - now).total_seconds()), fresh_until=deadline.isoformat(),
        source=SOURCE, confidence="unknown", windows=tuple(windows), **scope,
    )
    return snapshot.statusline_at(now)
