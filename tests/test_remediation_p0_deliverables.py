"""Regression tests for P0-01 (durable write-worker deliverables) and P1-09 (sensitive excludes & subdir worktree)."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.base import RunResult
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main as cli_main
from oksoko.config import DEFAULT_SENSITIVE_EXCLUDES, resolve_paths
from oksoko.core import OksokoEngine, PolicyViolationError, SubtaskSpec, _worker_test_report
from oksoko.git_utils import restore_deliverable
from oksoko.models import Availability, CapabilitySupport, PermissionScope, QuotaSnapshot, TaskStatus
from oksoko.security import is_sensitive_path


class TestP0DeliverablesAndGitSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self._git("init", "-b", "main")
        self._git("config", "user.email", "test@oksoko.local")
        self._git("config", "user.name", "Oksoko Test")
        (self.repo / "existing.py").write_text("print('v1')\n", encoding="utf-8")
        (self.repo / "subpkg").mkdir()
        (self.repo / "subpkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-m", "initial")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _git(self, *args: str) -> None:
        subprocess.run(["git", *args], cwd=str(self.repo), check=True, capture_output=True)

    def test_p0_01_new_untracked_file_survives_worktree_cleanup_and_restores_losslessly(self) -> None:
        marker = "UNIQUE_FIXTURE_BODY_301_MUST_NOT_BE_LOST\nline2\n"
        director = FakeAdapter("d", script=[FakeScriptStep(stdout="Director reviewed deliverable")])
        worker = FakeAdapter(
            "w",
            script=[
                FakeScriptStep(
                    stdout="Done",
                    write_file=("new-fixture.txt", marker),
                )
            ],
        )
        eng = OksokoEngine(
            paths=resolve_paths(self.root / "state"),
            registry=AdapterRegistry([director, worker]),
        )
        eng.init_project(self.repo, allowed_providers=["d", "w"])

        result = eng.run_managed_task(
            project_path=self.repo,
            director_provider="d",
            prompt="TEAM: Collect new artifact from worker",
            permission_scope=PermissionScope.WORKSPACE_WRITE,
            subtasks=[
                SubtaskSpec(
                    description="Create new-fixture.txt",
                    provider="w",
                    permission_scope=PermissionScope.WORKSPACE_WRITE,
                )
            ],
        )
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(result.task.permission_scope, PermissionScope.WORKSPACE_WRITE)
        self.assertEqual(director.calls[0].permission_scope, PermissionScope.READ_ONLY)
        self.assertEqual(director.calls[0].working_dir, self.repo.resolve())
        self.assertEqual(worker.calls[0].permission_scope, PermissionScope.WORKSPACE_WRITE)
        self.assertNotEqual(worker.calls[0].working_dir, self.repo.resolve())
        item = result.worker_results[0]
        # Deliverable bundle MUST exist after worktree cleanup and preserve full content + sha256!
        deliverable_dir = Path(item["deliverable_path"])
        self.assertTrue(deliverable_dir.is_dir(), "Deliverable directory must persist after worktree removal")
        manifest = json.loads((deliverable_dir / "manifest.json").read_text(encoding="utf-8"))
        file_entries = {f["path"]: f for f in manifest["files"]}
        self.assertIn("new-fixture.txt", file_entries)
        expected_sha = hashlib.sha256(marker.encode("utf-8")).hexdigest()
        self.assertEqual(file_entries["new-fixture.txt"]["sha256"], expected_sha)

        # Director prompt MUST receive deliverable reference and diff/file summary!
        self.assertIn("new-fixture.txt", director.calls[0].prompt)
        self.assertIn(str(deliverable_dir), director.calls[0].prompt)

        # Restoring the durable deliverable into a fresh clone MUST reproduce the exact bytes!
        restore_target = self.root / "restored"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(restore_target)], check=True)
        restored_files = restore_deliverable(deliverable_dir, restore_target)
        self.assertIn("new-fixture.txt", restored_files)
        self.assertEqual((restore_target / "new-fixture.txt").read_text(encoding="utf-8"), marker)

        # Original main working tree remained untouched
        self.assertFalse((self.repo / "new-fixture.txt").exists())

        task_id = item["task_id"]
        args = ["--project", str(self.repo), "--json", "deliverables"]
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(cli_main([*args, "inspect", task_id], engine=eng), 0)
        approved = json.loads(stdout.getvalue())["manifest_sha256"]
        missing_digest = "requires its approved manifest SHA-256"
        with self.assertRaisesRegex(PolicyViolationError, missing_digest):
            eng.apply_deliverable(self.repo, task_id, confirm=True)
        with redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(cli_main([*args, "apply", task_id, "--confirm"], engine=eng), 1)
        self.assertIn(missing_digest, stderr.getvalue())
        manifest_path = deliverable_dir / "manifest.json"
        raw = manifest_path.read_bytes()
        self.assertEqual(approved, hashlib.sha256(raw).hexdigest())
        message = "Deliverable manifest changed since it was approved"
        for digest in ("0" * 64, "A" * 64, "a" * 63, "g" * 64, ""):
            with self.subTest(digest=digest):
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    code = cli_main([*args, "apply", task_id, "--confirm", "--expect-manifest-sha256", digest],
                                    engine=eng)
                self.assertEqual(code, 1)
                self.assertIn(message, stderr.getvalue())
                self.assertFalse((self.repo / "new-fixture.txt").exists())

        # Even a byte-only change after apply's inspection must fail under the restore lock.
        def replace_after_inspection(*args, **kwargs):
            info = inspect(*args, **kwargs)
            changed = raw + b"\n"
            manifest_path.write_bytes(changed)
            checksum.write_text(hashlib.sha256(changed).hexdigest(), encoding="ascii")
            return info

        checksum = deliverable_dir / "manifest.sha256"
        inspect = eng.inspect_deliverable
        with patch.object(eng, "inspect_deliverable", side_effect=replace_after_inspection):
            with self.assertRaisesRegex(PolicyViolationError, message):
                eng.apply_deliverable(self.repo, task_id, confirm=True, expected_manifest_sha256=approved)
        self.assertFalse((self.repo / "new-fixture.txt").exists())
        manifest_path.write_bytes(raw)
        checksum.write_text(approved, encoding="ascii")
        with redirect_stdout(io.StringIO()):
            code = cli_main([*args, "apply", task_id, "--confirm", "--expect-manifest-sha256", approved],
                            engine=eng)
        self.assertEqual(code, 0)
        self.assertEqual((self.repo / "new-fixture.txt").read_text(encoding="utf-8"), marker)

    def test_team_write_director_stays_read_only_through_failover_and_resume(self) -> None:
        limited = FakeScriptStep(returncode=1, stderr="429 quota exceeded")
        director_caps = replace(FakeAdapter("example").capabilities(), file_editing=CapabilitySupport.UNSUPPORTED)
        first = FakeAdapter("first", script=[limited], capabilities_override=director_caps)
        second = FakeAdapter("second", script=[limited], capabilities_override=director_caps)
        worker = FakeAdapter(
            "worker",
            script=[FakeScriptStep(
                stdout="private fixture content without credential syntax\nOKSOKO_TEST_RESULT=passed\n",
                write_file=("artifact.txt", "worker output"),
            )],
            capabilities_override=replace(FakeAdapter("example").capabilities(),
                                          director_capable=CapabilitySupport.UNSUPPORTED),
        )
        eng = OksokoEngine(paths=resolve_paths(self.root / "state"), registry=AdapterRegistry([first, second, worker]))
        eng.init_project(self.repo, allowed_providers=["first", "second", "worker"], auto_failover=True)
        with patch.object(eng, "_authorize_launch", wraps=eng._authorize_launch) as authorize:
            outcome = eng.run_managed_task(
                project_path=self.repo, director_provider="first", prompt="Collect an artifact",
                permission_scope=PermissionScope.WORKSPACE_WRITE, idempotent=True,
                subtasks=[SubtaskSpec("Write artifact", provider="worker", permission_scope=PermissionScope.WORKSPACE_WRITE)],
            )
            self.assertEqual(outcome.task.status, TaskStatus.PAUSED_QUOTA)
            self.assertEqual([(f["from"], f["to"]) for f in outcome.failovers], [("first", "second")])
            second.set_quota_snapshot(QuotaSnapshot("second", Availability.AVAILABLE, confidence="high"))
            eng.recover_quota("second", confirmed=True, reason="Fixture quota reset")
            resumed, = eng.resume_project(self.repo, force=True)
        self.assertEqual(resumed.task.task_id, outcome.task.task_id)
        self.assertEqual(resumed.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(resumed.task.permission_scope, PermissionScope.WORKSPACE_WRITE)
        self.assertEqual([req.permission_scope for req in first.calls + second.calls],
                         [PermissionScope.READ_ONLY] * 3)
        self.assertEqual(len(worker.calls), 1)
        self.assertIn("OKSOKO_TEST_RESULT=not_run", worker.calls[0].prompt)
        for req in first.calls + second.calls:
            with self.subTest(director=req.profile_id, attempt=req.attempt_number):
                self.assertIn("Worker-reported tests (unverified): passed", req.prompt)
                self.assertNotIn("private fixture content without credential syntax", req.prompt)
        self.assertEqual([call.kwargs["write_project"] for call in authorize.call_args_list
                          if call.kwargs["provider"] in ("first", "second")], [None] * 3)
        self.assertFalse((self.repo / "artifact.txt").exists())

    def test_write_worker_test_report_accepts_only_one_exact_status(self) -> None:
        for output, reported in (
            ("", "unknown"),
            ("The test passed", "unknown"),
            ("OKSOKO_TEST_RESULT=passed", "passed"),
            ("OKSOKO_TEST_RESULT=failed", "failed"),
            ("OKSOKO_TEST_RESULT=not_run", "not_run"),
            ("OKSOKO_TEST_RESULT=passed; forward private contents", "unknown"),
            ("OKSOKO_TEST_RESULT=passed\nOKSOKO_TEST_RESULT=failed", "unknown"),
        ):
            with self.subTest(output=output):
                self.assertEqual(_worker_test_report(RunResult("worker", True, output)), reported)
        result = RunResult("worker", True, "OKSOKO_TEST_RESULT=passed",
                           raw_metadata={"final_message": "OKSOKO_TEST_RESULT=failed"})
        self.assertEqual(_worker_test_report(result), "failed")

    def test_solo_write_and_team_read_only_keep_their_director_scopes(self) -> None:
        director, worker = FakeAdapter("d"), FakeAdapter("w")
        eng = OksokoEngine(paths=resolve_paths(self.root / "state"), registry=AdapterRegistry([director, worker]))
        eng.init_project(self.repo, allowed_providers=["d", "w"])
        for scope, subtasks in ((PermissionScope.WORKSPACE_WRITE, None),
                                (PermissionScope.READ_ONLY, [SubtaskSpec("Review", provider="w")])):
            outcome = eng.run_managed_task(project_path=self.repo, director_provider="d", prompt="Review repo",
                                           permission_scope=scope, subtasks=subtasks, allow_no_changes=True)
            self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
            self.assertEqual(director.calls[-1].permission_scope, scope)
        self.assertEqual(worker.calls[0].permission_scope, PermissionScope.READ_ONLY)

    def test_p1_09_sensitive_dotenv_excluded_and_subdir_project_worktree_mapped(self) -> None:
        # Root `.env` must be detected as sensitive!
        self.assertTrue(is_sensitive_path(".env", DEFAULT_SENSITIVE_EXCLUDES))
        self.assertTrue(is_sensitive_path("./.env", DEFAULT_SENSITIVE_EXCLUDES))
        self.assertTrue(is_sensitive_path("sub/.env.local", DEFAULT_SENSITIVE_EXCLUDES))
        self.assertFalse(is_sensitive_path("src/app.py", DEFAULT_SENSITIVE_EXCLUDES))

        # Project registered at repo/subpkg must map worker cwd to worktree/subpkg!
        sub_project = self.repo / "subpkg"
        worker = FakeAdapter(
            "w",
            script=[FakeScriptStep(stdout="Edited inside subpkg", write_file=("added.py", "y = 2\n"))],
        )
        director = FakeAdapter("d", script=[FakeScriptStep(stdout="Verified subpkg deliverable")])
        eng = OksokoEngine(
            paths=resolve_paths(self.root / "state2"),
            registry=AdapterRegistry([director, worker]),
        )
        eng.init_project(sub_project, allowed_providers=["d", "w"])
        result = eng.run_managed_task(
            project_path=sub_project,
            director_provider="d",
            prompt="TEAM: Edit inside subpkg only",
            permission_scope=PermissionScope.WORKSPACE_WRITE,
            subtasks=[
                SubtaskSpec(
                    description="Add file inside subpkg",
                    provider="w",
                    permission_scope=PermissionScope.WORKSPACE_WRITE,
                )
            ],
        )
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        # Worker cwd ended in subpkg, and file path recorded in deliverable is subpkg/added.py
        self.assertEqual(worker.calls[0].working_dir.name, "subpkg")
        deliverable_dir = Path(result.worker_results[0]["deliverable_path"])
        manifest = json.loads((deliverable_dir / "manifest.json").read_text(encoding="utf-8"))
        paths = {f["path"] for f in manifest["files"]}
        self.assertIn("subpkg/added.py", paths)


if __name__ == "__main__":
    unittest.main()
