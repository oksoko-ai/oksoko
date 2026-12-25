"""Check which file contents a Codex model was shown, from the session record of a finished run.

`codex exec --json` reports the complete output of a command. The model receives less: a script
decides what it passes on, and Codex cuts a tool result above its token limit. The session record
holds the tool call, the command that ran for it, and the result that the script passed on, before
that last cut. A reading counts only when one call contains both its command and its complete output,
and the whole result fits the limit, which the adapter sets for every source review. The model must also
have written a new message, with text, after that result.

The record must describe exactly one turn, up to its end. A record that is missing, damaged, too large,
cut short or ambiguous shows nothing. Neither does one that another account could have changed.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable, Iterator
from contextlib import ExitStack, contextmanager
import errno
import json
import os
import re
import shlex
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from oksoko.adapters.context import unique_provider_json
from oksoko.council_sources import SourceRead, observed_source_read
from oksoko.platform import get_platform

OUTPUT_TOKEN_LIMIT = 10_000
# Codex counts four bytes as one token. Keep some distance for its own rounding.
_MAX_RESULT_BYTES = OUTPUT_TOKEN_LIMIT * 4 - 1000
_THREAD_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_MAX_RECORD_BYTES = 16 << 20
_MAX_SESSION_BYTES = 256 << 20
_MAX_CALLS = 4096
_CALLS = frozenset({"function_call", "custom_tool_call"})
_RESULTS = frozenset({"function_call_output", "custom_tool_call_output"})
_HEADER = re.compile(r"(?:Script |Chunk ID: |Wall time: )[^\0]{0,400}?\nOutput:\n")
# The result object of a finished command, as Codex gives it to a script.
_COMMAND_RESULT = {"chunk_id": (str,), "exit_code": (int,), "original_token_count": (int,), "output": (str,),
                   "wall_time_seconds": (int, float)}


def _own_group(gid: int) -> bool:
    """Tell whether a group holds only this account. Where accounts have one, new files are often group-writable."""
    import grp
    import pwd

    try:
        account, group = pwd.getpwuid(os.geteuid()), grp.getgrgid(gid)
    except KeyError:
        return False
    # The group does not list an account that has it as its main group.
    return ((gid, group.gr_name) == (account.pw_gid, account.pw_name) and {*group.gr_mem} <= {account.pw_name}
            and all(other.pw_gid != gid or other.pw_uid == account.pw_uid for other in pwd.getpwall()))


def _has_acl(descriptor: int) -> bool:
    """Tell whether Linux keeps an access list. Its other accounts can only write if the group bits allow it."""
    try:
        return hasattr(os, "getxattr") and bool(os.getxattr(descriptor, "system.posix_acl_access"))
    except OSError as exc:
        if exc.errno in (errno.ENODATA, errno.ENOTSUP):
            return False
        raise


def _require_own(descriptor: int) -> None:
    """Refuse a file or directory that another account owns or can change."""
    info = os.fstat(descriptor)
    if (info.st_uid != os.geteuid() or info.st_mode & stat.S_IWOTH
            or info.st_mode & stat.S_IWGRP and (not _own_group(info.st_gid) or _has_acl(descriptor))):
        raise ValueError("another account can change the session record")


@contextmanager
def _own_directory(codex_home: Path, names: Iterable[str]) -> Iterator[int]:
    """Open a directory of this account below its Codex home. No link below that home is followed."""
    platform = get_platform()
    with ExitStack() as opened:
        parent = None
        for name in (codex_home, *names):
            parent = platform.open_directory(name, dir_fd=parent, nofollow=parent is not None)
            opened.callback(os.close, parent)
            _require_own(parent)
        yield parent


def _codex_day() -> tuple[str, str, str]:
    """Return the day for which Codex names its directory: that of the host, because Oksoko passes it no TZ."""
    try:
        with open("/etc/localtime", "rb") as host:
            zone = ZoneInfo.from_file(host)
    except (OSError, ValueError):
        zone = timezone.utc
    now = datetime.now(zone)
    return f"{now:%Y}", f"{now:%m}", f"{now:%d}"


def unusable_sessions(codex_home: Path) -> str | None:
    """Explain why a session record that Codex writes now would prove nothing, or return None.

    Codex keeps it below its home in a directory for the local day, and creates the ones that do not exist yet.
    """
    if get_platform().os_family == "windows":
        return None  # Codex gives no receipts there.
    names = ("sessions", *_codex_day())
    for depth in range(len(names), -1, -1):
        try:
            with _own_directory(codex_home, names[:depth]) as directory:
                if os.access(".", os.W_OK | os.X_OK, dir_fd=directory):
                    return None
                return "Codex cannot write its session record in this profile, so it cannot prove source readings."
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return ("The session directory of this Codex profile is a link, or another account can change it, or it "
                    "cannot be read, so its records cannot prove source readings.")
    return None


def _open_session(codex_home: Path, thread_id: str) -> int:
    """Open the only session record of a thread. Raise OSError or ValueError if there is no reliable one."""
    if not _THREAD_ID.fullmatch(thread_id):
        raise ValueError("invalid thread")
    path, = (codex_home / "sessions").glob(f"[0-9]*/[0-9]*/[0-9]*/rollout-*-{thread_id}.jsonl")
    platform = get_platform()
    if platform.os_family == "windows":
        # This checks the owner, the permissions and the links of the whole path.
        return platform.open_nofollow(path, os.O_RDONLY, nonblocking=True, private=False)
    *names, name = path.relative_to(codex_home).parts
    with _own_directory(codex_home, names) as directory:
        return platform.open_nofollow(name, os.O_RDONLY, dir_fd=directory, nonblocking=True)


def _records(codex_home: Path, thread_id: str) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield the type and payload of each event and response item, and the type of a compaction.

    An unreadable record raises ValueError.
    """
    with os.fdopen(_open_session(codex_home, thread_id), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _MAX_SESSION_BYTES:
            raise ValueError("unsupported session record")
        if get_platform().os_family != "windows":
            _require_own(stream.fileno())
        remaining = info.st_size
        while line := stream.readline(min(_MAX_RECORD_BYTES, remaining) + 1):
            remaining -= len(line)
            if len(line) > _MAX_RECORD_BYTES or remaining < 0:
                raise ValueError("oversized record")
            record = json.loads(line, object_pairs_hook=unique_provider_json)
            if not isinstance(record, dict) or not isinstance(record.get("type"), str):
                raise ValueError("unsupported record")
            if record["type"] in ("event_msg", "response_item"):
                payload = record.get("payload")
                if not isinstance(payload, dict) or not isinstance(payload.get("type"), str):
                    raise ValueError("unsupported record")
                yield record["type"], payload
            elif record["type"] == "compacted":
                yield "compacted", {"type": "compacted"}
        after = os.fstat(stream.fileno())
        if remaining or (after.st_size, after.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
            raise ValueError("the session record changed while it was read")


def _delivered(output: object, wanted: Collection[str]) -> Counter[str]:
    """Count which ``wanted`` texts a tool result holds, or nothing when Codex may have cut it for the model.

    Each block counts for one text. It is compared as it is before any envelope is removed, because a
    source can look like one. Scripts often pass on the complete result object of a command. The model
    then reads the text as a JSON string, which holds every character of it. No other object counts.
    """
    if isinstance(output, str):
        texts = [output]
    elif isinstance(output, list) and all(
        isinstance(block, dict) and block.get("type") == "input_text" and isinstance(block.get("text"), str)
        for block in output
    ):
        texts = [block["text"] for block in output]
    else:
        return Counter()
    if sum(len(text.encode("utf-8", errors="replace")) for text in texts) > _MAX_RESULT_BYTES:
        return Counter()
    found: Counter[str] = Counter()
    for text in texts:
        forms = [text]
        if header := _HEADER.match(text):
            forms.append(text[header.end():])
        try:
            value = json.loads(forms[-1], object_pairs_hook=unique_provider_json)
        except (ValueError, RecursionError):
            value = None
        if (isinstance(value, dict) and value.keys() == _COMMAND_RESULT.keys() and value["exit_code"] == 0
                and all(type(value[key]) in kinds for key, kinds in _COMMAND_RESULT.items())):
            forms.append(value["output"])
        if (match := next((form for form in forms if form in wanted), None)) is not None:
            found[match] += 1
    return found


def _command_read(payload: dict[str, Any], thread_id: str, turn: str | None) -> tuple[SourceRead, str] | None:
    """Return the whole-file read and its output from the record of one finished command."""
    item = payload.get("item")
    if (payload.get("type") != "item_completed" or not isinstance(item, dict)
            or item.get("type") != "CommandExecution"
            or turn is None or payload.get("turn_id") != turn or payload.get("thread_id") != thread_id):
        return None
    command, output = item.get("command"), item.get("aggregated_output")
    if not isinstance(command, list) or not all(isinstance(part, str) for part in command):
        return None
    read = observed_source_read(shlex.join(command), output, item.get("status"), item.get("exit_code"))
    return (read, output) if read else None


def _message(payload: dict[str, Any]) -> tuple[str, bool]:
    """Return what identifies a message of the model, and whether it says anything."""
    content, identifier = payload.get("content"), payload.get("id")
    says = isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") == "output_text" and isinstance(block.get("text"), str)
        and block["text"].strip() for block in content
    )
    return identifier if isinstance(identifier, str) and identifier else json.dumps(content, sort_keys=True), says


def shown_reads(codex_home: Path, thread_id: str | None, reads: Collection[SourceRead]) -> frozenset[SourceRead]:
    """Return those of ``reads`` whose complete output one tool call passed on to the model.

    Codex records a command between its tool call and the result of that call. A command that
    finished while several calls were open belongs to none of them.
    """
    delivered: dict[str, set[SourceRead]] = {}  # By call, until the model says something.
    shown: set[SourceRead] = set()
    completed = False
    calls: dict[str, str] = {}
    waiting: dict[str, dict[str, set[SourceRead]]] = {}
    messages: set[str] = set()
    turn = None
    try:
        if not thread_id or not reads:
            return frozenset()
        for record_type, payload in _records(codex_home, thread_id):
            kind = payload["type"]
            if record_type == "event_msg" and kind == "task_started":
                if turn is not None or not isinstance(payload.get("turn_id"), str):
                    return frozenset()
                turn = payload["turn_id"]
            elif record_type == "event_msg" and kind == "task_complete":
                if completed or turn is None or payload.get("turn_id") != turn:
                    return frozenset()
                completed = True
            elif record_type == "compacted":
                delivered.clear()  # From here on the model has a summary. Its next message answers no result from before.
            elif record_type == "response_item" and kind == "message" and payload.get("role") == "assistant":
                # A repeated message began before the result, also if it was empty then. It answers nothing.
                message, says = _message(payload)
                if message not in messages:
                    messages.add(message)
                    if says and turn is not None and not completed:
                        shown.update(*delivered.values())
                        delivered.clear()
            elif record_type == "event_msg" and len(waiting) == 1:
                if (found := _command_read(payload, thread_id, turn)) and found[0] in reads:
                    (commands,) = waiting.values()
                    commands.setdefault(found[1], set()).add(found[0])
            elif record_type == "response_item" and kind in _CALLS:
                call = payload.get("call_id")
                if not isinstance(call, str) or call in calls or len(calls) >= _MAX_CALLS:
                    return frozenset()
                calls[call] = kind
                waiting[call] = {}
            elif record_type == "response_item" and kind in _RESULTS:
                # A script can also send notices for its call later. They do not count as its result. Before the
                # model says something, it is open which of them it was shown as the result, so none counts.
                call = payload.get("call_id")
                if not isinstance(call, str) or call in calls and kind != f"{calls[call]}_output":
                    return frozenset()
                delivered.pop(call, None)
                commands = waiting.pop(call, {})
                texts = _delivered(payload.get("output"), commands) if commands else Counter()
                for text, found_reads in commands.items():
                    # Files with the same text need one passed-on text each.
                    if texts[text] >= len(found_reads):
                        delivered.setdefault(call, set()).update(found_reads)
    except (OSError, ValueError, RecursionError):
        return frozenset()
    return frozenset(shown) if completed else frozenset()
