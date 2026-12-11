"""Focused regressions for Telegram delivery and the CLI contract."""

import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from oksoko import telegram_bot as tb
from oksoko.cli import main
from oksoko.config import load_global_config, resolve_paths
from oksoko.core import OksokoEngine
from oksoko.store import StoreError


class TelegramCliV066Tests(unittest.TestCase):
    def test_json_run_pre_task_failure_is_machine_readable_and_redacted(self):
        class Engine:
            paths = SimpleNamespace(db_file=Path("/tmp/unused"))

            def require_control_context(self):
                return None

            def run_managed_task(self, **kwargs):
                raise StoreError("Working tree is dirty token=secret-value")

        output = StringIO()
        with redirect_stdout(output):
            code = main(["--json", "run", "do work"], engine=Engine())
        self.assertEqual(code, 1)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["status"], "failed")
        self.assertNotIn("secret-value", output.getvalue())

    def test_cli_signin_start_hands_off_to_the_paired_panel(self):
        class Engine:
            paths = SimpleNamespace(db_file=Path("/tmp/unused"))

            def require_control_context(self):
                return None

        output = StringIO()
        with patch("oksoko.auth_broker.run_signin_command") as signin, redirect_stdout(output):
            self.assertEqual(main(["auth", "signin", "start", "--provider", "codex"], engine=Engine()), 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["state"], "panel_required")
        self.assertIn("Agents", payload["message"])
        signin.assert_not_called()

    def test_long_telegram_answer_has_truncation_notice(self):
        parts = tb._split_message("x" * 20_000)
        self.assertIn(tb.msg("answer_truncated"), parts[-1])
        self.assertLessEqual(len(parts[-1]), tb.MAX_TEXT)

    def test_stop_slash_commands_capture_job_id(self):
        match = tb._STOP_RE.match("/stop 3")
        self.assertIsNotNone(match)
        self.assertEqual(match.group(2), "3")

    def test_config_parser_accepts_global_threshold_and_show(self):
        from oksoko.cli import build_parser

        args = build_parser().parse_args(["config", "--hard-quota-threshold", "off"])
        self.assertEqual(args.hard_quota_threshold, "off")
        shown = build_parser().parse_args(["config", "--show"])
        self.assertTrue(shown.show)

    def test_config_threshold_persists_globally(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = resolve_paths(Path(tmp))
            engine = OksokoEngine(paths=paths)
            self.assertEqual(main(["config", "--hard-quota-threshold", "15"], engine=engine), 0)
            self.assertEqual(load_global_config(paths).hard_quota_threshold_pct, 15.0)


if __name__ == "__main__":
    unittest.main()
