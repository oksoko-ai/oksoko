"""Deterministic invariants for .github/workflows/ci.yml (stdlib only, no YAML parser)."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
EXPECTED_MATRIX = {
    "linux": ["3.11", "3.12", "3.13"],
    "macos": ["3.11", "3.12", "3.13"],
}
EXPECTED_WINDOWS_PYTHON = "3.12"


def _jobs(text: str) -> dict[str, str]:
    """Split the workflow into {job_id: body} using the two-space-indented keys under `jobs:`."""
    _, _, tail = text.partition("\njobs:\n")
    parts = re.split(r"^  ([A-Za-z0-9_-]+):\s*$", tail, flags=re.MULTILINE)
    return {parts[i]: parts[i + 1] for i in range(1, len(parts) - 1, 2)}


class CiWorkflowInvariantTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = WORKFLOW.read_text(encoding="utf-8")
        cls.jobs = _jobs(cls.text)

    def test_all_three_jobs_exist(self):
        self.assertEqual(set(self.jobs), {"linux", "windows", "macos"})

    def test_checkout_and_setup_python_use_v7(self):
        uses = re.findall(r"^\s*-?\s*uses:\s*(\S+)", self.text, flags=re.MULTILINE)
        checkout = [u for u in uses if u.startswith("actions/checkout@")]
        setup = [u for u in uses if u.startswith("actions/setup-python@")]
        self.assertEqual(len(checkout), 3)
        self.assertEqual(len(setup), 3)
        self.assertEqual(set(checkout), {"actions/checkout@v7"})
        self.assertEqual(set(setup), {"actions/setup-python@v7"})
        for name, body in self.jobs.items():
            with self.subTest(job=name):
                self.assertIn("actions/checkout@v7", body)
                self.assertIn("actions/setup-python@v7", body)

    def test_windows_job_lists_every_windows_test_module(self):
        windows_modules = sorted(p.stem for p in (ROOT / "tests").glob("test_*windows*.py"))
        self.assertTrue(windows_modules)
        command = re.search(r"^\s*run:\s*(python .*unittest.*)$", self.jobs["windows"], flags=re.MULTILINE)
        self.assertIsNotNone(command, "windows job has no unittest run command")
        listed = set(command.group(1).split())
        for module in windows_modules:
            with self.subTest(module=module):
                self.assertIn(module, listed)

    def test_seven_job_matrix_is_preserved(self):
        for name, versions in EXPECTED_MATRIX.items():
            with self.subTest(job=name):
                match = re.search(r"python-version:\s*\[([^\]]*)\]", self.jobs[name])
                self.assertIsNotNone(match)
                found = re.findall(r"\"([^\"]+)\"", match.group(1))
                self.assertEqual(found, versions)
        self.assertRegex(self.jobs["windows"], r"python-version:\s*\"%s\"" % re.escape(EXPECTED_WINDOWS_PYTHON))
        self.assertIn("runs-on: ubuntu-latest", self.jobs["linux"])
        self.assertIn("runs-on: macos-latest", self.jobs["macos"])
        self.assertIn("runs-on: windows-latest", self.jobs["windows"])
        total = sum(len(v) for v in EXPECTED_MATRIX.values()) + 1
        self.assertEqual(total, 7)

    def test_triggers_cover_pull_request_and_main_push(self):
        head = self.text.split("\njobs:\n", 1)[0]
        self.assertRegex(head, r"push:\s*\n\s*branches:\s*\[main")
        self.assertRegex(head, r"pull_request:\s*\n\s*branches:\s*\[main")


if __name__ == "__main__":
    unittest.main()
