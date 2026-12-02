"""OS-specific Platform Adapter abstraction for Linux and macOS (Apple Silicon & Intel).

Isolates filesystem paths, binary discovery paths, file locking, process-group
termination, and service manager metadata so Oksoko Core stays OS-independent.
"""

from __future__ import annotations

import ctypes
import os
import platform as std_platform
import re
import signal
import struct
import subprocess
import sys
import time
from abc import ABC, abstractmethod
from enum import Enum
from pathlib import Path
from typing import Any, Mapping


class ProcessIdentity(Enum):
    MATCH = "match"
    REUSED = "reused"
    UNKNOWN = "unknown"


def compare_process_identity(recorded: str | None, current: str | None) -> ProcessIdentity:
    """Compare only complete start IDs of the same generation and platform."""
    if not recorded or not current:
        return ProcessIdentity.UNKNOWN

    def format_of(value: str) -> str | None:
        if re.fullmatch(r"darwin:[A-Za-z0-9-]+:[0-9]+:[0-9]{1,6}", value):
            return "darwin"
        if re.fullmatch(r"(?:[A-Za-z0-9-]+):[0-9]+", value):
            return "linux"
        # Legacy Darwin ps output has second granularity and no boot identity.
        return None

    kind = format_of(recorded)
    if kind is None or kind != format_of(current):
        return ProcessIdentity.UNKNOWN
    return ProcessIdentity.MATCH if recorded == current else ProcessIdentity.REUSED


# If the supervisor dies before registration, closing the pipe aborts startup.
_START_GATE = """
import os
import signal
import subprocess
import sys
import time

gate = int(sys.argv[1])
ack = int(sys.argv[2])
term_received = False

def _on_term(*_):
    global term_received
    term_received = True

def _cancel_gate(*_):
    raise SystemExit(125)

signal.signal(signal.SIGTERM, _cancel_gate)
authorized = os.read(gate, 1)
os.close(gate)
signal.signal(signal.SIGTERM, _on_term)
if authorized != b"1" or term_received:
    sys.exit(125)
try:
    agent = subprocess.Popen(sys.argv[3:])
except OSError as exc:
    print(exc, file=sys.stderr)
    sys.exit(127)
try:
    os.write(ack, b"1")
except BrokenPipeError:
    # A dead supervisor must not leave a newly spawned CLI unattended.
    term_received = True
finally:
    os.close(ack)
if term_received:
    try:
        if os.getpgrp() == os.getpid():
            os.killpg(os.getpgrp(), signal.SIGTERM)
        else:
            agent.terminate()
        agent.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        if os.getpgrp() == os.getpid():
            os.killpg(os.getpgrp(), signal.SIGKILL)
        agent.kill()
    except ProcessLookupError:
        pass
rc = agent.wait()
leader = os.getpid()

def group_has_members():
    if sys.platform.startswith("linux"):
        for name in os.listdir("/proc"):
            if not name.isdecimal() or int(name) == leader:
                continue
            try:
                with open("/proc/" + name + "/stat", "rb") as source:
                    fields = source.read().rsplit(b")", 1)[1].split()
                if int(fields[2]) == leader and fields[0] not in (b"Z", b"X", b"x"):
                    return True
            except (OSError, IndexError, ValueError):
                continue
        return False
    try:
        result = subprocess.run(
            ["/bin/ps", "-axo", "pid=,pgid=,stat="], stdin=subprocess.DEVNULL, capture_output=True, text=True,
            start_new_session=True, check=True, timeout=1,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return True
    uncertain = False
    for line in result.stdout.splitlines():
        parts = line.split()
        if not parts:
            continue
        if len(parts) < 3 or not parts[0].isdecimal() or not parts[1].isdecimal():
            uncertain = True
            continue
        if int(parts[1]) == leader and int(parts[0]) != leader and not parts[2].startswith("Z"):
            return True
    return uncertain

stop_at = None
while group_has_members():
    if term_received and os.getpgrp() == leader:
        if stop_at is None:
            os.killpg(leader, signal.SIGTERM)
            stop_at = time.monotonic() + 0.5
        elif time.monotonic() >= stop_at:
            os.killpg(leader, signal.SIGKILL)
    time.sleep(0.05)
sys.exit(rc if rc >= 0 else 128 - rc)
"""


class PlatformAdapter(ABC):
    """Abstract interface for OS-specific paths, locking, process control, and services."""

    os_family: str = "unknown"

    def __init__(self, arch: str | None = None) -> None:
        self.arch = arch or std_platform.machine() or "unknown"

    @property
    @abstractmethod
    def service_manager(self) -> str:
        """Primary user-level service manager name on this OS."""

    @abstractmethod
    def resolve_dirs(
        self, home: Path, env: Mapping[str, str]
    ) -> tuple[Path, Path, Path]:
        """Return (config_dir, data_dir, state_dir) for Oksoko."""

    @abstractmethod
    def candidate_bin_dirs(self, home: Path) -> list[Path]:
        """Return ordered fallback directories for discovering agent CLI binaries."""

    @abstractmethod
    def is_pid_alive(self, pid: int | None) -> bool:
        """Return True if process `pid` appears to be alive."""

    @abstractmethod
    def is_process_group_alive(self, pgid: int | None) -> bool:
        """Return True if any process in process group `pgid` is still alive."""

    def process_start_id(self, pid: int | None) -> str | None:
        """Return an OS-level process start identity token (detects PID reuse & reboots)."""
        return None

    def parent_pid(self, pid: int | None) -> int | None:
        """Return parent PID of `pid`, or None if unavailable."""
        return None

    def ancestor_pids(self, pid: int | None = None, max_depth: int = 32) -> list[int]:
        """Walk process parent chain up to `max_depth` ancestors."""
        cur = os.getpid() if pid is None else pid
        chain: list[int] = []
        seen: set[int] = set()
        while cur and cur > 1 and cur not in seen and len(chain) < max_depth:
            seen.add(cur)
            chain.append(cur)
            ppid = self.parent_pid(cur)
            if ppid is None or ppid <= 1 or ppid == cur:
                break
            cur = ppid
        return chain

    @abstractmethod
    def terminate_process_group(self, pid: int, grace_seconds: float = 3.0) -> bool:
        """Gracefully terminate a child process group; return True only when verified stopped."""

    @abstractmethod
    def lock_file(self, file_obj: Any) -> None:
        """Acquire an exclusive advisory lock on an open file object."""

    @abstractmethod
    def unlock_file(self, file_obj: Any) -> None:
        """Release an advisory lock on an open file object."""

    def lock_directory(self, fd: int, *, exclusive: bool, blocking: bool = True) -> None:
        """Lock a stable POSIX directory without creating a lock-file path."""
        import fcntl

        flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        if not blocking:
            flags |= fcntl.LOCK_NB
        fcntl.flock(fd, flags)

    def info(self) -> dict[str, str]:
        return {
            "os_family": self.os_family,
            "sys_platform": sys.platform,
            "arch": self.arch,
            "service_manager": self.service_manager,
            "process_isolation": "posix_process_group",
        }


class PosixPlatformAdapter(PlatformAdapter):
    """Shared POSIX implementation for Linux and macOS."""

    def is_pid_alive(self, pid: int | None) -> bool:
        if pid is None or pid <= 0:
            return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def is_process_group_alive(self, pgid: int | None) -> bool:
        if pgid is None or pgid <= 0:
            return False
        try:
            os.killpg(pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    def terminate_process_group(self, pid: int, grace_seconds: float = 3.0) -> bool:
        if pid <= 0:
            return True
        if pid == os.getpgrp():
            # Never signal Oksoko's own process group; callers treat False as unverified termination.
            return False
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            return True
        except (PermissionError, OSError):
            return not self.is_process_group_alive(pid)

        deadline = time.monotonic() + max(0.1, grace_seconds)
        while time.monotonic() < deadline:
            if not self.is_process_group_alive(pid):
                return True
            time.sleep(0.05)

        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            return True
        except (PermissionError, OSError):
            pass

        kill_deadline = time.monotonic() + 1.0
        while time.monotonic() < kill_deadline:
            if not self.is_process_group_alive(pid):
                return True
            time.sleep(0.05)
        return not self.is_process_group_alive(pid)

    def lock_file(self, file_obj: Any) -> None:
        import fcntl

        fcntl.flock(file_obj.fileno(), fcntl.LOCK_EX)

    def unlock_file(self, file_obj: Any) -> None:
        import fcntl

        fcntl.flock(file_obj.fileno(), fcntl.LOCK_UN)


def configured_xdg_path(env: Mapping[str, str], name: str) -> Path | None:
    """Only absolute XDG base paths can override platform defaults."""
    path = Path(env.get(name, ""))
    return path if path.is_absolute() else None


class LinuxPlatformAdapter(PosixPlatformAdapter):
    """Linux platform adapter following XDG Base Directory specification."""

    os_family = "linux"

    @staticmethod
    def _proc_stat_fields(pid: int) -> tuple[str, int] | None:
        """Return (state, pgrp) from /proc/<pid>/stat, or None if unavailable."""
        try:
            stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="ignore")
            rparen = stat_text.rfind(")")
            if rparen == -1:
                return None
            fields = stat_text[rparen + 2 :].split()
            # fields[0] = state, fields[2] = pgrp
            return fields[0], int(fields[2])
        except (OSError, IndexError, ValueError):
            return None

    def is_pid_alive(self, pid: int | None) -> bool:
        if not super().is_pid_alive(pid):
            return False
        assert pid is not None
        info = self._proc_stat_fields(pid)
        if info is not None and info[0] in ("Z", "X", "x"):
            return False
        return True

    def is_process_group_alive(self, pgid: int | None) -> bool:
        if not super().is_process_group_alive(pgid):
            return False
        assert pgid is not None
        proc_dir = Path("/proc")
        if not proc_dir.is_dir():
            return True
        # Verify at least one non-zombie process still belongs to process group `pgid`.
        found_live = False
        try:
            for entry in proc_dir.iterdir():
                if not entry.name.isdigit():
                    continue
                info = self._proc_stat_fields(int(entry.name))
                if info is not None and info[1] == pgid and info[0] not in ("Z", "X", "x"):
                    found_live = True
                    break
        except OSError:
            return True
        return found_live

    def process_start_id(self, pid: int | None) -> str | None:
        """Read Linux boot_id + /proc/<pid>/stat starttime to detect PID reuse and host reboots."""
        if pid is None or pid <= 0:
            return None
        try:
            stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="ignore")
            rparen = stat_text.rfind(")")
            if rparen == -1:
                return None
            fields = stat_text[rparen + 2 :].split()
            # Field 22 in /proc/pid/stat is index 19 after comm
            starttime = fields[19]
            boot_id_path = Path("/proc/sys/kernel/random/boot_id")
            boot_id = (
                boot_id_path.read_text(encoding="ascii").strip()
                if boot_id_path.is_file()
                else "linux"
            )
            return f"{boot_id}:{starttime}"
        except (OSError, IndexError):
            return None

    def parent_pid(self, pid: int | None) -> int | None:
        if pid is None or pid <= 0:
            return None
        try:
            stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="ignore")
            rparen = stat_text.rfind(")")
            if rparen == -1:
                return None
            fields = stat_text[rparen + 2 :].split()
            # fields[0] = state, fields[1] = ppid
            return int(fields[1])
        except (OSError, IndexError, ValueError):
            return None

    @property
    def service_manager(self) -> str:
        return "systemd"

    def resolve_dirs(
        self, home: Path, env: Mapping[str, str]
    ) -> tuple[Path, Path, Path]:
        config_home = configured_xdg_path(env, "XDG_CONFIG_HOME") or home / ".config"
        data_home = configured_xdg_path(env, "XDG_DATA_HOME") or home / ".local" / "share"
        state_home = configured_xdg_path(env, "XDG_STATE_HOME") or home / ".local" / "state"
        return config_home / "oksoko", data_home / "oksoko", state_home / "oksoko"

    def candidate_bin_dirs(self, home: Path) -> list[Path]:
        return [
            home / ".local" / "bin",
            home / "bin",
            Path("/usr/local/bin"),
        ]


class MacOSPlatformAdapter(PosixPlatformAdapter):
    """macOS (Apple Silicon arm64 & Intel x86_64) platform adapter.

    Honors explicit XDG_* overrides when set; otherwise uses native macOS
    ~/Library/Application Support and ~/Library/Logs directories.
    """

    os_family = "macos"

    def is_pid_alive(self, pid: int | None) -> bool:
        if not super().is_pid_alive(pid):
            return False
        assert pid is not None
        try:
            result = subprocess.run(
                ["/bin/ps", "-p", str(pid), "-o", "stat="],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=2,
            )
            stat_val = result.stdout.strip()
            if result.returncode == 0 and stat_val.startswith("Z"):
                return False
            if result.returncode or not stat_val or not stat_val[0].isalpha():
                return super().is_pid_alive(pid)
            return True
        except (OSError, subprocess.TimeoutExpired):
            return True

    def is_process_group_alive(self, pgid: int | None) -> bool:
        if not super().is_process_group_alive(pgid):
            return False
        try:
            result = subprocess.run(
                ["/bin/ps", "-axo", "pgid=,stat="], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=1,
                env={**os.environ, "LC_ALL": "C"},
            )
        except (OSError, subprocess.TimeoutExpired):
            return True
        if result.returncode != 0:
            return True
        unknown = False
        for line in result.stdout.splitlines():
            parts = line.split()
            if not parts:
                continue
            if not parts[0].isascii() or not parts[0].isdigit():
                unknown = True
                continue
            if int(parts[0]) == pgid:
                if len(parts) != 2 or not parts[1][0].isalpha():
                    unknown = True
                elif not parts[1].startswith("Z"):
                    return True
        if unknown or not result.stdout.strip():
            # Confirm disappearance at the OS boundary. Malformed ps output
            # cannot itself establish that a known group is safe to forget.
            return super().is_process_group_alive(pgid)
        return False

    def parent_pid(self, pid: int | None) -> int | None:
        if pid is None or pid <= 0:
            return None
        try:
            result = subprocess.run(
                ["/bin/ps", "-p", str(pid), "-o", "ppid="],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=2,
            )
            if result.returncode != 0:
                return None
            raw = result.stdout.strip()
            return int(raw) if raw.isdigit() else None
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None

    def process_start_id(self, pid: int | None) -> str | None:
        if pid is None or pid <= 0:
            return None
        try:
            # Darwin PROC_PIDTBSDINFO includes a timeval with microseconds.
            proc_info = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo
            proc_info.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
            proc_info.restype = ctypes.c_int
            info = ctypes.create_string_buffer(136)
            if proc_info(pid, 3, 0, info, len(info)) != len(info):
                return None
            actual_pid, = struct.unpack_from("=I", info, 12)
            seconds, microseconds = struct.unpack_from("=QQ", info, 120)
            if actual_pid != pid or not seconds or microseconds >= 1_000_000:
                return None
            sysctl = ctypes.CDLL(None).sysctlbyname
            sysctl.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                               ctypes.c_void_p, ctypes.c_size_t]
            sysctl.restype = ctypes.c_int
            boot = ctypes.create_string_buffer(64)
            size = ctypes.c_size_t(len(boot))
            if sysctl(b"kern.bootsessionuuid", boot, ctypes.byref(size), None, 0) != 0 or not boot.value:
                return None
            return f"darwin:{boot.value.decode('ascii')}:{seconds}:{microseconds}"
        except (AttributeError, OSError, UnicodeError):
            return None

    @property
    def service_manager(self) -> str:
        return "launchd"

    def resolve_dirs(
        self, home: Path, env: Mapping[str, str]
    ) -> tuple[Path, Path, Path]:
        app_support = home / "Library" / "Application Support" / "oksoko"
        logs_base = home / "Library" / "Logs" / "oksoko"
        config = configured_xdg_path(env, "XDG_CONFIG_HOME")
        data = configured_xdg_path(env, "XDG_DATA_HOME")
        state = configured_xdg_path(env, "XDG_STATE_HOME")
        return (
            config / "oksoko" if config else app_support / "config",
            data / "oksoko" if data else app_support / "data",
            state / "oksoko" if state else logs_base,
        )

    def candidate_bin_dirs(self, home: Path) -> list[Path]:
        # Support both Apple Silicon (/opt/homebrew/bin) and Intel (/usr/local/bin) Homebrew layouts.
        return [
            home / ".local" / "bin",
            home / "bin",
            Path("/opt/homebrew/bin"),
            Path("/usr/local/bin"),
        ]


def detect_platform(
    sys_platform: str | None = None, arch: str | None = None
) -> PlatformAdapter:
    """Return the PlatformAdapter matching the host (or simulated) OS."""
    plat = (sys_platform or sys.platform).lower()
    if plat == "darwin":
        return MacOSPlatformAdapter(arch=arch)
    return LinuxPlatformAdapter(arch=arch)


_DEFAULT_PLATFORM: PlatformAdapter = detect_platform()


def get_platform() -> PlatformAdapter:
    return _DEFAULT_PLATFORM
