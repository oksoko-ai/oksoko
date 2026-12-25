"""OS-specific platform adapters for Linux, macOS, and Windows.

Isolates filesystem paths, binary discovery paths, file locking, process-group
termination, and service manager metadata so Oksoko Core stays OS-independent.
"""

from __future__ import annotations

import ctypes
import errno
import ntpath
import os
import platform as std_platform
import re
import shutil
import signal
import stat
import struct
import subprocess
import sys
import threading
import time
from abc import ABC, abstractmethod
from contextlib import AbstractContextManager, contextmanager
from enum import Enum
from pathlib import Path, PureWindowsPath
from typing import Any, Iterable, Mapping


from oksoko.free_tier import strip_free_tier_credentials


class ProcessIdentity(Enum):
    MATCH = "match"
    REUSED = "reused"
    UNKNOWN = "unknown"


# Linux memfd sealing ABI (linux/fcntl.h). Stable across architectures.
_LINUX_F_ADD_SEALS, _LINUX_F_GET_SEALS = 1033, 1034
_LINUX_F_SEAL_SEAL, _LINUX_F_SEAL_SHRINK, _LINUX_F_SEAL_GROW, _LINUX_F_SEAL_WRITE = 0x1, 0x2, 0x4, 0x8


class PlatformUnsupportedError(ValueError):
    """A safety-critical operation is unavailable on this platform."""


class UnsafePathError(ValueError):
    """A path cannot be used without following an unsafe filesystem entry."""


def is_symlink_loop(error: OSError) -> bool:
    """Tell whether a path leads through a link to itself. Windows has no errno for that, only its own code."""
    return error.errno == errno.ELOOP or getattr(error, "winerror", None) == 1921


def is_reserved_windows_name(part: str) -> bool:
    """Report whether one path component names a reserved Windows device, on any host OS.

    ``PurePath.is_reserved()`` is deprecated since Python 3.13 and removed in 3.15. ``ntpath.isreserved``
    (Python 3.13+) replaces it; older interpreters keep using the pathlib method.
    """
    isreserved = getattr(ntpath, "isreserved", None)
    return bool(isreserved(part)) if isreserved is not None else PureWindowsPath(part).is_reserved()


def compare_process_identity(recorded: str | None, current: str | None) -> ProcessIdentity:
    """Compare only complete start IDs of the same generation and platform."""
    if not recorded or not current:
        return ProcessIdentity.UNKNOWN

    def format_of(value: str) -> str | None:
        if (re.fullmatch(r"windows:filetime:[1-9][0-9]{0,19}", value)
                and int(value.rsplit(":", 1)[1]) <= 0xFFFFFFFFFFFFFFFF):
            return "windows"
        if value.startswith("windows:"):
            return None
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
# The gate runs as a separate `python -I -c` interpreter: it must stay self-contained and
# never reference names from this module (tests/test_start_gate_script.py checks this).
_START_GATE = """
import ctypes
import datetime
import hashlib
import json
import os
import signal
import stat
import struct
import subprocess
import sys
import threading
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

spool_cfg = None
env_arg = sys.argv[4]
if env_arg.startswith("{"):
    spool_cfg = json.loads(env_arg)
    env_mode = spool_cfg.get("env", "inherit")
else:
    env_mode = env_arg

pump_threads = []
pump_results = {}
oversized_by_stream = {"stdout": False, "stderr": False}
write_failed_flag = [False]
devnull_fd = None
if spool_cfg and spool_cfg.get("spool_dir"):
    spool_dir = spool_cfg["spool_dir"]
    max_bytes = int(spool_cfg.get("max_spool_bytes") or (16 * 1024 * 1024))
    open_flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        open_flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        open_flags |= os.O_NONBLOCK
    out_fd = err_fd = out_r = out_w = err_r = err_w = None
    try:
        out_fd = os.open(os.path.join(spool_dir, "stdout.log"), open_flags, 0o600)
        if not stat.S_ISREG(os.fstat(out_fd).st_mode):
            raise OSError("Non-regular stdout spool file")
        err_fd = os.open(os.path.join(spool_dir, "stderr.log"), open_flags, 0o600)
        if not stat.S_ISREG(os.fstat(err_fd).st_mode):
            raise OSError("Non-regular stderr spool file")
        out_r, out_w = os.pipe()
        err_r, err_w = os.pipe()
        os.dup2(out_w, 1)
        os.dup2(err_w, 2)
        os.close(out_w)
        os.close(err_w)
        out_w = err_w = None
    except OSError as exc:
        for fd in (out_fd, err_fd, out_r, out_w, err_r, err_w):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        print(exc, file=sys.stderr)
        sys.exit(127)

    def _pump(read_fd, file_fd, key):
        h = hashlib.sha256()
        total = 0
        try:
            while True:
                blk = os.read(read_fd, 65536)
                if not blk:
                    break
                total += len(blk)
                if not oversized_by_stream[key]:
                    if total > max_bytes:
                        oversized_by_stream[key] = True
                    else:
                        h.update(blk)
                        view = memoryview(blk)
                        written = 0
                        while written < len(view):
                            written += os.write(file_fd, view[written:])
        except OSError:
            write_failed_flag[0] = True
        finally:
            try:
                os.close(read_fd)
            except OSError:
                pass
            try:
                os.fsync(file_fd)
            except OSError:
                write_failed_flag[0] = True
            try:
                os.close(file_fd)
            except OSError:
                write_failed_flag[0] = True
            pump_results[key] = (total, None if oversized_by_stream[key] else h.hexdigest())

    t_o = threading.Thread(target=_pump, args=(out_r, out_fd, "stdout"), daemon=True)
    t_e = threading.Thread(target=_pump, args=(err_r, err_fd, "stderr"), daemon=True)
    t_o.start()
    t_e.start()
    pump_threads.extend((t_o, t_e))

try:
    pass_fds = tuple(map(int, sys.argv[3].split(","))) if sys.argv[3] else ()
    env = None if env_mode == "inherit" else {}
    agent = subprocess.Popen(sys.argv[5:], pass_fds=pass_fds, env=env)
except OSError as exc:
    print(exc, file=sys.stderr)
    sys.exit(127)
if pump_threads:
    # Detach gate's own FD 1/2 from the pipe write ends so EOF arrives when the child group exits.
    try:
        devnull_fd = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull_fd, 1)
        os.dup2(devnull_fd, 2)
        os.close(devnull_fd)
    except OSError:
        pass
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
            # The gate runs as its own interpreter: give ps a minimal environment, no inherited credentials.
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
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

for pt in pump_threads:
    pt.join(timeout=15)
if any(pt.is_alive() for pt in pump_threads):
    write_failed_flag[0] = True

exit_code = rc if rc >= 0 else 128 - rc
if spool_cfg and spool_cfg.get("spool_dir"):
    try:
        out_len, out_sha = pump_results.get("stdout", (0, None))
        err_len, err_sha = pump_results.get("stderr", (0, None))
        out_over = bool(oversized_by_stream["stdout"])
        err_over = bool(oversized_by_stream["stderr"])
        oversized = out_over or err_over
        start_id = None
        if sys.platform.startswith("linux"):
            try:
                with open("/proc/" + str(leader) + "/stat", "rb") as sf:
                    fields = sf.read().rsplit(b")", 1)[1].split()
                if len(fields) > 19:
                    starttime = fields[19].decode("ascii")
                    boot_id = "linux"
                    try:
                        with open("/proc/sys/kernel/random/boot_id", "r", encoding="ascii") as bf:
                            boot_id = bf.read().strip() or "linux"
                    except OSError:
                        pass
                    start_id = boot_id + ":" + starttime
            except OSError:
                pass
        elif sys.platform == "darwin":
            try:
                proc_info = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo
                proc_info.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
                proc_info.restype = ctypes.c_int
                info = ctypes.create_string_buffer(136)
                if proc_info(leader, 3, 0, info, len(info)) == len(info):
                    actual_pid, = struct.unpack_from("=I", info, 12)
                    seconds, microseconds = struct.unpack_from("=QQ", info, 120)
                    if actual_pid == leader and seconds and microseconds < 1000000:
                        sysctl = ctypes.CDLL(None).sysctlbyname
                        sysctl.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                                           ctypes.c_void_p, ctypes.c_size_t]
                        sysctl.restype = ctypes.c_int
                        boot = ctypes.create_string_buffer(64)
                        size = ctypes.c_size_t(len(boot))
                        if sysctl(b"kern.bootsessionuuid", boot, ctypes.byref(size), None, 0) == 0 and boot.value:
                            start_id = "darwin:" + boot.value.decode("ascii") + ":" + str(seconds) + ":" + str(microseconds)
            except (AttributeError, OSError, UnicodeError):
                pass
        receipt = {
            "attempt_id": spool_cfg.get("attempt_id"),
            "task_id": spool_cfg.get("task_id"),
            "fencing_token": spool_cfg.get("fencing_token"),
            "pgid": leader,
            "process_start_id": start_id,
            "returncode": exit_code,
            "finished_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "stdout_bytes": out_len,
            "stderr_bytes": err_len,
            "stdout_sha256": None if out_over else out_sha,
            "stderr_sha256": None if err_over else err_sha,
            "stdout_oversized": out_over,
            "stderr_oversized": err_over,
            "oversized": oversized,
            "write_failed": bool(write_failed_flag[0]),
        }
        tmp_path = os.path.join(spool_cfg["spool_dir"], "exit.json.tmp." + str(leader))
        dst_path = os.path.join(spool_cfg["spool_dir"], "exit.json")
        rflags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        if hasattr(os, "O_NOFOLLOW"):
            rflags |= os.O_NOFOLLOW
        if hasattr(os, "O_NONBLOCK"):
            rflags |= os.O_NONBLOCK
        rfd = os.open(tmp_path, rflags, 0o600)
        if not stat.S_ISREG(os.fstat(rfd).st_mode):
            os.close(rfd)
            raise OSError("Non-regular exit receipt file")
        try:
            with os.fdopen(rfd, "wb", closefd=True) as rf:
                rf.write(json.dumps(receipt, sort_keys=True).encode("utf-8"))
                rf.flush()
                os.fsync(rf.fileno())
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        os.replace(tmp_path, dst_path)
    except OSError:
        pass
sys.exit(exit_code)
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

    def current_process_group(self) -> int | None:
        """Return the current process group when the platform supports it."""
        return None

    def require_managed_process_groups(self) -> None:
        """Check whether a managed process group can be started safely."""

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
    def lock_file(self, file_obj: Any, *, blocking: bool = True) -> None:
        """Acquire an exclusive advisory lock on an open file object, or raise BlockingIOError without waiting."""

    @abstractmethod
    def unlock_file(self, file_obj: Any) -> None:
        """Release an advisory lock on an open file object."""

    def lock_directory(self, fd: int, *, exclusive: bool, blocking: bool = True) -> None:
        """Lock a stable directory without creating a lock-file path."""
        raise PlatformUnsupportedError("Directory locking is unavailable on this platform")

    @contextmanager
    def directory_lock(self, path: Path, *, lock_name: str = ".oksoko.lock"):
        """Hold a nonblocking exclusive lock for the lifetime of the context."""
        fd = self.open_directory(path)
        try:
            self.lock_directory(fd, exclusive=True, blocking=False)
            yield
        finally:
            os.close(fd)

    def lstat(self, path: Path) -> os.stat_result:
        return path.lstat()

    def path_is_within(self, path: Path, root: Path) -> bool:
        return path.is_relative_to(root)

    def canonical_state_path(self, path: Path, *, resolve_leaf: bool = False) -> Path:
        return path.resolve() if resolve_leaf else path.parent.resolve() / path.name

    def require_state_writes(self) -> None:
        """Check whether state ownership and permissions can be enforced for writes."""

    def is_owned_by_current_user(self, info: os.stat_result) -> bool:
        """Return whether the metadata proves ownership by the current user."""
        return False

    def verify_owned_path(self, path: Path, info: os.stat_result) -> bool:
        return self.is_owned_by_current_user(info)

    def verify_private_path(
        self, path: Path, info: os.stat_result, mode: int, *, mode_mask: int = 0o7777,
    ) -> bool:
        """Verify ownership and the required POSIX permission bits."""
        return (stat.S_IMODE(info.st_mode) & mode_mask) == mode and self.verify_owned_path(path, info)

    def is_managed_process_group(self, pid: int, expected_start_id: str | None = None) -> bool:
        """Return whether `pid` is the verified leader of a managed child process group."""
        return False

    def open_directory(self, path: str | Path, *, dir_fd: int | None = None, nofollow: bool = True) -> int:
        raise PlatformUnsupportedError("Secure directory descriptors are unavailable on this platform")

    def resolve_long_path(self, path: Path) -> Path:
        """Expand filesystem short names on platforms that support them."""
        return path

    def open_nofollow(self, path: str | Path, flags: int, mode: int = 0o600, *,
                      dir_fd: int | None = None, nonblocking: bool = False, private: bool = True) -> int:
        raise PlatformUnsupportedError("Secure file opening is unavailable on this platform")

    def seal_executable_fd(self, fd: int) -> None:
        raise PlatformUnsupportedError("Executable file sealing is unavailable on this platform")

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

    def current_process_group(self) -> int | None:
        try:
            return os.getpgrp()
        except OSError:
            return None

    def is_owned_by_current_user(self, info: os.stat_result) -> bool:
        return info.st_uid == os.geteuid()

    def is_managed_process_group(self, pid: int, expected_start_id: str | None = None) -> bool:
        if pid <= 0:
            return False
        try:
            return os.getsid(pid) == pid
        except OSError:
            return False

    def open_directory(self, path: str | Path, *, dir_fd: int | None = None, nofollow: bool = True) -> int:
        flags = os.O_RDONLY | os.O_DIRECTORY
        if nofollow:
            flags |= os.O_NOFOLLOW
        return os.open(path, flags, dir_fd=dir_fd)

    def open_nofollow(self, path: str | Path, flags: int, mode: int = 0o600, *,
                      dir_fd: int | None = None, nonblocking: bool = False, private: bool = True) -> int:
        flags |= os.O_NOFOLLOW
        if nonblocking:
            flags |= os.O_NONBLOCK
        try:
            return os.open(path, flags, mode, dir_fd=dir_fd)
        except FileNotFoundError:
            if not flags & os.O_CREAT:
                raise
            # macOS can report this while somebody else creates the same file.
            return os.open(path, flags, mode, dir_fd=dir_fd)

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

    def lock_file(self, file_obj: Any, *, blocking: bool = True) -> None:
        self.lock_file_descriptor(file_obj.fileno(), exclusive=True, blocking=blocking)

    def unlock_file(self, file_obj: Any) -> None:
        import fcntl

        fcntl.flock(file_obj.fileno(), fcntl.LOCK_UN)

    def lock_directory(self, fd: int, *, exclusive: bool, blocking: bool = True) -> None:
        self.lock_file_descriptor(fd, exclusive=exclusive, blocking=blocking)

    def lock_file_descriptor(self, fd: int, *, exclusive: bool, blocking: bool = True) -> None:
        """Acquire an advisory lock on an open POSIX file descriptor."""
        import fcntl

        flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        if not blocking:
            flags |= fcntl.LOCK_NB
        fcntl.flock(fd, flags)


def configured_xdg_path(env: Mapping[str, str], name: str) -> Path | None:
    """Only absolute XDG base paths can override platform defaults."""
    path = Path(env.get(name, ""))
    return path if path.is_absolute() else None


class LinuxPlatformAdapter(PosixPlatformAdapter):
    """Linux platform adapter following XDG Base Directory specification."""

    os_family = "linux"

    def readonly_sandbox_binary(self) -> str:
        """Use a system-installed Bubblewrap, independent of the agent's PATH."""
        for candidate in (Path("/usr/bin/bwrap"), Path("/bin/bwrap")):
            try:
                binary = candidate.resolve(strict=True)
                info = binary.stat()
                if not stat.S_ISREG(info.st_mode) or not os.access(binary, os.X_OK):
                    continue
                if all(
                    (metadata := path.stat()).st_uid == 0 and not metadata.st_mode & 0o022
                    for path in (binary, *binary.parents)
                ):
                    return str(binary)
            except (OSError, RuntimeError):
                continue
        raise PlatformUnsupportedError("OS read-only sandbox requires a trusted system Bubblewrap executable")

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
            home / ".grok" / "bin",
        ]

    def seal_executable_fd(self, fd: int) -> None:
        try:
            import fcntl
        except ImportError as exc:
            raise PlatformUnsupportedError("Executable file sealing requires Linux fcntl support") from exc
        # Some CPython builds omit the sealing constants although the kernel supports memfd sealing.
        # Fall back to the stable Linux UAPI values (linux/fcntl.h) and verify the result below.
        add_seals = getattr(fcntl, "F_ADD_SEALS", _LINUX_F_ADD_SEALS)
        get_seals = getattr(fcntl, "F_GET_SEALS", _LINUX_F_GET_SEALS)
        wanted = (
            getattr(fcntl, "F_SEAL_WRITE", _LINUX_F_SEAL_WRITE) | getattr(fcntl, "F_SEAL_GROW", _LINUX_F_SEAL_GROW)
            | getattr(fcntl, "F_SEAL_SHRINK", _LINUX_F_SEAL_SHRINK) | getattr(fcntl, "F_SEAL_SEAL", _LINUX_F_SEAL_SEAL)
        )
        try:
            fcntl.fcntl(fd, add_seals, wanted)
            applied = fcntl.fcntl(fd, get_seals)
        except OSError as exc:
            raise PlatformUnsupportedError("The kernel could not seal the executable snapshot") from exc
        if applied & wanted != wanted:
            raise PlatformUnsupportedError("The executable snapshot was not fully sealed")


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
                env=strip_free_tier_credentials(),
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
                env=strip_free_tier_credentials({**os.environ, "LC_ALL": "C"}),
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
                env=strip_free_tier_credentials(),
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
            home / ".grok" / "bin",
        ]


class WindowsPlatform(PlatformAdapter):
    """Native paths, locking, and managed Windows Job Objects."""

    os_family = "windows"
    service_manager = "windows_service"
    creation_flags = 0x00000200 | 0x08000000  # CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW

    def __init__(self, arch: str | None = None) -> None:
        super().__init__(arch)
        self._jobs: dict[int, tuple[str, Any]] = {}
        self._stopped_jobs: dict[int, str] = {}
        self._jobs_lock = threading.RLock()

    def resolve_dirs(self, home: Path, env: Mapping[str, str]) -> tuple[Path, Path, Path]:
        if override := env.get("OKSOKO_HOME"):
            path = Path(override)
            if path.parts and path.parts[0] == "~":
                path = home.joinpath(*path.parts[1:])
            root = self.canonical_state_path(path, resolve_leaf=True)
            return root / "config", root / "data", root / "state"

        local = configured_xdg_path(env, "LOCALAPPDATA") or home / "AppData" / "Local"
        roaming = configured_xdg_path(env, "APPDATA") or local
        return roaming / "oksoko" / "config", local / "oksoko" / "data", local / "oksoko" / "state"

    def candidate_bin_dirs(self, home: Path) -> list[Path]:
        local = configured_xdg_path(os.environ, "LOCALAPPDATA") or home / "AppData" / "Local"
        return [home / ".local" / "bin", home / "bin", local / "Microsoft" / "WinGet" / "Links",
                local / "agy" / "bin", home / ".grok" / "bin"]

    def path_is_within(self, path: Path, root: Path) -> bool:
        normalized = PureWindowsPath(ntpath.normcase(ntpath.normpath(path)))
        base = PureWindowsPath(ntpath.normcase(ntpath.normpath(root)))
        return normalized.is_relative_to(base)

    def canonical_state_path(self, path: Path, *, resolve_leaf: bool = False) -> Path:
        # Keep the original components so a junction cannot disappear before inspection.
        if path.drive and not path.is_absolute():
            raise UnsafePathError(f"Ambiguous drive-relative Windows path: {path}")
        return path.absolute()

    def resolve_long_path(self, path: Path) -> Path:
        if os.name != "nt":
            return path
        from oksoko._windows import resolve_long_path

        # Reject reparse points and ambiguous components in the original spelling.
        self.lstat(path)
        return resolve_long_path(path)

    @staticmethod
    def _check_file_attributes(path: Path) -> None:
        if os.name != "nt":
            return
        # lstat may follow Windows reparse points that are not name surrogates.
        from ctypes import wintypes

        attributes = ctypes.WinDLL("kernel32", use_last_error=True).GetFileAttributesW
        attributes.argtypes = [wintypes.LPCWSTR]
        attributes.restype = wintypes.DWORD
        flags = attributes(str(path))
        if flags == 0xFFFFFFFF:
            error = ctypes.get_last_error()
            if error in (2, 3):  # ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND
                raise FileNotFoundError(errno.ENOENT, "Path does not exist", path)
            raise ctypes.WinError(error)
        if flags & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise UnsafePathError(f"Windows reparse points are unsafe for Oksoko state: {path}")

    def lstat(self, path: Path) -> os.stat_result:
        path = self.canonical_state_path(path)
        windows_path = PureWindowsPath(path)
        if (windows_path.drive.startswith("\\\\?\\") or windows_path.drive.startswith("\\\\.\\")
                or any(part == ".." or part.endswith((".", " ")) or ":" in part
                       or is_reserved_windows_name(part)
                       for part in windows_path.parts[1:])):
            raise UnsafePathError(f"Ambiguous Windows path: {path}")
        for entry in (*reversed(path.parents), path):
            self._check_file_attributes(entry)
            info = entry.lstat()
            if (stat.S_ISLNK(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise UnsafePathError(f"Windows links and reparse points are unsafe for Oksoko state: {entry}")
            if entry != path and not stat.S_ISDIR(info.st_mode):
                raise UnsafePathError(f"Windows path parent is not a directory: {entry}")
        return info

    def is_owned_by_current_user(self, info: os.stat_result) -> bool:
        # Windows' stat UID and mode bits cannot prove the owner SID or effective DACL.
        return False

    def require_state_writes(self) -> None:
        if os.name != "nt":
            raise PlatformUnsupportedError("Windows state writes require native ownership and ACL verification")

    def verified_acl(self, path: Path, *, private: bool = True, share_delete: bool = False) -> bytes:
        self.require_state_writes()
        from oksoko._windows import verified_acl

        if share_delete:
            return verified_acl(path, private=private, share_delete=True)
        return verified_acl(path, private=private)

    def verify_owned_path(self, path: Path, info: os.stat_result, *, share_delete: bool = False) -> bool:
        if share_delete:
            # SQLite sidecars can disappear while their ACL is being checked.
            # Preserve both Win32 errors and explicit security rejections.
            self.verified_acl(path, share_delete=True)
            return os.path.samestat(info, self.lstat(path))
        try:
            self.verified_acl(path)
            current = self.lstat(path)
            return os.path.samestat(info, current)
        except (OSError, ValueError):
            return False

    def verify_private_path(
        self, path: Path, info: os.stat_result, mode: int, *, mode_mask: int = 0o7777,
    ) -> bool:
        return self.verify_owned_path(path, info)

    @contextmanager
    def pin_directory(self, path: Path, *, private: bool = True):
        """Keep a verified directory and its ancestors from being redirected."""
        if os.name != "nt":
            self.lstat(path)
        self.require_state_writes()
        from oksoko._windows import _pinned_path

        with _pinned_path(path, private=private):
            info = self.lstat(path)
            if not stat.S_ISDIR(info.st_mode):
                raise NotADirectoryError(errno.ENOTDIR, "Expected a directory", path)
            yield info

    def hold_directory(self, path: Path) -> AbstractContextManager[None]:
        """Keep a directory from being renamed, deleted or replaced. Entries in it can still change."""
        from oksoko._windows import held_directory

        return held_directory(path)

    def ensure_private_directory(self, path: Path, *, parents: bool = False) -> None:
        """Create a directory under a verified parent and check its inherited ACL."""
        try:
            self.lstat(path)
        except FileNotFoundError:
            if parents and not path.parent.exists():
                self.ensure_private_directory(path.parent, parents=True)
            with self.pin_directory(path.parent, private=False):
                path.mkdir(exist_ok=True)
        with self.pin_directory(path):
            pass

    @contextmanager
    def directory_lock(self, path: Path, *, lock_name: str = ".oksoko.lock"):
        with self.pin_directory(path):
            lock_path = path / lock_name
            fd = self.open_nofollow(lock_path, os.O_CREAT | os.O_RDWR)
            with os.fdopen(fd, "r+b", buffering=0) as lock:
                info = os.fstat(lock.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or not self.verify_owned_path(lock_path, info)):
                    raise UnsafePathError("Unsafe Windows directory lock file")
                self.lock_file(lock, blocking=False)
                try:
                    yield
                finally:
                    self.unlock_file(lock)

    def verify_sqlite_sidecars(self, database: Path) -> None:
        """Reject unsafe journal and WAL paths before SQLite opens them by name."""
        self.verified_acl(database.parent)
        for suffix in ("-journal", "-wal", "-shm"):
            self.verify_sqlite_sidecar(database.with_name(database.name + suffix))

    def verify_sqlite_sidecar(self, path: Path) -> None:
        from oksoko._windows import is_transient_sidecar_error

        for attempt in range(8):
            try:
                try:
                    info = self.lstat(path)
                except FileNotFoundError:
                    return
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise UnsafePathError(f"Windows SQLite sidecar is not a single-link regular file: {path}")
                if self.verify_owned_path(path, info, share_delete=True):
                    return
                if os.path.samestat(info, self.lstat(path)):
                    raise UnsafePathError(f"Windows SQLite sidecar ownership could not be verified: {path}")
                if attempt == 7:
                    raise OSError(f"Windows SQLite sidecar kept changing during verification: {path}")
            except FileNotFoundError:
                # An ACL probe can lose a race with unlink or replacement.
                # Confirm absence with lstat before letting SQLite proceed.
                if attempt == 7:
                    try:
                        self.lstat(path)
                    except FileNotFoundError:
                        return
                    raise
            except OSError as exc:
                if not is_transient_sidecar_error(exc) or attempt == 7:
                    raise
            time.sleep(min(0.02 * 2 ** attempt, 0.2))

    def open_nofollow(self, path: str | Path, flags: int, mode: int = 0o600, *,
                      dir_fd: int | None = None, nonblocking: bool = False, private: bool = True) -> int:
        self.require_state_writes()
        if dir_fd is not None or flags & os.O_TRUNC:
            raise PlatformUnsupportedError("Unsafe Windows file-open options")
        from oksoko._windows import open_verified_file

        return open_verified_file(Path(path), flags, private=private)

    def require_managed_process_groups(self) -> None:
        if os.name != "nt":
            raise PlatformUnsupportedError("Managed process groups require native Windows")

    def process_start_id(self, pid: int | None, *, strict: bool = False) -> str | None:
        """In strict mode, propagate identity query failures for a possibly live PID."""
        if os.name != "nt" or pid is None or not 0 < pid <= 0xFFFFFFFF:
            return None
        from ctypes import wintypes as w
        from oksoko._windows import close_handle, creation_time, kernel

        try:
            handle = kernel("OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)(0x1000, False, pid)
            if handle:
                try:
                    identity = creation_time(handle)
                    if identity is None and strict:
                        raise OSError("Cannot read Windows process creation time")
                    return identity
                finally:
                    close_handle(handle)
            if strict:
                error = ctypes.get_last_error()
                if error != 87:  # ERROR_INVALID_PARAMETER: PID no longer exists.
                    raise ctypes.WinError(error)
        except (AttributeError, OSError):
            if strict:
                raise
        return None

    def attach_process(self, proc: subprocess.Popen) -> None:
        from oksoko._windows import Job, creation_time

        # Popen owns the original handle, so a recycled PID cannot be assigned.
        with self._jobs_lock:
            self._stopped_jobs.pop(proc.pid, None)
            identity = creation_time(int(proc._handle))
            if identity is None or proc.pid in self._jobs:
                raise PlatformUnsupportedError("Cannot verify Windows process identity for managed launch")
            job = Job()
            try:
                job.assign(int(proc._handle))
            except BaseException:
                job.close()
                raise
            self._jobs[proc.pid] = (identity, job)

    def is_managed_process_group(self, pid: int, expected_start_id: str | None = None) -> bool:
        if pid <= 0:
            return False
        with self._jobs_lock:
            record = self._jobs.get(pid)
        if record is None:
            return False
        identity = record[0]
        if expected_start_id is not None:
            return compare_process_identity(expected_start_id, identity) is ProcessIdentity.MATCH
        return bool(identity)

    def close_process_group(self, pid: int) -> None:
        with self._jobs_lock:
            identity, job = self._jobs.pop(pid)
            try:
                stopped = not job.is_alive()
            except OSError:
                stopped = False
            finally:
                job.close()  # Kill on close even when querying or terminating failed.
            if stopped:
                self._stopped_jobs[pid] = identity
                if len(self._stopped_jobs) > 1024:
                    del self._stopped_jobs[next(iter(self._stopped_jobs))]

    def verify_or_stop_attempt(self, pid: int, expected: str | None, grace_seconds: float,
                               *, verify_only: bool) -> bool:
        """Verify a managed job or recover after its supervisor handle closed."""
        with self._jobs_lock:
            record = self._jobs.get(pid)
            if record is None and pid not in self._stopped_jobs:
                if (not 0 < pid <= 0xFFFFFFFF or not expected or not expected.startswith("windows:filetime:")
                        or compare_process_identity(expected, expected) is not ProcessIdentity.MATCH):
                    return False
                # The supervisor's noninheritable job handle kills its children
                # on close. Never terminate a process using only its PID here.
                try:
                    if not self.is_pid_alive(pid):
                        return True
                    current = self.process_start_id(pid, strict=True)
                except (AttributeError, OSError, PlatformUnsupportedError):
                    return False
                return current is None or compare_process_identity(expected, current) is ProcessIdentity.REUSED
            identity = record[0] if record else self._stopped_jobs.get(pid)
            if compare_process_identity(expected, identity) is not ProcessIdentity.MATCH:
                return False
            if record is None or not self.is_process_group_alive(pid):
                return True
            return not verify_only and self.terminate_process_group(pid, grace_seconds)

    def is_pid_alive(self, pid: int | None) -> bool:
        if pid is None or not 0 < pid <= 0xFFFFFFFF:
            return False
        if pid == os.getpid():
            return True
        if os.name != "nt":
            raise PlatformUnsupportedError("Windows PID inspection requires Windows")

        from ctypes import wintypes as w
        from oksoko._windows import kernel

        open_process = kernel("OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
        close = kernel("CloseHandle", w.BOOL, w.HANDLE)

        def still_active(process: int) -> bool:
            code = w.DWORD()
            if not kernel("GetExitCodeProcess", w.BOOL, w.HANDLE, ctypes.POINTER(w.DWORD))(
                process, ctypes.byref(code),
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            return code.value == 259  # STILL_ACTIVE

        handle = open_process(0x00101000, False, pid)  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            error = ctypes.get_last_error()
            if error == 87:  # ERROR_INVALID_PARAMETER: PID does not exist.
                return False
            if error != 5:
                raise ctypes.WinError(error)
            # ERROR_ACCESS_DENIED: a protected or terminating process may still
            # grant limited query access, so read its exit code instead.
            handle = open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                error = ctypes.get_last_error()
                if error == 87:
                    return False
                if error == 5:  # Still denied: assume the process is live.
                    return True
                raise ctypes.WinError(error)
            try:
                return still_active(handle)
            finally:
                close(handle)
        try:
            result = kernel("WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)(handle, 0)
            if result == 0:  # WAIT_OBJECT_0: process has exited.
                return False
            if result == 0xFFFFFFFF:  # WAIT_FAILED
                raise ctypes.WinError(ctypes.get_last_error())
            return still_active(handle)
        finally:
            close(handle)

    def is_process_group_alive(self, pgid: int | None) -> bool:
        self.require_managed_process_groups()
        if pgid is None or pgid <= 0:
            return False
        with self._jobs_lock:
            record = self._jobs.get(pgid)
            if record:
                try:
                    return record[1].is_alive()
                except OSError:
                    return True
            # An exited leader alone cannot establish that its descendants exited.
            stopped_id = self._stopped_jobs.get(pgid)
            if stopped_id is None:
                return True
            try:
                return self.is_pid_alive(pgid) and self.process_start_id(pgid) != stopped_id
            except OSError:
                return True

    def terminate_process_group(self, pid: int, grace_seconds: float = 3.0) -> bool:
        self.require_managed_process_groups()
        with self._jobs_lock:
            record = self._jobs.get(pid)
            if record is None:
                return False
            job = record[1]
            try:
                if not job.is_alive():
                    return True
                # The job's active count can reach zero before a terminated
                # descendant finishes rundown, so also wait on the known PIDs.
                tracked = self._job_process_ids(job)
                job.terminate()
                deadline = time.monotonic() + max(0.1, grace_seconds)
                while True:
                    alive = job.is_alive()
                    if os.name == "nt":
                        tracked |= self._job_process_ids(job)
                        tracked = {child for child in sorted(tracked) if self.is_pid_alive(child)}
                        alive = alive or bool(tracked)
                    if not alive:
                        return True
                    if time.monotonic() >= deadline:
                        return False
                    time.sleep(0.05)
            except OSError:
                return False

    @staticmethod
    def _job_process_ids(job: Any) -> set[int]:
        if os.name != "nt" or not callable(getattr(job, "process_ids", None)):
            return set()
        try:
            raw = job.process_ids()
        except OSError:
            return set()  # Job accounting still decides; never skip termination.
        return {int(pid) for pid in raw} if isinstance(raw, (list, tuple, set)) else set()

    @staticmethod
    def _file_lock(file_obj: Any, *, unlock: bool, blocking: bool = True) -> None:
        try:
            import msvcrt
        except ImportError as exc:
            raise PlatformUnsupportedError("Windows file locking requires msvcrt") from exc
        fd = file_obj.fileno()
        offset = os.lseek(fd, 0, os.SEEK_CUR)
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            # Windows permits locking past EOF. Keep empty lock files empty.
            mode = msvcrt.LK_UNLCK if unlock else msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
            try:
                msvcrt.locking(fd, mode, 1)
            except OSError as exc:
                if not unlock and not blocking and exc.errno == errno.EACCES:
                    raise BlockingIOError(errno.EAGAIN, "Windows file lock is held") from exc
                raise
        finally:
            os.lseek(fd, offset, os.SEEK_SET)

    def lock_file(self, file_obj: Any, *, blocking: bool = True) -> None:
        self._file_lock(file_obj, unlock=False, blocking=blocking)

    def unlock_file(self, file_obj: Any) -> None:
        self._file_lock(file_obj, unlock=True)

    def info(self) -> dict[str, str]:
        return {**super().info(), "process_isolation": "windows_job_object" if os.name == "nt" else "unsupported"}


def detect_platform(
    sys_platform: str | None = None, arch: str | None = None
) -> PlatformAdapter:
    """Return the PlatformAdapter matching the host (or simulated) OS."""
    plat = (sys_platform or sys.platform).lower()
    if plat == "win32" or (sys_platform is None and os.name == "nt"):
        return WindowsPlatform(arch=arch)
    if plat == "darwin":
        return MacOSPlatformAdapter(arch=arch)
    return LinuxPlatformAdapter(arch=arch)


_DEFAULT_PLATFORM: PlatformAdapter = detect_platform()


def get_platform() -> PlatformAdapter:
    return _DEFAULT_PLATFORM


def _is_file(path: Path) -> bool:
    """Tell whether a file is there. One in a directory that cannot be searched is not found, as on a PATH."""
    try:
        return path.is_file()
    except OSError:
        return False


def find_windows_cli(name: str, found: str | None, directories: Iterable[Path]) -> str | None:
    """Return the CLI that managed Windows jobs should use: ``found`` on PATH or one in ``directories``.

    Managed jobs start only .exe files. An .exe in any directory therefore goes before every script launcher.
    """
    directories = list(directories)
    if found is not None and Path(found).suffix.lower() == ".exe":
        return found
    extensions = [suffix.lower() for suffix in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";")
                  if re.fullmatch(r"\.[A-Za-z0-9]+", suffix)]
    named = Path(name).suffix.lower() in extensions
    executables = [directory / (name if named else f"{name}.exe") for directory in directories]
    if native := next(filter(_is_file, executables), None):
        return str(native)
    if found is not None or named:
        return found
    scripts = (directory / f"{name}{suffix}" for directory in directories for suffix in extensions)
    return next(map(str, filter(_is_file, scripts)), None)


def find_posix_cli(name: str, found: str | None, directories: Iterable[Path]) -> str | None:
    """Return the CLI that managed Linux and macOS jobs use: ``found`` on PATH or the first one in ``directories``."""
    if found is not None:
        return found
    return next((str(path) for path in (directory / name for directory in directories)
                 if path.is_absolute() and _is_file(path) and os.access(path, os.X_OK)), None)


def find_executable_on_path(name: str) -> str | None:
    """Locate an executable using only absolute PATH entries."""
    if os.name == "nt":
        # shutil.which can prepend the current directory on Windows.
        directories = [Path(part.strip('"')) for part in os.get_exec_path()]
        extensions = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";")
        extensions = [suffix for suffix in extensions if re.fullmatch(r"\.[A-Za-z0-9]+", suffix)]
        named = Path(name).suffix.upper() in {suffix.upper() for suffix in extensions}
        names = [name] if named else []
        names.extend(name + suffix for suffix in extensions)
        # Managed jobs start only .exe files. A script launcher in an earlier directory must not hide one.
        for candidates in ([name + ".exe"] if not named else [], names):
            for directory in directories:
                if not directory.is_absolute():
                    continue
                for candidate in candidates:
                    path = directory / candidate
                    if _is_file(path):
                        return str(path)
        return None
    search = os.pathsep.join(part for part in os.get_exec_path() if os.path.isabs(part))
    return shutil.which(name, path=search) if search else None
