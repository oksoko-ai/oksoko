"""Regression coverage for exhaustive inventories against local snapshots."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationService
from oksoko.core import OksokoEngine
from oksoko.verification import validate_work_result
from oksoko.work import WorkService


PROMPT = "List all files in this folder with relative paths."


class InventoryVerificationTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.home / "projects" / "example"
        self.folder.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home),
            "PATH": os.defpath,
            "OKSOKO_WEB_PROJECT_ROOT": str(self.folder.parent),
        }, clear=True))
        for name in ("a.txt", "b.txt"):
            (self.folder / name).write_text(name, encoding="utf-8")

    def test_mentions_do_not_supply_missing_entry(self):
        for note in (
            "I left out `b.txt`",
            "- Omitted: `b.txt`.",
            "`b.txt` was excluded.",
            "`b.txt` (omitted from this list)",
            "I left out b.txt",
            "b.txt (omitted from this list)",
            "- b.txt - excluded from this list.",
            "- b.txt — skipped",
            "- b.txt (not read)",
            "Notes about `a.txt` and `b.txt`",
        ):
            with self.subTest(note=note):
                report = validate_work_result(PROMPT, f"- `a.txt`\n{note}", project_dir=self.folder)
                self.assertFalse(report.passed)
                self.assertEqual(report.missing_paths, ("b.txt",))
                self.assertNotIn("b.txt", report.observed_paths)

    def test_only_positive_sections_and_structured_metadata_supply_entries(self):
        for answer in ("## Included files\n- a.txt\n## Excluded files\n- b.txt",
                       "a.txt\nNot listed:\nb.txt", "a.txt\n**Skipped**\nb.txt",
                       '{"files":["a.txt", {"path":"b.txt","included":false}]}'):
            self.assertFalse(validate_work_result(PROMPT, answer, project_dir=self.folder).passed)
        for answer in ('{"files":[{"path":"a.txt","size":12},{"path":"b.txt","size_bytes":0}]}',
                       "## Included files\n- a.txt\n- b.txt"):
            self.assertTrue(validate_work_result(PROMPT, answer, project_dir=self.folder).passed)

    def test_formats_and_exact_nested_names(self):
        nested = self.folder / "lib" / "b.txt.gz"
        nested.parent.mkdir()
        nested.touch()
        for answer in (
            "a.txt\nb.txt\nlib/b.txt.gz",
            "1. `a.txt`\n2. `b.txt`\n3. `lib/b.txt.gz`",
            "a.txt, b.txt, lib/b.txt.gz",
            "`a.txt` `b.txt` `lib/b.txt.gz`",
            '- a.txt - notes\n- b.txt (12 bytes)\n- ./lib/b.txt.gz',
            '{"files":["a.txt","b.txt",{"path":"lib/b.txt.gz"}]}',
        ):
            with self.subTest(answer=answer):
                self.assertTrue(validate_work_result(PROMPT, answer, project_dir=self.folder).passed)
        for wrong in ("b.txt.gz", "lib/b.txt", "lib/b.txt.gz.old"):
            report = validate_work_result(PROMPT, f"a.txt\nb.txt\n{wrong}", project_dir=self.folder)
            self.assertEqual(report.missing_paths, ("lib/b.txt.gz",))

    def test_quoted_names_can_contain_annotation_delimiters(self):
        (self.folder / "draft (copy) - final.md").touch()
        answer = "- `a.txt`\n- `b.txt`\n- `draft (copy) - final.md`"
        self.assertTrue(validate_work_result(PROMPT, answer, project_dir=self.folder).passed)

    def test_unusable_snapshots_and_valid_empty_snapshot(self):
        link = self.home / "link"
        link.symlink_to(self.folder)
        for source in (None, self.home / "missing", self.folder / "a.txt", link):
            with self.subTest(source=source):
                report = validate_work_result(PROMPT, "a.txt\nb.txt", project_dir=source)
                self.assertFalse(report.passed)
                self.assertIn("snapshot", report.reason)
        empty = self.home / "empty"
        empty.mkdir()
        self.assertTrue(validate_work_result(PROMPT, "No files found.", project_dir=empty).passed)
        self.assertTrue(validate_work_result("Review the project.", "No changes needed.").passed)

    def test_partial_scan_fails_even_when_visible_entries_match(self):
        nested = self.folder / "lib"
        nested.mkdir()
        (nested / "missing.py").touch()
        scandir = os.scandir

        def fail_nested(path):
            if path == nested:
                raise PermissionError
            return scandir(path)

        with patch("oksoko.verification.os.scandir", side_effect=fail_nested):
            report = validate_work_result(PROMPT, "a.txt\nb.txt", project_dir=self.folder)
        self.assertFalse(report.passed)
        self.assertIn("snapshot", report.reason)

    def test_shadow_job_rejects_prose_and_accepts_corrected_inventory(self):
        adapter = FakeAdapter("one", dynamic_handler=lambda request, _: FakeScriptStep(stdout=answer))
        engine = OksokoEngine(
            paths=resolve_paths(self.home / "state"),
            config=GlobalConfig(allowed_providers=["one"], max_retries=0),
            registry=AdapterRegistry([adapter]),
        )
        service = WorkService(ConversationService(engine), start=False)
        self.addCleanup(service.close)
        for status, answer in (
            ("failed", "- `a.txt`\nI deliberately omitted `b.txt` from the list."),
            ("succeeded", "- `a.txt`\n- `b.txt`"),
        ):
            job = service.submit(None, {
                "text": PROMPT, "mode": "shadow", "request_id": status, "folder": "example",
            })
            claimed = service._claim()
            self.assertEqual(claimed["id"], job["id"])
            service._run(claimed)
            done = service.get(job["id"])
            self.assertEqual(done["status"], status)
            if status == "failed":
                self.assertIn("1/2", done["error"])
