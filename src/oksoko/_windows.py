"""Small Win32 bindings used by the native platform adapter."""

from __future__ import annotations

import ctypes
import errno
import os
import re
import stat
from contextlib import ExitStack, contextmanager
from ctypes import wintypes as w
from pathlib import Path

from oksoko.platform import UnsafePathError

TRUSTED_INSTALLER_SID = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
OWNER_RIGHTS_SID = "S-1-3-4"


def is_transient_sidecar_error(error: OSError) -> bool:
    # SQLite can remove its optional files between lstat and the ACL probe.
    return getattr(error, "winerror", None) in (2, 3, 5, 32, 33)


def _api(dll: str, name: str, result, *arguments):
    function = getattr(ctypes.WinDLL(dll, use_last_error=True), name)
    function.restype = result
    function.argtypes = arguments
    return function


def kernel(name: str, result, *arguments):
    return _api("kernel32", name, result, *arguments)


def resolve_long_path(path: Path) -> Path:
    """Expand Windows short names without using a link-following path resolver."""
    expand = kernel("GetLongPathNameW", w.DWORD, w.LPCWSTR, w.LPWSTR, w.DWORD)
    size = 260
    while True:
        buffer = ctypes.create_unicode_buffer(size)
        length = expand(str(path), buffer, size)
        if not length:
            error = ctypes.get_last_error()
            if error in (2, 3):  # ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND
                raise FileNotFoundError(errno.ENOENT, "Path does not exist", path)
            raise ctypes.WinError(error)
        if length < size:
            return Path(buffer.value)
        size = max(size + 1, length)


def close_handle(handle: int) -> None:
    if not kernel("CloseHandle", w.BOOL, w.HANDLE)(handle):
        raise ctypes.WinError(ctypes.get_last_error())


def creation_time(handle: int) -> str | None:
    created, exited, system, user = (w.FILETIME() for _ in range(4))
    if not kernel("GetProcessTimes", w.BOOL, w.HANDLE, *([ctypes.POINTER(w.FILETIME)] * 4))(
        handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(system), ctypes.byref(user),
    ):
        return None
    ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
    return f"windows:filetime:{ticks}" if ticks else None


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
        ("flags", w.DWORD), ("min_working_set", ctypes.c_size_t),
        ("max_working_set", ctypes.c_size_t), ("max_processes", w.DWORD),
        ("affinity", ctypes.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("basic", _BasicLimits), ("io", ctypes.c_uint64 * 6),
        ("memory", ctypes.c_size_t * 4),
    ]


class _Accounting(ctypes.Structure):
    _fields_ = [
        ("times", ctypes.c_int64 * 4), ("page_faults", w.DWORD),
        ("total", w.DWORD), ("active", w.DWORD), ("terminated", w.DWORD),
    ]


class Job:
    def __init__(self) -> None:
        # Unnamed and noninheritable. Only the supervisor holds a job handle.
        self.handle = kernel("CreateJobObjectW", w.HANDLE, ctypes.c_void_p, w.LPCWSTR)(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = _ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel("SetInformationJobObject", w.BOOL, w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD)(
            self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits),  # JobObjectExtendedLimitInformation
        ):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def assign(self, process_handle: int) -> None:
        if not kernel("AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)(self.handle, process_handle):
            raise ctypes.WinError(ctypes.get_last_error())

    def is_alive(self) -> bool:
        accounting = _Accounting()
        if not kernel(
            "QueryInformationJobObject", w.BOOL, w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.c_void_p,
        )(self.handle, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return accounting.active != 0

    def process_ids(self) -> list[int]:
        """Return the PIDs currently assigned to the job (JobObjectBasicProcessIdList)."""
        query = kernel(
            "QueryInformationJobObject", w.BOOL, w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.c_void_p,
        )
        # JOBOBJECT_BASIC_PROCESS_ID_LIST: DWORD assigned, DWORD listed, then a
        # ULONG_PTR array. Two DWORDs keep the array at offset 8 on 32 and 64 bit.
        header, item = 8, ctypes.sizeof(ctypes.c_size_t)
        capacity = 64
        for _ in range(16):
            buffer = ctypes.create_string_buffer(header + capacity * item)
            if query(self.handle, 3, buffer, len(buffer), None):
                listed = min(ctypes.c_uint32.from_buffer(buffer, 4).value, capacity)
                return [int(pid) for pid in (ctypes.c_size_t * listed).from_buffer(buffer, header)]
            error = ctypes.get_last_error()
            if error != 234:  # ERROR_MORE_DATA: the job gained processes.
                raise ctypes.WinError(error)
            assigned = ctypes.c_uint32.from_buffer(buffer, 0).value
            capacity = max(capacity * 2, assigned + 16)
        raise ctypes.WinError(234)

    def terminate(self) -> None:
        if not kernel("TerminateJobObject", w.BOOL, w.HANDLE, w.UINT)(self.handle, 125):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self) -> None:
        close_handle(self.handle)


def pipe_readable(fd: int) -> bool:
    import msvcrt

    available = w.DWORD()
    if not kernel(
        "PeekNamedPipe", w.BOOL, w.HANDLE, ctypes.c_void_p, w.DWORD,
        ctypes.c_void_p, ctypes.POINTER(w.DWORD), ctypes.c_void_p,
    )(msvcrt.get_osfhandle(fd), None, 0, None, ctypes.byref(available), None):
        error = ctypes.get_last_error()
        if error == 109:  # ERROR_BROKEN_PIPE: read returns EOF.
            return True
        raise ctypes.WinError(error)
    return bool(available.value)


def _security_api(name: str, result, *arguments):
    return _api("advapi32", name, result, *arguments)


@contextmanager
def _trusted_sids(*, shared_directory: bool = False):
    token = w.HANDLE()
    current_process = kernel("GetCurrentProcess", w.HANDLE)()
    if not _security_api("OpenProcessToken", w.BOOL, w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE))(
        current_process, 0x0008, ctypes.byref(token),  # TOKEN_QUERY
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    installer = ctypes.c_void_p()
    owner_rights = ctypes.c_void_p()
    try:
        get_token = _security_api(
            "GetTokenInformation", w.BOOL, w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD),
        )
        buffers = []

        def token_sid(info_class: int) -> int:
            size = w.DWORD()
            get_token(token, info_class, None, 0, ctypes.byref(size))
            if not size.value:
                raise ctypes.WinError(ctypes.get_last_error())
            info = ctypes.create_string_buffer(size.value)
            if not get_token(token, info_class, info, size, ctypes.byref(size)):
                raise ctypes.WinError(ctypes.get_last_error())
            buffers.append(info)  # Keep the SID memory alive while it is in use.
            return ctypes.cast(info, ctypes.POINTER(ctypes.c_void_p))[0]

        # TOKEN_USER and TOKEN_OWNER both start with a PSID. An elevated token
        # creates new objects with its TokenOwner (often BUILTIN\Administrators).
        user, token_owner = token_sid(1), token_sid(4)  # TokenUser, TokenOwner
        leaf_owners = [user, token_owner]
        trusted_owners = [*leaf_owners]
        make_sid = _security_api(
            "CreateWellKnownSid", w.BOOL, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(w.DWORD),
        )
        for kind in (22, 26):  # LocalSystem and BUILTIN\Administrators
            sid = ctypes.create_string_buffer(68)  # SECURITY_MAX_SID_SIZE
            size = w.DWORD(len(sid))
            if not make_sid(kind, None, sid, ctypes.byref(size)):
                raise ctypes.WinError(ctypes.get_last_error())
            buffers.append(sid)
            trusted_owners.append(sid)
        # NT SERVICE\TrustedInstaller owns system roots such as C:\. Trust it
        # for ancestors only, never as the owner of private state.
        convert_sid = _security_api("ConvertStringSidToSidW", w.BOOL, w.LPCWSTR, ctypes.POINTER(ctypes.c_void_p))
        if not convert_sid(TRUSTED_INSTALLER_SID, ctypes.byref(installer)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not convert_sid(OWNER_RIGHTS_SID, ctypes.byref(owner_rights)):
            raise ctypes.WinError(ctypes.get_last_error())
        ancestor_owners = [*trusted_owners, installer.value]
        trusted_aces = [*trusted_owners, owner_rights.value]
        ancestor_aces = [*ancestor_owners, owner_rights.value]
        # Shared directories such as the user profile may also belong to LocalSystem
        # or Administrators. Private state and all files require the user or token owner.
        allowed_leaf_owners = trusted_owners if shared_directory else leaf_owners
        yield allowed_leaf_owners, ancestor_owners, trusted_aces, ancestor_aces
    finally:
        try:
            for sid in (installer, owner_rights):
                if sid.value:
                    kernel("LocalFree", ctypes.c_void_p, ctypes.c_void_p)(sid)
        finally:
            close_handle(token)


def _sid_string(sid_ptr: int) -> str:
    sid = w.LPWSTR()
    convert = _security_api("ConvertSidToStringSidW", w.BOOL, ctypes.c_void_p, ctypes.POINTER(w.LPWSTR))
    if not convert(sid_ptr, ctypes.byref(sid)):
        error = ctypes.get_last_error()
        if error == 1337:  # ERROR_INVALID_SID
            raise UnsafePathError("Windows path ACL contains an invalid SID")
        raise ctypes.WinError(error)
    try:
        return sid.value
    finally:
        kernel("LocalFree", ctypes.c_void_p, ctypes.c_void_p)(sid)


def _is_capability_sid(sid_ptr: int) -> bool:
    return re.fullmatch(r"S-1-15-3(?:-[0-9]+){8,}", _sid_string(sid_ptr)) is not None


def _codex_sandbox_sid():
    computer = ctypes.create_unicode_buffer(16)  # MAX_COMPUTERNAME_LENGTH + 1
    size = w.DWORD(len(computer))
    dword_ptr = ctypes.POINTER(w.DWORD)
    if not kernel("GetComputerNameW", w.BOOL, w.LPWSTR, dword_ptr)(computer, ctypes.byref(size)):
        return None
    sid = ctypes.create_string_buffer(68)  # SECURITY_MAX_SID_SIZE
    domain = ctypes.create_unicode_buffer(len(computer))
    sid_size, domain_size = w.DWORD(len(sid)), w.DWORD(len(domain))
    use = ctypes.c_int()
    lookup = _security_api(
        "LookupAccountNameW", w.BOOL, w.LPCWSTR, w.LPCWSTR, ctypes.c_void_p,
        dword_ptr, w.LPWSTR, dword_ptr, ctypes.POINTER(ctypes.c_int),
    )
    if (lookup(None, f"{computer.value}\\CodexSandboxUsers", sid, ctypes.byref(sid_size),
               domain, ctypes.byref(domain_size), ctypes.byref(use))
            and use.value == 4  # SidTypeAlias
            and domain.value.casefold() == computer.value.casefold()):
        return sid
    return None


def _private_acl(handle: int, *, ancestor: bool = False, private: bool = True, directory: bool = False) -> bytes:
    owner, dacl, descriptor = (ctypes.c_void_p() for _ in range(3))
    ptr = ctypes.POINTER(ctypes.c_void_p)
    result = _security_api(
        "GetSecurityInfo", w.DWORD, w.HANDLE, ctypes.c_int, w.DWORD, ptr, ptr, ptr, ptr, ptr,
    )(handle, 1, 5, ctypes.byref(owner), None, ctypes.byref(dacl), None, ctypes.byref(descriptor))
    if result:
        raise ctypes.WinError(result)
    try:
        equal_sid = _security_api("EqualSid", w.BOOL, ctypes.c_void_p, ctypes.c_void_p)
        with _trusted_sids(shared_directory=directory and not private) as (
            leaf_owners, ancestor_owners, trusted_aces, ancestor_aces,
        ):
            allowed_owners = ancestor_owners if ancestor else leaf_owners
            if not dacl or not owner:
                raise UnsafePathError("Windows path has an unverified owner or DACL")
            if not any(equal_sid(owner, sid) for sid in allowed_owners):
                raise UnsafePathError(f"Windows path has an unverified owner: {_sid_string(owner.value)}")
            # OWNER RIGHTS applies to the object's verified owner.
            allowed_ace_sids = ancestor_aces if ancestor else trusted_aces
            # Reject grants to other principals. On ancestors, allow creation of
            # siblings and traversal, but forbid modifying, deleting or redirecting
            # the directory or deleting its children. For private data also forbid
            # reading the file's contents or listing the directory.
            leaf_write = 0x500D0156
            forbidden = 0x500D0150 if ancestor else leaf_write
            if private and not ancestor:
                forbidden |= 0x80000001  # GENERIC_READ | FILE_READ_DATA/FILE_LIST_DIRECTORY
            get_ace = _security_api("GetAce", w.BOOL, ctypes.c_void_p, w.DWORD, ptr)
            _, _, count, _ = (ctypes.c_uint16 * 4).from_address(dacl.value)
            entries = []
            for index in range(count):
                ace = ctypes.c_void_p()
                if not get_ace(dacl, index, ctypes.byref(ace)):
                    raise ctypes.WinError(ctypes.get_last_error())
                kind, flags = (ctypes.c_ubyte * 2).from_address(ace.value)
                size = ctypes.c_uint16.from_address(ace.value + 2).value
                entries.append(ctypes.string_at(ace.value, size))
                if flags & 0x08 or kind == 1:  # INHERIT_ONLY or ACCESS_DENIED_ACE
                    continue
                if kind != 0 or size < 16:
                    raise UnsafePathError("Windows path has an unsupported access control entry")
                mask = ctypes.c_uint32.from_address(ace.value + 4).value
                sid_ptr = ace.value + 8
                if any(equal_sid(sid_ptr, sid) for sid in allowed_ace_sids):
                    continue
                if not mask & forbidden:
                    # Other principals may create siblings on ancestors. Codex's
                    # sandbox group must also lack FILE_ADD_FILE and FILE_ADD_SUBDIRECTORY.
                    sandbox = (
                        _codex_sandbox_sid()
                        if ancestor and mask & 0x6 and _sid_string(sid_ptr).startswith("S-1-5-21-")
                        else None
                    )
                    if sandbox is None or not equal_sid(sid_ptr, sandbox):
                        continue
                elif directory and private and not ancestor and not mask & leaf_write:
                    # The exception applies to directory traversal and listing only.
                    # Private files still require an ACL that protects their contents.
                    sandbox = _codex_sandbox_sid()
                    if sandbox is not None and equal_sid(sid_ptr, sandbox):
                        continue
                if (ancestor or flags & 0x10) and _is_capability_sid(sid_ptr):  # INHERITED_ACE
                    continue
                raise UnsafePathError(f"Windows path grants access to an unverified principal: {_sid_string(sid_ptr)}")
            return b"".join(entries)
    finally:
        kernel("LocalFree", ctypes.c_void_p, ctypes.c_void_p)(descriptor)


@contextmanager
def _pinned_path(
    path: Path,
    *,
    private: bool = True,
    ancestor_only: bool = False,
    share_delete: bool = False,
):
    """Pin every component against replacement and inspect its open handle."""
    from oksoko.platform import get_platform

    platform = get_platform()
    path = platform.canonical_state_path(path)
    platform.lstat(path)
    create = kernel("CreateFileW", w.HANDLE, w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p,
                    w.DWORD, w.DWORD, w.HANDLE)
    with ExitStack() as handles:
        for entry in (*reversed(path.parents), path):
            share_mode = 7 if share_delete and entry == path else 3
            handle = create(str(entry), 0x20080, share_mode, None, 3, 0x02200000, None)
            # READ_CONTROL | FILE_READ_ATTRIBUTES,
            # FILE_SHARE_READ | FILE_SHARE_WRITE (plus FILE_SHARE_DELETE on leaf when requested),
            # OPEN_EXISTING, BACKUP_SEMANTICS | OPEN_REPARSE_POINT.
            if handle == ctypes.c_void_p(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            handles.callback(close_handle, handle)
            attributes = (w.DWORD * 2)()
            if not kernel(
                "GetFileInformationByHandleEx", w.BOOL, w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD,
            )(handle, 9, attributes, ctypes.sizeof(attributes)):  # FileAttributeTagInfo
                raise ctypes.WinError(ctypes.get_last_error())
            if attributes[0] & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise UnsafePathError(f"Windows reparse point: {entry}")
            try:
                acl = _private_acl(
                    handle, ancestor=ancestor_only or entry != path, private=private,
                    directory=bool(attributes[0] & stat.FILE_ATTRIBUTE_DIRECTORY),
                )
            except UnsafePathError as exc:
                raise UnsafePathError(f"{exc} ({entry})") from exc
        yield acl


@contextmanager
def held_directory(path: Path):
    """Keep a directory, and with it those above it, from being renamed or deleted.

    Windows applies the share mode, which leaves out FILE_SHARE_DELETE here, only to a handle that can read the
    entries. The handles of _pinned_path cannot.
    """
    create = kernel("CreateFileW", w.HANDLE, w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p,
                    w.DWORD, w.DWORD, w.HANDLE)
    # FILE_LIST_DIRECTORY | FILE_READ_ATTRIBUTES, FILE_SHARE_READ | FILE_SHARE_WRITE, OPEN_EXISTING,
    # BACKUP_SEMANTICS | OPEN_REPARSE_POINT.
    handle = create(str(path), 0x81, 3, None, 3, 0x02200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        close_handle(handle)


def verified_acl(path: Path, *, private: bool = True, share_delete: bool = False) -> bytes:
    if share_delete:
        with _pinned_path(path, private=private, share_delete=True) as acl:
            return acl
    with _pinned_path(path, private=private) as acl:
        return acl


def move(source: Path, target: Path, *, replace: bool = False) -> None:
    flags = 8 | int(replace)  # MOVEFILE_WRITE_THROUGH | optional MOVEFILE_REPLACE_EXISTING
    if not kernel("MoveFileExW", w.BOOL, w.LPCWSTR, w.LPCWSTR, w.DWORD)(str(source), str(target), flags):
        error = ctypes.get_last_error()
        if error in (80, 183):
            raise FileExistsError(str(target))
        raise ctypes.WinError(error)


def open_verified_file(path: Path, flags: int, *, private: bool = True) -> int:
    import msvcrt

    from oksoko.platform import get_platform

    platform = get_platform()
    path = platform.canonical_state_path(path)
    try:
        platform.lstat(path)
    except FileNotFoundError:
        pass
    access_mode = flags & (os.O_WRONLY | os.O_RDWR)
    access = {os.O_RDONLY: 0x80000000, os.O_WRONLY: 0x40000000, os.O_RDWR: 0xC0000000}[access_mode]
    disposition = 1 if flags & os.O_EXCL else 4 if flags & os.O_CREAT else 3
    with _pinned_path(path.parent, ancestor_only=True):
        create = kernel("CreateFileW", w.HANDLE, w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p,
                        w.DWORD, w.DWORD, w.HANDLE)
        handle = create(str(path), access | 0x20000, 3, None, disposition, 0x00200000, None)
        if handle == ctypes.c_void_p(-1).value:
            error = ctypes.get_last_error()
            if error in (80, 183):
                raise FileExistsError(str(path))
            raise ctypes.WinError(error)
        try:
            try:
                _private_acl(handle, private=private)
            except UnsafePathError as exc:
                raise UnsafePathError(f"{exc} ({path})") from exc
            info = platform.lstat(path)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise UnsafePathError(f"Windows path is not a single-link regular file: {path}")
            fd = msvcrt.open_osfhandle(handle, access_mode | os.O_BINARY | (flags & os.O_APPEND))
        except BaseException:
            close_handle(handle)
            raise
        return fd


class _Overlapped(ctypes.Structure):
    _fields_ = [
        ("internal", ctypes.c_size_t), ("internal_high", ctypes.c_size_t),
        ("offset", w.DWORD), ("offset_high", w.DWORD), ("event", w.HANDLE),
    ]


@contextmanager
def state_lock(path: Path, *, exclusive: bool, blocking: bool = False):
    import msvcrt

    fd = open_verified_file(path, os.O_RDWR | os.O_CREAT)
    try:
        flags = (2 if exclusive else 0) | (0 if blocking else 1)
        if not kernel(
            "LockFileEx", w.BOOL, w.HANDLE, w.DWORD, w.DWORD, w.DWORD, w.DWORD, ctypes.POINTER(_Overlapped),
        )(msvcrt.get_osfhandle(fd), flags, 0, 1, 0, ctypes.byref(_Overlapped())):
            raise ctypes.WinError(ctypes.get_last_error())
        yield
    finally:
        os.close(fd)  # Closing the handle releases its byte-range lock.
