"""Source-read receipts from Claude Code and strict councils with two provider families."""

import copy
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from itertools import count as counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from oksoko import core, git_utils
from oksoko.adapters import base as adapter_base
from oksoko.adapters import claude as claude_adapter
from oksoko.adapters.base import RunRequest, curated_prelaunch_diagnostic, without_records
from oksoko.adapters.claude import ClaudeAdapter, ClaudeSourceObserver, ClaudeStreamObserver
from oksoko.adapters.claude_reads import ClaudeReadCollector
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters import codex_sessions
from oksoko.adapters.codex_sessions import shown_reads
from oksoko.adapters.context import NativeContext
from oksoko.adapters.registry import AdapterRegistry
from oksoko.billing import BillingEvidence
from oksoko.config import load_global_config, resolve_paths, set_billing_ack, update_global_config
from oksoko.core import OksokoEngine
from oksoko.council import Council, council_outcome
from oksoko.council_round2 import RoundTwoPacket, SOURCE_EVALUATION_VERSION
from oksoko.council_sources import (
    MAX_SOURCE_BYTES, SOURCE_PROMPT_VERSION, SourceRead, pinned_sources, source_contract, source_paths,
    verify_checked_out_sources,
)
from oksoko.git_utils import GitError
from oksoko.models import ErrorKind, Role, TaskStatus
from oksoko.panel_i18n import translate
from oksoko.runner import MAX_RECORD_BYTES, ProcessResult, ProcessRunner, build_sanitized_env, capture_terminal_report
from oksoko.security import contains_credential
from oksoko.store import StateStore

# Recorded from Claude Code 2.1.339 against an offline fixture endpoint, then reduced to the used fields, with short IDs.
RECORDED = Path(__file__).parent / "fixtures" / "claude_read_events.jsonl"
# Windows needs a drive for an absolute path. The recorded events use /proj.
PROJECT = "C:/proj" if os.name == "nt" else "/proj"
ROOT = Path(PROJECT)
DIGEST = sha256(b"fixture").hexdigest()
MIXED = "a1B2c3D4e5F6g7H8" * 2


# Assembled here, so that no scanner takes this file for a leak.
SAMPLE_TOKENS = {
    "github": "ghp" + "_" + "a1B2" * 9,
    "openai": "sk" + "-proj-" + "a1B2" * 8,
    "aws": "AK" + "IA" + "ABCD1234" * 2,
    "jwt": ".".join(("ey" + "JhbGciOiJIUzI1NiJ9", "ey" + "JzdWIiOiJmaXh0dXJlIn0", "a1B2c3D4e5F6")),
    "bearer": "Authorization: Bear" + "er " + "a1B2" * 6,
    "value first": json.dumps({"value": "a1b2" * 6, "name": "SERVICE_API_KEY"}),
    "value first on lines": json.dumps({"value": "a1b2" * 6, "scope": "all", "name": "SERVICE_API_KEY"}, indent=2),
    "name far away": "API key\n" + "\n" * 9 + "a1B2" * 6,
    "no name": json.dumps({"id": "fixture", "data": "a1B2" * 6}),
    "in a public block": "-----BEGIN CERTIFICATE-----\napi_token: " + "a1b2" * 6 + "\n-----END CERTIFICATE-----",
    "known token in a certificate": "-----BEGIN CERTIFICATE-----\n" + "AK" + "IA" + "ABCD1234" * 2 + "\n-----END CERTIFICATE-----",
    "known token in a block of output": "-----BEGIN COMMAND OUTPUT-----\n" + "AK" + "IA" + "ABCD1234" * 2
                                        + "\n-----END COMMAND OUTPUT-----",
    "random value in a block of output": "-----BEGIN COMMAND OUTPUT-----\n" + "a1B2" * 12 + "\n-----END COMMAND OUTPUT-----",
    "block with another end": "-----BEGIN CERTIFICATE-----\n" + "a1B2" * 12 + "\n-----END COMMAND OUTPUT-----",
    "assignment in a certificate": "-----BEGIN CERTIFICATE-----\napi_key=" + "a1b2" * 6 + "\n-----END CERTIFICATE-----",
    "assignment without a value": "API_TOKEN= OTHER_NAME=" + "a1b2" * 5,
    "bearer service": "Authorization: Bear" + "er gl" + "pat-abcdefgh-ijklmnop",
    "bearer words": "Bear" + "er " + "abcdefgh" * 4,
    "lower case": "api_token: " + "a1b2" * 6,
    "upper case": "PASSWORD=" + "A1B2" * 6,
    "header": "Authorization: Fixture " + "a1b2" * 6,
    "cookie": "Cookie: theme=dark; sid=" + "a1b2" * 6 + "; lang=en",
    "folded cookie": "Cookie: theme=dark;\n sid=" + "a1b2" * 6,
    "quoted dots": "client_secret = '" + "ab1.cd2." * 4 + "'",
    "bare dots": "BOT_TOKEN=" + "a1B2" * 6 + ".a1B2.c3",
    "slack app": "xa" + "pp-1-A0B1C2D3-" + "a1b2" * 6,
    "stripe restricted": "rk" + "_live_" + "a1B2" * 6,
    "webhook": "https://discord" + ".com/api/webhooks/123456/" + "a1B2" * 12,
    "typed": "API_KEY: str | None = '" + "a1b2" * 6 + "'",
    "arrow": "'password' => '" + "a1b2" * 6 + "',",
    "bytes": "secret = b'" + "a1b2" * 6 + "=='",
    "compared": "if token == '" + "a1b2" * 6 + "':",
    "url": "postgres://fixture:" + "word" + "@db.example.org/main",
    "assigned": "client_secret = '" + "a1B2" * 6 + "'",
    "punctuation": "API_TOKEN=" + "a1B~c2D!" * 4,
    "colons": "api_token: " + "a1B2:c3D4," * 3,
    "bare parts": "API_TOKEN=" + "a1B.2cD.3e" * 4,
    "quoted punctuation": "api_token = \"" + "a1b$c2(d3)e4;" * 3 + "\"",
    "cookie punctuation": "Cookie: theme=dark; sid=" + "a1B|c2D^" * 4,
    "header punctuation": "Authorization: Fixture " + "a1B:c2D," * 4,
    "quoted header": "{'Cookie': 'sid=" + "a1B~c2D!" * 4 + "'}",
    "subscript": "os.environ[\"API_KEY\"] = \"" + "a1b2" * 6 + "\"",
    "default": "os.getenv(\"API_KEY\", \"" + "a1b2" * 6 + "\")",
    "next line": "API_KEY = (\n    \"" + "a1b2" * 6 + "\"\n)",
    "rust": "const TOKEN: &str = \"" + "a1b2" * 6 + "\";",
    "option": "tool --token " + "a1B2" * 6,
    "yaml block": "token: |\n  " + "a1b2" * 6,
    "json in a string": "\"{\\\"api_key\\\": \\\"" + "a1b2" * 6 + "\\\"}\"",
    "markup": "<password>" + "a1b2" * 6 + "</password>",
    "address": "webhook_token = 'https://example.org/hook/" + "a1B2" * 6 + "'",
    "random name": "API_TOKEN=$" + "a1B2" * 6,
    "google secret": "GOC" + "SPX-" + "a1B2" * 7,
    "padded": "data:\n  password: " + "a1b2" * 8 + "=\n",
    "equals sign": "password: Abc=" + "1d2e=" * 5,
    "later item": "tokens = [\"short\", \"" + "a1b2" * 6 + "\"]",
    "map": "API_KEYS = {\n    \"first\": \"short\",\n    \"second\": \"" + "a1b2" * 6 + "\",\n}",
    "yaml list": "tokens:\n  - short\n  - " + "a1b2" * 6 + "\n",
    "name and value": "- name: API_KEY\n  value: " + "a1b2" * 6,
    "json pair": "{\"name\": \"API_KEY\", \"value\": \"" + "a1b2" * 6 + "\"}",
    "property": "string ApiKey { get; set; } = \"" + "a1b2" * 6 + "\";",
    "terraform": "variable \"api_token\" {\n  type = string\n  default = \"" + "a1b2" * 6 + "\"\n}",
    "query": "https://example.org/?a=1&token=" + "a1b2" * 6 + "&b=2",
    "spaced name": "**API key:** " + "a1b2" * 6,
    "table": "| API_KEY | " + "a1b2" * 6 + " |",
    "sentence": "The token is " + "a1b2" * 6 + ".",
    "call": "define('API_KEY', '" + "a1b2" * 6 + "');",
    "here document": "token = <<EOT\n" + "a1b2" * 6 + "\nEOT",
    "license groups": "license_token: " + "-".join(["A1B2C"] * 5),
    "one letter case": "api_token = 'fixture_" + "abcdefghi1" * 2 + "'",
    "trailing comma": "client(token=" + "a1B2" * 6 + ",",
    "word as a name": "auth: " + "a1b2" * 6,
    "basic": "Authorization: Basi" + "c dXNlcjpwYXNzd29yZA==",
    "basic without padding": "Basi" + "c YWRtaW46YWRtaW4",
    "basic that looks like a word": "Basi" + "c bnFvdTpm",
    "basic service": "Authorization: Basi" + "c gl" + "pat-abcdefgh-ijklmnop",
    "bearer random letters": "Bear" + "er qXvTzKpLmWrYbNcD",
    "name that starts with a digest word": f'commit_token = "{MIXED}"',
    "digest word without a digest": f'token_commit = "{MIXED}"',
    "service token behind a digest name": 'token_sha256 = "gh' + "p_" + "a1B2" * 9 + '"',
    "value after a digest": f'token_sha256 = "{DIGEST}", token = "{MIXED}"',
    "password hash": f'password_hash = "{DIGEST}"',
    "key": "-----BEGIN " + "PRIVATE KEY-----\n" + "QUJD" * 16 + "\n-----END " + "PRIVATE KEY-----",
}


def receipt(path, text):
    data = text if isinstance(text, bytes) else text.encode()
    return SourceRead(sha256(path.encode()).hexdigest(), sha256(data).hexdigest())


def call(path, *, call_id="read-1", name="Read", parent=None, **arguments):
    path = path.replace("/proj", PROJECT, 1)
    return said(parent=parent, content={
        "type": "tool_use", "id": call_id, "name": name, "input": {"file_path": path, **arguments}})


_MESSAGES = counter()


def said(text="Report.", *, parent=None, content=None, session="synthetic", identifier=None):
    """A new message of the model. It shows that the results before it have reached the model."""
    return {"type": "assistant", "parent_tool_use_id": parent, "session_id": session,
            "message": {"id": identifier or f"msg_{next(_MESSAGES)}", "role": "assistant",
                        "content": [content or {"type": "text", "text": text}]}}


def answer(path, lines, *, start=1, total=None, call_id="read-1", parent=None):
    path = path.replace("/proj", PROJECT, 1)
    total = len(lines) if total is None else total
    return {
        "type": "user", "parent_tool_use_id": parent, "session_id": "synthetic",
        "message": {"role": "user", "content": [{
            "type": "tool_result", "tool_use_id": call_id,
            "content": "\n".join(f"{number}\t{line}" for number, line in enumerate(lines, start))}]},
        "tool_use_result": {"type": "text", "file": {
            "filePath": path, "content": "\n".join(lines), "numLines": len(lines),
            "startLine": start, "totalLines": total}},
    }


def terminal(text="Report.", **changes):
    return {"type": "result", "subtype": "success", "is_error": False, "result": text,
            "session_id": "synthetic", "usage": {"input_tokens": 3, "output_tokens": 4}, **changes}


def collect(*events, paths=("a.txt",), roots=(ROOT,)):
    collector = ClaudeReadCollector(paths, roots)
    for event in (*events, said()):
        collector.feed(event)
    return collector.receipts("synthetic")


class ClaudeReadCollectorTests(unittest.TestCase):
    def test_recorded_cli_events_give_receipts_for_the_exact_bytes(self):
        events = [json.loads(line) for line in
                  RECORDED.read_text(encoding="utf-8").replace("/proj", PROJECT).split("\n") if line]
        paths = ("src/a.py", "src/b.txt", "src/uni.txt", "src/missing.txt")
        proof = collect(*events, paths=paths)
        self.assertEqual(set(proof), {
            receipt("src/a.py", "alpha\nbeta\n"), receipt("src/b.txt", "no newline end"),
            receipt("src/uni.txt", "üğş \U0001f642\n\n\n"),
        })
        self.assertNotIn("alpha", repr(proof))
        # The tool rewrites line endings and drops a byte order mark: these never match the blob.
        altered = collect(*events, paths=("src/crlf.txt", "src/bom.txt"))
        self.assertNotIn(receipt("src/crlf.txt", b"x\r\ny\r\n"), altered)
        self.assertNotIn(receipt("src/bom.txt", b"\xef\xbb\xbfbom\n"), altered)

    def test_segments_are_joined_in_any_order_and_only_when_complete(self):
        first = (call("/proj/a.txt"), answer("/proj/a.txt", ["one", "two"], total=4))
        rest = (call("/proj/a.txt", call_id="read-2", offset=2),
                answer("/proj/a.txt", ["two", "three", ""], start=2, total=4, call_id="read-2"))
        expected = (receipt("a.txt", "one\ntwo\nthree\n"),)
        self.assertEqual(collect(*first), ())
        self.assertEqual(collect(*rest), ())
        self.assertEqual(collect(*first, *rest), expected)
        self.assertEqual(collect(*rest, *first), expected)
        self.assertEqual(collect(first[0], rest[0], rest[1], first[1]), expected)

    def test_withdrawing_one_call_preserves_other_proven_ranges(self):
        collector = ClaudeReadCollector(("a.txt",), (ROOT,))
        for event in (call("/proj/a.txt"), answer("/proj/a.txt", ["one", ""]), said(),
                      call("/proj/a.txt", call_id="read-2"),
                      answer("/proj/a.txt", ["one", ""], call_id="read-2"),
                      answer("/proj/a.txt", ["one", ""], call_id="read-2")):
            collector.feed(event)
        self.assertEqual(collector.receipts("synthetic"), (receipt("a.txt", "one\n"),))

        first = (call("/proj/a.txt"), answer("/proj/a.txt", ["one", "two"], total=4))
        collector = ClaudeReadCollector(("a.txt",), (ROOT,))
        for event in (*first, said(), call("/proj/a.txt", call_id="read-2", offset=2),
                      answer("/proj/a.txt", ["two", "three"], start=2, total=4, call_id="read-2"),
                      answer("/proj/a.txt", ["two", "three"], start=2, total=4, call_id="read-2"), said(),
                      call("/proj/a.txt", call_id="read-3", offset=2),
                      answer("/proj/a.txt", ["three", ""], start=3, total=4, call_id="read-3"), said()):
            collector.feed(event)
        self.assertEqual(collector.receipts("synthetic"), (receipt("a.txt", "one\ntwo\nthree\n"),))

    def test_a_repeated_result_withdraws_only_its_own_unanswered_lines(self):
        def read(call_id, lines, start=1, total=4):
            reading = call("/proj/a.txt", call_id=call_id)
            reading["message"]["id"] = "calls"  # One message of the model holds every call, so none answers another.
            return reading, answer("/proj/a.txt", lines, start=start, total=total, call_id=call_id)

        def repeat(call_id, lines, start=1, total=4):
            return answer("/proj/a.txt", lines, start=start, total=total, call_id=call_id)

        whole = ["one", "two", "three", ""]
        expected = (receipt("a.txt", "one\ntwo\nthree\n"),)
        # Two calls show the whole file and the second result is repeated before the model answers.
        self.assertEqual(collect(*read("read-1", whole), *read("read-2", whole), repeat("read-2", whole)), expected)
        self.assertEqual(collect(*read("read-1", whole), *read("read-2", whole), repeat("read-2", whole),
                                 repeat("read-1", whole)), ())
        # Of two overlapping segments, the withdrawn one takes only the lines that the other did not show.
        head, tail = read("read-1", whole[:3]), read("read-2", whole[1:], start=2)
        self.assertEqual(collect(*head, *tail, repeat("read-2", whole[1:], start=2)), ())
        self.assertEqual(collect(*head, *tail, repeat("read-2", whole[1:], start=2),
                                 *read("read-3", ["three", "four"], start=3)),
                         (receipt("a.txt", "one\ntwo\nthree\nfour"),))
        self.assertEqual(collect(*head, *tail, repeat("read-1", whole[:3]), *read("read-3", ["zero"])),
                         (receipt("a.txt", "zero\ntwo\nthree\n"),))
        # A withdrawn reading leaves no trace, also when the file then has another number of lines.
        for withdraw in (lambda collector: collector.feed(repeat("read-1", whole[:2])), ClaudeReadCollector.interrupt):
            with self.subTest(withdraw=withdraw):
                collector = ClaudeReadCollector(("a.txt",), (ROOT,))
                for event in read("read-1", whole[:2]):
                    collector.feed(event)
                withdraw(collector)
                for event in (*read("read-2", ["one", ""], total=2), said(), said()):
                    collector.feed(event)
                self.assertEqual(collector.receipts("synthetic"), (receipt("a.txt", "one\n"),))

    def test_a_message_after_a_compaction_does_not_answer_an_earlier_result(self):
        compaction = {"type": "system", "subtype": "compact_boundary", "session_id": "synthetic"}
        head = call("/proj/a.txt"), answer("/proj/a.txt", ["one", "two"], total=4)
        tail = (call("/proj/a.txt", call_id="read-2"),
                answer("/proj/a.txt", ["three", ""], start=3, total=4, call_id="read-2"))
        expected = (receipt("a.txt", "one\ntwo\nthree\n"),)
        self.assertEqual(collect(*head, *tail), expected)
        self.assertEqual(collect(*head, *tail, compaction, said()), ())
        self.assertEqual(collect(*head, compaction, *tail, said()), ())
        # What the model answered before stays read, and a new reading counts as usual.
        self.assertEqual(collect(*head, said(), compaction, *tail), expected)
        self.assertEqual(collect(*head, said(), *tail, said(), compaction), expected)

    def test_an_answered_reading_survives_a_lost_record_and_a_reused_call_id(self):
        head = call("/proj/a.txt"), answer("/proj/a.txt", ["one", "two"], total=4)
        tail = (call("/proj/a.txt", call_id="read-2"),
                answer("/proj/a.txt", ["three", ""], start=3, total=4, call_id="read-2"))
        expected = (receipt("a.txt", "one\ntwo\nthree\n"),)
        for answers, proof in ((1, ()), (2, expected)):
            with self.subTest(answers=answers):
                collector = ClaudeReadCollector(("a.txt",), (ROOT,))
                for event in (*head, said()):
                    collector.feed(event)
                collector.interrupt()  # The lost record could have started the next answer.
                for event in (*tail, *[said() for _ in range(answers)]):
                    collector.feed(event)
                self.assertEqual(collector.receipts("synthetic"), proof)
        # The ID of an answered call cannot show more lines, and its next result does not withdraw what it showed.
        reused = (call("/proj/a.txt"), answer("/proj/a.txt", ["three", ""], start=3, total=4))
        self.assertEqual(collect(*head, said(), *reused), ())
        self.assertEqual(collect(*head, said(), *reused, *tail), expected)
        self.assertEqual(collect(*head, said(), answer("/proj/a.txt", ["one", "TWO"], total=4), *tail), expected)

    def test_a_file_that_changes_between_segments_gives_no_receipt(self):
        first = (call("/proj/a.txt"), answer("/proj/a.txt", ["one", "two"], total=3))
        for lines, start, total in ((["TWO", "three"], 2, 3), (["three", "four"], 3, 4)):
            with self.subTest(lines=lines):
                second = (call("/proj/a.txt", call_id="read-2"),
                          answer("/proj/a.txt", lines, start=start, total=total, call_id="read-2"))
                later = (call("/proj/a.txt", call_id="read-3"),
                         answer("/proj/a.txt", ["one", "two", "three"], call_id="read-3"))
                self.assertEqual(collect(*first, *second, *later), ())

    def test_only_the_members_own_matching_successful_read_counts(self):
        good_call, good = call("/proj/a.txt"), answer("/proj/a.txt", ["one", ""])
        self.assertEqual(collect(good_call, good), (receipt("a.txt", "one\n"),))
        self.assertEqual(collect(call("a.txt"), good), (receipt("a.txt", "one\n"),))

        def changed(path, value):
            event = copy.deepcopy(good)
            target = event
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            return event

        # Windows ignores the letter case of a path; elsewhere it names another file.
        other_case = collect(call("/proj/A.TXT"), answer("/proj/A.TXT", ["one", ""]))
        self.assertEqual(other_case, (receipt("a.txt", "one\n"),) if os.name == "nt" else ())

        block = ("message", "content", 0)
        file = ("tool_use_result", "file")
        cases = {
            "result without a call": (good,),
            "subagent call": (call("/proj/a.txt", parent="task-1"), good),
            "subagent result": (good_call, answer("/proj/a.txt", ["one", ""], parent="task-1")),
            "unknown conversation": (good_call, {k: v for k, v in good.items() if k != "parent_tool_use_id"}),
            "another tool": (call("/proj/a.txt", name="Bash"), good),
            "undeclared file": (call("/proj/b.txt"), answer("/proj/b.txt", ["one", ""])),
            "outside the checkout": (call("/other/a.txt"), answer("/other/a.txt", ["one", ""])),
            "parent traversal": (call("/proj/x/../a.txt"), answer("/proj/x/../a.txt", ["one", ""])),
            "result names another file": (good_call, answer("/proj/b.txt", ["one", ""])),
            "another call": (good_call, answer("/proj/a.txt", ["one", ""], call_id="read-9")),
            "failed read": (good_call, changed((*block, "is_error"), True)),
            "text error": (good_call, changed(("tool_use_result",), "Error: missing")),
            "unchanged marker": (good_call, changed(("tool_use_result", "type"), "file_unchanged")),
            "model saw other text": (good_call, changed((*block, "content"), "1\tother\n2\t")),
            "model saw less": (good_call, changed((*block, "content"), "1\tone")),
            "model saw blocks": (good_call, changed((*block, "content"), [{"type": "text", "text": "1\tone\n2\t"}])),
            "wrong count": (good_call, changed((*file, "numLines"), 1)),
            "boolean count": (good_call, changed((*file, "startLine"), True)),
            "range beyond the file": (good_call, changed((*file, "totalLines"), 1)),
            "zero start": (good_call, changed((*file, "startLine"), 0)),
            "reused call id": (good_call, call("/proj/b.txt"), good),
        }
        for name, events in cases.items():
            with self.subTest(case=name):
                self.assertEqual(collect(*events), ())
        two = copy.deepcopy(good)
        two["message"]["content"].append(dict(two["message"]["content"][0], tool_use_id="read-2"))
        self.assertEqual(collect(good_call, call("/proj/a.txt", call_id="read-2"), two), ())
        # A result closes its call: a second result for the same call is not new evidence.
        partial = answer("/proj/a.txt", ["one"], total=2)
        rest = answer("/proj/a.txt", [""], start=2, total=2)
        self.assertEqual(collect(good_call, partial, rest), ())
        # Before an answer, it is open which of the two the model was shown. A new call reads the file again.
        repeated = dict(two, message=dict(two["message"], content=[
            dict(good["message"]["content"][0], tool_use_id=name) for name in ("read-7", "read-1")]))
        again = call("/proj/a.txt", call_id="read-3"), answer("/proj/a.txt", ["one", ""], call_id="read-3")
        for second in (answer("/proj/a.txt", ["other", ""]), changed((*block, "is_error"), True), good, repeated):
            self.assertEqual(collect(good_call, good, second), ())
            self.assertEqual(collect(good_call, good, said(), second), (receipt("a.txt", "one\n"),))
            self.assertEqual(collect(good_call, good, second, *again), (receipt("a.txt", "one\n"),))
        self.assertEqual(collect(good_call, repeated, good), ())
        self.assertEqual(collect(good_call, partial, partial, call("/proj/a.txt", call_id="read-4"),
                                 answer("/proj/a.txt", [""], start=2, total=2, call_id="read-4")), ())
        # Neither can the ID of a finished call start another reading, also when it belonged to another tool.
        self.assertEqual(collect(good_call, partial, good_call, rest), ())
        self.assertEqual(collect(call("/proj/a.txt", name="Bash"), good_call, good), ())
        self.assertEqual(collect(good_call, good_call, good), (receipt("a.txt", "one\n"),))
        with patch("oksoko.adapters.claude_reads._MAX_CALLS", 1):
            self.assertEqual(collect(call("/proj/b.txt", call_id="read-0"), good_call, good), ())

    def test_size_bounds_and_malformed_events_are_safe(self):
        exact = "x" * MAX_SOURCE_BYTES
        self.assertEqual(collect(call("/proj/a.txt"), answer("/proj/a.txt", [exact])), (receipt("a.txt", exact),))
        for text in (exact + "x", "ü" * (MAX_SOURCE_BYTES // 2 + 1), "\ud800"):
            self.assertEqual(collect(call("/proj/a.txt"), answer("/proj/a.txt", [text])), ())
        self.assertEqual(collect(call("/proj/a.txt"), answer("/proj/a.txt", ["x"], total=10**9)), ())
        for event in ({}, {"parent_tool_use_id": None}, {"parent_tool_use_id": None, "message": []},
                      {"type": "user", "parent_tool_use_id": None, "message": {"content": [None, {"type": "tool_result"}]}},
                      {"type": "assistant", "parent_tool_use_id": None,
                       "message": {"content": [{"type": "tool_use", "id": [], "name": "Read", "input": None}]}}):
            self.assertEqual(collect(event), ())


    def test_a_reading_belongs_to_one_session_and_needs_an_answer(self):
        read = call("/proj/a.txt"), answer("/proj/a.txt", ["one", ""])
        collector = ClaudeReadCollector(("a.txt",), (ROOT,))
        for event in read:
            collector.feed(event)
        self.assertEqual(collector.receipts("synthetic"), ())  # Nothing shows that the model received it.
        collector.feed(said(parent="task-1"))
        self.assertEqual(collector.receipts("synthetic"), ())
        collector.feed(said())
        self.assertEqual(collector.receipts("synthetic"), (receipt("a.txt", "one\n"),))
        for session in ("another", None, "", []):
            with self.subTest(session=session):
                self.assertEqual(collector.receipts(session), ())
                for position in (0, 1):
                    events = list(read)
                    events[position] = {**events[position], "session_id": session}
                    self.assertEqual(collect(*events), ())
        self.assertEqual(collect(*read, {k: v for k, v in said().items() if k != "session_id"}), ())

    def test_only_a_message_that_first_appears_after_the_result_is_an_answer(self):
        def proof(*events):
            collector = ClaudeReadCollector(("a.txt",), (ROOT,))
            for event in events:
                collector.feed(event)
            return collector.receipts("synthetic")

        earlier, reading, result = said("I will read it."), call("/proj/a.txt"), answer("/proj/a.txt", ["one", ""])
        expected = (receipt("a.txt", "one\n"),)
        same = said("Another part.", identifier=reading["message"]["id"])
        unnamed = [{**said(), "message": {**said()["message"], "id": value}} for value in (None, "", 7)]
        for late in (earlier, reading, same, *unnamed):
            with self.subTest(message=late["message"]):
                self.assertEqual(proof(earlier, reading, result, late), ())
                self.assertEqual(proof(earlier, reading, result, late, said()), expected)
                self.assertEqual(proof(earlier, reading, result, said(), late), expected)
        self.assertEqual(proof(reading, result, said("")), ())  # An empty text says nothing.
        for block in ({"type": "thinking", "thinking": "", "signature": "c2ln"}, {"type": "thinking", "thinking": "So."},
                      {"type": "redacted_thinking", "data": "ZGF0YQ"}, {"type": "tool_use", "id": "t", "name": "Read"}):
            with self.subTest(block=block):
                self.assertEqual(proof(reading, result, said(content=block)), expected)
                empty = {key: value if key == "type" else "" for key, value in block.items()}
                for nothing in (empty, {"type": block["type"]}, dict.fromkeys(block, 7) | {"type": block["type"]}):
                    self.assertEqual(proof(reading, result, said(content=nothing)), ())
        with patch("oksoko.adapters.claude_reads._MAX_CALLS", 1):
            self.assertEqual(proof(reading, result, said()), ())
        # A message can hold several calls, and the result of the first can arrive before the second call.
        second = call("/proj/b.txt", call_id="read-2")
        second["message"]["id"] = reading["message"]["id"]
        self.assertEqual(proof(reading, result, second, said()), expected)

    def test_a_message_that_starts_with_an_empty_block_answers_when_it_speaks(self):
        def proof(*events):
            collector = ClaudeReadCollector(("a.txt",), (ROOT,))
            for event in events:
                if isinstance(event, dict):
                    collector.feed(event)
                else:
                    event(collector)  # A lost record.
            return collector.receipts("synthetic")

        reading, result = call("/proj/a.txt"), answer("/proj/a.txt", ["one", ""])
        expected = (receipt("a.txt", "one\n"),)
        for block in ({"type": "text", "text": "Report."}, {"type": "tool_use", "id": "t", "name": "Grep"}):
            with self.subTest(block=block):
                start, rest = said("\n", identifier="msg_parts"), said(content=block, identifier="msg_parts")
                self.assertEqual(proof(reading, result, start, rest), expected)
                # A message that started before the result cannot show that the model received it.
                self.assertEqual(proof(reading, start, result, rest), ())
                self.assertEqual(proof(reading, result, start, ClaudeReadCollector.interrupt, rest), ())
                # A message counts once. After a lost record, which could have started one, a reading needs two.
                lost = ClaudeReadCollector.interrupt
                self.assertEqual(proof(lost, reading, result, start, rest, rest), ())
                self.assertEqual(proof(lost, reading, result, start, rest, said()), expected)
        # A repeated event of a counted message changes nothing, also while the next message is still silent.
        head = call("/proj/a.txt"), answer("/proj/a.txt", ["one"], total=3), said(identifier="msg_first")
        tail = (call("/proj/a.txt", call_id="read-2", offset=2),
                answer("/proj/a.txt", ["two", ""], start=2, total=3, call_id="read-2"))
        late = said("\n", identifier="msg_late"), said(identifier="msg_late")
        self.assertEqual(proof(*head, *tail, head[-1]), ())
        self.assertEqual(proof(*head, *tail, late[0], head[-1]), ())
        self.assertEqual(proof(*head, *tail, late[0], head[-1], late[1]), (receipt("a.txt", "one\ntwo\n"),))


class ClaudeSourceObserverTests(unittest.TestCase):
    def observe(self, *events, target=()):
        observer = ClaudeSourceObserver(ClaudeReadCollector(("a.txt",), (ROOT,)), *target)
        for event in events:
            observer.feed(event if event is None or isinstance(event, bytes) else json.dumps(event).encode() + b"\n")
        return observer

    def test_receipts_need_a_successful_terminal_result(self):
        read = (call("/proj/a.txt"), answer("/proj/a.txt", ["one", ""]), said())
        observer = self.observe(*read, terminal())
        self.assertEqual(observer.result(), (True, None))
        summary = observer.output_summary(4096)
        self.assertEqual(summary.text, "Report.")
        self.assertEqual(summary.metadata["source_reads"], (receipt("a.txt", "one\n"),))
        self.assertEqual(summary.metadata["usage_tokens"], 7)
        for events in (read, (*read, terminal(subtype="error_during_execution", is_error=True)),
                       (terminal(), *read), (*read, b"not json\n"), (*read[:2], terminal()),
                       (*read, terminal(session_id="another")), (*read, terminal(session_id=None)),
                       (*read, terminal(session_id="another"), terminal())):
            observer = self.observe(*events)
            observer.result()
            summary = observer.output_summary(4096)
            self.assertNotIn("source_reads", summary.metadata if summary else {})

    def test_every_terminal_result_must_complete_for_a_receipt(self):
        read = (call("/proj/a.txt"), answer("/proj/a.txt", ["one", ""]), said())
        for first in (terminal(is_error=True), terminal(subtype="refusal"), terminal(text=None), terminal()):
            with self.subTest(first=first):
                observer = self.observe(*read, first, terminal())
                ordinary = ClaudeStreamObserver()
                ordinary.feed(json.dumps(first) + "\n" + json.dumps(terminal()))
                self.assertEqual(ordinary.result(), (True, None))
                self.assertEqual(observer.result(), (True, None))
                self.assertEqual("source_reads" in observer.output_summary(4096).metadata, first == terminal())

    def test_a_damaged_possible_terminal_record_prevents_receipts_after_success(self):
        read = (call("/proj/a.txt"), answer("/proj/a.txt", ["one", ""]), said())
        for line, allowed in (
            (b'  {"type":"result",', False), (b'{"type":"error","error":"\xff"}', False),
            (b'{"error":', False), (b'{', False), (b'{"type":"user",', True), (b"notice {", True),
        ):
            with self.subTest(line=line):
                observer = self.observe(*read, line, terminal())
                self.assertEqual(observer.result(), (True, None))
                self.assertEqual("source_reads" in observer.output_summary(4096).metadata, allowed)

    def test_a_byte_order_mark_hides_no_record(self):
        read = (call("/proj/a.txt"), answer("/proj/a.txt", ["one", ""]), said())
        mark = b"\xef\xbb\xbf"
        failed = json.dumps(terminal(subtype="error_during_execution", is_error=True)).encode()
        # A terminal error record and a damaged possible one count, also after an earlier success.
        for tail, succeeded, allowed in ((mark + failed + b"\n", False, False),
                                         (mark + b'{"type":"result",\n', True, False),
                                         (mark + json.dumps(terminal()).encode() + b"\n", True, True)):
            with self.subTest(tail=tail[:30]):
                observer = self.observe(*read, terminal(), tail)
                self.assertEqual(observer.result() == (True, None), succeeded)
                summary = observer.output_summary(4096)
                self.assertEqual("source_reads" in (summary.metadata if summary else {}), allowed)
        # An oversized record with a mark is still known as a nonterminal one.
        observer = self.observe(call("/proj/a.txt"), answer("/proj/a.txt", ["one", ""]))
        observer.feed_long_record(mark + b'{"type":"system","subtype":')
        observer.feed(json.dumps(said()).encode() + b"\n" + json.dumps(terminal()).encode() + b"\n")
        self.assertEqual(observer.result(), (True, None))
        self.assertFalse(observer._incomplete_result)
        ordinary = ClaudeStreamObserver()
        ordinary.feed(json.dumps(terminal()).encode() + b"\n" + mark + failed)
        self.assertNotEqual(ordinary.result(), (True, None))
        plain = claude_adapter._ClaudeJsonObserver()
        plain.feed(mark + json.dumps(terminal()).encode())
        self.assertEqual(plain.result(), (True, None))

    def test_a_lost_terminal_record_prevents_receipts_even_if_the_next_result_succeeds(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        runner = ProcessRunner(root)
        read = (call("/proj/a.txt"), answer("/proj/a.txt", ["one", ""]), said())
        long_text = "x" * MAX_RECORD_BYTES
        echo = [sys.executable, "-I", "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"]
        for first, allowed in (
            (terminal(long_text, is_error=True), False), ({"error": long_text, "type": "result"}, False),
            ({"type": "error", "error": long_text}, False), (said(long_text), True),
        ):
            with self.subTest(first_key=next(iter(first)), kind=first["type"]), capture_terminal_report(True):
                stream = "\n".join(map(json.dumps, (*read, first, terminal())))
                process = runner.run(echo, cwd=root, stdin_text=stream, stdout_observer=self.observe())
                self.assertEqual(process.stdout_validation, (True, None))
                self.assertEqual("source_reads" in process.stdout_json.metadata, allowed)

    def test_records_after_a_byte_order_mark_or_carriage_return_are_not_notices(self):
        record = '{"text":"Invalid API key"}'
        for stdout, plain in (("\ufeff" + record, ""), ("before\r" + record, "before"),
                              ("\ufeffbefore\r\nmiddle\r" + record + "\rafter", "before\nmiddle\n\nafter")):
            with self.subTest(stdout=stdout):
                self.assertEqual(without_records(stdout), plain)
                for adapter in (ClaudeAdapter(), CodexAdapter()):
                    result = adapter.parse_output(ProcessResult(-9, stdout, "", False, False, 0, 1))
                    self.assertEqual(result.error_kind, ErrorKind.PROCESS_ERROR)

    def test_words_of_a_source_do_not_explain_a_killed_reviewer(self):
        lines = ["Usage Policy", "refusal", "content_policy_violation", "Invalid API key", "invalid token", "HTTP 401",
                 "429 Too Many Requests", "rate limit exceeded", "network error\u2028usage limit reached"]
        claude = [call("/proj/a.txt"), answer("/proj/a.txt", lines), said("\n".join(lines))]
        codex = [{"type": "thread.started", "thread_id": "one"}, {"type": "turn.started"},
                 {"type": "item.completed", "item": {
                     "type": "command_execution", "command": "cat a.txt", "aggregated_output": "\n".join(lines),
                     "exit_code": 0, "status": "completed"}}]
        for adapter, events in ((ClaudeAdapter(), claude), (CodexAdapter(), codex)):
            records = "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events)
            for tail, kind in (("", ErrorKind.PROCESS_ERROR), ('{"type":"assistant","text":"refusal', ErrorKind.PROCESS_ERROR),
                               ("Invalid API key\n", ErrorKind.AUTH_REQUIRED)):
                with self.subTest(adapter=adapter.name, tail=tail), patch.dict(
                        os.environ, {"OKSOKO_CLAUDE_STREAM_JSON_PILOT": "1"}):
                    result = adapter.parse_output(ProcessResult(-9, records + tail, "", False, False, 0, 1))
                    self.assertFalse(result.ok)
                    self.assertEqual(result.error_kind, kind)

    def test_only_plain_lines_around_the_records_explain_a_failure(self):
        record = {"type": "result", "result": "Invalid API key\nline", "usage": {"list": [1, "HTTP 401"]}}
        indented, line = json.dumps(record, indent=2), json.dumps(record)
        for stdout, kept in ((indented, ""), (line + line, ""), (line + " " + indented, ""), (f"  {indented}\n", ""),
                             (f"[{indented}]", ""), (f"before\n{indented}\nafter", "before\n\nafter"),
                             (f"before\n{indented[:-9]}", "before"), (f"{line} after", "after"),
                             ("[error] Invalid API key", "[error] Invalid API key"), ('[{"a":' * 100000, ""), ("{", ""),
                             (f'{line}\n{{ code: "ENOTFOUND" }}\n[[ERROR]]', '{ code: "ENOTFOUND" }\n[[ERROR]]'),
                             ("no {record} here", "no {record} here"), ("[\n" * 100000, ""), ("", "")):
            with self.subTest(stdout=stdout[:40]):
                self.assertEqual(without_records(stdout), kept)
        for stdout in ('["quota exceeded"]', '[\n"quota exceeded"\n]'):
            result = ClaudeAdapter().parse_output(ProcessResult(1, stdout, "", False, False, 0, 1))
            self.assertEqual(result.error_kind, ErrorKind.PROCESS_ERROR)
        result = ClaudeAdapter().parse_output(ProcessResult(1, indented, "", False, False, 0, 1))
        self.assertEqual(result.error_kind, ErrorKind.PROCESS_ERROR)

    def test_each_rule_for_a_record_in_the_output(self):
        record = json.dumps({"type": "result", "result": "quota exceeded"})
        self.addCleanup(sys.set_int_max_str_digits, sys.get_int_max_str_digits())
        sys.set_int_max_str_digits(640)
        cases = {
            # A document starts only at the beginning of a line or directly after another one.
            "inside a line": ('see {"a": 1} quota exceeded', 'see {"a": 1} quota exceeded'),
            "after a bracket of prose": ('note] ["quota exceeded"]', 'note] ["quota exceeded"]'),
            # One that decodes is dropped.
            "nested arrays": ('[\n["quota exceeded"],\n["b"]\n]', ""),
            "indented nested arrays": ('  [\n    ["quota exceeded"],\n    ["b"]\n  ]', ""),
            "two on one line": (f'{record} ["quota exceeded"]', ""),
            "array before an object": ('["a"]\t{"b": "quota exceeded"}', ""),
            "text around": (f"before\n{record}\nafter", "before\n\nafter"),
            "crlf": (f"before\r\n{record}\r\n[error] quota exceeded\r\nafter\r\n",
                     "before\n\n[error] quota exceeded\nafter"),
            # Only arrays without strings or objects can be part of a notice.
            "array and text": ('["warn"] quota exceeded', 'quota exceeded'),
            "quoted diagnosis": ('["quota exceeded"] stopped', "stopped"),
            "nested string": ('[1, [[true, "login required"]]] stopped', "stopped"),
            "nested object": ('[null, [[{}]]] stopped', "stopped"),
            "nested numbers": ("[[429], true, false, null] busy", "[[429], true, false, null] busy"),
            "status": ("[429] Too many requests", "[429] Too many requests"),
            "indented status": ("x\n  [429] Too many requests", "x\n  [429] Too many requests"),
            "status after a record": (f"{record} [429] Too many requests", "[429] Too many requests"),
            "array over lines and text": ('[\n"a"\n] quota exceeded', "quota exceeded"),
            # One that was cut off takes what follows.
            "end of the text": ("before\n[1,\n2,\n  \n", "before"),
            "unterminated string": ('before\n["quota exceeded', "before"),
            "too deep": ("before\n" + "[" * 100000 + "\nafter", "before"),
            "too many digits": ("before\n[" + "1" * 700 + "]\nafter", "before"),
            # So does a broken record.
            "broken record": ('{"text": "quota exceeded" garbage\nafter', ""),
            "broken record in arrays": ('[\n  [{"text": "quota exceeded" garbage\nafter', ""),
            # Otherwise the line of the error is plain.
            "label": ("[error] quota exceeded", "[error] quota exceeded"),
            "time": ("[2026-12-26 10:00] usage limit reached", "[2026-12-26 10:00] usage limit reached"),
            "braces": ("{error} quota exceeded", "{error} quota exceeded"),
            "label after a record": (f"{record} [error] quota exceeded", "[error] quota exceeded"),
            "error on a later line": ("[\n  1,\n  2\n[error] quota exceeded\nafter", "[error] quota exceeded\nafter"),
            "prose on a later line": ("before\n[\n1,\nquota exceeded\n", "before\nquota exceeded"),
            "empty": ("", ""),
        }
        for name, (stdout, kept) in cases.items():
            with self.subTest(case=name):
                self.assertEqual(without_records(stdout), kept)

    def test_every_cut_of_a_record_hides_its_contents(self):
        values = (r'"quota exceeded", true, false, null, -12.34e-56, 1E+3, 0, NaN, Infinity, -Infinity, '
                  r'"login required\\\"\n\u00ef\ud83d\ude03", [], {"key":"content_policy_violation"}')
        for document in (f"[{values}]", f'{{"items":[{values}]}}'):
            json.loads(document)
            for marker in ("", adapter_base.OUTPUT_TRUNCATION_MARKER):
                for cut in range(len(document) + 1):
                    with self.subTest(prefix=document[:cut], marked=bool(marker)):
                        self.assertEqual(without_records(document[:cut] + marker), "")
        for notice in ("[429] Too many requests", "notice [n", "[n] login required", "[error] quota exceeded"):
            self.assertEqual(without_records(notice), notice)
        for tail in ("tru", "-", "1e", "1.", "Na", "-Inf", r'"\u0'):
            stdout = '["login required", ' + tail + adapter_base.OUTPUT_TRUNCATION_MARKER
            self.assertEqual(without_records("before\n" + stdout), "before")
            process = ProcessResult(1, stdout, "", False, False, 0, 1, stdout_truncated=True)
            result = CodexAdapter().parse_output(process)
            self.assertEqual(result.error_kind, ErrorKind.PROCESS_ERROR)

    def test_dropping_records_takes_linear_time(self):
        decoded = []

        class CountingDecoder(json.JSONDecoder):
            def raw_decode(self, text, index=0):
                try:
                    value, end = super().raw_decode(text, index)
                except json.JSONDecodeError as exc:
                    decoded.append(exc.pos - index)
                    raise
                decoded.append(end - index)
                return value, end

        # Nested arrays that never close make every later line start look like a document.
        for hostile, kept in ((("  [\n" * 200 + "x\n") * 50, "\n".join("x" * 50)),
                              (("[\n" * 200 + "[error] quota\n") * 50, "\n".join(["[error] quota"] * 50)),
                              ("[\n" + "1,\n" * 50000 + "x", "x")):
            with self.subTest(hostile=hostile[:20]), patch.object(adapter_base.json, "JSONDecoder", CountingDecoder):
                decoded.clear()
                self.assertEqual(without_records(hostile), kept)
                self.assertLessEqual(sum(decoded), 2 * len(hostile))
                self.assertLessEqual(len(decoded), 2 * hostile.count("x") + 2 * hostile.count("[error]") + 1)

    def test_an_error_counts_in_every_output_form(self):
        error = {"error": {"type": "authentication_error", "message": "OAuth token has expired"}}
        events = [call("/proj/a.txt"), answer("/proj/a.txt", ["one", ""]), said()]
        for record in (error, {"type": None, **error}, {"type": "error", **error}):
            line = json.dumps(record) + "\n"
            for observer, before in ((self.observe(*events), events), (ClaudeStreamObserver(), events),
                                     (ClaudeAdapter().stdout_observer(), [])):
                with self.subTest(record=record, observer=type(observer).__name__):
                    if not isinstance(observer, ClaudeSourceObserver):
                        for event in before:
                            observer.feed(json.dumps(event).encode() + b"\n")
                    observer.feed(line.encode())
                    with patch.object(ClaudeAdapter, "stdout_observer", return_value=observer):
                        result = ClaudeAdapter().parse_output(
                            ProcessResult(1, line, "", False, False, 0, 1, stdout_validation=observer.result()))
                    self.assertEqual(result.error_kind, ErrorKind.AUTH_REQUIRED)

    def test_a_number_in_a_warning_does_not_explain_a_killed_process(self):
        warning = "Warning: update check returned HTTP 401"
        for stdout, stderr, kind in (("", warning, ErrorKind.PROCESS_ERROR), ("Invalid API key", warning, ErrorKind.AUTH_REQUIRED),
                                     ("", warning + "\nInvalid API key", ErrorKind.AUTH_REQUIRED),
                                     ("", "HTTP 401", ErrorKind.AUTH_REQUIRED)):
            with self.subTest(stdout=stdout, stderr=stderr):
                result = ClaudeAdapter().parse_output(ProcessResult(-9, stdout, stderr, False, False, 0, 1))
                self.assertEqual(result.error_kind, kind)

    def test_long_transcripts_and_oversized_records_do_not_hide_the_result(self):
        noise = said("z" * (MAX_RECORD_BYTES // 2))
        observer = self.observe(*[noise] * 12, None, call("/proj/a.txt"), answer("/proj/a.txt", ["one", ""]), said(),
                                said(), terminal())
        self.assertGreater(12 * len(json.dumps(noise)), observer.MAX_PARSE_BYTES)
        self.assertEqual(observer.result(), (True, None))
        self.assertEqual(len(observer.output_summary(4096).metadata["source_reads"]), 1)
        self.assertLess(sum(map(len, observer._chunks)), 4096)

    def test_a_lost_record_ends_the_open_calls_only(self):
        read = (call("/proj/a.txt"), answer("/proj/a.txt", ["one", ""]))
        again = (call("/proj/a.txt", call_id="read-2"), answer("/proj/a.txt", ["one", ""], call_id="read-2"))
        for lost in (None, b"not json\n", b'{"type":"user","type":"user"}\n'):
            for events, count in (((read[0], lost, read[1]), 0), ((read[0], lost, read[1], *again), 1), ((*read, lost), 0),
                                  ((*read, lost, *again), 1), ((*read, said(), lost), 1)):
                with self.subTest(lost=lost, events=len(events)):
                    observer = self.observe(*events, said(), said(), terminal())
                    self.assertEqual(observer.result(), (True, None))
                    self.assertEqual(len(observer.output_summary(4096).metadata.get("source_reads", ())), count)

    def test_a_message_lost_before_the_reading_does_not_answer_it_later(self):
        read = (call("/proj/a.txt"), answer("/proj/a.txt", ["one", ""]))
        earlier = said("I will read it.")
        repeated = json.dumps(earlier).encode()[:-1] + b', "type": "assistant"}\n'
        for lost, answers, count in ((None, (earlier,), 0), (None, (earlier, said()), 1), (b"a notice\n", (said(),), 1),
                                     (json.dumps(earlier).encode()[:-1] + b"\n", (earlier,), 0),
                                     # JSON can hide the letters of the key that names the message.
                                     (repeated.replace(b'"id"', b'"\\u0069d"'), (earlier,), 0),
                                     (repeated.replace(b'"id"', b'"i\\u0064"'), (earlier, said()), 1)):
            with self.subTest(lost=lost, answers=len(answers)):
                observer = self.observe(lost, *read, *answers, terminal())
                self.assertEqual(observer.result(), (True, None))
                self.assertEqual(len(observer.output_summary(4096).metadata.get("source_reads", ())), count)

    def test_adapter_streams_only_when_sources_are_declared(self):
        adapter = ClaudeAdapter()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"OKSOKO_CLAUDE_STREAM_JSON_PILOT": ""}):
            root = Path(tmp).resolve()
            request = RunRequest("Inspect", root, binary_path="/fake/claude",
                                 expected_state_roots=(root / "c", root / "d", root / "s"))
            self.assertEqual(adapter.build_command(request)[2:4], ["--output-format", "json"])
            declared = RunRequest("Inspect", root, binary_path="/fake/claude", source_receipts={"a.txt": ""},
                                  expected_state_roots=request.expected_state_roots)
            self.assertEqual(adapter.build_command(declared)[2:5], ["--output-format", "stream-json", "--verbose"])
            seen = []

            def execute(_self, _request, _runner, **_kwargs):
                seen.append(adapter.stdout_observer())
                return adapter.parse_output(ProcessResult(
                    returncode=_kwargs["code"], stdout="\n".join(map(json.dumps, (
                        call(str(root / "a.txt")), answer(str(root / "a.txt"), ["one", ""]), said(), terminal()))),
                    stderr="", timed_out=False, canceled=False, duration_seconds=0.0, pid=1))

            with patch("oksoko.adapters.base.BaseAdapter.execute", execute):
                result = adapter.execute(declared, None, code=0)
                failed = adapter.execute(declared, None, code=1)
                adapter.execute(request, None, code=0)
                with patch.dict(os.environ, {"OKSOKO_CLAUDE_STREAM_JSON_PILOT": "1"}):
                    adapter.execute(declared, None, code=0)
            self.assertTrue(result.ok)
            self.assertEqual(result.raw_metadata["source_reads"], (receipt("a.txt", "one\n"),))
            self.assertFalse(failed.ok)
            self.assertNotIn("source_reads", failed.raw_metadata)
            self.assertIsInstance(seen[0], ClaudeSourceObserver)
            self.assertIsNone(seen[0]._state_dir)  # Quota observations stay part of the pilot.
            self.assertNotIsInstance(seen[2], ClaudeStreamObserver)
            self.assertEqual(seen[3]._state_dir, root / "s")
            self.assertNotIsInstance(adapter.stdout_observer(), ClaudeSourceObserver)


_CLAUDE = r'''
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
mode = (Path.home() / "mode").read_text() if (Path.home() / "mode").exists() else ""
if args == ["--version"]:
    print("2.0.1 (Claude Code)" if mode == "old" else "2.1.339 (Claude Code)")
elif args == ["auth", "status"]:
    print(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max"}))
else:
    prompt = args[-1]
    with (Path.home() / "claude-runs").open("a") as log:
        log.write(json.dumps(args[:4]) + "\n")
    if mode == "fail":
        sys.exit("synthetic failure")
    if mode == "refused":
        sys.exit("This request violates our usage policy.")
    def emit(**event):
        print(json.dumps({"session_id": "synthetic", **event}), flush=True)
    def result(text):
        emit(type="result", subtype="success", is_error=False, result=text, session_id="synthetic",
             usage={"input_tokens": 5, "output_tokens": 5})
    if args[2] == "json":
        result('{"id":"claude:F-01","disposition":"accepted"}\n{"id":"codex:F-01","disposition":"accepted"}')
        sys.exit()
    path = Path.cwd() / "docs/source.txt"
    lines = path.read_text().split("\n")
    emit(type="system", subtype="init", cwd=str(Path.cwd()), session_id="synthetic")
    spans = [(0, 40), (40, len(lines))]
    if mode == "partial":
        spans.pop()
    for index, (start, stop) in enumerate(spans if "claimed" not in mode else []):
        part = lines[start:stop]
        emit(type="assistant", parent_tool_use_id=None, message={"id": f"m{index}", "role": "assistant", "content": [
            {"type": "tool_use", "id": f"r{index}", "name": "Read", "input": {"file_path": str(path)}}]})
        emit(type="user", parent_tool_use_id=None, message={"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"r{index}",
             "content": "\n".join(f"{n}\t{line}" for n, line in enumerate(part, start + 1))}]},
             tool_use_result={"type": "text", "file": {"filePath": str(path), "content": "\n".join(part),
                 "numLines": len(part), "startLine": start + 1, "totalLines": len(lines)}})
    emit(type="assistant", parent_tool_use_id=None, message={"id": "answer", "role": "assistant", "content": [
        {"type": "text", "text": "Report."}]})
    result("F-01 | docs/source.txt | low | Claude finding | line 1\n"
           '{"type":"SOURCE_REVIEW","path":"docs/source.txt","observation":"Ninety rows."}')
'''
_CODEX = r'''
import json, sys
from pathlib import Path
args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.172.0")
elif args == ["login", "status"]:
    print("Logged in using ChatGPT")
elif "exec" not in args:
    sys.exit(2)
else:
    body = Path("docs/source.txt").read_text()
    mode = (Path.home() / "mode").read_text() if (Path.home() / "mode").exists() else ""
    thread = "01a2ab19-f882-74d0-ab5f-46f727279104"
    sessions = Path.home() / ".codex/sessions/2026/12/25"
    sessions.mkdir(parents=True, exist_ok=True)
    shown = body[:300] + "\n...truncated...\n" + body[-300:] if "cut" in mode else body
    if "tool_output_token_limit=10000" not in args:
        shown = ""
    command = {"type": "CommandExecution", "command": ["/bin/bash", "-lc", "cat -- docs/source.txt"],
               "status": "completed", "exit_code": 0, "aggregated_output": body}
    records = (("event_msg", {"type": "task_started", "turn_id": "1"}),
               ("response_item", {"type": "custom_tool_call", "call_id": "1", "input": "text(r.output)"}),
               ("event_msg", {"type": "item_completed", "thread_id": thread, "turn_id": "1", "item": command}),
               ("response_item", {"type": "custom_tool_call_output", "call_id": "1", "output": [
                   {"type": "input_text", "text": "Script completed\nOutput:\n"}, {"type": "input_text", "text": shown}]}),
               ("response_item", {"type": "message", "role": "assistant", "id": "msg_1",
                                  "content": [{"type": "output_text", "text": "Done."}]}),
               ("event_msg", {"type": "task_complete", "turn_id": "1"}))
    (sessions / f"rollout-2026-12-25T00-00-00-{thread}.jsonl").write_text(
        "".join(json.dumps({"type": kind, "payload": record}) + "\n" for kind, record in records))
    def item(**fields):
        print(json.dumps({"type": "item.completed", "item": fields}), flush=True)
    print(json.dumps({"type": "thread.started", "thread_id": thread}), flush=True)
    item(id="1", type="command_execution", command="/bin/bash -lc 'cat -- docs/source.txt'", status="completed",
         exit_code=0, aggregated_output=body)
    notes = "".join(f"Note {n}: the finding is explained at length.\n" for n in range(150)) if "long" in mode else ""
    item(id="2", type="agent_message", text="F-01 | docs/source.txt | low | Codex finding | line 2\n" + notes +
         '{"type":"SOURCE_REVIEW","path":"docs/source.txt","observation":"Ninety rows."}')
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 5}}), flush=True)
'''


@unittest.skipIf(os.name == "nt", "the fixture CLIs are POSIX scripts")
class TwoFamilyCouncilTests(unittest.TestCase):
    """Run the real adapters, process runner and managed admission against offline fixture CLIs."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "home"
        (self.home / "bin").mkdir(parents=True)
        for name, body in (("claude", _CLAUDE), ("codex", _CODEX)):
            path = self.home / "bin" / name
            path.write_text(f"#!{sys.executable} -IB\n{body}", encoding="utf-8")
            path.chmod(0o755)
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "PATH": f"{self.home / 'bin'}:/usr/bin:/bin", "LC_ALL": "C.UTF-8",
        }, clear=True))
        self.repo = self.root / "repo"
        (self.repo / "docs").mkdir(parents=True)
        self.body = "".join(f"row {number}\n" for number in range(90))
        self.commit("docs/source.txt", self.body.encode(), init=True)
        registry = AdapterRegistry([ClaudeAdapter(), CodexAdapter()])
        self.engine = OksokoEngine(paths=resolve_paths(self.root / "state"), registry=registry)
        self.engine.init_project(self.repo, allowed_providers=["claude", "codex"])
        self.council = Council(self.engine, self.repo)

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org", *args], cwd=self.repo,
            check=True, capture_output=True,
            env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
        ).stdout.decode().strip()

    def commit(self, path, data, *, init=False):
        if init:
            self.git("init", "-q")
        (self.repo / path).write_bytes(data)
        self.git("add", path)
        self.git("commit", "-qm", "Fixture")
        return self.git("rev-parse", "HEAD")

    def run_council(self, mode="", path="docs/source.txt", *, chair="claude", rounds=1, members=("claude", "codex")):
        (self.home / "mode").write_text(mode)
        return self.council.run(f"Source files: {path}\nReview the fixture.", members=list(members),
                                chair=chair, rounds=rounds, timeout=60)

    def runs(self):
        log = self.home / "claude-runs"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def test_two_families_prove_their_readings_and_reach_a_complete_result(self):
        run = self.run_council()
        self.assertTrue(council_outcome(self.council.read(run["id"]))["complete"], run.get("reason"))
        for member in run["round_members"]["1"]:
            with self.subTest(member=member["provider"]):
                self.assertEqual(member["source_review"]["status"], "verified")
                self.assertTrue(member["source_review"]["observed_read"])
        # Only the review asks for the event stream. The chair keeps the ordinary output format.
        self.assertEqual([entry[2] for entry in self.runs()], ["stream-json", "json"])

    def test_strict_council_runs_with_an_older_trial_checkout(self):
        checkouts = self.engine.paths.worktrees_dir / self.council.project.project_id
        self.rehearse()
        old, = checkouts.iterdir()
        (old / "note.txt").write_text("keep")
        run = self.run_council()
        self.assertTrue(council_outcome(self.council.read(run["id"]))["complete"], run.get("reason"))
        self.assertEqual((old / "note.txt").read_text(), "keep")
        self.assertEqual(len(list(checkouts.glob("sources-*"))), 2)

    def test_mismatched_reviewer_checkout_is_kept_and_the_council_can_retry(self):
        rejected = []

        def verify(path, sources):
            if self.runs() and not rejected:
                rejected.append(path)
                (path / "docs/source.txt").write_text("different")
            verify_checked_out_sources(path, sources)

        with patch("oksoko.core.verify_checked_out_sources", side_effect=verify):
            run = self.run_council()
        path, = rejected
        refusal, = [entry for entry in run["skipped"] if "pinned bytes" in entry["reason"]]
        self.assertEqual(refusal["kept_checkout"], str(path))
        task = self.engine.store.get_task(refusal["task_id"])
        self.assertEqual((task.status, task.worktree_path), (TaskStatus.FAILED, None))
        self.council.retry(run["id"])
        done = self.council.retry(run["id"], resume_chair=True)
        self.assertTrue(council_outcome(done)["complete"], done.get("reason"))
        self.assertEqual((path / "docs/source.txt").read_text(), "different")

    def test_reviewer_checkout_creation_failure_reports_the_reserved_path(self):
        register = git_utils._run_git
        refused = []
        checkouts = self.engine.paths.worktrees_dir / self.council.project.project_id

        def fail_registration(args, *rest, **kwargs):
            if "-b" in args and Path(args[-2]).name.startswith("tsk-") and not refused:
                path = checkouts / Path(args[-2]).name
                refused.append(path)
                (path / "foreign").write_bytes(b"keep")
                self.git("branch", args[-3], args[-1])
            return register(args, *rest, **kwargs)

        with patch.object(git_utils, "_run_git", fail_registration):
            run = self.run_council()
        path, = refused
        refusal, = [entry for entry in run["skipped"] if "Failed to create Git worktree" in entry["reason"]]
        self.assertEqual(refusal["kept_checkout"], str(path))
        self.assertEqual(refusal["task_id"], path.name)
        self.assertEqual(self.engine.store.get_task(path.name).worktree_path, str(path))
        self.assertEqual((path / "foreign").read_bytes(), b"keep")

    def test_a_brief_with_a_byte_order_mark_still_requires_readable_sources(self):
        run = self.council.run("\ufeffSource files: missing.txt\nReview.", members=["claude", "codex"])
        self.assertEqual(run["source_paths"], ["missing.txt"])
        self.assertEqual((run["status"], self.runs()), ("stopped", []))

    def test_reports_match_their_digests_with_mixed_line_endings(self):
        result = {"task_id": "task", "code": None, "output": "  first\r\nsecond\rthird  \r\n"}
        with patch.object(self.council, "_stage", return_value=result):
            for phase in ("review", "round_2", "synthesis", "clarification", "audit"):
                with self.subTest(phase=phase):
                    summary = {"phase": phase, "round_reports": {"1": []}, "round_members": {"1": []},
                               "reviewers": []}
                    report = self.council._report(summary, None, {}, "", None, None)
                    expected = "  first\nsecond\nthird  \n"
                    if phase == "review":
                        member = dict(round=1, provider="one", report_id="r1-1", accessible_reports=[])
                        self.council._record_review(self.root, summary, member, report, lambda: None)
                        entry, = summary["round_reports"]["1"]
                        self.assertEqual(self.council._read_report(self.root, entry), expected)
                    else:
                        self.assertEqual(report[1], expected.rstrip("\n") if phase == "synthesis" else expected.strip())

    def test_round_two_saves_the_whole_response_before_its_digest(self):
        response = "A long response.\n" * 300
        for version in range(1, SOURCE_EVALUATION_VERSION + 1):
            with self.subTest(version=version):
                packet = RoundTwoPacket("all", ("r1-1",), "", version=version)
                part = dict(delivery="pending", evaluation="pending")
                member = dict(report_id=f"r2-{version}", active_round_2_part=packet.id, round_2_parts={"all": part})
                path = self.council._round_two_response_path(self.root, member, packet)

                def interrupt():
                    self.assertEqual(part["delivery"], "delivered")
                    self.assertTrue(path.is_file())
                    self.assertEqual(self.council._round_two_response(self.root, member, packet,
                                                                      part["response_sha256"]), response)
                    raise KeyboardInterrupt

                def finish():
                    self.council._finish_round_two_part(self.root, {}, member, [packet], packet, interrupt,
                                                        task_id="task", response=response)

                if version % 2:
                    path.write_text("Unrecorded response.")
                    path.chmod(0o600)
                with self.assertRaises(KeyboardInterrupt):
                    finish()
                path.write_text("Changed response.")
                with self.assertRaisesRegex(ValueError, "response has changed"):
                    finish()
                self.assertEqual(path.read_text(), "Changed response.")

    def test_the_chair_saves_the_whole_receipt_before_its_digest(self):
        call, text = {}, "A long decision.\n" * 300

        def interrupt():
            self.assertEqual(call["receipt_sha256"], sha256(text.encode()).hexdigest())
            self.assertEqual(self.council._chair_receipt_path(self.root, 0).read_text(), text)
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.council._store_chair_receipt(self.root, {"active_synthesis_call": 0}, call, ("task", text), interrupt)

    def test_a_claimed_or_partial_reading_stops_before_the_chair(self):
        for count, mode in enumerate(("claimed", "partial", "cut"), 1):
            with self.subTest(mode=mode):
                run = self.run_council(mode)
                self.assertEqual(run["stop_code"], "source_review_incomplete", run.get("reason"))
                states = {m["provider"]: m["source_review"]["status"] for m in run["round_members"]["1"]}
                missing = "codex" if mode == "cut" else "claude"  # Codex printed the file but showed a part.
                self.assertEqual(states, {name: "unverified" if name == missing else "verified" for name in states})
                self.assertFalse(council_outcome(run)["complete"])
                self.assertEqual(len(self.runs()), count)

    def test_a_reviewer_that_cannot_be_asked_again_stops_the_other_calls(self):
        run = self.run_council("refused")
        self.assertEqual({m["provider"]: m["status"] for m in run["round_members"]["1"]},
                         {"claude": "failed", "codex": "planned"})
        self.assertEqual((run["status"], run["stop_code"]), ("stopped", "source_review_incomplete"))
        skipped = run["skipped"][-1]
        self.assertEqual(skipped["error_kind"], "policy_refusal")
        task = self.engine.store.get_task(skipped["task_id"])
        self.assertEqual(skipped["kept_checkout"], task.worktree_path)
        self.assertTrue(Path(skipped["kept_checkout"]).is_dir())
        again = self.council.retry(run["id"])
        self.assertEqual((again["status"], again["stop_code"]), ("stopped", "source_review_incomplete"))
        self.assertEqual(len(self.runs()), 1)
        self.assertFalse((self.home / ".codex/sessions").exists())

    def test_a_reviewer_refused_before_any_reviewer_started_stops_the_other_calls(self):
        delegate = OksokoEngine.delegate_subtask

        def mismatched_checkout(engine, *args, **kwargs):
            if kwargs["spec"].provider == "claude":
                raise GitError("The isolated checkout does not match the pinned sources.")
            return delegate(engine, *args, **kwargs)

        with patch.object(OksokoEngine, "delegate_subtask", mismatched_checkout):
            run = self.run_council()
        self.assertEqual({m["provider"]: (m["status"], m["started"]) for m in run["round_members"]["1"]},
                         {"claude": ("skipped", False), "codex": ("planned", False)})
        self.assertEqual((run["status"], run["stop_code"]), ("stopped", "source_review_incomplete"))
        self.assertFalse((self.home / ".codex/sessions").exists())
        # A retry asks both of them.
        again = self.council.retry(run["id"])
        self.assertEqual({m["status"] for m in again["round_members"]["1"]}, {"reported"})

    def test_an_old_cli_and_unreadable_sources_stop_before_any_dispatch(self):
        run = self.run_council("old")
        self.assertEqual(run["stop_code"], "source_receipt_unsupported")
        self.assertEqual([entry["provider"] for entry in run["skipped"]], ["claude"])
        self.assertIn("2.1.332 or later", run["skipped"][0]["reason"])
        for name, data in (("docs/crlf.txt", b"one\r\ntwo\r\n"), ("docs/bom.txt", b"\xef\xbb\xbfone\n"),
                           ("docs/book.ipynb", b"{}\n"), ("docs/latin.txt", b"caf\xe9\n")):
            with self.subTest(name=name):
                self.commit(name, data)
                run = self.run_council(path=name)
                self.assertEqual(run["status"], "stopped")
                self.assertIn("required source", run["reason"])
        self.assertEqual(self.runs(), [])

    def test_only_a_normalizing_reader_restricts_line_endings(self):
        commit = self.commit("docs/crlf.txt", b"one\r\n")
        expected = {"docs/crlf.txt": sha256(b"one\r\n").hexdigest()}
        self.assertEqual(pinned_sources(self.repo, commit, ["docs/crlf.txt"], (), (CodexAdapter(),)), expected)
        with self.assertRaisesRegex(ValueError, "LF line endings"):
            pinned_sources(self.repo, commit, ["docs/crlf.txt"], (), (CodexAdapter(), ClaudeAdapter()))

    def test_a_source_that_codex_cannot_show_completely_stops_before_dispatch(self):
        limit = CodexAdapter.source_receipt_max_bytes
        commit = self.commit("docs/large.txt", b"x" * (limit + 1))
        for readers in ((), (ClaudeAdapter(),)):
            self.assertEqual(len(pinned_sources(self.repo, commit, ["docs/large.txt"], (), readers)), 1)
        run = self.run_council(path="docs/large.txt")
        self.assertEqual(run["status"], "stopped")
        self.assertIn(f"{limit} bytes", run["reason"])
        self.assertEqual(self.runs(), [])

    def test_a_source_with_a_credential_stops_before_any_cli(self):
        self.commit("docs/token.txt", f"notes\ntoken: {SAMPLE_TOKENS['github']}\n".encode())
        started = self.run_council("claimed")
        count = len(self.runs())
        with patch.object(AdapterRegistry, "cli_version", side_effect=AssertionError("no CLI")), \
                patch("oksoko.adapters.registry.AdapterRegistry.safe_discover", side_effect=AssertionError("no CLI")):
            run = self.run_council(path="docs/token.txt")
            with patch("oksoko.council_sources.contains_credential", return_value=True), \
                    self.assertRaisesRegex(ValueError, "looks like a credential"):
                self.council.retry(started["id"], retry_held="claude")
        self.assertEqual(run["status"], "stopped")
        self.assertIn("looks like a credential", run["reason"])
        self.assertNotIn(SAMPLE_TOKENS["github"], json.dumps(run))
        self.assertEqual(len(self.runs()), count)

    def test_credentials_are_told_from_ordinary_text(self):
        for name, token in SAMPLE_TOKENS.items():
            with self.subTest(name=name):
                self.assertTrue(contains_credential(f"before\n{token}\nafter\n"))
                # An escaped line break must not become a part of the name or the token.
                self.assertTrue(contains_credential(json.dumps({"text": f"before\r\n{token}\nafter"})))
                self.assertTrue(contains_credential("".join(f"+{line}\n" for line in token.split("\n"))))
        for start in ("\\u0022", "\\x22", "%22", "\\u001b[1;32m", "\x1b[0m", "\\\\n"):
            for token in ("AK" + "IA" + "ABCD1234" * 2, "xo" + "xb-1234567890-" + "a1B2" * 6):
                with self.subTest(start=start, token=token[:4]):
                    self.assertTrue(contains_credential(f"{start}{token}"))
        for text in ("Use bearer authentication. Bearer tokens-of-the-panel stay private.", "token = read_token(path)",
                     'password = "example"', "max_tokens: 10000", 'API_KEY = os.environ["SERVICE_API_KEY_V2"]',
                     "secret_key = settings.SECRET_KEY_FOR_VERSION2.value", "https://example.org/a:b@c",
                     "token = read_the_second_token_v2(path)", "Set the cookie: see section 2 of the guide.",
                     "token = tokens[index_of_the_second_2](", "API_TOKEN=${SERVICE_API_TOKEN_V2_LONG_NAME}",
                     "API_TOKEN=<your-service-api-token-v2>", 'h = {"Authorization": f"Bearer {self.access_token_v2}"}',
                     'TOKEN = re.compile(r"[A-Za-z0-9_]{20,}[a-f0-9]{8}")',
                     'token_url = "https://example.org/oauth2/v2/token"', "Set-Cookie: theme=dark; Path=/; HttpOnly",
                     'message = "The token of the api-v2-endpoint-of-region-eu1 has expired."',
                     "token:e.access2,refresh:function(t){return t.a2}",
                     'API_KEY = os.environ["SERVICE_API_KEY_V2_LONG"]', "token: str = read_token_v2(path_to_the_file)",
                     'tokens = {"a": read_v2(x), "b": os.environ["SERVICE_API_KEY_V2_LONG"]}',
                     "tokens = {'root': [(r'0[xX][0-9a-fA-F]+', Number.Hex), 'sampler1DArrayShadow']}",
                     "tokens:\n  - short\ncommit: " + "a1b2" * 10, 'tokens = []\ncommit = "' + "a1b2" * 10 + '"',
                     '{\n  "cookie": "^0.7.1",\n  "integrity": "sha512-' + "a1B2" * 8 + '"\n}',
                     'tokenizer = AutoTokenizer.from_pretrained("meta-llama/Llama-3.1-8B-Instruct")',
                     "self.auth_token = cache.get(self._version_keys[0], time_to_live)",
                     "token = parseAccessTokenV2Response(reply)", "token = parseAccessTokenV2Response",
                     "Pass the `--max-old-space-size=4096` flag.", "tokenizer_commits = ['" + "a1b2" * 10 + "']",
                     "def check(value):\n    pass\n\nBUILD = '" + "a1b2" * 10 + "'",
                     # Without a secret name nearby, this is a checksum or an identifier.
                     json.dumps({"value": "a1b2" * 6, "name": "build"}), "The commit " + "a1b2" * 10 + " is pinned.",
                     "ssh-ed25519 " + "a1B2" * 12 + " fixture", "data:image/png;base64," + "a1B2" * 12,
                     "-----BEGIN CERTIFICATE-----\n" + "a1B2" * 12 + "\n-----END CERTIFICATE-----",
                     "-----BEGIN NEW CERTIFICATE REQUEST-----\\n" + "a1B2" * 12 + "==\\n-----END NEW CERTIFICATE REQUEST-----",
                     "-----BEGIN PGP PUBLIC KEY BLOCK-----\n\n" + "a1B2" * 12 + "\n=a1B2\n-----END PGP PUBLIC KEY BLOCK-----",
                     "-----BEGIN PGP SIGNATURE-----\n\n" + "a1B2" * 12 + "==\n=a1B2\n-----END PGP SIGNATURE-----",
                     # The base64 bytes of words such as "Output" hold a colon.
                     "the Basic Output format", "Basic Option, Basic Order and Basic Only.",
                     "Bearer access_token_value", "Bearer AccessTokenProvider",
                     "Authorization: Bearer YOUR_ACCESS_TOKEN", f'token_sha256 = "{DIGEST}"',
                     json.dumps({"token_sha256": DIGEST}), "auth_token_commit: " + DIGEST[:40],
                     f'token = "sha256:{DIGEST}"', "API_TOKEN_SHA256=" + DIGEST.upper(), "token: sha512-" + DIGEST * 2,
                     json.dumps(json.dumps({"api_key_sha256": DIGEST}))):
            with self.subTest(text=text):
                self.assertFalse(contains_credential(text))
        root = Path(__file__).parents[1]
        for path in (*(root / "src").rglob("*.py"), *(root / "docs").glob("*.md")):
            with self.subTest(path=path.name):
                self.assertFalse(contains_credential(path.read_text(encoding="utf-8")))

    def test_the_credential_check_takes_no_quadratic_time(self):
        for head in ("token", "\\", "%4", "\\u00", "\x1b[1;", "token=", 'token=\\"', '"x', "token: |\n", "tokens = [", "Cookie: ",
                     "Bearer A", "Basic ", "token_sha256: "):
            for fill in (" ", "\n", ",", "[", '"', "a", "a=", 'token=\\"a '):
                for text in ((head + fill * 65536)[:65536], ((head + fill) * 16384)[:65536]):
                    started = time.process_time()
                    contains_credential(text)
                    # A linear check takes about a second, one quadratic pattern alone more than this limit.
                    self.assertLess(time.process_time() - started, 8, (head, fill))

    def rehearse(self, path="docs/source.txt", commit=None):
        commit = commit or self.git("rev-parse", "HEAD")
        self.council._rehearse_checkout(commit, pinned_sources(self.repo, commit, [path], (), (CodexAdapter(),)))

    def test_a_checkout_with_other_bytes_stops_before_any_cli(self):
        started = self.git("rev-parse", "HEAD")
        checkouts = self.engine.paths.worktrees_dir / self.council.project.project_id

        def attributes():
            self.commit(".gitattributes", b"*.txt text eol=crlf\n")
            # A local edit that Git does not report must not hide what a checkout of the commit gets.
            self.git("update-index", "--assume-unchanged", ".gitattributes")
            (self.repo / ".gitattributes").write_bytes(b"*.txt text eol=lf\n")

        def undo_attributes():
            self.git("update-index", "--no-assume-unchanged", ".gitattributes")
            self.git("reset", "-q", "--hard", started)

        def replacement():
            (self.root / "other").write_text("other\n")
            self.git("replace", "HEAD:docs/source.txt", self.git("hash-object", "-w", str(self.root / "other")))

        def no_room():
            checkouts.mkdir(parents=True, exist_ok=True)
            checkouts.chmod(0o500)

        for cause, undo, reason in (
            (attributes, undo_attributes, "pinned bytes"),
            (lambda: self.git("config", "core.autocrlf", "true"),
             lambda: self.git("config", "--unset", "core.autocrlf"), "pinned bytes"),
            (replacement, lambda: self.git("replace", "-d", self.git("rev-parse", "HEAD:docs/source.txt")), "pinned bytes"),
            (no_room, lambda: checkouts.chmod(0o700), "Failed to create Git worktree"),
        ):
            if cause is no_room and (os.name == "nt" or os.geteuid() == 0):
                continue
            with self.subTest(cause=cause.__name__, reason=reason):
                before = set(checkouts.iterdir()) if checkouts.exists() else set()
                cause()
                self.addCleanup(checkouts.chmod, 0o700)
                with patch("oksoko.adapters.registry.AdapterRegistry.safe_discover", side_effect=AssertionError("no CLI")), \
                        patch.object(AdapterRegistry, "cli_version", side_effect=AssertionError("no CLI")):
                    run = self.run_council()
                undo()
                self.assertEqual(run["status"], "stopped")
                self.assertIn(reason, run["reason"])
                added = set(checkouts.iterdir()) - before
                if cause is no_room:
                    self.assertEqual(added, set())
                else:
                    kept, = added
                    self.assertIn(f"oksoko/{kept.name}", self.git("branch", "--list"))
                    if cause is replacement:
                        self.assertEqual((kept / "docs/source.txt").read_text(), "other\n")
        self.rehearse()

    def test_a_project_directory_that_disappears_stops_the_trial_checkout(self):
        commit, moved = self.git("rev-parse", "HEAD"), self.repo.with_name("moved")
        sources = pinned_sources(self.repo, commit, ["docs/source.txt"], (), (CodexAdapter(),))
        self.repo.rename(moved)
        with self.assertRaises(GitError):
            self.council._rehearse_checkout(commit, sources)
        moved.rename(self.repo)
        self.assertEqual(self.git("for-each-ref", "refs/heads/oksoko"), "")

    def test_another_worktree_that_takes_the_place_of_a_checkout_is_kept(self):
        checkouts, run = self.engine.paths.worktrees_dir / self.council.project.project_id, git_utils._run_git

        def taken(args, *rest, **options):
            if "-b" in args:
                target = checkouts / Path(args[-2]).name
                self.git("worktree", "add", "-q", "-b", "mine", str(target))
                (target / "docs/source.txt").write_text("mine\n")
            return run(args, *rest, **options)

        with patch("oksoko.git_utils._run_git", taken), \
                self.assertRaisesRegex(GitError, "Existing files at .*Failed to create Git worktree") as raised:
            self.rehearse()
        # The finished checkout stays where Git knows it.
        staged, = checkouts.glob(".new-*/*")
        mine = checkouts / staged.name
        self.assertEqual(set(checkouts.iterdir()), {mine, staged.parent})
        self.assertEqual((staged / "docs/source.txt").read_text(), self.body)
        self.assertIn(str(staged), str(raised.exception))
        self.assertEqual((mine / "docs/source.txt").read_text(), "mine\n")
        self.assertIn(str(mine), str(raised.exception))
        self.assertNotIn("git branch -D", str(raised.exception))

        branches = []

        def branch_taken(args, *rest, **options):
            if "-b" in args:
                branches.append(args[args.index("-b") + 1])
                self.git("branch", branches[-1], args[-1])
            return run(args, *rest, **options)

        with patch("oksoko.git_utils._run_git", branch_taken), \
                self.assertRaisesRegex(GitError, "Existing files at .*Failed to create Git worktree"):
            self.rehearse()
        self.assertEqual(self.git("branch", "--list", branches[0]), branches[0])

    def test_a_checkout_that_is_replaced_while_it_is_made_is_not_used(self):
        run = git_utils._run_git
        checkouts = self.engine.paths.worktrees_dir / self.council.project.project_id

        def replaced(args, *rest, **options):
            made = run(args, *rest, **options)
            if "-b" in args:
                target = checkouts / Path(args[-2]).name
                target.rename(self.root / "reserved-checkout")
                self.git("worktree", "add", "-q", "-b", "mine", str(target))
            return made

        with patch("oksoko.git_utils._run_git", replaced), \
                self.assertRaisesRegex(GitError, "Failed to create Git worktree. Existing files at"):
            self.rehearse()
        self.assertIn("branch refs/heads/mine", self.git("worktree", "list", "--porcelain"))

    def test_the_rehearsal_covers_a_project_below_the_repository_root(self):
        self.engine.init_project(self.repo / "docs", allowed_providers=["claude", "codex"])
        council = Council(self.engine, self.repo / "docs")
        self.commit("source.txt", b"another file\n")
        commit = self.git("rev-parse", "HEAD")
        sources = pinned_sources(self.repo / "docs", commit, ["source.txt"], ())
        council._rehearse_checkout(commit, sources)
        with self.assertRaisesRegex(GitError, "pinned bytes"):
            self.council._rehearse_checkout(commit, sources)

    def test_the_readonly_sandbox_stops_a_reader_that_needs_its_session_record(self):
        self.assertTrue(CodexAdapter.source_receipt_needs_home_writes)
        self.assertFalse(ClaudeAdapter.source_receipt_needs_home_writes)
        delegate = OksokoEngine.delegate_subtask

        def sandbox(on):
            update_global_config(self.engine.paths, lambda config: replace(config, os_readonly_sandbox=on))

        def later(engine, *args, **kwargs):
            sandbox(True)
            return delegate(engine, *args, **kwargs)

        sandbox(True)
        with patch.object(AdapterRegistry, "cli_version", side_effect=AssertionError("no CLI")):
            run = self.run_council()
        self.assertEqual(run["status"], "stopped")
        self.assertIn("os_readonly_sandbox", str(run["skipped"]))
        self.assertNotIn("claude", str(run["skipped"]))
        sandbox(False)
        with patch.object(OksokoEngine, "delegate_subtask", later), \
                patch("oksoko.core.ProcessRunner.verify_readonly_sandbox", return_value="/usr/bin/false"):
            run = self.run_council()
        self.assertIn("os_readonly_sandbox", json.dumps(self.members(run)["codex"]))
        self.assertFalse((self.home / ".codex/sessions").exists())

    def test_no_reader_starts_in_a_checkout_with_other_bytes(self):
        self.commit(".gitattributes", b"*.txt text eol=crlf\n")
        with patch.object(Council, "_rehearse_checkout"):
            run = self.run_council()
        self.assertEqual(run["status"], "stopped")
        self.assertEqual({m["status"] for m in self.members(run).values()} & {"reported", "held"}, set())
        self.assertIn("does not hold the pinned bytes", json.dumps(run))
        self.assertEqual(self.runs(), [])
        self.assertFalse((self.home / ".codex/sessions").exists())

        tasks = self.engine.store.list_tasks(project_id=self.council.project.project_id)
        reviewer, = [task for task in tasks if task.role == Role.WORKER]
        self.assertEqual((reviewer.status, reviewer.worktree_path), (TaskStatus.FAILED, None))
        kept = Path(run["skipped"][0]["kept_checkout"])
        self.assertTrue(kept.is_dir())
        self.assertIn(f"oksoko/{kept.name}", self.git("branch", "--list"))
        self.assertTrue(all(member["status"] != "held" for member in self.members(run).values()))
        link = self.root / "link"
        link.mkdir()
        (link / "a.txt").symlink_to(self.repo / "docs/source.txt")
        (link / "docs").symlink_to(self.repo / "docs")
        for path in ("a.txt", "docs/source.txt"):  # The right bytes from outside the checkout do not count.
            with self.subTest(path=path), self.assertRaisesRegex(GitError, "pinned bytes"):
                verify_checked_out_sources(link, {path: sha256(self.body.encode()).hexdigest()})
        # A file that has grown since the check is not read completely.
        grown = (link / "b.txt", b"x" * (MAX_SOURCE_BYTES + 5))
        grown[0].write_bytes(grown[1])
        with patch("oksoko.council_sources.sha256", wraps=sha256) as digest, self.assertRaisesRegex(GitError, "pinned bytes"):
            verify_checked_out_sources(link, {"b.txt": sha256(grown[1]).hexdigest()})
        self.assertEqual(len(digest.call_args.args[0]), MAX_SOURCE_BYTES + 1)

    def test_a_session_directory_replaced_at_launch_stops_the_reader(self):
        authorize = StateStore.authorize_attempt_launch
        elsewhere = self.home / "elsewhere"
        elsewhere.mkdir()
        sessions = self.home / ".codex/sessions"
        sessions.mkdir(parents=True)

        def last(store, attempt, launch, *args, **kwargs):
            def start():
                if self.runs():
                    sessions.rmdir()
                    sessions.symlink_to(elsewhere)
                return launch()

            return authorize(store, attempt, start, *args, **kwargs)

        with patch.object(StateStore, "authorize_attempt_launch", last):
            run = self.run_council()
        self.assertTrue(sessions.is_symlink())
        self.assertEqual(list(elsewhere.iterdir()), [])
        self.assertEqual(self.members(run)["codex"]["code"], "eligibility_denied")
        self.assertIn("session directory", json.dumps(run["skipped"]))

    def test_a_source_that_changes_before_the_launch_is_not_read(self):
        checkouts = self.engine.paths.worktrees_dir / self.council.project.project_id
        admit, record_pid = OksokoEngine._admit_launch, StateStore.update_attempt_pid
        authorize = StateStore.authorize_attempt_launch
        changed = set()

        def change():
            for path in checkouts.glob("tsk-*/docs/source.txt"):
                if path not in changed:
                    changed.add(path)
                    path.write_text("OTHER=content\n")

        def early(engine, *args, **kwargs):
            change()
            return admit(engine, *args, **kwargs)

        def late(store, *args, **kwargs):
            change()
            return record_pid(store, *args, **kwargs)

        def last(store, attempt, launch, *args, **kwargs):
            def start():
                change()
                return launch()

            return authorize(store, attempt, start, *args, **kwargs)

        for target, name, replacement in ((OksokoEngine, "_admit_launch", early),
                                          (StateStore, "update_attempt_pid", late),
                                          (StateStore, "authorize_attempt_launch", last)):
            for members in (("claude", "codex"), ("codex", "claude")):
                with self.subTest(moment=name, members=members), patch.object(target, name, replacement):
                    before = len(changed)
                    run = self.run_council(members=members)
                    self.assertEqual(len(changed), before + 1)  # The second one is not asked.
                    self.assertEqual([self.members(run)[name].get("code") for name in members],
                                     ["eligibility_denied", None])
                    self.assertIn("The reviewer received no request", json.dumps(run["skipped"]))
                with closing(self.engine.store._connect()) as db:
                    self.assertEqual({tuple(row) for row in db.execute("SELECT status, launch_authorized FROM attempts")},
                                     {("not_started", 0)})
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM attempt_attribution").fetchone()[0], 0)
        self.assertEqual(self.runs(), [])
        self.assertFalse((self.home / ".codex/sessions").exists())

    def test_a_launch_that_was_refused_while_the_ledger_was_busy_is_not_uncertain(self):
        checkouts = self.engine.paths.worktrees_dir / self.council.project.project_id
        authorize = StateStore.authorize_attempt_launch

        def refused(store, attempt, launch, *args, **kwargs):
            with closing(store._connect()) as other:
                def start():
                    for path in checkouts.glob("tsk-*/docs/source.txt"):
                        path.write_text("OTHER=content\n")
                    try:
                        return launch()
                    finally:
                        other.execute("BEGIN IMMEDIATE")
                try:
                    return authorize(store, attempt, start, *args, **kwargs)
                finally:
                    other.rollback()

        with patch.object(StateStore, "authorize_attempt_launch", refused):
            for members in (("claude", "codex"), ("codex", "claude")):
                self.run_council(members=members)
        with closing(self.engine.store._connect()) as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT status, launch_authorized FROM attempts")],
                             [("not_started", 0)] * 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM attempt_attribution").fetchone()[0], 0)
        self.assertEqual((self.runs(), self.engine.store._refused_launches), ([], set()))

    def test_an_interruption_of_the_last_check_leaves_no_uncertain_launch(self):
        authorize, verify, granted = StateStore.authorize_attempt_launch, NativeContext.verify_files, []

        def start(store, attempt, launch, *args, **kwargs):
            return authorize(store, attempt, lambda: (granted.append(attempt), launch()), *args, **kwargs)

        def interrupted(context):
            if granted:
                raise KeyboardInterrupt
            return verify(context)

        with patch.object(StateStore, "authorize_attempt_launch", start), \
                patch.object(NativeContext, "verify_files", interrupted), self.assertRaises(KeyboardInterrupt):
            self.engine.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="claude")
        with closing(self.engine.store._connect()) as db:
            (status, authorized), = db.execute("SELECT status, launch_authorized FROM attempts")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM attempt_attribution").fetchone()[0], 0)
        self.assertNotIn(status, ("running", "launch_uncertain"))
        self.assertEqual((len(granted), authorized, self.runs()), (1, 0, []))

    def test_a_call_that_was_interrupted_during_the_last_check_is_only_repeated(self):
        authorize, verify = StateStore.authorize_attempt_launch, NativeContext.verify_files
        councils = self.engine.paths.state_dir / "councils"
        for call, launched in ((1, 0), (2, 1), (3, 1)):  # Two reviewers, then the chair. The log names Claude only.
            granted, before = [], {*councils.rglob("summary.json")}

            def start(store, attempt, launch, *args, **kwargs):
                return authorize(store, attempt, lambda: (granted.append(attempt), launch()), *args, **kwargs)

            def interrupted(context):
                if len(granted) == call:
                    granted.append(None)
                    raise KeyboardInterrupt
                return verify(context)

            runs = len(self.runs())
            with self.subTest(call=call), patch.object(StateStore, "authorize_attempt_launch", start), \
                    patch.object(NativeContext, "verify_files", interrupted):
                with self.assertRaises(KeyboardInterrupt):
                    self.run_council()
                self.assertEqual((len(granted), len(self.runs()) - runs), (call + 1, launched))
                saved, = {*councils.rglob("summary.json")} - before
                if call < 3:
                    self.assertEqual(self.council.retry(saved.parent.name)["retry_status"], "completed")
                done = self.council.retry(saved.parent.name, resume_chair=True)
                self.assertEqual((done["chair_continuation"], done["synthesis_status"]), ("completed", "valid"))
                self.assertEqual(len(self.runs()) - runs, 2)

    def test_a_chair_that_was_canceled_during_the_last_check_can_be_resumed(self):
        verify, stop = NativeContext.verify_files, threading.Event()

        def attempts():
            with closing(self.engine.store._connect()) as db:
                return [tuple(row) for row in db.execute("SELECT status, launch_authorized FROM attempts")]

        def canceled(context):
            if len(attempts()) == 3:  # Two reviewers and the chair.
                stop.set()
            return verify(context)

        (self.home / "mode").write_text("")
        with patch.object(NativeContext, "verify_files", canceled):
            run = self.council.run("Source files: docs/source.txt\nReview the fixture.", members=["claude", "codex"],
                                   chair="claude", timeout=60, cancel_event=stop)
        self.assertEqual((run["status"], attempts()[-1]), ("stopped", ("canceled", 0)))
        done = self.council.retry(run["id"], resume_chair=True)
        self.assertEqual((done["chair_continuation"], done["synthesis_status"]), ("completed", "valid"))
        self.assertEqual(len(self.runs()), 2)

    def test_an_interruption_while_the_gate_opens_stays_uncertain(self):
        write = os.write

        def opened(fd, data):
            if data == b"1":
                write(fd, data)
                raise KeyboardInterrupt
            return write(fd, data)

        with patch("oksoko.runner.os.write", opened), self.assertRaises(KeyboardInterrupt):
            self.engine.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="claude")
        with closing(self.engine.store._connect()) as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT status, launch_authorized FROM attempts")],
                             [("launch_uncertain", 1)])

    def test_a_refused_launch_that_only_the_end_of_the_session_closes_is_not_uncertain(self):
        checkouts, finish = self.engine.paths.worktrees_dir / self.council.project.project_id, StateStore.record_attempt_finish
        authorize = StateStore.authorize_attempt_launch

        def refused(store, attempt, launch, *args, **kwargs):
            def start():
                for path in checkouts.glob("tsk-*/docs/source.txt"):
                    path.write_text("OTHER=content\n")
                return launch()
            return authorize(store, attempt, start, *args, **kwargs)

        def busy(store, attempt, **options):
            if attempt in store._refused_launches:
                raise sqlite3.OperationalError("database is locked")
            return finish(store, attempt, **options)

        with patch.object(StateStore, "authorize_attempt_launch", refused), \
                patch.object(StateStore, "record_attempt_finish", busy):
            try:
                self.run_council()
            except sqlite3.OperationalError:
                pass
        with closing(self.engine.store._connect()) as db:
            attempts = [tuple(row) for row in db.execute("SELECT status, launch_authorized FROM attempts")]
            self.assertTrue(attempts)
            self.assertEqual(set(attempts), {("failed", 0)})
            self.assertEqual(db.execute("SELECT COUNT(*) FROM attempt_attribution").fetchone()[0], 0)
        self.assertEqual(self.runs(), [])

    def test_a_deadline_that_ends_before_the_gate_opens_leaves_no_launch(self):
        authorize = StateStore.authorize_attempt_launch

        def late(store, attempt, launch, *args, **kwargs):
            def start():
                with patch("oksoko.runner.time.monotonic", return_value=float("inf")):
                    return launch()
            return authorize(store, attempt, start, *args, **kwargs)

        with patch.object(StateStore, "authorize_attempt_launch", late):
            self.run_council()
        with closing(self.engine.store._connect()) as db:
            attempts = {tuple(row) for row in db.execute("SELECT status, launch_authorized FROM attempts")}
        self.assertEqual((attempts, self.runs()), ({("not_started", 0)}, []))

    def test_the_sources_are_compared_after_the_settings_and_the_package(self):
        order = []

        def recorded(target, name):
            real = getattr(target, name)
            return patch.object(target, name, lambda *args: (order.append(name), real(*args))[1])

        with recorded(NativeContext, "verify"), recorded(core, "verify_checked_out_sources"), \
                recorded(NativeContext, "verify_files"):
            self.assertEqual(self.run_council(rounds=1)["status"], "completed")
        # The complete check comes before the sources. After them, a look at the metadata of the CLI is all.
        complete = ["verify", "verify_files", "verify_files"]
        launches = [i for i in range(len(order)) if order[i:i + 2] == ["verify_checked_out_sources", "verify_files"]]
        self.assertGreaterEqual(len(launches), 2)
        for i in launches:
            self.assertEqual(order[i - 6:i], [*complete, *complete])

    def test_a_cli_replaced_during_the_last_checks_does_not_start(self):
        authorize, record = StateStore.authorize_attempt_launch, OksokoEngine._record_billing_evidence
        verify, binary = core.verify_checked_out_sources, self.home / "bin/claude"
        last = []

        def replacing(real, applies):
            def check(*args):
                if last and applies(args):
                    shutil.copy2(binary, binary.with_name("new"))
                    binary.with_name("new").replace(binary)
                return real(*args)
            return check

        def granted(store, attempt, launch, *args, **kwargs):
            def start():
                last.append(attempt)
                try:
                    return launch()
                finally:
                    last.clear()
            return authorize(store, attempt, start, *args, **kwargs)

        for target, name, check in ((OksokoEngine, "_record_billing_evidence", replacing(record, lambda args: args[1] == "claude")),
                                    (core, "verify_checked_out_sources", replacing(verify, lambda args: True))):
            with self.subTest(check=name), patch.object(target, name, check), \
                    patch.object(StateStore, "authorize_attempt_launch", granted):
                run = self.run_council()
                self.assertIn("reason=provider_context_changed", self.members(run)["claude"]["diagnostic"])
                self.assertEqual(self.runs(), [])

    def test_the_chair_receives_no_reports_of_a_changed_reviewer(self):
        registration, review_round, save = Council._registration, Council._review_round, Council._save_summary
        delegate = OksokoEngine.delegate_subtask
        changed, plans = [], []

        def after_the_round(council, *args, **options):
            reports = review_round(council, *args, **options)
            changed.append("codex")
            return reports

        def saved(council, directory, summary):
            if "synthesis_plan" in summary:
                plans.append(len(summary["synthesis_calls"]))
            save(council, directory, summary)

        def before_the_chair(engine, **options):
            if "_council_sources" not in options:
                changed.append("codex")
            return delegate(engine, **options)

        for target, name, replacement, chair in ((Council, "_review_round", after_the_round, "claude"),
                                                 (Council, "_review_round", after_the_round, None),
                                                 (OksokoEngine, "delegate_subtask", before_the_chair, "claude")):
            with self.subTest(moment=name, chair=chair):
                changed.clear()
                before = len(self.runs())
                with patch.object(target, name, replacement), patch.object(Council, "_save_summary", saved), patch.object(
                    Council, "_registration", lambda council, name: "0" * 64 if name in changed else registration(council, name),
                ):
                    run = self.run_council(chair=chair)
                self.assertEqual((run["status"], run["stop_code"], run["synthesis_status"]),
                                 ("stopped", "eligibility_denied", "pending" if target is Council else "incomplete"))
                self.assertIn("The chair cannot use the reports, because the profiles", run["reason"])
                self.assertEqual(len(self.runs()), before + 1)  # Only the review of Claude.
                self.assertFalse(council_outcome(run)["complete"])
                # A saved plan without a request would name no chair, so nothing could resume it.
                self.assertNotIn(0, plans)
                # The reports count again with the profile that wrote them, unless a request was already prepared.
                done = self.council.retry(run["id"], resume_chair=True)
                self.assertEqual(done["synthesis_status"], "valid" if target is Council else "incomplete")

    def test_a_council_that_ends_right_after_the_choice_of_its_chair_can_be_resumed(self):
        save, state = Council._save_summary, []

        class Killed(BaseException):
            pass

        def saved(council, directory, summary):
            save(council, directory, summary)
            if len(summary.get("synthesis_calls", ())) == 1 and not state:
                state.append((directory / "summary.json", (directory / "summary.json").read_bytes()))
                raise Killed

        with patch.object(Council, "_save_summary", saved), self.assertRaises(Killed):
            self.run_council(chair=None)
        (path, content), = state
        path.write_bytes(content)  # A killed process saves nothing after that.
        saved_chair = json.loads(content)
        self.assertEqual(saved_chair["roles"]["chair"]["provider"], saved_chair["synthesis_calls"][0]["provider"])
        done = self.council.retry(saved_chair["id"], resume_chair=True)
        self.assertEqual((done["chair_continuation"], done["synthesis_status"]), ("completed", "valid"))

    def test_a_linked_session_directory_stops_the_review_before_the_first_cli(self):
        (self.home / "elsewhere").mkdir()
        (self.home / ".codex").mkdir()
        (self.home / ".codex/sessions").symlink_to(self.home / "elsewhere")
        with patch.object(AdapterRegistry, "cli_version", side_effect=AssertionError("no CLI")):
            run = self.run_council()
        self.assertEqual(run["stop_code"], "source_receipt_unsupported")
        self.assertIn("The session directory of this Codex profile is a link", json.dumps(run["skipped"]))
        self.assertEqual(self.runs(), [])

    def test_a_retry_checks_what_the_remaining_reviewer_can_read(self):
        run = self.run_council("fail")
        self.assertEqual({m["provider"]: m["status"] for m in run["round_members"]["1"]},
                         {"claude": "failed", "codex": "reported"})
        (self.home / "mode").write_text("")
        self.git("config", "core.autocrlf", "true")
        held = self.council.retry(run["id"])
        self.assertEqual((held["stop_code"], held["skipped"][-1]["code"]), ("source_review_incomplete",) * 2)
        self.assertIn("pinned bytes", held["skipped"][-1]["reason"])
        self.assertEqual(len(self.runs()), 1)
        self.git("config", "--unset", "core.autocrlf")
        # The limit of a reviewer that has already reported does not hold the other one.
        with patch.object(CodexAdapter, "source_receipt_max_bytes", 10):
            done = self.council.retry(run["id"])
        self.assertEqual([m["source_review"]["status"] for m in done["round_members"]["1"]], ["verified"] * 2)
        # The council no longer reports the reason for which it stopped before.
        self.assertEqual((done["retry_status"], done["chair_continuation"]), ("completed", "authorization_required"))
        self.assertNotIn("stop_code", done)
        self.assertIn("--resume-chair", done["reason"])
        done = self.council.retry(run["id"], resume_chair=True)
        self.assertEqual((done["synthesis_status"], "reason" in done), ("valid", False))
        self.assertTrue(council_outcome(done)["complete"])

    def test_a_repository_without_isolated_worktrees_stops_before_any_cli(self):
        run = self.run_council("fail")
        self.git("config", "remote.origin.promisor", "true")
        started = len(self.runs())
        with patch.object(AdapterRegistry, "cli_version", side_effect=AssertionError("no CLI")), \
                patch("oksoko.adapters.registry.AdapterRegistry.safe_discover", side_effect=AssertionError("no CLI")):
            first = self.run_council()
            again = self.council.retry(run["id"])
        self.assertEqual(first["status"], "stopped")
        self.assertIn("Partial or promisor Git clones", first["reason"])
        self.assertIn("Partial or promisor Git clones", again["skipped"][-1]["reason"])
        self.assertEqual((again["stop_code"], len(self.runs())), ("source_review_incomplete", started))

    def test_a_retry_decides_everything_local_before_the_first_cli(self):
        run = self.run_council("claimed cut", rounds=2)
        self.assertEqual({m["status"] for m in self.members(run).values()}, {"held"})
        update_global_config(self.engine.paths, lambda config: replace(config, os_readonly_sandbox=True))
        with patch.object(AdapterRegistry, "cli_version", side_effect=AssertionError("no CLI")), \
                self.assertRaisesRegex(ValueError, "codex must also read the sources.*os_readonly_sandbox"):
            self.council.retry(run["id"], retry_held="claude")

    def test_a_disabled_reader_stops_the_review_before_the_first_cli(self):
        held, failed = self.run_council("claimed cut"), self.run_council("fail")
        self.engine.registry.disable("codex")
        started = len(self.runs())
        with patch.object(AdapterRegistry, "cli_version", side_effect=AssertionError("no CLI")), \
                patch("oksoko.adapters.registry.AdapterRegistry.safe_discover", side_effect=AssertionError("no CLI")):
            run = self.run_council()
            with self.assertRaisesRegex(ValueError, "Unavailable: codex"):
                self.council.retry(held["id"], retry_held="claude")
            self.engine.registry.enable("codex")
            self.engine.registry.disable("claude")
            again = self.council.retry(failed["id"])
        self.assertEqual((run["status"], run["stop_code"]), ("stopped", "source_review_incomplete"))
        self.assertIn("Unavailable: codex", run["reason"])
        self.assertEqual((again["stop_code"], again["skipped"][-1]["code"]),
                         ("source_review_incomplete", "eligibility_denied"))
        self.assertEqual(len(self.runs()), started)

    def test_a_routing_policy_or_blocked_settings_stop_the_review_before_the_first_cli(self):
        held, failed = self.run_council("claimed cut"), self.run_council("fail")
        started = len(self.runs())
        settings = self.home / ".claude" / "settings.json"

        def policy(value):
            self.engine.update_project_config(self.repo, routing_policy=value)

        def block(on):
            settings.parent.mkdir(exist_ok=True)
            settings.write_text(json.dumps({"apiKeyHelper": "/bin/false"} if on else {}))

        for change, undo, code, names in (
            (lambda: policy("LOCAL_ONLY"), lambda: policy("AUTO"), "eligibility_denied", "claude, codex"),
            (lambda: policy("FREE_ONLY"), lambda: policy("AUTO"), "eligibility_denied", "claude, codex"),
            (lambda: block(True), lambda: block(False), "context_blocked", "claude"),
        ):
            with self.subTest(code=code, names=names):
                change()
                with patch.object(AdapterRegistry, "cli_version", side_effect=AssertionError("no CLI")), \
                        patch("oksoko.adapters.registry.AdapterRegistry.safe_discover", side_effect=AssertionError("no CLI")):
                    run = self.run_council()
                    with self.assertRaisesRegex(ValueError, "Unavailable: .*claude"):
                        self.council.retry(held["id"], retry_held="codex")
                    again = self.council.retry(failed["id"])
                undo()
                self.assertEqual((run["status"], run["stop_code"]), ("stopped", "source_review_incomplete"))
                self.assertTrue(run["reason"].endswith("Unavailable: " + names), run["reason"])
                self.assertEqual({row["code"] for row in run["skipped"]}, {code})
                self.assertEqual(again["skipped"][-1]["code"], code)
        self.assertEqual(len(self.runs()), started)

    def test_a_missing_reader_stops_the_review_before_the_other_cli(self):
        failed = self.run_council("fail")
        started = len(self.runs())
        for name in ("claude", "codex"):
            cli = self.home / "bin" / name
            with self.subTest(missing=name), \
                    patch.object(AdapterRegistry, "cli_version", side_effect=AssertionError("no CLI")), \
                    patch("oksoko.adapters.registry.AdapterRegistry.safe_discover", side_effect=AssertionError("no CLI")):
                shutil.move(cli, self.home / name)
                run = self.run_council()
                if name == "claude":
                    again = self.council.retry(failed["id"])
                    self.assertEqual(again["skipped"][-1]["code"], "eligibility_denied")
                shutil.move(self.home / name, cli)
                self.assertEqual((run["status"], run["stop_code"]), ("stopped", "source_review_incomplete"))
                self.assertTrue(run["reason"].endswith("Unavailable: " + name), run["reason"])
                self.assertEqual([(row["code"], row["reason"]) for row in run["skipped"]],
                                 [("eligibility_denied", translate("en", "agent.reason.provider_unavailable"))])
        self.assertEqual(len(self.runs()), started)

    def test_a_held_reviewer_waits_until_the_other_reader_is_admitted(self):
        run = self.run_council("claimed cut")
        started, eligible = len(self.runs()), Council._eligible

        def signed_out(council, names, **options):
            roster, denied = eligible(council, names, **options)
            return [name for name in roster if name != "codex"], {**denied, "codex": ("auth_required", "Sign in first.")}

        with patch.object(Council, "_eligible", signed_out), self.assertRaisesRegex(ValueError, "codex. Sign in first"):
            self.council.retry(run["id"], retry_held="claude")
        self.assertEqual(len(self.runs()), started)
        self.assertEqual(self.members(self.council.read(run["id"]))["claude"]["status"], "held")

    def members(self, summary):
        return {member["provider"]: member for member in summary["round_members"]["1"]}

    def test_a_held_reviewer_can_read_again_and_its_first_report_stays(self):
        for chair in ("claude", None):
            with self.subTest(chair=chair):
                run = self.run_council("claimed", chair=chair)
                held = self.members(run)["claude"]
                self.assertEqual((held["status"], held["code"]), ("held", "source_review_unverified"))
                started = len(self.runs())
                (self.home / "mode").write_text("")
                self.council.retry(run["id"])  # Without the operator's choice, nothing is repeated.
                for refused in ({"retry_held": "codex"}, {"retry_held": "claude", "retry_part": "all"}):
                    with self.assertRaises(ValueError):
                        self.council.retry(run["id"], **refused)
                self.assertEqual(len(self.runs()), started)
                done = self.council.retry(run["id"], retry_held="r1-1")
                self.assertEqual(len(self.runs()), started + 1)
                self.assertEqual({m["source_review"]["status"] for m in self.members(done).values()}, {"verified"})
                (first,) = done["replaced_reports"]
                self.assertEqual((first["file"], first["task_id"], first["attempt"]), ("review-1.md", held["task_id"], 1))
                self.assertEqual(first["source_review"]["status"], "unverified")
                self.assertIn("Claude finding", self.council._read_report(Path(done["directory"]), first))
                self.assertEqual([entry["file"] for entry in done["round_reports"]["1"]], ["review-2.md", "review-3.md"])
                self.assertEqual({row["task_id"] for row in done["reviewers"]},
                                 {m["task_id"] for m in self.members(done).values()})
                with self.assertRaisesRegex(ValueError, "Round 1 reviewer"):
                    self.council.retry(run["id"], retry_held="claude")
                done = self.council.retry(run["id"], resume_chair=True)
                self.assertTrue(council_outcome(self.council.read(run["id"]))["coverage_complete"], done)

    def test_two_held_reviewers_can_be_repeated_one_after_the_other(self):
        run = self.run_council("claimed cut", rounds=2)
        self.assertEqual({m["status"] for m in self.members(run).values()}, {"held"})
        (self.home / "mode").write_text("fail")
        failed = self.council.retry(run["id"], retry_held="claude")
        self.assertEqual({name: m["status"] for name, m in self.members(failed).items()}, {"claude": "failed", "codex": "held"})
        (self.home / "mode").write_text("")
        self.council.retry(run["id"], retry_held="codex")
        done = self.council.retry(run["id"])  # A failed repetition is an ordinary retry.
        self.assertEqual({m["source_review"]["status"] for m in self.members(done).values()}, {"verified"})
        self.assertEqual(len(done["replaced_reports"]), 2)
        self.assertEqual(len(done["round_1_snapshot"]), 2)

    def test_a_report_file_belongs_to_the_review_whose_digest_is_pending(self):
        for named in (True, False):  # Summaries of v0.8.6 saved the digest without its file.
            with self.subTest(named=named):
                run = self.run_council("claimed")
                directory = Path(run["directory"])
                saved = json.loads((directory / "summary.json").read_text())
                # The process was killed after codex wrote its file and before the summary named it.
                entry = saved["round_reports"]["1"].pop()
                self.assertEqual((entry["provider"], entry["file"]), ("codex", "review-2.md"))
                saved["reviewers"] = [row for row in saved["reviewers"] if row["provider"] != "codex"]
                codex = self.members(saved)["codex"]
                codex.update(status="running", pending_report_sha256=entry["sha256"])
                if named:
                    codex["pending_report_file"] = entry["file"]
                (directory / "summary.json").write_text(json.dumps(saved))
                (self.home / "mode").write_text("")
                done = self.council.retry(run["id"], retry_held="claude")
                self.assertEqual([row["file"] for row in done["replaced_reports"]], ["review-1.md"])
                self.assertEqual([row["file"] for row in done["round_reports"]["1"]], ["review-3.md"])
                self.assertEqual(self.members(done)["codex"]["pending_report_file"], "review-2.md")
                done = self.council.retry(run["id"])
                self.assertEqual({row["provider"]: row["file"] for row in done["round_reports"]["1"]},
                                 {"claude": "review-3.md", "codex": "review-2.md"})
                self.assertNotIn("pending_report_file", self.members(done)["codex"])
                for row in (*done["round_reports"]["1"], *done["replaced_reports"]):
                    self.council._read_report(directory, row)

    def test_a_long_report_whose_digest_was_saved_survives_a_kill(self):
        save, taken = Council._save_summary, {}

        def kill_point(council, directory, summary):
            save(council, directory, summary)
            if self.members(summary)["codex"].get("pending_report_sha256") and not taken:
                # What a process that is killed right after this save leaves.
                taken.update(summary=(directory / "summary.json").read_text(), names=set(os.listdir(directory)))

        with patch.object(Council, "_save_summary", kill_point):
            run = self.run_council("claimed long")
        directory = Path(run["directory"])
        (directory / "summary.json").write_text(taken["summary"])
        for name in set(os.listdir(directory)) - taken["names"]:
            (directory / name).unlink()
        held = self.members(json.loads(taken["summary"]))["codex"]
        done = self.council.retry(run["id"])
        codex = self.members(done)["codex"]
        self.assertEqual((codex["status"], codex["task_id"]), ("reported", held["task_id"]))
        entry, = [row for row in done["round_reports"]["1"] if row["provider"] == "codex"]
        self.assertEqual(entry["sha256"], held["pending_report_sha256"])
        self.assertGreater(len(self.council._read_report(directory, entry)), 4096)

    def test_a_council_that_was_killed_before_its_end_was_saved_only_needs_a_retry(self):
        run = self.run_council()
        started, path = self.runs(), Path(run["directory"]) / "summary.json"
        for synthesis, status in (("valid", "completed"), ("incomplete", "stopped")):
            with self.subTest(synthesis=synthesis):
                path.write_text(json.dumps(dict(run, status="running", synthesis_status=synthesis)))
                done = self.council.retry(run["id"])
                self.assertEqual((done["status"], done["retry_status"]), (status, "noop"))
                self.assertEqual(council_outcome(self.council.read(run["id"]))["complete"], status == "completed")
        self.assertEqual(self.runs(), started)

    def test_a_new_report_number_is_above_every_finished_and_pending_one(self):
        summary = {"round_reports": {"1": [{"file": "review-1.md"}], "2": [{"file": "round-2-review-1.md"}]},
                   "replaced_reports": [{"file": "review-4.md"}],
                   "round_members": {"1": [{"pending_report_file": "review-2.md"}, {}],
                                     "2": [{"pending_report_file": "round-2-review-2.md"}]}}
        self.assertEqual(Council._next_report_file(summary, 1), "review-5.md")
        self.assertEqual(Council._next_report_file(summary, 2), "round-2-review-3.md")
        legacy = {**summary, "round_members": {"1": [{"pending_report_sha256": "0" * 64}], "2": [
            {"pending_report_sha256": "1" * 64}, {"pending_report_sha256": "2" * 64, "pending_report_file": "x"}]}}
        Council._name_legacy_pending_reports(legacy)
        self.assertEqual([member["pending_report_file"] for members in legacy["round_members"].values()
                          for member in members], ["review-3.md", "round-2-review-2.md", "x"])

    def test_a_saved_council_keeps_the_instructions_that_it_started_with(self):
        run = self.run_council("fail")
        path = Path(run["directory"]) / "summary.json"
        saved, started = json.loads(path.read_text()), len(self.runs())
        self.assertEqual(saved["source_prompt_version"], SOURCE_PROMPT_VERSION)
        for version, bound, reason in ((99, True, "does not know"), (99, False, "settings have changed"),
                                       (None, False, "settings have changed")):
            changed = {**saved, "source_prompt_version": version}
            if version is None:
                del changed["source_prompt_version"]
            if bound:
                changed["review_binding"] = Council._review_binding(changed)
            path.write_text(json.dumps(changed))
            with self.subTest(version=version, bound=bound), \
                    patch("oksoko.adapters.registry.AdapterRegistry.safe_discover", side_effect=AssertionError("no CLI")), \
                    self.assertRaisesRegex(ValueError, reason):
                self.council.retry(run["id"])
        path.write_text(json.dumps(saved))
        (self.home / "mode").write_text("")
        self.assertEqual({m["status"] for m in self.members(self.council.retry(run["id"])).values()}, {"reported"})
        self.assertEqual(len(self.runs()), started + 1)
        # A council of an earlier release has no version. It keeps the first instructions and its binding.
        self.assertIn("Use a separate tool call cat -- PATH", source_contract(None))

    def test_older_evidence_does_not_count_as_verified(self):
        run = self.run_council("claimed")
        path = Path(run["directory"]) / "summary.json"
        saved = json.loads(path.read_text())
        for row in (*saved["round_members"]["1"], *saved["round_reports"]["1"]):
            row["source_review"].pop("evidence_version", None)
        path.write_text(json.dumps(saved))
        (self.home / "mode").write_text("")
        done = self.council.retry(run["id"], retry_held="claude")
        self.assertEqual(self.council._reported_reviewers(done, "1"), ["claude"])
        done = self.council.retry(run["id"], retry_held="codex")
        self.assertEqual(self.council._reported_reviewers(done, "1"), ["claude", "codex"])

    def test_round_two_is_not_repeated_for_readings_that_the_chair_cannot_use(self):
        run = self.run_council(rounds=2)  # The fixtures return no Round 2 evaluation.
        self.assertEqual({m["code"] for m in run["round_members"]["2"]}, {"round_2_evaluation_missing"})
        path = Path(run["directory"]) / "summary.json"
        saved = json.loads(path.read_text())
        for row in (saved["round_members"]["1"][1], saved["round_reports"]["1"][1]):
            row["source_review"].pop("evidence_version")
        path.write_text(json.dumps(saved))
        count = len(self.runs())
        with self.assertRaisesRegex(ValueError, "Round 1 reviewers are unverified: codex. Start a new council"):
            self.council.retry(run["id"], retry_held="claude")
        self.assertEqual(len(self.runs()), count)
        self.assertEqual(self.council.read(run["id"])["round_members"]["2"], run["round_members"]["2"])

    def test_the_first_unsupported_reader_ends_the_version_checks(self):
        held = self.run_council("claimed cut", rounds=2)
        asked = []

        def refuse(council, name, summary=None, *, probe=True):
            asked.append(name) if probe else None
            return "Too old." if probe else None

        with patch.object(Council, "_source_receipt_refusal", refuse):
            run = self.run_council()
            self.assertEqual((run["stop_code"], len(run["skipped"]), len(asked)), ("source_receipt_unsupported", 1, 1))
            asked.clear()
            with self.assertRaisesRegex(ValueError, "Too old."):
                self.council.retry(held["id"], retry_held="codex")
        self.assertEqual(len(asked), 1)

    def test_sources_are_checked_before_a_catalog_or_quota_request(self):
        with patch.object(Council, "_plan_selection") as select, patch.object(Council, "_eligible") as admit:
            run = self.run_council(path="docs/missing.txt")
        self.assertIn("required source", run["reason"])
        self.assertIn("docs/missing.txt", run["reason"])
        self.assertIn("pinned commit", run["reason"])
        for option in run["source_preflight"]["options"]:
            self.assertIn(option, run["reason"])
        select.assert_not_called()
        admit.assert_not_called()

    def test_an_unreadable_source_starts_no_cli_at_all(self):
        with patch("oksoko.adapters.base.run_probe_cmd", side_effect=AssertionError("no CLI")) as shared:
            for module in ("claude", "codex"):
                self.enterContext(patch(f"oksoko.adapters.{module}.run_probe_cmd", shared))
            run = self.run_council(path="docs/missing.txt")
        self.assertIn("required source", run["reason"])
        shared.assert_not_called()

    def test_the_version_check_does_not_look_at_the_account(self):
        probes = []

        def probe(argv, *args, **kwargs):
            probes.append(argv[1:])
            return 0, "2.1.339 (Claude Code)" if "claude" in argv[0] else "codex-cli 0.180.0", ""

        with patch("oksoko.adapters.base.run_probe_cmd", side_effect=probe):
            for name in ("claude", "codex"):
                self.assertIsNone(self.council._source_receipt_refusal(name))
        self.assertEqual(probes, [["--version"]] * 2)

    def test_a_replacement_ref_cannot_stand_in_for_a_pinned_source(self):
        commit = self.git("rev-parse", "HEAD")
        changed = self.commit("docs/source.txt", b"changed\n")
        self.git("checkout", "-q", commit)
        self.git("replace", commit, changed)
        self.git("reset", "-q", "--hard")
        with self.assertRaisesRegex(GitError, "pinned bytes"):
            self.rehearse(commit=commit)
        self.git("replace", "-d", commit)
        self.git("reset", "-q", "--hard")
        self.rehearse()
        # The same bytes as a link are not a file that a reviewer can read.
        commit = self.commit("docs/link.txt", b"source.txt")
        self.git("update-index", "--cacheinfo", f"120000,{self.git('rev-parse', 'HEAD:docs/link.txt')},docs/link.txt")
        self.git("commit", "-qm", "Fixture")
        linked = self.git("rev-parse", "HEAD")
        self.git("replace", commit, linked)
        self.git("reset", "-q", "--hard")
        with self.assertRaisesRegex(GitError, "pinned bytes"):
            self.rehearse("docs/link.txt", commit)
        self.git("replace", "-d", commit)
        self.rehearse("docs/link.txt", commit)
        # A ref that leaves the source alone is no obstacle, for example one that joins two histories.
        self.git("replace", "--graft", linked)
        self.rehearse()

    def test_a_held_reviewer_is_not_repeated_for_a_council_that_cannot_finish(self):
        run = self.run_council("claimed")
        self.assertEqual({name: m["status"] for name, m in self.members(run).items()},
                         {"claude": "held", "codex": "reported"})
        runs = len(self.runs())
        original = Council._registration

        def registration(council, name):
            return "0" * 64 if name == "codex" else original(council, name)

        (self.home / "mode").write_text("")
        with (patch.object(Council, "_registration", registration),
              self.assertRaisesRegex(ValueError, "cannot complete.*codex")):
            self.council.retry(run["id"], retry_held="claude")
        report = Path(run["directory"]) / next(
            entry["file"] for entry in run["round_reports"]["1"] if entry["provider"] == "codex")
        self.assertTrue(report.exists())
        with (patch.object(Council, "_verified_source_reviewer", return_value=False),
              self.assertRaisesRegex(ValueError, "cannot complete.*codex")):
            self.council.retry(run["id"], retry_held="claude")
        self.assertEqual(len(self.runs()), runs)
        done = self.council.retry(run["id"], retry_held="claude")
        self.assertEqual({m["status"] for m in self.members(done).values()}, {"reported"})

    def test_every_reader_of_a_held_council_must_still_be_able_to_read(self):
        run = self.run_council("claimed cut", rounds=2)
        self.assertEqual({m["status"] for m in self.members(run).values()}, {"held"})
        runs = len(self.runs())
        (self.home / "mode").write_text("old")
        with self.assertRaisesRegex(ValueError, "cannot complete.*claude must also read.*2.1.332 or later"):
            self.council.retry(run["id"], retry_held="codex")
        self.assertEqual({m["attempts"] for m in self.members(self.council.read(run["id"])).values()}, {1})
        self.assertEqual(len(self.runs()), runs)

    def test_a_cli_replaced_after_the_check_does_not_start(self):
        admit, delegate = Council._eligible, OksokoEngine.delegate_subtask
        quota = self.engine.store.get_quota_snapshot("claude")

        ack = {"binding": "a" * 64, "confirmed_at": "2026-12-08T00:00:00Z"}

        def replace_cli():
            if (self.home / "mode").read_text() != "old":
                (self.home / "mode").write_text("old")
                set_billing_ack(self.engine.paths, "claude", ack)

        def before_admission(council, *args, _admit=admit, **kwargs):
            replace_cli()
            return _admit(council, *args, **kwargs)

        def after_admission(engine, *args, **kwargs):
            if kwargs["spec"].provider == "claude":
                replace_cli()
            return delegate(engine, *args, **kwargs)

        def account(argv, *args, _probe=claude_adapter.run_probe_cmd, **kwargs):
            self.assertNotEqual((self.home / "mode").read_text(), "old", "The account of a refused CLI was read")
            return _probe(argv, *args, **kwargs)

        for moment in (patch.object(Council, "_eligible", before_admission),
                       patch.object(OksokoEngine, "delegate_subtask", after_admission)):
            (self.home / "mode").write_text("")
            with (self.subTest(moment=moment.new.__name__), moment,
                  patch.object(claude_adapter, "run_probe_cmd", account)):
                run = self.run_council()
                self.assertEqual((self.home / "mode").read_text(), "old")
                self.assertFalse(self.members(run)["claude"]["started"])
                self.assertIn("2.1.332 or later; the installed version is older", str(run["skipped"]))
                # A replaced CLI says nothing about the account, so the owner's confirmation stays.
                self.assertEqual(load_global_config(self.engine.paths).billing_acks.get("claude"), ack)
        self.assertEqual(self.runs(), [])
        self.assertIsNone(quota)
        self.assertNotIn("Source-read receipts", str(self.engine.store.get_quota_snapshot("claude")))

    def test_a_cli_replaced_before_its_quota_probe_is_not_eligible(self):
        self.assertEqual(self.council._eligible(["claude"], explicit=True, receipts=True), (["claude"], {}))
        known = self.engine.store.get_quota_snapshot("claude")
        discover = OksokoEngine._discover_billing

        def then_replaced(engine, *args, **kwargs):
            found = discover(engine, *args, **kwargs)
            (self.home / "mode").write_text("old")
            return found

        with patch.object(OksokoEngine, "_discover_billing", then_replaced):
            roster, denied = self.council._eligible(["claude"], explicit=True, receipts=True)
        self.assertEqual(roster, [])
        self.assertIn("2.1.332 or later; the installed version is older", str(denied["claude"]))
        self.assertEqual(self.engine.store.get_quota_snapshot("claude"), known)

    def test_a_probe_that_stopped_at_the_version_is_no_quota_history(self):
        identify = OksokoEngine._install_identity

        def replaced(engine, provider):
            """The launch reads this right before it measures the quota."""
            identity = identify(engine, provider)
            if provider == "claude":
                (self.home / "mode").write_text("old")
            return identity

        with patch.object(OksokoEngine, "_install_identity", replaced):
            run = self.run_council()
        self.assertFalse(self.members(run)["claude"]["started"])
        with self.engine.store.read_transaction() as db:
            rows = [tuple(row) for row in db.execute(
                "SELECT before_json, after_json FROM quota_history WHERE profile_id = 'claude'")]
        self.assertEqual(rows, [(None, None)])

    def test_a_refused_version_keeps_the_billing_acknowledgement(self):
        known = BillingEvidence("subscription", "Seen before", "fixture")
        ack = {"binding": "a" * 64, "confirmed_at": "2026-12-08T00:00:00Z"}
        self.engine._billing_observations["claude"] = known
        set_billing_ack(self.engine.paths, "claude", ack)
        for mode, kept in (("old", True), ("", False)):
            (self.home / "mode").write_text(mode)
            with self.subTest(mode=mode):
                _, denied = self.council._eligible(["claude"], explicit=True, receipts=True)
                self.assertEqual("the installed version is older" in str(denied), kept)
                self.assertEqual(self.engine._billing_observations["claude"] is known, kept)
                # An accepted CLI is asked about its account, and this acknowledgement belongs to another one.
                self.assertEqual(load_global_config(self.engine.paths).billing_acks.get("claude"), ack if kept else None)

    def test_a_refused_version_ends_the_launch_before_the_account_check(self):
        (self.home / "mode").write_text("old")
        request = RunRequest("Prompt", working_dir=self.repo, source_receipts={"docs/source.txt": "1" * 64})
        with patch.object(claude_adapter, "run_probe_cmd", side_effect=AssertionError("no account check")):
            result = ClaudeAdapter().execute(request, None)
        self.assertEqual((result.ok, result.error_kind), (False, ErrorKind.PROCESS_ERROR))
        self.assertIn("the installed version is older", result.error_message)

    def test_a_configured_filter_never_runs_for_a_source_check(self):
        marker = self.root / "filter-ran"
        self.commit("docs/.gitattributes", b"*.txt filter=fixture\n")
        for key in ("smudge", "process"):
            self.git("config", f"filter.fixture.{key}", f"touch {marker}; cat")
        with self.assertRaisesRegex(GitError, "external Git filters"):
            self.run_council()
        self.assertFalse(marker.exists())

    def test_version_gate_reads_only_a_leading_release_number(self):
        for name, version, allowed in (
            ("claude", "2.1.332 (Claude Code)", True), ("claude", "2.2.0", True), ("claude", "10.0.0", True),
            ("claude", "2.1.331", False), ("claude", "2.1", False), ("claude", "v2.1.339", False),
            ("claude", "2.1.339.4", False), ("claude", None, False), ("codex", "codex-cli 0.172.0", True),
            ("codex", "codex-cli 0.171.9", False), ("codex", "codex-cli", False),
            ("codex", "0.172.0-alpha.3", False), ("codex", "codex-cli 0.173.0-alpha.1", True),
            ("codex", "0.172.0+build.5", True), ("codex", "0.180.0 patched", False),
        ):
            with self.subTest(version=version), patch.object(self.engine.registry, "cli_version", return_value=version):
                self.assertEqual(self.council._source_receipt_refusal(name) is None, allowed)


class CodexShownContentTests(unittest.TestCase):
    THREAD = "01a2ab19-f882-74d0-ab5f-46f727279104"
    TURN = "01a2ab19-fcf3-7511-be60-98563e998519"
    TEXT = 'first "line"\n\tsecond \u00fc\n'

    def setUp(self):
        self.codex_home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.codex_home / "sessions/2026/12/25" / f"rollout-2026-12-25T00-00-00-{self.THREAD}.jsonl"
        self.path.parent.mkdir(parents=True)
        self.start = self.event("task_started")
        self.said = self.message()
        self.end = self.said, self.event("task_complete")

    def event(self, kind, **fields):
        return {"type": "event_msg", "payload": {"type": kind, "turn_id": self.TURN, "thread_id": self.THREAD, **fields}}

    @staticmethod
    def message(text="Done.", **fields):
        return {"type": "response_item", "payload": {
            "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}], **fields}}

    def ran(self, path="docs/a.txt", text=None, *, command=None, event=None, **fields):
        item = {"type": "CommandExecution", "command": command or ["/bin/bash", "-lc", f"cat -- {path}"],
                "status": "completed", "exit_code": 0, "aggregated_output": self.TEXT if text is None else text, **fields}
        return self.event("item_completed", item=item, **(event or {}))

    @staticmethod
    def call(call="call-1", kind="custom_tool_call"):
        return {"type": "response_item", "payload": {"type": kind, "call_id": call, "input": "text(r.output)"}}

    def result(self, output=None, call="call-1", kind="custom_tool_call"):
        return {"type": "response_item", "payload": {
            "type": f"{kind}_output", "call_id": call, "output": self.TEXT if output is None else output}}

    def shown(self, *records, thread=THREAD, end=None):
        """Return the paths of the readings that count for a session record with these lines and its end."""
        records += self.end if end is None else end
        self.path.write_text("".join(
            (record if isinstance(record, str) else json.dumps(record, ensure_ascii=False)) + "\n" for record in records
        ), encoding="utf-8")
        names = {receipt(name, text): name for name, text in (
            ("docs/a.txt", self.TEXT), ("docs/same.txt", self.TEXT), ("docs/b.txt", "other\n"))}
        return sorted(names[read] for read in shown_reads(self.codex_home, thread, frozenset(names)))

    def one(self, output=None, **fields):
        return self.shown(self.start, self.call(), self.ran(**fields), self.result(output)) == ["docs/a.txt"]

    def test_an_answer_or_turn_end_from_another_thread_invalidates_the_turn(self):
        start = {"type": "thread.started", "thread_id": self.THREAD}
        message = {"type": "item.completed", "item": {"type": "agent_message", "text": "Done."}}
        end = {"type": "turn.completed", "usage": {}}
        for key in ("thread_id", "session_id"):
            for events in (
                [start, {**message, key: "other"}, end],
                [start, message, {**end, key: "other"}],
                [start, message, {"type": "turn.failed", key: "other", "error": "failed"}],
                [{**message, key: "other"}, start, end],
                [{**message, key: self.THREAD}, {**end, key: "other"}],
            ):
                with self.subTest(events=events):
                    result = CodexAdapter().parse_output(ProcessResult(0, "\n".join(map(json.dumps, events)),
                                                                      "", False, False, 0, 1))
                    self.assertFalse(result.ok)
                    self.assertEqual(result.raw_metadata.get("parse_error_detail"), "mixed_threads")
                    self.assertNotIn("final_message", result.raw_metadata)
                    self.assertNotIn("source_reads", result.raw_metadata)
                    self.assertEqual(result.output_text, "")

    def test_an_event_that_names_two_threads_mixes_them(self):
        read = {"type": "item.completed", "item": {"type": "command_execution", "command": "cat -- docs/a.txt",
                "status": "completed", "exit_code": 0, "aggregated_output": self.TEXT}}
        for named, mixed in ((self.THREAD, False), ("other", True), (None, False), (7, False)):
            for position in (0, 2):
                with self.subTest(session_id=named, position=position):
                    events = [{"type": "thread.started", "thread_id": self.THREAD}, read,
                              {"type": "item.completed", "item": {"type": "agent_message", "text": "Done."}},
                              {"type": "turn.completed", "thread_id": self.THREAD, "usage": {}}]
                    events[position] = {**events[position], "thread_id": self.THREAD, "session_id": named}
                    result = CodexAdapter().parse_output(ProcessResult(0, "\n".join(map(json.dumps, events)),
                                                                      "", False, False, 0, 1))
                    if mixed and position == 2:
                        self.assertFalse(result.ok)
                        self.assertEqual(result.raw_metadata.get("parse_error_detail"), "mixed_threads")
                        continue
                    self.assertTrue(result.ok)
                    # The thread ID still names the session of an ordinary stream.
                    self.assertEqual((result.provider_session_id, result.output_text), (self.THREAD, "Done."))
                    self.assertEqual("source_reads" in result.raw_metadata, not mixed)

    def test_a_benign_event_of_another_thread_counts_in_any_order(self):
        read = {"type": "item.completed", "item": {"type": "command_execution", "command": "cat -- docs/a.txt",
                "status": "completed", "exit_code": 0, "aggregated_output": self.TEXT}}
        turn = [{"type": "thread.started", "thread_id": self.THREAD}, read,
                {"type": "item.completed", "item": {"type": "agent_message", "text": "Done."}},
                {"type": "turn.completed", "thread_id": self.THREAD, "usage": {}}]
        for thread in (self.THREAD, "other"):
            for position in (0, 1, len(turn)):
                with self.subTest(thread=thread, position=position):
                    events = list(turn)
                    events.insert(position, {"type": "response.created", "thread_id": thread})
                    result = CodexAdapter().parse_output(ProcessResult(0, "\n".join(map(json.dumps, events)),
                                                                      "", False, False, 0, 1))
                    self.assertTrue(result.ok)
                    self.assertEqual(result.provider_session_id, self.THREAD)
                    self.assertEqual("source_reads" in result.raw_metadata, thread == self.THREAD)

    def test_complete_text_counts_in_each_result_form(self):
        for output in (self.TEXT, "Script completed\nWall time 0.1 seconds\nOutput:\n" + self.TEXT,
                       [{"type": "input_text", "text": self.TEXT}],
                       json.dumps(self.command_result(), ensure_ascii=False),
                       "Script completed\nOutput:\n" + json.dumps(self.command_result(wall_time_seconds=0), indent=1)):
            with self.subTest(output=output):
                self.assertTrue(self.one(output))
        self.assertEqual(self.shown(self.start, self.call(kind="function_call"), self.ran(),
                                    self.result(kind="function_call")), ["docs/a.txt"])

    def test_a_session_record_that_grows_or_changes_while_it_is_read_does_not_count(self):
        self.assertTrue(self.one())
        read = codex_sessions.json.loads

        def changing(change):
            def loads(line, **options):
                change()
                return read(line, **options)
            return patch.object(codex_sessions.json, "loads", loads)

        more = json.dumps(self.said) + "\n"

        def grow():
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(more)

        for change in (grow, lambda: os.utime(self.path, (1, 1)), lambda: os.truncate(self.path, 5)):
            self.assertTrue(self.one())
            with changing(change):
                self.assertEqual(shown_reads(self.codex_home, self.THREAD, {receipt("docs/a.txt", self.TEXT)}), frozenset())

    def command_result(self, **changes):
        """The object that a finished command returns to a script, as in real session records."""
        return {"chunk_id": "a1b2c3", "exit_code": 0, "original_token_count": 9, "output": self.TEXT,
                "wall_time_seconds": 0.05} | changes

    def test_only_the_complete_command_result_counts_as_an_object(self):
        complete = self.command_result()
        for value in ({"output": self.TEXT}, {"exit_code": 0, "output": self.TEXT}, {**complete, "note": "x"},
                      {**complete, "exit_code": 1}, {**complete, "exit_code": None}, {**complete, "chunk_id": 7},
                      {**complete, "exit_code": False}, {**complete, "original_token_count": True},
                      {**complete, "wall_time_seconds": True}, {**complete, "wall_time_seconds": "1"}, {**complete, "output": self.TEXT + "x"}, [complete],
                      {"result": complete}, {key: complete[key] for key in complete if key != "exit_code"}):
            with self.subTest(value=value):
                self.assertFalse(self.one(json.dumps(value, ensure_ascii=False)))

    def test_a_text_that_is_not_passed_on_whole_shows_nothing(self):
        cut = [{"type": "input_text", "text": self.TEXT[:9]}, {"type": "input_text", "text": self.TEXT[9:]}]
        quoted = json.dumps(self.TEXT, ensure_ascii=False)
        for output in (cut, 3, [None, {"text": 1}], {"text": self.TEXT}, [{"text": self.TEXT}],
                       [{"type": "input_image", "text": self.TEXT}], [{"type": ["input_text"], "text": self.TEXT}], "", "# " + self.TEXT, self.TEXT + "end",
                       f"[{quoted}]", f'{{"stderr": {quoted}}}', f'{{"output": {quoted}, "output": {quoted}}}',
                       f'{{"output": {{"output": {quoted}}}}}', f'the file says {quoted}'):
            with self.subTest(output=output):
                self.assertFalse(self.one(output))

    def test_only_a_completed_read_of_the_named_file_counts(self):
        self.assertTrue(self.one(command=["cat", "--", "docs/a.txt"]))
        for fields in ({"path": "docs/other.txt"}, {"path": "docs/a.txt.bak"}, {"text": self.TEXT + "x"}, {"exit_code": 1},
                       {"status": "failed"}, {"type": "FileChange"}, {"command": "cat -- docs/a.txt"},
                       {"command": ["bash", "-lc", "cat docs/a.txt"]}, {"command": ["bash", "-lc", "ls docs/a.txt"]},
                       {"command": ["bash", "-lc", "cat -- docs/a.txt | head"]}, {"command": ["cat", "--", 3]},
                       {"event": {"turn_id": "another"}}, {"event": {"thread_id": "another"}}):
            with self.subTest(fields=fields):
                self.assertFalse(self.one(**fields))

    def test_the_command_and_its_text_belong_to_the_same_call(self):
        start, call, ran, result = self.start, self.call, self.ran, self.result
        a = ["docs/a.txt"]
        self.assertEqual(self.shown(start, call(), ran(), result(), call("call-2"), result("ok", "call-2")), a)
        # A notice after the answer changes nothing. Before it, it is open which text the model was shown.
        self.assertEqual(self.shown(start, call(), ran(), result(), self.message("Read."), result("notice")), a)
        for kind in ("custom_tool_call", "function_call"):
            opened = start, call(kind=kind), ran(), result(kind=kind)
            for second in ("other", self.TEXT):
                with self.subTest(kind=kind, second=second):
                    self.assertEqual(self.shown(*opened, result(second, kind=kind)), [])
        # Another call can still show the file.
        self.assertEqual(self.shown(start, call(), ran(), result(), result("other"),
                                    call("call-2"), ran(), result(call="call-2")), a)
        for records in (
            (start, call(), result()),  # The text alone.
            (start, ran(), call(), result()),  # The command ran before the call,
            (start, call(), result(), ran()),  # or after its result.
            (start, call(), ran(), result("ok"), call("call-2"), result(call="call-2")),  # Another call shows it.
            (start, call(), call("call-2"), ran(), result(), result(call="call-2")),  # Two calls were open.
            (start, call(), ran(), result("ok"), result()),  # A later notice is not the result.
            (start, call(), ran(), result(call="call-2")),
        ):
            with self.subTest(records=records):
                self.assertEqual(self.shown(*records), [])

    def test_files_with_the_same_text_need_one_text_each(self):
        block = {"type": "input_text", "text": self.TEXT}
        reads = self.start, self.call(), self.ran(), self.ran("docs/same.txt"), self.ran("docs/b.txt", "other\n")
        self.assertEqual(self.shown(*reads, self.result([block, {"type": "input_text", "text": "other\n"}])), ["docs/b.txt"])
        self.assertEqual(self.shown(*reads, self.result([block, block])), ["docs/a.txt", "docs/same.txt"])

    def test_a_source_that_looks_like_an_envelope_counts_as_it_is(self):
        for text in ("Chunk ID: 7\nWall time: 1\nOutput:\nrest\n", '{"output": "rest\\n"}', '{"output": 3}'):
            with self.subTest(text=text), patch.object(self, "TEXT", text):
                self.assertTrue(self.one())
                self.assertTrue(self.one("Script completed\nOutput:\n" + text))
        # One passed-on text proves one reading, the most literal one.
        inner = "other\n"
        with patch.object(self, "TEXT", "Script completed\nOutput:\n" + inner):
            self.assertEqual(self.shown(self.start, self.call(), self.ran(), self.ran("docs/b.txt", inner), self.result()),
                             ["docs/a.txt"])

    def test_an_ambiguous_record_shows_nothing_at_all(self):
        good = self.start, self.call(), self.ran(), self.result()
        self.assertEqual(self.shown(*good), ["docs/a.txt"])
        self.assertEqual(self.shown(*good, {"type": "world_state", "payload": None}, {"type": "turn_context"}), ["docs/a.txt"])
        repeated = json.dumps(self.result())[:-1] + ', "type": "response_item"}'
        for records in ((*good, self.call()), (*good, self.start), good[1:], (*good, "not json"), (*good, "[]"),
                        (*good, repeated), (*good, "[" * 100_000), (*good, self.call(call=3)),
                        (*good, {"type": "response_item", "payload": None}), (*good, {"type": ["event_msg"]}),
                        (*good, {"type": "response_item", "payload": {"type": []}}),
                        (*good, {"type": "event_msg", "payload": {"type": {}}}), (*good, self.result(call=["call-1"])),
                        ({"type": "event_msg", "payload": {"type": "task_started"}}, *good[1:])):
            with self.subTest(extra=str(records[-1])[:40]):
                self.assertEqual(self.shown(*records), [])
        with patch("oksoko.adapters.codex_sessions._MAX_CALLS", 1):
            self.assertEqual(self.shown(*good), ["docs/a.txt"])
            self.assertEqual(self.shown(*good, self.call("call-2")), [])
        for thread in (None, "", "synthetic", "*", "../" + self.THREAD, self.THREAD[:-1] + "5"):
            with self.subTest(thread=thread):
                self.assertEqual(self.shown(*good, thread=thread), [])

    def test_the_model_must_answer_after_the_result_and_end_the_turn(self):
        reading = self.start, self.call(), self.ran(), self.result()
        done = self.event("task_complete")
        self.assertEqual(self.shown(*reading, end=(self.said, done, self.event("item_completed"))), ["docs/a.txt"])
        user = {"type": "response_item", "payload": {"type": "message", "role": "user", "content": []}}
        for end in ((), (self.said,), (done,), (done, self.said), (user, done), (self.said, done, done),
                    (self.said, self.event("turn_aborted")), (self.said, self.event("task_complete", turn_id="another")),
                    (self.said, {"type": "event_msg", "payload": {"type": "task_complete"}})):
            with self.subTest(end=end):
                self.assertEqual(self.shown(*reading, end=end), [])
        # A message before the result says nothing about it.
        self.assertEqual(self.shown(self.start, self.said, *reading[1:], end=(done,)), [])
        later = self.call("call-2"), self.ran("docs/b.txt", "other\n"), self.result("other\n", "call-2")
        self.assertEqual(self.shown(*reading, self.said, *later, end=(done,)), ["docs/a.txt"])
        self.assertEqual(self.shown(*reading, self.said, *later, end=(self.message("More."), done)),
                         ["docs/a.txt", "docs/b.txt"])
        # Neither does a repeated one, nor one without text.
        named = self.message(id="msg_1")
        for before, after in ((self.said, self.said), (named, named), (named, self.message("Changed.", id="msg_1")),
                              *((self.message(content=content, id="msg_1"), named) for content in ([], None))):
            with self.subTest(before=before, after=after):
                self.assertEqual(self.shown(self.start, before, *reading[1:], end=(after, done)), [])
        self.assertEqual(self.shown(self.start, named, *reading[1:], end=(self.message(id="msg_2"), done)), ["docs/a.txt"])
        for content in ([], None, "Done.", [{"type": "output_text", "text": " "}], [{"type": "refusal", "text": "No."}], [3]):
            with self.subTest(content=content):
                self.assertEqual(self.shown(*reading, end=(self.message(content=content), done)), [])

    def test_a_message_after_a_compaction_does_not_answer_an_earlier_result(self):
        reading = self.start, self.call(), self.ran(), self.result()
        compaction = {"type": "compacted", "payload": {"message": "", "replacement_history": []}}
        later = self.call("call-2"), self.ran("docs/b.txt", "other\n"), self.result("other\n", "call-2")
        self.assertEqual(self.shown(*reading, compaction), [])
        self.assertEqual(self.shown(*reading, compaction, *later), ["docs/b.txt"])
        self.assertEqual(self.shown(*reading, self.said, compaction, *later, end=(self.message("More."), self.end[1])),
                         ["docs/a.txt", "docs/b.txt"])

    def test_a_result_of_another_kind_than_its_call_shows_nothing(self):
        for kind, other in (("function_call", "custom_tool_call"), ("custom_tool_call", "function_call")):
            with self.subTest(kind=kind):
                self.assertEqual(self.shown(self.start, self.call(kind=kind), self.ran(), self.result(kind=kind)), ["docs/a.txt"])
                self.assertEqual(self.shown(self.start, self.call(kind=kind), self.ran(), self.result(kind=other)), [])
                self.assertEqual(self.shown(self.start, self.call(kind=kind), self.ran(), self.result(kind=kind),
                                            self.result(kind=other)), [])

    def test_a_result_that_codex_would_cut_shows_nothing(self):
        # The record keeps the whole result, so its size decides whether the model received all of it.
        for size, seen in ((38_000, True), (40_000, False)):
            for filler in ("x" * size, "\u00fc" * (size // 2)):
                with self.subTest(size=size, filler=filler[0]):
                    self.assertEqual(self.one(json.dumps(self.command_result(chunk_id=filler), ensure_ascii=False)), seen)
                    self.assertEqual(self.one([{"type": "input_text", "text": self.TEXT},
                                               {"type": "input_text", "text": filler}]), seen)

    def test_the_largest_accepted_source_fits_one_result(self):
        with patch.object(self, "TEXT", "x" * CodexAdapter.source_receipt_max_bytes):
            self.assertTrue(self.one([{"type": "input_text", "text": "Script completed\nOutput:\n"},
                                      {"type": "input_text", "text": self.TEXT}]))

    def test_an_oversized_copied_or_linked_record_shows_nothing(self):
        self.assertTrue(self.one())
        for limit in ("_MAX_RECORD_BYTES", "_MAX_SESSION_BYTES"):
            with self.subTest(limit=limit), patch(f"oksoko.adapters.codex_sessions.{limit}", 20):
                self.assertFalse(self.one())
        other = self.codex_home / "sessions/2026/12/24" / self.path.name
        other.parent.mkdir()
        other.write_bytes(self.path.read_bytes())
        self.assertFalse(self.one())
        other.unlink()
        if os.name != "nt":
            reads = frozenset({receipt("docs/a.txt", self.TEXT)})
            self.assertEqual(shown_reads(self.codex_home, self.THREAD, reads), reads)
            self.path.replace(self.codex_home / "real")
            self.path.symlink_to(self.codex_home / "real")
            self.assertEqual(shown_reads(self.codex_home, self.THREAD, reads), frozenset())

    @unittest.skipIf(os.name == "nt", "Windows checks the owner and the permissions of the whole path itself")
    def test_a_record_that_another_account_could_change_shows_nothing(self):
        self.assertTrue(self.one())
        reads = frozenset({receipt("docs/a.txt", self.TEXT)})
        sessions = self.codex_home / "sessions"
        other_day = patch.object(codex_sessions, "_codex_day", return_value=("1999", "01", "01"))
        other_day.start()
        self.addCleanup(other_day.stop)

        def counts(home=self.codex_home):
            return shown_reads(home, self.THREAD, reads) == reads, codex_sessions.unusable_sessions(home) is None

        self.assertEqual(counts(), (True, True))
        for path in (self.codex_home, sessions, sessions / "2026", self.path.parent, self.path):
            mode, early = path.stat().st_mode & 0o755, path in (self.codex_home, sessions)
            for extra, own_group, expected in ((0o002, True, False), (0o020, False, False), (0o020, True, True)):
                path.chmod(mode | extra)
                with self.subTest(path=path.name, extra=oct(extra), own_group=own_group), \
                        patch.object(codex_sessions, "_own_group", return_value=own_group):
                    self.assertEqual(counts(), (expected, expected or not early))
            path.chmod(mode)
            with self.subTest(path=path.name), patch.object(codex_sessions, "_require_own", side_effect=[
                None] * len(path.relative_to(self.codex_home).parts) + [ValueError]):
                self.assertEqual(shown_reads(self.codex_home, self.THREAD, reads), frozenset())
        with patch.object(codex_sessions.os, "geteuid", return_value=os.geteuid() + 1):
            self.assertEqual(counts(), (False, False))
        os.link(self.path, self.codex_home / "second")
        self.assertEqual(counts(), (False, True))
        (self.codex_home / "second").unlink()
        self.assertEqual(counts(), (True, True))
        for path in (self.path.parent, sessions):
            path.rename(self.codex_home / "real")
            path.symlink_to(self.codex_home / "real")
            with self.subTest(linked=path.name):
                self.assertEqual(counts(), (False, path != sessions))
            path.unlink()
            (self.codex_home / "real").rename(path)
        # The owner can choose another place for the whole home.
        with tempfile.TemporaryDirectory() as other:
            link = Path(other) / "home"
            link.symlink_to(self.codex_home)
            self.assertEqual(counts(link), (True, True))
            self.assertIsNone(codex_sessions.unusable_sessions(Path(other)))  # Codex has not run yet.
            self.assertIsNone(codex_sessions.unusable_sessions(Path(other) / "missing"))

    @unittest.skipIf(os.name == "nt" or hasattr(os, "geteuid") and os.geteuid() == 0, "needs POSIX permissions")
    def test_a_session_directory_that_codex_cannot_write_is_refused_before_the_run(self):
        home = self.codex_home
        day = home / "sessions/2026/12/25"
        shutil.rmtree(home / "sessions")
        with patch.object(codex_sessions, "_codex_day", return_value=("2026", "12", "25")):
            for path in (home, home / "sessions", home / "sessions/2026", day.parent, day):
                path.mkdir(exist_ok=True)
                self.assertIsNone(codex_sessions.unusable_sessions(home))
                path.chmod(0o500)
                with self.subTest(path=path.name):
                    self.assertIn("Codex cannot write its session record", codex_sessions.unusable_sessions(home))
                    path.chmod(0o000)
                    self.assertIn("cannot be read", codex_sessions.unusable_sessions(home))
                path.chmod(0o700)
            # Only the deepest directory gets new entries.
            home.chmod(0o500)
            self.addCleanup(home.chmod, 0o700)
            self.assertIsNone(codex_sessions.unusable_sessions(home))
            day.rename(home / "sessions/real")
            day.symlink_to(home / "sessions/real")
            self.assertIn("is a link", codex_sessions.unusable_sessions(home))

    @unittest.skipUnless(hasattr(time, "tzset"), "needs POSIX time zones")
    def test_the_session_directory_is_the_one_for_the_day_that_codex_sees(self):
        self.addCleanup(time.tzset)
        for zone in ("Pacific/Kiritimati", "Etc/GMT+12"):  # Their days always differ, so one is not that of the host.
            with self.subTest(zone=zone), patch.dict(os.environ, {"TZ": zone}):
                time.tzset()
                command = [sys.executable, "-I", "-c", "import time; print(*time.localtime()[:3])"]
                days = [codex_sessions._codex_day()]
                seen = subprocess.run(command, env=build_sanitized_env(), capture_output=True, text=True, check=True)
                days.append(codex_sessions._codex_day())  # Midnight can pass in between.
                self.assertIn(tuple(map(int, seen.stdout.split())), [tuple(map(int, day)) for day in days])

    @unittest.skipUnless(hasattr(os, "setxattr"), "needs Linux access lists")
    def test_an_access_list_that_lets_another_account_write_is_no_private_group(self):
        def entries(*rows):
            return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *row) for row in rows)

        with patch.object(codex_sessions, "_own_group", return_value=True):
            self.assertTrue(self.one())
            for mask, expected in ((6, False), (4, True)):
                try:  # Owner, another account, group, the most that both may do, everyone else.
                    os.setxattr(self.path, "system.posix_acl_access", entries(
                        (1, 6, 2**32 - 1), (2, 6, os.geteuid() + 1), (4, 4, 2**32 - 1), (16, mask, 2**32 - 1), (32, 4, 2**32 - 1)))
                except OSError as exc:
                    self.skipTest(f"no access lists here: {exc}")
                with self.subTest(mask=mask):
                    shown = shown_reads(self.codex_home, self.THREAD, frozenset({receipt("docs/a.txt", self.TEXT)}))
                    self.assertEqual(bool(shown), expected)

    def test_a_refused_session_directory_is_not_reported_as_a_version_problem(self):
        for version, reason in (("codex-cli 0.172.0", "provider_context_invalid"), ("codex-cli 0.171.9", "metadata_probe_failed"),
                                (None, "metadata_probe_failed")):
            with self.subTest(version=version):
                denied = CodexAdapter()._receipt_denial("Refused.", version)
                self.assertEqual((denied.error_message, denied.raw_metadata["prelaunch_reason"]), ("Refused.", reason))
                self.assertTrue(curated_prelaunch_diagnostic(denied.raw_metadata["prelaunch_phase"], reason))

    @unittest.skipIf(os.name == "nt", "needs POSIX accounts")
    def test_only_the_group_of_the_account_itself_may_change_a_record(self):
        import grp
        import pwd

        account, other = (SimpleNamespace(pw_uid=uid, pw_gid=uid, pw_name=name) for uid, name in ((7, "one"), (9, "two")))
        for gid, name, members, main, expected in (
                (7, "one", [], 9, True), (7, "one", ["one"], 9, True), (7, "one", ["two"], 9, False),
                (7, "one", [], 7, False), (7, "staff", [], 9, False), (8, "one", [], 9, False)):
            other.pw_gid = main
            with self.subTest(gid=gid, name=name, members=members, main=main), \
                    patch.object(pwd, "getpwuid", return_value=account), \
                    patch.object(pwd, "getpwall", return_value=[account, other]), \
                    patch.object(grp, "getgrgid", return_value=SimpleNamespace(gr_name=name, gr_mem=members)):
                self.assertEqual(codex_sessions._own_group(gid), expected)
        with patch.object(grp, "getgrgid", side_effect=KeyError):
            self.assertFalse(codex_sessions._own_group(7))

    def test_only_a_source_review_sets_the_output_limit(self):
        for sources, expected in (({}, False), ({"docs/a.txt": ""}, True)):
            command = CodexAdapter().build_command(
                RunRequest("Inspect", self.codex_home, binary_path="/fake/codex", source_receipts=sources))
            with self.subTest(sources=sources):
                self.assertEqual("tool_output_token_limit=10000" in command, expected)


class SourceContractTests(unittest.TestCase):
    def test_a_byte_order_mark_at_the_start_of_a_line_does_not_hide_a_declaration(self):
        for prefix in ("", "Review.\n", "Review.\r", "Review.\r\n", "Review.\u2028"):
            with self.subTest(prefix=prefix):
                brief = prefix + "\ufeff \tSource files: a.txt"
                self.assertEqual(source_paths(brief), ("a.txt",))
                with self.assertRaises(ValueError):
                    source_paths(brief + "\nSource files: b.txt")

    def test_saved_councils_keep_their_wording(self):
        old, new = source_contract(None), source_contract(2)
        # The digest binds the wording of councils saved before 0.8.7.
        self.assertEqual(sha256(old.encode()).hexdigest(), OLD_CONTRACT_SHA256)
        self.assertIn("cat -- PATH", new)
        self.assertIn("Read tool", new)
        self.assertIn("Your final answer must contain the SOURCE_REVIEW line of every declared source.", new)
        self.assertTrue(new.endswith(old.split("Source files. ", 1)[1]))


OLD_CONTRACT_SHA256 = "c32867ae36993354b3f9060cd6bcff190727808ffeb1cd3d33af33a71eb8f50f"


if __name__ == "__main__":
    unittest.main()
