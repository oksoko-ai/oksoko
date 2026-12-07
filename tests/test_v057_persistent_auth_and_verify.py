"""Tests for 7-day persistent panel sessions and 24-hour persistent agent verification."""

import json
import os
import tempfile
import unittest
from pathlib import Path

from oksoko.onboarding import VERIFICATION_TTL
from oksoko.web import SESSION_TTL, _PanelSessions


class PersistentPanelSessionTests(unittest.TestCase):
    def test_session_ttl_is_seven_days_and_verification_ttl_is_24h(self):
        self.assertEqual(SESSION_TTL, 7 * 24 * 60 * 60)
        self.assertEqual(VERIFICATION_TTL, 86400)

    def test_sessions_survive_restart_and_never_write_raw_cookie_to_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "panel_sessions.json"
            store1 = _PanelSessions(state_path=path)
            key, csrf = store1.issue("http://127.0.0.1:8766")

            self.assertTrue(path.exists())
            raw_text = path.read_text(encoding="utf-8")
            self.assertNotIn(key, raw_text)
            if os.name == "posix":
                self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

            # Simulated restart: brand new _PanelSessions instance
            store2 = _PanelSessions(state_path=path)
            self.assertEqual(store2.csrf(key, "http://127.0.0.1:8766"), csrf)
            self.assertIsNone(store2.csrf(key, "http://127.0.0.1:9999"))

            # Logout revokes permanently across restarts
            store2.revoke(key, "http://127.0.0.1:8766")
            store3 = _PanelSessions(state_path=path)
            self.assertIsNone(store3.csrf(key, "http://127.0.0.1:8766"))

    def test_symlinked_session_file_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "other.json"
            real.write_text(json.dumps({}), encoding="utf-8")
            link = Path(tmp) / "panel_sessions.json"
            try:
                link.symlink_to(real)
            except OSError:
                self.skipTest("symlinks unavailable")
            store = _PanelSessions(state_path=link)
            self.assertEqual(store._sessions, {})
