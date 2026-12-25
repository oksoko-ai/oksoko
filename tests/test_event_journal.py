"""Offline tests for event journal filters and cursor paging."""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main as cli_main
from oksoko.config import load_global_config, resolve_paths
from oksoko.core import OksokoEngine
from oksoko.git_utils import GitError
from oksoko.models import MAX_SQLITE_INTEGER, Mode


class EventJournalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, {"OKSOKO_MANAGED_ROLE": ""}))
        self.engine = OksokoEngine(
            paths=resolve_paths(self.root / "state"), registry=AdapterRegistry([]),
        )
        self.project = self.root / "project"
        self.other = self.root / "other"
        self.project.mkdir()
        self.other.mkdir()
        self.project_id = self.engine.init_project(self.project).project_id
        self.other_id = self.engine.init_project(self.other).project_id
        self.store = self.engine.store
        self.registration, = self.event_ids()
        self.first = self.append_event()
        self.other_event = self.append_event(project_id=self.other_id)
        self.other_session = self.append_event(session_id="session-b")
        self.other_task = self.append_event(task_id="task-b")
        self.other_type = self.append_event(event_type="test.other")
        self.last = self.append_event()

    def append_event(self, *, project_id=None, task_id="task-a", session_id="session-a", event_type="test.event"):
        with patch("oksoko.store.utc_now_iso", return_value="2026-01-01T00:00:00+00:00"):
            return self.store.append_event(
                event_type, "fixture", {"token": "opaque fixture"},
                project_id=project_id or self.project_id, task_id=task_id, session_id=session_id,
            )

    def event_ids(self, **options):
        return [event["event_id"] for event in self.store.list_events(project_id=self.project_id, **options)]

    def test_unreadable_numbers_and_nesting_are_quarantined_without_losing_other_events(self):
        self.addCleanup(sys.set_int_max_str_digits, sys.get_int_max_str_digits())
        sys.set_int_max_str_digits(640)
        depth = 100_000
        for value in ("9" * 641, "[" * depth + "]" * depth):
            with self.subTest(prefix=value[0]):
                with self.store.transaction() as connection:
                    connection.execute("UPDATE events SET payload_json = ? WHERE event_id = ?", (value, self.last))
                damaged, good = self.store.list_events(project_id=self.project_id, limit=2)
                self.assertEqual(damaged["payload"], {"_corrupt_payload_quarantined": True})
                self.assertNotIn("payload_json", damaged)
                self.assertEqual(good["event_id"], self.other_type)

    def test_an_unreadable_receipt_still_blocks_replay(self):
        event = self.append_event(event_type="deliverable.applied")
        depth = 100_000
        with self.store.transaction() as connection:
            connection.execute("UPDATE events SET payload_json = ? WHERE event_id = ?",
                               ("[" * depth + "]" * depth, event))
        session = self.store.create_director_session(self.project_id, "fixture", Mode.SOLO)
        self.addCleanup(self.store.release_session, session.session_id)
        receipt = {"task_id": "task-a", "manifest_sha256": "a" * 64, "applied_files": []}
        with self.subTest(reader="store"):
            self.assertTrue(self.store.delivery_applied(session, "task-a", receipt["manifest_sha256"], None))
        with self.subTest(reader="core"), self.assertRaisesRegex(GitError, "conflicts"):
            self.engine._write_delivery_receipt(session, receipt, committed=True)

    def test_excessive_nesting_is_reported_as_an_unreadable_configuration(self):
        depth = 100_000
        self.engine.paths.config_file.write_text("[" * depth + "]" * depth, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Cannot read Oksoko configuration"):
            load_global_config(self.engine.paths)

    def test_default_order_and_limit(self):
        self.assertEqual(self.event_ids(), [
            self.last, self.other_type, self.other_task, self.other_session, self.first, self.registration,
        ])
        self.assertEqual(self.event_ids(limit=2), [self.last, self.other_type])

    def test_filters_match_individually_and_in_combination(self):
        self.assertEqual(self.event_ids(task_id="task-a"), [
            self.last, self.other_type, self.other_session, self.first,
        ])
        self.assertEqual(self.event_ids(session_id="session-a"), [
            self.last, self.other_type, self.other_task, self.first,
        ])
        self.assertEqual(self.event_ids(task_id="task-a", session_id="session-a"), [
            self.last, self.other_type, self.first,
        ])
        self.assertEqual(
            self.event_ids(task_id="task-a", session_id="session-a", event_type="test.event"),
            [self.last, self.first],
        )

    def test_cursor_pages_through_tied_timestamps_and_new_events(self):
        filters = {"project_id": self.project_id, "task_id": "task-a", "limit": 2}
        first_page = self.store.list_events(after_id=0, **filters)
        self.assertEqual([event["event_id"] for event in first_page], [self.first, self.other_session])
        second_page = self.store.list_events(after_id=first_page[-1]["event_id"], **filters)
        self.assertEqual([event["event_id"] for event in second_page], [self.other_type, self.last])
        self.assertEqual(len({event["created_at"] for event in first_page + second_page}), 1)
        cursor = second_page[-1]["event_id"]
        self.assertEqual(self.store.list_events(after_id=cursor, **filters), [])
        new = self.append_event()
        self.assertEqual([event["event_id"] for event in self.store.list_events(after_id=cursor, **filters)], [new])

    def test_cli_filters_cursor_limit_and_project_scope(self):
        command = [
            "--json", "--project", str(self.project), "logs",
            "--task", "task-a", "--session", "session-a", "--type", "test.event",
            "--after-id", str(self.first), "--limit", "1",
        ]
        for flags, expected in (([], self.last), (["--all-projects"], self.other_event)):
            with self.subTest(flags=flags), redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(cli_main(command + flags, engine=self.engine), 0)
                event, = json.loads(stdout.getvalue())["events"]
                self.assertEqual(event["event_id"], expected)
                self.assertEqual(event["payload"], {"token": "[REDACTED]"})

    def test_store_validates_cursor_and_limit_bounds(self):
        for invalid in (-1, MAX_SQLITE_INTEGER + 1, 1.5, "1", True):
            with self.subTest(after_id=invalid), self.assertRaisesRegex(ValueError, "cursor"):
                self.event_ids(after_id=invalid)
        for invalid in (1.5, "1", True):
            with self.subTest(limit=invalid), self.assertRaisesRegex(ValueError, "limit"):
                self.event_ids(limit=invalid)
        self.assertEqual(self.event_ids(limit=0), [self.last])
        self.assertEqual(self.event_ids(limit=501), self.event_ids(limit=500))
        self.assertEqual(self.event_ids(after_id=MAX_SQLITE_INTEGER, limit=500), [])

    def test_cli_reports_invalid_bounds(self):
        for option, value, message in (
            ("--after-id", "-1", "cursor"),
            ("--after-id", str(MAX_SQLITE_INTEGER + 1), "cursor"),
        ):
            with self.subTest(option=option, value=value), redirect_stdout(io.StringIO()) as stdout, \
                    redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(cli_main(["logs", "--all-projects", option, value], engine=self.engine), 1)
                self.assertIn(message, stderr.getvalue())
                self.assertNotIn("Traceback", stderr.getvalue())
                self.assertEqual(stdout.getvalue(), "")
