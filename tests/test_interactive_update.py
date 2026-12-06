from __future__ import annotations

import unittest
from unittest.mock import MagicMock, call, patch

from oksoko.interactive_update import offer_job_update


class InteractiveUpdateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.paths = MagicMock()
        self.apply = MagicMock(return_value=0)
        self.argv = ["run", "--idempotency-key", "request-key", "Read the fixture"]
        self.status = self.enterContext(patch(
            "oksoko.interactive_update.get_update_status",
            return_value={"status": "available", "latest_version": "0.4.8", "apply_supported": True},
        ))
        self.enterContext(patch("oksoko.interactive_update.sys.stderr", isatty=lambda: True))

    def test_noninteractive_submission_does_not_check_for_updates(self) -> None:
        with patch("oksoko.interactive_update.sys.stdin.isatty", return_value=False):
            self.assertIsNone(offer_job_update(self.paths, self.argv, self.apply))
        self.status.assert_not_called()
        self.apply.assert_not_called()

    def test_decline_preserves_the_current_submission(self) -> None:
        with (patch("oksoko.interactive_update.sys.stdin.isatty", return_value=True),
              patch("builtins.input", return_value="n")):
            self.assertIsNone(offer_job_update(self.paths, self.argv, self.apply))
        self.status.assert_called_once_with(self.paths, refresh=False)
        self.apply.assert_not_called()

    def test_update_reexecutes_the_original_submission(self) -> None:
        with (patch("oksoko.interactive_update.sys.stdin.isatty", return_value=True),
              patch("builtins.input", return_value="yes"),
              patch("oksoko.interactive_update.os.execv") as execute):
            self.assertEqual(offer_job_update(self.paths, self.argv, self.apply), 0)
        self.apply.assert_called_once_with("0.4.8")
        executable, arguments = execute.call_args.args
        self.assertEqual(arguments, [executable, *self.argv])

    def test_first_interactive_job_checks_an_empty_cache(self) -> None:
        self.status.side_effect = [{"status": "unknown"}, self.status.return_value]
        with (patch("oksoko.interactive_update.sys.stdin.isatty", return_value=True),
              patch("builtins.input", return_value="n") as decide):
            self.assertIsNone(offer_job_update(self.paths, self.argv, self.apply))
        self.assertEqual(self.status.call_args_list, [
            call(self.paths, refresh=False), call(self.paths, refresh=True),
        ])
        decide.assert_called_once()
        self.apply.assert_not_called()

    def test_service_installation_can_pause_without_applying(self) -> None:
        self.status.return_value["apply_supported"] = False
        with (patch("oksoko.interactive_update.sys.stdin.isatty", return_value=True),
              patch("builtins.input", return_value="y")):
            self.assertEqual(offer_job_update(self.paths, self.argv, self.apply), 1)
        self.apply.assert_not_called()

    def test_failed_update_refuses_to_dispatch(self) -> None:
        self.apply.return_value = 1
        with (patch("oksoko.interactive_update.sys.stdin.isatty", return_value=True),
              patch("builtins.input", return_value="y"),
              patch("oksoko.interactive_update.os.execv") as execute):
            self.assertEqual(offer_job_update(self.paths, self.argv, self.apply), 1)
        execute.assert_not_called()
