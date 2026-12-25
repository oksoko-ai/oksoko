"""Whole-file read receipts from the Claude Code `stream-json` event stream.

The Read tool reports each reading twice: as numbered text shown to the model and as structured
content beside it. A receipt needs both, for the same declared path, in the main conversation of
one session, and a message of the model that first appears after the result, which shows that the
result reached it. One message can arrive in several events, also around the result of its first call,
and its first event can say nothing.
A long file can arrive in several segments, so lines are assembled until the answered segments cover it.
A call that gets another result before an answer may have shown the model that one instead: its
segment is withdrawn with the lines that no other segment showed, and a file without segments leaves
no trace. Only digests outlive a completed file.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from hashlib import sha256
from pathlib import Path
from typing import Any

from oksoko.council_sources import MAX_SOURCE_BYTES, SourceRead

_MAX_CALLS = 4096


def _is_said(block: object) -> bool:
    """Tell whether a block shows that the model answered. An empty one does not."""
    if not isinstance(block, dict):
        return False

    def has(key: str) -> bool:
        return isinstance(block.get(key), str) and bool(block[key].strip())

    kind = block.get("type")
    return (kind == "text" and has("text") or kind == "tool_use" and has("id") and has("name")
            # A model can hide its reasoning. The block then holds only the signature.
            or kind == "thinking" and (has("thinking") or has("signature"))
            or kind == "redacted_thinking" and has("data"))


class _Segments:
    """The lines of one incomplete file, and the range of lines that each call showed."""

    __slots__ = ("total", "lines", "size", "shown", "proven")

    def __init__(self, total: int) -> None:
        self.total = total
        self.lines: dict[int, str] = {}
        self.size = 0
        # Per call: its first and last line, and how many answers of the model came before its result.
        self.shown: dict[str, tuple[int, int, int]] = {}
        # The calls whose reading a later answer shows to have reached the model.
        self.proven: set[str] = set()

    def add(self, call: str, start: int, lines: list[str], answers: int) -> bool:
        """Add the reading of one call. Return False when it contradicts the file or exceeds the bound."""
        self.shown[call] = start, start + len(lines) - 1, answers
        for number, line in enumerate(lines, start):
            known = self.lines.get(number)
            if known is None:
                self.lines[number] = line
                self.size += len(line) + 1
            elif known != line:
                return False
        return self.size <= MAX_SOURCE_BYTES + 1

    def withdraw(self, calls: Iterable[str]) -> None:
        """Drop the unproven readings of ``calls`` and the lines that no other reading showed."""
        dropped = False
        for call in calls:
            if call not in self.proven and self.shown.pop(call, None) is not None:
                dropped = True
        if not dropped:
            return
        ranges = sorted((first, last) for first, last, _ in self.shown.values())
        index = reach = 0
        for number in sorted(self.lines):
            while index < len(ranges) and ranges[index][0] <= number:
                reach = max(reach, ranges[index][1])
                index += 1
            if number > reach:
                self.size -= len(self.lines.pop(number)) + 1

    def prove(self, answers: int, lost: int) -> bool:
        """Count an answer of the model. Return whether the proven readings now cover the file."""
        proven = {call for call, (_, _, before) in self.shown.items() if answers - before > lost}
        if proven <= self.proven:
            return False  # Only a newly proven reading can complete the file.
        self.proven |= proven
        next_line = 1
        for first, last in sorted(self.shown[call][:2] for call in self.proven):
            if first > next_line:
                return False
            next_line = max(next_line, last + 1)
        return next_line > self.total

    def text(self) -> str | None:
        if len(self.lines) != self.total:
            return None
        return "\n".join(self.lines[number] for number in range(1, self.total + 1))


class ClaudeReadCollector:
    """Collect receipts for the declared source paths of one managed run."""

    def __init__(self, paths: Iterable[str], roots: Iterable[Path]) -> None:
        # Windows ignores the letter case of a path.
        self._paths = {os.path.normcase(path): path for path in paths}
        self._roots = tuple(dict.fromkeys(roots))
        # Every tool call seen, with its declared path while a result can still prove a reading.
        self._calls: dict[str, str | None] = {}
        # The incomplete files. One leaves when it is complete or rejected, or when no reading of it remains.
        self._segments: dict[str, _Segments] = {}
        self._rejected: set[str] = set()
        self._receipts: dict[str, SourceRead] = {}
        self._messages: set[str] = set()
        # The last message, while it has said nothing. It answers if it speaks before a result or a lost record.
        self._silent: str | None = None
        self._answers = 0
        self._session: str | None = None
        self._mixed = False
        # How many messages can have started in lost records.
        self._lost = 0

    def receipts(self, session: object) -> tuple[SourceRead, ...]:
        """Return the proven readings of ``session``, which the terminal record of the run names."""
        if session != self._session or self._mixed:
            return ()
        return tuple(self._receipts.values())

    def interrupt(self, messages: int = 1) -> None:
        """A record was lost. It could have held a result of any call that the model has not answered yet.

        So neither an open call, an unanswered reading nor a message that has said nothing yet counts.
        It could also have started up to ``messages`` messages, which look new when they are repeated later.
        """
        self._withdraw(None)
        self._calls = dict.fromkeys(self._calls)
        self._lost += messages
        self._silent = None

    def feed(self, event: dict[str, Any]) -> None:
        if event.get("type") == "system" and event.get("subtype") == "compact_boundary":
            # From here on the model has a summary. Its next message answers no result from before.
            self._withdraw(None)
            self._silent = None
            return
        # A subagent reads in its own conversation; its report is not the member's own reading.
        if "parent_tool_use_id" not in event or event["parent_tool_use_id"] is not None:
            return
        message = event.get("message")
        blocks = message.get("content") if isinstance(message, dict) else None
        if not isinstance(blocks, list) or event.get("type") not in ("assistant", "user"):
            return
        session = event.get("session_id")
        if not isinstance(session, str) or not session or self._session not in (None, session):
            self._mixed = True  # Another session, or none, leaves open which conversation holds a reading.
            return
        self._session = session
        if event["type"] == "assistant":
            identifier = message.get("id")
            # A message without an ID, or one that cannot be remembered, could be a repeated one.
            if (isinstance(identifier, str) and identifier and identifier not in self._messages
                    and len(self._messages) < _MAX_CALLS):
                self._messages.add(identifier)
                self._silent = identifier  # Its first event can hold only an empty block.
            if self._silent is not None and identifier == self._silent and any(map(_is_said, blocks)):
                self._silent = None
                self._answers += 1
                for path, segments in tuple(self._segments.items()):
                    if segments.prove(self._answers, self._lost):
                        del self._segments[path]
                        data = segments.text().encode("utf-8")
                        self._receipts[path] = SourceRead(sha256(path.encode()).hexdigest(),
                                                          sha256(data).hexdigest())
            for block in blocks:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    self._call(block)
        else:
            self._silent = None  # A message that started before a result cannot show that the model received it.
            results = [block for block in blocks if isinstance(block, dict) and block.get("type") == "tool_result"]
            for block in results:
                if isinstance(call := block.get("tool_use_id"), str):
                    self._withdraw(call)  # The model may have been shown this result instead of the first.
                    # The structured result belongs to the whole event, so it must describe a single call.
                    if len(results) > 1 and call in self._calls:
                        self._calls[call] = None
            if len(results) == 1:
                self._result(results[0], event.get("tool_use_result"))

    def _relative(self, value: object) -> str | None:
        if not isinstance(value, str) or not value or "\0" in value:
            return None
        path = Path(value)
        if not path.is_absolute():
            return self._paths.get(os.path.normcase(path))
        for root in self._roots:
            try:
                relative = path.relative_to(root)
            except ValueError:
                continue
            if (declared := self._paths.get(os.path.normcase(relative))) is not None:
                return declared
        return None

    def _call(self, block: dict[str, Any]) -> None:
        call, arguments = block.get("id"), block.get("input")
        if not isinstance(call, str) or not call:
            return
        path = None
        if block.get("name") == "Read" and isinstance(arguments, dict):
            path = self._relative(arguments.get("file_path"))
        if call not in self._calls:
            # Without room to remember a call, its ID could be used twice unnoticed.
            if len(self._calls) < _MAX_CALLS:
                self._calls[call] = path
        elif self._calls[call] != path:
            self._calls[call] = None

    def _withdraw(self, call: str | None) -> None:
        """Drop the unanswered reading of ``call``, or with None every unanswered reading."""
        for path, segments in tuple(self._segments.items()):
            segments.withdraw(tuple(segments.shown) if call is None else (call,))
            if not segments.shown:
                del self._segments[path]  # A withdrawn reading leaves no trace.

    def _result(self, block: dict[str, Any], structured: object) -> None:
        call = block.get("tool_use_id")
        path = self._calls.get(call) if isinstance(call, str) else None
        if path is None:
            return
        self._calls[call] = None  # One call has one result, and its ID cannot start another reading.
        shown = block.get("content")
        if (block.get("is_error", False) is not False or not isinstance(shown, str)
                or not isinstance(structured, dict) or structured.get("type") != "text"):
            return
        file = structured.get("file")
        if not isinstance(file, dict) or self._relative(file.get("filePath")) != path:
            return
        content, start, count, total = (file.get(key) for key in ("content", "startLine", "numLines", "totalLines"))
        if (not isinstance(content, str) or any(type(value) is not int for value in (start, count, total))
                or not 1 <= start <= total <= MAX_SOURCE_BYTES + 1):
            return
        lines = content.split("\n")
        if len(lines) != count or start + count - 1 > total:
            return
        # Count only what the model received, not what the tool read on its behalf.
        if shown != "\n".join(f"{number}\t{line}" for number, line in enumerate(lines, start)):
            return
        if path in self._receipts or path in self._rejected:
            return
        segments = self._segments.setdefault(path, _Segments(total))
        if segments.total == total and segments.add(call, start, lines, self._answers):
            # Only a later answer can prove this reading, but a complete file must be a valid source now.
            text = segments.text()
            if text is None:
                return
            try:
                if 0 < len(text.encode("utf-8")) <= MAX_SOURCE_BYTES:
                    return
            except UnicodeError:
                pass
        # The file changed between two readings, or it cannot be a declared source.
        self._rejected.add(path)
        del self._segments[path]
