"""Regression tests for the upgrade handoff from an older installed CLI."""

from __future__ import annotations

import contextlib
import io
import json
import runpy
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


class LegacyUpdateTests(unittest.TestCase):
    def setUp(self) -> None:
        path = Path(__file__).resolve().parents[1] / "scripts" / "update_from_legacy.py"
        self.main = runpy.run_path(str(path))["main"]
        self.globals = self.main.__globals__
        self.wrapper = Path.home() / ".local" / "bin" / "oksoko"
        self.resolve_release = MagicMock(return_value="0.4.8")
        self.install = MagicMock(return_value={"status": "applied", "version": "0.4.8"})
        self.enterContext(patch.dict(self.globals, {
            "require_update_control": MagicMock(),
            "find_executable_on_path": MagicMock(return_value=str(self.wrapper)),
            "installed_version": MagicMock(return_value="0.4.6"),
            "resolve_release": self.resolve_release,
            "supports_apply": MagicMock(return_value=True),
            "_install_release": self.install,
        }))

    def test_check_compares_with_the_installed_old_version(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(self.main(["check"]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual((result["status"], result["current_version"], result["latest_version"]),
                         ("available", "0.4.6", "0.4.8"))
        self.install.assert_not_called()

    def test_check_returns_unknown_without_starting_an_upgrade(self) -> None:
        self.resolve_release.side_effect = self.globals["UpdateError"]("offline")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(self.main(["check"]), 0)
        self.assertEqual(json.loads(output.getvalue())["status"], "unknown")
        self.install.assert_not_called()

    def test_update_requires_confirmation_of_the_exact_newer_version(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.main(["apply", "0.4.8"]), 1)
            self.assertEqual(self.main(["apply", "0.4.6", "--confirm"]), 1)
        self.install.assert_not_called()

        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(self.main(["apply", "0.4.8", "--confirm"]), 0)
        self.assertEqual(json.loads(output.getvalue())["version"], "0.4.8")
        self.install.assert_called_once_with("0.4.8", bootstrap=True)
