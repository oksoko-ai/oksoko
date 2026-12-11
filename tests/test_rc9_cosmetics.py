"""RC9 operator diagnostics keep fences, secrets and attempt history in their proper boundaries."""

import os
from contextlib import redirect_stderr
from io import StringIO
from unittest import TestCase
from unittest.mock import patch

import test_rc5_stabilization as fixtures
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.cli import main
from oksoko.models import Mode, TaskStatus
from oksoko.store import LeaseConflictError


class OperatorDiagnosticsTests(TestCase):
    setUp = fixtures.RC5StabilizationTests.setUp
    git = fixtures.RC5StabilizationTests.git
    engine = fixtures.RC5StabilizationTests.engine

    def test_lease_conflict_message_is_readable(self):
        engine = self.engine(FakeAdapter("d"))
        project = engine.require_project(self.repo)
        current = engine.store.create_director_session(project.project_id, "d", Mode.SOLO)
        try:
            with self.assertRaises(LeaseConflictError) as error:
                engine.store.create_director_session(project.project_id, "d", Mode.SOLO)
            self.assertIn(current.session_id, str(error.exception))
            self.assertNotIn("fencing_token", str(error.exception))
        finally:
            engine.store.release_session(current.session_id)

    def test_success_clears_stale_error_message(self):
        director = FakeAdapter("d", script=[FakeScriptStep(returncode=1, stderr="429 rate limit")],
                               quota_snapshot=fixtures.quota("d", 90))
        successor = FakeAdapter("w", quota_snapshot=fixtures.quota("w", 85))
        engine = self.engine(director, successor)
        engine.init_project(self.repo, allowed_providers=["d", "w"], auto_failover=True)
        task = engine.run_managed_task(project_path=self.repo, prompt="fixture", director_provider="d").task
        self.assertEqual(task.status, TaskStatus.SUCCEEDED)
        self.assertIsNone(task.error_message)
        attempts = engine.store.list_attempts(task.task_id)
        self.assertEqual([record["error_kind"] for record in attempts], ["quota_exhausted", "none"])

    def test_unexpected_exception_traceback_is_redacted(self):
        engine = self.engine(FakeAdapter("d"))
        for debug in ("", "1"):
            with self.subTest(debug=bool(debug)):
                error = StringIO()
                with (
                    patch.dict(os.environ, {"OKSOKO_DEBUG": debug}),
                    patch.object(engine, "get_status", side_effect=RuntimeError("PASSWORD=fixture-trace-secret")),
                    redirect_stderr(error),
                ):
                    self.assertEqual(main(["--project", str(self.repo), "status"], engine=engine), 1)
                if debug:
                    self.assertIn("Traceback", error.getvalue())
                    self.assertIn("[REDACTED]", error.getvalue())
                else:
                    self.assertEqual(error.getvalue(), "oksoko error: Unexpected error; details: oksoko logs\n")
                self.assertNotIn("fixture-trace-secret", error.getvalue())
