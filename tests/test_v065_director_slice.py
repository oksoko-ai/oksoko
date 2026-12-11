"""Focused regressions for the CLI and Telegram director slice."""

import contextlib
import io
import unittest

from oksoko.cli import _RedactingArgumentParser, build_parser
from oksoko.telegram_bot import Bot, _update_sender


class DirectorSliceTests(unittest.TestCase):
    def test_json_switch_is_accepted_after_a_nested_subcommand(self):
        args = build_parser().parse_args(["auth", "signin", "status", "abc", "--json"])
        self.assertTrue(args.json)

    def test_logs_error_suggests_trace(self):
        parser = _RedactingArgumentParser(prog="oksoko logs")
        output = io.StringIO()
        with contextlib.redirect_stderr(output), self.assertRaises(SystemExit):
            parser.error("invalid choice: 'tsk-1'")
        self.assertIn("oksoko trace <task>", output.getvalue())

    def test_malformed_update_sender_is_safe(self):
        for update in (None, [], {}, {"message": []}, {"message": {"from": "bad"}},
                       {"callback_query": {"from": {"id": True}}}):
            with self.subTest(update=update):
                self.assertIsNone(_update_sender(update))

    def test_valid_update_sender_is_extracted(self):
        self.assertEqual(_update_sender({"message": {"from": {"id": 42}}}), 42)

    def test_bare_stop_routes_to_active_job_selection(self):
        bot = object.__new__(Bot)
        called = []
        bot._stop_bare = lambda chat_id: called.append(chat_id)
        bot._stop_job = lambda *_args: self.fail("bare stop must not invent a job id")
        bot._on_text(42, "stop")
        self.assertEqual(called, [42])


if __name__ == "__main__":
    unittest.main()
