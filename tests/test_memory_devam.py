"""Tests for atomic UTF-8 devam.md updates, user edit preservation, CAS, and redaction."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from oksoko.memory import DevamMemoryManager, MemoryConflictError
from oksoko.models import CheckpointRecord, utc_now_iso


class TestDevamMemory(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.proj = self.root / "proj"
        self.proj.mkdir()
        self.mgr = DevamMemoryManager(self.root / "locks")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _cp(self, director: str, summary: str) -> CheckpointRecord:
        return CheckpointRecord(
            checkpoint_id="cp-test123",
            project_id="proj-1",
            session_id="ses-1",
            task_id="tsk-1",
            director_provider=director,
            workers=["codex"],
            summary=summary,
            completed_items=["Implemented auth"],
            pending_items=["Add tests"],
            decisions=["Use SQLite WAL"],
            test_evidence=["unittest passed"],
            failed_attempts=[],
            open_issues=[],
            next_step="Continue with integration tests",
            git_snapshot={"branch": "main", "head_sha": "abc123456789", "is_dirty": False},
            created_at=utc_now_iso(),
        )

    def test_preserves_manual_user_notes_and_unicode(self) -> None:
        devam = self.proj / "devam.md"
        devam.write_text(
            "# Benim Özel Notlarım\n\nLütfen üretim veritabanına dokunma! Öksökö test.\n",
            encoding="utf-8",
        )
        self.mgr.write_checkpoint(self.proj, self._cp("claude", "First pass done"))
        content, sha1 = self.mgr.read(self.proj)
        self.assertIn("Lütfen üretim veritabanına dokunma! Öksökö test.", content)
        self.assertIn("First pass done", content)

        # User edits manually, then another agent updates checkpoint
        devam.write_text(content + "\n## Kullanıcı Ek Notu\nBunu silme!\n", encoding="utf-8")

        # Stale CAS hash must fail safely
        with self.assertRaises(MemoryConflictError):
            self.mgr.write_checkpoint(
                self.proj, self._cp("codex", "Stale write"), expected_sha256=sha1
            )

        # Fresh CAS succeeds and preserves BOTH top and bottom manual notes
        _, sha2 = self.mgr.read(self.proj)
        self.mgr.write_checkpoint(
            self.proj, self._cp("codex", "Second pass by Codex"), expected_sha256=sha2
        )
        final_text, _ = self.mgr.read(self.proj)
        self.assertIn("Lütfen üretim veritabanına dokunma! Öksökö test.", final_text)
        self.assertIn("Bunu silme!", final_text)
        self.assertIn("Second pass by Codex", final_text)
        self.assertNotIn("First pass done", final_text)

    def test_redacts_secrets_before_writing_devam(self) -> None:
        secret_cp = self._cp(
            "agy",
            "Failed with Bearer supersecrettoken123456 and sk-ant-secretkey1234567890",
        )
        self.mgr.write_checkpoint(self.proj, secret_cp)
        text, _ = self.mgr.read(self.proj)
        self.assertNotIn("supersecrettoken123456", text)
        self.assertNotIn("sk-ant-secretkey1234567890", text)
        self.assertIn("[REDACTED", text)


if __name__ == "__main__":
    unittest.main()
